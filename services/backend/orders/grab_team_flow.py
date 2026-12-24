"""Double-player automatic grab: team submissions and round allocation."""
import logging
from datetime import timedelta

from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import APIView
from stores.db import transaction

from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import error_response, error_from_status
from .grab_customer_review import PendingGrabCancellationReview
from .grab_round_facts import latest_round_state, pool_exists
from .models import (Order, OrderGrabReceiptProbe, OrderGrabRound, OrderGrabTeamDraft,
                     OrderGrabTeamRoundState)

logger = logging.getLogger(__name__)


def enabled():
    from .grab_clock_contract import grab_window_available
    return grab_window_available(2)


def applies(order_id):
    return pool_exists(order_id, seats=2)


def _latest(order_id):
    return latest_round_state(order_id, seats=2)


def enqueue(order_id, *, eta=None, expected_round_id=None):
    from .tasks import finalize_team_grab
    args = [order_id] if expected_round_id is None else [order_id, expected_round_id]
    try:
        finalize_team_grab.apply_async(args=args, eta=eta)
    except Exception:
        logger.exception('双陪抢单任务入队失败，等待定时扫描：order=%s', order_id)


def _request_key(request):
    key = request.data.get('client_request_id')
    if not isinstance(key, str) or not key.strip() or len(key) > 64:
        raise ValueError('请提供有效的抢单请求编号')
    return key.strip()


def _advance_due_round(order_id, *, expected_round_id=None):
    state = _latest(order_id)
    if (state and state.status == 'OPEN' and state.round.pool.order.status == Order.Status.PENDING
            and (expected_round_id is None or state.round_id == expected_round_id)):
        from .grab_receipt_probe import _db_clock
        now, precision, _ = _db_clock()
        if now - timedelta(microseconds=precision) > state.round.deadline:
            resolve(order_id, expected_round_id=state.round_id)
    return _latest(order_id)


def _release_late_team(team_id, *, confirmation, receipt_id=None):
    """A definitely late submission must not occupy a place in the next phase."""
    from .grab_receipt_probe import _effective_state
    from .grab_round_facts import current_pending_round_state

    with transaction.atomic():
        order_id, round_id = OrderGrabTeamDraft.objects.filter(pk=team_id).values_list('round__pool__order_id', 'round_id').get()
        order = Order.objects.select_for_update().get(pk=order_id)
        active = current_pending_round_state(order, round_id)
        if not active or active.status not in ('OPEN', 'PARKED', 'REVIEW'):
            return
        team = OrderGrabTeamDraft.objects.select_for_update().get(pk=team_id, round_id=round_id)
        member_id = team.partner_id if confirmation else team.captain_id
        member = team.members.select_for_update().get(account_id=member_id)
        evidence = member.receipt_pass_evidence
        if not evidence or evidence.receipt_id != receipt_id:
            return
        receipt = evidence.receipt
        expected_kind = 'CONFIRM' if confirmation else 'INVITE'
        expected_payload = {'team_id': team.pk} if confirmation else {'partner_id': team.partner_id}
        if (receipt.round_id != round_id or receipt.actor_id != member_id or receipt.kind != expected_kind
                or receipt.payload != expected_payload or (not confirmation and receipt.request_key != team.request_key)
                or _effective_state(receipt, evidence) != 'AFTER'):
            return
        if confirmation and team.status == 'UNVERIFIED':
            member.joined, member.provisional_pass_tier = False, None
            member.provisional_pass_expires_at, member.receipt_pass_evidence = None, None
            member.save(update_fields=['joined', 'provisional_pass_tier', 'provisional_pass_expires_at',
                                       'receipt_pass_evidence'])
            team.occupied_seats.filter(account_id=team.partner_id).delete()
            team.status = 'INVITING'
            team.save(update_fields=['status', 'updated_at'])
        elif not confirmation and team.status in ('INVITING', 'UNVERIFIED'):
            team.occupied_seats.all().delete()
            team.status, team.disqualification_reason = 'DISQUALIFIED', '邀请登记已超过本轮截止时间'
            team.save(update_fields=['status', 'disqualification_reason', 'updated_at'])


