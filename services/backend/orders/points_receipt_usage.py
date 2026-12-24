"""按锁定订单读取付款、履约、退款与补资凭证。写入及回滚使本次读取失效。"""
from contextlib import contextmanager, nullcontext
from copy import deepcopy

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from stores.db import transaction
from users.models import PassRefundRepaymentReceipt
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from .models import Order, OrderOriginalShareTransfer, OrderPointsFundingAllocation
from .points_checkout import require_isolated_checkout


def _formal(order):
    from .points_business_access import permits
    return any(permits(order, phase=phase, kind=kind)
               for kind in ('service', 'addon') for phase in ('funding', 'refund', 'report', 'settlement'))


def eligible(order):
    from .points_business_access import permits
    formal = _formal(order)
    if not formal and not getattr(settings, 'SERVICE_POINTS_FIRST_REFUND_USAGE_TESTING', False):
        return False
    if not formal:
        require_isolated_checkout()
    return bool(order and not order.is_gift_snapshot and not order.source_order_id
        and (not order.addon_intents.filter(payment__isnull=False).exists() or any(
            permits(order, phase=phase, kind='addon') for phase in ('funding', 'refund', 'report', 'settlement')))
        and not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
        and order.refund_records.count() <= 1)


def followup_eligible(order):
    """A bounded, untransferred dual-provider follow-up."""
    formal = _formal(order)
    if not formal and (not getattr(settings, 'SERVICE_POINTS_FOLLOWUP_RECEIPT_USAGE_TESTING', False)
            or not getattr(settings, 'SERVICE_POINTS_FIRST_REFUND_USAGE_TESTING', False)):
        return False
    if not formal:
        require_isolated_checkout()
    if (not order or order.is_gift_snapshot or order.source_order_id
            or (not formal and order.addon_intents.exists())
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or order.refund_records.count() > 2):
        return False
    from .models import OrderPrestartHandoff
    if not OrderPrestartHandoff.objects.filter(order=order).exists():
        return order.providers.count() == 2
    if not formal or order.required_provider_count != 2:
        return False
    from .points_service_participation import service_snapshots
    snapshots = service_snapshots(order)
    return len(snapshots) == 2 and len({row.segment.provider_account_id for row in snapshots}) == 2


def transfer_refund_eligible(order):
    """One transfer completed before every allocation; no transfer releases."""
    from .points_transfer_refund_access import permits
    formal = permits(order, phase='refund')
    if not formal and not getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False):
        return False
    if not formal:
        require_isolated_checkout()
    from .points_addon_receipt_usage import locked_proofs
    proofs = locked_proofs(order.pk) if formal and order and order._state.db == transaction.get_connection().alias else None
    if not order or order.is_gift_snapshot or order.source_order_id:
        return False
    if proofs is not None and transfer_refund_eligible in proofs:
        return True
    from .models import OrderPrestartHandoff
    transfers = list(OrderOriginalShareTransfer.objects.filter(
        previous_segment__attribution__order=order).select_related('previous_segment').order_by('pk'))
    counts = {}
    for item in transfers:
        slot = item.previous_segment.slot
        counts[slot] = counts.get(slot, 0) + 1
    from .points_transfer_refund_access import _supported_addon
    no_addons = formal and not order.addon_intents.exists()
    if (not _supported_addon(order, transfers, allow_main_after_addon=formal)
            or order.refund_records.count() > (2 if no_addons else 1)
            or not transfers or any(count > 2 for count in counts.values())
            or OrderPrestartHandoff.objects.filter(order=order).exists()):
        return False
    if proofs is not None and no_addons:
        proofs[transfer_refund_eligible] = True
    return True


def prelock_transfer_refund_receipts(order):
    """The order and money mutex must already be held."""
    from .points_transfer_refund_access import permits
    formal = permits(order, phase='refund')
    if not formal and not getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False):
        return
    if not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists():
        return
    if not formal:
        require_isolated_checkout()
    receipts = locked_order_receipts(order)
    if any(row.usage_version is not None for row in receipts) and not transfer_refund_eligible(order):
        raise ValidationError('该转单退款到账用途尚未接入')


