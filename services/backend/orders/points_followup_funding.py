"""同一事务内核对两次退款、后续加购和整单补资。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .financial_lock import lock_order_money
from .models import Order, OrderPointsFollowupFundingRevision, PointsNegotiationPosting
from .points_checkout import require_isolated_checkout
from .points_funding_evidence import VerifiedOrderFunding, verified_order_allocations_locked
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError


if TYPE_CHECKING:
    from .points_followup_addon_version import EffectiveRevision


@dataclass(frozen=True)
class FollowupFunding:
    funding: VerifiedOrderFunding
    first: PointsNegotiationPosting
    posting: PointsNegotiationPosting
    revision: OrderPointsFollowupFundingRevision | EffectiveRevision
    uses: list[tuple[int, int]]


def verify_followup_funding(order_id):
    return load_followup_funding(order_id).funding


@transaction.atomic
def load_followup_funding(order_id):
    from .points_business_access import permits
    formal = any(permits(phase=phase, kind=kind) for kind in ('service', 'addon')
                 for phase in ('refund', 'report', 'settlement', 'funding'))
    if not formal:
        try:
            require_isolated_checkout()
        except ValidationError as exc:
            raise PointsFundingPlanError('后续退款补资核对尚未开放') from exc
    if ((not formal and not getattr(settings, 'SERVICE_POINTS_FOLLOWUP_FUNDING_TESTING', False))
            or type(order_id) is not int or order_id <= 0):
        raise PointsFundingPlanError('后续退款补资核对尚未开放')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise PointsFundingPlanError('订单不存在')
    if formal and not any(permits(order, phase=phase, kind=kind) for kind in ('service', 'addon')
                          for phase in ('refund', 'report', 'settlement', 'funding')):
        raise PointsFundingPlanError('后续退款补资不属于当前订单')
    lock_order_money()
    from .points_receipt_usage import order_facts_locked, prelock_followup_receipts
    with order_facts_locked(order, prelock_followup_receipts(order)):
        return _funding_from_postings_locked(order)


def _funding_from_postings_locked(order):
    from .points_receipt_usage import followup_eligible
    postings = list(PointsNegotiationPosting.objects.select_for_update().filter(
        points_refund__redemption__order=order).select_related('proposal__points_terms').order_by('pk'))
    if len(postings) != 2 or order.refund_records.count() != 2:
        raise PointsFundingPlanError('后续退款记录不完整')
    followups = [posting for posting in postings if posting.proposal.points_terms.prior_refund_id]
    if len(followups) != 1:
        raise PointsFundingPlanError('后续退款顺序待核对')
    try:
        from .points_followup_termination import termination_and_revision_locked
        posting, verified = termination_and_revision_locked(followups[0])
        if verified is None:
            raise ValidationError('后续退款资金版本尚未核验完成')
        first = next(row for row in postings if row.pk != posting.pk)
        if first.points_refund_id != posting.proposal.points_terms.prior_refund_id:
            raise ValidationError('后续退款未关联本单首退')
        revision = posting.followup_funding_revision
        from .points_followup_addon_version import EffectiveRevision, later_runs
        later = later_runs(order, revision)
        # 整单分配会沿共享到账回查本次释放。版本已完整核验，仍逐笔核对释放行及其他订单。
        from .points_followup_context import checking
        with checking(posting.pk):
            allocations = verified_order_allocations_locked(order, _main_refund_usage=followup_eligible(order))
        original_ids = {item[0] for item in revision.allocations}
        extra = sum(allocation.amount for allocation in allocations if allocation.pk not in original_ids)
        from .points_refunded_settlement import net_funding_rows
        uses = net_funding_rows(allocations)
        net = sum(amount for _, amount in uses)
        if later:
            revision = EffectiveRevision(revision, later[-1].points_followup_snapshot)
            required = revision.required_units
            if net > required:
                raise ValidationError('后续加购后的多余补资尚未释放')
        else:
            required = verified.required_units
            if net != verified.allocated_units - verified.release_units + extra or net > required:
                raise ValidationError('后续退款补资余额与实际流水不一致')
        remaining = required - net
        funding = VerifiedOrderFunding(required, net, remaining, remaining == 0)
        return FollowupFunding(funding, first, posting, revision, uses)
    except (ValidationError, SettlementError, AttributeError) as exc:
        raise PointsFundingPlanError('后续退款补资凭证待核对') from exc
