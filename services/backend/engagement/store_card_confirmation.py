"""Verify a completed original-price card sale before granting service growth."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from orders.settlement import SettlementError
from orders.store_card_handoff import verified_card_service_assignment
from wallet.money import LEGACY_COIN_UNITS
from wallet.store_card_payment import lock_existing_order_card, verified_original_card_payment


def settled_card_payment(order, *, new_benefit):
    try:
        payment = lock_existing_order_card(order)[0] if new_benefit else verified_original_card_payment(order)
    except ValueError as exc:
        raise SettlementError(str(exc)) from exc
    refunded = 0
    provider_income = order.provider_income
    if order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED:
        from orders.negotiation_settlement import execution_for_order, verify_finalized

        execution = execution_for_order(order)
        if not execution or not execution.store_card_return_id:
            raise SettlementError('原卡部分退款实销须核对协商凭证')
        verify_finalized(order, execution)
        refunded = execution.refund.amount
        provider_income = execution.shares.get().retained_income
    elif (order.payment_status != order.PaymentStatus.PAID or order.refund_records.exists()
          or hasattr(payment, 'principal_return')):
        raise SettlementError('店存卡服务的原扣款、已完成服务和分账待核对')
    if (order.status != order.Status.COMPLETED or not order.settled_at
            or order.addon_intents.filter(payment__isnull=False).exists()
            or provider_income + order.shop_income != order.amount - refunded):
        raise SettlementError('店存卡服务的原扣款、已完成服务和分账待核对')
    assignments = list(order.providers.select_for_update().order_by('pk'))
    assignment = verified_card_service_assignment(order, payment, assignments)
    if (assignment.provider_account_id, assignment.provider_income, assignment.settled_at) != (
            order.provider_account_id, order.provider_income, order.settled_at):
        raise SettlementError('店存卡服务的原扣款、已完成服务和分账待核对')
    expected = {}
    if provider_income:
        expected['INCOME'] = provider_income
    if order.shop_income:
        expected['SHOP_INCOME'] = order.shop_income
    credits = order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).select_related('wallet__user')
    for credit in credits:
        if (expected.pop(credit.tx_type, None) != credit.amount or credit.coin_units_per_coin != LEGACY_COIN_UNITS
                or credit.status != 'SUCCESS' or credit.reversal_of_id or credit.reversals.exists()
                or credit.balance_after != credit.balance_before + credit.amount
                or (credit.tx_type == 'INCOME' and credit.wallet.account_id != order.provider_account_id)
                or (credit.tx_type == 'SHOP_INCOME' and not (credit.wallet.user_id
                        and credit.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME))):
            raise SettlementError('店存卡服务的陪玩或门店到账凭证待核对')
    if expected:
        raise SettlementError('店存卡服务的陪玩或门店到账凭证缺失')
    return payment


def verify_card_vip_decision(order, decision, *, grant):
    from orders.financial_lock import lock_order_money
    lock_order_money()
    try:
        payment = settled_card_payment(order, new_benefit=grant)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    if (payment.created_at > decision.decided_at or order.settled_at > decision.decided_at
            or order.funding_benefits_resolved_at != decision.decided_at
            or payment.request.response['data'].get('card_benefits') != {'vip_enabled': True, 'points_enabled': False}
            or not decision.payment_vip_enabled or not decision.confirmation_vip_enabled
            or decision.paid_units != order.amount or decision.refunded_units != order.refunded_amount()):
        raise ValidationError('店存卡原付款权益与实销核对凭证不一致')
