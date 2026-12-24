"""Atomic release of excess store funding after an ordinary main refund."""
from dataclasses import asdict

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from stores.db import transaction
from .ordinary_addon_production import eligible as _ordinary_addon_eligible
from .models import OrderAddonFundingReleaseRun, OrderPointsFundingAllocation
from .points_checkout import require_order_funding_access, ordinary_refund_production_order
from .points_funding_allocation import PointsFundingAllocationError, plan_release
from .points_funding_plan import PointsFundingPlanError


def _facts(run, allocated):
    from .ordinary_refunded_addon_funding import plan_locked
    result = plan_locked(run.negotiation.refund.order_id, _allocated_at_boundary=allocated, _boundary=run.created_at)
    return {'execution_id': run.negotiation_id, 'refund_id': run.negotiation.refund_id,
            'combined': asdict(result.combined), 'addon_history': list(result.addon_history)}


def _digest(run, facts):
    return run.ordinary_digest(run.negotiation_id, facts)


def finish_negotiation_release(run, facts, parts):
    from .addon_funding_release import verify_run, record_release_usage
    run.record_ordinary_parts(run.negotiation_id, facts, parts)
    verified = verify_run(run)
    record_release_usage(run, 'allocation__service_order', 'run__negotiation__refund')
    return verified


def verify_ordinary_run(run):
    """Verify the original platform allocations without re-entering receipt totals."""
    if not _ordinary_addon_eligible(run.negotiation.refund.order, allow_open=True):
        require_order_funding_access(run.negotiation.refund.order)
    if not transaction.get_connection().in_atomic_block or current_store() is None or not run.negotiation_id:
        raise ValidationError('普通退款补资释放须在门店事务内核对')
    snapshot = run.allocation_snapshot
    ids = [row[0] for row in snapshot]
    order_id = run.negotiation.refund.order_id
    original = list(OrderPointsFundingAllocation.objects.filter(service_order_id=order_id,
        created_at__lte=run.created_at).select_related('receipt').order_by('pk'))
    if (any(row.created_at == run.created_at for row in original)
            or [row.pk for row in original] != ids):
        raise ValidationError('普通退款前的补资分配记录不一致')
    from stores.platform_pass_repayment import RepaymentError, _claimed_receipt
    from stores.platform_points_funding import _verified_receipt
    from .points_funding_evidence import InvalidAllocationKey, legacy_allocation_records
    for allocation in original:
        try:
            operation, _ = legacy_allocation_records(allocation, order_id)
        except InvalidAllocationKey as exc:
            raise ValidationError('普通退款原补资编号异常') from exc
        if not operation:
            raise ValidationError('普通退款原补资平台记录异常')
        try:
            _claimed_receipt(operation.claim, current_store().slug, allocation.receipt)
            _verified_receipt(operation.claim, allocation.receipt)
        except RepaymentError as exc:
            raise ValidationError('普通退款原到账凭证异常') from exc
    saved = run.ordinary_refund_snapshot if isinstance(run.ordinary_refund_snapshot, dict) else {}
    followup = saved.get('ordinary_transfer_followup_version') == 1
    if followup or saved.get('ordinary_transfer_refund_version') == 1:
        from .ordinary_transfer_refund_release import facts_locked
        facts = facts_locked(run, followup=followup)
        required = facts['funding']['required_units']
    elif 'followup_link_id' in saved:
        from .ordinary_addon_followup_release import facts_locked
        facts = facts_locked(run)
        required = facts['required_units']
    else:
        try:
            facts = _facts(run, run.allocated_before)
        except PointsFundingPlanError as exc:
            raise ValidationError('普通退款后的整单资金凭证异常') from exc
        required = facts['combined']['required_units']
    if (run.ordinary_refund_snapshot != facts or run.ordinary_refund_hash != _digest(run, facts)
            or required != run.required_amount):
        raise ValidationError('普通退款补资释放快照异常')
    return run


