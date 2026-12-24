"""第三轮起统一锁单、执行和结案，重试按原凭证核验。"""
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction
from .points_receipt_usage import funding_savepoint


def execute_locked(case_id, proposal_id, *, operator, legacy_operator, request_id, later):
    from .points_transfer_refund_access import permits
    from .refunds import authorized_refund
    if (not transaction.get_connection().in_atomic_block or not permits(phase='refund')
            or not operator or not authorized_refund(operator) or not operator.is_active or not operator.can_login
            or type(case_id) is not int or case_id <= 0 or type(proposal_id) is not int or proposal_id <= 0
            or not isinstance(request_id, str) or not request_id or len(request_id) > 64
            or request_id != request_id.strip()):
        raise ValidationError('多轮退款执行上下文无效')
    with funding_savepoint():
        return _execute_locked(case_id, proposal_id, operator=operator, legacy_operator=legacy_operator,
                               request_id=request_id, later=later)


def _execute_locked(case_id, proposal_id, *, operator, legacy_operator, request_id, later):
    from .financial_lock import lock_order_money
    from .models import Order, OrderParticipationSegment, PointsNegotiationPosting
    from .negotiation_proposals import _lock_case
    from .points_round_refund_execution import post_locked
    from engagement.models import ConsumptionConfirmation, PointLedger

    order, case = _lock_case(case_id)
    from .points_transfer_refund_access import permits
    if not permits(order, phase='refund'):
        raise ValidationError('第三轮退款与当前订单资金上下文不一致')
    lock_order_money()
    existing = PointsNegotiationPosting.objects.select_for_update().filter(proposal_id=proposal_id,
        proposal__case=case).first()
    if existing:
        return verify_completed_locked(order, case, existing, operator=operator, legacy_operator=legacy_operator,
                                       request_id=request_id, later=later)
    if (order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or order.settled_at or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.consumption_confirmed_at or order.funding_benefits_resolved_at
            or ConsumptionConfirmation.objects.select_for_update().filter(order=order).exists()
            or PointLedger.objects.select_for_update().filter(order=order, kind='CONSUMPTION',
                                                               event_key=f'order:{order.pk}:points').exists()):
        raise ValidationError('第三轮退款的订单或会员状态待核对')
    posting = post_locked(order, case, proposal_id, operator=operator, legacy_operator=legacy_operator,
                          request_id=request_id, later=later)
    proposal, proof = posting.proposal, posting.points_refund
    if (not proposal.accepted_at or not proposal.case_opened_at
            or proposal.accepted_at < proposal.case_opened_at or proposal.accepted_at > timezone.now()
            or (order.completed_at and proposal.accepted_at < order.completed_at)):
        raise ValidationError('第三轮退款协商时间或全额退款范围待核对')
    in_service = order.status == Order.Status.IN_SERVICE
    completed_by_negotiation = False
    if in_service:
        from .services import ensure_fulfillment_reports, refresh_escort_status
        ensure_fulfillment_reports(order)
        selected = proposal.affected_segment_ids
        shares = list(posting.shares.select_related('assignment').order_by('account_id'))
        if (not isinstance(selected, list) or not selected or len(set(selected)) != len(selected)
                or not shares or (not later and (len(selected) != 1 or len(shares) != 1))):
            raise ValidationError('退款须明确选择本人履约段')
        segments = list(OrderParticipationSegment.objects.select_for_update().filter(pk__in=selected,
            attribution__order=order, released_at__isnull=True, started_at__isnull=False))
        active = list(order.providers.select_for_update().filter(released_at__isnull=True).order_by('pk'))
        accounts = {share.account_id for share in shares}
        if (len(segments) != len(selected) or {segment.provider_account_id for segment in segments} != accounts
                or len(accounts) != len(shares)
                or any(share.assignment not in active or share.assignment.settled_at for share in shares)):
            raise ValidationError('第三轮退款履约席位已变化')
        from .work_stints import terminate_segment_locked
        for segment in segments:
            terminate_segment_locked(order, segment, posting.accepted_at)
        for share in shares:
            share.assignment.released_at = posting.accepted_at
            share.assignment.save(update_fields=['released_at'])
        remaining = [item for item in active if item.pk not in {share.assignment_id for share in shares}]
        if remaining and order.provider_account_id in accounts:
            replacement = remaining[0]
            order.provider_id, order.provider_account_id = replacement.provider_id, replacement.provider_account_id
            order.provider_name_snapshot = replacement.provider_name_snapshot
            order.save(update_fields=['provider', 'provider_account', 'provider_name_snapshot', 'updated_at'])
        from .room_completion_review import invalidate_for_transfer_locked
        invalidate_for_transfer_locked(order, operator, reason='NEGOTIATED_TERMINATION')
        if remaining:
            from .state_machine import log_only
            log_only(order, action='REFUND', operator=legacy_operator, operator_account=operator,
                     reason='第三轮协商退款，受影响陪玩终止履约')
        else:
            from .state_machine import transition
            def finish(current):
                current.completed_at = posting.accepted_at
            order = transition(order.pk, Order.Status.COMPLETED, operator=legacy_operator,
                operator_account=operator, action='COMPLETE', reason='双方确认第三轮协商终止',
                side_effect=finish, update_fields=['completed_at'], room_points_negotiation_posting_id=posting.pk)
            completed_by_negotiation = True
        refresh_escort_status(provider_ids=[share.assignment.provider_id for share in shares],
                              account_ids=[share.account_id for share in shares],
                              exclude_order_ids=[order.pk])
    from .points_negotiation_termination import record_termination_locked
    key = 'points_round_refund_termination_version' if later else 'points_third_refund_termination_version'
    effects = {key: 1}
    if proof.is_final:
        # 第三轮起，全退回执即使没有用券也保留空明细。
        effects['order_coupon_results'] = []
    record_termination_locked(order, case, proposal, posting, effects=effects,
        termination_in_service=in_service, completed_by_negotiation=completed_by_negotiation,
        operator=operator, legacy_operator=legacy_operator, request_id=request_id, later_round=later)
    from .aftersale import notify_aftersale_reports, schedule_aftersale_notices
    from .notifier import notify_order_update
    transaction.on_commit(lambda: notify_order_update(order))
    transaction.on_commit(lambda: notify_aftersale_reports(order))
    schedule_aftersale_notices(order, case, resolved=True)
    return verify_completed_locked(order, case, posting, operator=operator, legacy_operator=legacy_operator,
                                   request_id=request_id, later=later)


