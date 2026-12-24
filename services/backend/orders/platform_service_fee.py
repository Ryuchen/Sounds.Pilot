"""D207 accrual for verified, independently paid service settlements."""
from django.conf import settings
from django.db import DatabaseError, InterfaceError, transaction as directory_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from console.permissions import HasConsolePerm, IsConsoleUser
from stores.context import current_database, current_store
from stores.license_status import continuous_renewal_terms, status_for_store
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .addon_payment_models import OrderAddonPayment
from .models import Order, OrderOriginalShareTransfer, OrderPrestartHandoff, OrderStatusLog, PlatformServiceFeeAccrual
from .settlement import SettlementError


RATE_BPS = 100
LEGACY_POLICY_VERSION = 'SA01_ORIGINAL_PRICE_V1'
POLICY_VERSION = 'SA01_ORIGINAL_PRICE_V2'
SUPPORTED_POLICY_VERSIONS = (LEGACY_POLICY_VERSION, POLICY_VERSION)


def fee_hundredths(original_hundredths, rate_bps=RATE_BPS):
    amount, remainder = divmod(original_hundredths * rate_bps, 10_000)
    if remainder:
        raise ValueError('平台服务费需要超过两位小数，须先核对精度')
    return amount


def whole_coins(hundredths):
    return hundredths // COIN_HUNDREDTHS if hundredths is not None else None


def _authorization(store, payment, settled_at):
    try:
        with directory_transaction.atomic(using='default'):
            decision = status_for_store(store, now=settled_at)
            terms = decision['current']
            if decision['status'] != 'ACTIVE' or not terms:
                return {}, 'LICENSE_UNCONFIRMED'
            effective_at = parse_datetime(terms['effective_at'])
            if effective_at is None or timezone.is_naive(effective_at):
                return {}, 'LICENSE_UNCONFIRMED'
            if payment.created_at > settled_at:
                return terms, 'PAYMENT_OUTSIDE_LICENSE'
            same_grant = payment.created_at >= effective_at
            if same_grant and terms['kind'] != 'RENEW':
                return terms, ''
            history = continuous_renewal_terms(store, paid_at=payment.created_at, settled_at=settled_at,
                                               settlement_terms=terms)
            if same_grant:
                return (terms, '') if history == [terms] else (terms, 'LICENSE_UNCONFIRMED')
            if not history or len(history) < 2:
                return terms, 'PAYMENT_OUTSIDE_LICENSE'
            evidence = {**history[0], 'settlement_license': history[-1]}
            if len(history) > 2:
                evidence['intermediate_renewals'] = history[1:-1]
            return evidence, ''
    except (DatabaseError, InterfaceError):
        return {}, 'LICENSE_UNAVAILABLE'
    except (KeyError, TypeError, ValueError):
        return {}, 'LICENSE_UNCONFIRMED'


def _accrue(store, order, payment, settled_at, *, original, net_original, addon_settlement=None, cancellation_refund=None):
    source = {'payment': payment} if isinstance(payment, Transaction) else {'card_payment': payment}
    prior = PlatformServiceFeeAccrual.objects.filter(**source).first()
    if prior:
        if (prior.order_id != order.pk or prior.settled_at != settled_at
                or prior.addon_settlement_id != getattr(addon_settlement, 'pk', None)
                or prior.cancellation_refund_id != getattr(cancellation_refund, 'pk', None)):
            raise SettlementError('原付款已有平台服务费凭证，须核对结算记录')
        return

    amount = None
    terms = {}
    settlement_license_reference = ''
    status = PlatformServiceFeeAccrual.Status.REVIEW
    reason = ''
    if original is None:
        reason = 'ORIGINAL_PRICE_UNVERIFIED'
    elif net_original is None:
        reason = 'REFUND_BASIS_UNVERIFIED'
    elif net_original == 0:
        status, amount = PlatformServiceFeeAccrual.Status.NOT_DUE, 0
    else:
        terms, reason = _authorization(store, payment, settled_at)
        if not reason:
            from .platform_service_fee_evidence import signed_license_terms

            try:
                amount = fee_hundredths(net_original)
            except ValueError:
                reason = 'FEE_PRECISION_UNVERIFIED'
            else:
                settlement_license_reference = terms.get('settlement_license', terms)['id']
                terms = signed_license_terms(store.slug, order.pk, payment, settled_at, terms)
                status = PlatformServiceFeeAccrual.Status.ACCRUED

    PlatformServiceFeeAccrual.objects.create(order=order, **source, addon_settlement=addon_settlement,
        cancellation_refund=cancellation_refund,
        original_coin_hundredths=original, net_original_coin_hundredths=net_original,
        fee_coin_hundredths=amount, rate_bps=RATE_BPS,
        policy_version=POLICY_VERSION, settled_at=settled_at, recorded_at=timezone.now(), license_reference=terms.get('id', ''),
        settlement_license_reference=settlement_license_reference, license_terms=terms, status=status, review_reason=reason)


