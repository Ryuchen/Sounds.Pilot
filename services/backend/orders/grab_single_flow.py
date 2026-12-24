"""Single-player window admission and allocation, using persisted receipts."""
import logging
from datetime import timedelta

from django.conf import settings
from rest_framework.response import Response
from stores.db import transaction

from common.api_envelope import error_response, error_from_status
from .grab_customer_review import PendingGrabCancellationReview
from .grab_round_facts import latest_round_state, pool_exists
from .models import (Order, OrderGrabReceiptProbe, OrderGrabRound, OrderGrabSingleAdmission)

logger = logging.getLogger(__name__)
ADMISSION_STATES = ('OPEN', 'PARKED')


def enabled():
    from .grab_clock_contract import grab_window_available
    return grab_window_available(1)


def applies(order_id):
    # Existing rounds must never fall through to the old immediate assignment
    # or timeout refund merely because a process loses its clock contract.
    return pool_exists(order_id, seats=1)


def has_admitting_round(order_id):
    if not enabled():
        return False
    status = (OrderGrabRound.objects.filter(pool__order_id=order_id, pool__required_provider_count=1)
              .exclude(pool__order__grab_review_cancellation__status='PENDING')
              .order_by('-number').values_list('single_state__status', flat=True).first())
    return status in ADMISSION_STATES


def _latest(order_id):
    return latest_round_state(order_id, seats=1)


def _advance_due_round(order_id, state):
    """Do not depend on a timely worker to move an expired window into its next state."""
    if state.status == 'OPEN':
        from .grab_receipt_probe import _db_clock
        now, precision, _ = _db_clock()
        if now - timedelta(microseconds=precision) > state.round.deadline:
            resolve(order_id, expected_round_id=state.round_id)
            return _latest(order_id)
    return state


def enqueue(order_id, *, expected_round_id, eta=None):
    from .tasks import finalize_single_grab
    try:
        finalize_single_grab.apply_async(args=[order_id, expected_round_id], eta=eta)
    except Exception:
        logger.exception('抢单轮次任务入队失败，等待定时扫描：order=%s', order_id)