class TeamInviteView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, order_id):
        if not enabled() or request.account.account_type != 'PROVIDER':
            return error_from_status(404, '抢单订单不存在')
        state = _advance_due_round(order_id)
        if state is None and applies(order_id):
            return error_response(409, 'GRAB_ROUND_REVIEW', '当前抢单轮次待核对')
        partner = request.data.get('partner_id')
        if not state or type(partner) is not int or partner <= 0 or partner == request.account.pk:
            return error_from_status(400, '请选择其他陪玩组队')
        from .grab_receipt_probe import GrabRequestConflict, record_intent
        try:
            key = _request_key(request)
            result = record_intent(state.round_id, request.account.pk, 'INVITE', key,
                                   {'partner_id': partner}, team_flow=True, actor_snapshot=request.account)
        except GrabRequestConflict as exc:
            return error_response(409, 'REQUEST_ID_CONFLICT', str(exc))
        except PendingGrabCancellationReview:
            return error_response(409, 'GRAB_ROUND_REVIEW', '订单正在核对，暂时无法组队')
        except ValueError as exc:
            return error_from_status(400, str(exc))
        if result.state == 'PENDING':
            return error_response(409, 'GRAB_INVITE_PENDING', '邀请已登记，结果待确认，请用原请求号重试', receipt_id=result.receipt_id)
        if result.state not in ('BEFORE', 'AFTER'):
            return error_response(409, 'GRAB_INVITE_REVIEW', '邀请时间待核对，请勿重新发起')
        team = OrderGrabTeamDraft.objects.filter(round__pool__order_id=order_id,
            round__receipt_probes__pk=result.receipt_id, captain=request.account, partner_id=partner, request_key=key).first()
        if not team:
            return error_from_status(409, '原组队登记待核对')
        if result.state == 'AFTER':
            if team.round_id == state.round_id:
                _release_late_team(team.pk, confirmation=False, receipt_id=result.receipt_id)
            return error_response(409, 'GRAB_INVITE_CLOSED', '本轮邀请已截止')
        if team.round_id == state.round_id and state.status in ('OPEN', 'PARKED'):
            from site_messages.grab_invite import schedule
            schedule(result.receipt_id)
        return Response({'code': 0, 'data': {'team_id': team.pk, 'status': team.status}})


def _invitation_visibility(team, account_id):
    from .grab_admission import GrabAdmissionError, check_candidate
    from .grab_clock_contract import production_enabled
    from .grab_pool_visibility import initial_visibility
    from .grab_round_opening import opening_bounds

    try:
        if team.round.simultaneous_visibility:
            visible_at = opening_bounds(team.round)[1] if production_enabled() else team.round.opened_at
        else:
            visibility = initial_visibility(team.round.pool_id, account_id)
            if visibility.opening_pending:
                return None, False, 'PENDING'
            visible_at = visibility.visible_at
    except ValueError:
        return None, False, 'REVIEW'
    try:
        check_candidate(team.round.pool_id, account_id, round_id=team.round_id)
    except GrabAdmissionError:
        return visible_at, False, 'KNOWN'
    return visible_at, True, 'KNOWN'


class TeamInvitationsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        if not enabled() or request.account.account_type != 'PROVIDER':
            return error_from_status(404, '组队邀请不存在')
        from django.db.models import OuterRef, Subquery
        from .grab_receipt_probe import _effective_state, team_invitation_cycles_match
        before = request.query_params.get('before_id')
        if before is not None and (not before.isascii() or not before.isdigit() or len(before) > 19
                                   or not 0 < int(before) <= 9223372036854775807):
            return error_from_status(400, '邀请位置无效，请刷新列表')
        latest = OrderGrabRound.objects.filter(pool_id=OuterRef('round__pool_id')).order_by('-number')
        rows = (OrderGrabTeamDraft.objects.filter(partner=request.account, status__in=['INVITING', 'UNVERIFIED'],
            round__pool__order__status=Order.Status.PENDING, round__pool__order__payment_status=Order.PaymentStatus.PAID,
            round_id=Subquery(latest.values('pk')[:1]), round__team_state__status__in=['OPEN', 'PARKED'])
            .select_related('captain', 'round__pool__order__grab_review_cancellation')
            .order_by('-pk'))
        if before is not None:
            rows = rows.filter(pk__lt=int(before))
        data = []
        for team in rows.iterator(chunk_size=100):
            captain_member = team.members.filter(account_id=team.captain_id).select_related(
                'receipt_pass_evidence__receipt__actor').first()
            evidence = captain_member.receipt_pass_evidence if captain_member else None
            receipt = evidence.receipt if evidence else None
            if (not team.captain.is_active or not team.captain.can_login
                    or not team.captain.license_membership_active
                    or not team_invitation_cycles_match(team, receipt,
                        captain_cycle=team.captain.business_cycle, partner_cycle=request.account.business_cycle)):
                continue
            receipt_state = _effective_state(receipt, evidence)
            if receipt_state == 'AFTER':
                continue
            visible_at, visible, visibility_state = (None, False, receipt_state)
            review = getattr(team.round.pool.order, 'grab_review_cancellation', None)
            if review and review.status == 'PENDING':
                visibility_state = 'REVIEW'
            elif receipt_state == 'BEFORE':
                visible_at, visible, visibility_state = _invitation_visibility(team, request.account.pk)
            item = {'team_id': team.pk, 'captain_name': team.captain.nickname or '陪玩', 'status': team.status,
                    'visible_at': visible_at, 'order_visible': visible, 'visibility_state': visibility_state}
            if visible:
                item.update(order_id=team.round.pool.order_id,
                            service_name=team.round.pool.order.service_name_snapshot)
            data.append(item)
            if len(data) > 50:
                break
        has_more = len(data) > 50
        data = data[:50]
        return Response({'code': 0, 'data': data, 'has_more': has_more,
                         'next_before_id': data[-1]['team_id'] if has_more else None})


class TeamActionView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, team_id, action):
        if not enabled() or request.account.account_type != 'PROVIDER':
            return error_from_status(404, '组队不存在')
        team = OrderGrabTeamDraft.objects.select_related('round__pool').filter(pk=team_id).first()
        if not team or request.account.pk not in (team.captain_id, team.partner_id):
            return error_from_status(404, '组队不存在')
        if action not in ('confirm', 'withdraw'):
            return error_from_status(404, '操作不存在')
        try:
            _advance_due_round(team.round.pool.order_id, expected_round_id=team.round_id)
            key = _request_key(request)
            from .grab_receipt_probe import record_intent
            result = record_intent(team.round_id, request.account.pk, action.upper(), key,
                                   {'team_id': team.pk}, team_flow=True, actor_snapshot=request.account)
            if result.state == 'BEFORE' and action == 'withdraw':
                from .grab_receipt_probe import _lock_round, apply_team_withdrawal
                with transaction.atomic():
                    order, round_ = _lock_round(team.round_id)
                    receipt = OrderGrabReceiptProbe.objects.select_for_update().get(pk=result.receipt_id, round=round_)
                    if apply_team_withdrawal(order, round_, receipt) is None:
                        return error_from_status(409, '原组队轮次已结束')
        except PendingGrabCancellationReview:
            return error_response(409, 'GRAB_ROUND_REVIEW', '订单正在核对，暂时无法确认组队')
        except ValueError as exc:
            return error_from_status(400, str(exc))
        if result.state == 'AFTER' and action == 'confirm':
            _release_late_team(team.pk, confirmation=True, receipt_id=result.receipt_id)
        if result.state != 'BEFORE':
            return error_from_status(409, '操作时间已截止或待核对')
        team.refresh_from_db()
        if action == 'confirm':
            state = _latest(team.round.pool.order_id)
            if (state and state.round_id == team.round_id and state.status in ('OPEN', 'PARKED')
                    and state.round.pool.order.status == Order.Status.PENDING):
                if state.status == 'PARKED':
                    resolve(team.round.pool.order_id, expected_round_id=team.round_id)
                else:
                    enqueue(team.round.pool.order_id, expected_round_id=team.round_id)
        # Read this team's own persisted round after any synchronous resolve.
        # A task being queued is not evidence of an allocation. A retry from a
        # later account cycle must not expose the old confirmation's result.
        team.refresh_from_db()
        data = {'team_id': team.pk, 'status': team.status}
        if action == 'confirm':
            receipt = OrderGrabReceiptProbe.objects.filter(pk=result.receipt_id, round_id=team.round_id,
                actor_id=request.account.pk, kind='CONFIRM',
                actor_business_cycle=request.account.business_cycle).first()
            state = OrderGrabTeamRoundState.objects.filter(round_id=team.round_id).first()
            if receipt and receipt.payload == {'team_id': team.pk} and state:
                if state.status == 'ASSIGNED' and state.winner_id:
                    data['allocation_result'] = 'WON' if state.winner_id == team.pk else 'NOT_WON'
                elif state.status in ('CANCELLED', 'REOPENED', 'REVIEW'):
                    data['allocation_result'] = state.status
                elif team.status in ('WITHDRAWN', 'DISQUALIFIED'):
                    data['allocation_result'] = team.status
                else:
                    data['allocation_result'] = 'PENDING'
        return Response({'code': 0, 'data': data})


