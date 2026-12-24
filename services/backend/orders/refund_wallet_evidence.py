"""主单返款凭证。平台费要求直接关联，工资允许唯一匹配后再检查所属期间。"""
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderRefund
from .order_funds import has_reversal


def verified_refund_credit(refund, *, funds=None, check_period=None):
    """Match the recorded refund to an actual customer-wallet credit."""
    from .models import NegotiationExecution, OrderPointsRefund
    from .main_order_waiver import is_waiver_refund, read_waiver_credit
    from .legacy_funding_refunds import requires_proof, verify_posted
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verified_wallet_credit
    from .refunds import RefundError
    from .early_completion_returns import is_completion_refund, verify_refund
    from .precise_negotiation import (
        requires_discount_refund_proof, requires_fixed_refund_proof, requires_selected_principal_refund_proof,
        requires_vip_renewal_refund_proof, verified_precise_refund_credit,
    )
    from .precise_discount import verify_prestart_return
    from .precise_team_negotiation import requires_both_seats_refund_proof
    from engagement.default_funding_refunds import requires_staff_prestart_proof, verify_staff_prestart_refund
    from .settlement import SettlementError

    if funds is not None and funds.order is not refund.order:
        raise ValidationError('返款凭证与本单不符')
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
    if requires_discount_refund_proof(refund, funds=funds):
        return verified_precise_refund_credit(refund, basis_key='ordinary_discount')
    if requires_selected_principal_refund_proof(refund, funds=funds):
        return verified_precise_refund_credit(refund, basis_key='selected_principal')
    if requires_fixed_refund_proof(refund, funds=funds):
        return verified_precise_refund_credit(refund, basis_key='fixed_commission')
    if requires_vip_renewal_refund_proof(refund, funds=funds):
        return verified_precise_refund_credit(refund, basis_key='vip_renewal')
    if requires_both_seats_refund_proof(refund, funds=funds):
        return verified_precise_refund_credit(refund, basis_key='team')
    if not refund.order.in_service_at:
        try:
            verify_prestart_return(refund.order, refund)
        except SettlementError as exc:
            raise ValidationError('原优惠订单返款或退券待核对，不能核算工资') from exc
    if requires_staff_prestart_proof(refund, funds=funds):
        return verify_staff_prestart_refund(refund)
    if requires_cutover_proof(refund):
        return verified_wallet_credit(refund)

    if requires_proof(refund):
        try:
            return verify_posted(refund)
        except RefundError as exc:
            raise ValidationError('主单退款原混合资金或入账流水待核对，不能核算工资') from exc

    points = (getattr(refund, 'points_refund', None) if funds is not None else
              OrderPointsRefund.objects.filter(refund_id=refund.pk).select_related('coin_transaction__wallet').first())
    if points:
        from .points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
        if refund.pk in points_cutover_refund_ids([refund]):
            with transaction.atomic():
                verified = verify_refund_history_locked(refund.pk)
                if not verified.coin_transaction_id:
                    raise ValidationError('积分退款缺少实际返款流水，不能核算工资')
                return verified.coin_transaction
    negotiation = (getattr(refund, 'negotiation_execution', None) if funds is not None else
                   NegotiationExecution.objects.filter(refund_id=refund.pk).select_related('customer_transaction__wallet').first())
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
        if check_period is None:
            raise ValidationError('主单退款缺少直接流水关联')
        if OrderRefund.objects.filter(order_id=refund.order_id, amount=refund.amount,
                operator_id=refund.operator_id, operator_account_id=refund.operator_account_id).count() != 1:
            raise ValidationError('相同主单退款无法唯一关联钱包流水，不能核算工资')
        matches = list(Transaction.objects.filter(order_id=refund.order_id, wallet__account_id=refund.order.customer_account_id,
            tx_type='REFUND', status='SUCCESS', amount=refund.amount, operator_id=refund.operator_id,
            operator_account_id=refund.operator_account_id).select_related('wallet')[:2])
        if len(matches) != 1:
            raise ValidationError('主单退款缺少唯一可核实的钱包流水，不能核算工资')
        tx = matches[0]
    if funds is not None:
        payments = [tx for tx in funds.successful if tx.tx_type == 'PAY' and tx.amount <= 0]
    else:
        payments = list(Transaction.objects.filter(order_id=refund.order_id, tx_type='PAY', status='SUCCESS',
                                                   amount__lte=0).select_related('wallet')[:2])
    precise = negotiation and negotiation.proposal.precise_basis is not None
    units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
    if (len(payments) != 1 or payments[0].coin_units_per_coin != units or tx.coin_units_per_coin != units
            or (precise and refund.customer_transaction_id != tx.pk)):
        raise ValidationError('百分位协商退款缺少原付款及返款凭证，不能核算工资' if precise else
                              '主单退款钱包流水或发生月份待核对，不能核算工资')
    expected_credit = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    expected_debit = convert_coin_units(refund.order.amount, LEGACY_COIN_UNITS, units)
    if (tx.order_id != refund.order_id or tx.wallet.account_id != refund.order.customer_account_id
            or tx.wallet.user_id != refund.order.customer_id or tx.tx_type != 'REFUND' or tx.status != 'SUCCESS'
            or tx.amount != expected_credit or tx.operator_id != refund.operator_id
            or tx.operator_account_id != refund.operator_account_id or tx.reversal_of_id or has_reversal(tx, funds)
            or tx.balance_after != tx.balance_before + tx.amount
            or payments[0].wallet_id != tx.wallet_id
            or payments[0].amount != -expected_debit or payments[0].created_at > tx.created_at
            or payments[0].balance_after != payments[0].balance_before + payments[0].amount
            or payments[0].reversal_of_id or has_reversal(payments[0], funds)):
        raise ValidationError('主单退款钱包流水或发生月份待核对，不能核算工资')
    if not linked:
        check_period(refund, tx)
    return tx
