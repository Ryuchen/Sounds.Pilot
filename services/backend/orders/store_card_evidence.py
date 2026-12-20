"""Original card principal, returns and posted income shared by fees and payroll."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.models import Transaction
from wallet.money import LEGACY_COIN_UNITS
from wallet.store_card_payment import verified_original_card_payment, verify_order_card_return

from .models import Order, OrderOriginalShareTransfer, OrderStatusLog
from .negotiation_settlement import negotiated_aftersale_start
from .services import missing_report_evidence
from .settlement import compute_split


def verified_card_refund_posting(refund, *, lock=False):
    """Verify the original principal return and its persisted posting time."""
    order = refund.order
    # A full pre-start return predates the negotiation card link.
    execution = (None if order.payment_status == Order.PaymentStatus.REFUNDED
                 else getattr(refund, 'negotiation_execution', None))
    if execution and execution.store_card_return_id:
        from orders.store_card_refund import verify_execution
        if lock:
            with transaction.atomic():
                verify_execution(execution)
        else:
            verify_execution(execution, lock=False)
        if execution.operator_id != refund.operator_account_id:
            raise ValidationError('店存卡原退款经办待核对，不能计算月度业绩')
        returned = execution.store_card_return
        moment = _card_refund_time(refund, returned.payment.created_at, execution.termination_processed_at)
        if (not execution.created_at or timezone.is_naive(execution.created_at)
                or not refund.created_at <= execution.created_at <= moment):
            raise ValidationError('店存卡原返款时点待核对，不能计算月度业绩')
        return moment, returned
    try:
        returned = verify_order_card_return(refund, order)
    except ValueError as exc:
        raise ValidationError('店存卡原返款凭证待核对，不能计算月度业绩') from exc
    approval_times = list(order.status_logs.filter(
        action=OrderStatusLog.Action.REFUND, from_status=Order.Status.GRABBED, to_status=Order.Status.CANCELLED,
        operator_id=refund.operator_id, operator_account_id=refund.operator_account_id, reason=refund.reason,
    ).values_list('created_at', flat=True)[:2])
    if not refund.operator_account_id or len(approval_times) != 1:
        raise ValidationError('店存卡原退款经办待核对，不能计算月度业绩')
    moment = _card_refund_time(refund, returned.payment.created_at, approval_times[0])
    return moment, returned


def _card_refund_time(refund, payment_at, recorded_at):
    # Both original-card writers set refunded_at after posting the principal return.
    created_at, posted_at = refund.created_at, refund.order.refunded_at
    if (any(not value or timezone.is_naive(value) for value in (payment_at, created_at, posted_at, recorded_at))
            or not payment_at <= created_at <= posted_at <= recorded_at):
        raise ValidationError('店存卡原返款时点待核对，不能计算月度业绩')
    return posted_at


def _matched_credit(credit, amount, *, earliest, remark):
    return (credit.amount == amount and credit.coin_units_per_coin == LEGACY_COIN_UNITS
            and credit.status == Transaction.Status.SUCCESS and credit.remark == remark
            and credit.created_at >= earliest and credit.balance_after == credit.balance_before + amount
            and not credit.reversal_of_id and not credit.reversals.exists())


def verified_card_settlement(order):
    if (order.status != Order.Status.COMPLETED
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.required_provider_count != 1 or not order.provider_account_id or not order.provider_id
            or not order.in_service_at or not order.completed_at or not order.settled_at
            or order.service_freeze_hours is None or order.service_aftersale_hours is None
            or order.source_order_id or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.funding_terms is not None or order.funding_allocations.exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or hasattr(order, 'platform_subsidy') or hasattr(order, 'points_redemption')
            or hasattr(order, 'precise_settlement') or order.transactions.filter(tx_type='REFUND').exists()):
        raise ValueError('店存卡订单的收益归属或结算待核对')

    payment = verified_original_card_payment(order)
    if not payment.created_at <= order.in_service_at <= order.completed_at <= order.settled_at:
        raise ValueError('店存卡订单的服务时点待核对')
    if (order.commission_type != 'PERCENT' or order.commission_fixed or order.commission_rate is None
            or not 0 <= order.commission_rate <= 100):
        raise ValueError('店存卡订单的原分账待核对')
    original_income = compute_split(order.original_amount, order.commission_rate).provider_income
    result = payment.request.response['data']
    original_provider = result.get('provider')
    if (order.provider_income, order.shop_income) != (original_income, order.amount - original_income) or order.shop_income < 0:
        raise ValueError('店存卡订单的原分账待核对')
    if order.prestart_handoffs.exists():
        from .store_card_handoff import verified_card_service_assignment
        assignment = verified_card_service_assignment(order, payment, list(order.providers.order_by('pk')), lock=False)
    else:
        if (order.transfer_limit_seats.exists() or order.status_logs.filter(action='TRANSFER').exists()
                or not isinstance(original_provider, dict)
                or (original_provider.get('id'), original_provider.get('account_id')) != (
                    order.provider_id, order.provider_account_id)
                or (result.get('commission_type'), result.get('commission_rate'), result.get('expected_income')) != (
                    'PERCENT', order.commission_rate, original_income)):
            raise ValueError('店存卡订单的原分账待核对')
        assignment = order.providers.get()
    report = order.provider_reports.get()
    if (assignment.released_at or (assignment.provider_id, assignment.provider_account_id,
            assignment.settlement_base, assignment.provider_income, assignment.commission_type,
            assignment.commission_rate, assignment.commission_fixed, assignment.settled_at) != (
            order.provider_id, order.provider_account_id, order.amount, original_income, 'PERCENT',
            order.commission_rate, 0, order.settled_at)
            or (report.provider_id, report.provider_account_id, report.amount, report.payout_amount,
                report.commission_rate) != (order.provider_id, order.provider_account_id, order.amount,
                                             original_income, order.commission_rate)
            or report.status != 'APPROVED' or not report.auditor_id or not report.auditor_account_id
            or not report.submitted_at or not report.audited_at
            or not order.completed_at <= report.submitted_at <= report.audited_at <= order.settled_at
            or missing_report_evidence(report)):
        raise ValueError('店存卡订单的原陪玩或已审核报单待核对')

    amount, earliest = original_income, report.audited_at
    aftersale_start = order.completed_at
    execution = share = None
    if order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
        refund = order.refund_records.get()
        refund_at, returned = verified_card_refund_posting(refund)
        execution = refund.negotiation_execution
        share = execution.shares.get()
        amount = share.retained_income
        aftersale_start = negotiated_aftersale_start(order, execution, assignment, share)
        earliest = max(earliest, refund_at, execution.termination_processed_at)
        if (returned.payment_id != payment.pk or execution.finalized_at != order.settled_at
                or execution.termination_processed_at > order.settled_at or execution.inviter_transaction_id
                or execution.rounding_transaction_id or share.settled_at != assignment.settled_at
                or share.settled_report_id != report.pk or share.report_submitted_at != report.submitted_at
                or amount + order.shop_income != order.amount - refund.amount):
            raise ValueError('店存卡订单的返卡或净结算凭证待核对')
    elif (order.payment_status != Order.PaymentStatus.PAID or order.refunded_at
          or order.refund_records.exists() or hasattr(payment, 'principal_return')):
        raise ValueError('店存卡订单的原扣退款状态待核对')

    earliest = max(earliest, report.submitted_at + timedelta(hours=order.service_freeze_hours),
                   aftersale_start + timedelta(hours=order.service_aftersale_hours))
    if order.settled_at < earliest:
        raise ValueError('店存卡订单的结算早于原冻结或售后时限')

    provider_remark = f'订单收入：{order.order_no}'
    shop_remark = f'平台收入：{order.order_no}'
    credits = list(order.transactions.filter(
        Q(tx_type__in=('INCOME', 'SHOP_INCOME')) | Q(remark__in=(provider_remark, shop_remark))
    ).select_related('wallet__user'))
    expected = {kind: value for kind, value in (('INCOME', amount), ('SHOP_INCOME', order.shop_income)) if value}
    by_kind = {credit.tx_type: credit for credit in credits}
    if len(credits) != len(expected) or by_kind.keys() != expected.keys():
        raise ValueError('店存卡订单的已入账分账待核对')
    provider, shop = by_kind.get('INCOME'), by_kind.get('SHOP_INCOME')
    if ((provider and ((provider.wallet.account_id, provider.wallet.user_id) != (
            order.provider_account_id, order.provider_id)
            or not _matched_credit(provider, amount, earliest=earliest, remark=provider_remark)))
            or (shop and (not shop.wallet.user_id or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or not _matched_credit(shop, order.shop_income, earliest=earliest, remark=shop_remark)))
            or (provider and shop and provider.created_at > shop.created_at)
            or (execution and (share.income_transaction_id, execution.shop_transaction_id) != (
                provider.pk if provider else None, shop.pk if shop else None))):
        raise ValueError('店存卡订单的已入账分账待核对')
    return payment, provider, refund.amount if execution else 0
