"""协商已确认并锁定订单后，在同一门店事务内写入原付款退款和本人承担。"""
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from club_accounts.models import LegacyAccountMap
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import Wallet
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units

from .models import OrderRefund
from .negotiation_financial import original_payment
from .payment_calculation import RECOVERY_ORDER, waterfall


def lock_original_payment(order, *, followup_units=None):
    """只认本单唯一的成功主付款。加购有独立付款和退款记录。"""
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('须在本店退款事务内核对原付款')
    payment = original_payment(order, lock=True, legacy_only=followup_units is not None)
    wallet = payment.wallet
    if not wallet.is_active:
        raise ValidationError('老板原付款钱包待核对')
    if followup_units is not None:
        if wallet.coin_units_per_coin != LEGACY_COIN_UNITS:
            raise ValidationError('老板原付款钱包待核对')
        if wallet.balance + followup_units > coin_amount_limit(LEGACY_COIN_UNITS):
            raise ValidationError('老板钱包不可用或余额超出范围')
    return payment


def lock_provider_funds(assignments, scope):
    profiles = {p.account_id: p for p in EscortProfile.objects.select_for_update().filter(
        account_id__in=scope).order_by('pk')}
    user_ids = [assignments[account].provider_id for account in scope]
    wallets = list(Wallet.objects.select_for_update().filter(
        Q(account_id__in=scope) | Q(user_id__in=user_ids)).order_by('pk'))
    return profiles, wallets


def matched_wallet_locked(assignment, profile, wallets):
    account_id, user_id = assignment.provider_account_id, assignment.provider_id
    matches = [w for w in wallets if w.account_id == account_id or w.user_id == user_id]
    if (not profile or profile.user_id != user_id or profile.deposit_paid < 0
            or not LegacyAccountMap.objects.select_for_update().filter(
                account_id=account_id, legacy_user_id=user_id).exists()
            or len(matches) > 1 or any(not w.is_active or w.balance < 0
                or w.account_id not in (None, account_id) or w.user_id not in (None, user_id) for w in matches)):
        raise ValidationError('陪玩钱包或押金归属不完整，请先核对')
    return matches[0] if matches else None


def provider_plan(term, assignment, profile, wallet, deposit_available, *, preview=None):
    if preview is None:
        deductions, missing = waterfall(term['burden_units'], {
            'PENDING': term['original_income_units'], 'WALLET': wallet.balance if wallet else 0,
            'DEPOSIT': deposit_available,
        }, RECOVERY_ORDER)
        pending, available, deposit = deductions['PENDING'], deductions['WALLET'], deductions['DEPOSIT']
    else:
        # 原生积分签署时已换算钱包和押金单位，不按旧单位再扣一次。
        pending = min(term['burden_units'], term['original_income_units'])
        available, deposit, missing = preview['wallet_units'], preview['deposit_units'], preview['shortfall_units']
    return {'account_id': term['account_id'], 'assignment': assignment, 'profile': profile, 'wallet': wallet,
            'pending_units': pending, 'wallet_units': available, 'deposit_units': deposit, 'shortfall_units': missing}


def debit_provider_locked(refund, assignment, wallet, amount, *, units=LEGACY_COIN_UNITS, points=False):
    if (not transaction.get_connection().in_atomic_block or assignment.order_id != refund.order_id
            or not wallet or wallet.account_id != assignment.provider_account_id
            or wallet.user_id != assignment.provider_id or type(amount) is not int or amount <= 0):
        raise ValidationError('退款承担人与本人钱包不一致')
    label = '积分协商退款承担' if points else '协商退款承担'
    from .refunds import post_refund_locked
    return post_refund_locked(wallet, -amount, units, order=refund.order, operator=refund.operator,
        operator_account=refund.operator_account, remark=f'{label}：{refund.order.order_no}')


def credit_buyer_locked(order, payment, proposal, allocations, *, operator, legacy_operator, request_id, units):
    if (not transaction.get_connection().in_atomic_block or payment.order_id != order.pk
            or proposal.case.order_id != order.pk or proposal.refund_units <= 0):
        raise ValidationError('协商退款与原付款不一致')
    from .refunds import post_refund_locked, request_fingerprint
    refund = OrderRefund.objects.create(order=order, amount=proposal.refund_units, reason=proposal.explanation,
        operator=legacy_operator, operator_account=operator, client_request_id=request_id,
        request_fingerprint=request_fingerprint(proposal.refund_units, proposal.explanation,
                                                {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash}),
        negotiated_allocation=allocations)
    credit = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    return refund, post_refund_locked(payment.wallet, credit, units, order=order, operator=legacy_operator,
        operator_account=operator, remark=f'协商退款：{order.order_no}')


def credit_followup_locked(order, payment, proposal, allocations, *, operator, legacy_operator, request_id, vip_operation):
    from engagement.funding_wallet import refund_locked_order_funding
    from engagement.refunds import reverse_refund_benefits
    from engagement.services import reverse_order_points

    refund, credit = credit_buyer_locked(order, payment, proposal, allocations, operator=operator,
        legacy_operator=legacy_operator, request_id=request_id, units=LEGACY_COIN_UNITS)
    refund_locked_order_funding(order, payment.wallet, refund.amount)
    reverse_order_points(order, refund=refund)
    refund.benefit_effects = reverse_refund_benefits(order, refund, operator, vip_operation=vip_operation)
    refund.benefit_effects['negotiation_execution_version'] = 1
    return refund, credit
