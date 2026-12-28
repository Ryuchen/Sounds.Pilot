"""Verification of whole-order funding and its underlying evidence."""
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from stores.db import transaction
from orders.points_receipt_usage import funding_savepoint
from users.models import PassRefundRepaymentReceipt
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from .ordinary_addon_production import eligible as _ordinary_addon_eligible
from .ordinary_funding_continuation import finalized_read_active
from .models import Order, OrderPointsFundingAction, OrderPointsFundingAllocation
from .points_checkout import require_order_funding_access, ordinary_refund_production_order
from .points_funding_plan import PointsFundingPlanError, plan_verified_order
from .verification_cache import with_verification_scope

if TYPE_CHECKING:
    from .addon_funding import CombinedAddonFunding
    from .points_transfer_funding import PointsTransferFunding
    from .points_negotiation_preview import RefundedFunding
    from .points_transfer_refunded_funding import VerifiedTransferRefundBasis

_ordinary_handover_read = ContextVar('ordinary_handover_funding_read', default=None)
_ordinary_addon_refund_read = ContextVar('ordinary_addon_refund_funding_read', default=None)


@contextmanager
def ordinary_handover_read_scope(order_id, payment_id, target_id=None, handover_id=None):
    token = _ordinary_handover_read.set((order_id, payment_id, target_id, handover_id))
    try:
        yield
    finally:
        _ordinary_handover_read.reset(token)


@contextmanager
def ordinary_addon_refund_read_scope(order_id, refund_id):
    token = _ordinary_addon_refund_read.set((order_id, refund_id))
    try:
        yield
    finally:
        _ordinary_addon_refund_read.reset(token)


@dataclass(frozen=True)
class VerifiedOrderFunding:
    required: int
    allocated: int
    remaining: int
    fully_funded: bool


@dataclass(frozen=True)
class VerifiedOrderFundingWithAllocations(VerifiedOrderFunding):
    # (allocation ID, receipt ID, net amount), in original allocation order.
    net_allocations: tuple[tuple[int, int, int], ...]
    original_amounts: tuple[int, ...] = field(default=(), kw_only=True)
    transfer_released: bool = field(default=False, kw_only=True)
    followup_net: tuple[int, int, int] | None = field(default=None, kw_only=True)

    @property
    def uses(self):
        return [(pk, amount) for pk, _, amount in self.net_allocations if amount]

    def release_rows(self):
        if (len(self.net_allocations) != len(self.original_amounts)
                or sum(net for _, _, net in self.net_allocations) != self.allocated):
            raise PointsFundingPlanError('转单补资分配已变化，请重新核对')
        return [(pk, receipt_id, amount, amount - net)
                for (pk, receipt_id, net), amount in zip(self.net_allocations, self.original_amounts)]



@dataclass(frozen=True)
class VerifiedTransferFunding(VerifiedOrderFundingWithAllocations):
    transfer: 'PointsTransferFunding'
    combined: 'CombinedAddonFunding | None'


@dataclass(frozen=True)
class VerifiedFirstRefundFunding(VerifiedOrderFundingWithAllocations):
    plan: 'RefundedFunding'
    addon_history: tuple[dict, ...]
    last_addon_run_id: int | None


@dataclass(frozen=True)
class VerifiedTransferredRefundFunding(VerifiedOrderFundingWithAllocations):
    basis: 'VerifiedTransferRefundBasis'


def read_allocations(order):
    return list(OrderPointsFundingAllocation.objects.filter(
        Q(redemption__order=order) | Q(service_order=order)).select_related('redemption').order_by('pk'))


def order_allocations(order):
    """只在本单、已锁到账的核验范围内保存分配原件。调用方可以修改自己的副本。"""
    from copy import deepcopy
    from .points_addon_receipt_usage import locked_proofs

    proofs = locked_proofs(order.pk) if order._state.db == transaction.get_connection().alias else None

    def within_scope(rows):
        return proofs is not None and all(locked_proofs(order.pk, receipt_id=row.receipt_id) is proofs for row in rows)

    if proofs is not None and order_allocations in proofs and within_scope(proofs[order_allocations]):
        return deepcopy(proofs[order_allocations])
    rows = read_allocations(order)
    if within_scope(rows):
        proofs[order_allocations] = deepcopy(rows)
    return rows


def historical_allocations(order, before, *, receipt_id, order_locked):
    """后补的到账只能见证本单历史，不能计入当时可用额。"""
    owned = order_allocations(order)
    allocations = [row for row in owned if row.created_at < before]
    if receipt_id is None and order_locked and owned:
        receipt_id = (allocations or owned)[0].receipt_id
    return allocations, receipt_id


class FundingRelease(NamedTuple):
    at: datetime
    cumulative: int
    kind: str
    source_id: int
    pk: int
    amount: int
    refund_id: int | None


def release_timeline(ids):
    from .fund_ledger import funding_entries

    timeline = {pk: [] for pk in ids}
    for _, kind, key, source, pk, _, at, signed, refund in funding_entries(ids):
        # MySQL 对有符号与无符号 BIGINT 的 UNION 返回精确整数 DECIMAL。
        amount = -int(signed)
        events = timeline[pk]
        cumulative = amount + (events[-1].cumulative if events else 0)
        events.append(FundingRelease(at, cumulative, kind, int(source), int(key), amount,
                                     int(refund) if refund is not None else None))
    return {pk: tuple(events) for pk, events in timeline.items()}


def allocation_events(allocations):
    """按原分配读取不可变事件，复用范围限于本店、本单已锁的到账。"""
    from users.receipt_usage_guard import history_reads, transfer_proofs

    if not allocations:
        return {}
    state = history_reads.get()
    proofs = transfer_proofs()
    timeline = {}
    if proofs is not None:
        owned = {(row.pk, row.receipt_id) for row in proofs.get(order_allocations, ())}
        if all(item._state.db == state.connection.alias and item.receipt_id in state.receipts
               and (item.pk, item.receipt_id) in owned for item in allocations):
            timeline = proofs.setdefault(release_timeline, {})
    missing = {item.pk for item in allocations} - timeline.keys()
    if missing:
        timeline.update(release_timeline(missing))
    return {item.pk: timeline[item.pk] for item in allocations}


