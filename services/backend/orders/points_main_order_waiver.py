"""Verify first SA07 refunds of completed, assigned points orders."""
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import Order, OrderPointsFundingAllocation, OrderPointsSettlement, OrderPrestartHandoff
from .points_service_payment import MARKER, verify_original_payment
from .segment_financial_capture import verified_points_shares


POINTS_PROOF = 'main_order_points_waiver_v1'
POINTS_BASIS = 'points_basis'
FULL_EQUIVALENT = 'full_waiver_equivalent_amount'
PARTIAL_EQUIVALENT = 'partial_waiver_equivalent_amount'


def partial_waiver_proof(refund):
    from .main_order_waiver import waiver_evidence

    proof = waiver_evidence(refund)
    if proof and POINTS_PROOF in refund.benefit_effects and PARTIAL_EQUIVALENT in proof:
        return proof
    return None


def maturing_refund_assets():
    return Q(points_refund__is_final=False) & (
        Q(amount=0, customer_transaction__isnull=True, points_refund__coin_units=0)
        | Q(amount__gt=0, customer_transaction__isnull=False, points_refund__coin_units__gt=0))


def maturing_waiver_candidates(order):
    return order.refund_records.filter(maturing_refund_assets(),
        **{f'benefit_effects__{POINTS_PROOF}__has_key': PARTIAL_EQUIVALENT})


def _check_maturing_assets(proof):
    if (proof['coin_units_per_coin'] != COIN_HUNDREDTHS
            or not (proof['refund_amount'] or proof['returned_points_hundredths'])
            or proof['pending_deduction'] != proof['refund_amount']
            or proof['wallet_deduction'] or proof['deposit_deduction'] or proof['rounding_to_store']):
        raise ValueError('积分部分免单的实退与未付承担不支持到账')