def locked_order_receipts(order, *, action='转单退款'):
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError(f'{action}到账预锁须在门店事务中执行')
    from .points_addon_receipt_usage import locked_proofs
    proofs = locked_proofs(order.pk)
    if proofs is not None and locked_order_receipts in proofs:
        return deepcopy(proofs[locked_order_receipts])
    ids = set(OrderPointsFundingAllocation.objects.filter(
        Q(redemption__order_id=order.pk) | Q(service_order_id=order.pk)).values_list('receipt_id', flat=True))
    receipts = list(PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    if len(receipts) != len(ids):
        raise ValidationError('加购退款到账不存在' if action == '加购退款' else f'{action}到账凭证缺失')
    if proofs is not None:
        proofs[locked_order_receipts] = deepcopy(receipts)
    return receipts


def reusable_history(proofs):
    """仅保留本店明细和已闭合的退款事件，不带当前余额、结算或平台裁决。"""
    from .addon_payment import verify_original_payment, verified_receipt_rows
    from .points_funding_evidence import order_allocations, release_timeline
    from .points_third_addon_receipt_usage import _verify
    from .points_transfer_refund_evidence import _facts_current_read
    from .points_third_refund_receipt_usage import _facts as third
    from .points_transfer_refund_receipt_usage import _facts as first
    from .points_transfer_followup_receipt_usage import _facts as second
    from .points_followup_transfer_receipt_usage import _facts as transfer

    sources = {refund_ids, payment_sources, posting_shares, verify_original_payment, verified_receipt_rows,
               order_allocations, release_timeline, addon_timeline, _facts_current_read}
    events = {key for key in proofs.get(local_event) or ()
              if key in proofs and key[0] in (_verify, first, second, third, transfer)}
    history = {key: value for key, value in proofs.items()
               if (key[0] if isinstance(key, tuple) else key) in sources or key in events}
    if events:
        history[local_event] = events
    return history


@contextmanager
def local_event(proofs, key):
    """子事件可能命中前序缓存。任一事件依赖控制库，整组都不能跨写入继承。"""
    from django.db import connections

    if proofs is None or proofs.setdefault(local_event, set()) is None:
        yield
        return

    def observe(execute, sql, params, many, context):
        proofs[local_event] = None
        return execute(sql, params, many, context)

    with connections['default'].execute_wrapper(observe):
        yield
    if proofs.get(local_event) is not None:
        proofs[local_event].add(key)


def locked_order(order_id):
    """读取已加行锁的订单原件。只在本单凭证有效期内复用，调用方各取副本。"""
    from .points_addon_receipt_usage import locked_proofs

    proofs = locked_proofs(order_id)
    if proofs is not None and locked_order in proofs:
        return deepcopy(proofs[locked_order])
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order and proofs is not None:
        proofs[locked_order] = deepcopy(order)
    return order


def verified_posting(posting):
    from users.receipt_usage_guard import transfer_proofs
    from .models import PointsNegotiationPosting

    if type(posting) is PointsNegotiationPosting and posting._state.db == transaction.get_connection().alias:
        proofs = transfer_proofs()
        if proofs is not None:
            return deepcopy(proofs.get((verified_posting, posting.pk)))


def verified_shares(posting):
    verified = verified_posting(posting)
    return verified[1] if verified else list(posting.shares.select_related('assignment').order_by('account_id'))


def history_rows(order, source, load):
    """只复用已锁订单上的原始行。时点、金额和权限由各调用方独立判断。"""
    return _rows(order.pk, order._state.db, source, load)


def addon_rows(payment, source, rows):
    return _rows(payment.intent.order_id, payment._state.db, (source, payment.pk), lambda: rows)


def _rows(order_id, alias, source, load):
    from .points_addon_receipt_usage import locked_proofs

    proofs = locked_proofs(order_id) if alias == transaction.get_connection().alias else None
    if proofs is None:
        return list(load())
    if source not in proofs:
        proofs[source] = list(load())
    return deepcopy(proofs[source])


def refund_ids(order):
    return history_rows(order, refund_ids, lambda: order.refund_records.order_by('pk').values_list('pk', flat=True))


def verify_returns(order, posting, position, *, units=LEGACY_COIN_UNITS):
    """按原付款读取每轮实退，再独立核对整单退款编号。冲正即使漏挂订单也必须识别。"""
    from django.core.exceptions import ValidationError as InvalidProof
    from django.db.models import Exists, OuterRef
    from wallet.models import Transaction

    proof = posting.points_refund
    redemption = proof.redemption
    rows = history_rows(order, (verify_returns, redemption.pk, redemption.payment_id),
        lambda: redemption.refunds.annotate(
            payment_reversed=Exists(Transaction.objects.filter(reversal_of_id=redemption.payment_id)),
            credit_reversed=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('coin_transaction_id'))),
        ).order_by('refund_id'))
    if (redemption.order_id != order.pk or [row.refund_id for row in rows] != refund_ids(order)
            or len(rows) < position or rows[position - 1].pk != proof.pk):
        raise InvalidProof('转单退款与原付款来源不一致')
    recorded = rows[position - 1]
    if recorded.payment_reversed:
        raise InvalidProof('转单退款原付款或积分流水异常')
    coin, points = proof.coin_transaction, proof.points_ledger
    if (recorded.coin_transaction_id != proof.coin_transaction_id or recorded.points_ledger_id != proof.points_ledger_id
            or bool(coin) != bool(proof.coin_units) or bool(points) != bool(proof.points_hundredths)):
        raise InvalidProof('转单退款资产流水不一致')
    if coin and (coin.order_id != order.pk or coin.wallet_id != redemption.payment.wallet_id
            or coin.tx_type != 'REFUND' or coin.status != 'SUCCESS' or coin.reversal_of_id or recorded.credit_reversed
            or coin.coin_units_per_coin != units
            or coin.amount != convert_coin_units(proof.coin_units, LEGACY_COIN_UNITS, units)
            or coin.balance_after != coin.balance_before + coin.amount or coin.operator_account_id != posting.operator_id
            or coin.operator_id != proof.refund.operator_id):
        raise InvalidProof('转单退款店币流水异常')
    if points and (points.order_id != order.pk or points.account_id != order.customer_account_id
            or points.kind != 'ORDER_POINTS_RETURN' or points.amount != proof.points_hundredths
            or points.operator_id != posting.operator_id
            or points.event_key != f'order:{order.pk}:points-return:{proof.refund_id}'):
        raise InvalidProof('转单退款积分流水异常')
    return rows


