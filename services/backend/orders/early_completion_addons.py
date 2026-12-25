"""Unperformed paid add-ons refunded atomically with an hourly early completion."""
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .addon_refund import _source_plan
from .models import (OrderAddonCompletion, OrderAddonConsumption, OrderAddonPayment,
                     OrderAddonSettlement, OrderSegmentAddonSettlement)
from .settlement import SettlementError

ADDON_REFUND_SCOPE = 'hourly_early_completion_addon'


def _locked_payment(order, payment_id, *, lock):
    query = OrderAddonPayment.objects.select_related(
        'intent', 'intent__segment__attribution', 'buyer_transaction__wallet').filter(
        pk=payment_id, intent__order=order)
    if lock:
        query = query.select_for_update()
    payment = query.first()
    if not payment:
        raise SettlementError('所选加购付款不属于本订单，须核对')
    return payment


def _performed(payment):
    return bool(
        payment.completion_requests.filter(status__in=('PENDING', 'ACCEPTED')).exists()
        or OrderAddonCompletion.objects.filter(payment=payment, status='ACCEPTED').exists()
        or OrderAddonSettlement.objects.filter(payment=payment).exists()
        or OrderSegmentAddonSettlement.objects.filter(payment=payment).exists()
        or OrderAddonConsumption.objects.filter(payment=payment).exists()
        or payment.handovers.exists()
    )


def snapshot(order, payment_id, *, lock=False):
    if type(payment_id) is not int or isinstance(payment_id, bool) or payment_id <= 0:
        raise SettlementError('加购付款编号无效')
    payment = _locked_payment(order, payment_id, lock=lock)
    intent, tx = payment.intent, payment.buyer_transaction
    units = payment.coin_units_per_coin
    if (intent.order_id != order.pk or intent.buyer_id != order.customer_account_id
            or intent.provider_id != order.provider_account_id
            or intent.segment.attribution.order_id != order.pk
            or units not in (LEGACY_COIN_UNITS, 100)
            or tx.coin_units_per_coin != units):
        raise SettlementError('所选加购付款归属或单位待核对')
    if payment.refund_records.exists() or _performed(payment):
        raise SettlementError('所选加购已退款、已履约或正在变更他人，不能随主单退回')
    from .addon_payment import verify_original_payment
    try:
        verify_original_payment(payment)
    except ValidationError as exc:
        raise SettlementError('所选加购原付款凭证待核对') from exc
    if (tx.order_id is not None or tx.wallet.account_id != intent.buyer_id
            or tx.tx_type != Transaction.TxType.PAY or tx.status != Transaction.Status.SUCCESS
            or tx.reversal_of_id or tx.reversals.exists()
            or tx.balance_before + tx.amount != tx.balance_after
            or not payment.matches_buyer_debit_amount()):
        raise SettlementError('所选加购原扣款流水待核对')
    allocations = list(payment.allocations.select_related('lot').order_by('pk'))
    if not allocations or any(row.refunded_amount for row in allocations):
        raise SettlementError('所选加购原资金来源或历史退款待核对')
    source_plan = _source_plan(payment, intent.amount, original_allocations=allocations)
    expected = payment.funding_amount(intent.amount)
    if (sum(part['amount_raw'] for part in source_plan) != expected
            or {part['allocation_id'] for part in source_plan} != {row.pk for row in allocations}):
        raise SettlementError('所选加购原付款来源不完整，不能全额退回')
    buyer_units = tx.wallet.coin_units_per_coin
    buyer_amount = convert_coin_units(intent.amount, LEGACY_COIN_UNITS, buyer_units)
    if buyer_amount != -tx.amount or buyer_amount <= 0:
        raise SettlementError('所选加购实付金额待核对')
    addon_pending = min(payment.provider_income, intent.amount)
    return {
        'version': 1, 'payment_id': payment.pk, 'intent_id': intent.pk,
        'addon_name': intent.addon_name, 'amount': intent.amount,
        'payment_units': units, 'buyer_units': buyer_units, 'buyer_amount': buyer_amount,
        'buyer_wallet_id': tx.wallet_id, 'buyer_transaction_id': tx.pk,
        'source_plan': source_plan, 'provider_id': intent.provider_id,
        'provider_income': payment.provider_income, 'store_income': payment.store_income,
        'commission_fee': payment.commission_fee,
        'addon_pending_deduction': addon_pending,
        'main_pending_deduction': intent.amount - addon_pending,
        'segment_id': intent.segment_id,
    }


def selected_snapshots(order, payment_ids, *, lock=False):
    if payment_ids is None:
        payment_ids = []
    if not isinstance(payment_ids, list):
        raise ValidationError('选中加购须为付款编号列表')
    if any(type(value) is not int or isinstance(value, bool) or value <= 0 for value in payment_ids):
        raise ValidationError('选中加购付款编号必须为正整数')
    if len(set(payment_ids)) != len(payment_ids):
        raise ValidationError('选中加购付款编号不能重复')
    return [snapshot(order, payment_id, lock=lock) for payment_id in sorted(payment_ids)]


