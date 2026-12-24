"""Resolve the negotiation ending each service segment, not merely its account."""
from .models import OrderTransferNegotiationEvidence, OrdinaryTransferFollowupRound, OrdinaryPostRefundTransferRevision


def endings(order, receipts):
    by_id = {receipt.pk: receipt for receipt in receipts}
    result = {}
    first = (OrderTransferNegotiationEvidence.objects.filter(order=order)
             .select_related('execution__proposal').first())
    if first and first.execution_id in by_id:
        receipt = by_id[first.execution_id]
        for segment in first.snapshot.get('segments', []):
            if (segment.get('id') in (receipt.proposal.affected_segment_ids or [])
                    and segment.get('started_at') and segment.get('account_id') in receipt.proposal.affected_accounts):
                result[segment['id']] = receipt
    if not first:
        from .models import OrderOriginalShareTransfer, OrderParticipationSegment
        from .ordinary_zero_pretransfer import verify as verify_pretransfer_zero
        transfer = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).order_by('created_at', 'pk').first()
        receipt = verify_pretransfer_zero(order, before=transfer.created_at) if transfer else None
        if not receipt and transfer and order.refund_records.exists():
            from .ordinary_positive_pretransfer import verify as verify_positive_pretransfer
            receipt = verify_positive_pretransfer(order, before=transfer.created_at)[0]
        if receipt and receipt.pk in by_id:
            segments = list(OrderParticipationSegment.objects.filter(attribution__order=order,
                provider_account_id__in=receipt.proposal.affected_accounts, released_at=receipt.accepted_at,
                started_at__isnull=False))
            for segment in segments:
                result[segment.pk] = by_id[receipt.pk]
    for row in (OrdinaryTransferFollowupRound.objects.filter(order=order, execution_id__in=by_id)
                .select_related('proposal').order_by('sequence')):
        for account in row.proposal.affected_accounts:
            for segment_id in row.facts.get('segments', {}).get(str(account), []):
                result[segment_id] = by_id[row.execution_id]
    return result


def has_transfer_refund(order):
    from django.db.models import Q
    from .negotiation_zero import marked_execution_id

    zero_id = marked_execution_id(order)
    before = Q(snapshot__positive_pretransfer_execution_id__isnull=False)
    if zero_id:
        before |= Q(snapshot__zero_pretransfer_execution_id=zero_id)
    revisions = OrdinaryPostRefundTransferRevision.objects.filter(before, order=order).order_by().values_list('pk', flat=True)
    zeros = OrderTransferNegotiationEvidence.objects.filter(order=order, execution__zero_order=order,
        execution__termination_processed_at__isnull=False).order_by().values_list('pk', flat=True)
    return revisions.union(zeros, all=True).exists() or any(
        isinstance(effects, dict) and effects.get('ordinary_transfer_negotiation_version') == 1
        for effects in order.refund_records.values_list('benefit_effects', flat=True))


def after_last_refund(revision, baseline, last_round):
    return bool(revision and baseline and revision.created_at > baseline
                and (not last_round or (last_round.execution.termination_processed_at
                                         and revision.created_at > last_round.execution.termination_processed_at)))


def post_refund_transfer_version(order):
    revision = OrdinaryPostRefundTransferRevision.objects.filter(order=order).order_by('-pk').first()
    if not revision:
        return False
    last_refund = order.refund_records.order_by('-created_at', '-pk').first()
    first = OrderTransferNegotiationEvidence.objects.filter(order=order).select_related('execution').first()
    if not first and (revision.snapshot.get('zero_pretransfer_execution_id')
                      or revision.snapshot.get('positive_pretransfer_execution_id')):
        last_round = OrdinaryTransferFollowupRound.objects.filter(order=order,
            execution__termination_processed_at__isnull=False).select_related('execution').order_by('-sequence').first()
        return not last_round or revision.created_at > last_round.execution.termination_processed_at
    baseline = last_refund.created_at if last_refund else (first.execution.termination_processed_at if first else None)
    last_round = (OrdinaryTransferFollowupRound.objects.filter(order=order, execution__isnull=False)
                  .select_related('execution').order_by('-sequence').first())
    return after_last_refund(revision, baseline, last_round)