def cancel(request, order_id):
    from .grab_customer_cancel import cancel as customer_cancel

    return customer_cancel(request, order_id, state=_latest(order_id), enabled=enabled(), resolve=resolve, team=True)


@transaction.atomic
def _assign(order, state, team):
    from .grab_admission import check_candidate, GrabAdmissionError
    from .services import lock_provider_dispatch, mark_escort_busy
    from .state_machine import transition
    from .pricing import club_provider_specs
    from .settlement import build_provider_shares, aggregate_order_split
    from .staff_grab_level_commission import applies as uses_levels, assign as assign_levels
    from users.models import EscortProfile
    from .models import OrderProvider
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order):
        from .points_checkout import assignment_enabled
        if not assignment_enabled():
            raise ValueError('积分订单的双陪收益尚未接通')
    if team.status == 'WITHDRAWN':
        raise GrabAdmissionError('首轮队伍已在最终分配前退出')
    ids = [team.captain_id, team.partner_id]
    lock_provider_dispatch(ids)
    profiles = {p.account_id: p for p in EscortProfile.objects.select_for_update().select_related('account', 'user')
                .filter(account_id__in=ids).order_by('account_id', 'pk')}
    if len(profiles) != 2:
        raise ValueError('陪玩资料不存在')
    for account_id in sorted(ids):
        check_candidate(state.round.pool_id, account_id, round_id=state.round_id,
                        locked_profile=profiles[account_id])
    people = [profiles[pk] for pk in ids]
    personal_evidence = None
    level_order = uses_levels(order)
    if level_order:
        shares = split = None
    elif (order.commission_allocation_pending or
            (not order.in_service_at and (order.game_commission_snapshot or {}).get('personal_rules'))):
        from .delta_personal_commission import pending_assignment_terms
        shares, split, personal_evidence = pending_assignment_terms(order, people, allow_reassignment=True)
    else:
        specs = club_provider_specs(order, people, order.amount)
        if specs is None:
            specs = [{'commission_rate': order.commission_rate} for _ in people]
        shares = build_provider_shares(order.amount, specs)
        split = aggregate_order_split(order.amount, shares, order=order)

    def assign(current):
        seat_shares, order_split = assign_levels(current, people) if level_order else (shares, split)
        current.provider, current.provider_account = people[0].user, people[0].account
        current.provider_name_snapshot = people[0].display_name or people[0].account.nickname
        current.escort_mode = Order.EscortMode.DOUBLE
        current.commission_rate, current.provider_income = order_split.commission_rate, order_split.provider_income
        current.inviter_commission, current.shop_income = order_split.inviter_commission, order_split.shop_income
        if personal_evidence is not None:
            current.commission_allocation_pending = False
            current.game_commission_snapshot = personal_evidence[0]
        for index, (profile, share) in enumerate(zip(people, seat_shares, strict=True)):
            OrderProvider.create_from_share(current, profile.user, profile.account, share,
                name=profile.display_name, snapshots=personal_evidence, index=index)
        from .precise_settlement import capture_grab_winner
        capture_grab_winner(current, state.round)
        current.requires_boss_selection = True
        from wallet.refund_recovery_order import enabled as recovery_enabled, reserve_many
        if recovery_enabled():
            reserve_many(people, current)
        mark_escort_busy(provider_ids=[p.user_id for p in people], account_ids=ids)
    assigned = transition(order.pk, Order.Status.GRABBED, operator=people[0].user,
        operator_account=people[0].account, side_effect=assign,
        update_fields=['provider', 'provider_account', 'provider_name_snapshot', 'escort_mode', 'requires_boss_selection', 'commission_rate',
                       'provider_income', 'inviter_commission', 'shop_income', 'commission_allocation_pending',
                       'game_commission_snapshot'], dispatch_account_ids=ids)
    state.status, state.winner = 'ASSIGNED', team
    state.save(update_fields=['status', 'winner', 'updated_at'])
    return assigned


