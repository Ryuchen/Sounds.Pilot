"""Isolated reconciliation of a first refund for a transferred points order.

The output is a conditional review only: it neither authorizes a proposal nor
returns assets, debits providers, releases funding or changes any ledger.
"""
from collections import defaultdict
from dataclasses import asdict

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from club_accounts.models import LegacyAccountMap
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import Transaction, Wallet, new_wallet_coin_units
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import AfterSale, Order, OrderParticipationSegment, OrderSegmentSettlementManifest
from .points_checkout import require_isolated_checkout, settlement_enabled
from .points_funding_allocation import PointsFundingAllocationError, plan_release
from .points_funding_evidence import VerifiedTransferFunding, verify_order_funding
from .points_funding_plan import PointsFundingPlanError
from .points_negotiation_preview import funding_after_refund
from .points_service_refund import _plan as payment_refund_plan
from .refund_math import RefundCalculationError, provider_refund_burden
from .settlement import SettlementError
from .verification_cache import with_verification_scope


def funding_coin_units(order):
    try:
        return new_wallet_coin_units(using=order._state.db)
    except ValueError as exc:
        raise ValidationError('本店钱包记账单位待核对') from exc


def agreement_enabled():
    """The transferred-order consent path is restricted to disposable tests."""
    from .points_transfer_refund_access import permits
    if permits(phase='refund'):
        return True
    if not getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_AGREEMENT_TESTING', False):
        return False
    try:
        require_isolated_checkout()
    except ValidationError:
        return False
    from .points_negotiation_preview import agreement_enabled as base_enabled
    return bool(base_enabled() and getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_PREVIEW_TESTING', False))


def agreement_available_for_order(order):
    from .points_transfer_refund_access import permits
    if permits(phase='refund'):
        return permits(order, phase='refund')
    if not agreement_enabled():
        return False
    if getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_INTERNAL_AGREEMENT_TESTING', False):
        return True
    from .points_negotiation_termination import available_for_order
    return available_for_order(order)


def require_preview_scope_locked(order=None):
    from .points_transfer_refund_access import permits
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('积分转单售后范围须在已核验的订单资金事务中确定')
    if permits(order, phase='refund'):
        return
    if not getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_PREVIEW_TESTING', False):
        raise ValidationError('积分转单售后范围须在已核验的订单资金事务中确定')
    require_isolated_checkout()
    if not settlement_enabled():
        raise ValidationError('积分转单售后核对尚未开放')


@with_verification_scope
def preview_locked(case_id, *, refund_equivalent_units):
    from .points_transfer_refund_access import permits
    require_preview_scope_locked()
    formal = permits(phase='refund')
    if type(case_id) is not int or case_id <= 0:
        raise ValidationError('积分转单售后核对尚未开放')
    order_id = AfterSale.objects.filter(pk=case_id).values_list('order_id', flat=True).first()
    if not order_id:
        raise ValidationError('售后记录不存在')
    order = Order.objects.select_for_update().get(pk=order_id)
    if formal and not permits(order, phase='refund'):
        raise ValidationError('转单售后上下文不属于当前订单')
    case = AfterSale.objects.select_for_update().get(pk=case_id, order=order)
    from .financial_lock import lock_order_money
    lock_order_money()
    from .points_receipt_usage import prelock_transfer_refund_receipts, transfer_refund_eligible
    prelock_transfer_refund_receipts(order)
    from .points_native_transfer_refund import applies, preview
    native = applies(order)
    scope = case.affected_provider_account_ids
    selected_segments = set(case.affected_segment_ids or [])
    if (case.status != 'OPEN' or order.status not in ('IN_SERVICE', 'COMPLETED')
            or order.payment_status != 'PAID' or order.refund_records.exists() or order.is_gift_snapshot
            or order.source_order_id or Order.objects.filter(source_order_id=order.pk).exists()
            or not order.in_service_at or not case.created_at or case.created_at < order.in_service_at
            or (not native and case.created_at > timezone.now())
            or case.account_id != order.customer_account_id or not order.customer_id
            or (scope is not None and (not isinstance(scope, list) or not scope
                or any(type(pk) is not int or pk <= 0 for pk in scope)
                or len(set(scope)) != len(scope) or order.customer_account_id in scope))
            or not LegacyAccountMap.objects.filter(account_id=order.customer_account_id,
                                                    legacy_user_id=order.customer_id).exists()):
        raise ValidationError('订单或售后范围尚待核对')
    if order.status == 'COMPLETED':
        from engagement.confirmation import aftersale_deadline
        deadline = aftersale_deadline(order)
        if not deadline or case.created_at >= deadline:
            raise ValidationError('售后申请时间超出订单售后期')
    if native:
        return preview(order, case, refund_equivalent_units)
    other_room_seat = False
    if formal:
        from .points_returned_addon_refund import before_first_main_refund, require_other_seat
        from .points_transfer_refund_access import room_direct_addon_refund
        returned = before_first_main_refund(order)
        if returned:
            if case.addon_payment_id:
                raise ValidationError('请单独登记主服务售后')
            require_other_seat(order, returned, case.affected_segment_ids)
        elif order.required_provider_count == 2:
            addon = room_direct_addon_refund(order)
            if addon and (case.addon_payment_id or len(selected_segments) != 1
                    or not OrderParticipationSegment.objects.filter(pk__in=selected_segments,
                        attribution__order=order, started_at__isnull=False, released_at__isnull=True)
                    .exclude(slot=addon.payment.intent.segment.slot).exists()):
                raise ValidationError('请为另一席选择仍在履约的主服务段')
            other_room_seat = addon is not None
    try:
        funding = verify_order_funding(order.pk, allow_finalized=True, allow_unstarted=True, include_net_allocations=True,
                                       _transfer_refund_usage=transfer_refund_eligible(order))
        receipt, assets, sources = payment_refund_plan(order, None, refund_equivalent_units)
        if not isinstance(funding, VerifiedTransferFunding):
            raise PointsFundingPlanError('缺少逐笔补资分配')
        original = funding.transfer
        release_rows = funding.release_rows()
    except (PointsFundingPlanError, RefundCalculationError) as exc:
        raise ValidationError('付款、转单或补资凭证待核对') from exc
    if other_room_seat and assets.is_final:
        raise ValidationError('另一席仍在履约，本次须为主单部分退款')
    from .models import OrderAddonPayment
    has_paid_addons = OrderAddonPayment.objects.filter(intent__order=order).exists()
    segments = list(OrderParticipationSegment.objects.select_for_update().filter(
        attribution__order=order).select_related('attribution').order_by('pk'))
    if (not segments or segments[0].attribution.original_amount != order.original_amount
            or sum(item.original_share for item in segments) !=
                segments[0].attribution.original_amount + segments[0].attribution.rounding_surplus
            or any(item.started_at and (item.started_at < item.accepted_at or item.started_at > timezone.now()
                or (item.released_at and item.started_at > item.released_at)) for item in segments)):
        raise ValidationError('转单原价份额待核对')
    by_segment = {item.pk: item for item in segments}
    if selected_segments and (not selected_segments.issubset(by_segment)
            or {by_segment[pk].provider_account_id for pk in selected_segments} != set(scope or [])
            or any(not by_segment[pk].started_at for pk in selected_segments)):
        raise ValidationError('所选积分转单履约段与受影响陪玩不一致')
    weights, income = defaultdict(int), defaultdict(int)
    from .addon_main_segment_deduction import verified_deductions
    prior_addon_deductions = verified_deductions(order)
    for segment in segments:
        if segment.started_at and segment.original_share and (not selected_segments or segment.pk in selected_segments):
            weights[segment.provider_account_id] += segment.original_share
    if any(not segment.started_at and segment.original_share > 0
           and (not selected_segments or segment.pk in selected_segments)
           and (scope is None or segment.provider_account_id in scope) for segment in segments):
        raise ValidationError('售后范围包含未开始履约的转入份额，承担规则待确认')
    if scope is None:
        scope = sorted(weights)
    if not scope:
        raise ValidationError('订单没有可核验的实际履约份额')
    for line in original.segments.segments:
        segment = by_segment.get(line.segment_id)
        if not segment or segment.provider_account_id != line.account_id:
            raise ValidationError('转单履约与收益归属待核对')
        if segment.started_at and (not selected_segments or segment.pk in selected_segments):
            remaining = line.income - prior_addon_deductions.get(line.segment_id, 0)
            if remaining < 0:
                raise ValidationError('加购退款已占收益超过该履约段')
            income[line.account_id] += remaining
    if not set(scope).issubset(weights):
        raise ValidationError('受影响陪玩没有可核验的履约份额')
    records = {}
    manifest = OrderSegmentSettlementManifest.objects.select_for_update().filter(order=order).first()
    if manifest:
        if manifest.finalized_at or order.settled_at:
            raise ValidationError('整单已结算，售后凭证待核对')
        from .segment_settlement import _hash, _points_transfer_terms, _terms, _validate_records
        try:
            plan, points_terms = _points_transfer_terms(order)
            terms = _terms(order, plan, points_funding=points_terms)
            if points_terms is None or manifest.plan != terms or manifest.plan_hash != _hash(terms):
                raise SettlementError('逐段资金版本不一致')
            records = _validate_records(order, manifest, plan)
        except SettlementError as exc:
            raise ValidationError('已结算人员或补资凭证待核对') from exc
    elif (order.settled_at or order.providers.filter(settled_at__isnull=False).exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS,
                tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME]).exists()):
        raise ValidationError('订单存在无法归属的收益记录')
    if set(scope).intersection(records):
        raise ValidationError('受影响陪玩收益已结算，请先核对售后时序')
    assignment_rows = list(order.providers.select_for_update())
    assignments = {row.provider_account_id: row for row in assignment_rows}
    profiles = {row.account_id: row for row in EscortProfile.objects.select_for_update().filter(account_id__in=scope)}
    if len(assignments) != len(assignment_rows) or any(pk not in assignments or pk not in profiles
           or profiles[pk].deposit_paid < 0 or profiles[pk].user_id != assignments[pk].provider_id
           or not LegacyAccountMap.objects.filter(account_id=pk, legacy_user_id=assignments[pk].provider_id).exists()
           for pk in scope):
        raise ValidationError('陪玩账号归属待核对')
    try:
        burden = provider_refund_burden(refund_equivalent_units=refund_equivalent_units,
                                        original_price_weights={pk: weights[pk] for pk in scope})
    except RefundCalculationError as exc:
        raise ValidationError(str(exc)) from exc
    recovery_units = funding_coin_units(order)
    terms, recoveries = [], []
    for pk in sorted(scope):
        amount, original_income = burden.amounts[pk], income.get(pk, 0)
        wallets = list(Wallet.objects.select_for_update().filter(
            Q(account_id=pk) | Q(user_id=assignments[pk].provider_id)).order_by('pk'))
        if len(wallets) > 1 or (wallets and (not wallets[0].is_active or wallets[0].balance < 0
                or wallets[0].account_id not in (None, pk)
                or wallets[0].user_id not in (None, assignments[pk].provider_id))):
            raise ValidationError('陪玩钱包归属或余额待核对')
        if wallets and wallets[0].coin_units_per_coin != recovery_units:
            raise ValidationError('陪玩钱包与本店记账单位待核对')
        try:
            paid_deposit = convert_coin_units(profiles[pk].deposit_paid_hundredths, COIN_HUNDREDTHS, recovery_units)
        except ValueError as exc:
            raise ValidationError('陪玩押金与本店记账单位待核对') from exc
        pending = convert_coin_units(min(original_income, amount), LEGACY_COIN_UNITS, recovery_units)
        external = convert_coin_units(max(amount - original_income, 0), LEGACY_COIN_UNITS, recovery_units)
        wallet = min(external, wallets[0].balance if wallets else 0)
        deposit = min(external - wallet, paid_deposit)
        terms.append({'account_id': pk, 'original_income_units': original_income, 'burden_units': amount,
                      'retained_units': max(original_income - amount, 0), 'additional_units': max(amount - original_income, 0)})
        recoveries.append({'account_id': pk, 'pending_units': pending, 'wallet_units': wallet,
                           'deposit_units': deposit, 'shortfall_units': external - wallet - deposit})
    original_funding = original.funding
    post = funding_after_refund(principal_units=original_funding.principal_units, gift_units=original_funding.gift_units,
        compensation_units=original_funding.compensation_units, returned_prepaid_units=sources.prepaid_units,
        returned_gift_units=sources.gift_units, returned_compensation_units=sources.compensation_units,
        provider_income_units=original_funding.provider_income_units,
        pending_deduction_units=sum(row['burden_units'] - row['additional_units'] for row in terms),
        provider_external_units=sum(row['additional_units'] for row in terms),
        order=order, proposed=assets,
        allocated_units=funding.allocated, rounding_reserved_units=burden.rounding_to_store_units)
    if has_paid_addons:
        from .addon_funding_history import combined_at
        from .refunded_addon_funding import combine_refunded_history
        retained = defaultdict(int)
        segment_income = {line.segment_id: line.income for line in original.segments.segments}
        for line in original.segments.segments:
            retained[line.account_id] += line.income
        for term in terms:
            pending = term['burden_units'] - term['additional_units']
            retained[term['account_id']] -= pending
            affected = [line.segment_id for line in original.segments.segments
                        if line.account_id == term['account_id'] and by_segment[line.segment_id].started_at
                        and (not selected_segments or line.segment_id in selected_segments)]
            if pending and len(affected) != 1:
                raise ValidationError('加购退款后的主单扣减须明确唯一履约段')
            if pending:
                segment_income[affected[0]] -= pending
        if any(value < 0 for value in retained.values()):
            raise ValidationError('退款后的逐人收益异常')
        try:
            history = combined_at(order, post, timezone.now(), segment_shares=[
                (line.segment_id, line.account_id, line.basis, line.fee, segment_income[line.segment_id])
                for line in original.segments.segments])
            post = combine_refunded_history(post, history, main_retained_by_account=retained)
        except PointsFundingPlanError as exc:
            raise ValidationError('主单退款与加购历史补资待核对') from exc
    try:
        releases = plan_release(allocations=[(pk, amount, used) for pk, _, amount, used in release_rows],
                                amount=post.release_units)
    except PointsFundingAllocationError as exc:
        raise ValidationError('退款后补资释放测算待核对') from exc
    return {'order_id': order.pk, 'case_id': case.pk, 'redemption_id': receipt.pk,
        'refund_equivalent_units': refund_equivalent_units, 'coin_units': assets.coin_units,
        'points_hundredths': assets.point_hundredths, 'returned_prepaid_units': sources.prepaid_units,
        'returned_gift_units': sources.gift_units, 'returned_compensation_units': sources.compensation_units,
        'is_final': assets.is_final, 'provider_terms': terms, 'provider_recovery_preview': recoveries,
        'provider_recovery_coin_units_per_coin': recovery_units,
        'rounding_to_store_units': burden.rounding_to_store_units, 'original_required_units': funding.required,
        'conditional_funding_if_recovered': asdict(post),
        'conditional_release_parts': [asdict(part) for part in releases],
        'estimated_sufficient': all(not item['shortfall_units'] for item in recoveries),
        'executable': False, 'reason': '仅供核对；转单后的协商退款及收益结算尚未接通'}
