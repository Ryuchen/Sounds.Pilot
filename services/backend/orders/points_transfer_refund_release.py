"""Isolated first-refund releases after previously funded service transfers.

Callers must hold the order and all relevant receipt locks. This does not
close the aftersale or release provider earnings.
"""
from dataclasses import asdict

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .points_receipt_usage import verified_shares
from .models import OrderPointsFundingAllocation, OrderPointsFundingReleaseEvidence
from .points_funding_allocation import PointsFundingAllocationError, plan_release
from .points_funding_release import first_allocations_locked, first_release_hash_matches, record_first_release_locked
from .points_negotiation_preview import posted_funding
from .points_transfer_refund_evidence import reconstruct_funding_locked, verify_transfer_revisions_after_refund_locked


def _guard():
    from .points_transfer_refund_access import permits, require_refund_or_isolated
    require_refund_or_isolated()
    if (not transaction.get_connection().in_atomic_block
            or (not permits(phase='refund') and (not getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RELEASE_TESTING', False)
                or not getattr(settings, 'SERVICE_POINTS_FUNDING_RELEASE_TESTING', False)))):
        raise ValidationError('转单退款补资释放尚未开放')


def _compute(posting, items):
    order, proof = posting.proposal.case.order, posting.points_refund
    evidence = posting.participants
    facts = evidence['facts']
    latest = facts['transfers'][-1]['id']
    original = reconstruct_funding_locked(order.pk, evidence, refund_id=proof.refund_id,
                                           through_transfer_id=latest, boundary=posting.created_at).funding
    return _compute_from_original(posting, items, original)


def _compute_from_original(posting, items, original):
    """Calculate from previously verified transfer funding facts."""
    return original, posted_funding(posting.proposal.case.order, original, [posting], verified_shares(posting),
                                    allocated=sum(item[1] - item[3] for item in items))


def _add_addon_history(posting, main):
    """Rebuild paid add-ons at the confirmed refund boundary."""
    from collections import defaultdict
    from django.core.exceptions import ValidationError as DjangoValidationError
    from .models import OrderAddonPayment
    order = posting.proposal.case.order
    payments = OrderAddonPayment.objects.filter(intent__order=order)
    if payments.filter(buyer_transaction__created_at=posting.created_at).exists():
        raise ValidationError('加购付款与主单退款时序无法区分')
    paid_count = payments.filter(buyer_transaction__created_at__lt=posting.created_at).count()
    if not paid_count:
        return main, None
    if paid_count > 1:
        # Verify every earlier refund even when no receipt was allocated (or
        # the net release is zero), before using its earnings and cash facts.
        from .models import OrderAddonRefund
        from .points_addon_receipt_usage import facts as addon_refund_facts
        witness = OrderPointsFundingAllocation.objects.filter(redemption__order=order).order_by('pk')\
            .values_list('receipt_id', flat=True).first()
        refunds = list(OrderAddonRefund.objects.filter(order=order, created_at__lt=posting.created_at)
                       .select_related('payment', 'proposal', 'order').order_by('created_at', 'pk'))
        if len({item.created_at for item in refunds}) != len(refunds):
            raise ValidationError('此前加购退款事件顺序无法区分')
        from .points_returned_addon_refund import before_first_main_refund, verify_funding
        try:
            returned = before_first_main_refund(order) if refunds else None
            if returned:
                verify_funding(order, returned, receipt_id=witness)
            else:
                for item in refunds:
                    addon_refund_facts(item, read_receipt_id=witness, _event_history=False)
        except (DjangoValidationError, ValidationError) as exc:
            raise ValidationError('此前加购退款资金凭证待核对') from exc
    from .addon_funding_history import combined_at
    from .refunded_addon_funding import combine_refunded_history
    from .points_funding_plan import PointsFundingPlanError
    facts = posting.participants['facts']
    history = reconstruct_funding_locked(order.pk, posting.participants,
        refund_id=posting.points_refund.refund_id, through_transfer_id=facts['transfers'][-1]['id'])
    retained = defaultdict(int)
    segment_income = {line[0]: line[4] for line in history.segment_shares}
    segments = {item['id']: item for item in facts['segments']}
    selected = set(posting.proposal.affected_segment_ids or [])
    for line in history.segment_shares:
        retained[line[1]] += line[4]
    for share in verified_shares(posting):
        retained[share.account_id] -= share.pending_deduction
        chosen = [line[0] for line in history.segment_shares if line[1] == share.account_id
                  and segments[line[0]]['started_at'] and (not selected or line[0] in selected)]
        if share.pending_deduction and len(chosen) != 1:
            raise ValidationError('主单退款扣减须明确唯一履约段')
        if share.pending_deduction:
            segment_income[chosen[0]] -= share.pending_deduction
    if any(amount < 0 for amount in retained.values()):
        raise ValidationError('退款后的逐人收益异常')
    try:
        snapshot = combined_at(order, main, posting.created_at, segment_shares=[
            (line[0], line[1], line[2], line[3], segment_income[line[0]]) for line in history.segment_shares])
        return combine_refunded_history(main, snapshot, main_retained_by_account=retained), snapshot['addon_history']
    except PointsFundingPlanError as exc:
        raise ValidationError('转单退款加购历史资金异常') from exc


