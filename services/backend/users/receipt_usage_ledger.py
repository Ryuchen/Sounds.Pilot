"""Receipt-local ledger primitives for controlled business writers.

All callers must write their underlying allocation/release and this ledger in
one tenant transaction. Until every writer does so this module must not be
used to authorize spending or replace existing reconciliation.
"""
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from stores.context import current_store
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from common.canonical_json import digest as compute_digest
from .models import PassReceiptUsageEvent, PassReceiptUsageState, PassRefundRepaymentReceipt
from .receipt_usage_guard import history_reads, preserve_sources, transfer_proofs

ZERO_HASH = '0' * 64
KINDS = {'PASS', 'ORDER', 'ORDER_100', 'RELEASE', 'RELEASE_100', 'REFERRAL', 'REFERRAL_RELEASE'}
RELEASE_ORIGINAL_KIND = {'RELEASE': 'ORDER', 'RELEASE_100': 'ORDER_100'}
HUNDREDTHS_PER_RECEIPT_UNIT = COIN_HUNDREDTHS // LEGACY_COIN_UNITS


def _used_coin_hundredths(totals):
    legacy = totals['PASS'] + totals['ORDER'] + totals['REFERRAL'] - totals['REFERRAL_RELEASE'] - totals['RELEASE']
    return legacy * HUNDREDTHS_PER_RECEIPT_UNIT + totals['ORDER_100'] - totals['RELEASE_100']


def available_coin_hundredths(receipt, state):
    return receipt.amount * HUNDREDTHS_PER_RECEIPT_UNIT - _used_coin_hundredths(_totals(state))


def _totals(state):
    return {'PASS': state.pass_units, 'ORDER': state.order_units, 'ORDER_100': state.order_coin_hundredths,
            'REFERRAL': state.referral_units, 'REFERRAL_RELEASE': state.referral_released_units,
            'RELEASE': state.released_units, 'RELEASE_100': state.released_coin_hundredths}


def _locked_receipt(receipt_id, *, with_state=False):
    testing = getattr(settings, 'RECEIPT_USAGE_LEDGER_INTERNAL_TESTING', False) is True
    formal = getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True
    if not (testing or formal):
        raise ValidationError('到账用途账本尚未开放')
    store = current_store()
    connection = transaction.get_connection()
    if (not connection.in_atomic_block or store is None or store.database_alias != connection.alias
            or type(receipt_id) is not int or receipt_id <= 0):
        raise ValidationError('到账账本必须在对应门店事务内操作')
    if testing:
        from orders.points_checkout import require_isolated_checkout
        from rest_framework.exceptions import ValidationError as RestValidationError
        try:
            require_isolated_checkout()
        except RestValidationError as exc:
            raise ValidationError('到账用途测试账本仅限隔离环境') from exc
    elif connection.vendor != 'mysql':
        raise ValidationError('正式到账用途账本仅支持 MySQL')
    from copy import deepcopy

    proofs = transfer_proofs()
    cache_key = (_locked_receipt, receipt_id, testing, formal)
    scoped = proofs is not None and receipt_id in history_reads.get().receipts
    if scoped and cache_key in proofs:
        return deepcopy(proofs[cache_key])
    rows = PassRefundRepaymentReceipt.objects.select_for_update()
    if with_state:
        rows = rows.select_related('usage_state')
    receipt = rows.filter(pk=receipt_id).first()
    if not receipt or not receipt.verified_at or not receipt.verified_by:
        raise ValidationError('到账不存在或尚未核实')
    if not testing:
        from .receipt_usage_sources import _require_current_unlocked_reads
        _require_current_unlocked_reads()
    if scoped and with_state:
        proofs[cache_key] = deepcopy(receipt)
    return receipt


def _digest(receipt, version, key, kind, allocation_key, amount, source_digest, previous):
    data = [current_store().slug, receipt.pk, receipt.request_key, receipt.amount,
            version, key, kind, allocation_key, amount, source_digest, previous]
    return compute_digest(data, sorted_keys=False)