def execute_locked(order, snapshots, *, operator, operator_account):
    from engagement.funding_wallet import lock_refund_lots, restore_source_locked
    from wallet.services import get_wallet
    from .addon_payment import verify_original_payment
    from .refunds import post_refund_locked

    if not snapshots:
        return []
    wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                        for_update=True, create=False, bind_missing=False)
    if (not wallet or not wallet.is_active
            or wallet.pk != snapshots[0]['buyer_wallet_id']
            or wallet.coin_units_per_coin != snapshots[0]['buyer_units']):
        raise SettlementError('老板钱包不可用于加购退款或单位已变化')
    total = sum(item['buyer_amount'] for item in snapshots)
    if wallet.balance + total > coin_amount_limit(wallet.coin_units_per_coin):
        raise SettlementError('加购退款后钱包余额超过系统范围')
    results = []
    for item in snapshots:
        current = snapshot(order, item['payment_id'], lock=True)
        if current != item:
            raise SettlementError('所选加购的方案已变化，须重新确认')
        if (item['buyer_wallet_id'] != wallet.pk
                or item['buyer_units'] != wallet.coin_units_per_coin):
            raise SettlementError('所选加购的退款钱包或单位待核对')
        payment = OrderAddonPayment.objects.select_related('intent').get(pk=item['payment_id'])
        try:
            verify_original_payment(payment)
        except ValidationError as exc:
            raise SettlementError('所选加购原付款凭证待核对') from exc
        allocations = {row.pk: row for row in payment.allocations.select_for_update().order_by('pk')}
        if set(allocations) != {part['allocation_id'] for part in item['source_plan']}:
            raise SettlementError('所选加购原付款批次待核对')
        lots = lock_refund_lots(order.customer_account_id,
            {row.lot_id for row in allocations.values()}, '所选加购原资金来源待核对')
        for part in item['source_plan']:
            allocation = allocations[part['allocation_id']]
            if allocation.refunded_amount:
                raise SettlementError('所选加购已存在退款，请先核对')
            restore_source_locked(allocation, lots[allocation.lot_id], part['amount_raw'],
                                  item['payment_units'], wallet.coin_units_per_coin)
        buyer_tx = post_refund_locked(wallet, item['buyer_amount'], wallet.coin_units_per_coin,
            order=None, operator=operator, operator_account=operator_account,
            remark=f'订单 {order.order_no} 加购退款')
        results.append({
            **item, 'buyer_transaction_id': buyer_tx.pk,
            'buyer_amount': buyer_tx.amount, 'buyer_units': buyer_tx.coin_units_per_coin,
            'operator_account_id': operator_account.pk if operator_account else None,
            'refund_kind': ADDON_REFUND_SCOPE,
        })
    return results


def _entry_for(refund, payment_id):
    if not refund or not isinstance(refund.benefit_effects, dict):
        return None
    entries = refund.benefit_effects.get('hourly_completion_addons')
    if not isinstance(entries, list):
        return None
    matches = [row for row in entries if isinstance(row, dict) and row.get('payment_id') == payment_id]
    if len(matches) > 1:
        raise ValidationError('提前完成加购退款凭证重复')
    return matches[0] if matches else None


def verify_payment_refund(payment, rows):
    from .models import EarlyCompletionHours

    agreement = EarlyCompletionHours.objects.filter(
        order_id=payment.intent.order_id, applied_at__isnull=False).select_related('refund').first()
    if not agreement:
        return False
    entry = _entry_for(agreement.refund, payment.pk)
    if not entry:
        snapshot = agreement.plan_snapshot if isinstance(agreement.plan_snapshot, dict) else {}
        entries = snapshot.get('applied_addons') if isinstance(snapshot.get('applied_addons'), list) else []
        matches = [row for row in entries if isinstance(row, dict) and row.get('payment_id') == payment.pk]
        if len(matches) > 1:
            raise ValidationError('提前完成加购退款凭证重复')
        entry = matches[0] if matches else None
    if not entry:
        return False
    if payment.refund_records.exists():
        raise ValidationError('提前完成加购已存在标准退款凭证')
    tx = Transaction.objects.select_related('wallet').filter(pk=entry.get('buyer_transaction_id')).first()
    expected_buyer = convert_coin_units(payment.intent.amount, LEGACY_COIN_UNITS,
                                        payment.buyer_transaction.coin_units_per_coin)
    recorded = sum(row.refunded_amount for row in rows)
    if (entry.get('refund_kind') != ADDON_REFUND_SCOPE
            or entry.get('payment_units') != payment.coin_units_per_coin
            or entry.get('amount') != payment.intent.amount
            or entry.get('intent_id') != payment.intent_id
            or not tx or tx.order_id is not None or tx.wallet.account_id != payment.intent.buyer_id
            or tx.tx_type != Transaction.TxType.REFUND or tx.status != Transaction.Status.SUCCESS
            or tx.reversal_of_id or tx.reversals.exists() or tx.amount != expected_buyer
            or tx.balance_before + tx.amount != tx.balance_after
            or entry.get('buyer_amount') != expected_buyer
            or entry.get('buyer_units') != payment.buyer_transaction.coin_units_per_coin
            or recorded != payment.funding_amount(payment.intent.amount)
            or any(row.refunded_amount != row.amount for row in rows)):
        raise ValidationError('提前完成加购退款流水或来源待核对')
    plan = _source_plan(payment, payment.intent.amount,
                        original_allocations=rows, returned={row.pk: 0 for row in rows})
    if entry.get('source_plan') != plan:
        raise ValidationError('提前完成加购原付款批次待核对')
    return True
