"""Persist and recover an adjustment from the actual posted transaction."""
import re

from django.urls import Resolver404, resolve

from common.canonical_json import digest
from .models import IdempotencyKey, Transaction
from .money import coin_amount_limit
from .services import DERIVED_KEY_PREFIX, normalize_request_id

SCOPE = 'admin.adjust'
BALANCE_FIELDS = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')


class AdjustmentReceiptError(ValueError):
    pass


def adjustment_fingerprint(wallet_id, amount, kind, remark, units):
    intent = [str(wallet_id), amount, kind, remark, units]
    return digest(intent, sorted_keys=False, ascii_safe=False)


def has_unverified_principal_adjustment(wallet_id, source_keys):
    """A linked adjustment receipt must prove principal before the lot can fund it."""
    transaction_ids = [int(key.removeprefix('wallet-adjust:')) for key in source_keys
                       if re.fullmatch(r'wallet-adjust:[1-9][0-9]{0,18}', key)]
    transaction_ids = [pk for pk in transaction_ids if pk <= (1 << 63) - 1]
    if not transaction_ids:
        return False
    postings = Transaction.objects.filter(pk__in=transaction_ids, wallet_id=wallet_id,
        tx_type=Transaction.TxType.ADJUST, status=Transaction.Status.SUCCESS, amount__gt=0,
        operator_account_id__isnull=False, reversal_of__isnull=True)
    evidence = {tx.pk: tx for tx in postings}
    if not evidence:
        return False
    receipts = IdempotencyKey.objects.filter(scope=SCOPE, response__transaction_id__in=evidence.keys(),
        account_id__in={tx.operator_account_id for tx in evidence.values()})
    for receipt in receipts:
        result = receipt.response
        if not isinstance(result, dict) or type(result.get('transaction_id')) is not int:
            continue
        tx = evidence.get(result['transaction_id'])
        if tx is None or tx.operator_account_id != receipt.account_id:
            continue
        if ((result.get('id'), result.get('balance'), result.get('coin_units_per_coin')) !=
                (wallet_id, tx.balance_after, tx.coin_units_per_coin)
                or tx.balance_before + tx.amount != tx.balance_after
                or not _matches_adjustment(tx, receipt, 'PREPAID')):
            return True
    return False


def compensation_credit(lot, wallet_id):
    """只证明老板收到的调账款，不能由此推断责任人已缴款。"""
    if lot.kind != 'COMPENSATION' or not re.fullmatch(r'wallet-adjust:[1-9][0-9]{0,18}', lot.source_key):
        return None
    pk = int(lot.source_key.split(':')[1])
    if pk > (1 << 63) - 1:
        return None
    tx = Transaction.objects.filter(pk=pk, wallet_id=wallet_id, wallet__account_id=lot.account_id,
        tx_type=Transaction.TxType.ADJUST, status=Transaction.Status.SUCCESS, amount__gt=0,
        operator_account_id__isnull=False, reversal_of__isnull=True, reversals__isnull=True).first()
    if not tx or tx.balance_before + tx.amount != tx.balance_after:
        return None
    receipts = list(IdempotencyKey.objects.filter(account_id=tx.operator_account_id, scope=SCOPE,
        response__transaction_id=tx.pk)[:2])
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    result = receipt.response
    if ((result.get('id'), result.get('balance'), result.get('coin_units_per_coin')) !=
            (wallet_id, tx.balance_after, tx.coin_units_per_coin)
            or not _matches_adjustment(tx, receipt, 'COMPENSATION')):
        return None
    return tx


def _matches_adjustment(tx, receipt, kind):
    def matches(wallet_route):
        return receipt.request_fingerprint == adjustment_fingerprint(
            wallet_route, tx.amount, kind, tx.remark, tx.coin_units_per_coin)

    if matches(tx.wallet_id):
        return True
    # Adjustment fingerprints preserve the locator from the request URL.
    from console.models import AdminAuditLog
    audits = AdminAuditLog.objects.filter(operator_account_id=receipt.account_id, resource='wallets',
        method='POST', status_code=200)
    original_route = None
    for path, body in audits.order_by().values_list('path', 'request_body').iterator():
        if not isinstance(body, dict) or normalize_request_id(body.get('client_request_id')) != receipt.request_id:
            continue
        try:
            route = resolve(path)
            if route.url_name != 'admin-wallet-adjust':
                continue
            wallet_route = route.kwargs['pk']
            if int(wallet_route) != tx.wallet_id:
                continue
        except (Resolver404, ValueError):
            continue
        if original_route is not None:
            return False
        original_route = wallet_route
    return original_route is not None and matches(original_route)


def find_adjustment_receipt(actor, key, fingerprint, wallet_id, amount, remark, units, *, lock=False):
    key = normalize_request_id(key)
    if not key or key.startswith(DERIVED_KEY_PREFIX):
        return None
    receipts = IdempotencyKey.objects.filter(account=actor, request_id=key)
    if lock:
        receipts = receipts.select_for_update()
    receipt = receipts.first()
    if receipt is None:
        return None
    if receipt.scope != SCOPE:
        raise AdjustmentReceiptError('该请求编号已使用或原调账内容不同')
    if not receipt.request_fingerprint:
        raise AdjustmentReceiptError('原调账未保存可核对回执，请核查流水')
    if receipt.request_fingerprint != fingerprint:
        raise AdjustmentReceiptError('该请求编号已使用或原调账内容不同')
    result = receipt.response
    limit = coin_amount_limit(units)
    if (not isinstance(result, dict) or str(result.get('id')) != str(wallet_id)
            or result.get('coin_units_per_coin') != units
            or type(result.get('transaction_id')) is not int
            or any(type(result.get(field)) is not int or not 0 <= result[field] <= limit for field in BALANCE_FIELDS)):
        raise AdjustmentReceiptError('原调账回执待核对')
    tx = Transaction.objects.filter(pk=result['transaction_id'], wallet_id=wallet_id, operator_account=actor,
        tx_type=Transaction.TxType.ADJUST, status=Transaction.Status.SUCCESS, amount=amount, remark=remark,
        coin_units_per_coin=units, reversal_of__isnull=True).first()
    if not tx or tx.balance_after != result['balance'] or tx.balance_before + tx.amount != tx.balance_after:
        raise AdjustmentReceiptError('原调账流水待核对')
    return result


def save_adjustment_receipt(actor, key, fingerprint, wallet, tx):
    result = {
        'id': wallet.pk, 'transaction_id': tx.pk, 'coin_units_per_coin': tx.coin_units_per_coin,
        **{field: getattr(wallet, field) for field in BALANCE_FIELDS},
    }
    changed = IdempotencyKey.objects.filter(account=actor, request_id=normalize_request_id(key),
        scope=SCOPE, response__isnull=True).update(request_fingerprint=fingerprint, response=result)
    if changed != 1:
        raise AdjustmentReceiptError('调账请求与回执不一致')
    return result