def verify_completed_locked(order, case, posting, *, operator, legacy_operator, request_id, later, allow_later=False):
    if not later:
        return _verify_third_locked(order, case, posting, operator=operator, legacy_operator=legacy_operator,
                                    request_id=request_id, allow_later=allow_later)
    from .models import PointsRefundRoundEvidence, OrderParticipationSegment
    from .points_refund_round_evidence import _digest
    from .points_negotiation_preview import verified_asset_terms
    from .negotiation_proposals import _verified, _decisions
    from .refunds import request_fingerprint
    from .points_third_refund_debit_facts import verify as verify_debit
    from .points_round_receipt_usage import verify_locked as verify_release
    proposal, proof = posting.proposal, posting.points_refund
    refund = proof.refund
    version = PointsRefundRoundEvidence.objects.select_for_update().filter(order=order, posting=posting).first()
    if (not version or not version.previous_id or version.evidence_hash != _digest(version.snapshot)
            or posting.operator_id != operator.pk or refund.operator_id != getattr(legacy_operator, 'pk', None)
            or refund.operator_account_id != operator.pk or refund.client_request_id != request_id
            or posting.proposal.case_id != case.pk or case.order_id != order.pk
            or not posting.termination_processed_at or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('points_round_refund_termination_version') != 1
            or refund.request_fingerprint != request_fingerprint(refund.amount, proposal.explanation,
                {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash, 'equivalent_units': proposal.refund_units})
            or case.status not in ('REFUNDED', 'PARTIALLY_REFUNDED') or not case.resolved_at):
        raise ValidationError('多轮退款原请求或结案凭证不一致')
    _verified(case, proposal)
    _decisions(case, proposal, lock=True)
    terms = verified_asset_terms(proposal)
    if not isinstance(terms.get('round_context'), dict):
        raise ValidationError('多轮退款缺少已确认资金前版')
    shares = list(posting.shares.select_related('assignment', 'wallet_transaction__wallet',
        'deposit_deficit__profile', 'deposit_deficit__source_store_transaction__wallet__user'))
    selected = proposal.affected_segment_ids
    if (not shares or not isinstance(selected, list) or not selected or len(set(selected)) != len(selected)
            or len({share.account_id for share in shares}) != len(shares)
            or {share.account_id for share in shares} != set(proposal.affected_accounts)):
        raise ValidationError('多轮退款本人履约范围待核对')
    segments = list(OrderParticipationSegment.objects.filter(pk__in=selected, attribution__order=order))
    if (len(segments) != len(selected) or {segment.provider_account_id for segment in segments} !=
            {share.account_id for share in shares} or (posting.termination_in_service and any(
                segment.released_at != posting.accepted_at for segment in segments))):
        raise ValidationError('多轮退款履约终止事实不一致')
    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        for share in shares:
            verify_debit(order, posting, share)
        verify_release(version)
    except DjangoValidationError as exc:
        raise ValidationError('多轮退款实际承担或释放待核对') from exc
    return posting


