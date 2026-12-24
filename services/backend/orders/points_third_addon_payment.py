"""Bound funding preflight for an add-on payment after a third refund.

This does not authorize payment. The caller must bind the order's authorized
payment scope and verify the current receipt and settlement chain.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from rest_framework.exceptions import ValidationError

_preflight = ContextVar('points_third_addon_payment_preflight', default=None)


@contextmanager
def preflight_locked(order, intent):
    from .points_round_funding import capture_change_locked

    if intent.order_id != order.pk or order.status != order.Status.IN_SERVICE:
        raise ValidationError('第三轮退款后加购付款范围尚未接通')
    if (not intent.segment.started_at
            or intent.segment.released_at or intent.segment.attribution.order_id != order.pk
            or intent.segment.provider_account_id != intent.provider_id
            or not order.providers.filter(provider_account_id=intent.provider_id,
                released_at__isnull=True, settled_at__isnull=True).exists()):
        raise ValidationError('第三轮后加购的当前履约或退款事实待核对')
    token = _preflight.set((intent.pk, capture_change_locked(order)))
    try:
        yield
    finally:
        _preflight.reset(token)


def record_locked(order, payment):
    """Post the actual payment's funding event in its existing transaction.

    The bound preflight and receipt-local verifier both participate in the
    same transaction; any mismatch rolls the payment back.
    """
    from .addon_payment import verified_receipt_rows
    from .points_round_funding import check_change_locked
    from .points_round_refund_release import record_addon_change_locked
    value = _preflight.get()
    if not value or value[0] != payment.intent_id or payment.intent.order_id != order.pk:
        raise ValidationError('第三轮后付款缺少同一订单的锁内预核')
    capture = value[1]
    versions = check_change_locked(order, capture, payment.buyer_transaction.created_at)
    rows, _ = verified_receipt_rows(payment)
    if payment.inviter_income or payment.inviter_rate:
        raise ValidationError('加购付款不能产生推荐佣金')
    amounts = {kind: sum(row.amount for row in rows if row.kind == kind)
               for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
    if (sum(amounts.values()) != payment.intent.amount or amounts['PREPAID'] != payment.principal
            or any(row.refunded_amount for row in rows)):
        raise ValidationError('第三轮后付款的实际支付构成异常')
    snapshot = {'kind': 'POINTS_THIRD_ADDON_PAYMENT_V1', 'payment_id': payment.pk,
        'payment_transaction_id': payment.buyer_transaction_id,
        'sources': [[row.pk, row.lot_id, row.kind, row.amount] for row in rows]}
    from .compensation import collected
    return record_addon_change_locked(order, capture, versions, snapshot, payment=payment,
        collected_delta=collected(order, amounts['COMPENSATION'], payment=payment),
        coin_delta=payment.intent.amount, provider_delta=payment.provider_income,
        principal_delta=amounts['PREPAID'], gift_delta=amounts['GIFT'], compensation_delta=amounts['COMPENSATION'])
