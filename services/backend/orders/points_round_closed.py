"""Verify the order, decisions and closed segments without authorizing any payout."""
from copy import copy

from rest_framework.exceptions import ValidationError
from stores.db import transaction


def from_postings(postings):
    result = {}
    for posting in postings:
        if not posting.termination_processed_at:
            raise ValidationError('尚未结案的退款不能关闭履约段')
        chosen = posting.proposal.affected_segment_ids
        if chosen is None:
            participants = posting.participants
            entries = (participants.get('facts', {}).get('segments', []) if isinstance(participants, dict)
                       else participants if isinstance(participants, list) else [])
            grouped = {account: [] for account in posting.proposal.affected_accounts}
            for item in entries:
                if not isinstance(item, dict):
                    raise ValidationError('历史退款履约段凭证异常')
                account = item.get('account_id')
                if item.get('started_at') and account in grouped:
                    grouped[account].append(item.get('id') if isinstance(participants, dict) else item.get('segment_id'))
            if any(len(ids) != 1 for ids in grouped.values()):
                raise ValidationError('历史退款未能唯一证明受影响履约段')
            chosen = [ids[0] for ids in grouped.values()]
        if (not isinstance(chosen, list) or not chosen
                or any(type(pk) is not int or pk <= 0 or pk in result for pk in chosen)
                or len(set(chosen)) != len(chosen)):
            raise ValidationError('已终止履约段凭证异常或重复')
        result.update({pk: posting.pk for pk in chosen})
    return result


def load_locked(order):
    from .models import PointsNegotiationPosting, PointsRefundRoundEvidence
    from .points_refund_round_evidence import _digest
    from .points_negotiation_execution import participant_digest
    from .negotiation_proposals import verify_proposal_snapshot, verify_decisions

    connection = transaction.get_connection()
    if not connection.in_atomic_block or order._state.db != connection.alias:
        raise ValidationError('履约结案须在本店订单事务内核对')
    postings = list(PointsNegotiationPosting.objects.select_for_update().filter(
        points_refund__redemption__order=order).select_related('proposal__case', 'points_refund__refund')
        .prefetch_related('proposal__decisions').order_by('created_at', 'pk'))
    versions = list(PointsRefundRoundEvidence.objects.select_for_update().filter(order=order)
        .select_related('posting', 'transfer_revision__transfer', 'latest_transfer_version')
        .order_by('posting__created_at', 'posting_id'))
    if (len(postings) < 3 or len(postings) != order.refund_records.count() or len(versions) != len(postings) - 2
            or [v.posting_id for v in versions] != [p.pk for p in postings[2:]]
            or any(not p.termination_processed_at for p in postings)):
        raise ValidationError('多轮退款的实际结案版本不完整')
    for i, version in enumerate(versions):
        latest = version.latest_transfer_version
        if (version.previous_id != (versions[i - 1].pk if i else None)
                or not isinstance(version.snapshot, dict) or not isinstance(version.snapshot.get('rounds'), list)
                or any(not isinstance(row, dict) for row in version.snapshot['rounds'])
                or version.evidence_hash != _digest(version.snapshot)
                or version.snapshot.get('order_id') != order.pk
                or version.transfer_revision.order_id != order.pk
                or version.snapshot.get('transfer_revision_id') != version.transfer_revision_id
                or (latest and (not i or latest.order_id != order.pk))
                or version.snapshot.get('latest_transfer_version_id') != version.latest_transfer_version_id
                or version.snapshot.get('latest_transfer_version_hash') != getattr(latest, 'evidence_hash', None)
                or (i and version.snapshot['rounds'][:-1] != versions[i - 1].snapshot['rounds'])
                or [entry.get('posting_id') for entry in version.snapshot['rounds']] != [p.pk for p in postings[:i + 3]]):
            raise ValidationError('多轮退款版本前链异常')
    for item, recorded in zip(postings, versions[-1].snapshot['rounds'], strict=True):
        proposal, proof = item.proposal, item.points_refund
        if (proposal.case.order_id != order.pk or proposal.status != 'ACCEPTED'
                or proposal.accepted_at != item.accepted_at or proposal.terms_hash != item.terms_hash
                or item.participants_hash != participant_digest(proposal, item.participants)
                or proof.refund.order_id != order.pk or recorded.get('proof_id') != proof.pk
                or recorded.get('refund_id') != proof.refund_id):
            raise ValidationError('履约结案与协商退款凭证不一致')
        # 后续协商会复用同一售后单，逐版使用签认时的发起时间和请求号。
        episode = copy(proposal.case)
        episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
        verify_proposal_snapshot(episode, proposal)
        verify_decisions(order.customer_account_id, proposal, list(proposal.decisions.all()))
    from .models import OrderParticipationSegment
    closed_map = from_postings(postings)
    closed = set(closed_map)
    segments = {row.pk: row for row in OrderParticipationSegment.objects.filter(
        pk__in=closed, attribution__order=order).select_related('original_transfer_out__next_segment')}
    if set(segments) != closed:
        raise ValidationError('已结案退款的履约段不属于本单')
    for posting in postings:
        chosen = [segments[pk] for pk, posting_id in closed_map.items() if posting_id == posting.pk]
        if {row.provider_account_id for row in chosen} != set(posting.proposal.affected_accounts):
            raise ValidationError('已结案退款的履约段事实异常')
        if posting.termination_in_service:
            for row in chosen:
                # 转出段在交接时结束，后续协商只处理其留存收益。
                transfer_out = getattr(row, 'original_transfer_out', None)
                if transfer_out:
                    if (row.released_at != transfer_out.created_at or row.released_at > posting.accepted_at
                            or transfer_out.retained_share != row.original_share or not row.original_share
                            or transfer_out.next_segment.attribution_id != row.attribution_id):
                        raise ValidationError('已结案退款的转出段凭证异常')
                elif row.released_at != posting.accepted_at:
                    raise ValidationError('已结案退款的履约段事实异常')
    return postings, versions, closed
