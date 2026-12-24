"""多轮积分退款后，仅允许未终止的履约段继续转单。"""
from rest_framework.exceptions import ValidationError
from common.canonical_json import digest


def _digest(snapshot):
    return digest(snapshot)


def capture_locked(order):
    from .points_transfer_refund_evidence import _facts
    from .points_transfer_segment_math import segment_lines
    from .points_round_funding import capture_change_locked
    if order.status != order.Status.IN_SERVICE:
        raise ValidationError('第三轮后转单资金范围尚未接通')
    funding = capture_change_locked(order)
    facts = _facts(order)
    if not facts.get('transfers'):
        raise ValidationError('第三轮前转单履约事实缺失')
    lines = segment_lines(facts, through_transfer_id=facts['transfers'][-1]['id'])
    from .models import PointsNegotiationPosting, OrderParticipationSegment
    from .points_round_closed import from_postings
    postings = list(PointsNegotiationPosting.objects.select_for_update().filter(
        points_refund__redemption__order=order).select_related('proposal').order_by('created_at', 'pk'))
    if len(postings) != order.refund_records.count():
        raise ValidationError('转单前退款结案事实不完整')
    closed = from_postings(postings)
    # 转出段的退款只冲留存收益。只有没有接替人的终止段才减少在单席位。
    ended = list(OrderParticipationSegment.objects.filter(attribution__order=order, pk__in=closed,
        original_transfer_out__isnull=True))
    if ended:
        if len(ended) != 1:
            raise ValidationError('转单前已没有可交接的履约席位')
        segment = ended[0]
        posting = next(p for p in postings if p.pk == closed[segment.pk])
        if (not posting.termination_in_service or segment.released_at != posting.accepted_at
                or not order.providers.filter(provider_account_id=segment.provider_account_id,
                                              released_at=posting.accepted_at).exists()):
            raise ValidationError('转单前终止席位与退款结案记录不一致')
    return {'funding': funding, 'before_facts': facts, 'before_income': sum(row[4] for row in lines),
            'postings': postings, 'terminated_segment': ended[0] if ended else None}


def record_locked(order, transfer, capture):
    from .models import PointsThirdTransferRevision, PointsThirdTransferRelease, OrderAddonPayment, OrderPrestartHandoff
    from .points_round_funding import check_change_locked
    from .points_transfer_refund_evidence import _facts
    from .points_transfer_segment_math import segment_lines
    from .points_third_addon_responsibilities import current
    from .points_funding_allocation import plan_round_change, PointsFundingAllocationError
    if transfer.previous_segment.attribution.order_id != order.pk or transfer.next_segment.attribution.order_id != order.pk:
        raise ValidationError('第三轮后转单缺少同事务预核')
    funding = capture['funding']
    third, addon, previous, previous_round = check_change_locked(order, funding, transfer.created_at)
    if PointsThirdTransferRevision.objects.filter(transfer=transfer).exists():
        raise ValidationError('第三轮后转单的事件前版不一致')
    postings = capture['postings']
    for posting in postings:
        segments = posting.proposal.affected_segment_ids or []
        if (transfer.previous_segment_id in segments or
                (not segments and transfer.previous_segment.provider_account_id in posting.proposal.affected_accounts)):
            raise ValidationError('已确认终止的履约段不能再次转单')
    facts = _facts(order)
    if (not facts.get('transfers') or facts['transfers'][-1]['id'] != transfer.pk
            or {row['id'] for row in facts['transfers'][:-1]} !=
               {row['id'] for row in capture['before_facts']['transfers']}):
        raise ValidationError('转单实际履约事件与预核不一致')
    segments = {row['id']: row for row in facts['segments']}
    from .points_transfer_refund_access import _prestart_slot_counts
    prestart = OrderPrestartHandoff.objects.filter(order=order).order_by('-pk').first()
    counts = _prestart_slot_counts(order, prestart) if prestart else {}
    for event in facts['transfers']:
        source = segments.get(event['previous_segment_id'])
        if not source:
            raise ValidationError('转单所属席位缺失')
        counts[source['slot']] = counts.get(source['slot'], 0) + 1
    if any(count > 2 for count in counts.values()):
        raise ValidationError('同一席位改派和转单次数超过上限')
    lines = segment_lines(facts, through_transfer_id=transfer.pk)
    # The transfer really ended its target segment. Supersede only pending
    # proposals bound to that target before deciding which liabilities remain;
    # all changes roll back together if funding capture or release fails.
    from .points_third_target_invalidation import record_transfer_locked
    record_transfer_locked(order, transfer)
    pending = []
    for payment in OrderAddonPayment.objects.select_for_update().filter(intent__order=order).order_by('pk'):
        if payment.buyer_transaction.created_at >= transfer.created_at:
            raise ValidationError('转单与加购付款的时间顺序异常')
        _, shares = current(payment, lock=True, before=transfer.created_at)
        source = [row for row in shares if row['is_current'] and row['basis'] > 0
                  and row['segment_id'] == transfer.previous_segment_id]
        if source:
            if len(source) != 1 or payment.handovers.filter(status='PENDING').exists():
                raise ValidationError('转出加购责任或待确认方案异常')
            pending.append([payment.pk, source[0]['segment_id'], source[0]['basis']])
    before, allocations = funding.before, funding.allocations
    try:
        after, parts = plan_round_change(before, allocations,
            provider_delta=sum(row[4] for row in lines) - capture['before_income'])
    except PointsFundingAllocationError as exc:
        raise ValidationError('第三轮后转单到账释放异常') from exc
    snapshot = {'kind': 'POINTS_THIRD_TRANSFER_V1', 'third_id': third.pk, 'third_hash': third.evidence_hash,
        'previous_addon_id': addon.pk if addon else None, 'previous_addon_hash': addon.evidence_hash if addon else None,
        'previous_transfer_id': previous.pk if previous else None, 'previous_transfer_hash': previous.evidence_hash if previous else None,
        'transfer_id': transfer.pk, 'posting_ids': [p.pk for p in postings],
        'before_facts': capture['before_facts'], 'facts': facts, 'before_income': capture['before_income'],
        'segment_income': [[row[0], row[4]] for row in lines],
        'before': before, 'after': after, 'allocations': allocations,
        'releases': sorted([[p.allocation_id, p.amount] for p in parts]), 'pending_handover': pending}
    if previous_round:
        snapshot.update(previous_round_id=previous_round.pk, previous_round_hash=previous_round.evidence_hash)
    version = PointsThirdTransferRevision.objects.create(order=order, transfer=transfer, third=third,
        previous_addon=addon, previous_transfer=previous, previous_round=previous_round,
        snapshot=snapshot, evidence_hash=_digest(snapshot))
    PointsThirdTransferRelease.objects.bulk_create([PointsThirdTransferRelease(revision=version,
        allocation_id=p.allocation_id, amount=p.amount) for p in parts])
    from users.receipt_usage_sources import record_third_transfer_release_locked, record_release_usage_locked
    record_release_usage_locked(version.releases, record_third_transfer_release_locked, versioned_only=False)
    from .points_third_addon_receipt_usage import verify_third_transfer_run_locked
    verify_third_transfer_run_locked(version)
    return version