def _notify_result(order, state, teams, *, winner=None, reopened=False):
    from site_messages.grab_cycle import schedule, team_cycle
    recovery = (getattr(settings, 'GRAB_RESULT_NOTICE_RECOVERY_ENABLED', False)
                and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))
    intents = []
    for team in teams:
        won = bool(winner and team.pk == winner.pk)
        title = '抢单需重新参加' if reopened else ('抢单成功' if won else '本次未抢到订单')
        preview = (f'「{order.service_name_snapshot}」抢单窗口已重新开放' if reopened
                   else f'「{order.service_name_snapshot}」抢单结果已公布')
        for account_id in (team.captain_id, team.partner_id):
            cycle = team_cycle(team, account_id)
            if recovery:
                intents.append({'account_id': account_id, 'business_cycle': cycle, 'account_type': 'PROVIDER',
                                'team_id': team.pk, 'title': title, 'preview': preview, 'assignment_alert': won})
            else:
                schedule(account_id=account_id, cycle=cycle, title=title, preview=preview,
                         order_id=order.pk, assignment_alert=won, strict_cycle=True)
    if winner:
        if recovery:
            intents.append({'account_id': order.customer_account_id, 'user_id': order.customer_id,
                            'business_cycle': order.business_cycle, 'account_type': 'BOSS',
                            'title': '陪玩已接单', 'preview': f'你的「{order.service_name_snapshot}」已有陪玩接单',
                            'assignment_alert': False})
        else:
            schedule(account_id=order.customer_account_id, recipient_id=order.customer_id, cycle=order.business_cycle,
                     title='陪玩已接单', preview=f'你的「{order.service_name_snapshot}」已有陪玩接单',
                     order_id=order.pk, strict_cycle=True)
    if recovery and intents:
        state.notification_intents = intents
        state.save(update_fields=['notification_intents'])
        from site_messages.grab_result_notice import schedule as schedule_recovery
        schedule_recovery(state.pk, team=True)


def resolve(order_id, *, _cancel_only=False, expected_round_id=None):
    from .grab_round_resolution import resolve_round
    return resolve_round(order_id, team=True, _cancel_only=_cancel_only, expected_round_id=expected_round_id)


def apply_withdrawals(state, ready):
    from .grab_team_draft import withdraw_with_receipt
    for row in ready:
        if row.kind != 'WITHDRAW':
            continue
        team_id = row.payload.get('team_id')
        if OrderGrabTeamDraft.objects.filter(pk=team_id, round=state.round,
                                             withdrawal_receipt=row, status='WITHDRAWN').exists():
            continue
        try:
            withdraw_with_receipt(state.round_id, team_id, row.pk)
        except ValueError:
            return False
    return True


