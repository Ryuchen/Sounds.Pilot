"""Calculate funding for a service order with a verified points discount.

This is a calculation only: it does not reserve or transfer funds, authorize
an order, or replace the transaction and settlement state machines. Callers
must supply the actual locked price, redemption and per-person snapshots.
All amounts are integer internal units; ten units are one store coin.
"""
from dataclasses import dataclass, replace
from collections.abc import Sequence

from .payment_calculation import distribute
from .referral import CommissionBasis, load_commission_basis
from .settlement import ProviderShare, compute_provider_income


class PointsFundingPlanError(ValueError):
    pass


@dataclass(frozen=True)
class PointsFundingPlan:
    deal_units: int
    point_discount_units: int
    customer_coin_units: int
    principal_units: int
    gift_units: int
    compensation_units: int
    provider_income_units: int
    gross_store_margin_units: int
    net_store_margin_units: int
    inviter_base_units: int
    inviter_income_units: int
    store_income_units: int
    additional_store_funding_units: int
    wallet_provider_income: int | None = None
    wallet_store_income: int | None = None


def _integer(value, name, *, minimum=0, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise PointsFundingPlanError(f'{name}无效')
    return value


@dataclass(frozen=True)
class ServiceFundingInputs:
    deal: int
    discount: int
    basis: int
    principal: int
    gift: int
    compensation: int
    referral: CommissionBasis


def load_service_inputs(*, deal_units, point_discount_units, inviter_rate=None, order=None,
                        principal_units=None, gift_units=0, compensation_units=0,
                        provider_basis_units=None, addon_collected=0):
    """按原付款核对分成基数、赔付实扣及计佣前费用，供本次各履约版本共用。"""
    deal = _integer(deal_units, '成交金额', minimum=10)
    from .referral import provider_basis
    basis = provider_basis(order, deal) if order is not None else deal
    if provider_basis_units is not None:
        basis = _integer(provider_basis_units, '陪玩原价基数', minimum=basis)
        if order is not None and basis != order.original_amount:
            raise PointsFundingPlanError('陪玩原价基数与订单不符')
    discount = _integer(point_discount_units, '积分抵扣等值')
    if inviter_rate is not None or order is None:
        _integer(inviter_rate, '推荐佣金比例', maximum=100)
    if deal % 10 or discount % 10 or discount > deal - 10:
        raise PointsFundingPlanError('成交和积分抵扣须为整数店币且至少支付一店币')
    customer_coin = deal - discount
    gift = _integer(gift_units, '赠送余额支付')
    compensation = _integer(compensation_units, '赔付余额支付')
    principal = customer_coin - gift - compensation if principal_units is None else _integer(principal_units, '本金支付')
    if (principal < 0 or any(value % 10 for value in (principal, gift, compensation))
            or principal + gift + compensation != customer_coin):
        raise PointsFundingPlanError('订单支付来源与实付金额不一致')
    from .compensation import collected
    available = principal + (collected(order, compensation) if order else
                             _integer(addon_collected, '加购赔付扣收', maximum=compensation))
    referral = load_commission_basis(order, paid=customer_coin, principal=available, rate=inviter_rate)
    return ServiceFundingInputs(deal, discount, basis, principal, gift, compensation, referral)


def calculate_funding(inputs: ServiceFundingInputs, shares: Sequence[ProviderShare]):
    deal, discount, basis = inputs.deal, inputs.discount, inputs.basis
    principal, gift, compensation = inputs.principal, inputs.gift, inputs.compensation
    customer_coin, available = inputs.referral.paid, inputs.referral.principal
    if not isinstance(shares, Sequence) or isinstance(shares, (str, bytes)) or not shares:
        raise PointsFundingPlanError('缺少已核实的陪玩收益份额')
    total_base = total_income = 0
    for share in shares:
        if not isinstance(share, ProviderShare):
            raise PointsFundingPlanError('陪玩收益份额格式无效')
        base = _integer(share.settlement_base, '陪玩成交份额')
        income = _integer(share.provider_income, '陪玩收益')
        share_rate = _integer(share.commission_rate, '陪玩抽成比例', maximum=100)
        fixed = _integer(share.commission_fixed, '陪玩固定抽成')
        if (share.commission_type not in ('PERCENT', 'FIXED')
                or (share.commission_type == 'PERCENT' and fixed != 0)
                or (share.commission_type == 'FIXED' and (share_rate != 0 or fixed > base))
                or income != compute_provider_income(base, share.commission_type, share_rate, fixed)):
            raise PointsFundingPlanError('陪玩抽成快照与收益不一致')
        total_base += base
        total_income += income
    if total_base != basis or total_income > basis:
        raise PointsFundingPlanError('陪玩份额与原付款分成基数不一致')
    gross_margin = deal - total_income
    net_margin = gross_margin - discount
    inviter_base, inviter_income = inputs.referral.split(total_income)
    cash = distribute(principal=available, income=total_income, referral=inviter_income)
    store_income, required_funding = cash.shop, cash.required
    if available + required_funding != total_income + inviter_income + store_income:
        raise PointsFundingPlanError('资金计算不守恒')
    return PointsFundingPlan(deal, discount, customer_coin, principal, gift, compensation, total_income, gross_margin, net_margin,
                             inviter_base, inviter_income, store_income, required_funding)


def plan_service_funding(*, deal_units, point_discount_units, shares, inviter_rate=None, order=None,
                         principal_units=None, gift_units=0, compensation_units=0, provider_basis_units=None, addon_collected=0):
    inputs = load_service_inputs(deal_units=deal_units, point_discount_units=point_discount_units,
        inviter_rate=inviter_rate, order=order, principal_units=principal_units, gift_units=gift_units,
        compensation_units=compensation_units, provider_basis_units=provider_basis_units, addon_collected=addon_collected)
    return calculate_funding(inputs, shares)


def plan_points_funding(**kwargs):
    """Backward-compatible name for points-enabled service orders."""
    return plan_service_funding(**kwargs)


def plan_verified_order(order_id, *, allow_finalized=False):
    from .verification_cache import verification_scope
    key = (plan_verified_order, order_id, allow_finalized)
    with verification_scope() as vrun:
        if vrun is not None and vrun.active() and key in vrun.cache:
            return vrun.cache[key]
        result = _plan_verified_order(order_id, allow_finalized=allow_finalized)
        if vrun is not None and vrun.active():
            vrun.cache[key] = result
        return result


def _plan_verified_order(order_id, *, allow_finalized=False):
    """Recompute an untransferred points order from locked, persisted facts.

    This is a read-only funding plan, not an allocation or payout. Caller must
    hold a tenant transaction and keep it open through any later use.
    A verified first partial waiver uses the original shares and remaining cash.
    """
    from rest_framework.exceptions import ValidationError
    from stores.db import transaction
    from .models import (Order, OrderOriginalAttribution, OrderOriginalShareTransfer,
                         OrderPointsRedemption, OrderProvider, OrderSegmentFinancialCoverage,
                         OrderSegmentFinancialSnapshot)
    from .segment_financial_capture import _points_shares, verified_points_shares
    from .points_business_access import permits
    from .points_main_order_waiver import verified_maturing_waiver
    from .team_rules import required_team_size
    if not transaction.get_connection().in_atomic_block:
        raise PointsFundingPlanError('补资测算必须在门店事务内执行')
    from .points_receipt_usage import locked_order
    order = locked_order(order_id)
    try:
        maturing_waiver = (
            order and any(permits(order, phase=phase, kind='service') for phase in ('report', 'settlement'))
            and verified_maturing_waiver(order))
    except ValidationError as exc:
        raise PointsFundingPlanError('积分部分免单的原支付与实退凭证待核对') from exc
    hourly_early = False
    if order and order.refund_records.exists():
        from .early_completion_hours import early_hourly_return_applied
        hourly_early = early_hourly_return_applied(order)
    if (not order or order.status not in (Order.Status.GRABBED, Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or (order.payment_status != Order.PaymentStatus.PAID and not maturing_waiver and not hourly_early)
            or (order.settled_at and not allow_finalized)):
        raise PointsFundingPlanError('订单状态不支持补资测算')
    if order.settled_at:
        from .models import OrderPointsSettlement
        if not OrderPointsSettlement.objects.filter(order=order, finalized_at=order.settled_at).exists():
            raise PointsFundingPlanError('积分订单结算记录待核对')
    attribution = OrderOriginalAttribution.objects.select_for_update().filter(order=order).first()
    coverage = OrderSegmentFinancialCoverage.objects.select_for_update().filter(attribution=attribution).first() if attribution else None
    if (not attribution or attribution.status != 'ACTIVE' or not coverage or coverage.status != 'ACTIVE'
            or coverage.source != 'WALLET_POINTS'
            or (order.refund_records.exists() and not maturing_waiver and not hourly_early)
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution=attribution).exists()):
        raise PointsFundingPlanError('订单履约或退款记录尚待核对')
    from .models import OrderPrestartHandoff
    if OrderPrestartHandoff.objects.filter(order=order).exists():
        from .points_prestart_funding import plan_prestart_order
        return plan_prestart_order(order, attribution, coverage)
    segments = list(attribution.segments.select_for_update().order_by('slot'))
    assignments = list(OrderProvider.objects.select_for_update().filter(order=order, released_at__isnull=True).order_by('pk'))
    if (len(segments) != required_team_size(order) or len(assignments) != len(segments)
            or any(segment.released_at for segment in segments)
            or len({segment.provider_account_id for segment in segments}) != len(segments)
            or {segment.provider_account_id for segment in segments} != {row.provider_account_id for row in assignments}):
        raise PointsFundingPlanError('订单陪玩及份额待核对')
    try:
        if maturing_waiver:
            receipt = OrderPointsRedemption.objects.select_for_update().get(order=order)
            shares = verified_points_shares(order, assignments, segments, receipt)
        else:
            shares = _points_shares(order, coverage, assignments, segments, early_completion=hourly_early)
    except (ValueError, TypeError, ValidationError, KeyError, OrderPointsRedemption.DoesNotExist) as exc:
        raise PointsFundingPlanError('积分付款或陪玩抽成待核对') from exc
    snapshots = {row.segment_id: row for row in OrderSegmentFinancialSnapshot.objects.select_for_update()
                 .filter(segment__attribution=attribution)}
    if len(snapshots) != len(segments):
        raise PointsFundingPlanError('陪玩收益快照不完整')
    by_account = {row.provider_account_id: row for row in assignments}
    for segment in segments:
        snapshot, share, assignment = snapshots.get(segment.pk), shares[segment.provider_account_id], by_account[segment.provider_account_id]
        if (not snapshot or snapshot.retained_basis is not None
                or (snapshot.incoming_basis, snapshot.commission_type, snapshot.commission_rate,
                    snapshot.commission_fixed, snapshot.income_at_entry)
                != (share.settlement_base, share.commission_type, share.commission_rate,
                    share.commission_fixed, share.provider_income)
                or snapshot.game_commission_snapshot != assignment.game_commission_snapshot
                or snapshot.commission_source != order.commission_source
                or snapshot.fixed_rule_total != (order.commission_fixed if share.commission_type == 'FIXED' else None)):
            raise PointsFundingPlanError('陪玩收益快照不一致')
    if not maturing_waiver:
        receipt = OrderPointsRedemption.objects.get(order=order)
    from django.db.models import Sum
    sources = {row['kind']: row['total'] for row in order.funding_allocations.values('kind').annotate(total=Sum('amount'))}
    from .points_service_payment import uses_native_payment, verify_native_split
    native = uses_native_payment(order)
    if native:
        from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
        sources = {kind: convert_coin_units(amount, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                   for kind, amount in sources.items()}
    ordered_shares = [shares[segment.provider_account_id] for segment in segments]
    plan = plan_points_funding(deal_units=receipt.deal_units, point_discount_units=receipt.discount_units,
                               shares=ordered_shares, order=order,
                               principal_units=sources.get('PREPAID', 0), gift_units=sources.get('GIFT', 0),
                               compensation_units=sources.get('COMPENSATION', 0),
                               provider_basis_units=order.original_amount if native else None)
    from .referral import terms
    if terms(order, payment=receipt.payment) and order.inviter_commission != plan.inviter_income_units:
        raise PointsFundingPlanError('积分推荐佣金与原付款不一致')
    if native:
        split = verify_native_split(order, receipt, assignments[0], ordered_shares[0].provider_income)
        if maturing_waiver and maturing_waiver['refund_amount']:
            from .points_refunded_funding import verified_waiver_funding

            refund = order.refund_records.get()
            cash = verified_waiver_funding(refund, refund.points_refund, maturing_waiver)
            return replace(plan, customer_coin_units=cash.net_coin_units, principal_units=cash.net_principal_units,
                           provider_income_units=cash.provider_income_units, net_store_margin_units=cash.store_income_units,
                           inviter_base_units=cash.inviter_base_units, store_income_units=cash.store_income_units,
                           wallet_provider_income=maturing_waiver['pending_remaining'],
                           wallet_store_income=split['store_income'])
        return replace(plan, wallet_provider_income=split['provider_income'], wallet_store_income=split['store_income'])
    return plan


def verified_person_income(order_id, account_id, *, allow_finalized=False):
    """Return one assigned provider's verified estimate, never a paid receipt."""
    from club_accounts.models import LegacyAccountMap
    from stores.db import transaction
    from .models import OrderProvider, OrderSegmentFinancialSnapshot
    if type(account_id) is not int or account_id <= 0:
        raise PointsFundingPlanError('陪玩账号无效')
    with transaction.atomic():
        plan_verified_order(order_id, allow_finalized=allow_finalized)
        assignment = OrderProvider.objects.filter(order_id=order_id, provider_account_id=account_id,
                                                  released_at__isnull=True).first()
        if (not assignment or not assignment.provider_id or not LegacyAccountMap.objects.filter(
                account_id=account_id, legacy_user_id=assignment.provider_id).exists()):
            raise PointsFundingPlanError('陪玩身份待核对')
        snapshot = OrderSegmentFinancialSnapshot.objects.filter(
            segment__attribution__order_id=order_id, segment__provider_account_id=account_id,
            segment__released_at__isnull=True).first()
        if not snapshot:
            raise PointsFundingPlanError('陪玩收益快照待核对')
        return snapshot.income_at_entry
