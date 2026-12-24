"""Verify funding and manage settlement versions for two transferred refunds."""
from contextlib import nullcontext

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .models import OrderPointsTransferFollowupFundingRevision
from .points_checkout import require_isolated_checkout
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError


def prepare_locked(order_id, *, now=None, allow_recorded=False, allow_finalized=False, allow_pending=False):
    from .points_transfer_refund_access import permits
    from .points_transfer_followup_settlement_plan import build_locked
    from .points_funding_evidence import VerifiedOrderFundingWithAllocations, verify_order_funding
    from .segment_settlement import _terms, refunded_points_terms
    preflight = (permits(phase='refund') or permits(phase='settlement')
                 or getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_PREFLIGHT_TESTING', False))
    if not preflight and not (allow_pending and allow_recorded):
        raise SettlementError('转单追加退款结算尚未开放')
    try:
        checked = build_locked(order_id, now=now, allow_recorded=allow_recorded, allow_finalized=allow_finalized)
        order, revision = checked.order, checked.revision
        plan, funding = checked.plan, checked.funding
        verified = verify_order_funding(order_id, allow_finalized=allow_finalized,
                                        allow_followup_recorded=allow_recorded, include_net_allocations=True)
        if not verified.fully_funded and allow_pending:
            return plan, None, None
        if not preflight:
            raise SettlementError('转单追加退款结算尚未开放')
        first, second = revision.first_posting, revision.posting
        if (not isinstance(verified, VerifiedOrderFundingWithAllocations)
                or verified.followup_net != (revision.pk, funding.net_coin_units, funding.net_principal_units)):
            raise SettlementError('追加退款的补资或结算凭证待核对')
    except (ValidationError, PointsFundingPlanError, OrderPointsTransferFollowupFundingRevision.DoesNotExist,
            OrderPointsTransferFollowupFundingRevision.MultipleObjectsReturned) as exc:
        raise SettlementError('追加退款的补资或结算凭证待核对') from exc
    if not verified.fully_funded:
        raise SettlementError('门店补资尚未足额，暂不能结算')
    addon_history, addon_boundary = checked.addon_history, checked.addon_boundary
    addons = {}
    if addon_history:
        from .points_transfer_paid_addons import settlement_addons_locked, unchanged
        addons = settlement_addons_locked(order, plan, addon_history, [first, second], boundary=addon_boundary)
        addons['addon_history'] = addon_history
        try:
            unchanged(revision.prior_manifest, addons['addons'])
        except ValidationError as exc:
            raise SettlementError('追加退款改变了已结算人的加购收益') from exc
    items = [{'id': pk, 'receipt_id': receipt, 'amount': amount} for pk, receipt, amount in verified.net_allocations]
    error = '追加退款后的补资与收益不守恒'
    if verified.required != funding.required_units or verified.allocated != funding.required_units:
        raise SettlementError(error)
    terms = refunded_points_terms(plan, funding, items, addons, error=error)
    terms.update(refund_posting_id=first.pk, followup_posting_id=second.pk)
    people = {person.account_id: person for person in plan.persons}
    if len(people) != len(plan.persons):
        raise SettlementError('追加退款后的陪玩收益重复')
    prior = revision.prior_manifest
    for paid in prior['people'] if prior else []:
        person = people.get(paid['account_id'])
        if (not person or paid['account_id'] in second.proposal.affected_accounts
                or person.income != paid['amount'] or list(person.segment_ids) != paid['segment_ids']):
            raise SettlementError('追加退款后的方案改变了已结算收益')
    return plan, _terms(order, plan, points_funding=terms), prior


def verify_manifest_locked(order, manifest, terms, prior):
    """Verify the actual version chain against both independent refund facts."""
    from .models import OrderSegmentSettlementRevision
    from .segment_settlement import _hash
    from .points_transfer_followup_revision import _verify_followup_revision_facts_locked
    from .points_transfer_refund_access import permits, verification_scope
    formal = any(permits(order, phase=phase) for phase in ('refund', 'settlement'))
    if ((not formal and not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_TESTING', False))
            or not transaction.get_connection().in_atomic_block or manifest.order_id != order.pk
            or manifest.plan != terms or manifest.plan_hash != _hash(terms)):
        raise SettlementError('追加退款后的结算清单不一致')
    evidence = OrderPointsTransferFollowupFundingRevision.objects.select_for_update().select_related(
        'posting__points_refund__refund', 'first_posting__points_refund__refund').get(
            posting__points_refund__redemption__order=order)
    try:
        with verification_scope(order) if formal else nullcontext():
            _verify_followup_revision_facts_locked(evidence)
    except ValidationError as exc:
        raise SettlementError('追加退款后的资金凭证待核对') from exc
    if evidence.prior_manifest != prior:
        raise SettlementError('追加退款前的结算快照已变化')
    revisions = list(OrderSegmentSettlementRevision.objects.select_for_update().filter(manifest=manifest)
                     .select_related('posting__points_refund__refund').order_by('pk'))
    if not prior:
        if revisions or manifest.created_at < evidence.posting.points_refund.refund.created_at:
            raise SettlementError('追加退款后的新结算清单时序异常')
        # A person can be paid after this manifest was created while a timely
        # case concerning someone else remains open.  Any later paid-refund
        # version must still prove the original credits and its real refund.
        from .segment_addon_settlement_revision import verify_revisions
        verify_revisions(manifest)
        return
    if manifest.pk != prior['manifest_id']:
        raise SettlementError('追加退款前的结算清单已变化')
    later = [item for item in revisions if item.posting_id == evidence.posting_id]
    addon_versions = list(manifest.addon_revisions.select_for_update().order_by('version'))
    payment_versions = list(manifest.voluntary_payment_revisions.select_for_update().order_by('created_at', 'pk'))
    handover_versions = list(manifest.paid_handover_revisions.select_for_update().order_by('created_at', 'pk'))
    completion_versions = list(manifest.paid_completion_revisions.select_for_update().order_by('created_at', 'pk'))
    if addon_versions or payment_versions or handover_versions or completion_versions:
        from .segment_addon_settlement_revision import verify_revisions
        verify_revisions(manifest)
    after_changes = sorted((item for item in addon_versions + payment_versions + handover_versions + completion_versions
                            if later and item.created_at > later[0].created_at), key=lambda item: item.created_at)
    after_followup = after_changes[0].before_plan if after_changes else terms
    if (len(later) != 1 or later[0].before_plan_hash != prior['plan_hash']
            or later[0].after_plan != after_followup or later[0].after_plan_hash != _hash(after_followup)
            or later[0].created_at < evidence.posting.points_refund.refund.created_at
            or later[0].created_at < manifest.created_at):
        raise SettlementError('追加退款后的结算版本不一致')
    first_participants = evidence.first_posting.participants
    first_prior = (first_participants['facts'].get('prior_settlement')
                   if isinstance(first_participants, dict) else None)
    earlier = [item for item in revisions if item.pk != later[0].pk]
    before_addons = sorted((item for item in addon_versions + payment_versions + handover_versions + completion_versions
                            if item.created_at < later[0].created_at), key=lambda item: item.created_at)
    if first_prior and (first_prior['plan'] != prior['plan'] or first_prior['plan_hash'] != prior['plan_hash']):
        if (len(earlier) != 1 or earlier[0].posting_id != evidence.first_posting_id
                or earlier[0].before_plan_hash != first_prior['plan_hash']
                or earlier[0].after_plan != (before_addons[0].before_plan if before_addons else prior['plan'])
                or earlier[0].after_plan_hash != _hash(earlier[0].after_plan)
                or (before_addons and before_addons[-1].after_plan != prior['plan'])
                or earlier[0].created_at < evidence.first_posting.points_refund.refund.created_at
                or earlier[0].pk >= later[0].pk):
            raise SettlementError('首次退款的结算版本不一致')
    elif earlier:
        raise SettlementError('订单存在多余结算版本')


def transition_locked(order, manifest, plan, terms):
    """Switch a partly paid manifest without changing any historical credit."""
    from .points_transfer_refund_access import permits
    formal = permits(order, phase='settlement') or permits(order, phase='refund')
    if not formal:
        require_isolated_checkout()
    if ((not formal and not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_TESTING', False))
            or not transaction.get_connection().in_atomic_block or manifest.finalized_at or order.settled_at):
        raise SettlementError('追加退款后的结算版本尚未开放')
    from .models import OrderSegmentSettlementRevision
    from .segment_settlement import _hash, _validate_records
    verified_plan, verified_terms, prior = prepare_locked(order.pk, allow_recorded=True)
    if (not prior or manifest.order_id != order.pk or manifest.pk != prior['manifest_id']
            or manifest.plan != prior['plan'] or manifest.plan_hash != prior['plan_hash']
            or terms != verified_terms or [(p.account_id, p.segment_ids, p.income) for p in plan.persons]
                != [(p.account_id, p.segment_ids, p.income) for p in verified_plan.persons]):
        raise SettlementError('追加退款前后结算方案已变化')
    posting_id = terms['points_funding']['followup_posting_id']
    if OrderSegmentSettlementRevision.objects.filter(posting_id=posting_id).exists():
        raise SettlementError('追加退款结算版本已存在')
    with transaction.atomic():
        OrderSegmentSettlementRevision.objects.create(manifest=manifest, posting_id=posting_id,
            before_plan_hash=manifest.plan_hash, after_plan=terms, after_plan_hash=_hash(terms))
        manifest.plan, manifest.plan_hash = terms, _hash(terms)
        manifest.save(update_fields=['plan', 'plan_hash'])
        verify_manifest_locked(order, manifest, terms, prior)
        return _validate_records(order, manifest, verified_plan), verified_plan