def net_allocations(allocations, *kinds):
    """按业务时点认可的释放类型核减，加购另核原退款、转单及签认版本。"""
    from .addon_funding_release import addon_release_totals

    timeline = allocation_events(allocations)
    addon = addon_release_totals(allocations)
    for row in allocations:
        events = timeline[row.pk]
        if addon[row.pk] != sum(e.amount for e in events if e.kind == 'addon'):
            raise ValidationError('加购释放与订单分类账不一致')
        yield row.pk, row.amount - addon[row.pk] - sum(e.amount for e in events if e.kind in kinds)


def allocation_balances(allocations, *, before=None, reject_simultaneous=False):
    from bisect import bisect_left
    timeline = allocation_events(allocations)
    balances = []
    for item in allocations:
        events = timeline[item.pk]
        end = len(events) if before is None else bisect_left(events, (before,))
        if reject_simultaneous and before is not None and end < len(events) and events[end].at == before:
            raise ValidationError('资金释放与零退款终止时序无法区分')
        balances.append([item.pk, item.amount, events[end - 1].cumulative if end else 0])
    return balances


def verified_order_allocations_locked(order, *, pending_followup_posting_id=None, allocation_ids=None,
                                      _reservation_usage=False, _main_refund_usage=False, _addon_refund_usage=False,
                                      _transfer_refund_usage=False, allow_unconfirmed_precise=False, completed_by=None,
                                      ordinary_addon_refund_proposal_id=None, allocation_replay=None):
    """Verify each tenant allocation and its platform receipt authorization."""
    if not transaction.get_connection().in_atomic_block or current_store() is None:
        raise PointsFundingPlanError('补资凭证须在门店事务内核对')
    from .points_receipt_usage import locked_order
    order = locked_order(getattr(order, 'pk', None))
    if not order:
        raise PointsFundingPlanError('订单不存在')
    if not finalized_read_active(order):
        require_order_funding_access(order, ordinary_addon_refund_proposal_id=ordinary_addon_refund_proposal_id)
    return _verified_allocations_for_locked_order(order, pending_followup_posting_id=pending_followup_posting_id,
                                                  allocation_ids=allocation_ids, allocation_replay=allocation_replay,
                                                  _reservation_usage=_reservation_usage,
                                                  _main_refund_usage=_main_refund_usage,
                                                  _addon_refund_usage=_addon_refund_usage,
                                                  _transfer_refund_usage=_transfer_refund_usage,
                                                  allow_unconfirmed_precise=allow_unconfirmed_precise, completed_by=completed_by)


def legacy_allocation_digest(operation, order_id, amount):
    """旧凭证只签认申领号、订单号和金额，不能补写单位或改用当前订单的精度。"""
    from stores.platform_points_funding import allocation_digest
    return allocation_digest(operation.claim_id, order_id, amount, LEGACY_COIN_UNITS)


class InvalidAllocationKey(ValueError):
    pass


def funding_operation_id(key):
    if not isinstance(key, str) or not key.startswith('points:') or len(key) != 39:
        raise InvalidAllocationKey
    try:
        return UUID(hex=key[7:])
    except ValueError as exc:
        raise InvalidAllocationKey from exc


def legacy_allocation_records(allocation, order_id, *, action=None):
    from copy import deepcopy
    from .verification_cache import verification_scope
    key = (legacy_allocation_records, allocation.pk, allocation.receipt_id, allocation.amount,
           allocation.request_key, order_id, action.pk if action is not None else None)
    with verification_scope() as vrun:
        if vrun is not None and vrun.active() and key in vrun.cache:
            return deepcopy(vrun.cache[key])
        result = _legacy_allocation_records(allocation, order_id, action=action)
        if vrun is not None and vrun.active():
            vrun.cache[key] = deepcopy(result)
        return result


def _legacy_allocation_records(allocation, order_id, *, action=None):
    """只核对平台操作与本店回执，不取额外锁。到账、撤销和时限由调用方按场景复核。"""
    from stores.models import PlatformPointsFundingOperation

    operation_id = funding_operation_id(allocation.request_key)
    store = current_store()
    if store is None:
        return None, None
    operation = PlatformPointsFundingOperation.objects.using('default').select_related('claim').filter(
        pk=operation_id, claim__store__slug=store.slug).first()
    if (not operation or not operation.completed_at or operation.rejected_at or operation.voided_at
            or operation.tenant_action_id is None or operation.claim.tenant_receipt_id != allocation.receipt_id):
        return None, None
    if action is None:
        action = OrderPointsFundingAction.objects.filter(request_key=allocation.request_key).first()
    expected = {'receipt_id': allocation.receipt_id, 'allocation_id': allocation.pk,
                'order_id': order_id, 'amount': allocation.amount}
    if (not action or action._state.db != store.database_alias or allocation._state.db != store.database_alias
            or action.request_key != allocation.request_key or action.pk != operation.tenant_action_id
            or action.allocation_id != allocation.pk
            or action.actor != str(operation.actor_id) or allocation.allocated_by != str(operation.actor_id)
            or action.result != expected
            or operation.payload_digest != legacy_allocation_digest(operation, order_id, allocation.amount)):
        return None, None
    return operation, action