def record_combined_release(order, allocations, *, negotiation=None, refund=None, handover=None):
    """本单已锁定。释放按已确认份额计算，结算时仍须另验加购完工。"""
    from .addon_funding_release import release_inputs
    from .ordinary_refunded_addon_funding import plan_locked

    snapshot, normalized, before = release_inputs(allocations)
    if refund:
        from .ordinary_addon_after_main_release import _facts as rebuild
        label, prefix = '加购退款', '加购退款后的补资'
    elif handover:
        from .zero_addon_handover_release import _facts as rebuild
        label, prefix = '加购交接', '加购交接补资'
    else:
        rebuild = _facts
        label, prefix = '普通退款', '普通退款补资'
    try:
        from .ordinary_refunded_addon_paid_revision import posting_refund_active
        plan = plan_locked(order.pk, _allow_unconfirmed_addons=True,
                           _allow_settled=bool(refund and posting_refund_active(refund)))
        if plan.allocated != before:
            raise ValidationError(f'{label}补资分配已变化')
        parts = plan_release(allocations=normalized, amount=plan.releasable)
    except (PointsFundingPlanError, PointsFundingAllocationError) as exc:
        raise ValidationError('普通退款补资释放计算异常' if negotiation else f'{prefix}计算待核对') from exc
    # 零释放仍要留下退款版本。交接只在有结余时产生释放记录。
    if handover and not plan.releasable:
        return None
    run = OrderAddonFundingReleaseRun.objects.create(negotiation=negotiation, refund=refund, handover=handover,
        required_amount=plan.required, allocated_before=before, released_amount=plan.releasable,
        allocation_snapshot=snapshot)
    try:
        facts = rebuild(run, before)
    except PointsFundingPlanError as exc:
        raise ValidationError('普通退款补资释放凭证异常' if negotiation else f'{prefix}依据待核对') from exc
    if facts['combined']['required_units'] != plan.required:
        raise ValidationError(f'{prefix}计算已变化')
    run.record_ordinary_parts((negotiation or refund or handover).pk, facts, parts)
    return run


def record_locked(order, execution):
    """Return excess allocations in the same transaction as the refund."""
    require_order_funding_access(order)
    if (not transaction.get_connection().in_atomic_block
            or not ((ordinary_refund_production_order(order) or _ordinary_addon_eligible(order)) or (
                getattr(settings, 'ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING', False)
                and getattr(settings, 'ORDINARY_REFUNDED_ADDON_RELEASE_INTERNAL_TESTING', False)))
            or execution.refund.order_id != order.pk):
        raise ValidationError('普通主单退款后的补资释放尚未开放')
    existing = OrderAddonFundingReleaseRun.objects.filter(negotiation=execution).first()
    if existing:
        from .addon_funding_release import verify_run
        verified = verify_run(existing)
        if getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True:
            from users.receipt_usage_sources import verify_allocations_locked
            from .ordinary_refund_receipt_evidence import verified_release
            ids = [item[0] for item in existing.allocation_snapshot]
            receipts = set(OrderPointsFundingAllocation.objects.filter(pk__in=ids)
                           .values_list('receipt_id', flat=True))
            if not receipts:
                raise ValidationError('普通退款补资到账凭证缺失')
            # Receipt locks are always acquired in the same order. Each
            # receipt's local event chain is verified under its own lock.
            for receipt_id in sorted(receipts):
                verify_allocations_locked(receipt_id)
                verified_release(existing, receipt_id)
        return verified
    from .points_funding_evidence import verified_order_allocations_locked
    allocations = verified_order_allocations_locked(order)
    if not allocations:
        return None
    run = record_combined_release(order, allocations, negotiation=execution)
    if getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True:
        from users.receipt_usage_sources import record_first_addon_release_locked, verify_allocations_locked
        receipts = {row.receipt_id for row in allocations}
        for release in run.releases.select_related('allocation', 'run__negotiation__refund').order_by('allocation__receipt_id', 'pk'):
            record_first_addon_release_locked(release)
        from .ordinary_refund_receipt_evidence import verified_release
        for receipt_id in sorted(receipts):
            verify_allocations_locked(receipt_id)
            verified_release(run, receipt_id)
    from .addon_funding_release import verify_run
    return verify_run(run)
