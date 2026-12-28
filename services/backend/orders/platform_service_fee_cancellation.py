"""Keep proof of a fully returned payment that never incurred a service fee."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verify_staff_prestart_refund
from stores.context import current_database, current_store
from wallet.models import Transaction

from .customer_wallet_cancellation import CancellationReceiptUnavailable, original_source_rows, verify_paid_cancellation
from .models import PlatformServiceFeeAccrual
from .platform_service_fee import _accrue, _original_order_basis
from .settlement import SettlementError
from .staff_grab_funding import marked, verify_posted_refund


CANCELLATION_MARKER = 'platform_fee_cancellation'


def _marker(order, refund):
    credit = refund.customer_transaction
    sources = original_source_rows(order)
    if order.funding_terms is not None:
        sources = order.funding_terms.get('sources')
    return {'version': 1, 'sources': sources, 'credit': None if not credit else {
        'id': credit.pk, 'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
        'created_at': credit.created_at.isoformat(),
    }}


def _supported_order(order):
    snapshot = getattr(order, 'default_points_snapshot', None)
    plan = getattr(order, 'precise_settlement', None)
    default_principal = (order.funding_terms is None and snapshot and snapshot.sources.exists()
                         and not snapshot.sources.exclude(kind='PREPAID').exists())
    from engagement.selected_funding_precision import uses_precise_funding
    selected_discount = plan and plan.discount_terms is not None and uses_precise_funding(order)
    return (order.status == order.Status.CANCELLED and order.payment_status == order.PaymentStatus.REFUNDED
            and not order.in_service_at and not order.settled_at and order.amount > 0
            and not order.is_gift_snapshot and not order.experience_kind and not order.source_order_id
            and not hasattr(order, 'reservation')
            and not hasattr(order, 'platform_subsidy') and not hasattr(order, 'points_redemption')
            and (default_principal or selected_discount or marked(order))
            and not order.addon_intents.filter(payment__isnull=False).exists())


def _verify_return(order, refund):
    if not _supported_order(order):
        raise ValidationError('未履约全额返款凭证待核对')
    if marked(order):
        from .staff_assigned_refund import applies as staff_winner
        if staff_winner(order):
            from .legacy_funding_refunds import verify_posted

            return verify_posted(refund, require_assigned_proof=True)
        return verify_posted_refund(order, refund)
    if not refund.operator_account_id:
        raise ValidationError('未履约全额返款凭证待核对')
    actor = refund.operator_account
    from .precise_discount import verify_prestart_return
    precise_credit = verify_prestart_return(order, refund)
    if actor.account_type == 'STAFF':
        if order.funding_terms is not None:
            if not precise_credit:
                raise ValidationError('原百分位优惠返款待核对')
            return precise_credit
        return verify_staff_prestart_refund(refund, order, include_legacy=True)
    if (actor.account_type != 'BOSS' or actor.pk != order.customer_account_id or not refund.client_request_id
            or order.status_logs.filter(action='START').exists() or order.work_stints.filter(started_at__isnull=False).exists()):
        raise ValidationError('原主单取消申请待核对')
    reason = order.status_logs.filter(action='CANCEL', from_status=order.Status.PENDING,
        to_status=order.Status.CANCELLED, operator_account_id=actor.pk).values_list('reason', flat=True).first()
    if reason is None or verify_paid_cancellation(order, actor, refund.client_request_id, reason).pk != refund.pk:
        raise ValidationError('原主单取消及返款待核对')
    return refund.customer_transaction


def record_full_cancellation(order):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    store = current_store()
    if not store or order._state.db != current_database() or not _supported_order(order):
        return
    refunds = list(order.refund_records.select_related('customer_transaction', 'operator_account')[:2])
    if len(refunds) != 1:
        return
    refund = refunds[0]
    if not marked(order):
        if not refund.operator_account_id or (refund.operator_account.account_type == 'BOSS' and not refund.client_request_id):
            return
    marker = _marker(order, refund)
    if CANCELLATION_MARKER not in refund.benefit_effects:
        refund.benefit_effects = {**refund.benefit_effects, CANCELLATION_MARKER: marker}
        refund.save(update_fields=['benefit_effects'])
    elif refund.benefit_effects[CANCELLATION_MARKER] != marker:
        raise SettlementError('原取消计费凭证待核对')
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True, amount__lt=0)[:2])
    if len(payments) != 1:
        return
    original = _original_order_basis(order)
    try:
        _verify_return(order, refund)
    except (ValidationError, CancellationReceiptUnavailable, SettlementError, ValueError):
        net = None
    else:
        net = 0 if original is not None else None
    refunded_at = refund.customer_transaction.created_at if refund.customer_transaction_id else refund.created_at
    _accrue(store, order, payments[0], refunded_at, original=original, net_original=net, cancellation_refund=refund)


def accrued_cancellation_amount(fee):
    order, refund = fee.order, fee.cancellation_refund
    if (fee.status != PlatformServiceFeeAccrual.Status.NOT_DUE or refund.order_id != order.pk
            or not isinstance(refund.benefit_effects, dict) or refund.benefit_effects.get(CANCELLATION_MARKER) != _marker(order, refund)
            or fee.addon_settlement_id or fee.payment.order_id != order.pk or fee.reversals.exists()
            or fee.original_coin_hundredths != _original_order_basis(order)
            or fee.net_original_coin_hundredths != 0 or fee.fee_coin_hundredths != 0):
        return None
    try:
        credit = _verify_return(order, refund)
    except (ValidationError, CancellationReceiptUnavailable, SettlementError, ValueError):
        return None
    if (credit.created_at != fee.settled_at or set(order.transactions.filter(
            tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS).values_list('pk', flat=True)) != {fee.payment_id}):
        return None
    return 0