@with_verification_scope
def _verified_allocations_for_locked_order(order, *, pending_followup_posting_id=None, allocation_ids=None,
                                           _reservation_usage=False, _main_refund_usage=False, _addon_refund_usage=False,
                                           _transfer_refund_usage=False, ordinary_pending_handover_id=None,
                                           allow_unconfirmed_precise=False, completed_by=None, allocation_replay=None):
    # Caller holds and authorizes the tenant order before locking receipts.
    if not transaction.get_connection().in_atomic_block or current_store() is None:
        raise PointsFundingPlanError('补资凭证须在门店事务内核对')
    from stores.models import PlatformPointsFundingOperation
    from stores.platform_pass_repayment import RepaymentError, _claimed_receipt
    from stores.platform_points_funding import (_checked_points_action_for_locked_order, _verified_receipt,
                                                allocation_digest, verify_precise_allocation_chronology)
    owner = Q(redemption__order_id=order.pk) | Q(service_order_id=order.pk)
    if allocation_ids is not None:
        if (not isinstance(allocation_ids, (list, tuple, set))
                or any(type(pk) is not int or pk <= 0 for pk in allocation_ids)
                or len(set(allocation_ids)) != len(allocation_ids)):
            raise PointsFundingPlanError('补资快照编号无效')
        owner &= Q(pk__in=allocation_ids)
    # Lock every receipt before allocation rows, in global receipt-ID order.
    # Keyset pages avoid both a large IN clause and a hard allocation cap.
    receipt_ids, receipts, last_receipt = set(), {}, 0
    while True:
        page = list(OrderPointsFundingAllocation.objects.filter(owner, receipt_id__gt=last_receipt)
                    .order_by('receipt_id').values_list('receipt_id', flat=True).distinct()[:256])
        if not page:
            break
        receipt_ids.update(page)
        for row in PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=page).order_by('pk'):
            receipts[row.pk] = row
        if len(page) < 256:
            break
        last_receipt = page[-1]
    if len(receipts) != len(receipt_ids):
        raise PointsFundingPlanError('到账记录缺失，请先核对')
    from django.core.exceptions import ValidationError as DjangoValidationError
    from users.receipt_usage_guard import capture_allocation_usage_locked, reject_unintegrated_locked_receipt
    from .precise_discount_funding import uses_precise_allocations
    verified_usage = {}
    try:
        for receipt in receipts.values():
            if (getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True
                    and receipt.usage_version is None):
                raise DjangoValidationError('到账用途账本尚未建立')
            formal_allowed = False
            if receipt.usage_version is not None and getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True:
                formal_allowed = uses_precise_allocations(order) or finalized_read_active(order)
                from .points_transfer_refund_access import permits
                if any(permits(order, phase=phase) for phase in ('transfer', 'report', 'refund', 'settlement')):
                    formal_allowed = True
                from .points_business_access import permits as service_permits
                if any(service_permits(order, phase=phase, kind='service') for phase in ('assignment', 'funding', 'report', 'refund', 'settlement')):
                    formal_allowed = True
                if any(service_permits(order, phase=phase, kind='addon') for phase in ('payment', 'handover', 'funding', 'refund', 'report', 'settlement')):
                    formal_allowed = True
                from .points_checkout import require_ordinary_funding_order
                if not formal_allowed:
                    from .ordinary_transfer_capability import permits as ordinary_transfer_permits
                    formal_allowed = ordinary_transfer_permits(order)
                    scope = _ordinary_handover_read.get()
                    if not formal_allowed and (ordinary_pending_handover_id is not None or scope):
                        from .models import OrderAddonHandover, OrderAddonPayment
                        pending = OrderAddonHandover.objects.filter(payment__intent__order=order, status='PENDING')
                        scoped_payment = (scope[1] if scope and scope[0] == order.pk and
                            OrderAddonPayment.objects.filter(pk=scope[1], intent__order=order).exists() else None)
                        own = pending.filter(payment_id=scoped_payment) if scoped_payment else pending.filter(
                            pk=ordinary_pending_handover_id)
                        matching = (ordinary_pending_handover_id is None or
                                    own.filter(pk=ordinary_pending_handover_id).exists())
                        others_allowed = bool(scoped_payment) or not pending.exclude(
                            pk=ordinary_pending_handover_id).exists()
                        independent = False
                        if scoped_payment:
                            from .addon_handover import current_responsibilities
                            from .ordinary_pending_refund_scope import independent as independent_refunds
                            payment = OrderAddonPayment.objects.get(pk=scoped_payment, intent__order=order)
                            _, responsibilities = current_responsibilities(payment)
                            accounts = {item['provider_id'] for item in responsibilities if item['is_current']}
                            target = scope[2]
                            if scope[3]:
                                pair = OrderAddonHandover.objects.filter(pk=scope[3], payment=payment,
                                    status__in=('PENDING', 'ACCEPTED')).values_list(
                                        'source_segment__provider_account_id',
                                        'target_segment__provider_account_id').first()
                                if pair:
                                    accounts.add(pair[0])
                                    target = pair[1]
                            if target:
                                accounts.add(target)
                            if len(accounts) >= 2:
                                independent = independent_refunds(order, changed_payment_ids={scoped_payment},
                                    changed_accounts=accounts, allow_same_payment=True)
                        if matching and own.count() <= 1 and others_allowed and independent:
                            formal_allowed = ordinary_transfer_permits(order, allow_addon_handover=True,
                                                                       allow_addon_refund=True)
                    refund_scope = _ordinary_addon_refund_read.get()
                    if not formal_allowed and refund_scope and refund_scope[0] == order.pk:
                        from .models import OrderAddonHandover, OrderAddonPayment, OrderAddonRefund
                        refund = OrderAddonRefund.objects.filter(pk=refund_scope[1], order=order,
                            proposal__status='ACCEPTED').first()
                        if refund:
                            affected = set(refund.earning_deductions.values_list('payment_id', flat=True))
                            affected.add(refund.payment_id)
                            pending_affected = OrderAddonHandover.objects.filter(
                                payment__intent__order=order, payment_id__in=affected, status='PENDING').exists()
                            from .ordinary_pending_refund_scope import independent as independent_refunds
                            accounts = set(refund.proposal.participants.values_list('account_id', flat=True))
                            if (accounts and not pending_affected and independent_refunds(order,
                                    changed_payment_ids=affected, changed_accounts=accounts)):
                                from .ordinary_addon_production import eligible as ordinary_addon_eligible
                                formal_allowed = (ordinary_transfer_permits(order, allow_addon_handover=True,
                                                                            allow_addon_refund=True)
                                    or (not order.refund_records.exists() and ordinary_addon_eligible(order, allow_open=True)))
                if not formal_allowed:
                    try:
                        require_ordinary_funding_order(order)
                    except ValidationError:
                        pass
                    else:
                        formal_allowed = True
            if receipt.usage_version is not None and (_reservation_usage or _main_refund_usage
                                                       or _addon_refund_usage or _transfer_refund_usage or formal_allowed):
                from .points_checkout import require_isolated_checkout
                if not formal_allowed:
                    require_isolated_checkout()
                from .points_receipt_usage import eligible as main_usage_eligible, followup_eligible, transfer_refund_eligible
                reservation_allowed = (_reservation_usage and getattr(settings, 'SERVICE_POINTS_RESERVATION_CANCEL_USAGE_TESTING', False))
                main_allowed = _main_refund_usage and (main_usage_eligible(order) or followup_eligible(order))
                from .points_addon_receipt_usage import eligible as addon_usage_eligible, reuse_history_locked
                addon_allowed = _addon_refund_usage and addon_usage_eligible(order)
                transfer_allowed = _transfer_refund_usage and transfer_refund_eligible(order)
                if not (reservation_allowed or main_allowed or addon_allowed or transfer_allowed or formal_allowed):
                    raise DjangoValidationError('该到账用途试验尚未开放')
                with reuse_history_locked(order, {receipt.pk}, replay_releases=True):
                    verified_usage[receipt.pk] = capture_allocation_usage_locked(receipt)
            else:
                reject_unintegrated_locked_receipt(receipt)
    except DjangoValidationError as exc:
        raise PointsFundingPlanError('到账用途账本尚未接入订单核对') from exc
    allocations, last_allocation = [], 0
    while True:
        page = list(OrderPointsFundingAllocation.objects.select_for_update().filter(
            owner, pk__gt=last_allocation).order_by('pk')[:256])
        if not page:
            break
        allocations.extend(page)
        if len(page) < 256:
            break
        last_allocation = page[-1].pk
    if {row.receipt_id for row in allocations} != receipt_ids:
        raise PointsFundingPlanError('补资记录已变化，请重新核对')
    if allocation_ids is not None and {row.pk for row in allocations} != set(allocation_ids):
        raise PointsFundingPlanError('补资快照记录缺失')
    unit = COIN_HUNDREDTHS if uses_precise_allocations(order) else LEGACY_COIN_UNITS
    if not allocations:
        return allocations
    allocation_events(allocations)
    try:
        ids = {row.request_key: funding_operation_id(row.request_key) for row in allocations}
    except InvalidAllocationKey:
        raise PointsFundingPlanError('补资操作编号无效') from None
    operations = PlatformPointsFundingOperation.objects.using('default').select_related('claim').filter(
        claim__store__slug=current_store().slug).in_bulk(ids.values())
    actions = OrderPointsFundingAction.objects.select_related('allocation__redemption').in_bulk(
        ids, field_name='request_key')
    for allocation in allocations:
        operation = operations.get(ids[allocation.request_key])
        action = actions.get(allocation.request_key)
        if not action or action.request_key != f'points:{ids[allocation.request_key].hex}' or action.allocation_id != allocation.pk:
            raise PointsFundingPlanError('补资操作结果不一致，请先核对')
        receipt = receipts[allocation.receipt_id]
        # 门店已提交、平台回填中断时，只允许原请求的这笔到账待回填。下方仍逐笔核对回执与摘要。
        recovering = allocation_replay == (allocation.request_key, receipt.pk)
        pending = bool((recovering or (allow_unconfirmed_precise and unit == COIN_HUNDREDTHS)) and operation
                       and operation.completed_at is None and operation.tenant_action_id is None)
        if (allocation.coin_units_per_coin != unit or not operation
                or (not pending and (not operation.completed_at or operation.tenant_action_id is None))
                or (completed_by is not None and (not operation.completed_at or operation.completed_at > completed_by))
                or operation.rejected_at or operation.voided_at
                or operation.claim.tenant_receipt_id != receipt.pk
                or not receipt.verified_at or not receipt.verified_by):
            raise PointsFundingPlanError('补资平台记录未完成，请先核对')
        try:
            _claimed_receipt(operation.claim, current_store().slug, receipt)
            usage = verified_usage.get(receipt.pk)
            if unit == LEGACY_COIN_UNITS and completed_by is None:
                _verified_receipt(operation.claim, receipt, verified_usage=usage)
            action = _checked_points_action_for_locked_order(operation, receipt, order.pk, allocation.amount, unit=unit,
                                            pending_followup_posting_id=pending_followup_posting_id, action=action, verified_usage=usage)
            if action and unit == LEGACY_COIN_UNITS and completed_by is not None:
                verify_precise_allocation_chronology(operation, receipt, action, verified_usage=usage)
        except RepaymentError as exc:
            raise PointsFundingPlanError('补资凭证不一致，请先核对') from exc
        digest = allocation_digest(operation.claim_id, order.pk, allocation.amount, unit)
        if (not action or (not pending and action.pk != operation.tenant_action_id) or action.allocation_id != allocation.pk
                or operation.payload_digest != digest):
            raise PointsFundingPlanError('补资操作结果不一致，请先核对')
    return allocations