def _addon_basis(payment, settled_at):
    from .addon_refund import _execution_receipt

    intent = payment.intent
    original = intent.unit_price * intent.quantity
    debit = payment.buyer_transaction
    if (not 0 < original == intent.amount or not payment.matches_buyer_debit_amount()
            or debit.created_at > settled_at or debit.order_id is not None
            or debit.tx_type != Transaction.TxType.PAY or debit.status != Transaction.Status.SUCCESS
            or debit.wallet.account_id != intent.buyer_id or debit.operator_account_id != payment.operator_id
            or debit.balance_after != debit.balance_before + debit.amount
            or debit.reversal_of_id or debit.reversals.exists()):
        return None, None
    gross = convert_coin_units(original, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    refunds = payment.refund_records.select_related('proposal', 'buyer_transaction')
    returned = 0
    for refund in refunds:
        credit = refund.buyer_transaction
        if credit.created_at > settled_at and refund.created_at > settled_at:
            continue
        if credit.created_at > settled_at or refund.created_at > settled_at:
            return gross, None
        if not _execution_receipt(refund.proposal, refund, verify_payment=False):
            return gross, None
        returned += convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)
    return gross, gross - returned if 0 <= returned <= gross else None


def _original_order_basis(order, *, deal_units=None):
    original = order.original_amount
    quantity = order.game_rounds
    reservation = getattr(order, 'reservation', None)
    if reservation:
        from .early_completion_hours import HOURLY_UNITS

        if order.price_unit_snapshot in HOURLY_UNITS:
            quantity, remainder = divmod(reservation.duration_minutes, 60)
            if remainder or quantity <= 0:
                return None
    if deal_units is None:
        deal_units = order.amount
    unit_total = order.unit_price_snapshot * quantity
    original_totals = {unit_total}
    if order.required_provider_count == 2:
        snapshot = order.gameplay_snapshot
        if not isinstance(snapshot, dict):
            return None
        billed = snapshot.get('billing_provider_count')
        if billed is None:
            # Non-gameplay packages have no billed headcount snapshot. The
            # frozen package price and original debit still prove the total.
            original_totals.add(2 * unit_total)
        elif type(billed) is int and billed in (1, 2):
            original_totals = {billed * unit_total}
        else:
            return None
    if (original <= 0 or original not in original_totals
            or original - order.boss_discount - order.promo_discount - order.coupon_discount != deal_units):
        return None
    return convert_coin_units(original, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _supported_solo_payment(order, *, hourly_return=False):
    return not (order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or order.is_gift_snapshot or order.experience_kind or order.source_order_id
            or (hasattr(order, 'reservation') and not hourly_return)
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())


def team_fee_proof_required(order, payment):
    if order.required_provider_count == 2 or order.escort_mode == order.EscortMode.DOUBLE:
        return True
    from .precise_settlement_models import OrderPreciseSettlementShare

    return OrderPreciseSettlementShare.objects.filter(
        settlement__order=order, settlement__payment=payment,
        settlement__coin_units_per_coin=COIN_HUNDREDTHS, version=0).order_by('pk')[1:2].exists()


def verify_team_fee_settlement(order, payment, settled_at, *, team_period_end=None):
    """Require the original payment and both settled shares of a precise team order."""
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from engagement.selected_funding_precision import verify_sources
    from .precise_addon import team_addons_supported
    from .precise_settlement import legacy_wallet_conversion_supported, verify_plan
    from .staff_grab_funding import marked

    staff_team = marked(order)
    if (order.required_provider_count != 2 or (order.funding_terms is not None and not staff_team)
            or payment.coin_units_per_coin != COIN_HUNDREDTHS or payment.order_id != order.pk
            or not settled_at or settled_at != order.settled_at or hasattr(order, 'reservation')
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        return False
    plan = getattr(order, 'precise_settlement', None)
    assignments = list(order.providers.order_by('pk'))
    if (not plan or plan.payment_id != payment.pk or plan.finalized_at != settled_at
            or not (legacy_wallet_conversion_supported(order, assignments)
                    or (team_addons_supported(order, plan) and plan.addon_settlements.exists()))):
        return False
    try:
        if staff_team:
            verify_sources(order, payment)
        else:
            snapshot = verify_default_principal_posting(order, payment.wallet)
            sources = verified_sources(order, snapshot, lock=False)
            if any(row.kind != 'PREPAID' or row.refunded_amount for row in sources):
                return False
        verify_plan(order, plan, assignments, team_period_end=team_period_end)
    except (SettlementError, ValidationError, ValueError):
        return False
    return True


def _verified_selected_funding_fee(order, payment, settled_at):
    from engagement.selected_funding_precision import uses_precise_funding
    from .precise_settlement import _principal_available, verify_plan
    from .precise_settlement_models import OrderPreciseSettlement
    from .staff_grab_funding import marked

    if not uses_precise_funding(order) or not _supported_solo_payment(order) or order.refund_records.exists():
        return False
    plan = OrderPreciseSettlement.objects.filter(order=order, payment=payment, finalized_at=settled_at).first()
    if not plan or not settled_at or order.settled_at != settled_at:
        return False
    try:
        if _principal_available(order, payment, -payment.amount) != -payment.amount and not marked(order):
            return False
        verify_plan(order, plan, list(order.providers.order_by('pk')))
    except (SettlementError, ValidationError, ValueError):
        return False
    return True


def record_at_settlement(order, payment, settled_at, *, addon_settlements=(), prior_refunds=()):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    from .early_completion_hours import is_hourly_refund

    store = current_store()
    hourly_return = len(prior_refunds) == 1 and is_hourly_refund(prior_refunds[0])
    plan = getattr(order, 'precise_settlement', None)
    from .precise_addon import team_addons_supported
    from .staff_grab_funding import marked

    team = plan and team_addons_supported(order, plan)
    discount = plan and plan.discount_terms is not None
    if (not store or order._state.db != current_database() or payment.reversals.exists()
            or (order.funding_terms is not None and not prior_refunds and not discount
                and not (order.required_provider_count == 2 and marked(order))
                and not _verified_selected_funding_fee(order, payment, settled_at))):
        return
    if not _supported_solo_payment(order, hourly_return=hourly_return):
        if addon_settlements or not team_fee_proof_required(order, payment):
            return
        if not prior_refunds and not verify_team_fee_settlement(order, payment, settled_at):
            return
    paid_addons = set(OrderAddonPayment.objects.filter(intent__order=order).values_list('pk', flat=True))
    if addon_settlements:
        if (len(addon_settlements) != len(paid_addons)
                or {row.payment_id for row in addon_settlements} != paid_addons
                or any(row.settled_at != settled_at or not row.precise_settlement_id
                       or row.precise_settlement.payment_id != payment.pk for row in addon_settlements)):
            raise SettlementError('加购平台服务费的原付款和结算待核对')
    elif paid_addons and not team:
        return

    original = _original_order_basis(order)
    net = original
    if prior_refunds or discount:
        from .platform_service_fee_refunds import primary_cash_basis

        if original is not None:
            try:
                net = primary_cash_basis(payment, settled_at, original, prior_refunds)
            except (SettlementError, ValidationError, ValueError):
                net = None
    _accrue(store, order, payment, settled_at, original=original, net_original=net)
    for addon_settlement in addon_settlements:
        addon = addon_settlement.payment
        original, net = _addon_basis(addon, settled_at)
        _accrue(store, order, addon.buyer_transaction, settled_at, original=original, net_original=net,
                addon_settlement=addon_settlement)


def record_team_addon_fee(order, settlement):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    store = current_store()
    if not store or order._state.db != current_database():
        return
    payment = settlement.payment
    original, net = _addon_basis(payment, settlement.settled_at)
    _accrue(store, order, payment.buyer_transaction, settlement.settled_at,
            original=original, net_original=net, addon_settlement=settlement)


def _original_cash_payment(order):
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
                                              reversal_of__isnull=True).select_related('wallet')[:2])
    if len(payments) != 1:
        return None
    payment = payments[0]
    if (payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.amount != -order.amount
            or payment.amount >= 0 or payment.wallet.account_id != order.customer_account_id
            or payment.wallet.user_id != order.customer_id or payment.reversals.exists()
            or payment.balance_after != payment.balance_before + payment.amount):
        return None
    return payment


