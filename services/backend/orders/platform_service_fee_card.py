"""SA01 for single-provider principal payments. No synthetic wallet debit."""
from django.conf import settings
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.store_card_payment import verified_original_card_payment

from .platform_service_fee import POLICY_VERSION, RATE_BPS, _accrue, fee_hundredths
from .platform_service_fee_evidence import accrued_license_matches
from .settlement import SettlementError
from .store_card_evidence import verified_card_refund_posting, verified_card_settlement


def _basis(order, cancellation):
    if cancellation:
        from .refunds import posted_settlement
        from .platform_service_fee_cancellation import CANCELLATION_MARKER

        payment = verified_original_card_payment(order)
        at, returned = verified_card_refund_posting(cancellation)
        if (posted_settlement(order) or order.in_service_at or order.completed_at or order.consumption_confirmed_at
                or order.status != order.Status.CANCELLED or not isinstance(cancellation.benefit_effects, dict)
                or cancellation.benefit_effects.get(CANCELLATION_MARKER) != {'card_payment_id': payment.pk}
                or order.payment_status != order.PaymentStatus.REFUNDED
                or order.refund_records.get().pk != cancellation.pk or returned.payment_id != payment.pk
                or returned.returned_hundredths != payment.debited_hundredths):
            raise ValueError('原卡取消退款待核对')
        net = 0
    else:
        payment, _, refunded = verified_card_settlement(order)
        at = order.settled_at
        if not 0 <= refunded < order.amount <= order.original_amount:
            raise ValueError('平台服务费基数待核对')
        net = order.original_amount - refunded
    original = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return payment, at, original, convert_coin_units(net, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def record_card_fee(order, *, cancellation=None):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    try:
        payment, at, original, net = _basis(order, cancellation)
    except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise SettlementError('店存卡服务费原付款与结算待核对') from exc
    _accrue(current_store(), order, payment, at, original=original, net_original=net,
            cancellation_refund=cancellation)


def verified_amount(fee):
    try:
        payment, at, original, net = _basis(fee.order, fee.cancellation_refund)
        if (fee.card_payment_id != payment.pk or fee.payment_id or fee.addon_settlement_id
                or fee.policy_version != POLICY_VERSION or fee.rate_bps != RATE_BPS
                or fee.settled_at != at or fee.original_coin_hundredths != original
                or fee.net_original_coin_hundredths != net or fee.reversals.exists()
                or fee.status != (fee.Status.ACCRUED if net else fee.Status.NOT_DUE)
                or not accrued_license_matches(fee) or fee.fee_coin_hundredths != fee_hundredths(net)):
            return None
        return fee.fee_coin_hundredths
    except (SettlementError, ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned):
        return None