def _apply(positions, totals, kind, key, amount, version, limit):
    """写入与独立复算共用同一个余额裁决。各原分配、各精度不得混用。建账键为 order:<原分配号>。"""
    original = RELEASE_ORIGINAL_KIND.get(kind, 'REFERRAL' if kind == 'REFERRAL_RELEASE' else kind)
    entries = positions.setdefault(original, {})
    entry = entries.get(key)
    if original == kind:
        if entry is not None or (kind in ('ORDER', 'ORDER_100') and
                key in positions.get('ORDER_100' if kind == 'ORDER' else 'ORDER', {})):
            raise ValidationError('到账分配凭据已登记')
        entries[key] = [amount, 0, version]
    else:
        if not entry or entry[1] + amount > entry[0]:
            raise ValidationError('释放金额超过对应订单的到账分配')
        if kind == 'REFERRAL_RELEASE' and (entry[1] or amount != entry[0]):
            raise ValidationError('推荐佣金退款分配只能完整释放一次')
        entries[key] = [entry[0], entry[1] + amount, version]
    totals[kind] += amount
    if _used_coin_hundredths(totals) > limit:
        raise ValidationError('到账用途事件金额不守恒')


def _snapshot(receipt, state, positions):
    # 快照只保留按分配的原额、累计释放和末次事件版本。请求及原始凭证仍以事件表为准。
    binding = [current_store().slug, receipt.pk, receipt.request_key, receipt.amount,
               state.version, state.chain_hash, _totals(state), positions]
    return {'version': state.version, 'head': state.chain_hash, 'positions': positions,
            'digest': compute_digest(binding, sorted_keys=True)}


def _validate_state(receipt, state, *, lock, before=None, events_by_request=None, replay_key=None):
    """Validate the full state or only the events before a reporting boundary."""
    totals = dict.fromkeys(KINDS, 0)
    # 仅在锁、版本、店库连接和授权均未变化时，允许从已核清的余额继续追加。
    proofs = transfer_proofs(receipt=receipt) if lock and before is None else None
    key = (_validate_state, receipt.pk, receipt.request_key, receipt.amount, receipt.usage_version,
           state.pk, state.version, state.chain_hash, tuple(_totals(state).items()))
    if proofs is not None and key in proofs and state.funding_snapshot is not None:
        snapshot_hash, requests = proofs[key]
        if snapshot_hash != compute_digest(state.funding_snapshot):
            raise ValidationError('订单补资快照与到账事件不一致，请先核对')
        if events_by_request is not None:
            events_by_request.update(requests)
        if replay_key is None:
            return state
        return state.events.get(request_key=replay_key) if replay_key in requests else None
    positions = {}
    existing = None
    if proofs is not None and events_by_request is None:
        events_by_request = {}
    previous = ZERO_HASH
    def event_pages():
        events = state.events.select_for_update() if lock else state.events.all()
        if before is not None:
            events = events.filter(created_at__lt=before)
        last = 0
        while True:
            page = list(events.filter(version__gt=last).order_by('version')[:256])
            if not page:
                break
            yield from page
            if len(page) < 256:
                break
            last = page[-1].version
    count = 0
    for version, row in enumerate(event_pages(), 1):
        count = version
        expected = _digest(receipt, version, row.request_key, row.kind, row.allocation_key,
                           row.amount, row.source_digest, previous)
        if (row.version != version or row.kind not in KINDS or row.amount <= 0
                or not row.allocation_key or row.allocation_key != row.allocation_key.strip()
                or not re.fullmatch(r'[0-9a-f]{64}', row.source_digest)
                or row.previous_hash != previous or row.event_hash != expected):
            raise ValidationError('到账用途事件凭据不一致，请先核对')
        if events_by_request is not None:
            if row.request_key in events_by_request:
                raise ValidationError('到账用途来源请求编号重复')
            events_by_request[row.request_key] = (row.kind, row.allocation_key, row.amount, row.source_digest)
        if row.request_key == replay_key:
            existing = row
        _apply(positions, totals, row.kind, row.allocation_key, row.amount, version,
               receipt.amount * HUNDREDTHS_PER_RECEIPT_UNIT)
        previous = row.event_hash
    if before is not None:
        return
    if (receipt.usage_version != state.version or (state.version, state.chain_hash) != (count, previous)
            or _totals(state) != totals):
        raise ValidationError('到账用途汇总与事件不一致，请先核对')
    snapshot = _snapshot(receipt, state, positions)
    if state.funding_snapshot is not None and compute_digest(state.funding_snapshot) != compute_digest(snapshot):
        raise ValidationError('订单补资快照与到账事件不一致，请先核对')
    state.funding_snapshot = snapshot
    if proofs is not None:
        proofs[key] = (compute_digest(snapshot), dict(events_by_request))
    return existing if replay_key is not None else state


def _validate_locked(receipt, state):
    return _validate_state(receipt, state, lock=True)