def record_negotiated_fees(order, *, link=None):
    from .platform_service_fee_refunds import negotiated_basis

    store = current_store()
    payment = _original_cash_payment(order)
    gross = _original_order_basis(order)
    if not store or order._state.db != current_database() or not payment or not gross:
        raise SettlementError('协商平台费原付款待核对')
    try:
        net = negotiated_basis(order, link, payment, gross, list(order.refund_records.all()))
    except (ValidationError, ValueError) as exc:
        raise SettlementError('协商平台费凭证待核对') from exc
    addons = OrderAddonPayment.objects.filter(intent__order=order).select_related(
        'intent', 'buyer_transaction__wallet').order_by('pk')
    if not _record_funded_fees(store, order, order.points_settlement, addons, payment, gross, net):
        raise SettlementError('协商平台费加购凭证待核对')


def record_funded_at_settlement(order, settlement):
    if (not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED or settlement.redemption_id
            or settlement.order_id != order.pk or settlement.finalized_at != order.settled_at
            or not order.settled_at or not _supported_solo_payment(order) or order.refund_records.exists()):
        return
    store = current_store()
    if not store or order._state.db != current_database():
        return
    addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                  .select_related('intent', 'buyer_transaction__wallet').order_by('pk'))
    payment = _original_cash_payment(order)
    if payment is None or not verify_funded_settlement(order, payment, settlement, addons):
        return
    original = _original_order_basis(order)
    _record_funded_fees(store, order, settlement, addons, payment, original, original)