def _verified_prestart_cancel_funding(order):
    if (order.status != Order.Status.CANCELLED or order.payment_status != Order.PaymentStatus.REFUNDED):
        return None
    refunds = list(order.refund_records.order_by('pk')[:2])
    if len(refunds) != 1 or not isinstance(refunds[0].benefit_effects, dict):
        return None
    refund = refunds[0]
    effects = refund.benefit_effects
    assigned = effects.get('points_assigned_prestart_cancel') is True
    reserved = effects.get('reservation_points_prestart_cancel') is True
    if effects.get('points_prestart_cancel_funding') is not True or not (assigned or reserved):
        return None

    from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
    from wallet.models import Transaction
    from .models import (OrderOriginalShareTransfer, OrderParticipationSegment, OrderPointsSettlement,
                         OrderStatusLog, Reservation, ReservationStatusLog)
    from .points_prestart_cancel_funding import verify_replay_locked
    from .points_service_refund import verify_refund_history_locked

    if (order.in_service_at or order.completed_at or order.settled_at or order.consumption_confirmed_at
            or not order.refunded_at or order.aftersales.exists() or order.addon_intents.exists()
            or order.providers.filter(settled_at__isnull=False).exists()
            or OrderParticipationSegment.objects.filter(attribution__order=order, started_at__isnull=False).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderPointsSettlement.objects.filter(order=order).exists()
            or Transaction.objects.filter(order=order, status='SUCCESS', amount__gt=0,
                                          tx_type__in=('INCOME', 'GIFT', 'SHOP_INCOME')).exists()):
        raise PointsFundingPlanError('取消订单的履约或收益凭证待核对')
    booking = Reservation.objects.filter(order=order).first()
    if reserved:
        from .reservation_deadlines import payment_cutoff

        # 预约按数据库时钟核对，建单和退款日志按应用时钟核对。
        if (assigned or not booking or booking.status != Reservation.Status.CONVERTED
                or not booking.confirmed_at or not booking.converted_at
                or not booking.confirmed_at <= booking.converted_at < payment_cutoff(booking)
                or booking.customer_account_id != order.customer_account_id or booking.customer_id != order.customer_id
                or booking.customer_business_cycle != order.business_cycle or booking.service_id != order.service_id
                or booking.required_provider_count != order.required_provider_count):
            raise PointsFundingPlanError('原预约和已退款订单的转单凭证待核对')
        conversions = list(booking.status_logs.filter(action=ReservationStatusLog.Action.CONVERT).order_by('pk')[:2])
        if len(conversions) != 1:
            raise PointsFundingPlanError('预约转单状态记录待核对')
        conversion = conversions[0]
        if (conversion.from_status != Reservation.Status.CONFIRMED or conversion.to_status != Reservation.Status.CONVERTED
                or conversion.reason != f'转为订单：{order.order_no}' or not conversion.operator_account_id
                or conversion.created_at != booking.converted_at
                or not order.status_logs.filter(action=OrderStatusLog.Action.CREATE, reason=f'预约转单：{booking.reservation_no}',
                    operator_account_id=conversion.operator_account_id,
                    created_at__range=(order.created_at, order.refunded_at)).exists()):
            raise PointsFundingPlanError('预约与订单的原转单记录待核对')
    elif booking:
        raise PointsFundingPlanError('取消订单的预约归属待核对')
    try:
        _verified_allocations_for_locked_order(order)
        verify_replay_locked(refund)
        proof = verify_refund_history_locked(refund.pk)
    except (DjangoValidationError, ObjectDoesNotExist, ValidationError) as exc:
        raise PointsFundingPlanError('取消订单的补资释放凭证待核对') from exc
    if not proof.is_final:
        raise PointsFundingPlanError('取消订单的全额退款凭证待核对')
    return VerifiedOrderFunding(required=0, allocated=0, remaining=0, fully_funded=True)


