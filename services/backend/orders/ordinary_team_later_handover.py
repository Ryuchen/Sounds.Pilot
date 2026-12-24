"""Rebuild later ordinary team handovers from the previous actual shares."""
from django.core.exceptions import ValidationError

from . import addon_handover_evidence as handover_facts


def verify(handover):
    from .addon_handover import current_responsibilities
    from .addon_intents import _commission
    from .addon_offers import AddonSelectionError
    from .ordinary_team_pre_main_handover import verify as verify_prior
    payment, order = handover.payment, handover.payment.intent.order
    mains = list(order.refund_records.filter(created_at__lte=handover.accepted_at).order_by('created_at', 'pk')) if handover.accepted_at else []
    if (handover.status != 'ACCEPTED' or not handover.previous_id or not handover.created_at
            or not handover.accepted_at or handover.created_at > handover.accepted_at
            or len(mains) > 1 or (mains and mains[0].created_at >= handover.created_at)
            or order.addon_refunds.filter(created_at__gte=handover.created_at,
                                          created_at__lte=handover.accepted_at).exists()
            or order.providers.filter(settled_at__lte=handover.accepted_at).exists()):
        raise ValidationError('后续普通加购接替时序异常')
    previous, shares = current_responsibilities(payment, before=handover.created_at)
    if (not previous or previous.pk != handover.previous_id
            or previous.accepted_at >= handover.created_at):
        raise ValidationError('后续普通加购接替的前次版本异常')
    if order.refund_records.filter(created_at__lt=previous.accepted_at).exists():
        from .ordinary_refunded_team_handover import verify as verify_prior_refunded
        verify_prior_refunded(previous)
    else:
        verify_prior(previous)
    from .ordinary_pending_handover_refund import verify_retry
    if not verify_retry(payment, before_version=handover.version, before=handover.created_at):
        raise ValidationError('后续普通加购接替的历史版本异常')
    pre_boundary = mains[0].created_at if mains else handover.created_at
    if order.addon_refunds.filter(created_at__lt=pre_boundary).exists():
        from .ordinary_multi_prior_addon_facts import verify as verify_refunds
        verify_refunds(order, pre_boundary)
    if mains:
        from .models import NegotiationExecution, OrderAddonFundingReleaseRun, PointsHandoverRefundInvalidation
        from .ordinary_refund_receipt_evidence import verified_shares
        from .ordinary_addon_after_main_release import _digest
        execution = NegotiationExecution.objects.filter(refund=mains[0], termination_processed_at__isnull=False).first()
        verified = verified_shares(execution) if execution and execution.termination_processed_at < handover.created_at else ()
        if len(verified) != 1 or verified[0].account_id != handover.source_segment.provider_account_id:
            raise ValidationError('后续接替的主单终止来源异常')
        for refund in order.addon_refunds.filter(created_at__gt=mains[0].created_at, created_at__lt=handover.created_at):
            event = PointsHandoverRefundInvalidation.objects.filter(refund=refund, handover__payment=payment,
                handover__version__lt=handover.version).first()
            run = OrderAddonFundingReleaseRun.objects.filter(refund=refund).first()
            if (not event or not run or run.created_at >= handover.created_at
                    or not isinstance(run.ordinary_refund_snapshot, dict)
                    or run.ordinary_refund_snapshot.get('kind') != 'ordinary_addon_after_main_refund_v1'
                    or run.ordinary_refund_hash != _digest(run, run.ordinary_refund_snapshot)):
                raise ValidationError('后续接替前退款资金版本异常')
    active = [row for row in shares if row['is_current']]
    source, target = handover.source_segment, handover.target_segment
    if (len(active) != 1 or active[0]['segment_id'] != source.pk or active[0]['basis'] != handover.source_basis_before
            or source.attribution.order_id != order.pk or target.attribution.order_id != order.pk
            or source.provider_account_id == target.provider_account_id or not source.started_at or not target.started_at
            or target.started_at > handover.created_at or (not mains and source.released_at and source.released_at < handover.accepted_at)
            or (target.released_at and target.released_at < handover.accepted_at)
            or not handover.transferred_basis or handover.retained_basis + handover.transferred_basis != active[0]['basis']
            or not handover.remaining_work or (handover.retained_basis and not handover.completed_work)):
        raise ValidationError('后续普通加购接替本人份额异常')
    if not handover_facts.approvals(payment, handover):
        raise ValidationError('后续普通加购接替三方确认异常')
    try:
        commission = _commission(target, allow_refund_review=True, lock=False)
    except AddonSelectionError as exc:
        raise ValidationError('后续普通加购接替抽成异常') from exc
    expected = handover_facts.split(handover, active[0], commission, shares)
    rows = list(handover.shares.order_by('position'))
    if not handover_facts.matches(rows, expected):
        raise ValidationError('后续普通加购接替逐段收益异常')
    if not handover_facts.matches_audit(payment, handover):
        raise ValidationError('后续普通加购接替审计异常')
    return handover


def can_start(payment):
    from .ordinary_pending_handover_refund import verify_retry
    return verify_retry(payment)