def _record_funded_fees(store, order, settlement, addons, payment, gross, retained):
    settled_at = order.settled_at
    receipts = {row.payment_id: row for row in settlement.addon_settlements.all()}
    bases = [(addon, *_addon_basis(addon, settled_at)) for addon in addons]
    if any(net is None or (addon.pk not in receipts and net != 0) for addon, _, net in bases):
        return False
    _accrue(store, order, payment, settled_at, original=gross, net_original=retained)
    for addon, original, net in bases:
        _accrue(store, order, addon.buyer_transaction, settled_at, original=original, net_original=net,
                addon_settlement=receipts.get(addon.pk))
    return True


def verify_funded_settlement(origin, payment, plan, addons):
    from stores.db import transaction
    from .addon_funding import AddonFundingPart
    from .addon_handover import current_responsibilities
    from .addon_payment import verify_order_debit_links
    from .addon_settlement import verify_addon_records
    from .financial_lock import lock_existing_order_money
    from .models import OrderSegmentFinancialSnapshot
    from .points_settlement import _verify_person, verified_order_settlement_display

    if not addons:
        from .referral import terms
        try:
            frozen = terms(origin, payment=payment)
        except ValidationError:
            return False
        return bool(frozen and frozen['platform_before'] and plan.inviter_transaction_id
                    and verified_order_settlement_display(origin) == 'SETTLED')
    if any(addon.coin_units_per_coin != LEGACY_COIN_UNITS for addon in addons):
        return False
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=origin.pk)
            lock_existing_order_money()
            if (order.settled_at != plan.finalized_at or not _supported_solo_payment(order)
                    or order.refund_records.filter(created_at__lte=plan.finalized_at).exists()
                    or set(OrderAddonPayment.objects.filter(intent__order=order).values_list('pk', flat=True))
                       != {addon.pk for addon in addons}
                    or any(addon.handovers.exists() for addon in addons)):
                return False
            verify_order_debit_links(order, table_exists=True, lock=True)
            parts = []
            for addon in addons:
                _, shares = current_responsibilities(addon, before=plan.finalized_at)
                parts.extend(AddonFundingPart(addon.pk, row['provider_id'], row['segment_id'], row['income'])
                             for row in shares)
            persons = list(plan.persons.select_related('report', 'income_transaction__wallet')[:2])
            if len(persons) != 1:
                return False
            person = persons[0]
            snapshot = OrderSegmentFinancialSnapshot.objects.filter(segment_id=person.segment_id,
                segment__attribution__order=order).first()
            assignments = list(order.providers.filter(provider_account_id=order.provider_account_id,
                provider_id=order.provider_id, released_at__isnull=True)[:2])
            if not snapshot or len(assignments) != 1 or person.settled_at != plan.finalized_at:
                return False
            main_deduction = sum(order.addon_refunds.filter(created_at__lt=plan.finalized_at).values_list(
                'main_pending_deduction', flat=True))
            _verify_person(order, person, snapshot, assignments[0], deduction=main_deduction)
            if verify_addon_records(order, plan, parts, persons) != {
                    (part.payment_id, part.segment_id) for part in parts}:
                return False
            linked = set(plan.addon_settlements.exclude(income_transaction=None)
                         .values_list('income_transaction_id', flat=True))
            actual = set(order.transactions.filter(tx_type=Transaction.TxType.INCOME,
                status=Transaction.Status.SUCCESS, remark__startswith=f'订单收入：{order.order_no} 加购 ')
                .values_list('pk', flat=True))
            return actual == linked and verified_order_settlement_display(order) == 'SETTLED'
    except (SettlementError, ValidationError, ValueError):
        return False