def payment_sources(order):
    return history_rows(order, payment_sources, lambda: order.funding_allocations.select_related('lot').order_by('pk'))


def addon_timeline(order, *, witness=None):
    """同单同见证下批量读取事件。每个历史版本仍独立检查时点和前驱。"""
    from django.db.models import Value
    from .models import (OrderAddonPayment, OrderAddonRefund, OrderAddonHandover,
                         PointsRefundRoundEvidence, PointsThirdTransferRevision)
    from .points_addon_receipt_usage import locked_proofs
    proofs = locked_proofs(order.pk, receipt_id=witness)
    key = (addon_timeline, witness)
    if proofs is not None and key in proofs:
        return proofs[key]
    queries = [
        query.order_by().values_list('pk', timestamp, Value(kind))
        for kind, timestamp, query in (
            ('payment', 'buyer_transaction__created_at', OrderAddonPayment.objects.filter(intent__order=order)),
            ('refund', 'created_at', OrderAddonRefund.objects.filter(order=order)),
            ('handover', 'accepted_at', OrderAddonHandover.objects.filter(payment__intent__order=order,
                                                                        status='ACCEPTED')),
            ('round', 'created_at', PointsRefundRoundEvidence.objects.filter(order=order, previous__isnull=False)),
            ('transfer', 'created_at', PointsThirdTransferRevision.objects.filter(order=order)),
        )
    ]
    timeline = tuple(sorted((at, kind, pk) for pk, at, kind in queries[0].union(*queries[1:], all=True)
                            if at is not None))
    if proofs is not None:
        proofs[key] = timeline
    return timeline