def _usage_scope_locked(evidence, *, verify_ledger):
    from .points_transfer_refund_access import permits
    if not (permits(evidence.posting.proposal.case.order, phase='refund')
            or getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False)):
        return
    from types import SimpleNamespace
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_sources import _require_current_unlocked_reads
    from django.core.exceptions import ValidationError as DjangoValidationError
    items = evidence.allocations
    if not isinstance(items, list) or any(not isinstance(i, list) or len(i) != 4 for i in items):
        raise ValidationError('转单退款到账快照异常')
    ids, receipt_ids = {i[0] for i in items}, {i[2] for i in items}
    receipts = list(PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=receipt_ids).order_by('pk'))
    if len(receipts) != len(receipt_ids):
        raise ValidationError('转单退款到账凭证缺失')
    ledger_receipts = [receipt for receipt in receipts if receipt.usage_version is not None]
    if not ledger_receipts:
        return
    allocation = OrderPointsFundingAllocation.objects.filter(pk__in=ids, receipt=ledger_receipts[0]).first()
    if not allocation:
        raise ValidationError('转单退款原分配不存在')
    try:
        _require_current_unlocked_reads()
        from .points_transfer_refund_receipt_usage import facts
        facts(SimpleNamespace(posting=evidence.posting, allocation=allocation, pk=0, amount=0))
        if verify_ledger:
            from users.receipt_usage_guard import isolated_allocation_state_locked
            for receipt in ledger_receipts:
                isolated_allocation_state_locked(receipt)
    except DjangoValidationError as exc:
        raise ValidationError('转单退款到账用途凭证异常') from exc


def verify_release_locked(evidence, *, _skip_usage=False):
    """Verify the actual refund, historic transfer releases and release rows."""
    _guard()
    from .points_transfer_refund_access import permits
    if permits(phase='refund') or getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False):
        from .models import Order
        from .financial_lock import lock_order_money
        from .points_receipt_usage import prelock_transfer_refund_receipts
        order_id = OrderPointsFundingReleaseEvidence.objects.filter(pk=evidence.pk).values_list(
            'posting__proposal__case__order_id', flat=True).first()
        order = Order.objects.select_for_update().get(pk=order_id)
        from .points_transfer_refund_access import permits
        if permits(phase='refund') and not permits(order, phase='refund'):
            raise ValidationError('转单释放上下文不属于当前订单')
        lock_order_money()
        prelock_transfer_refund_receipts(order)
    from .points_negotiation_execution import verify_posting_locked
    evidence = OrderPointsFundingReleaseEvidence.objects.select_for_update().select_related(
        'posting__proposal__case__order', 'posting__points_refund__redemption').get(pk=evidence.pk)
    posting = verify_posting_locked(evidence.posting)
    order, refund = posting.proposal.case.order, posting.points_refund.refund
    prior = verify_transfer_revisions_after_refund_locked(order.pk, posting.participants, refund_id=refund.pk)
    actual = _verify_release_from_verified_facts(evidence, posting, prior, None)
    if not _skip_usage:
        _usage_scope_locked(evidence, verify_ledger=True)
    return actual