def _team_addon_fee_scope(order, plan, fees, *, start=None, end=None):
    from .precise_addon_store_funding import verify_main_payment
    from .precise_settlement import verify_plan

    try:
        finalized_at = plan.finalized_at
        if order.refund_records.exists():
            from .precise_negotiation import settled_refund_evidence

            share = settled_refund_evidence(order, team_period_end=end)
            if not share or not (share.execution.proposal.precise_basis.get('team') or {}).get('retained_addon'):
                return False
            finalized_at = share.execution.finalized_at
        else:
            verify_main_payment(order, plan)
            verify_plan(order, plan, list(order.providers.order_by('pk')), team_period_end=end)
        settlements = plan.addon_settlements.select_related('payment__buyer_transaction')
        if start is not None:
            settlements = settlements.filter(settled_at__gte=start, settled_at__lt=end)
        expected = {row.payment.buyer_transaction_id: (row, row.settled_at) for row in settlements}
        if finalized_at and (start is None or start <= finalized_at < end):
            expected[plan.payment_id] = (None, finalized_at)
        if len(fees) != len(expected) or {fee.payment_id for fee in fees} != expected.keys():
            return False
        for fee in fees:
            settlement, settled_at = expected[fee.payment_id]
            if (fee.addon_settlement_id, fee.settled_at) != (getattr(settlement, 'pk', None), settled_at):
                return False
            if settlement is not None:
                original, net = _addon_basis(settlement.payment, settled_at)
                if (original, net) != (fee.original_coin_hundredths, fee.net_original_coin_hundredths):
                    return False
    except (SettlementError, ValidationError, ValueError):
        return False
    return True


