"""Rebuild settlement readiness after two transferred-points refunds."""
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .models import Order, OrderPointsTransferFollowupFundingRevision
from .points_checkout import require_isolated_checkout
from .points_negotiation_preview import RefundedFunding
from .segment_settlement_plan import SegmentSettlementPlan
from .settlement import SettlementError


@dataclass(frozen=True)
class FollowupPlan:
    order: Order
    revision: OrderPointsTransferFollowupFundingRevision
    plan: SegmentSettlementPlan
    funding: RefundedFunding
    addon_history: list | None
    addon_boundary: datetime


def build_locked(order_id, *, now=None, allow_recorded=False, allow_finalized=False):
    from .points_transfer_refund_access import permits
    formal = permits(phase='refund') or permits(phase='settlement')
    try:
        if not formal:
            require_isolated_checkout()
    except ValidationError as exc:
        raise SettlementError('转单追加退款结算核对尚未开放') from exc
    if (not transaction.get_connection().in_atomic_block or type(order_id) is not int or order_id <= 0
            or (not formal and not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_PLAN_TESTING', False))
            or (not formal and allow_recorded and not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_TESTING', False))
            or (allow_finalized and not allow_recorded)):
        raise SettlementError('转单追加退款结算核对尚未开放')
    from .points_receipt_usage import locked_order
    order = locked_order(order_id)
    if formal and (not order or not any(permits(order, phase=phase) for phase in ('refund', 'settlement'))):
        raise SettlementError('转单追加退款结算范围尚未开放')
    if (not order or order.status != Order.Status.COMPLETED or not order.completed_at
            or (order.settled_at and not allow_finalized)
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.refund_records.count() != 2):
        raise SettlementError('转单追加退款的结算状态待核对')
    revisions = list(OrderPointsTransferFollowupFundingRevision.objects.select_for_update().filter(
        posting__points_refund__redemption__order=order).select_related('posting__proposal', 'first_posting__points_refund')[:2])
    if len(revisions) != 1:
        raise SettlementError('转单追加退款的资金凭证缺失或重复')
    revision = revisions[0]
    from .points_transfer_refund_access import has_paid_addon_before
    from .points_transfer_followup_termination import verify_locked as verify_termination
    from .points_transfer_followup_revision import verify_locked as verify_revision, _verify_followup_revision_facts_locked
    from .points_transfer_refund_evidence import (reconstruct_funding_locked, _verify_facts_locked,
                                                  _reconstruct_from_verified_facts)
    from .points_transfer_refunded_plan import build_from_verified_evidence
    try:
        addon_history = None
        if has_paid_addon_before(order, revision.posting.created_at):
            from .points_transfer_followup_scope import addon_snapshot, addon_chain_before
            addon_history = addon_snapshot(order, revision.first_posting)
            if addon_history is None or (not formal and not addon_history):
                addon_history = addon_chain_before(order, revision.first_posting, revision.posting.created_at,
                                                   pending_snapshot=revision.pending_handover_snapshot)
            if formal and not addon_history:
                raise SettlementError('追加退款加购结算范围尚未开放')
        if allow_recorded:
            funding, _ = _verify_followup_revision_facts_locked(revision)
            second = revision.posting
        else:
            second = verify_termination(revision.posting)
            funding, _ = verify_revision(revision)
        first = revision.first_posting
        from .points_transfer_followup_funding import current_funding
        funding, latest, post_transfer = current_funding(order, revision, funding)
        facts = second.participants['facts']
        if allow_recorded:
            _, facts, _ = _verify_facts_locked(order.pk, second.participants, boundary=second.created_at)
            history = _reconstruct_from_verified_facts(order.pk, facts,
                refund_id=first.points_refund.refund_id, through_transfer_id=facts['transfers'][-1]['id'])
        else:
            history = reconstruct_funding_locked(order.pk, second.participants,
                refund_id=first.points_refund.refund_id, through_transfer_id=facts['transfers'][-1]['id'],
                boundary=second.created_at)
        if post_transfer:
            from .points_followup_transfer_revision import unresolved_pending_locked
            if unresolved_pending_locked(post_transfer):
                raise SettlementError('转出加购尚未完成三方确认接替')
            facts = post_transfer.snapshot['facts']
            history = _reconstruct_from_verified_facts(order.pk, facts,
                refund_id=first.points_refund.refund_id, through_transfer_id=post_transfer.transfer_id)
            if funding.remaining_units:
                raise SettlementError('二次退款后转单的整单补资尚未足额')
        addon_boundary = second.created_at
        if latest:
            from django.utils.dateparse import parse_datetime
            addon_history = latest.points_followup_snapshot['addon_history']
            addon_boundary = parse_datetime(latest.points_followup_snapshot.get('captured_at', ''))
            if not addon_boundary:
                raise SettlementError('转单后续加购资金事件时间待核对')
        elif post_transfer:
            addon_history = post_transfer.snapshot.get('addon_history')
            addon_boundary = post_transfer.transfer.created_at
        plan, _ = build_from_verified_evidence(order, facts, history, [first, second], funding,
            now=now, addon_history=addon_history)
        return FollowupPlan(order, revision, plan, funding, addon_history, addon_boundary)
    except (ValidationError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise SettlementError('转单追加退款的履约或资金凭证待核对') from exc
