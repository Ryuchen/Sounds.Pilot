"""第三轮起按同一份分配计划释放补资，原请求重试只核对原流水。"""
from dataclasses import asdict
from contextlib import contextmanager
from contextvars import ContextVar

from django.db.models import Q
from rest_framework.exceptions import ValidationError
from stores.db import transaction

_posting = ContextVar('points_round_release_posting', default=None)


@contextmanager
def posting_scope(order, posting):
    if not transaction.get_connection().in_atomic_block or posting.proposal.case.order_id != order.pk:
        raise ValidationError('多轮退款暂态不属于当前事务')
    token = _posting.set((transaction.get_connection().alias, order.pk, posting.pk))
    try:
        yield
    finally:
        _posting.reset(token)


def posting_active(order, posting):
    return bool(transaction.get_connection().in_atomic_block and _posting.get() ==
                (transaction.get_connection().alias, order.pk, posting.pk))


def _previous_context(before_state, calculation):
    previous, addon, transfer = (before_state['round'], before_state['addon'], before_state['transfer'])
    context = {'prior_round_id': previous.pk, 'prior_round_hash': previous.evidence_hash,
        'previous_addon_id': addon.pk if addon else None, 'previous_addon_hash': addon.evidence_hash if addon else None,
        'previous_transfer_id': transfer.pk if transfer else None,
        'previous_transfer_hash': transfer.evidence_hash if transfer else None,
        'prior_funding': asdict(before_state['funding']), 'allocations': before_state['allocations']}
    if calculation.get('pending_handovers'):
        context['pending_handovers'] = calculation['pending_handovers']
    if calculation.get('provider_recoveries') is not None:
        context['provider_recoveries'] = calculation['provider_recoveries']
    if calculation.get('paid_snapshot') is not None:
        context['paid_snapshot'] = calculation['paid_snapshot']
    if any(calculation.get(key) != value for key, value in context.items()):
        raise ValidationError('多轮退款前版与确认方案不一致')
    return context


def record_locked(order, posting, calculation, *, transfer_revision, before_state):
    from .points_receipt_usage import funding_savepoint

    if (not transaction.get_connection().in_atomic_block or posting.proposal.case.order_id != order.pk
            or not isinstance(calculation, dict) or calculation.get('order_id') != order.pk
            or calculation.get('case_id') != posting.proposal.case_id or calculation.get('shortfall_units') != 0):
        raise ValidationError('多轮退款释放不属于当前事务或承担不足')
    with (posting_scope(order, posting) if before_state is not None else funding_savepoint()):
        return _record_locked(order, posting, calculation, transfer_revision, before_state)