def verified_maturing_waiver(order):
    """Verify the original approval, actual points return and reusable receipt."""
    from wallet.models import IdempotencyKey
    from .main_order_waiver import SCOPE, verify_posted_waiver

    if order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED:
        return None
    refund = maturing_waiver_candidates(order).first()
    if not refund:
        return None
    try:
        verify_posted_waiver(refund)
        proof = partial_waiver_proof(refund)
        receipt = IdempotencyKey.objects.get(account_id=refund.operator_account_id,
            request_id=refund.client_request_id, scope=SCOPE)
        if (not proof or receipt.request_fingerprint != refund.request_fingerprint
                or receipt.response != {**proof, 'status': 'POSTED', 'refund_id': refund.pk}):
            raise ValueError('积分部分免单原号待核对')
        _check_maturing_assets(proof)
        if refund.amount:
            from .points_refunded_funding import verified_waiver_funding
            verified_waiver_funding(refund, refund.points_refund, proof)
    except (ValueError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise ValidationError('积分部分免单凭证待核对') from exc
    return proof


def original_basis(order, share, receipt, *, settled_partial_waiver=False):
    """Return original facts common to approval, recovery and read-only verification."""
    from engagement.models import ConsumptionConfirmation, LicenseConsumptionPointsDecision, PointLedger

    try:
        attribution = order.original_attribution
        coverage = attribution.financial_coverage
        segment = attribution.segments.get()
        snapshot = segment.financial_snapshot
    except (ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise ValidationError('积分免单缺少唯一原履约或待结收益凭证') from exc
    payment = receipt.payment
    units = verify_original_payment(order, receipt)
    sources = list(order.funding_allocations.select_related('lot').order_by('pk'))
    if (order.status != Order.Status.COMPLETED
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.dispatch_route != Order.DispatchRoute.PUBLIC or order.requires_boss_selection
            or order.escort_mode != Order.EscortMode.SINGLE or order.required_provider_count != 1
            or order.is_gift_snapshot or order.source_order_id or order.experience_kind
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.promotion_id
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.commission_allocation_pending or order.consumption_confirmed_at or order.funding_benefits_resolved_at
            or ConsumptionConfirmation.objects.filter(order=order).exists()
            or LicenseConsumptionPointsDecision.objects.filter(order=order).exists()
            or PointLedger.objects.filter(
                Q(order=order, kind='CONSUMPTION') | Q(event_key=f'order:{order.pk}:points')).exists()
            or hasattr(order, 'reservation') or hasattr(order, 'platform_subsidy') or hasattr(order, 'direct_payment')
            or order.used_coupons.exists() or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or (not settled_partial_waiver and OrderPointsSettlement.objects.filter(order=order).exists())
            or OrderPointsFundingAllocation.objects.filter(redemption=receipt).exists()
            or OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            or not isinstance(order.funding_terms, dict) or order.funding_terms.get(MARKER) != {'receipt_id': receipt.pk}
            or receipt.order_id != order.pk or not 0 < receipt.paid_units == order.amount < receipt.deal_units
            or not receipt.points_hundredths or receipt.deal_units != order.original_amount
            or not order.in_service_at or not order.completed_at or not segment.started_at
            or not max(payment.created_at, receipt.ledger.created_at) <= order.in_service_at <= order.completed_at
            or not payment.created_at <= segment.started_at <= order.completed_at
            or order.status_logs.filter(action__in=('GRAB', 'TRANSFER')).exists()
            or not order.status_logs.filter(action='START', to_status=Order.Status.IN_SERVICE).exists()
            or not order.status_logs.filter(action='COMPLETE', to_status=Order.Status.COMPLETED).exists()
            or attribution.status != 'ACTIVE' or attribution.original_amount != receipt.deal_units
            or attribution.rounding_surplus
            or (coverage.status, coverage.source, coverage.deal_amount) != ('ACTIVE', 'WALLET_POINTS', receipt.deal_units)
            or not share or not share.provider_account_id or not share.provider_id or not share.provider_business_cycle
            or share.order_id != order.pk or share.released_at or share.settled_at or order.providers.count() != 1
            or (share.provider_account_id, share.provider_id) != (order.provider_account_id, order.provider_id)
            or segment.released_at or segment.original_share != receipt.deal_units
            or (segment.provider_account_id, segment.provider_business_cycle)
               != (share.provider_account_id, share.provider_business_cycle)
            or not sources or any(row.kind != 'PREPAID' or row.lot.coin_units_per_coin != units for row in sources)):
        raise ValidationError('积分免单的原付款或履约凭证待核对')
    expected = verified_points_shares(order, [share], [segment], receipt)[segment.provider_account_id]
    if (snapshot.retained_basis is not None
            or (snapshot.incoming_basis, snapshot.commission_type, snapshot.commission_rate,
                snapshot.commission_fixed, snapshot.income_at_entry) !=
               (expected.settlement_base, expected.commission_type, expected.commission_rate,
                expected.commission_fixed, expected.provider_income)
            or snapshot.game_commission_snapshot != share.game_commission_snapshot
            or snapshot.commission_source != order.commission_source
            or snapshot.fixed_rule_total != (order.commission_fixed if expected.commission_type == 'FIXED' else None)
            or not 0 <= expected.provider_income <= receipt.paid_units):
        raise ValidationError('积分免单的原待结收益待核对')
    pending = convert_coin_units(snapshot.income_at_entry, LEGACY_COIN_UNITS, units)
    if units != LEGACY_COIN_UNITS:
        from .points_service_payment import verify_native_split

        pending = verify_native_split(order, receipt, share, snapshot.income_at_entry)['provider_income']
    return {'redemption_id': receipt.pk, 'points_ledger_id': receipt.ledger_id,
            'equivalent_units': receipt.deal_units, 'points_hundredths': receipt.points_hundredths,
            'points_config_version': receipt.config_version, 'group_coin_units': receipt.group_coin_units,
            'group_points_hundredths': receipt.group_points_hundredths,
            'segment_id': segment.pk, 'snapshot_id': snapshot.pk, 'pending_income': pending,
            'sources': [[row.pk, row.lot_id, row.amount] for row in sources]}


def initial_basis(order, share, *, equivalent, lock):
    from .points_service_refund import _plan

    receipt, assets, sources = _plan(order, None, equivalent, lock=lock)
    require_assets(receipt, assets, sources)
    return original_basis(order, share, receipt), assets


def require_assets(receipt, assets, sources):
    if (sources.prepaid_units != assets.coin_units or not (assets.coin_units or assets.point_hundredths)):
        raise ValidationError('积分免单的实退资产待核对')
    if (assets.is_final and (assets.coin_units, assets.point_hundredths, sources.prepaid_units) !=
            (receipt.paid_units, receipt.points_hundredths, receipt.paid_units)):
        raise ValidationError('积分主单首次全免须按原付款退清本金和积分')


def verify_equivalent(original, approval, result):
    field = PARTIAL_EQUIVALENT if PARTIAL_EQUIVALENT in approval else FULL_EQUIVALENT
    other = FULL_EQUIVALENT if field == PARTIAL_EQUIVALENT else PARTIAL_EQUIVALENT
    amounts = []
    for record, unit_field in ((approval, 'approved_coin_units_per_coin'), (result, 'coin_units_per_coin')):
        units = record.get(unit_field)
        amount = record.get(field)
        if units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or type(amount) is not int or other in record:
            raise ValidationError('积分免单成交等值与原付款不符')
        amounts.append(convert_coin_units(amount, units, LEGACY_COIN_UNITS))
    equivalent, actual = amounts
    if (equivalent != actual or (field == FULL_EQUIVALENT and equivalent != original)
            or (field == PARTIAL_EQUIVALENT and not 0 < equivalent < original)):
        raise ValidationError('积分免单成交等值与原付款不符')
    return equivalent


def verify_case_scope(case, share, basis):
    if (case.affected_segment_ids not in (None, [], [basis['segment_id']])
            or case.affected_provider_account_ids not in (None, [], [share.provider_account_id])):
        raise ValidationError('积分免单售后范围与原履约待核对')


def posting_units(refund, order, receipt, wallet, assets, sources, *, equivalent, clock):
    from .main_order_waiver import _verified_approval, waiver_evidence

    data = waiver_evidence(refund)
    if (POINTS_PROOF not in refund.benefit_effects or not data
            or refund.created_at != clock.at or order.settled_at or order.refunded_at
            or order.payment_status != Order.PaymentStatus.PAID
            or refund.customer_transaction_id or receipt.payment.wallet_id != wallet.pk
            or not wallet.is_active or wallet.coin_units_per_coin != receipt.payment.coin_units_per_coin):
        raise ValidationError('积分免单原批准或当前钱包待核对')
    require_assets(receipt, assets, sources)
    approval, case = _verified_approval(refund, data)
    share = order.providers.filter(pk=approval.get('assignment_id')).first()
    basis = original_basis(order, share, receipt)
    verify_case_scope(case, share, basis)
    approved_equivalent = verify_equivalent(basis['equivalent_units'], approval, data)
    if (case.status != 'OPEN' or case.resolved_at or approval.get(POINTS_BASIS) != basis
            or data.get(POINTS_BASIS) != basis or data.get('coin_units_per_coin') != wallet.coin_units_per_coin
            or approval.get('payment_id') != receipt.payment_id or data.get('payment_id') != receipt.payment_id
            or approved_equivalent != equivalent or assets.is_final != (PARTIAL_EQUIVALENT not in data)):
        raise ValidationError('积分免单原批准与原付款待核对')
    return wallet.coin_units_per_coin


def verify_asset_link(order, receipt, row):
    """Bind the dual-asset history entry to the same refund and original clock."""
    from engagement.models import PointLedger
    from .main_order_waiver import waiver_evidence

    refund, credit, ledger = row.refund, row.coin_transaction, row.points_ledger
    proof = waiver_evidence(refund)
    partial = proof and PARTIAL_EQUIVALENT in proof
    expected_status = Order.PaymentStatus.PARTIALLY_REFUNDED if partial else Order.PaymentStatus.REFUNDED
    field = PARTIAL_EQUIVALENT if partial else FULL_EQUIVALENT
    units = receipt.payment.coin_units_per_coin
    if partial:
        clock_valid = not order.settled_at or (
            refund.created_at < order.settled_at
            and order.refund_records.filter(maturing_refund_assets(), pk=refund.pk).exists()
            and OrderPointsSettlement.objects.filter(
                order=order, redemption=receipt, finalized_at=order.settled_at).exists())
    else:
        clock_valid = order.settled_at == refund.created_at
    if (not proof or refund.customer_transaction_id != row.coin_transaction_id
            or bool(credit) != bool(row.coin_units) or bool(ledger) != bool(row.points_hundredths)
            or not (credit or ledger) or row.is_final != (not partial) or row.created_at != refund.created_at
            or (credit and credit.created_at != refund.created_at) or (ledger and ledger.created_at != refund.created_at)
            or order.refunded_at != refund.created_at or not clock_valid
            or order.status != Order.Status.COMPLETED or order.payment_status != expected_status
            or row.prepaid_units != row.coin_units
            or proof.get(field) != convert_coin_units(row.equivalent_units, LEGACY_COIN_UNITS, units)
            or (proof.get('payment_id'), proof.get('points_refund_id'), proof.get('returned_points_hundredths'))
                != (receipt.payment_id, row.pk, row.points_hundredths)):
        raise ValidationError('积分免单实际返款和返还积分待核对')
    if ledger:
        previous = PointLedger.objects.filter(account_id=ledger.account_id, pk__lt=ledger.pk).order_by(
            '-pk').values_list('balance_after', flat=True).first()
        if (ledger.pk <= receipt.ledger_id or previous is None
                or ledger.balance_after != previous + ledger.amount):
            raise ValidationError('积分免单返还余额与前序积分流水不一致')


def verify_maturing_return_sources(order, row):
    """Match the positive first return to its original points and prepaid source."""
    from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
    from engagement.models import PointLedger
    from wallet.models import Transaction

    redemption = row.redemption.ledger
    before_points = PointLedger.objects.filter(account_id=redemption.account_id, pk__lt=redemption.pk).order_by(
        '-pk').values_list('balance_after', flat=True).first()
    if before_points is None or redemption.balance_after != before_points + redemption.amount:
        raise ValidationError('积分免单原抵扣余额与前序积分流水不一致')
    credit = row.coin_transaction
    prior = credit.wallet.transactions.filter(status=Transaction.Status.SUCCESS, pk__lt=credit.pk).order_by('-pk').first()
    if (not prior or prior.pk < row.redemption.payment_id
            or prior.coin_units_per_coin != COIN_HUNDREDTHS or credit.balance_before != prior.balance_after):
        raise ValidationError('积分免单店币返款与前序钱包流水不一致')
    rows = list(order.funding_allocations.order_by('pk'))
    parts = [RefundablePart(item.pk, item.kind, item.amount, 0) for item in rows]
    try:
        split = plan_refund(parts, credit.amount, units=COIN_HUNDREDTHS)
    except FundingPlanError as exc:
        raise ValidationError('积分免单原本金批次待核对') from exc
    if any(item.refunded_amount != split[item.pk] for item in rows):
        raise ValidationError('积分免单实际返还的本金批次不一致')


def verify_partial_waiver_settlement(refund, receipt, share, proof):
    """Reconcile real arrivals after an eligible first partial waiver."""
    from django.conf import settings
    from wallet.models import Transaction
    from wallet.precise_earnings_deposit import verify_order_deposits
    from .points_settlement import _verify_person
    from .settlement import SettlementError

    order = refund.order
    try:
        settlement = OrderPointsSettlement.objects.get(order=order, redemption=receipt, finalized_at=order.settled_at)
        person = settlement.persons.select_related('report', 'income_transaction__wallet').get()
        snapshot = person.segment.financial_snapshot
        _check_maturing_assets(proof)
        wallet_income = proof['pending_remaining']
        paid, provider = receipt.paid_units, snapshot.income_at_entry
        if refund.amount:
            from .points_refunded_funding import verified_waiver_funding
            cash = verified_waiver_funding(refund, refund.points_refund, proof)
            paid, provider = cash.net_coin_units, cash.provider_income_units
        store_amount = convert_coin_units(paid, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) - wallet_income
        if (snapshot.pk != proof[POINTS_BASIS]['snapshot_id'] or person.settled_at > order.settled_at
                or not order.refunded_at < order.settled_at or order.aftersales.filter(status='OPEN').exists()
                or settlement.funding_uses.exists() or settlement.addon_settlements.exists()
                or settlement.inviter_transaction_id
                or (order.settlement_store_funding, order.settlement_addon_contribution) != (0, 0)
                or (settlement.paid_units, settlement.principal_units, settlement.recovery_units,
                    settlement.gift_units, settlement.compensation_units, settlement.funding_units,
                    settlement.provider_units, settlement.inviter_units, settlement.store_units)
                   != (paid, paid, 0, 0, 0, 0, provider, 0, paid - provider)):
            raise ValueError('积分部分免单到账快照待核对')
        _verify_person(order, person, snapshot, share, wallet_income=wallet_income)
        income = person.income_transaction
        if income and income.created_at != person.settled_at:
            raise ValueError('积分部分免单陪玩到账时间与结算凭证不一致')
        shop = settlement.store_transaction
        if (bool(shop) != bool(store_amount) or (shop and (
                shop.order_id != order.pk or shop.tx_type != Transaction.TxType.SHOP_INCOME
                or shop.status != Transaction.Status.SUCCESS or shop.coin_units_per_coin != COIN_HUNDREDTHS
                or shop.amount != store_amount or shop.created_at != order.settled_at or shop.wallet.account_id
                or not shop.wallet.user_id or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or shop.balance_after != shop.balance_before + shop.amount or shop.reversal_of_id
                or shop.reversals.exists()))):
            raise ValueError('积分部分免单门店到账待核对')
        income_cycles = {person.income_transaction_id: share.provider_business_cycle} if person.income_transaction_id else {}
        verify_order_deposits(order, income_cycles=income_cycles)
        return set(income_cycles) | ({shop.pk} if shop else set())
    except (ObjectDoesNotExist, MultipleObjectsReturned, SettlementError) as exc:
        raise ValueError('积分部分免单原到账凭证待核对') from exc
