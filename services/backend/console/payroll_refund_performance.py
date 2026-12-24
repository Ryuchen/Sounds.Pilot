"""Payment and refund events for period-correct payroll accounting."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from orders.models import Order, OrderRefund, OrderAddonPayment, OrderAddonRefund, OrderStatusLog
from orders.store_card_evidence import verified_card_refund_posting
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.store_card_payment import is_card_principal_order, verified_original_card_payment
from stores.db import transaction
from .payroll_calculation import month_bounds, raw_to_fen, round_ratio
from .payroll_models import PayrollLock, PayrollRefundPerformanceAdjustment, PayrollRun, SalaryActivity


_CARD_ORDER = Q(order__funding_confirmation__source='CARD_PRINCIPAL') | Q(order__store_card_payment__isnull=False)
_lock_card_refunds = ContextVar('lock_card_refunds', default=True)


@contextmanager
def read_card_refunds_without_locks():
    """Keep the original-card reads within an operating payroll estimate unlocked."""
    token = _lock_card_refunds.set(False)
    try:
        yield
    finally:
        _lock_card_refunds.reset(token)


def card_buyer_checkout_log():
    # Card orders record this buyer CREATE event after debiting the card in the same transaction.
    return OrderStatusLog.objects.filter(
        order_id=OuterRef('pk'), operator_account_id=OuterRef('customer_account_id'),
        action=OrderStatusLog.Action.CREATE, reason='下单', from_status=Order.Status.PENDING,
        to_status=Order.Status.PENDING, created_at__gte=OuterRef('created_at'))


def refund_event_queryset(query, *, addon=False, points_only=None):
    """Select candidates by the actual linked customer credit, then verify it."""
    if addon:
        return query.annotate(payroll_refund_time=F('buyer_transaction__created_at'))
    credit_times = (Case(When(_CARD_ORDER, then=Coalesce('order__refunded_at', 'created_at'))),
                    'customer_transaction__created_at', 'points_refund__coin_transaction__created_at',
                    'negotiation_execution__customer_transaction__created_at')
    if points_only is not None:
        credit_times += (Case(When(points_only, then=F('points_refund__points_ledger__created_at'))),)
    return query.annotate(payroll_refund_time=Coalesce(*credit_times, 'created_at'))


def card_payment_for_payroll(order):
    try:
        payment = verified_original_card_payment(order)
    except ValueError as exc:
        raise ValidationError('店存卡原扣款凭证待核对，不能计算月度业绩') from exc
    if not payment.created_at or timezone.is_naive(payment.created_at):
        raise ValidationError('店存卡原扣款时点待核对，不能计算月度业绩')
    return payment


def _card_refund_event(refund):
    moment, returned = verified_card_refund_posting(refund, lock=_lock_card_refunds.get())
    return moment, raw_to_fen(returned.returned_hundredths, COIN_HUNDREDTHS)


def refund_event_time(refund):
    if not refund.amount:
        return refund.created_at
    if isinstance(refund, OrderAddonRefund):
        return verify_addon_refund_wallet_event(refund).created_at
    if is_card_principal_order(refund.order):
        return _card_refund_event(refund)[0]
    return verify_refund_wallet_event(refund).created_at


def addon_payment_time(payment):
    """Verify the debit and return the persisted add-on payment time."""
    from django.utils import timezone
    from orders.addon_payment import requires_mixed_precise_receipt, verify_original_payment
    from orders.precise_addon import _principal_intent
    from orders.precise_addon_store_funding import PRINCIPAL_SOURCES, recorded_payments

    principal_receipt = isinstance(payment.benefit_terms, dict) and PRINCIPAL_SOURCES in payment.benefit_terms
    if not principal_receipt and _principal_intent(payment.intent) and recorded_payments(payment.intent.order).exists():
        raise ValidationError('组合内纯本金加购缺少原批次凭证，不能核算工资')
    if principal_receipt or requires_mixed_precise_receipt(payment):
        verify_original_payment(payment)
    tx = payment.buyer_transaction
    if (tx.status != 'SUCCESS' or tx.tx_type != 'PAY' or tx.order_id is not None
            or not payment.matches_buyer_debit_amount() or tx.wallet.account_id != payment.intent.buyer_id
            or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id
            or tx.reversals.exists() or not payment.paid_at or timezone.is_naive(payment.paid_at)
            or not tx.created_at or timezone.is_naive(tx.created_at) or payment.paid_at > tx.created_at):
        raise ValidationError('加购实付流水待核对，不能计算月度业绩')
    month = timezone.localdate(payment.paid_at).replace(day=1)
    run = PayrollRun.objects.filter(month=month).first()
    if run and payment.paid_at <= run.confirmed_at < tx.created_at:
        raise ValidationError('加购付款与工资确认的先后时间待核对')
    return payment.paid_at


def verify_refund_wallet_event(refund):
    """Match the recorded refund to an actual customer-wallet credit."""
    from django.utils import timezone
    from orders.models import NegotiationExecution, OrderPointsRefund
    from orders.main_order_waiver import is_waiver_refund, read_waiver_credit
    from orders.legacy_funding_refunds import requires_proof, verify_posted
    from orders.legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verified_wallet_credit
    from orders.refunds import RefundError
    from orders.early_completion_returns import is_completion_refund, verify_refund
    from orders.precise_negotiation import (
        requires_discount_refund_proof, requires_fixed_refund_proof, requires_selected_principal_refund_proof,
        requires_vip_renewal_refund_proof, verified_precise_refund_credit,
    )
    from orders.precise_discount import verify_prestart_return
    from orders.precise_team_negotiation import requires_both_seats_refund_proof
    from engagement.default_funding_refunds import requires_staff_prestart_proof, verify_staff_prestart_refund
    from orders.settlement import SettlementError

    if is_waiver_refund(refund):
        credit = read_waiver_credit(refund)
        if credit is None:
            raise ValidationError('主单免单原返款凭证待核对，不能核算工资')
        return credit
    if is_completion_refund(refund):
        try:
            return verify_refund(refund.order, refund)
        except SettlementError as exc:
            raise ValidationError('提前完成退款流水待核对，不能核算工资') from exc
    if requires_discount_refund_proof(refund):
        return verified_precise_refund_credit(refund, basis_key='ordinary_discount')
    if requires_selected_principal_refund_proof(refund):
        return verified_precise_refund_credit(refund, basis_key='selected_principal')
    if requires_fixed_refund_proof(refund):
        return verified_precise_refund_credit(refund, basis_key='fixed_commission')
    if requires_vip_renewal_refund_proof(refund):
        return verified_precise_refund_credit(refund, basis_key='vip_renewal')
    if requires_both_seats_refund_proof(refund):
        return verified_precise_refund_credit(refund, basis_key='team')
    if not refund.order.in_service_at:
        try:
            verify_prestart_return(refund.order, refund)
        except SettlementError as exc:
            raise ValidationError('原优惠订单返款或退券待核对，不能核算工资') from exc
    if requires_staff_prestart_proof(refund):
        return verify_staff_prestart_refund(refund)
    if requires_cutover_proof(refund):
        return verified_wallet_credit(refund)

    if requires_proof(refund):
        try:
            return verify_posted(refund)
        except RefundError as exc:
            raise ValidationError('主单退款原混合资金或入账流水待核对，不能核算工资') from exc

    points = OrderPointsRefund.objects.filter(refund_id=refund.pk).select_related('coin_transaction__wallet').first()
    if points:
        from orders.points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
        if refund.pk in points_cutover_refund_ids([refund]):
            with transaction.atomic():
                verified = verify_refund_history_locked(refund.pk)
                if not verified.coin_transaction_id:
                    raise ValidationError('积分退款缺少实际返款流水，不能核算工资')
                return verified.coin_transaction
    negotiation = NegotiationExecution.objects.filter(refund_id=refund.pk).select_related('customer_transaction__wallet').first()
    linked = [row for row in (refund.customer_transaction,
                              points.coin_transaction if points else None,
                              negotiation.customer_transaction if negotiation else None) if row is not None]
    if (points and not points.coin_transaction_id) or (negotiation and not negotiation.customer_transaction_id):
        raise ValidationError('主单退款缺少关联的钱包流水，不能核算工资')
    if len({row.pk for row in linked}) > 1:
        raise ValidationError('主单退款与实际钱包流水关联不一致，不能核算工资')
    if linked:
        tx = linked[0]
    else:
        if OrderRefund.objects.filter(order_id=refund.order_id, amount=refund.amount,
                operator_id=refund.operator_id, operator_account_id=refund.operator_account_id).count() != 1:
            raise ValidationError('相同主单退款无法唯一关联钱包流水，不能核算工资')
        matches = list(Transaction.objects.filter(order_id=refund.order_id, wallet__account_id=refund.order.customer_account_id,
            tx_type='REFUND', status='SUCCESS', amount=refund.amount, operator_id=refund.operator_id,
            operator_account_id=refund.operator_account_id).select_related('wallet')[:2])
        if len(matches) != 1:
            raise ValidationError('主单退款缺少唯一可核实的钱包流水，不能核算工资')
        tx = matches[0]
    payments = list(Transaction.objects.filter(order_id=refund.order_id, tx_type='PAY', status='SUCCESS',
                                               amount__lte=0).select_related('wallet')[:2])
    from wallet.money import COIN_HUNDREDTHS
    precise = negotiation and negotiation.proposal.precise_basis is not None
    if precise and (refund.customer_transaction_id != tx.pk or tx.coin_units_per_coin != COIN_HUNDREDTHS
            or len(payments) != 1 or payments[0].coin_units_per_coin != COIN_HUNDREDTHS):
        raise ValidationError('百分位协商退款缺少原付款及返款凭证，不能核算工资')
    units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
    expected_credit = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    expected_debit = convert_coin_units(refund.order.amount, LEGACY_COIN_UNITS, units)
    if (tx.order_id != refund.order_id or tx.wallet.account_id != refund.order.customer_account_id
            or tx.wallet.user_id != refund.order.customer_id or tx.tx_type != 'REFUND' or tx.status != 'SUCCESS'
            or tx.amount != expected_credit or tx.operator_id != refund.operator_id
            or tx.operator_account_id != refund.operator_account_id or tx.reversal_of_id or tx.reversals.exists()
            or tx.balance_after != tx.balance_before + tx.amount
            or len(payments) != 1 or payments[0].wallet_id != tx.wallet_id
            or payments[0].amount != -expected_debit or payments[0].created_at > tx.created_at
            or payments[0].balance_after != payments[0].balance_before + payments[0].amount
            or payments[0].reversal_of_id or payments[0].reversals.exists()):
        raise ValidationError('主单退款钱包流水或发生月份待核对，不能核算工资')
    if not linked:
        # The fallback candidate is located by the refund record's time. A
        # month or confirmation boundary between the two needs a direct link.
        month = timezone.localdate(refund.created_at).replace(day=1)
        run = PayrollRun.objects.filter(month=month).first()
        if (timezone.localdate(tx.created_at).replace(day=1) != month
                or (run and ((refund.created_at <= run.confirmed_at) != (tx.created_at <= run.confirmed_at)))):
            raise ValidationError('退款缺少直接流水关联，跨月或工资确认时点待核对')
    return tx


def verify_addon_refund_wallet_event(refund, *, mixed_refund_cutoff=None):
    """Prove the add-on customer credit and its event period."""
    from orders.addon_payment import requires_mixed_precise_receipt
    from orders.addon_refund import _execution_receipt
    from orders.points_native_addon import requires_refund_history_scope
    from orders.precise_addon_store_funding import funded_refund_payment
    paid_at, tx = addon_payment_time(refund.payment), refund.buyer_transaction
    if (paid_at > refund.created_at or refund.payment.buyer_transaction.created_at > refund.created_at
            or refund.payment.intent.order_id != refund.order_id
            or refund.proposal.payment_id != refund.payment_id or refund.proposal.amount != refund.amount
            or tx.status != 'SUCCESS' or tx.tx_type != 'REFUND' or not refund.matches_buyer_credit_amount()
            or tx.wallet_id != refund.payment.buyer_transaction.wallet_id or tx.order_id is not None
            or tx.operator_account_id != refund.operator_id or tx.operator_id != refund.legacy_operator_id
            or paid_at > tx.created_at
            or tx.reversal_of_id or tx.reversals.exists() or tx.balance_after != tx.balance_before + tx.amount):
        raise ValidationError('加购退款钱包流水或发生月份待核对，不能核算工资')
    if ((requires_mixed_precise_receipt(refund.payment) or funded_refund_payment(refund.payment)
            or requires_refund_history_scope(refund.order))
            and not _execution_receipt(refund.proposal, refund, mixed_refund_cutoff=mixed_refund_cutoff)):
        raise ValidationError('百分位加购退款与原凭证不一致，不能核算工资')
    return tx


def monthly_payment_refund_events(month, *, cutoff=None, period_end=None):
    """Return actual service payments and returned store coins in their event month."""
    from orders.precise_addon import unlinked_mixed_refund_orders

    start, end = month_bounds(month)
    journal_end = min(end, period_end) if period_end is not None else end
    journal_cutoff = journal_end - timedelta(microseconds=1)
    if cutoff is not None:
        journal_cutoff = min(journal_cutoff, cutoff)
    if unlinked_mixed_refund_orders(start, journal_end, cutoff=journal_cutoff):
        raise ValidationError('混合加购退款流水缺少原凭证，不能计算月度业绩')
    payments = Transaction.objects.filter(tx_type='PAY', status='SUCCESS', amount__lt=0,
        order__isnull=False, order__direct_payment__isnull=True, order__is_gift_snapshot=False,
        created_at__gte=start, created_at__lt=end).select_related('order', 'wallet')
    window = (start, journal_cutoff)
    paid_creation_during_period = Exists(card_buyer_checkout_log().filter(created_at__range=window))
    card_order_ids = set(Order.objects.filter(direct_payment__isnull=True, is_gift_snapshot=False).filter(
        Q(store_card_payment__created_at__range=window)
        | (Q(funding_confirmation__source='CARD_PRINCIPAL', store_card_payment__isnull=True,
             payment_status__in=(Order.PaymentStatus.PAID, Order.PaymentStatus.PARTIALLY_REFUNDED,
                                 Order.PaymentStatus.REFUNDED))
           & (Q(created_at__range=window) | Q(paid_creation_during_period)))
    ).values_list('pk', flat=True))
    # A fully discounted service can produce a zero-value cancellation receipt.
    # It has no returned store coins and is not a negative payroll event.
    # Keep contradictory card dates visible in every affected period.
    approval_during_period = Exists(OrderStatusLog.objects.filter(
        order_id=OuterRef('order_id'), action=OrderStatusLog.Action.REFUND, created_at__range=window))
    refunds = refund_event_queryset(OrderRefund.objects.filter(amount__gt=0,
        order__direct_payment__isnull=True, order__is_gift_snapshot=False)).filter(
        Q(payroll_refund_time__range=window)
        | (_CARD_ORDER & (Q(created_at__range=window) | Q(approval_during_period)
                          | Q(negotiation_execution__created_at__range=window)
                          | Q(negotiation_execution__termination_processed_at__range=window)))
    ).select_related('order')
    addons = OrderAddonPayment.objects.filter(paid_at__gte=start, paid_at__lt=end,
        intent__order__direct_payment__isnull=True, intent__order__is_gift_snapshot=False)
    addons = addons.select_related('intent__order', 'buyer_transaction__wallet')
    addon_refunds = refund_event_queryset(OrderAddonRefund.objects.filter(
        order__direct_payment__isnull=True, order__is_gift_snapshot=False), addon=True).filter(
            payroll_refund_time__gte=start, payroll_refund_time__lt=end).select_related('payment__intent', 'payment__buyer_transaction__wallet', 'buyer_transaction')
    if cutoff is not None:
        payments = payments.filter(created_at__lte=cutoff)
        addons = addons.filter(paid_at__lte=cutoff)
        addon_refunds = addon_refunds.filter(payroll_refund_time__lte=cutoff)
    if period_end is not None:
        payments = payments.filter(created_at__lt=period_end)
        addons = addons.filter(paid_at__lt=period_end)
        addon_refunds = addon_refunds.filter(payroll_refund_time__lt=period_end)
    payments, refunds, addons, addon_refunds = list(payments), list(refunds), list(addons), list(addon_refunds)
    order_ids = (card_order_ids | {row.order_id for row in payments} | {row.order_id for row in refunds}
                 | {row.intent.order_id for row in addons} | {row.order_id for row in addon_refunds})
    original_payments = defaultdict(list)
    for payment in Transaction.objects.filter(order_id__in=order_ids, tx_type='PAY', status='SUCCESS',
                                               amount__lte=0).select_related('order', 'wallet'):
        original_payments[payment.order_id].append(payment)
    owner_rows = SalaryActivity.objects.filter(order_id__in=order_ids, kind='DISPATCH', is_void=False)
    if cutoff is not None:
        # The payment may precede confirmation while its employee ownership
        # is verified later. A historical cutoff must not see that future
        # attribution; later payroll can then recognise the actual source.
        owner_rows = owner_rows.filter(created_at__lte=cutoff)
    owners = {row.order_id: row.account_id for row in owner_rows}
    card_payments = {}
    for order in Order.objects.filter(pk__in=order_ids).select_related('store_card_payment'):
        if is_card_principal_order(order):
            card_payments[order.pk] = card_payment_for_payroll(order)
            continue
        originals = original_payments[order.pk]
        if (len(originals) != 1 or originals[0].wallet.account_id != originals[0].order.customer_account_id
                or originals[0].amount != -convert_coin_units(
                    originals[0].order.amount, LEGACY_COIN_UNITS, originals[0].coin_units_per_coin)
                or originals[0].reversal_of_id
                or originals[0].reversals.exists()
                or originals[0].balance_after != originals[0].balance_before + originals[0].amount):
            raise ValidationError('订单实付流水待核对，不能计算月度业绩')
    events = [
        {'kind': 'PAYMENT', 'origin': 'ORDER', 'id': item.pk, 'order_id': item.order_id, 'account_id': owners.get(item.order_id),
         'occurred_at': item.created_at, 'amount_fen': raw_to_fen(item.order.amount)}
        for item in payments
    ]
    for order_id in card_order_ids:
        item = card_payments[order_id]
        events.append({'kind': 'PAYMENT', 'origin': 'ORDER', 'id': item.pk, 'order_id': order_id,
                       'payment_source': 'CARD_PRINCIPAL', 'account_id': owners.get(order_id),
                       'occurred_at': item.created_at, 'amount_fen': raw_to_fen(item.debited_hundredths, COIN_HUNDREDTHS)})
    for item in refunds:
        if item.order_id in card_payments:
            moment, amount = _card_refund_event(item)
            if not start <= moment <= journal_cutoff:
                continue
        else:
            moment, amount = verify_refund_wallet_event(item).created_at, raw_to_fen(item.amount)
        if ((cutoff is not None and moment > cutoff)
                or (period_end is not None and moment >= period_end)):
            raise ValidationError('主单退款实际入账跨越工资核算截止时间，请先核对')
        events.append({'kind': 'REFUND', 'origin': 'ORDER', 'id': item.pk, 'order_id': item.order_id,
                       'account_id': owners.get(item.order_id), 'occurred_at': moment, 'amount_fen': -amount})
    for item in addons:
        paid_at = addon_payment_time(item)
        if cutoff is not None and item.buyer_transaction.created_at > cutoff:
            raise ValidationError('加购实付流水晚于工资核算截止时间，请先核对')
        events.append({'kind': 'PAYMENT', 'origin': 'ADDON', 'id': item.pk, 'order_id': item.intent.order_id,
                       'account_id': owners.get(item.intent.order_id), 'occurred_at': paid_at,
                       'amount_fen': raw_to_fen(item.intent.amount)})
    for item in addon_refunds:
        tx = verify_addon_refund_wallet_event(item, mixed_refund_cutoff=journal_cutoff)
        if ((cutoff is not None and tx.created_at > cutoff)
                or (period_end is not None and tx.created_at >= period_end)):
            raise ValidationError('加购退款实际入账跨越工资核算截止时间，请先核对')
        events.append({'kind': 'REFUND', 'origin': 'ADDON', 'id': item.pk, 'payment_id': item.payment_id,
                       'order_id': item.order_id, 'account_id': owners.get(item.order_id),
                       'occurred_at': tx.created_at, 'amount_fen': -raw_to_fen(item.amount)})
    return sorted(events, key=lambda row: (row['occurred_at'], row['origin'], row['kind'], row['id']))


def _performance(basis, plan):
    if not plan['performance_fen']:
        return 0
    return round_ratio(plan['performance_fen'], max(0, min(plan['target_fen'], basis)), plan['target_fen'])


def monthly_performance_bases(month):
    """Aggregate one month's actual payments and refunds without carrying deficits forward."""
    events = monthly_payment_refund_events(month)
    personal = defaultdict(int)
    store = 0
    for event in events:
        store += event['amount_fen']
        if event['account_id'] is not None:
            personal[event['account_id']] += event['amount_fen']
    return {'store_fen': store, 'personal_fen': dict(personal), 'events': events}