def _verify_release_from_verified_facts(evidence, posting, prior, original):
    """Validate release rows after the caller verifies posting and history."""
    order, refund = posting.proposal.case.order, posting.points_refund.refund
    terms = getattr(posting.proposal, 'points_terms', None)
    if (not isinstance(posting.participants, dict) or not terms or terms.prior_refund_id
            or evidence.original_settlement_id is not None
            or evidence.created_at < refund.created_at):
        raise ValidationError('转单退款补资释放凭证类型异常')
    items = evidence.allocations
    if (not isinstance(items, list) or any(not isinstance(item, list) or len(item) != 4
            or any(type(value) is not int for value in item)
            or item[0] <= 0 or item[1] <= 0 or item[2] <= 0 or not 0 <= item[3] <= item[1] for item in items)
            or len({item[0] for item in items}) != len(items) or items != sorted(items, key=lambda item: item[0])
            or not first_release_hash_matches(evidence, posting)):
        raise ValidationError('转单退款补资释放快照异常')
    owner = Q(redemption__order=order) | Q(service_order=order)
    allocations = list(OrderPointsFundingAllocation.objects.select_for_update().filter(
        owner, created_at__lte=refund.created_at).order_by('pk'))
    from .points_funding_release import _prior_addon_releases
    prior_addon = _prior_addon_releases(allocations, posting.created_at)
    if prior_addon != evidence.prior_addon_release_snapshot:
        raise ValidationError('转单退款前加购释放凭证异常')
    prior = dict(prior)
    for _, allocation_id, _, amount in prior_addon:
        prior[allocation_id] = prior.get(allocation_id, 0) + amount
    if [[row.pk, row.amount, row.receipt_id, prior.get(row.pk, 0)] for row in allocations] != items:
        raise ValidationError('转单退款补资原分配或历史释放异常')
    if original is None:
        original, _ = _compute(posting, items)
    _, actual = _compute_from_original(posting, items, original)
    actual, addon_snapshot = _add_addon_history(posting, actual)
    if addon_snapshot != evidence.addon_funding_snapshot:
        raise ValidationError('转单退款加购资金快照异常')
    try:
        expected = plan_release(allocations=[(item[0], item[1], item[3]) for item in items], amount=actual.release_units)
    except PointsFundingAllocationError as exc:
        raise ValidationError('转单退款补资释放金额异常') from exc
    rows = list(posting.funding_releases.order_by('-allocation_id'))
    if (original.provider_income_units != evidence.original_provider_income
            or actual.release_units != evidence.expected_release
            or [(row.allocation_id, row.amount) for row in rows] != [(part.allocation_id, part.amount) for part in expected]
            or any(row.created_at < evidence.created_at for row in rows)):
        raise ValidationError('转单退款补资释放与实际承担不一致')
    return actual


def _verify_release_facts_locked(evidence):
    """Check the first release without authorizing a later settlement state."""
    _guard()
    from .points_transfer_refund_access import permits
    if not (permits(phase='refund') or permits(phase='settlement')
            or getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_RELEASE_FACTS_TESTING', False)):
        raise ValidationError('转单追加退款的历史补资核对尚未开放')
    from .points_negotiation_execution import _verify_transfer_posting_facts_locked
    from .points_transfer_refund_evidence import _verify_revisions_from_verified_facts
    evidence = OrderPointsFundingReleaseEvidence.objects.select_for_update().select_related(
        'posting__proposal__case__order', 'posting__points_refund__redemption').get(pk=evidence.pk)
    posting, facts, history = _verify_transfer_posting_facts_locked(evidence.posting)
    prior = _verify_revisions_from_verified_facts(posting.proposal.case.order_id, facts,
                                                   refund_id=posting.points_refund.refund_id)
    return _verify_release_from_verified_facts(evidence, posting, prior, history.funding)


def record_release_locked(posting, calculation):
    """Persist first-refund releases after actual wallet/deposit deductions."""
    _guard()
    from .points_negotiation_execution import verify_posting_locked
    posting = verify_posting_locked(posting)
    existing = OrderPointsFundingReleaseEvidence.objects.filter(posting=posting).first()
    if existing:
        return verify_release_locked(existing)
    order = posting.proposal.case.order
    allocations = first_allocations_locked(order, '订单已有退款补资释放记录，须先核对')
    prior = verify_transfer_revisions_after_refund_locked(order.pk, posting.participants,
                                                          refund_id=posting.points_refund.refund_id)
    from .points_funding_release import _prior_addon_releases
    prior_addon = _prior_addon_releases(allocations, posting.created_at)
    prior = dict(prior)
    for _, allocation_id, _, amount in prior_addon:
        prior[allocation_id] = prior.get(allocation_id, 0) + amount
    items = [[row.pk, row.amount, row.receipt_id, prior.get(row.pk, 0)] for row in allocations]
    original, actual = _compute(posting, items)
    actual, addon_snapshot = _add_addon_history(posting, actual)
    if asdict(actual) != calculation['conditional_funding_if_recovered']:
        raise ValidationError('实际退款承担与补资测算不一致')
    evidence = record_first_release_locked(posting, items, prior, income=original.provider_income_units,
        settlement_id=None, release_units=actual.release_units, addon_snapshot=addon_snapshot,
        prior_addon=prior_addon, invalid_amount='转单退款补资释放金额异常')
    from .points_transfer_refund_access import permits
    if permits(order, phase='refund') or getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False):
        from users.receipt_usage_sources import record_transfer_refund_release_locked, record_release_usage_locked
        record_release_usage_locked(posting.funding_releases, record_transfer_refund_release_locked,
            versioned_only=True)
    verified = verify_release_locked(evidence, _skip_usage=True)
    _usage_scope_locked(evidence, verify_ledger=False)
    return verified