def addon_payments(order):
    from .models import OrderAddonPayment

    return history_rows(order, addon_payments, lambda: OrderAddonPayment.objects.filter(
        intent__order=order).select_related('intent__order', 'buyer_transaction__wallet').order_by('pk'))


def addon_payments_at(order, boundary):
    """按实扣时点区分退款前的加购和同时发生的加购。"""
    rows = addon_payments(order)
    return ([row for row in rows if row.buyer_transaction.created_at < boundary],
            any(row.buyer_transaction.created_at == boundary for row in rows))


def posting_shares(order, posting):
    """按原退款和履约段归集，不把其他轮的承担算进本轮。"""
    from .models import PointsNegotiationPostingShare
    from .negotiation_models import PointsNegotiationSegmentDeduction
    from django.db.models import Prefetch

    rows = history_rows(order, posting_shares, lambda: PointsNegotiationPostingShare.objects.filter(
        posting__points_refund__redemption__order=order).select_related('assignment').order_by('pk')
        .prefetch_related(Prefetch('segment_deductions', to_attr='deductions_by_segment',
            queryset=PointsNegotiationSegmentDeduction.objects.order_by('segment_id'))))
    return [row for row in rows if row.posting_id == posting.pk]


def segment_amounts(share):
    return [(part.segment_id, part.amount) for part in share.deductions_by_segment]


def releases_by_allocation(allocations, releases):
    """按每类释放自己的截止条件取证，保留各笔流水的原始顺序。"""
    from collections import defaultdict
    grouped = defaultdict(list)
    for row in releases.filter(allocation__in=allocations).order_by('pk'):
        grouped[row.allocation_id].append(row)
    return grouped


def release_groups(allocations, *queries):
    """先合并检查各类释放，再只取有记录的关联凭证。各类沿用自己的截止时间。"""
    from collections import defaultdict
    from django.db.models import Value

    if not allocations:
        return tuple(defaultdict(list) for _ in queries)
    sources = [query.filter(allocation__in=allocations).order_by().values_list(Value(index), flat=True)
               for index, query in enumerate(queries)]
    present = set(sources[0].union(*sources[1:]))
    return tuple(releases_by_allocation(allocations, query) if i in present else defaultdict(list)
                 for i, query in enumerate(queries))


def transfer_release_rows(allocations, before, *, settlement=False, originals=False):
    """转单快照只用流水号和金额。结算还须拒绝三类主单释放在此后的变化。"""
    from .points_funding_evidence import allocation_events

    events = allocation_events(allocations)
    sources = {}
    if originals:
        from .models import OrderAddonFundingRelease, OrderPointsTransferFundingRelease, PointsPostRefundTransferRelease
        for kind, query in (
            ('transfer', OrderPointsTransferFundingRelease.objects.select_related('revision__order')),
            ('post', PointsPostRefundTransferRelease.objects.select_related('revision__order', 'revision__transfer')),
            ('addon', OrderAddonFundingRelease.objects.select_related('run', 'allocation')),
        ):
            ids = [e.pk for group in events.values() for e in group if e.kind == kind and e.at < before]
            sources[kind] = query.in_bulk(ids)
    for item in allocations:
        groups = {kind: [] for kind in ('refund', 'transfer', 'post', 'addon')}
        for event in sorted(events[item.pk], key=lambda e: e.pk):
            if event.kind in groups and (event.at < before or (settlement and event.kind != 'addon')):
                part = sources[event.kind].get(event.pk) if event.kind in sources else event
                if not part or part.amount != event.amount or (part is not event and part.allocation_id != item.pk):
                    raise ValidationError('转单释放与分类账不符')
                groups[event.kind].append(part)
        yield item, tuple(groups.values())