def monthly_performance(month, account_id, plan):
    bases = monthly_performance_bases(month)
    basis = bases['store_fen'] if plan['target_scope'] == 'STORE' else bases['personal_fen'].get(account_id, 0)
    return {'basis_fen': basis, 'performance_fen': _performance(basis, plan)}


def closed_period_refund_performance(run_id, *, cutoff=None, period_end=None):
    """Calculate later refund effects without changing a confirmed payroll snapshot."""
    run = PayrollRun.objects.get(pk=run_id)
    monthly_events = monthly_payment_refund_events(run.month, cutoff=cutoff, period_end=period_end)
    events = [row for row in monthly_events if row['kind'] == 'REFUND']
    later_refunds = [event for event in events if event['occurred_at'] > run.confirmed_at]
    lines = run.snapshot.get('lines', [])
    from .payroll_reemployment_refund_waiver import reemployment_refund_waivers
    _, source_end = month_bounds(run.month)
    waivers = reemployment_refund_waivers(
        later_refunds, {line['account'] for line in lines},
        period_end=min(source_end, period_end) if period_end else source_end, cutoff=cutoff or timezone.now(),
    )
    recorded_adjustments = set()
    if waivers:
        prior = PayrollRefundPerformanceAdjustment.objects.filter(original_run=run, account_id__in=waivers)
        for account, refund_id, addon_id in prior.values_list('account_id', 'refund_id', 'addon_refund_id'):
            source = ('ORDER', refund_id) if refund_id is not None else ('ADDON', addon_id)
            recorded_adjustments.add((account, source))

    adjustments = []
    for line in lines:
        account = line['account']
        waived = {(event['origin'], event['id']) for _, event in waivers.get(account, [])}
        plan = line['plan_snapshot']
        basis = line['performance_basis_fen']
        from .payroll_models import PayrollSeparationSettlement
        closeout = PayrollSeparationSettlement.objects.filter(
            account_id=line['account'], final_run_id=run.pk).order_by('confirmed_at', 'pk').first()
        # Include positive original-month sales absent from the confirmed
        # snapshot before calculating this month's separate refund effect.
        # Refunds already reflected in a late source at confirmation are
        # excluded from its positive amount here as well.
        recorded_orders = set(SalaryActivity.objects.filter(
            pk__in=run.snapshot['activity_ids'], account_id=line['account'],
            kind='DISPATCH', is_void=False).values_list('order_id', flat=True))
        recorded_addons = {source['payment_id'] for source in line.get('addon_sources', [])}
        late_payments = []
        for paid in monthly_events:
            if paid['kind'] != 'PAYMENT':
                continue
            if plan['target_scope'] == 'STORE':
                late = paid['occurred_at'] > run.confirmed_at
            else:
                if paid['account_id'] != line['account']:
                    continue
                late = (paid['order_id'] not in recorded_orders if paid['origin'] == 'ORDER'
                        else paid['id'] not in recorded_addons)
            if not late:
                continue
            # The old employee's scheme ends at separation; later sales
            # belong to a separately registered reemployment period.
            if closeout and paid['occurred_at'] >= closeout.confirmed_at:
                continue
            if paid['occurred_at'] > run.confirmed_at:
                late_payments.append(paid)
                continue
            amount = paid['amount_fen']
            for refund in events:
                if refund['occurred_at'] > run.confirmed_at or refund['origin'] != paid['origin']:
                    continue
                if ((paid['origin'] == 'ORDER' and refund['order_id'] == paid['order_id'])
                        or (paid['origin'] == 'ADDON' and refund['payment_id'] == paid['id'])):
                    amount += refund['amount_fen']
            basis += amount
        # A sale after a refund must not affect the performance immediately
        # before that refund. Replay payments and refunds in event order;
        # later sales are paid through their own late-recognition path.
        later = sorted([*late_payments, *later_refunds],
                       key=lambda row: (row['occurred_at'], row['origin'], row['kind'], row['id']))
        for event in later:
            if event['kind'] == 'PAYMENT':
                basis += event['amount_fen']
                continue
            if plan['target_scope'] == 'PERSON' and event['account_id'] != line['account']:
                continue
            source = (event['origin'], event['id'])
            before = _performance(basis, plan)
            if source in waived:
                # A recorded effect still needs a zero projection so existing revisions can reconcile it.
                if (account, source) not in recorded_adjustments:
                    continue
            else:
                basis += event['amount_fen']
            after = _performance(basis, plan)
            adjustments.append({'account_id': account, 'refund_id': event['id'], 'refund_origin': event['origin'],
                'original_run_id': run.pk, 'performance_before_fen': before,
                'performance_after_fen': after, 'adjustment_fen': after - before})
    return adjustments