def initialize_empty_locked(receipt_id):
    """Initialize only a verified receipt with no pre-existing allocations."""
    receipt = _locked_receipt(receipt_id, with_state=True)
    state = getattr(receipt, 'usage_state', None)
    if state:
        return _validate_locked(receipt, state)
    if receipt.usage_version is not None:
        raise ValidationError('到账用途版本存在但账本缺失，请先核对')
    from .pass_repayment import points_funding_table_exists
    if not points_funding_table_exists():
        raise ValidationError('订单补资表尚未就绪，无法初始化到账用途')
    from orders.models import OrderPointsFundingAllocation, ReferralRefundFunding
    if (receipt.allocations.select_for_update().exists()
            or OrderPointsFundingAllocation.objects.select_for_update().filter(receipt=receipt).exists()
            or ReferralRefundFunding.objects.select_for_update().filter(receipt=receipt).exists()):
        raise ValidationError('到账已有分配记录，须先人工核对，不能按空账初始化')
    with transaction.atomic():
        state = PassReceiptUsageState(receipt=receipt)
        state.funding_snapshot = _snapshot(receipt, state, {})
        state.save(force_insert=True)
        receipt.usage_version = 0
        receipt.save(update_fields=['usage_version'])
    return state


def append_locked(receipt_id, *, request_key, kind, allocation_key, amount, source_digest):
    """Append one idempotent event under the receipt lock in the caller transaction."""
    receipt = _locked_receipt(receipt_id, with_state=True)
    if (not isinstance(request_key, str) or not request_key or request_key != request_key.strip()
            or len(request_key) > 160 or not isinstance(kind, str) or kind not in KINDS or not isinstance(allocation_key, str)
            or not allocation_key or allocation_key != allocation_key.strip() or len(allocation_key) > 160
            or type(amount) is not int or amount <= 0
            or amount > 2147483647 or not isinstance(source_digest, str)
            or not re.fullmatch(r'[0-9a-f]{64}', source_digest)):
        raise ValidationError('到账用途事件参数无效')
    state = getattr(receipt, 'usage_state', None)
    if not state:
        raise ValidationError('到账用途账本尚未初始化')
    existing = _validate_state(receipt, state, lock=True, replay_key=request_key)
    if existing is not None:
        if (existing.kind, existing.allocation_key, existing.amount, existing.source_digest) != (
                kind, allocation_key, amount, source_digest):
            raise ValidationError('到账用途请求编号已用于其他操作')
        return existing
    version = state.version + 1
    values = _totals(state)
    positions = state.funding_snapshot['positions']
    _apply(positions, values, kind, allocation_key, amount, version, receipt.amount * HUNDREDTHS_PER_RECEIPT_UNIT)
    digest = _digest(receipt, version, request_key, kind, allocation_key, amount, source_digest, state.chain_hash)
    # A caller might catch an error inside its wider transaction. Keep the
    # event and materialized counters indivisible even in that case.
    state_fields = ('funding_snapshot', 'version', 'pass_units', 'order_units', 'referral_units',
                    'referral_released_units', 'released_units', 'order_coin_hundredths',
                    'released_coin_hundredths', 'chain_hash')
    event = PassReceiptUsageEvent(state=state, version=version, request_key=request_key,
        kind=kind, allocation_key=allocation_key, amount=amount, source_digest=source_digest,
        previous_hash=state.chain_hash, event_hash=digest)
    updates = {PassReceiptUsageState: (state.pk, state_fields), PassRefundRepaymentReceipt: (receipt.pk, {'usage_version'})}
    with preserve_sources(insert=lambda row: row is event, updates=updates, receipt=receipt), transaction.atomic():
        event.save(force_insert=True)
        (state.version, state.pass_units, state.order_units, state.referral_units,
         state.referral_released_units, state.released_units, state.order_coin_hundredths,
         state.released_coin_hundredths, state.chain_hash) = (
            version, values['PASS'], values['ORDER'], values['REFERRAL'], values['REFERRAL_RELEASE'], values['RELEASE'],
            values['ORDER_100'], values['RELEASE_100'], digest)
        state.funding_snapshot = _snapshot(receipt, state, positions)
        state.save(update_fields=state_fields)
        receipt.usage_version = version
        receipt.save(update_fields=['usage_version'])
    return event


def verify_locked(receipt_id):
    """Use current reads without locking or authorizing any order."""
    receipt = _locked_receipt(receipt_id, with_state=True)
    state = getattr(receipt, 'usage_state', None)
    if not state:
        raise ValidationError('到账用途账本尚未初始化')
    return _validate_locked(receipt, state)