def _verify_third_locked(order, case, posting, *, operator, legacy_operator, request_id, allow_later=False):
    """Read the actual completed request without posting money a second time."""
    from .models import PointsRefundRoundEvidence
    from .points_refund_round_evidence import _digest
    from .points_round_refund_release import record_locked as verify_release
    proof, proposal = posting.points_refund, posting.proposal
    refund = proof.refund
    version = PointsRefundRoundEvidence.objects.select_for_update().select_related(
        'transfer_revision__transfer__next_segment').filter(order=order, posting=posting).first()
    count = order.refund_records.count()
    if (not version or not isinstance(version.snapshot, dict) or version.evidence_hash != _digest(version.snapshot)
            or posting.operator_id != operator.pk or refund.operator_id != getattr(legacy_operator, 'pk', None)
            or refund.client_request_id != request_id or not posting.termination_processed_at
            or not proposal.case_opened_at
            or (count < 3 if allow_later else count != 3)
            or (not allow_later and order.payment_status != (order.PaymentStatus.REFUNDED if proof.is_final else order.PaymentStatus.PARTIALLY_REFUNDED))
            or (allow_later and count > 3 and proof.is_final)
            or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('points_third_refund_termination_version') != 1
            or (proof.is_final and (not isinstance(refund.benefit_effects.get('order_coupon_results'), list)
                or refund.benefit_effects.get('restored_coupon_count') != sum(
                    item.get('outcome') == 'RETURNED' for item in refund.benefit_effects['order_coupon_results']
                    if isinstance(item, dict))))):
        raise ValidationError('第三轮已执行请求或结案凭证不一致')
    history = case.history if isinstance(case.history, list) else []
    matches = [entry for entry in history if isinstance(entry, dict)
        and entry.get('created_at') == proposal.case_opened_at.isoformat()
        and entry.get('client_request_id') == proposal.case_request_id
        and entry.get('status') == ('REFUNDED' if proof.is_final else 'PARTIALLY_REFUNDED')
        and entry.get('operator_id') == operator.pk and entry.get('resolution') == proposal.explanation
        and entry.get('affected_provider_account_ids') == proposal.affected_accounts
        and entry.get('affected_segment_ids') == proposal.affected_segment_ids]
    rounds = version.snapshot.get('rounds')
    if (len(matches) != 1 or not matches[0].get('resolved_at') or not isinstance(rounds, list) or not rounds
            or rounds[-1].get('posting_id') != posting.pk):
        raise ValidationError('第三轮售后结案历史待核对')
    source = rounds[-1].get('release_source')
    if not isinstance(source, list) or len(source) != 2 or source[0] != 'current' or not isinstance(source[1], dict):
        raise ValidationError('第三轮退款释放版本异常')
    target = version.transfer_revision.transfer.next_segment
    if (posting.termination_in_service and target.released_at != posting.accepted_at):
        raise ValidationError('第三轮退款终止时间不一致')
    saved = source[1]
    shares = list(posting.shares.order_by('pk'))
    if len(shares) != 1 or shares[0].account_id != target.provider_account_id:
        raise ValidationError('第三轮退款本人承担记录异常')
    calculation = {'order_id': order.pk, 'case_id': case.pk, 'prior_version_id': version.transfer_revision_id,
        'segment_id': target.pk, 'account_id': target.provider_account_id, 'wallet_units': shares[0].wallet_deduction,
        'deposit_units': shares[0].deposit_deduction, 'shortfall_units': 0, 'allocations': saved['allocations'],
        'releases': saved['releases'], 'funding': saved['funding']}
    if allow_later and count > 3:
        latest = PointsRefundRoundEvidence.objects.filter(order=order).order_by('-posting__created_at', '-pk').first()
        from .points_round_receipt_usage import verify_locked
        if not latest or version.pk not in [row.pk for row in _prior_versions(latest)]:
            raise ValidationError('第三轮退款未包含在后续真实版本链中')
        verify_locked(latest)
    else:
        verify_release(order, posting, calculation, transfer_revision=version.transfer_revision, before_state=None)
    return posting


def _prior_versions(version):
    seen, result = set(), []
    while version:
        if version.pk in seen:
            raise ValidationError('积分退款版本前链循环')
        seen.add(version.pk)
        result.append(version)
        version = version.previous
    return result