def _addon_fee_scope(order, addons, fees, *, mixed_refund_cutoff=None):
    from .addon_payment import verify_receipt
    from .precise_addon import team_addons_supported

    plan = getattr(order, 'precise_settlement', None)
    if plan and team_addons_supported(order, plan):
        return _team_addon_fee_scope(order, plan, fees)
    negotiated = False
    followup = None
    funded = plan is None
    payment_id = plan.payment_id if plan else None
    if plan is None:
        plan = getattr(order, 'points_settlement', None)
        if plan is None:
            return False
        if plan.redemption_id:
            from .platform_service_fee_points import fee_for_settled_points
            from .points_service_payment import uses_native_payment

            payment_id = plan.redemption.payment_id
            main = next((fee for fee in fees if fee.payment_id == payment_id and not fee.addon_settlement_id), None)
            if not uses_native_payment(order) or main is None or fee_for_settled_points(main)[0] is None:
                return False
            funded = False
        else:
            from .platform_service_fee_refunds import funded_followup
            followup = funded_followup(order)
            payment = _original_cash_payment(order)
            negotiated = bool(followup or hasattr(plan, 'ordinary_refund_addon_evidence'))
            if payment is None or (not negotiated and not verify_funded_settlement(order, payment, plan, addons)):
                return False
            payment_id = payment.pk
    else:
        from .precise_settlement import verify_plan

        try:
            verify_plan(order, plan, list(order.providers.order_by('pk')), mixed_refund_cutoff=mixed_refund_cutoff)
        except (SettlementError, ValidationError, ValueError):
            return False
    at = followup.execution.finalized_at if followup else plan.finalized_at
    if not at or at != order.settled_at:
        return False
    settlements = list(plan.addon_settlements.all())
    settlement_ids = {row.payment_id: row.pk for row in settlements
                      if row.settled_at == at or (negotiated and row.settled_at < at)}
    if len(settlement_ids) != len(settlements) or set(settlement_ids) - {addon.pk for addon in addons}:
        return False
    expected = {payment_id: None}
    expected.update({addon.buyer_transaction_id: settlement_ids.get(addon.pk) for addon in addons})
    if ({fee.payment_id: fee.addon_settlement_id for fee in fees} != expected
            or any(fee.settled_at != at for fee in fees)):
        return False
    by_payment = {fee.payment_id: fee for fee in fees}
    for addon in addons:
        fee = by_payment[addon.buyer_transaction_id]
        try:
            verify_receipt(addon, mixed_refund_cutoff=mixed_refund_cutoff)
        except (SettlementError, ValidationError):
            return False
        original, net = _addon_basis(addon, at)
        if addon.pk not in settlement_ids and not (funded and net == 0
                                                   and fee.status == PlatformServiceFeeAccrual.Status.NOT_DUE):
            return False
        recorded_net = fee.net_original_coin_hundredths
        if recorded_net is None and fee.status == PlatformServiceFeeAccrual.Status.ACCRUED:
            recorded_net = fee.original_coin_hundredths  # Accruals before refund basis was saved.
        if (original, net) != (fee.original_coin_hundredths, recorded_net):
            return False
    for fee in fees:
        if fee.status == PlatformServiceFeeAccrual.Status.REVIEW:
            continue
        basis = fee.net_original_coin_hundredths
        if basis is None:
            basis = fee.original_coin_hundredths
        if (fee.policy_version not in SUPPORTED_POLICY_VERSIONS or fee.rate_bps != RATE_BPS or basis is None
                or fee.fee_coin_hundredths is None or fee.fee_coin_hundredths * 10_000 != basis * fee.rate_bps):
            return False
    return True


