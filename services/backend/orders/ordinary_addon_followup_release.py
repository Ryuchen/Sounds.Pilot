"""Rebalance allocated store funding alongside an ordinary add-on follow-up."""
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .models import NegotiationFollowupLink, OrderAddonFundingReleaseRun
from .points_funding_allocation import PointsFundingAllocationError, plan_release


def facts_locked(run):
    from .ordinary_addon_followup_posting import verify_posting_locked
    link = NegotiationFollowupLink.objects.select_for_update().filter(execution_id=run.negotiation_id).first()
    if not link:
        raise ValidationError('追加协商补资缺少退款凭证')
    link = verify_posting_locked(link)
    estimate = link.projected_ledger['estimate']
    if run.allocated_before != estimate['allocated_funding']:
        raise ValidationError('追加协商退款前的补资分配已变化')
    return {'followup_link_id': link.pk, 'execution_id': link.execution_id,
            'refund_id': link.execution.refund_id, 'prior_facts_hash': link.projected_ledger['prior_facts_hash'],
            'required_units': estimate['required_funding'], 'allocated_before': estimate['allocated_funding'],
            'release_units': estimate['funding_to_release']}


def record_locked(link):
    """The caller posts the refund and releases excess funds in one transaction."""
    from .ordinary_followup_capability import require_access, stage_enabled
    require_access()
    if (not transaction.get_connection().in_atomic_block
            or not stage_enabled('ORDINARY_ADDON_FOLLOWUP_RELEASE_INTERNAL_TESTING')):
        raise ValidationError('带加购的追加退款补资调整尚未开放')
    from .ordinary_addon_followup_posting import verify_posting_locked
    link = verify_posting_locked(link)
    if not link.execution.refund_id:
        estimate = link.projected_ledger['estimate']
        if estimate['funding_to_release']:
            raise ValidationError('零退款协商的补资余额不一致')
        return None
    existing = OrderAddonFundingReleaseRun.objects.filter(negotiation_id=link.execution_id).first()
    if existing:
        from .addon_funding_release import verify_run
        verified = verify_run(existing)
        from users.receipt_usage_sources import verify_allocations_locked
        receipt_ids = set(existing.releases.filter(allocation__receipt__usage_version__isnull=False)
                          .values_list('allocation__receipt_id', flat=True))
        for receipt_id in sorted(receipt_ids):
            verify_allocations_locked(receipt_id)
        return verified
    order = link.order
    from .points_funding_evidence import verified_order_allocations_locked
    from .addon_funding_release import release_inputs
    allocations = verified_order_allocations_locked(order)
    if not allocations:
        if link.projected_ledger['estimate']['allocated_funding']:
            raise ValidationError('追加退款补资分配缺失')
        return None
    snapshot, normalized, before = release_inputs(allocations)
    estimate = link.projected_ledger['estimate']
    if before != estimate['allocated_funding']:
        raise ValidationError('追加退款前的补资分配已变化')
    try:
        parts = plan_release(allocations=normalized, amount=estimate['funding_to_release'])
    except PointsFundingAllocationError as exc:
        raise ValidationError('追加退款补资释放计算异常') from exc
    run = OrderAddonFundingReleaseRun.objects.create(negotiation=link.execution,
        required_amount=estimate['required_funding'], allocated_before=before,
        released_amount=estimate['funding_to_release'], allocation_snapshot=snapshot)
    from .ordinary_refunded_addon_release import finish_negotiation_release
    return finish_negotiation_release(run, facts_locked(run), parts)
