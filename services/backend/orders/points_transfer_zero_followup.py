"""Evidence for terminating a transferred points service without a refund.

No refund or funding release is created here: the existing verified funding
version remains the source of the eventual settlement.
"""
from dataclasses import asdict

from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from .models import Order, OrderOriginalShareTransfer


def _addon_facts(order, prior, *, before=None):
    """Freeze verified actual add-on liabilities and their money events."""
    from .models import OrderAddonPayment
    from .addon_handover import current_responsibilities
    from .points_transfer_addon_events import later_runs
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent').order_by('pk'))
    if len(payments) != order.addon_intents.count():
        raise ValidationError('零退款终止前存在未完成的加购付款')
    result = []
    for payment in payments:
        pending = payment.handovers.filter(status='PENDING')
        if before is not None:
            pending = pending.filter(created_at__lt=before)
        if pending.exists():
            raise ValidationError('零退款终止前存在待确认的加购接替')
        handover, parts = current_responsibilities(payment, lock=True, before=before)
        refunds = payment.refund_records.order_by('created_at', 'pk')
        if before is not None:
            refunds = refunds.filter(created_at__lt=before)
        result.append({'payment_id': payment.pk, 'handover_id': handover.pk if handover else None,
            'refund_ids': list(refunds.values_list('pk', flat=True)),
            'parts': [{'segment_id': item['segment_id'], 'provider_id': item['provider_id'],
                       'basis': item['basis'], 'income': item['income']} for item in parts]})
    return {'payments': result, 'run_ids': [row.pk for row in later_runs(order, prior, before=before)]}


def _paid_facts_locked(order, plan, *, affected_account_id):
    """Prove existing credits before considering a zero-termination revision.

    This does not revise a manifest or authorize another payout. In particular,
    the caller must not use these facts as a substitute for a version linking
    the old manifest to the termination's completed-order plan.
    """
    from .models import OrderSegmentSettlementManifest, OrderSegmentPersonSettlement
    from .points_transfer_refund_evidence import _prior_settlement
    from .segment_settlement import _hash, _validate_records
    from .settlement import SettlementError

    manifest = OrderSegmentSettlementManifest.objects.select_for_update().filter(order=order).first()
    if not manifest or manifest.finalized_at or manifest.plan_hash != _hash(manifest.plan):
        raise ValidationError('已结算人员的结算清单缺失或已完成')
    snapshot = _prior_settlement(order)
    rows = list(OrderSegmentPersonSettlement.objects.select_for_update().filter(manifest=manifest).order_by('pk'))
    if (not snapshot or not rows or any(row.account_id == affected_account_id for row in rows)
            or {row.account_id for row in rows} != {item['account_id'] for item in snapshot['people']}):
        raise ValidationError('零退款受影响人员或已结算人员范围待核对')
    try:
        records = _validate_records(order, manifest, plan, snapshot_ids=[row.pk for row in rows],
            paid_addon_snapshot=snapshot if manifest.plan.get('points_funding', {}).get('addons') else None,
            paid_addon_cutoff=timezone.now())
    except SettlementError as exc:
        raise ValidationError('已结算人员的报单、收益或加购流水待核对') from exc
    expected_people = {row.account_id: row for row in plan.persons}
    saved_people = {row['account_id']: row for row in manifest.plan.get('people', [])}
    if (set(records) != {row.account_id for row in rows} or any(
            row.account_id not in expected_people or row.account_id not in saved_people
            or saved_people[row.account_id].get('income') != row.amount
            or saved_people[row.account_id].get('segment_ids') != row.segment_ids for row in rows)):
        raise ValidationError('已结算人员的实际份额与原结算计划不一致')
    return snapshot


def applies(order):
    from .points_service_payment import needs_integrated_processing
    return bool(needs_integrated_processing(order) and order.refund_records.count() == 1
                and OrderOriginalShareTransfer.objects.filter(
                    previous_segment__attribution__order=order).exists())


def verify_event_current_read(record, *, before):
    """Verify the zero event without taking locks in a receipt-local read."""
    from .points_zero_followup import verify_termination
    if (not record.terminated_at or record.terminated_at >= before
            or not isinstance(record.funding_snapshot, dict) or record.funding_snapshot.get('kind') != 'TRANSFER_ZERO_V1'):
        raise ValidationError('零退款终止的历史事实不一致')
    verify_termination(record, lock_decisions=False)
    return record.pk