def _record_locked(order, posting, calculation, transfer_revision, before_state):
    from .models import Order, OrderPointsFundingAllocation, OrderPointsFundingRelease, PointsRefundRoundEvidence
    from .points_funding_allocation import plan_release, PointsFundingAllocationError
    from .points_refund_round_evidence import record_locked as record_version
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_sources import (record_followup_release_locked, record_round_release_locked,
                                             record_release_rows_locked)

    previous = transfer = None
    if before_state is not None:
        context = _previous_context(before_state, calculation)
        previous, transfer = before_state['round'], before_state['transfer']
        if transfer_revision.pk != previous.transfer_revision_id:
            raise ValidationError('多轮退款前版与确认方案不一致')
    else:
        from .financial_lock import lock_order_money
        order = Order.objects.select_for_update().filter(pk=order.pk).first()
        if (not order or transfer_revision.order_id != order.pk
                or calculation.get('prior_version_id') != transfer_revision.pk
                or calculation.get('segment_id') != transfer_revision.transfer.next_segment_id
                or calculation.get('account_id') != transfer_revision.transfer.next_segment.provider_account_id
                or any(type(calculation.get(k)) is not int or calculation[k] < 0 for k in ('wallet_units', 'deposit_units'))):
            raise ValidationError('第三轮退款实际履约或承担范围不一致')
        lock_order_money()
        context = {'allocations': calculation.get('allocations')}
    funding, planned = calculation.get('funding'), calculation.get('releases')
    if not isinstance(context['allocations'], list) or not isinstance(funding, dict) or not isinstance(planned, list):
        raise ValidationError('多轮退款释放计划缺失')
    try:
        parts = plan_release(allocations=context['allocations'], amount=funding['release_units'])
    except (KeyError, PointsFundingAllocationError) as exc:
        raise ValidationError('多轮退款释放计划异常') from exc
    if sorted([[p.allocation_id, p.amount] for p in parts]) != planned:
        raise ValidationError('多轮退款释放计划已变化')
    owner = Q(redemption__order=order) | Q(service_order=order)
    ids = [row[0] for row in context['allocations']]
    owned = OrderPointsFundingAllocation.objects.filter(owner)
    existing = PointsRefundRoundEvidence.objects.filter(posting=posting).exists()
    if previous:
        if existing:
            raise ValidationError('多轮退款已存在实际释放，请按原请求回读')
        allocations = list(owned.select_for_update().filter(pk__in=ids).order_by('pk'))
        if [row.pk for row in allocations] != ids:
            raise ValidationError('多轮退款分配不属于本单')
        receipt_ids = {row.receipt_id for row in allocations}
    else:
        # 第三轮已锁定到账。原单没有补资时，只有回读才允许用后来到账的原件作见证。
        witnesses = owned.filter(created_at__gt=posting.created_at) if existing and not ids else owned.filter(pk__in=ids)
        receipt_ids = set(witnesses.values_list('receipt_id', flat=True))
    receipts = list(PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=receipt_ids).order_by('pk'))
    if len(receipts) != len(receipt_ids) or any(row.usage_version is None for row in receipts):
        raise ValidationError('多轮退款到账用途账本缺失')
    if previous:
        from .points_funding_evidence import allocation_balances
        if allocation_balances(allocations) != context['allocations']:
            raise ValidationError('多轮退款前的真实到账余额已变化')
    releases = OrderPointsFundingRelease.objects.filter(posting=posting)
    if not existing:
        if releases.exists():
            raise ValidationError('退款存在无来源释放流水')
        OrderPointsFundingRelease.record_parts(posting, ((part.allocation_id, part.amount) for part in parts))
    rows = list(releases.select_related('allocation__receipt').order_by('allocation__receipt_id', 'pk'))
    if sorted([[row.allocation_id, row.amount] for row in rows]) != planned:
        raise ValidationError('退款原释放流水已变化')
    source = {**context, 'funding': funding, 'releases': planned}
    version = record_version(order, posting, transfer_revision=transfer_revision, previous=previous,
                             latest_transfer_version=transfer, current_release=source)
    witness_ids = ()
    if not previous and not rows:
        witness = witnesses.select_related('receipt').order_by('pk').first()
        if witness:
            from types import SimpleNamespace
            from .points_third_refund_receipt_usage import facts
            facts(SimpleNamespace(posting=posting, allocation=witness, pk=0, amount=0))
            witness_ids = (witness.receipt_id,)
        elif ids:
            raise ValidationError('第三轮零释放缺少到账见证')
        else:
            from .points_third_refund_no_receipt import verify_locked
            verify_locked(order, posting, transfer_revision, source)
    record = record_round_release_locked if previous else record_followup_release_locked
    record_release_rows_locked(rows, record, witnesses=witness_ids)
    if previous:
        from .points_round_receipt_usage import verify_locked
        verify_locked(version)
    return version


@transaction.atomic()
def record_addon_change_locked(order, capture, versions, snapshot, *, payment=None, refund=None, handover=None, **changes):
    from common.canonical_json import digest
    from users.receipt_usage_sources import record_third_addon_release_locked, record_release_rows_locked
    from .models import OrderAddonFundingReleaseRun, PointsThirdAddonFundingRevision
    from .points_funding_allocation import plan_round_change, PointsFundingAllocationError
    from .points_third_addon_receipt_usage import verify_run_locked

    third, previous, transfer, latest = versions
    events = {key: value for key, value in (('payment', payment), ('refund', refund), ('handover', handover))
              if value is not None}
    if len(events) != 1 or OrderAddonFundingReleaseRun.objects.filter(**events).exists():
        raise ValidationError('加购资金事件缺失或已入账')
    try:
        after, parts = plan_round_change(capture.before, capture.allocations, **changes)
    except PointsFundingAllocationError as exc:
        raise ValidationError(str(exc)) from exc
    run = OrderAddonFundingReleaseRun.objects.create(**events, required_amount=after['required_units'],
        allocated_before=after['allocated_units'], released_amount=after['release_units'],
        allocation_snapshot=capture.allocations)
    snapshot.update(third_id=third.pk, third_hash=third.evidence_hash, previous_id=previous.pk if previous else None,
        previous_hash=previous.evidence_hash if previous else None, before=capture.before, after=after,
        allocations=capture.allocations, releases=sorted([[p.allocation_id, p.amount] for p in parts]))
    if transfer:
        snapshot.update(previous_transfer_id=transfer.pk, previous_transfer_hash=transfer.evidence_hash)
    if latest:
        snapshot.update(previous_round_id=latest.pk, previous_round_hash=latest.evidence_hash)
    revision = PointsThirdAddonFundingRevision.objects.create(order=order, third=third, run=run, previous=previous,
        previous_transfer=transfer, previous_round=latest, snapshot=snapshot, evidence_hash=digest(snapshot), **events)
    run.record_parts(parts)
    releases = list(run.releases.select_related('allocation__receipt').order_by('allocation__receipt_id', 'pk'))
    from .points_addon_receipt_usage import reuse_history_locked
    receipt_ids = {row.allocation.receipt_id for row in releases}
    with reuse_history_locked(order, receipt_ids, replay_releases=True):
        record_release_rows_locked(releases, record_third_addon_release_locked)
        verify_run_locked(run)
    return revision