def allocate_locked(order, state, receipts, window):
    from .grab_receipt_probe import _db_clock, _effective_state, compare_candidate_bounds
    from .grab_bound_ranking import preview
    from .grab_admission import GrabAdmissionError
    from .grab_round_resolution import cancel_round, disqualified_winner
    from .notifier import notify_order_update

    lifecycle = window.lifecycle
    from django.db.models import Prefetch, Q
    from .models import OrderGrabTeamDraftMember, OrderGrabReceiptPassEvidence
    team_status = Q(status='UNVERIFIED')
    if state.status == 'OPEN':
        team_status |= Q(status='WITHDRAWN', withdrawal_receipt__round_phase='PARKED')
    # Prefetches are separate SELECTs; make each a current read as well,
    # under the already held order and receipt locks.
    current_evidence = OrderGrabReceiptPassEvidence.objects.select_for_update().select_related('receipt')
    current_members = OrderGrabTeamDraftMember.objects.select_for_update().prefetch_related(
        Prefetch('receipt_pass_evidence', queryset=current_evidence))
    teams = list(OrderGrabTeamDraft.objects.select_for_update().filter(team_status, round=state.round)
                 .prefetch_related(Prefetch('members', queryset=current_members)).order_by('pk'))
    eligible = []
    for team in teams:
        members = {member.account_id: member for member in team.members.all()}
        if set(members) != {team.captain_id, team.partner_id}:
            if lifecycle:
                return 'WAIT_LIFECYCLE_FACTS'
            continue
        evidence = [members[pk].receipt_pass_evidence for pk in (team.captain_id, team.partner_id)]
        if not all(evidence):
            # An incomplete invitation may have been withdrawn after the
            # OPEN seal; it never became a first-window candidate.
            if team.status == 'WITHDRAWN':
                continue
            if lifecycle:
                return 'WAIT_LIFECYCLE_FACTS'
            continue
        first, second = [item.receipt for item in evidence]
        if (second.round_phase == state.status and _effective_state(first, evidence[0]) == 'BEFORE'
                and _effective_state(second, evidence[1]) == 'BEFORE'):
            eligible.append((team, second))
    if not eligible:
        if state.status == 'OPEN' and any(
                row.round_phase == 'PARKED' and row.kind == 'CONFIRM'
                and _effective_state(row, getattr(row, 'pass_evidence', None)) in ('BEFORE', 'PENDING', 'REVIEW')
                for row in receipts):
            state.status = 'PARKED'
            state.save(update_fields=['status', 'updated_at'])
            transaction.on_commit(lambda: enqueue(order.pk), robust=True)
            return 'PARKED'
        if window.earliest >= window.total_upper:
            return cancel_round(order, state)
        if state.status == 'OPEN':
            state.status = 'PARKED'
            state.save(update_fields=['status', 'updated_at'])
        return 'PARKED'
    if lifecycle:
        from .grab_receipt_probe import actor_membership_evidence_present, locked_actor_membership_matches
        eligible_membership = {}
        for team, _ in eligible:
            valid_membership = True
            for member in team.members.all():
                evidence = member.receipt_pass_evidence
                receipt = evidence.receipt if evidence else None
                expected_kind = 'INVITE' if member.account_id == team.captain_id else 'CONFIRM'
                expected_payload = ({'partner_id': team.partner_id} if expected_kind == 'INVITE'
                                    else {'team_id': team.pk})
                if (not receipt or receipt.actor_id != member.account_id or receipt.round_id != state.round_id
                        or receipt.kind != expected_kind or receipt.payload != expected_payload
                        or not actor_membership_evidence_present(receipt)):
                    return 'WAIT_LIFECYCLE_FACTS'
                valid_membership = locked_actor_membership_matches(receipt) and valid_membership
            eligible_membership[team.pk] = valid_membership
    if state.status == 'OPEN':
        from .grab_metric_snapshot import MetricSnapshotUnavailable
        from .grab_bound_ranking import snapshot_data
        try:
            result = preview(state.round_id, [team.pk for team, _ in eligible])
        except MetricSnapshotUnavailable:
            return 'WAIT_METRIC_SNAPSHOT_RETRY'
        if result.status != 'POTENTIAL_WINNER':
            from .grab_review import mark_round_review
            mark_round_review(state, '候选排序时间或指标待核对')
            return 'REVIEW'
        chosen = next(team for team, _ in eligible if team.pk == result.winner_id)
        state.ranking_snapshot = snapshot_data(result)
        state.save(update_fields=['ranking_snapshot', 'updated_at'])
        try:
            if lifecycle and not eligible_membership[chosen.pk]:
                raise GrabAdmissionError('陪玩门店成员身份已变化')
            assigned = _assign(order, state, chosen)
        except GrabAdmissionError:
            outcome = disqualified_winner(order, state, window)
            if outcome == 'REOPENED':
                _notify_result(order, state, [team for team, _ in eligible], reopened=True)
            return outcome
        except ValueError as exc:
            from .grab_review import mark_round_review
            mark_round_review(state, str(exc)[:255])
            return 'REVIEW'
    else:
        from .services import lock_provider_dispatch
        from .grab_parked_eligibility import reason as parked_ineligibility
        from users.models import EscortProfile
        ids = sorted({account_id for team, _ in eligible for account_id in (team.captain_id, team.partner_id)})
        lock_provider_dispatch(ids)
        profiles = {profile.account_id: profile for profile in
                    EscortProfile.objects.select_for_update().select_related('account', 'user')
                    .filter(account_id__in=ids).order_by('account_id', 'pk')}
        for candidate in list(eligible):
            team, _ = candidate
            if any(account_id not in profiles for account_id in (team.captain_id, team.partner_id)):
                continue  # Missing facts remain for the existing review path.
            try:
                why = next((value for account_id in sorted((team.captain_id, team.partner_id))
                            if (value := parked_ineligibility(profiles[account_id], membership_valid=(
                                eligible_membership[team.pk] if lifecycle else True)))), '')
            except ValueError as exc:
                from .grab_review import mark_round_review
                mark_round_review(state, str(exc))
                return 'REVIEW'
            if why:
                team.occupied_seats.all().delete()
                team.status, team.disqualification_reason = 'DISQUALIFIED', why[:255]
                team.save(update_fields=['status', 'disqualification_reason', 'updated_at'])
                eligible.remove(candidate)
                from site_messages.grab_disqualification_notice import record_team
                record_team(order, team)
        while eligible:
            winner = eligible[0]
            for candidate in eligible[1:]:
                comparison = compare_candidate_bounds(winner[1].pk, candidate[1].pk)
                if comparison == 'REVIEW':
                    from .grab_review import mark_round_review
                    mark_round_review(state, '留池队伍提交时间待核对')
                    return 'REVIEW'
                if comparison == 'SECOND_EARLIER':
                    winner = candidate
            chosen = winner[0]
            try:
                if lifecycle and not eligible_membership[chosen.pk]:
                    raise GrabAdmissionError('陪玩门店成员身份已变化')
                assigned = _assign(order, state, chosen)
                break
            except GrabAdmissionError as exc:
                chosen.occupied_seats.all().delete()
                chosen.status, chosen.disqualification_reason = 'DISQUALIFIED', str(exc)[:255]
                chosen.save(update_fields=['status', 'disqualification_reason', 'updated_at'])
                from site_messages.grab_disqualification_notice import record_team
                record_team(order, chosen)
                eligible.remove(winner)
            except ValueError as exc:
                from .grab_review import mark_round_review
                mark_round_review(state, str(exc)[:255])
                return 'REVIEW'
        else:
            now, precision, _ = _db_clock()
            if now - timedelta(microseconds=precision) < window.total_upper:
                return 'PARKED'
            return cancel_round(order, state)
    _notify_result(order, state, [team for team, _ in eligible], winner=chosen)
    transaction.on_commit(lambda: notify_order_update(assigned))
    return 'ASSIGNED'