@with_verification_scope
def verify_order_funding(order_id, *, allow_finalized=False, allow_unstarted=False, allow_followup_recorded=False,
                         include_prestart_cancelled=False, include_net_allocations=False,
                         _reservation_usage=False, _main_refund_usage=False, _transfer_refund_usage=False,
                         ordinary_addon_refund_proposal_id=None):
    """Check durable tenant and platform evidence under receipt/order locks.

    Locks follow allocation's order-then-receipt order. A changed set of
    receipts is rejected, not silently counted as available. This function
    neither releases earnings nor makes a reservation across transactions.
    The optional net rows are for consumption under the caller's existing
    order transaction, where all source locks survive this savepoint.
    """
    if type(order_id) is not int or order_id <= 0 or current_store() is None:
        raise PointsFundingPlanError('订单或门店无效')
    if include_net_allocations and not transaction.get_connection().in_atomic_block:
        raise PointsFundingPlanError('逐笔净补资须在原订单事务内核对')
    with funding_savepoint(), ExitStack() as scope:
        from .points_receipt_usage import locked_order
        order = locked_order(order_id)
        if not order:
            raise PointsFundingPlanError('订单不存在')
        if not (allow_finalized and finalized_read_active(order)):
            require_order_funding_access(order, ordinary_addon_refund_proposal_id=ordinary_addon_refund_proposal_id)
        from .points_native_transfer_refund import applies as native_transfer_refund, verify_original_locked
        if native_transfer_refund(order):
            from .financial_lock import lock_existing_order_money
            from .settlement import SettlementError
            lock_existing_order_money()
            try:
                if order.settled_at and not allow_finalized:
                    raise PointsFundingPlanError('百分位积分转单的原资金待核对')
                verify_original_locked(order)
            except SettlementError as exc:
                raise PointsFundingPlanError('百分位积分转单的原资金待核对') from exc
            if include_net_allocations:
                return VerifiedOrderFundingWithAllocations(0, 0, 0, True, ())
            return VerifiedOrderFunding(0, 0, 0, True)
        from .precise_discount_funding import funding_status_locked, uses_precise_allocations
        if uses_precise_allocations(order):
            from .precise_discount_funding_release import cancelled, negotiated_release, verify_complete_release
            if include_prestart_cancelled and (cancelled(order) or negotiated_release(order)):
                from .settlement import SettlementError
                try:
                    return verify_complete_release(order, order.refund_records.get())
                except SettlementError as exc:
                    raise PointsFundingPlanError('原退款及补资释放待核对') from exc
            from .financial_lock import lock_existing_order_money
            lock_existing_order_money()
            return funding_status_locked(order, allow_finalized=allow_finalized)
        if include_prestart_cancelled:
            closed_funding = _verified_prestart_cancel_funding(order)
            if closed_funding is not None:
                return closed_funding
        from .points_service_payment import needs_integrated_processing
        from .models import OrderOriginalShareTransfer
        from .negotiation_followup_accounting import marked_followup_id
        followup_id = marked_followup_id(order)
        if followup_id:
            from .models import NegotiationFollowupLink
            from .ordinary_addon_followup_settlement import is_followup, funding_status_locked
            from .settlement import SettlementError
            link = NegotiationFollowupLink.objects.filter(pk=followup_id, order=order).first()
            if link and is_followup(link):
                if order.settled_at and not allow_finalized:
                    raise PointsFundingPlanError('订单已结算，不能继续分配补资')
                try:
                    return funding_status_locked(order, link)[1]
                except (SettlementError, ValidationError) as exc:
                    raise PointsFundingPlanError('追加售后的整单补资凭证待核对') from exc
        from .points_business_access import permits as points_permits
        from .points_main_order_waiver import maturing_waiver_candidates
        # plan_verified_order rechecks the full waiver under the applicable scope.
        original_cash_path = (any(points_permits(order, phase=phase, kind='service') for phase in ('report', 'settlement'))
                              and maturing_waiver_candidates(order).exists())
        integrated = needs_integrated_processing(order)
        refund_count = order.refund_records.count() if integrated and not original_cash_path else 0
        refunded_points = refund_count > 0
        transferred = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
        if refunded_points and transferred and refund_count >= 3:
            from django.core.exceptions import ValidationError as DjangoValidationError
            from .points_round_settlement_plan import prepare_locked
            from .settlement import SettlementError
            try:
                _, funding = prepare_locked(order.pk, allow_finalized=allow_finalized, funding_only=True)
            except (SettlementError, ValidationError, DjangoValidationError) as exc:
                raise PointsFundingPlanError('多轮退款补资凭证待核对') from exc
            return VerifiedOrderFunding(funding.required_units, funding.allocated_units,
                                        funding.remaining_units, funding.remaining_units == 0)
        from .models import OrderTransferNegotiationEvidence
        first_zero = None
        if not integrated and transferred:
            first_zero = OrderTransferNegotiationEvidence.objects.filter(order=order, execution__zero_order=order,
                execution__termination_processed_at__isnull=False).select_related('execution').first()
        if not integrated and transferred and (first_zero or order.refund_records.exists()):
            from .ordinary_transfer_capability import permits as ordinary_transfer_permits
            if ordinary_transfer_permits(order):
                from .models import OrdinaryPostRefundTransferRevision, OrdinaryTransferFollowupRound, OrderAddonPayment
                revision = OrdinaryPostRefundTransferRevision.objects.filter(order=order).order_by('-pk').first()
                last_refund = order.refund_records.order_by('-created_at', '-pk').first()
                baseline = last_refund.created_at if last_refund else first_zero.execution.termination_processed_at
                last_round = (OrdinaryTransferFollowupRound.objects.filter(order=order, execution__isnull=False)
                              .select_related('execution').order_by('-sequence').first())
                from .ordinary_transfer_end_scope import after_last_refund
                if after_last_refund(revision, baseline, last_round):
                    from .ordinary_post_refund_transfer import current_locked
                    from .addon_funding_release import addon_release_totals
                    try:
                        revision = current_locked(order)
                    except ValidationError as exc:
                        raise PointsFundingPlanError('后续转单资金版本待核对') from exc
                    allocations = _verified_allocations_for_locked_order(order)
                    releases = addon_release_totals(allocations)
                    allocated = sum(item.amount - releases[item.pk] for item in allocations)
                    required = revision.snapshot['funding']['required_units']
                    if allocated > required:
                        raise PointsFundingPlanError('后续转单多余补资尚未释放')
                    return VerifiedOrderFunding(required, allocated, max(required - allocated, 0), allocated >= required)
                if last_round:
                    from .ordinary_transfer_followup_funding import plan_locked as followup_plan
                    from .addon_funding_release import addon_release_totals
                    latest = OrdinaryTransferFollowupRound.objects.select_for_update().filter(
                        order=order, execution__isnull=False).order_by('-sequence').first()
                    if not latest:
                        raise PointsFundingPlanError('追加协商逐轮凭证缺失')
                    allocations = _verified_allocations_for_locked_order(order)
                    releases = addon_release_totals(allocations)
                    plan, _ = followup_plan(latest.pk, allocated=sum(
                        allocation.amount - releases[allocation.pk] for allocation in allocations))
                elif first_zero:
                    raise PointsFundingPlanError('首次零退款的资金版本缺失')
                elif OrderAddonPayment.objects.filter(intent__order=order).exists():
                    from .ordinary_transfer_addon_funding import plan_locked as ordinary_transfer_addon_plan
                    plan = ordinary_transfer_addon_plan(order.pk, allow_finalized=allow_finalized).combined
                else:
                    from .ordinary_transfer_refund_funding import plan_locked as ordinary_transfer_plan
                    plan = ordinary_transfer_plan(order.pk, allow_finalized=allow_finalized)
                if plan.release_units:
                    raise PointsFundingPlanError('转单退款后的多余补资尚未释放')
                return VerifiedOrderFunding(plan.required_units, plan.allocated_units,
                                            plan.remaining_units, plan.remaining_units == 0)
        from .negotiation_zero import ordinary_funding_enabled
        try:
            ordinary_zero = not integrated and ordinary_funding_enabled(order)
        except ValidationError as exc:
            raise PointsFundingPlanError('零退款协商凭证待核对') from exc
        from .models import OrdinaryRefundedAddonPaidRevision
        paid_addon_pending = bool(not integrated
            and OrdinaryRefundedAddonPaidRevision.objects.filter(settlement__order=order).exists()
            and _ordinary_addon_eligible(order, allow_open=True))
        if (not integrated and (order.refund_records.exists() or ordinary_zero)
                and (getattr(settings, 'ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING', False)
                     or (ordinary_refund_production_order(order) or _ordinary_addon_eligible(order)
                         or paid_addon_pending or ordinary_zero))):
            from .ordinary_refunded_addon_funding import plan_locked
            # A funded double order may already have paid one provider while
            # another is still waiting for their own clock. Reconcile the paid
            # provider below before exposing the remaining funding position.
            plan = plan_locked(order.pk, _allow_settled=True, _allow_finalized=allow_finalized,
                               _allow_unconfirmed_addons=paid_addon_pending)
            if plan.releasable:
                raise PointsFundingPlanError('退款后多余补资尚未释放，请先核对')
            if order.providers.filter(settled_at__isnull=False).exists():
                from .ordinary_refunded_addon_settlement import verify_recorded_locked
                from .ordinary_refunded_addon_paid_revision import pending_locked
                from .settlement import SettlementError
                from django.core.exceptions import ValidationError as DjangoValidationError
                try:
                    if not pending_locked(order):
                        verify_recorded_locked(order)
                except (SettlementError, ValidationError, DjangoValidationError) as exc:
                    raise PointsFundingPlanError('退款后的个人结算凭证待核对') from exc
            return VerifiedOrderFunding(plan.required, plan.allocated, plan.remaining, plan.remaining == 0)
        transfer = None
        first_refund_basis = None
        transfer_refund_basis = followup_revision = followup_plan = None
        verified_addon_releases = {}
        verified_addon_history = ()
        if refunded_points:
            if transferred:
                if points_permits(order, phase='refund', kind='transfer'):
                    from .points_receipt_usage import locked_order_receipts
                    from .points_addon_receipt_usage import reuse_history_locked
                    try:
                        receipt_ids = {row.pk for row in locked_order_receipts(order)}
                    except ValidationError as exc:
                        raise PointsFundingPlanError('转单退款到账凭证缺失') from exc
                    scope.enter_context(reuse_history_locked(order, receipt_ids, replay_releases=True))
                if refund_count == 2:
                    from .points_transfer_followup_funding import plan_locked
                    plan = plan_locked(order_id, allow_recorded=allow_followup_recorded,
                                       allow_finalized=allow_finalized and allow_followup_recorded,
                                       allow_in_service=order.status == Order.Status.IN_SERVICE)
                    followup_plan = plan
                else:
                    from .points_transfer_refunded_funding import plan_refunded_transfer
                    plan = plan_refunded_transfer(order_id, allow_finalized=allow_finalized,
                                                 include_basis=include_net_allocations)
                    if include_net_allocations:
                        transfer_refund_basis = plan
                        plan = transfer_refund_basis.funding
            else:
                if refund_count == 2:
                    from .points_followup_funding import verify_followup_funding
                    return verify_followup_funding(order_id)
                from .points_refunded_funding import first_refund_funding_basis
                plan, evidence, later_runs = first_refund_funding_basis(
                    order_id, allow_finalized=allow_finalized, _verified_rows=verified_addon_releases)
                first_refund_basis = evidence, later_runs
        elif integrated:
            if transferred:
                from .points_transfer_funding import plan_points_transfer
                from .points_transfer_refund_access import addon_payment_read
                with addon_payment_read(order):
                    transfer = plan_points_transfer(order_id, allow_recorded=allow_finalized,
                                                    preview_unstarted=allow_unstarted)
                    plan = transfer.funding
            else:
                plan = plan_verified_order(order_id, allow_finalized=allow_finalized)
        else:
            from .service_funding_plan import plan_verified_ordinary_order
            plan = plan_verified_ordinary_order(order_id, allow_finalized=allow_finalized)
        if refunded_points:
            # The refund release already includes the add-ons present at its
            # posting time. Do not count them a second time. Until later add-on
            # changes have their own refund revision, require the facts to match.
            if first_refund_basis is not None:
                evidence, later_runs = first_refund_basis
            elif transfer_refund_basis is not None:
                evidence = getattr(transfer_refund_basis.posting, 'funding_release_evidence', None)
                later_runs = transfer_refund_basis.addon_runs if evidence else ()
            else:
                from .models import OrderPointsFundingReleaseEvidence
                from .points_transfer_addon_events import later_runs as transfer_later_runs
                evidence = OrderPointsFundingReleaseEvidence.objects.filter(
                    posting__points_refund__redemption__order=order).first()
                later_runs = transfer_later_runs(order, evidence.posting) if evidence else []
            followup_addon = None
            if transferred and refund_count == 2:
                from .models import OrderPointsTransferFollowupFundingRevision
                from .points_transfer_followup_addon_version import latest_run_locked
                followup_revision = OrderPointsTransferFollowupFundingRevision.objects.select_related(
                    'first_posting', 'posting').filter(posting__points_refund__redemption__order=order).first()
                if followup_revision:
                    followup_addon = latest_run_locked(order, followup_revision)
            from .models import PointsFollowupTransferRevision
            followup_transfer = PointsFollowupTransferRevision.objects.filter(order=order).first() if transferred else None
            if followup_addon or (followup_transfer and followup_transfer.snapshot.get('addon_history') is not None):
                # plan_locked verified the actual transfer and the latest event;
                # their funds already include these add-ons exactly once.
                pass
            elif evidence and (evidence.addon_funding_snapshot is not None or later_runs):
                from django.utils import timezone
                from .addon_funding_history import combined_at
                pending = {row.account_id: row.pending_deduction for row in evidence.posting.shares.all()}
                if transferred:
                    from .models import PointsPostRefundTransferRevision
                    from .points_transfer_refund_access import verification_scope
                    from .points_transfer_refund_evidence import _reconstruct_from_verified_facts
                    version = (transfer_refund_basis.revision if transfer_refund_basis is not None else
                               PointsPostRefundTransferRevision.objects.filter(order=order).order_by('-pk').first())
                    facts = version.snapshot['facts'] if version else evidence.posting.participants['facts']
                    last_transfer = version.transfer_id if version else facts['transfers'][-1]['id']
                    with verification_scope(order):
                        reconstructed = _reconstruct_from_verified_facts(order.pk, facts,
                            refund_id=evidence.posting.points_refund.refund_id, through_transfer_id=last_transfer)
                    segment_income = {line[0]: line[4] for line in reconstructed.segment_shares}
                    selected = set(evidence.posting.proposal.affected_segment_ids or [])
                    participants = evidence.posting.participants
                    by_id = ({item['id']: item for item in participants['facts']['segments']}
                             if isinstance(participants, dict) else
                             {item['segment_id']: item for item in participants})
                    for account, amount in pending.items():
                        chosen = [line[0] for line in reconstructed.segment_shares
                                  if line[1] == account and line[0] in by_id and by_id[line[0]]['started_at']
                                  and (not selected or line[0] in selected)]
                        if amount and len(chosen) != 1:
                            raise PointsFundingPlanError('退款主单收益须明确唯一履约段')
                        if amount:
                            segment_income[chosen[0]] -= amount
                    shares = [(line[0], line[1], line[2], line[3], segment_income[line[0]])
                              for line in reconstructed.segment_shares]
                else:
                    from .points_service_participation import service_snapshots
                    snapshots = service_snapshots(order)
                    shares = [(row.segment_id, row.segment.provider_account_id, row.incoming_basis, 0,
                               row.income_at_entry - pending.get(row.segment.provider_account_id, 0)) for row in snapshots]
                history = combined_at(order, plan, timezone.now(), segment_shares=shares)
                latest = later_runs[-1] if later_runs else None
                expected = (latest.refunded_main_snapshot['addon_history'] if latest
                            else evidence.addon_funding_snapshot)
                if history.get('addon_history') != expected:
                    raise PointsFundingPlanError('主单退款后的加购变化尚待重新核对')
                verified_addon_history = tuple(expected or ())
            else:
                from .addon_funding import include_paid_addons
                plan = include_paid_addons(order, plan)
        else:
            from .addon_funding import include_paid_addons
            plan = include_paid_addons(order, plan)
        allocations = verified_order_allocations_locked(order, _reservation_usage=_reservation_usage,
                    _main_refund_usage=_main_refund_usage, _transfer_refund_usage=_transfer_refund_usage,
                    ordinary_addon_refund_proposal_id=ordinary_addon_refund_proposal_id)
        transfer_releases = {}
        verified_followup_id = None
        from .points_transfer_revision import revision_tables_exist
        if revision_tables_exist():
            from .models import OrderPointsTransferFundingRevision, OrderPointsTransferFundingRelease
            if refunded_points and transferred:
                from .models import PointsNegotiationPosting
                from .points_transfer_refund_evidence import verify_transfer_revisions_after_refund_locked
                if refund_count == 2:
                    posting = followup_revision.first_posting if followup_revision else None
                elif transfer_refund_basis is not None:
                    posting = transfer_refund_basis.posting
                else:
                    posting = PointsNegotiationPosting.objects.filter(points_refund__redemption__order=order).first()
                if not posting or not isinstance(posting.participants, (dict, list)):
                    raise PointsFundingPlanError('转单退款补资凭证缺失')
                try:
                    if (refund_count == 2 and allow_followup_recorded
                            and isinstance(posting.participants, dict)):
                        from .points_transfer_refund_evidence import _verify_facts_locked, _verify_revisions_from_verified_facts
                        _, facts, _ = _verify_facts_locked(order.pk, posting.participants, boundary=posting.created_at)
                        transfer_releases = _verify_revisions_from_verified_facts(
                            order.pk, facts, refund_id=posting.points_refund.refund_id)
                    else:
                        transfer_releases = verify_transfer_revisions_after_refund_locked(
                            order.pk, posting.participants, refund_id=posting.points_refund.refund_id)
                    if followup_revision:
                        verified_followup_id = followup_revision.pk
                except ValidationError as exc:
                    raise PointsFundingPlanError('退款前转单补资凭证待核对') from exc
            elif (OrderPointsTransferFundingRevision.objects.filter(order=order).exists()
                    or (getattr(settings, 'SERVICE_POINTS_TRANSFER_FUNDING_REVISION_TESTING', False)
                        and allocations and not refunded_points and integrated
                        and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())):
                from .points_transfer_revision import verify_revisions_locked
                from .points_transfer_refund_access import addon_payment_read
                with addon_payment_read(order):
                    transfer_releases, _ = verify_revisions_locked(order,
                        locked_receipt_ids={row.receipt_id for row in allocations})
            elif OrderPointsTransferFundingRelease.objects.filter(allocation__in=allocations).exists():
                raise PointsFundingPlanError('转单补资释放凭证缺失')
        from .addon_funding_release import addon_release_totals
        from .points_addon_receipt_usage import reuse_history_locked
        try:
            with (reuse_history_locked(order, {row.receipt_id for row in allocations})
                  if include_net_allocations else nullcontext()):
                addon_releases = addon_release_totals(allocations, _verified_rows=verified_addon_releases)
        except ValidationError as exc:
            raise PointsFundingPlanError('加购补资释放凭证待核对') from exc
        total = 0
        net_allocations = []
        timeline = allocation_events(allocations) if refunded_points or (transfer and include_net_allocations) else {}
        for allocation in allocations:
            released = transfer_releases.get(allocation.pk, 0) + addon_releases[allocation.pk]
            for event in timeline[allocation.pk] if refunded_points else ():
                # 转单和加购的释放已按各自凭证核定，不能再次计入。
                if event.kind == 'refund':
                    released += event.amount
                elif transferred and event.kind == 'post':
                    if include_net_allocations and verified_followup_id and event.at >= followup_revision.posting.created_at:
                        raise PointsFundingPlanError('追加退款后的转单释放不能冲抵此前的补资')
                    released += event.amount
                elif transferred and event.kind == 'followup':
                    if include_net_allocations and refund_count == 1:
                        raise PointsFundingPlanError('首次转单退款存在追加轮次的补资释放')
                    released += event.amount
            events = timeline.get(allocation.pk)
            if released > allocation.amount:
                raise PointsFundingPlanError('补资释放金额超过原分配')
            if events is not None and released != (events[-1].cumulative if events else 0):
                raise PointsFundingPlanError('补资释放与已核验资金凭证不一致')
            net_amount = allocation.amount - released
            total += net_amount
            if include_net_allocations:
                net_allocations.append((allocation.pk, allocation.receipt_id, net_amount))
        if total > plan.additional_store_funding_units:
            raise PointsFundingPlanError('补资超出订单实际缺口，请先核对')
        remaining = plan.additional_store_funding_units - total
        if include_net_allocations:
            result = (plan.additional_store_funding_units, total, remaining, remaining == 0, tuple(net_allocations))
            amounts = tuple(item.amount for item in allocations)
            if transfer is not None:
                return VerifiedTransferFunding(*result, transfer, None if plan is transfer.funding else plan, original_amounts=amounts)
            if transfer_refund_basis is not None:
                return VerifiedTransferredRefundFunding(*result, transfer_refund_basis, original_amounts=amounts)
            if first_refund_basis is not None:
                from .points_negotiation_preview import RefundedFunding
                if isinstance(plan, RefundedFunding):
                    return VerifiedFirstRefundFunding(*result, plan, verified_addon_history,
                                                      later_runs[-1].pk if later_runs else None, original_amounts=amounts)
            followup_net = ((verified_followup_id, followup_plan.net_coin_units, followup_plan.net_principal_units)
                            if verified_followup_id else None)
            return VerifiedOrderFundingWithAllocations(*result, original_amounts=amounts,
                transfer_released=any(transfer_releases.values()), followup_net=followup_net)
        return VerifiedOrderFunding(plan.additional_store_funding_units, total, remaining, remaining == 0)
