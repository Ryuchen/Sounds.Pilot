"""Use the original points payment and actual returned assets for D207."""
from contextlib import nullcontext

from django.conf import settings
from rest_framework.exceptions import ValidationError

from engagement.models import PointLedger
from stores.context import current_database, current_store
from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .financial_lock import lock_existing_order_money
from .models import Order, OrderAddonPayment, OrderPointsRefundSettlement, OrderPointsSettlement, PlatformServiceFeeAccrual
from .platform_service_fee import (
    RATE_BPS, SUPPORTED_POLICY_VERSIONS, _accrue, _addon_basis, _original_order_basis, _supported_solo_payment, fee_hundredths,
)
from .points_service_payment import MARKER, uses_native_payment
from .points_service_refund import _plan
from .points_main_order_waiver import POINTS_PROOF
from .settlement import SettlementError


def returned_points_value(receipt, points):
    """Value actual returned points at the payment-time rate, in coin hundredths."""
    if not receipt.group_points_hundredths or not receipt.group_coin_units or not 0 <= points <= receipt.points_hundredths:
        raise ValueError('积分实退的原兑换比例待核对')
    point_group = convert_coin_units(receipt.group_coin_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    value, remainder = divmod(points * point_group, receipt.group_points_hundredths)
    if remainder:
        raise ValueError('积分实退的原兑换比例待核对')
    return value


def _basis(order, redemption, settled_at):
    original = _original_order_basis(order, deal_units=redemption.deal_units)
    if (original is None or not isinstance(order.funding_terms, dict)
            or order.funding_terms.get(MARKER) != {'receipt_id': redemption.pk}):
        raise ValueError('积分计费原价或付款关联待核对')
    receipt, refunds, _ = _plan(order, None, None, history_only=True)
    if (receipt.pk != redemption.pk or receipt.payment_id != redemption.payment_id
            or receipt.payment.created_at > settled_at or receipt.ledger.created_at > settled_at):
        raise ValueError('积分计费原付款或入账时点待核对')

    actual_coins = set(order.transactions.filter(tx_type=Transaction.TxType.REFUND,
        status=Transaction.Status.SUCCESS, amount__gt=0).values_list('pk', flat=True))
    actual_points = set(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').values_list('pk', flat=True))
    if (actual_coins != {row.coin_transaction_id for row in refunds if row.coin_transaction_id}
            or actual_points != {row.points_ledger_id for row in refunds if row.points_ledger_id}):
        raise ValueError('积分计费实退流水待核对')

    effects = refunds[0].refund.benefit_effects if len(refunds) == 1 else None
    waiver = isinstance(effects, dict) and POINTS_PROOF in effects
    full_waiver = waiver and refunds[0].is_final
    if waiver:
        from .main_order_waiver import verify_posted_waiver

        verify_posted_waiver(refunds[0].refund)
    elif refunds:
        if not OrderPointsRefundSettlement.objects.filter(posting__points_refund__redemption=receipt,
                finalized_at=settled_at).exists():
            raise ValueError('积分退款结算凭证待核对')
    elif not OrderPointsSettlement.objects.filter(order=order, redemption=receipt, finalized_at=settled_at).exists():
        raise ValueError('积分结算凭证待核对')

    coins = points = 0
    for row in refunds:
        credit, ledger = row.coin_transaction, row.points_ledger
        if (row.refund.created_at > settled_at or row.created_at > settled_at
                or (credit and not receipt.payment.created_at <= credit.created_at <= settled_at)
                or (ledger and not receipt.ledger.created_at <= ledger.created_at <= settled_at)):
            raise ValueError('积分实退与结算的时点待核对')
        if credit:
            coins += convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)
        if ledger:
            points += ledger.amount
    paid = convert_coin_units(-receipt.payment.amount, receipt.payment.coin_units_per_coin, COIN_HUNDREDTHS)
    if coins == paid and points == receipt.points_hundredths:
        return original, 0, full_waiver
    point_value = returned_points_value(receipt, points)
    if not 0 <= coins + point_value <= original:
        raise ValueError('积分实退的原兑换比例待核对')
    return original, original - coins - point_value, full_waiver


def record_points_at_settlement(order, redemption):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    store = current_store()
    if not store or order._state.db != current_database() or not _supported_solo_payment(order):
        return
    addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                  .select_related('intent', 'buyer_transaction__wallet').order_by('pk'))
    if addons and not uses_native_payment(order):
        return
    receipts = {}
    if addons:
        from .points_settlement_test import verified_order_settlement_display

        if verified_order_settlement_display(order) != 'SETTLED':
            return
        receipts = {row.payment_id: row for row in order.points_settlement.addon_settlements.all()}
        if set(receipts) != {addon.pk for addon in addons}:
            return
    try:
        original, net, _ = _basis(order, redemption, order.settled_at)
    except (SettlementError, ValidationError, ValueError):
        original, net = _original_order_basis(order, deal_units=redemption.deal_units), None
    _accrue(store, order, redemption.payment, order.settled_at, original=original, net_original=net)
    for addon in addons:
        original, net = _addon_basis(addon, order.settled_at)
        _accrue(store, order, addon.buyer_transaction, order.settled_at, original=original, net_original=net,
                addon_settlement=receipts[addon.pk])


def fee_for_settled_points(fee):
    from .platform_service_fee_evidence import accrued_license_matches
    from .points_business_access import configured, service_order
    from .points_settlement_test import verified_order_settlement_display

    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=fee.order_id)
            lock_existing_order_money()
            receipt = order.points_redemption
            original, net, full_waiver = _basis(order, receipt, fee.settled_at)
            if (order.settled_at != fee.settled_at or receipt.payment_id != fee.payment_id
                    or (original, net) != (fee.original_coin_hundredths, fee.net_original_coin_hundredths)
                    or fee.reversals.exists()):
                raise ValueError('积分原结算或计提凭证待核对')
            if not full_waiver:
                addon = order.addon_intents.filter(payment__isnull=False).exists()
                scope = service_order(order.pk, phase='settlement', addon=addon) if configured() else nullcontext()
                with scope:
                    if verified_order_settlement_display(order) != 'SETTLED':
                        raise ValueError('积分原结算到账待核对')
            if fee.status != PlatformServiceFeeAccrual.Status.REVIEW:
                if (fee.policy_version not in SUPPORTED_POLICY_VERSIONS or fee.rate_bps != RATE_BPS
                        or fee_hundredths(net, fee.rate_bps) != fee.fee_coin_hundredths or not accrued_license_matches(fee)):
                    raise ValueError('积分原计提费用待核对')
    except (SettlementError, ValidationError, ValueError):
        return None, 'POINTS_FEE_EVIDENCE_UNVERIFIED'
    return fee.fee_coin_hundredths, fee.review_reason or None