@transaction.atomic
def capture_closed_period_refund_performance(run_id, *, cutoff=None, period_end=None, account_id=None):
    """Persist one traceable adjustment per employee and refund, without changing the run."""
    PayrollLock.objects.get_or_create(pk=1)
    PayrollLock.objects.select_for_update().get(pk=1)
    rows = []
    for item in closed_period_refund_performance(run_id, cutoff=cutoff, period_end=period_end):
        if account_id is not None and item['account_id'] != account_id:
            continue
        if cutoff is not None or period_end is not None:
            model = OrderAddonRefund if item['refund_origin'] == 'ADDON' else OrderRefund
            occurred = refund_event_time(model.objects.get(pk=item['refund_id']))
            if (cutoff is not None and occurred > cutoff) or (period_end is not None and occurred >= period_end):
                continue
        expected = {'before_fen': item['performance_before_fen'], 'after_fen': item['performance_after_fen'],
                    'amount_fen': -item['adjustment_fen']}
        source_field = 'addon_refund_id' if item['refund_origin'] == 'ADDON' else 'refund_id'
        row, created = PayrollRefundPerformanceAdjustment.objects.get_or_create(
            **{source_field: item['refund_id']}, original_run_id=run_id, account_id=item['account_id'], defaults=expected)
        # Previously recorded effects are immutable. Later changes are
        # reflected by append-only revisions in the next payroll run.
        rows.append(row)
    return rows