def submit(request, order_id):
    from .grab_receipt_probe import GrabRequestConflict, record_intent
    if request.account.account_type != 'PROVIDER':
        return error_from_status(404, '抢单订单不存在')
    if not enabled():
        return error_from_status(503, '抢单暂不可用，请联系客服核对订单')
    request_id = request.data.get('client_request_id')
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 64):
        return error_from_status(400, '抢单请求编号无效')
    if request.data.get('team_size', 1) != 1:
        return error_from_status(400, '当前订单为单陪')
    state = _latest(order_id)
    if not state:
        return error_response(409, 'GRAB_ROUND_REVIEW', '当前抢单轮次待核对')
    # A retry from a closed round must not drive the current round's resolution.
    previous_request = (state.round.number > 1 and request_id is not None
        and OrderGrabReceiptProbe.objects.filter(round__pool_id=state.round.pool_id,
            actor=request.account, kind='SINGLE', request_key=request_id).exclude(round_id=state.round_id).exists())
    if not previous_request:
        state = _advance_due_round(order_id, state)
        if not state:
            return error_response(409, 'GRAB_ROUND_REVIEW', '当前抢单轮次待核对')
    if request_id is None:
        admission = (OrderGrabSingleAdmission.objects.filter(round_id=state.round_id, account=request.account)
                     .select_related('receipt').order_by('-pk').first()) if state.status not in ('OPEN', 'PARKED') else None
        if admission:
            request_id = admission.receipt.request_key
        else:
            previous = OrderGrabSingleAdmission.objects.filter(round_id=state.round_id, account=request.account,
                phase=state.status, status='DISQUALIFIED').count()
            scope = f'r{state.round_id}' if state.round.number > 1 else str(order_id)
            request_id = f'single-{scope}-{request.account.pk}-{state.status.lower()}-{previous}'
    try:
        result = record_intent(state.round_id, request.account.pk, 'SINGLE', request_id, {},
                               single_flow=True, actor_snapshot=request.account)
    except GrabRequestConflict as exc:
        return error_response(409, 'REQUEST_ID_CONFLICT', str(exc))
    except PendingGrabCancellationReview:
        return error_response(409, 'GRAB_ROUND_REVIEW', '订单正在核对，暂时无法抢单')
    except ValueError as exc:
        return error_from_status(400, str(exc))
    if result.state in ('PENDING', 'REVIEW'):
        return error_from_status(409, '抢单登记时间待核对，请勿重复提交')
    if result.state == 'AFTER':
        return error_from_status(409, '本轮抢单已截止，请等待结果')
    if not result.current_round:
        return Response({'code': 0, 'msg': '原抢单轮次已结束',
                         'data': {'receipt_id': result.receipt_id, 'status': 'NOT_WON'}})
    if result.replayed and state.status == 'ASSIGNED':
        won = state.winner_id == result.receipt_id
        return Response({'code': 0, 'msg': '抢单成功' if won else '本次未抢到订单',
                         'data': {'receipt_id': result.receipt_id, 'status': 'WON' if won else 'NOT_WON'}})
    if result.replayed and state.status == 'CANCELLED':
        return Response({'code': 0, 'msg': '订单已取消',
                         'data': {'receipt_id': result.receipt_id, 'status': 'CANCELLED'}})
    if state.status == 'PARKED':
        outcome = resolve(order_id, expected_round_id=state.round_id)
        if outcome == 'ASSIGNED':
            current = _latest(order_id)
            won = current.winner_id == result.receipt_id
            return Response({'code': 0, 'msg': '抢单成功' if won else '本次未抢到订单',
                             'data': {'receipt_id': result.receipt_id, 'status': 'WON' if won else 'NOT_WON'}})
    enqueue(order_id, expected_round_id=state.round_id)
    return Response({'code': 0, 'msg': '抢单已提交，请等待系统分配',
                     'data': {'receipt_id': result.receipt_id, 'status': 'PENDING'}})


def cancel(request, order_id):
    from .grab_customer_cancel import cancel as customer_cancel

    return customer_cancel(request, order_id, state=_latest(order_id), enabled=enabled(), resolve=resolve, team=False)


def _assign(order, state, admission):
    from .services import lock_provider_dispatch, mark_escort_busy
    from .order_commission_override import assign_single_grab
    from .state_machine import transition
    from .grab_admission import check_candidate, GrabAdmissionError
    from users.models import EscortProfile
    lock_provider_dispatch([admission.account_id])
    profile = EscortProfile.objects.select_for_update().select_related('user', 'account').get(account_id=admission.account_id)
    check_candidate(state.round.pool_id, admission.account_id, round_id=state.round_id, locked_profile=profile)
    def assign(locked):
        locked.provider, locked.provider_account = profile.user, profile.account
        locked.provider_name_snapshot = profile.display_name or profile.account.nickname or profile.user.nickname or profile.user.username
        assign_single_grab(locked, state.round, locked_profile=profile)
        from .precise_settlement import capture_grab_winner
        capture_grab_winner(locked, state.round)
        from wallet.refund_recovery_order import enabled as recovery_enabled, reserve, RecoveryIneligible
        if recovery_enabled():
            try:
                reserve(profile, locked)
            except RecoveryIneligible as exc:
                raise GrabAdmissionError(str(exc)) from exc
        mark_escort_busy(provider_ids=[profile.user_id], account_ids=[profile.account_id])
    assigned = transition(order.pk, Order.Status.GRABBED, operator=profile.user, operator_account=profile.account,
        side_effect=assign, update_fields=['provider', 'provider_account', 'provider_name_snapshot'],
        dispatch_account_ids=[profile.account_id])
    state.status, state.winner = 'ASSIGNED', admission.receipt
    state.save(update_fields=['status', 'winner', 'updated_at'])
    return assigned


