"""普通转单的首次与追加退款共用补资释放和到账核验。"""
from dataclasses import asdict

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from .models import (OrderAddonFundingReleaseRun, OrderAddonPayment, OrdinaryTransferFollowupRound,
                     OrdinaryPostRefundTransferRevision, OrderTransferNegotiationEvidence)
from .points_funding_allocation import PointsFundingAllocationError, plan_release
from .points_funding_plan import PointsFundingPlanError


def _first_plan(order, allocated, boundary=None):
    if OrderAddonPayment.objects.filter(intent__order=order).exists():
        from .ordinary_transfer_addon_funding import plan_locked
        result = plan_locked(order.pk, allow_finalized=boundary is not None, allocated_override=allocated,
                             boundary=boundary, allow_unconfirmed_addons=True)
        return result.combined, list(result.addon_history)
    from .ordinary_transfer_refund_funding import plan_locked
    return plan_locked(order.pk, allow_finalized=boundary is not None, _allocated_override=allocated), None


def facts_locked(run, *, followup):
    facts = {'execution_id': run.negotiation_id, 'refund_id': run.negotiation.refund_id}
    if followup:
        from .ordinary_transfer_followup_funding import plan_locked
        row = OrdinaryTransferFollowupRound.objects.select_for_update().get(execution=run.negotiation)
        plan, history = plan_locked(row.pk, allocated=run.allocated_before, boundary=run.created_at)
        facts.update(ordinary_transfer_followup_version=1, round_id=row.pk,
                     addon_history=history.get('addon_history', []))
    else:
        plan, addons = _first_plan(run.negotiation.refund.order, run.allocated_before, run.created_at)
        facts['ordinary_transfer_refund_version'] = 1
        if addons is not None:
            facts['addon_history'] = addons
    return dict(facts, funding=asdict(plan))


def _followup_source_allowed(order, row):
    revisions = OrdinaryPostRefundTransferRevision.objects.filter(order=order)
    zero = (row.previous.zero_order_id == order.pk and not row.previous.refund_id
            and revisions.filter(snapshot__zero_pretransfer_execution_id=row.previous_id).exists())
    if row.sequence == 1:
        if zero:
            return order.refund_records.count() == 1
        return bool(row.previous.refund_id) and order.refund_records.count() == 2
    prior = row.facts.get('prior_execution_ids') if isinstance(row.facts, dict) else None
    if not (row.sequence > 1 and isinstance(prior, list) and prior):
        return False
    if zero and order.refund_records.count() != 1:
        return False
    return (revisions.filter(snapshot__zero_pretransfer_execution_id=prior[0]).exists()
            or OrderTransferNegotiationEvidence.objects.filter(order=order, execution_id=prior[0]).exists()
            or revisions.filter(snapshot__positive_pretransfer_execution_id=prior[0]).exists())


def _check_shared_receipts(order, execution, allocations, parts, row):
    from .ordinary_transfer_event_scope import transfers_at
    release_ids = {part.allocation_id for part in parts}
    if not any(item.pk in release_ids and item.receipt.usage_version is not None for item in allocations):
        return
    stage = '追加' if row else '首次'
    try:
        transfers_at(order, execution.created_at)
    except DjangoValidationError as exc:
        raise ValidationError(f'{stage}转单退款的转单时序异常') from exc
    if ((row and not _followup_source_allowed(order, row))
            or any(item.receipt.usage_version is None for item in allocations)):
        raise ValidationError(f'{stage}转单退款的共享到账释放来源尚未接通')


def record_locked(order, execution, *, followup):
    from .addon_funding_release import release_inputs, verify_run
    from .ordinary_transfer_capability import permits
    from .points_funding_evidence import _verified_allocations_for_locked_order, verified_order_allocations_locked

    if followup:
        if not transaction.get_connection().in_atomic_block:
            raise ValidationError('追加退款补资释放须在订单事务内处理')
    elif not transaction.get_connection().in_atomic_block or not permits(order):
        raise ValidationError('转单退款补资释放尚未开放')
    existing = OrderAddonFundingReleaseRun.objects.filter(negotiation=execution).first()
    if existing:
        return verify_run(existing)
    allocations = _verified_allocations_for_locked_order(order) if followup else verified_order_allocations_locked(order)
    if not allocations:
        return None
    snapshot, normalized, before = release_inputs(allocations)
    row = None
    try:
        if followup:
            from .ordinary_transfer_followup_funding import plan_locked
            row = OrdinaryTransferFollowupRound.objects.select_for_update().get(execution=execution, order=order)
            plan, _ = plan_locked(row.pk, allocated=before)
        else:
            plan, _ = _first_plan(order, before)
        parts = plan_release(allocations=normalized, amount=plan.release_units)
        _check_shared_receipts(order, execution, allocations, parts, row)
    except (PointsFundingPlanError, PointsFundingAllocationError) as exc:
        raise ValidationError('追加退款补资释放待核对' if followup else '转单退款补资释放待核对') from exc
    run = OrderAddonFundingReleaseRun.objects.create(negotiation=execution, required_amount=plan.required_units,
        allocated_before=before, released_amount=plan.release_units, allocation_snapshot=snapshot)
    from .ordinary_refunded_addon_release import finish_negotiation_release
    return finish_negotiation_release(run, facts_locked(run, followup=followup), parts)