def verify_addons_at_termination_locked(record):
    """Rebuild liabilities at the actual zero-termination evidence boundary.

    Later refund events are excluded. This is a historical check only; it does
    not authorize a later refund or replace its funding release verification.
    """
    snapshot = record.funding_snapshot
    if (not transaction.get_connection().in_atomic_block or not record.created_at
            or not isinstance(snapshot, dict) or snapshot.get('kind') != 'TRANSFER_ZERO_V1'
            or record.prior_posting.points_refund.redemption.order_id != record.order_id):
        raise ValidationError('零退款终止的加购历史凭证缺失')
    if _addon_facts(record.order, record.prior_posting, before=record.created_at) != snapshot.get('addons'):
        raise ValidationError('零退款终止时的加购履约或资金历史不一致')
    return snapshot['addons']


def verify_funding_at_termination_locked(record):
    """Prove the funding version immediately preceding the termination."""
    from .models import PointsPostRefundTransferRevision
    from .points_transfer_addon_events import later_runs
    from .points_post_refund_transfer import verify_locked as verify_transfer
    from .points_transfer_refund_release import verify_release_locked
    if not transaction.get_connection().in_atomic_block or not record.created_at:
        raise ValidationError('零退款历史资金核验须在订单事务内进行')
    addons = verify_addons_at_termination_locked(record)
    prior = record.prior_posting
    versions = list(PointsPostRefundTransferRevision.objects.filter(order_id=record.order_id,
        created_at__lt=record.created_at).order_by('created_at', 'pk'))
    runs = later_runs(record.order, prior, before=record.created_at)
    for version in versions:
        verify_transfer(version)
    events = [(version.created_at, version.snapshot.get('funding')) for version in versions]
    events.extend((run.created_at, run.refunded_main_snapshot.get('funding')) for run in runs)
    if any(not at or not isinstance(funding, dict) for at, funding in events):
        raise ValidationError('零退款之前的资金事件缺失')
    if len({at for at, _ in events}) != len(events):
        raise ValidationError('零退款之前的资金版本时序无法区分')
    if events:
        funding = max(events, key=lambda item: item[0])[1]
    else:
        evidence = getattr(prior, 'funding_release_evidence', None)
        if not evidence:
            raise ValidationError('首次退款的资金释放凭证缺失')
        funding = asdict(verify_release_locked(evidence))
    if funding != record.funding_snapshot.get('funding'):
        raise ValidationError('零退款终止时的真实资金版本不一致')
    allocated = _allocated_at_termination_locked(record)
    if allocated != record.funding_snapshot.get('allocated_units'):
        raise ValidationError('零退款终止时的到账分配或释放记录不一致')
    return {'funding': funding, 'addons': addons, 'allocated_units': allocated}


def _allocated_at_termination_locked(record):
    """Read actual reservations less verified releases before the zero event."""
    from .models import OrderAddonFundingReleaseRun
    from .points_funding_evidence import allocation_balances, verified_order_allocations_locked
    from .addon_funding_release import verify_run
    from .points_transfer_refund_evidence import verify_transfer_revisions_after_refund_locked
    boundary, order = record.created_at, record.order
    allocations = verified_order_allocations_locked(order)
    verify_transfer_revisions_after_refund_locked(order.pk, record.prior_posting.participants,
        refund_id=record.prior_posting.points_refund.refund_id)
    runs = OrderAddonFundingReleaseRun.objects.filter(
        releases__allocation__in=allocations, created_at__lt=boundary).distinct().order_by('pk')
    for run in runs:
        verify_run(run)
    if any(item.created_at == boundary for item in allocations):
        raise ValidationError('到账分配与零退款终止时序无法区分')
    earlier = [item for item in allocations if item.created_at < boundary]
    total = 0
    for _, amount, released in allocation_balances(earlier, before=boundary, reject_simultaneous=True):
        if released > amount:
            raise ValidationError('零退款前释放金额超过真实到账分配')
        total += amount - released
    return total


