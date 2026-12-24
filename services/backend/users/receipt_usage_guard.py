"""Fail closed for writers not yet integrated with receipt usage accounting."""
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.conf import settings
from stores.context import current_store
from stores.db import transaction


def reject_unintegrated_locked_receipt(receipt):
    """Caller must already hold this receipt row, in its existing lock order."""
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('到账用途核对必须在门店事务内执行')
    if receipt.usage_version is not None:
        raise ValidationError('该到账已建用途账本，当前操作尚未接入，请先核对')


def isolated_allocation_state_locked(receipt):
    """Return verified state for the controlled allocation ledger."""
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('到账用途核对必须在门店事务内执行')
    if receipt.usage_version is None:
        return None
    if (getattr(settings, 'RECEIPT_USAGE_ALLOCATIONS_INTERNAL_TESTING', False) is not True
            and getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is not True):
        reject_unintegrated_locked_receipt(receipt)
    from .receipt_usage_sources import verify_allocations_locked
    return verify_allocations_locked(receipt.pk)


def _usage_scope():
    from orders.points_business_access import _scope as points_scope
    connection = transaction.get_connection()
    return connection, tuple(connection.atomic_blocks), current_store(), points_scope.get()


history_reads = ContextVar('points_addon_history_reads', default=None)


@dataclass
class ReceiptHistory:
    connection: object
    blocks: tuple
    store: object
    capability: tuple | None
    order_id: int
    receipts: frozenset
    results: dict = field(default_factory=dict)
    proofs: dict | None = None
    sources: Callable[[dict], dict] | None = None

    def active(self):
        connection, blocks, store, capability = _usage_scope()
        return (connection is self.connection and connection.in_atomic_block and not connection.needs_rollback
                and blocks == self.blocks
                and store is self.store and capability == self.capability)

    @staticmethod
    def savepoint(sql):
        # 保存点本身不改账。回滚、写入和未知语句一律清空。
        return re.fullmatch(r'(?:RELEASE )?SAVEPOINT [`"]s[0-9]+_x[0-9]+[`"]', sql)

    def invalidate_on_write(self, execute, sql, params, many, context):
        prefix = sql.lstrip(' (\t\r\n')[:7]
        if not (prefix[:6].upper() == 'SELECT' and prefix[6:].isspace() or self.savepoint(sql)):
            self.proofs.clear()
            self.results.clear()
        return execute(sql, params, many, context)


def history_scope(read_receipt_id, record):
    state = history_reads.get()
    if (state is None or read_receipt_id not in state.receipts
            or record._state.db != state.connection.alias or not state.active()):
        return None
    return state.order_id, state.results


def transfer_proofs(*, receipt=None):
    """只在当前转单订单的事务和授权范围内复用，到账须已加锁。"""
    state = history_reads.get()
    if (not state or state.proofs is None or not state.capability or state.capability[2] != state.order_id
            or state.capability[-1] not in ('transfer', 'transfer_addon') or not state.active()):
        return None
    if receipt is not None and (receipt._state.db != state.connection.alias or receipt.pk not in state.receipts):
        return None
    return state.proofs


