"""Return surplus receipt allocations caused by a later service transfer."""

from rest_framework.exceptions import ValidationError
from stores.context import current_store
from stores.db import transaction

from .models import OrderAddonFundingReleaseRun, OrderPointsFundingAllocation
from .points_funding_allocation import plan_release


def verify_run(run):
    from .ordinary_post_refund_transfer import verify_locked
    if not transaction.get_connection().in_atomic_block or current_store() is None or not run.ordinary_transfer_revision_id:
        raise ValidationError('转单补资释放须在门店事务内核对')
    revision = verify_locked(run.ordinary_transfer_revision)
    facts = {'ordinary_post_refund_transfer_version': 1, 'revision_id': revision.pk,
             'transfer_id': revision.transfer_id, 'funding': revision.snapshot['funding']}
    if (run.ordinary_refund_snapshot != facts
            or run.ordinary_refund_hash != run.ordinary_digest(run.ordinary_transfer_revision_id, facts)
            or run.required_amount != facts['funding']['required_units']
            or run.allocated_before != facts['funding']['allocated_units']):
        raise ValidationError('退款后转单补资释放快照异常')
    ids = [row[0] for row in run.allocation_snapshot]
    allocations = list(OrderPointsFundingAllocation.objects.filter(
        service_order_id=revision.order_id, created_at__lt=run.created_at).select_related('receipt').order_by('pk'))
    if [row.pk for row in allocations] != ids:
        raise ValidationError('转单前补资分配记录不一致')
    from stores.platform_pass_repayment import RepaymentError, _claimed_receipt
    from stores.platform_points_funding import _verified_receipt
    from .points_funding_evidence import InvalidAllocationKey, legacy_allocation_records
    for allocation in allocations:
        try:
            operation, _ = legacy_allocation_records(allocation, revision.order_id)
        except InvalidAllocationKey as exc:
            raise ValidationError('原补资编号异常') from exc
        if not operation:
            raise ValidationError('转单原补资平台记录异常')
        try:
            _claimed_receipt(operation.claim, current_store().slug, allocation.receipt)
            _verified_receipt(operation.claim, allocation.receipt)
        except RepaymentError as exc:
            raise ValidationError('转单原到账凭证异常') from exc
    return run


def record_locked(revision):
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('转单补资释放须在订单事务内处理')
    from .addon_funding_release import release_inputs, verify_run as verify_release, record_release_usage
    existing = OrderAddonFundingReleaseRun.objects.filter(ordinary_transfer_revision=revision).first()
    if existing:
        return verify_release(existing)
    from .points_funding_evidence import _verified_allocations_for_locked_order
    allocations = _verified_allocations_for_locked_order(revision.order)
    if not allocations:
        return None
    snapshot, normalized, before = release_inputs(allocations)
    funding = revision.snapshot['funding']
    if funding['allocated_units'] != before:
        raise ValidationError('转单补资分配已变化')
    amount = max(before - funding['required_units'], 0)
    parts = plan_release(allocations=normalized, amount=amount)
    run = OrderAddonFundingReleaseRun.objects.create(ordinary_transfer_revision=revision,
        required_amount=funding['required_units'], allocated_before=before, released_amount=amount,
        allocation_snapshot=snapshot)
    facts = {'ordinary_post_refund_transfer_version': 1, 'revision_id': revision.pk,
             'transfer_id': revision.transfer_id, 'funding': funding}
    run.record_ordinary_parts(run.ordinary_transfer_revision_id, facts, parts)
    verified = verify_release(run)
    record_release_usage(run, 'run__ordinary_transfer_revision')
    return verified