def _notify_result(order, admissions, winner=None, *, reopened=False, state=None):
    from site_messages.grab_cycle import receipt_cycle, schedule
    recovery = (getattr(settings, 'GRAB_RESULT_NOTICE_RECOVERY_ENABLED', False)
                and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))
    intents = []
    for admission in admissions:
        won = bool(winner and admission.pk == winner.pk)
        title = '抢单需重新参加' if reopened else ('抢单成功' if won else '本次未抢到订单')
        cycle = receipt_cycle(admission.receipt, admission.account_id, round_id=admission.round_id, kind='SINGLE')
        if recovery:
            intents.append({'account_id': admission.account_id, 'business_cycle': cycle, 'account_type': 'PROVIDER',
                'receipt_id': admission.receipt_id, 'title': title,
                'preview': f'「{order.service_name_snapshot}」{title}', 'assignment_alert': won})
        else:
            schedule(account_id=admission.account_id, cycle=cycle, title=title,
                preview=f'「{order.service_name_snapshot}」{title}', order_id=order.pk, assignment_alert=won,
                strict_cycle=True)
    if winner:
        if recovery:
            intents.append({'account_id': order.customer_account_id, 'user_id': order.customer_id,
                'business_cycle': order.business_cycle, 'account_type': 'BOSS', 'receipt_id': None,
                'title': '陪玩已接单', 'preview': f'你的「{order.service_name_snapshot}」已有陪玩接单',
                'assignment_alert': False})
        else:
            schedule(account_id=order.customer_account_id, recipient_id=order.customer_id, cycle=order.business_cycle,
                title='陪玩已接单', preview=f'你的「{order.service_name_snapshot}」已有陪玩接单', order_id=order.pk,
                strict_cycle=True)
    if recovery and state is not None and intents:
        state.notification_intents = intents
        state.save(update_fields=['notification_intents'])
        from site_messages.grab_result_notice import schedule as schedule_recovery
        schedule_recovery(state.pk)


def resolve(order_id, *, _cancel_only=False, expected_round_id=None):
    from .grab_round_resolution import resolve_round
    return resolve_round(order_id, team=False, _cancel_only=_cancel_only, expected_round_id=expected_round_id)