def prepare_locked(order, case):
    """Freeze the current financial version and exactly one active seat."""
    from .points_transfer_refund_access import permits
    from .points_transfer_refund_continuation import verify_locked
    from .points_transfer_refunded_plan import build_refunded_plan
    from .points_funding_evidence import verify_order_funding
    from .settlement import SettlementError

    if (not transaction.get_connection().in_atomic_block or not permits(order, phase='refund')
            or not applies(order) or order.status != Order.Status.IN_SERVICE
            or order.settled_at or order.consumption_confirmed_at
            or case.order_id != order.pk or case.status != 'OPEN'
            or case.account_id != order.customer_account_id or not case.created_at):
        raise ValidationError('转单零退款终止的订单或资金范围待核对')
    prior = verify_locked(order)
    if not prior.termination_in_service or prior.completed_by_negotiation or not prior.termination_processed_at:
        raise ValidationError('首次退款后的继续履约凭证待核对')
    if not prior.termination_processed_at <= case.created_at <= timezone.now():
        raise ValidationError('售后时间与首次退款顺序不一致')
    from .points_zero_followup import remaining_seat_locked, retained_term
    from .points_funding_plan import PointsFundingPlanError
    assignment, segment = remaining_seat_locked(order, case)
    try:
        plan, funding = build_refunded_plan(order, allow_in_service=True)
        allocation = verify_order_funding(order.pk, allow_finalized=True)
        addons = _addon_facts(order, prior)
    except (SettlementError, PointsFundingPlanError, ValidationError) as exc:
        raise ValidationError('转单零退款的资金及分段收益待核对') from exc
    person = next((row for row in plan.persons if row.account_id == assignment.provider_account_id), None)
    if (not person or segment.pk not in person.segment_ids or not allocation.fully_funded
            or allocation.required != funding.required_units):
        raise ValidationError('继续履约的收益或资金版本不一致')
    from .models import OrderSegmentSettlementManifest
    paid_snapshot = None
    if (order.providers.filter(settled_at__isnull=False).exists()
            or OrderSegmentSettlementManifest.objects.filter(order=order).exists()):
        paid_snapshot = _paid_facts_locked(order, plan, affected_account_id=assignment.provider_account_id)
    snapshot = {'kind': 'TRANSFER_ZERO_V1', 'prior_posting_id': prior.pk,
                'assignment_id': assignment.pk, 'segment_id': segment.pk,
                'funding': asdict(funding), 'allocated_units': allocation.allocated,
                'income_units': person.income, 'payment_status': order.payment_status, 'addons': addons}
    if paid_snapshot:
        snapshot['paid_snapshot'] = paid_snapshot
    return prior, assignment, segment, snapshot, retained_term(assignment, person.income)


def verify_record_locked(record, *, pending=False):
    from .points_zero_followup import retained_term, verify_termination
    from .points_transfer_refund_continuation import verify_locked
    from .points_transfer_refunded_funding import plan_refunded_transfer
    from .points_funding_evidence import verify_order_funding

    verify_termination(record, pending=pending)
    order, proposal, snapshot = record.order, record.proposal, record.funding_snapshot
    if (snapshot.get('kind') != 'TRANSFER_ZERO_V1' or not applies(order)
            or snapshot.get('payment_status') != order.payment_status):
        raise ValidationError('转单零退款终止凭证不一致')
    if verify_locked(order).pk != record.prior_posting_id:
        raise ValidationError('首次退款凭证已变化')
    from .models import OrderAddonRefund
    later_refunds = bool(record.terminated_at and OrderAddonRefund.objects.filter(
        order=order, created_at__gt=record.terminated_at).exists())
    from .points_funding_plan import PointsFundingPlanError
    try:
        if later_refunds:
            verify_funding_at_termination_locked(record)
        else:
            funding = plan_refunded_transfer(order.pk, allow_finalized=True)
            allocation = verify_order_funding(order.pk, allow_finalized=True)
            if (asdict(funding) != snapshot.get('funding') or allocation.allocated != snapshot.get('allocated_units')
                    or _addon_facts(order, record.prior_posting) != snapshot.get('addons')):
                raise ValidationError('转单零退款资金或加购版本不一致')
    except PointsFundingPlanError as exc:
        raise ValidationError('转单零退款的资金或结算凭证待核对') from exc
    if proposal.provider_terms != [retained_term(record.assignment, snapshot.get('income_units'))]:
        raise ValidationError('转单零退款资金或收益版本不一致')
    return record
