"""Internal atomic posting for a second transferred-points refund.

The caller must close the aftersale and reconcile later settlement in the
same wider workflow; no public endpoint is enabled by this primitive.
"""
from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from club_accounts.models import LegacyAccountMap
from stores.db import transaction
from orders.points_receipt_usage import funding_savepoint
from .financial_lock import lock_order_money
from .models import (OrderRefund, OrderPointsTransferFollowupFundingRevision,
                     PointsNegotiationPosting)
from .negotiation_proposals import _lock_case
from .points_checkout import require_isolated_checkout
from .refunds import authorized_refund


def post_locked(case_id, proposal_id, *, operator, legacy_operator, request_id):
    from .points_transfer_refund_access import permits
    formal = permits(phase='refund')
    if not formal:
        require_isolated_checkout()
    from .points_transfer_followup_preview import internal_agreement_enabled
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('转单追加退款必须在订单事务中执行')
    if ((not formal and (not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_POSTING_TESTING', False)
            or not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_REVISION_TESTING', False)))
            or not internal_agreement_enabled()
            or not authorized_refund(operator) or not operator.is_active or not operator.can_login
            or type(case_id) is not int or case_id <= 0 or type(proposal_id) is not int or proposal_id <= 0
            or not isinstance(request_id, str) or not 1 <= len(request_id) <= 64 or request_id != request_id.strip()):
        raise ValidationError('转单追加退款记账尚未开放或经办凭证无效')
    if legacy_operator is not None and not LegacyAccountMap.objects.select_for_update().filter(
            account=operator, legacy_user_id=legacy_operator.pk).exists():
        raise ValidationError('退款经办人的业务账号与历史身份不一致')
    # Roll back asset returns, debits, evidence and releases even when the
    # caller catches an exception inside a longer-running transaction.
    with funding_savepoint():
        from .points_receipt_usage import transfer_history_locked
        order, case = _lock_case(case_id)
        lock_order_money()
        with transfer_history_locked(order):
            return _post_locked(order, case, proposal_id, operator=operator,
                                legacy_operator=legacy_operator, request_id=request_id)


def _post_locked(order, case, proposal_id, *, operator, legacy_operator, request_id):
    from .points_followup_execution import prepare_followup_locked
    from .points_negotiation_execution import post_points_refund_locked, post_points_share_locked, verify_posting_locked
    from .points_transfer_followup_revision import record_locked, verify_locked
    from .points_transfer_refund_evidence import _prior_settlement
    existing = PointsNegotiationPosting.objects.select_for_update().filter(proposal_id=proposal_id,
                                                                             proposal__case=case).first()
    if existing:
        if (existing.operator_id != operator.pk or existing.points_refund.refund.client_request_id != request_id
                or existing.points_refund.refund.operator_id != getattr(legacy_operator, 'pk', None)):
            raise ValidationError('该方案已处理，请核对原退款记录')
        row = OrderPointsTransferFollowupFundingRevision.objects.select_for_update().filter(posting=existing).first()
        if not row:
            raise ValidationError('转单追加退款的资金凭证缺失')
        from .models import OrderSegmentSettlementManifest
        manifest = OrderSegmentSettlementManifest.objects.select_for_update().filter(order=order).first()
        terms = manifest.plan.get('points_funding', {}) if manifest and isinstance(manifest.plan, dict) else {}
        if terms.get('followup_posting_id') == existing.pk:
            from .points_transfer_followup_termination import verify_closed_or_settled_locked
            verify_closed_or_settled_locked(existing)
        else:
            verify_locked(row)
        return existing
    if OrderRefund.objects.filter(order=order, client_request_id=request_id).exists():
        raise ValidationError('操作凭证已用于其他退款')
    plan = prepare_followup_locked(case.pk, proposal_id, operator=operator)
    from .points_transfer_refund_access import permits
    calculation, proposal = plan['calculation'], plan['proposal']
    if any(person['deposit_units'] for person in plan['providers']):
        from wallet.refund_deposit import enabled as deposit_enabled
        from wallet.refund_recovery_order import enabled as recovery_enabled
        if (not deposit_enabled() or (permits(order, phase='refund') and not recovery_enabled())
                or (not permits(order, phase='refund') and not getattr(settings, 'SERVICE_POINTS_REFUND_DEPOSIT_TESTING', False))):
            raise ValidationError('积分退款押金扣款尚未启用')
    basis = plan['basis']
    first, version = basis.posting, basis.revision
    if (first.proposal.case.order_id != order.pk or first.points_refund_id != calculation['prior_refund_id']
            or not isinstance(first.participants, (dict, list)) or (version and version.order_id != order.pk)):
        raise ValidationError('首次转单退款凭证缺失')
    participants = first.participants
    if isinstance(participants, list) and not version:
        raise ValidationError('首次退款后的实际转单资金版本缺失')
    if version:
        from .points_transfer_refund_evidence import digest as transfer_digest
        transfer_facts = version.snapshot['facts']
        participants = {'facts': transfer_facts, 'digest': transfer_digest(transfer_facts)}
    prior_manifest = _prior_settlement(order)
    posting = post_points_refund_locked(order, proposal, calculation, participants, operator=operator,
        legacy_operator=legacy_operator, request_id=request_id, created_at=timezone.now())
    refund = posting.points_refund.refund
    for person in plan['providers']:
        share = post_points_share_locked(posting, person, person['term'])
        segment_plan = proposal.points_terms.segment_pending_plan
        if segment_plan is not None:
            from .negotiation_models import PointsNegotiationSegmentDeduction
            from .models import OrderParticipationSegment
            parts = [item for item in segment_plan if item['account_id'] == person['profile'].account_id]
            if parts:
                ids = [item['segment_id'] for item in parts]
                valid = set(OrderParticipationSegment.objects.filter(pk__in=ids,
                    attribution__order=order, provider_account_id=person['profile'].account_id)
                    .values_list('pk', flat=True))
                if (len(ids) != len(set(ids)) or set(ids) != valid
                        or any(type(item['amount']) is not int or item['amount'] <= 0 for item in parts)
                        or sum(item['amount'] for item in parts) != person['pending_units']):
                    raise ValidationError('本人协商退款分段扣减计划异常')
                PointsNegotiationSegmentDeduction.objects.bulk_create([
                    PointsNegotiationSegmentDeduction(share=share, segment_id=item['segment_id'], amount=item['amount'])
                    for item in parts])
    if proposal.points_terms.segment_pending_plan is not None:
        from .negotiation_models import PointsNegotiationSegmentDeduction
        actual = [{'account_id': account, 'segment_id': segment, 'amount': amount}
            for account, segment, amount in PointsNegotiationSegmentDeduction.objects.filter(
                share__posting=posting).values_list('share__account_id', 'segment_id', 'amount')]
        key = lambda item: (item['account_id'], item['segment_id'])
        if sorted(actual, key=key) != sorted(proposal.points_terms.segment_pending_plan, key=key):
            raise ValidationError('协商退款逐段扣减未完整写入')
    refund.recovered_amount = sum(person['wallet_units'] + person['deposit_units'] for person in plan['providers'])
    refund.save(update_fields=['recovered_amount'])
    posting = verify_posting_locked(posting)
    record_locked(posting, first, calculation, prior_manifest)
    return posting