def allocate_locked(order, state, rows, window, ready):
    from .grab_receipt_probe import _db_clock, _effective_state, compare_candidate_bounds
    from .grab_bound_ranking import preview
    from .grab_admission import GrabAdmissionError
    from .grab_round_resolution import cancel_round, disqualified_winner
    from .notifier import notify_order_update

    lifecycle = window.lifecycle
    # This transaction may already have an older consistent snapshot.
    # The order and receipts are locked, so read matching admissions as
    # current rows as well; otherwise a valid committed claim can vanish.
    admissions = list(OrderGrabSingleAdmission.objects.select_for_update().filter(
        round=state.round, phase=state.status, status='ACTIVE',
        receipt_id__in=ready)
        .select_related('receipt').order_by('receipt_id'))
    if not admissions:
        if state.status == 'OPEN':
            parked_ids = [row.pk for row in rows if row.round_phase == 'PARKED' and row.kind == 'SINGLE'
                          and _effective_state(row, getattr(row, 'pass_evidence', None))
                          in ('BEFORE', 'PENDING', 'REVIEW')]
            if parked_ids and OrderGrabSingleAdmission.objects.select_for_update().filter(
                    round=state.round, phase='PARKED', status='ACTIVE', receipt_id__in=parked_ids).exists():
                state.status = 'PARKED'
                state.save(update_fields=['status', 'updated_at'])
                transaction.on_commit(lambda: enqueue(order.pk, expected_round_id=state.round_id), robust=True)
                return 'PARKED'
        if window.earliest >= window.total_upper:
            return cancel_round(order, state)
        if state.status == 'OPEN':
            state.status = 'PARKED'
            state.save(update_fields=['status', 'updated_at'])
        return 'PARKED'
    if lifecycle:
        from .grab_receipt_probe import actor_membership_evidence_present, locked_actor_membership_matches
        if not all(actor_membership_evidence_present(row.receipt) for row in admissions):
            return 'WAIT_LIFECYCLE_FACTS'
        eligible_membership = {row.receipt_id: locked_actor_membership_matches(row.receipt) for row in admissions}
    if state.status == 'OPEN':
        from .grab_metric_snapshot import MetricSnapshotUnavailable
        from .grab_bound_ranking import snapshot_data
        try:
            result = preview(state.round_id, [row.receipt_id for row in admissions])
        except MetricSnapshotUnavailable:
            return 'WAIT_METRIC_SNAPSHOT_RETRY'
        if result.status != 'POTENTIAL_WINNER':
            from .grab_review import mark_round_review
            mark_round_review(state, '候选排序时间或指标待核对')
            return 'REVIEW'
        winner = next(row for row in admissions if row.receipt_id == result.winner_id)
        state.ranking_snapshot = snapshot_data(result)
        state.save(update_fields=['ranking_snapshot', 'updated_at'])
        try:
            if lifecycle and not eligible_membership[winner.receipt_id]:
                raise GrabAdmissionError('陪玩门店成员身份已变化')
            with transaction.atomic():
                assigned = _assign(order, state, winner)
        except GrabAdmissionError:
            outcome = disqualified_winner(order, state, window)
            if outcome == 'REOPENED':
                _notify_result(order, admissions, reopened=True, state=state)
            return outcome
        except ValueError as exc:
            from .grab_review import mark_round_review
            mark_round_review(state, str(exc)[:255])
            return 'REVIEW'
    else:
        from .services import lock_provider_dispatch
        from .grab_parked_eligibility import reason as parked_ineligibility
        from users.models import EscortProfile
        lock_provider_dispatch([row.account_id for row in admissions])
        profiles = {profile.account_id: profile for profile in
                    EscortProfile.objects.select_for_update().select_related('account', 'user')
                    .filter(account_id__in=[row.account_id for row in admissions]).order_by('account_id', 'pk')}
        for candidate in list(admissions):
            profile = profiles.get(candidate.account_id)
            if not profile:
                continue  # Missing facts remain for the existing review path.
            try:
                why = parked_ineligibility(profile, membership_valid=(
                    eligible_membership[candidate.receipt_id] if lifecycle else True))
            except ValueError as exc:
                from .grab_review import mark_round_review
                mark_round_review(state, str(exc))
                return 'REVIEW'
            if why:
                candidate.status, candidate.disqualification_reason = 'DISQUALIFIED', why[:255]
                candidate.save(update_fields=['status', 'disqualification_reason'])
                admissions.remove(candidate)
                from site_messages.grab_disqualification_notice import record_single
                record_single(order, candidate)
        while admissions:
            winner = admissions[0]
            for candidate in admissions[1:]:
                comparison = compare_candidate_bounds(winner.receipt_id, candidate.receipt_id)
                if comparison == 'REVIEW':
                    from .grab_review import mark_round_review
                    mark_round_review(state, '留池候选提交时间待核对')
                    return 'REVIEW'
                if comparison == 'SECOND_EARLIER':
                    winner = candidate
            try:
                if lifecycle and not eligible_membership[winner.receipt_id]:
                    raise GrabAdmissionError('陪玩门店成员身份已变化')
                with transaction.atomic():
                    assigned = _assign(order, state, winner)
                break
            except GrabAdmissionError as exc:
                winner.status, winner.disqualification_reason = 'DISQUALIFIED', str(exc)[:255]
                winner.save(update_fields=['status', 'disqualification_reason'])
                admissions.remove(winner)
                from site_messages.grab_disqualification_notice import record_single
                record_single(order, winner)
            except ValueError as exc:
                from .grab_review import mark_round_review
                mark_round_review(state, str(exc)[:255])
                return 'REVIEW'
        else:
            now, precision, _ = _db_clock()
            if now - timedelta(microseconds=precision) < window.total_upper:
                return 'PARKED'
            return cancel_round(order, state)
    _notify_result(assigned, admissions, winner, state=state)
    transaction.on_commit(lambda: notify_order_update(assigned))
    return 'ASSIGNED'