@contextmanager
def preserve_sources(*, insert, updates, receipt=None, batch_fields=None, read_sql=None):
    """限当前本店事务。仅传递显式登记的历史输入，不传递余额、权限或核验结论。"""
    from django.db.models.lookups import Exact, In

    state = history_reads.get()
    proofs = transfer_proofs(receipt=receipt)
    if not proofs or state.connection.vendor != 'mysql' or not state.sources:
        yield
        return
    history = state.sources(proofs)
    if not history:
        yield
        return
    db = state.connection
    original = db.ops
    compiler = original.compiler
    # 仅认可本次 ORM 编译的语句和参数对象。未知写入、回滚和编译器差异均丢弃历史。
    commands = {}
    clean = True

    class Read:
        def as_sql(self, *args, **kwargs):
            sql, params = super().as_sql(*args, **kwargs)
            commands[id(sql)] = (sql, params)
            return sql, params

    class Select(Read, compiler('SQLCompiler')):
        pass

    class Aggregate(Read, compiler('SQLAggregateCompiler')):
        pass

    class Insert(compiler('SQLInsertCompiler')):
        def as_sql(self):
            batch = super().as_sql()
            query = self.query
            if (not query.on_conflict and (batch_fields is not None or len(query.objs) == 1)
                    and all(insert(row) and not any(hasattr(getattr(row, f.attname), 'resolve_expression')
                                                    for f in query.fields) for row in query.objs)):
                for sql, params in batch:
                    commands[id(sql)] = (sql, params)
            return batch

    class Update(compiler('SQLUpdateCompiler')):
        def as_sql(self):
            sql, params = super().as_sql()
            query = self.query
            where = query.where
            if not where.negated and len(where.children) == 1:
                match = where.children[0]
                target = getattr(getattr(match, 'lhs', None), 'target', None)
                pk, fields = updates.get(query.model, (None, ()))
                pk = getattr(pk, 'pk', pk)
                if (pk and isinstance(match, Exact) and target is query.model._meta.pk and match.rhs == pk
                        and all(f.name in fields and not hasattr(value, 'resolve_expression') for f, _, value in query.values)):
                    commands[id(sql)] = (sql, params)
                elif batch_fields and target and isinstance(match, (Exact, In)) and match.rhs_is_direct_value():
                    ids, fields = batch_fields.get((query.model, target.attname), ((), ()))
                    keys = match.rhs if isinstance(match, In) else (match.rhs,)
                    if ids and set(keys) <= ids and all(f.name in fields for f, _, _ in query.values):
                        commands[id(sql)] = (sql, params)
            return sql, params

    def observe(execute, sql, params, many, context):
        nonlocal clean
        if not state.savepoint(sql):
            command = commands.pop(id(sql), None)
            if not command and read_sql and not many and params and sql == read_sql(db, len(params) - 1):
                return execute(sql, params, many, context)
            if many or not command or command[0] is not sql or command[1] is not params:
                clean = False
        return execute(sql, params, many, context)

    ops = copy(original)
    overrides = {'SQLCompiler': Select, 'SQLAggregateCompiler': Aggregate,
                 'SQLInsertCompiler': Insert, 'SQLUpdateCompiler': Update}
    ops.compiler = lambda name: overrides.get(name) or compiler(name)
    db.ops = ops
    try:
        with db.execute_wrapper(observe):
            yield lambda: clean and transfer_proofs(receipt=receipt) is proofs
    finally:
        db.ops = original
    if clean and not proofs and transfer_proofs(receipt=receipt) is proofs:
        proofs.update(history)


def _receipt_details(receipt):
    return receipt._state.db, receipt.pk, receipt.usage_version, receipt.amount, receipt.verified_at, receipt.verified_by


def used_legacy_units(ledger):
    from .receipt_usage_ledger import HUNDREDTHS_PER_RECEIPT_UNIT as step

    # A legacy writer may only spend complete receipt units. Preserve the
    # leftover hundredths in the shared ledger for the next precise writer.
    precise = (ledger.order_coin_hundredths - ledger.released_coin_hundredths + step - 1) // step
    return (ledger.pass_units, ledger.order_units + ledger.referral_units
            - ledger.referral_released_units - ledger.released_units + precise)


@dataclass(frozen=True)
class _VerifiedAllocationUsage:
    receipt: object
    details: tuple
    scope: tuple
    used_units: tuple[int, int]


def capture_allocation_usage_locked(receipt):
    """Verify the full ledger for a continuous, read-only block under the existing receipt lock."""
    scope = _usage_scope()
    if receipt._state.db != scope[0].alias or receipt.usage_version is None:
        raise ValidationError('到账用途须在本店到账记录上核对')
    ledger = isolated_allocation_state_locked(receipt)
    if ledger.receipt_id != receipt.pk or ledger.version != receipt.usage_version:
        raise ValidationError('到账用途版本已变化，请重新核对')
    return _VerifiedAllocationUsage(receipt, _receipt_details(receipt), scope, used_legacy_units(ledger))


def capture_allocation_usage_for_read(receipt):
    """Use the same receipt and usage version to check a committed result."""
    from .receipt_usage_sources import verify_allocations_for_read

    scope = _usage_scope()
    if receipt._state.db != scope[0].alias or receipt.usage_version is None:
        raise ValidationError('到账用途须在本店到账记录上核对')
    ledger = verify_allocations_for_read(receipt)
    return _VerifiedAllocationUsage(receipt, _receipt_details(receipt), scope, used_legacy_units(ledger))


def used_allocation_units_locked(receipt, *, verified_usage=None):
    if verified_usage is None:
        ledger = isolated_allocation_state_locked(receipt)
        if ledger is None:
            raise ValidationError('到账用途账本未建立，请先核对')
        return used_legacy_units(ledger)
    if (not isinstance(verified_usage, _VerifiedAllocationUsage) or verified_usage.receipt is not receipt
            or verified_usage.details != _receipt_details(receipt) or verified_usage.scope != _usage_scope()):
        raise ValidationError('到账用途核对结果已失效，请重新核对')
    return verified_usage.used_units
