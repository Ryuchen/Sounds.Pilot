"""Locked funding baseline for a later real points-refund proposal.

This is not an authorization or posting API.  Its caller must already hold
the tenant's order, money and receipt locks, and must check the case scope.
"""
from dataclasses import asdict, dataclass, replace

from rest_framework.exceptions import ValidationError
from stores.db import transaction


def current_locked(order, *, allocation_replay=None):
    from .models import PointsThirdAddonFundingRevision, PointsThirdTransferRevision, OrderAddonRefundMainSegmentDeduction
    from .points_transfer_refund_access import permits
    from .points_refund_round_evidence import _facts
    from .points_negotiation_preview import RefundedFunding
    from .points_funding_evidence import allocation_balances, verified_order_allocations_locked
    from .points_transfer_segment_math import segment_lines
    if not transaction.get_connection().in_atomic_block or not permits(order, phase='refund'):
        raise ValidationError('多轮退款资金须在本单事务中核对')
    from .points_round_closed import load_locked
    postings, versions, closed = load_locked(order)
    latest = versions[-1]
    source = latest.snapshot['rounds'][-1].get('release_source')
    if not isinstance(source, list) or len(source) != 2 or source[0] != 'current' or not isinstance(source[1], dict):
        raise ValidationError('最近退款缺少实际释放资金计划')
    actual, deductions = _facts(order, latest.posting, current_release=source[1])
    if actual.get('rounds') != latest.snapshot['rounds']:
        raise ValidationError('最近退款原支付或逐笔释放事实不一致')
    addon, transfer = _last_changes(order)
    following = [event for event in (addon, transfer) if event and event.created_at > latest.created_at]
    if len(postings) > 3:
        later_addons = PointsThirdAddonFundingRevision.objects.filter(order=order, created_at__gt=latest.created_at)
        later_transfers = PointsThirdTransferRevision.objects.filter(order=order, created_at__gt=latest.created_at)
        if (any(event.previous_round_id != latest.pk for event in later_addons)
                or any(event.previous_round_id != latest.pk for event in later_transfers)):
            raise ValidationError('多轮退款后新增付款、加购退款或转单资金版本尚未接通')
    if addon:
        from .points_third_addon_receipt_usage import verify_run_locked
        verify_run_locked(addon.run)
    if transfer:
        from .points_third_addon_receipt_usage import verify_third_transfer_run_locked
        verify_third_transfer_run_locked(transfer)
    latest_event = max(following, key=lambda event: (event.created_at, event.pk), default=None)
    base = RefundedFunding.from_snapshot((latest_event.snapshot['after'] if latest_event else source[1]['funding']))
    verified = verified_order_allocations_locked(order, allocation_replay=allocation_replay)
    allocation_rows = allocation_balances(verified)
    receipts = {item.pk: item.receipt_id for item in verified}
    if any(released > amount for _, amount, released in allocation_rows):
        raise ValidationError('多轮退款已有释放超过实际到账')
    available = sum(amount - released for _, amount, released in allocation_rows)
    if available > base.required_units:
        raise ValidationError('多轮退款实际到账超过当前缺口')
    funding = replace(base, allocated_units=available, release_units=0,
                      remaining_units=max(base.required_units - available, 0))
    source_transfer = transfer if transfer and (not latest.latest_transfer_version_id
        or transfer.created_at >= latest.latest_transfer_version.created_at) else latest.latest_transfer_version
    anchor = source_transfer if source_transfer else latest.transfer_revision
    facts = anchor.snapshot.get('facts') if isinstance(anchor.snapshot, dict) else None
    if not isinstance(facts, dict):
        raise ValidationError('多轮退款履约资金快照缺失')
    lines = segment_lines(facts, through_transfer_id=anchor.transfer_id)
    income = {row[0]: row[4] for row in lines}
    for segment_id, amount in deductions:
        if segment_id not in income or amount > income[segment_id]:
            raise ValidationError('历史退款超过本人履约段收益')
        income[segment_id] -= amount
    for segment_id, amount in OrderAddonRefundMainSegmentDeduction.objects.filter(
            participant__proposal__payment__intent__order=order,
            participant__proposal__refund__isnull=False).values_list('segment_id', 'amount'):
        if segment_id not in income or amount > income[segment_id]:
            raise ValidationError('加购退款主单承担超过对应履约段')
        income[segment_id] -= amount
    return {'third': versions[0], 'round': latest, 'addon': addon, 'transfer': transfer,
            'funding': funding, 'allocations': allocation_rows, 'segment_income': income,
            'closed_segment_ids': closed, 'postings': postings, 'receipt_ids': receipts}