def transfer_allocation_snapshot(item, groups, *, include_addons):
    used = sum(part.amount for group in groups for part in group)
    rows = [[[part.pk, part.amount] for part in group] for group in groups]
    if not include_addons and not rows[-1]:
        rows.pop()
    return [item.pk, item.receipt_id, item.amount, used, *rows]


def order_facts_locked(order, receipt_ids=()):
    """只在调用者已锁定的订单及到账范围内共享原付款、退款和履约凭证。"""
    from .points_addon_receipt_usage import locked_proofs, reuse_history_locked
    if order._state.db != transaction.get_connection().alias:
        raise ValidationError('资金凭证不属于当前门店')
    if locked_proofs(order.pk) is not None:
        return nullcontext()
    return reuse_history_locked(order, receipt_ids or (), replay_releases=True)


@contextmanager
def funding_savepoint():
    """显式继承本次业务动作的锁和核验结果，写入和回滚仍由外层统一失效。"""
    from dataclasses import replace
    from users.receipt_usage_guard import history_reads, transfer_proofs

    parent = history_reads.get()
    inherited = transfer_proofs() is not None
    with transaction.atomic():
        if not inherited:
            yield
            return
        token = history_reads.set(replace(parent, blocks=tuple(parent.connection.atomic_blocks)))
        try:
            yield
        finally:
            history_reads.reset(token)


def transfer_history_locked(order):
    """订单与资金互斥锁之后，按到账编号加锁，本次事务写入即失效。"""
    from .points_transfer_refund_access import permits
    from .points_addon_receipt_usage import locked_proofs
    if not permits(order, phase='refund') or locked_proofs(order.pk) is not None:
        return nullcontext()
    receipts = locked_order_receipts(order)
    return order_facts_locked(order, {receipt.pk for receipt in receipts})


def prelock_followup_receipts(order):
    """Caller already holds order and money locks, before any funding facts."""
    formal = _formal(order)
    if not formal and not getattr(settings, 'SERVICE_POINTS_FOLLOWUP_RECEIPT_USAGE_TESTING', False):
        return
    if not formal:
        require_isolated_checkout()
    receipts = locked_order_receipts(order, action='后续退款')
    if any(row.usage_version is not None for row in receipts) and not followup_eligible(order):
        raise ValidationError('该后续退款到账用途尚未接入')
    return {row.pk for row in receipts}


def prelock_posting_receipts(posting):
    """Call before locking any posting/party facts; order precedes receipt."""
    from .points_transfer_refund_access import permits
    formal_transfer = permits(phase='refund')
    formal_service = _formal(None)
    formal = formal_transfer or formal_service
    if not (formal or getattr(settings, 'SERVICE_POINTS_FIRST_REFUND_USAGE_TESTING', False)
            or getattr(settings, 'SERVICE_POINTS_FOLLOWUP_RECEIPT_USAGE_TESTING', False)
            or getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False)):
        return
    if not formal:
        require_isolated_checkout()
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('到账预锁必须在订单事务中执行')
    verified = verified_posting(posting)
    order = verified[0].proposal.case.order if verified else locked_order(
        type(posting).objects.filter(pk=posting.pk).values_list('proposal__case__order_id', flat=True).first())
    if not order:
        raise ValidationError('积分协商订单不存在')
    if formal_transfer and not permits(order, phase='refund'):
        raise ValidationError('转单退款凭证不属于当前订单')
    if formal_service and not _formal(order):
        raise ValidationError('积分退款凭证不属于当前订单')
    from .points_addon_receipt_usage import locked_proofs
    proofs = locked_proofs(order.pk)
    if proofs is not None and prelock_posting_receipts in proofs:
        return
    from .financial_lock import lock_order_money
    lock_order_money()
    receipts = locked_order_receipts(order)
    if any(row.usage_version is not None for row in receipts) and not (
            eligible(order) or followup_eligible(order) or transfer_refund_eligible(order)):
        raise ValidationError('该积分退款到账用途尚未接入')
    if proofs is not None:
        proofs[prelock_posting_receipts] = True