class PlatformServiceFeeView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = ('order:view', 'order:platform_fee_view')

    def get(self, request, order_id):
        from .platform_service_fee_cancellation import CANCELLATION_MARKER
        from .platform_service_fee_refunds import fee_after_refunds

        if not current_store() or request.account._state.db != current_database():
            raise PermissionDenied('无法核验本店订单服务费查看权限')
        order = get_object_or_404(Order, pk=order_id)
        fees = list(order.platform_service_fees.select_related('payment').order_by('pk'))
        fee = fees[0] if fees else None
        data = {'status': 'UNVERIFIED', 'original_coins': None, 'fee_coins': None}
        amounts = {item.pk: fee_after_refunds(item) for item in fees}
        if fee:
            amount, reason = amounts[fee.pk]
            data = {'status': fee.status if amount is not None else 'REVIEW',
                    'original_coins': whole_coins(fee.original_coin_hundredths),
                    'fee_coins': whole_coins(amount), 'fee_coin_hundredths': amount,
                    'settled_at': fee.settled_at, 'payment_id': fee.payment_id, 'review_reason': reason,
                    'coin_units_per_coin': COIN_HUNDREDTHS}
            if fee.cancellation_refund_id:
                data.update(settled_at=None, refund_id=fee.cancellation_refund_id, refunded_at=fee.settled_at)
        elif order.refund_records.filter(benefit_effects__has_key=CANCELLATION_MARKER).exists():
            data.update(status='REVIEW', fee_coin_hundredths=None, review_reason='CANCELLATION_FEE_UNVERIFIED')
        plan = getattr(order, 'precise_settlement', None)
        posted_addon = bool(plan and plan.addon_settlements.exists())
        addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
            'intent', 'buyer_transaction__wallet')) if fees or posted_addon else []
        if any(item.card_payment_id for item in fees):
            if len(fees) != 1 or addons or posted_addon:
                data = {'status': 'REVIEW', 'fee_coin_hundredths': None, 'fee_coins': None,
                        'review_reason': 'PAYMENT_SCOPE_UNVERIFIED'}
        elif addons or any(item.addon_settlement_id is not None or item.payment.order_id != order.pk for item in fees):
            verified = _addon_fee_scope(order, addons, fees)
            original = (sum(item.original_coin_hundredths for item in fees)
                        if verified and all(item.original_coin_hundredths is not None for item in fees) else None)
            amount = (sum(amount for amount, _ in amounts.values())
                      if verified and all(amount is not None for amount, _ in amounts.values()) else None)
            data.update(status='REVIEW' if amount is None else 'ACCRUED', coin_units_per_coin=COIN_HUNDREDTHS,
                        original_coins=whole_coins(original), original_coin_hundredths=original,
                        fee_coins=whole_coins(amount), fee_coin_hundredths=amount,
                        review_reason=(next((reason for _, reason in amounts.values() if reason), None)
                                       if verified else 'PAYMENT_SCOPE_UNVERIFIED'),
                        items=[{'status': item.status if amounts[item.pk][0] is not None else 'REVIEW',
                                'payment_id': item.payment_id,
                                'addon_settlement_id': item.addon_settlement_id,
                                'original_coin_hundredths': item.original_coin_hundredths,
                                'net_original_coin_hundredths': item.net_original_coin_hundredths,
                                'fee_coin_hundredths': amounts[item.pk][0],
                                'fee_coins': whole_coins(amounts[item.pk][0]), 'settled_at': item.settled_at}
                               for item in fees] if verified else [])
        return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})