@dataclass(frozen=True)
class FundingCapture:
    alias: str
    order_id: int
    versions: tuple
    before: dict
    allocations: list


def _versions(third, addon, transfer, latest):
    return tuple((row.pk, row.evidence_hash) if row else None for row in (third, addon, transfer, latest))


def _last_changes(order):
    from .models import PointsThirdAddonFundingRevision, PointsThirdTransferRevision
    return (PointsThirdAddonFundingRevision.objects.select_for_update().filter(order=order)
            .order_by('-created_at', '-pk').first(),
            PointsThirdTransferRevision.objects.select_for_update().filter(order=order)
            .order_by('-created_at', '-pk').first())


def capture_change_locked(order):
    """三轮后变更前核账。调用方仍须校验本次业务对象、操作人和可操作状态。"""
    from .models import PointsRefundRoundEvidence
    from .points_checkout import require_order_funding_access
    from .points_transfer_refund_access import permits
    from .points_round_settlement_plan import prepare_locked

    connection = transaction.get_connection()
    if (not connection.in_atomic_block or not permits(order, phase='refund')
            or order.settled_at or order.providers.filter(settled_at__isnull=False).exists()):
        raise ValidationError('多轮退款后的资金变更须在本单未结算事务内核对')
    count = order.refund_records.count()
    if count < 3:
        raise ValidationError('多轮退款的实际结案版本不完整')
    if count == 3:
        require_order_funding_access(order)
        rows, funding = prepare_locked(order.pk, funding_only=True, third_only=True)
        third = PointsRefundRoundEvidence.objects.select_for_update().get(order=order)
        addon, transfer = _last_changes(order)
        latest = None
    else:
        state = current_locked(order)
        third, latest = state['third'], state['round']
        addon, transfer = state['addon'], state['transfer']
        rows, funding = state['allocations'], state['funding']
    return FundingCapture(connection.alias, order.pk, _versions(third, addon, transfer, latest), asdict(funding), rows)


def check_change_locked(order, capture, event_at):
    """写入前重读版本。即使预核时没有后续退款，也不能漏掉刚产生的新版本。"""
    from .models import PointsRefundRoundEvidence

    connection = transaction.get_connection()
    if (not connection.in_atomic_block or not event_at
            or (connection.alias, order.pk) != (capture.alias, capture.order_id)):
        raise ValidationError('资金预核与当前门店或订单不一致')
    rounds = list(PointsRefundRoundEvidence.objects.select_for_update().filter(order=order)
                  .select_related('posting').order_by('posting__created_at', 'posting_id'))
    if (not rounds or len(rounds) != order.refund_records.count() - 2
            or any(not row.posting.termination_processed_at for row in rounds)):
        raise ValidationError('多轮退款的实际结案版本不完整')
    third, latest = rounds[0], rounds[-1] if len(rounds) > 1 else None
    addon, transfer = _last_changes(order)
    if (capture.versions != _versions(third, addon, transfer, latest)
            or event_at <= third.posting.termination_processed_at
            or any(row and event_at <= row.created_at for row in (latest, addon, transfer))):
        raise ValidationError('多轮退款后资金版本或事件顺序已变化')
    return third, addon, transfer, latest


def verify_active_segment_locked(order, segment):
    """Verify this new add-on's current segment before allowing refund REVIEW."""
    from .points_business_access import _bind, permits
    if (not transaction.get_connection().in_atomic_block or order.refund_records.count() < 3
            or segment.attribution.order_id != order.pk or not segment.started_at or segment.released_at
            or not order.providers.filter(provider_account_id=segment.provider_account_id,
                                          released_at__isnull=True, settled_at__isnull=True).exists()
            or not (any(permits(order, phase=phase) for phase in ('refund', 'payment'))
                    or permits(order, phase='handover', kind='transfer_addon'))):
        raise ValidationError('加购的当前履约段或资金范围异常')
    with _bind(phase='refund', kind='transfer_addon', order_id=order.pk,
               account_id=order.customer_account_id, service_id=order.service_id):
        state = current_locked(order)
    if segment.pk not in state['segment_income'] or segment.pk in state['closed_segment_ids']:
        raise ValidationError('加购履约段不在真实未终止资金版本中')
    return state
