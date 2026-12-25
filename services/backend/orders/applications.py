from datetime import timedelta
from contextlib import ExitStack
from stores.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Value, prefetch_related_objects
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.provider_lifecycle import ProviderLifecycleError
from users.models import EscortProfile
from .models import Order, OrderApplication, OrderProvider
from .notice_text import service_arrangement_hint
from .services import count_capacity_orders, ensure_provider_dispatch_locks, lock_provider_dispatch, mark_escort_busy, sync_single_provider_share
from .state_machine import transition, IllegalTransitionError
from .notifier import notify_order_update
from .team_rules import required_team_size, team_size_error
from .capacity import current_capacity_limit
from django.conf import settings
from common.api_envelope import error_from_status

class ApplicationError(ValueError):
    pass


def _capture_lifecycle_accounts(ids, *, actor=None):
    """Capture membership cycles before taking the order or funding locks."""
    if not getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        return None
    ids = {pk for pk in ids if pk is not None}
    accounts = {account.pk: account for account in ClubAccount.objects.filter(
        pk__in=ids, account_type=ClubAccount.AccountType.PROVIDER)}
    if set(accounts) != ids:
        raise ApplicationError('陪玩账号已变化，请刷新后重试')
    if actor and actor.pk in accounts:
        accounts[actor.pk] = actor
    from club_accounts.provider_lifecycle import ensure_provider_lifecycle
    for account in sorted(accounts.values(), key=lambda row: row.pk):
        ensure_provider_lifecycle(account)
    return list(accounts.values())


def _lock_lifecycle_accounts(accounts):
    if accounts is not None:
        from club_accounts.provider_lifecycle import lock_provider_operations
        lock_provider_operations(accounts)


def _validate_lifecycle_accounts(accounts, ids, *, active=True):
    if accounts is None:
        return
    if {account.pk for account in accounts} != {pk for pk in ids if pk is not None}:
        raise ApplicationError('报名队伍已变化，请刷新后重试')
    if active:
        from club_accounts.provider_lifecycle import provider_membership_current
        if not all(provider_membership_current(account) for account in accounts):
            raise ApplicationError('陪玩门店身份已变化，请重新报名')

def _validate_application_cycles(row, accounts):
    if accounts is None:
        return
    cycles = {account.pk: account.business_cycle for account in accounts}
    if (cycles.get(row.applicant_id) != row.applicant_business_cycle
            or not row.applicant_business_cycle
            or (row.partner_id and (not row.partner_business_cycle
                or cycles.get(row.partner_id) != row.partner_business_cycle))):
        raise ApplicationError('报名人员身份已变化，请重新报名')


def audition_recordings_required(order):
    if not (order and order.dispatch_route == Order.DispatchRoute.PUBLIC and order.requires_boss_selection
            and not order.is_gift_snapshot and not order.source_order_id):
        return False
    # The same flag also enables two-person evidence after automatic or
    # directly specified assignment. Those assignments are not auditions.
    from .models import OrderGrabPoolOpeningIntent, OrderGrabPoolSnapshot
    other_assignment = getattr(order, '_pool_other_assignment', None)
    if other_assignment is None:
        other_assignment = (OrderGrabPoolOpeningIntent.objects.filter(order=order).exists()
            or OrderGrabPoolSnapshot.objects.filter(order=order).exists()
            or order.status_logs.filter(action='ASSIGN', reason='老板指定陪玩').exists())
    if other_assignment:
        return False
    if order.status == Order.Status.PENDING:
        # In a newly created public order this saved flag represents the
        # buyer's explicit BOSS_SELECT choice before any candidate exists.
        return True
    return OrderApplication.objects.filter(order=order).exists()

def _enter_assignment_scope(stack, order):
    from .points_service_payment import needs_integrated_processing
    from .points_business_access import permits, service_order
    if (needs_integrated_processing(order)
            and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
            and not permits(order, phase='assignment', kind='service')):
        from rest_framework.exceptions import ValidationError
        try:
            stack.enter_context(service_order(order.pk, phase='assignment'))
        except ValidationError as exc:
            raise ApplicationError('积分订单资金凭证或派单状态待核对') from exc


def public_order(order):
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order):
        from .points_checkout import assignment_enabled
        from .points_business_access import configured, permits
        if configured() and assignment_enabled() and not (permits(order, phase='assignment', kind='service')
                or permits(order, phase='checkout', kind='service')):
            raise ApplicationError('积分派单上下文与订单不一致')
        if not assignment_enabled():
            if getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is not True:
                raise ApplicationError('积分订单派单尚未接通')
            with transaction.atomic(), ExitStack() as stack:
                _enter_assignment_scope(stack, order)
                return public_order(order)
    check_application_intake(order)


def _direct_payment_evidence_pending(order):
    from .direct_payment_models import DirectPaymentIntent
    from .direct_payment_quote import quote_matches_intent
    intent = DirectPaymentIntent.objects.filter(order=order).first()
    return bool(intent and (intent.status != DirectPaymentIntent.Status.PAID or not quote_matches_intent(intent, order)))


def _registration_closed(order):
    return bool(order.status != Order.Status.PENDING or order.dispatch_route != Order.DispatchRoute.PUBLIC or not order.requires_boss_selection
        or order.provider_id or order.provider_account_id or order.source_order_id
        or order.payment_status != Order.PaymentStatus.PAID
        or order.is_gift_snapshot
        or (order.auto_cancel_at and order.auto_cancel_at <= timezone.now()))


def application_intake_open(order):
    """Single source for the intake guard and the read-only registration flag."""
    return not _direct_payment_evidence_pending(order) and not _registration_closed(order)


def application_registration_ended(order):
    """Read-only counterpart of check_application_intake.

    List views call this once per order and pass the result into
    `application_data`, so the direct payment lookup must not repeat per row.
    """
    if order is None:
        return False
    return not application_intake_open(order)


def check_application_intake(order):
    """Check order state and direct payment evidence without entering an assignment scope."""
    if _direct_payment_evidence_pending(order):
        raise ApplicationError('支付证据待核对，订单暂停报名')
    if _registration_closed(order):
        raise ApplicationError('订单已结束报名，请刷新订单')

def eligible(order, account, *, visibility=True, profile=None, active_count=None, club_rules_enabled=None, visibility_delay=None, capacity_limit=None,
             deposit_required_override=None, refund_deficits=None, roster_recruitment_error=None):
    if profile is None:
        profile = EscortProfile.objects.select_related('account','user','level').prefetch_related('qualifications__game_category','service_items__game_category').filter(account=account).first()
    if account.account_type != ClubAccount.AccountType.PROVIDER or not profile:
        raise ApplicationError('陪玩资料不存在')
    from .paid_service_scope import acceptance_error
    reason = acceptance_error(profile, order, club_rules_enabled=club_rules_enabled,
                              deposit_required_override=deposit_required_override, refund_deficits=refund_deficits,
                              roster_recruitment_error=roster_recruitment_error)
    if reason:
        raise ApplicationError(reason)
    if (order.game_commission_snapshot or {}).get('personal_rules'):
        from .delta_personal_commission import resolve_order_candidate
        try:
            resolve_order_candidate(order, profile)
        except ValueError as exc:
            raise ApplicationError(str(exc)) from exc
    limit = current_capacity_limit() if capacity_limit is None else capacity_limit
    if (count_capacity_orders(account) if active_count is None else active_count) >= limit:
        raise ApplicationError('陪玩接单名额已满，请重新选择')
    delay = profile.order_visibility_delay_seconds if visibility and visibility_delay is None else visibility_delay
    if visibility and timezone.now() < (order.pool_entered_at or order.created_at) + timedelta(seconds=delay):
        raise ApplicationError('当前通行证尚未到抢单时间')
    return profile

def member_data(account,order=None, *, profiles=None):
    from stores.display import provider_display_name
    profile = profiles.get(account.pk) if profiles is not None else getattr(account, 'escort_profile', None)
    level = profile.level if profile else None
    from users.qualifications import service_requirement,matching_qualification,grade_options,GRADES
    requirement=service_requirement(order) if order else None
    qualification=matching_qualification(profile,requirement) if profile and requirement else None
    grade_name=GRADES[qualification.grade] if qualification else (level.name if level and level.is_active else '未定级')
    rank=grade_options(qualification.provider_kind,qualification.platform,qualification.security_level).index(qualification.grade) if qualification else (profile.level_rank if profile else -1)
    nickname = profile.display_name if profile else account.nickname
    return {'id': account.pk, 'nickname': nickname, 'display_name': provider_display_name(nickname),
            'level': grade_name,
            'level_rank': rank,
            'pass_tier': profile.active_pass_tier if profile else '',
            'avatar_url': account.avatar_url or ''}

def application_data(row,order=None, *, profiles=None, request=None, recordings_required=None, voice_urls=None, registration_ended=None):
    members = [member_data(row.applicant,order,profiles=profiles)] + ([member_data(row.partner,order,profiles=profiles)] if row.partner_id else [])
    voices = None
    unavailable = set()
    if request:
        from common.private_media import private_media_url
        from users.voice_availability import recording_available
        voices = {voice.owner_id: voice for voice in row.voices.all()}
        for member in members:
            voice = voices.get(member['id'])
            if voice and not recording_available(voice.recording):
                unavailable.add(member['id'])
            if voice and member['id'] not in unavailable:
                url = (voice_urls.get(voice.pk, '') if voice_urls is not None
                       else private_media_url(request, voice.recording.audio, application_voice=voice))
            else:
                url = ''
            member['recording'] = ({'id': voice.recording_id, 'title': voice.recording.title,
                'duration_ms': voice.recording.duration_ms, 'audio_url': url} if url else None)
    if recordings_required is None:
        recordings_required = audition_recordings_required(order or row.order)
    if recordings_required:
        if voices is None:
            from users.voice_availability import recording_available
            voices = {voice.owner_id: voice for voice in row.voices.select_related('recording')}
            unavailable = {owner for owner, voice in voices.items() if not recording_available(voice.recording)}
        voice_owners = set(voices)
        complete = {row.applicant_id} | ({row.partner_id} if row.partner_id else set())
        audio_ready = complete.issubset(voice_owners) and not bool(complete & unavailable)
    else:
        audio_ready = True
    if registration_ended is None:
        registration_ended = application_registration_ended(order or row.order)
    return {'id': row.pk, 'team_size': len(members), 'members': members,
            'partner_confirmed': row.partner_confirmed, 'status': row.status,
            'registration_ended': registration_ended,
            'my_recording_submitted': bool(voices is not None and getattr(request, 'account', None)
                and request.account.pk in voices),
            'my_recording_unavailable': bool(getattr(request, 'account', None) and request.account.pk in unavailable),
            'ready': row.status == 'PENDING' and (not row.partner_id or row.partner_confirmed) and audio_ready,
            'not_ready_reason': ('报名录音暂不可用，请联系陪玩撤回后重新报名' if unavailable else '等待陪玩提交试音录音') if not audio_ready else '',
            'created_at': row.created_at}


def attach_voice(row, account, recording_id):
    from users.models import VoiceRecording
    from .applications_models import OrderApplicationVoice
    if recording_id is None:
        if audition_recordings_required(row.order):
            raise ApplicationError('请选择本人录音后提交')
        return False
    if type(recording_id) is not int or recording_id <= 0:
        raise ApplicationError('录音选择无效')
    existing = OrderApplicationVoice.objects.filter(application=row, owner=account).first()
    if existing:
        if existing.recording_id != recording_id:
            raise ApplicationError('报名录音已提交，请先撤回后重新报名')
        return False
    recording = VoiceRecording.objects.select_for_update().filter(pk=recording_id, owner=account, deleted_at__isnull=True).first()
    if recording is None:
        raise ApplicationError('录音不存在或已移除，请重新选择')
    from users.voice_availability import recording_available
    if not recording_available(recording, verify_content=True):
        raise ApplicationError('录音暂不可用，请选择其他录音或重新上传')
    OrderApplicationVoice.objects.create(application=row, owner=account, recording=recording)
    return True


def _application_notice_safe(*, recipient_account_id, recipient_business_cycle, recipient_id=None,
                             require_cycle=True, title, preview='', msg_type='ORDER', action_url='',
                             related_order_id=None, assignment_alert=False):
    """Fail visibly when a real application recipient cycle cannot be proved."""
    from site_messages.utils import create_cycle_message
    message = create_cycle_message(recipient_account_id=recipient_account_id, recipient_id=recipient_id,
        recipient_business_cycle=recipient_business_cycle, title=title, preview=preview, msg_type=msg_type,
        action_url=action_url or (f'/pages/orderList/index?orderId={related_order_id}' if related_order_id else ''),
        related_order_id=related_order_id, assignment_alert=assignment_alert)
    if message is None:
        import logging
        logging.getLogger(__name__).warning('订单试音通知未投递，收件人或原周期待核对 order=%s account=%s',
                                            related_order_id, recipient_account_id)


def notify_audition_boss_ready(application, *, changed):
    """Notify once when real confirmations and the required recordings exist."""
    order = application.order
    if not changed or not audition_recordings_required(order) or not application_data(application, order)['ready']:
        return
    if not order.customer_account_id:
        import logging
        logging.getLogger(__name__).warning('试音报名通知老板来源待核对 order=%s application=%s', order.pk, application.pk)
        return
    title = '试音报名已就绪'
    preview = f'「{order.service_name_snapshot}」有报名已提交所需录音，可查看并选择陪玩'
    from site_messages.order_application_notice import enabled, record
    if enabled():
        record(application, order.customer_account_id, 'BOSS_READY', title=title, preview=preview,
               action_url=f'/pages/orderList/index?orderId={order.pk}')
    else:
        cycle = order.business_cycle
        transaction.on_commit(lambda: _application_notice_safe(recipient_id=order.customer_id,
            recipient_account_id=order.customer_account_id, recipient_business_cycle=cycle, require_cycle=True,
            title=title, preview=preview, msg_type='ORDER', related_order_id=order.pk), robust=True)

def participant_acceptance_reason(order, row, account):
    """Only disclose the requesting participant's own acceptance reason."""
    members = [row.applicant] + ([row.partner] if row.partner_id else [])
    members.sort(key=lambda member: member.pk != account.pk)
    for member in members:
        try:
            eligible(order, member)
        except ApplicationError as exc:
            return (str(exc) if member.pk == account.pk else
                    '队友当前暂不符合接单条件，请与队友确认或联系客服。')
    return ''

def application_rows(order):
    return order.application_list if hasattr(order,'application_list') else order.applications.select_related(
        'applicant__escort_profile__level', 'partner__escort_profile__level').prefetch_related('voices__recording')

def selected_audition_applications_data(order, request):
    rows = (order.applications.filter(status=OrderApplication.Status.SELECTED, voices__isnull=False).distinct()
            .select_related('applicant__escort_profile__level', 'partner__escort_profile__level')
            .prefetch_related('voices__recording'))
    result = []
    registration_ended = application_registration_ended(order) if rows else False
    for row in rows:
        data = application_data(row, order, request=request, registration_ended=registration_ended)
        if any(member.get('recording') for member in data['members']):
            result.append(data)
    return result

def applications_data(order, request, *, validate_readiness=False):
    if not request or not getattr(request, 'account', None):
        return []
    account = request.account
    if account.pk != order.customer_account_id:
        return []
    applications = [row for row in application_rows(order) if row.status == 'PENDING']
    readiness = {}
    profiles = None
    if validate_readiness and applications:
        from .services import ACTIVE_ORDER_STATUSES
        from wallet.club_rules import club_income_rules_enabled
        from wallet.models import get_pass_delay_seconds
        accounts = {member.pk: member for row in applications
                    for member in ([row.applicant] + ([row.partner] if row.partner_id else []))}
        profiles = {profile.account_id: profile for profile in EscortProfile.objects.filter(account_id__in=accounts)
                    .select_related('account', 'user', 'level')
                    .prefetch_related('qualifications__game_category', 'service_items__game_category', 'user__schedules')}
        from users.recruitment_eligibility import roster_recruitment_errors
        recruitment_errors = roster_recruitment_errors([profile.account for profile in profiles.values()])
        active = {account_id: set() for account_id in accounts}
        for account_id, order_id in Order.objects.filter(provider_account_id__in=accounts, status__in=ACTIVE_ORDER_STATUSES).exclude(
                status='GRABBED', reservation__status='CONVERTED').values_list('provider_account_id', 'pk'):
            active[account_id].add(order_id)
        for account_id, order_id in OrderProvider.objects.filter(provider_account_id__in=accounts,
                order__status__in=ACTIVE_ORDER_STATUSES, released_at__isnull=True,
                settled_at__isnull=True).exclude(order__status='GRABBED', order__reservation__status='CONVERTED').values_list('provider_account_id', 'order_id'):
            active[account_id].add(order_id)
        rules_enabled = club_income_rules_enabled()
        capacity_limit = current_capacity_limit()
        cash_target = None
        if any(profile.deposit_mode != 'EARNINGS' for profile in profiles.values()):
            from wallet.club_rules import deposit_target
            cash_target = deposit_target('CASH')
        tiers = {account_id: profile.active_pass_tier for account_id, profile in profiles.items()}
        delays = {tier: get_pass_delay_seconds(tier) for tier in set(tiers.values())}
        for account_id, member in accounts.items():
            profile = profiles.get(account_id)
            if profile is None:
                readiness[account_id] = '陪玩资料不存在'
                continue
            try:
                eligible(order, member, profile=profile, active_count=len(active[account_id]),
                         club_rules_enabled=rules_enabled, visibility_delay=delays[tiers[account_id]],
                         capacity_limit=capacity_limit, deposit_required_override=cash_target,
                         roster_recruitment_error=recruitment_errors.get(account_id))
                readiness[account_id] = ''
            except ApplicationError as exc:
                readiness[account_id] = str(exc)
    recordings_required = audition_recordings_required(order) if applications else None
    voice_urls = {}
    if applications:
        all_voices = [voice for application in applications for voice in application.voices.all()]
        if all_voices:
            from common.private_media import pending_application_voice_urls
            voice_urls = pending_application_voice_urls(request, all_voices)
    rows = []
    registration_ended = application_registration_ended(order) if applications else False
    for application in applications:
        data = application_data(application, order, profiles=profiles, request=request,
                                voice_urls=voice_urls, recordings_required=recordings_required,
                                registration_ended=registration_ended)
        if validate_readiness and data['ready']:
            members = [application.applicant] + ([application.partner] if application.partner_id else [])
            for member, member_details in zip(members, data['members']):
                if readiness[member.pk]:
                    data['ready'] = False
                    data['not_ready_reason'] = f"{member_details['nickname'] or '陪玩'}：{readiness[member.pk]}"
                    break
        rows.append(data)
    # 组队先比较最低等级，再比较最高等级；一人按本人等级。相同等级保持报名顺序。
    rows.sort(key=lambda row: (-min(m['level_rank'] for m in row['members']), -max(m['level_rank'] for m in row['members']), row['id']))
    return rows

def my_applications_data(order, request):
    if not request or not getattr(request, 'account', None) or request.account.account_type != 'PROVIDER':
        return []
    # The order overview shows each applicant's current round. Historical
    # invitations remain available by their own immutable application ID.
    latest = {}
    for row in application_rows(order):
        previous = latest.get(row.applicant_id)
        if previous is None or (row.created_at, row.pk) > (previous.created_at, previous.pk):
            latest[row.applicant_id] = row
    rows = [row for row in latest.values() if request.account.pk in (row.applicant_id, row.partner_id)]
    rows.sort(key=lambda row: (row.status != 'PENDING', row.created_at, row.pk))
    registration_ended = application_registration_ended(order) if rows else False
    return [dict(application_data(row, order, request=request, registration_ended=registration_ended),
                 is_partner=row.partner_id == request.account.pk) for row in rows]

def response_order(order, request, msg):
    from .serializers import OrderSerializer
    return Response({'code': 0, 'msg': msg, 'data': OrderSerializer(order, context={
        'request': request, '_provider_pool_view': request.account.account_type == 'PROVIDER',
    }).data})


def notify_cancelled_applicants(order):
    """Notify each pending applicant once, with a link to their own record."""
    from site_messages.order_application_notice import enabled, record
    if enabled():
        from site_messages.models import Message, OrderApplicationNotice
        # Messages already created for pending invitations must no longer ask
        # their recipients to act on a cancelled order. Intent delivery takes
        # the same order lock, so no concurrent creation can escape this update.
        previous = OrderApplicationNotice.objects.filter(application__order=order,
            application__status='PENDING', kind__in=('INVITE', 'CONFIRM'), message__isnull=False)
        for kind, title in (('INVITE', '组队邀请已结束'), ('CONFIRM', '组队报名已结束')):
            ids = previous.filter(kind=kind).values_list('message_id', flat=True)
            Message.objects.filter(pk__in=ids).update(title=title, preview='订单已取消，本次报名结束。')
        recipients = set()
        for application in order.applications.filter(status='PENDING').order_by('pk'):
            for account_id, cycle in ((application.applicant_id, application.applicant_business_cycle),
                                      (application.partner_id, application.partner_business_cycle)):
                if account_id and (account_id, cycle) not in recipients:
                    recipients.add((account_id, cycle))
                    record(application, account_id, 'CANCELLED', title='报名订单已取消',
                        preview=f'订单「{order.order_no}」已取消，本次报名结束。',
                        action_url=f'/pages/orders/index?application_id={application.pk}')
        return
    from club_accounts.models import LegacyAccountMap
    applications = list(order.applications.filter(status='PENDING').values_list(
        'pk', 'applicant_id', 'partner_id', 'applicant_business_cycle', 'partner_business_cycle'))
    recipients = {}
    for application_id, applicant_id, partner_id, applicant_cycle, partner_cycle in applications:
        for account_id, cycle in ((applicant_id, applicant_cycle), (partner_id, partner_cycle)):
            if account_id:
                recipients.setdefault(account_id, (application_id, cycle))
    legacy = dict(LegacyAccountMap.objects.filter(account_id__in=recipients).values_list('account_id', 'legacy_user_id'))
    for account_id, (application_id, cycle) in recipients.items():
        user_id = legacy.get(account_id)
        transaction.on_commit(lambda user_id=user_id, account_id=account_id, application_id=application_id, cycle=cycle:
            _application_notice_safe(recipient_id=user_id, recipient_account_id=account_id, title='报名订单已取消',
                recipient_business_cycle=cycle, require_cycle=True,
                preview=f'订单「{order.order_no}」已取消，本次报名结束。', msg_type='ORDER',
                related_order_id=order.pk, action_url=f'/pages/orders/index?application_id={application_id}'))


def notify_unselected_applicants(order, applications, selected_accounts):
    """Let the other applicants revisit their own outcome after selection."""
    from club_accounts.models import LegacyAccountMap
    recipients = {}
    for application_id, applicant_id, partner_id in applications:
        source = order.applications.filter(pk=application_id).values(
            'applicant_business_cycle', 'partner_business_cycle').first()
        for account_id in (applicant_id, partner_id):
            if account_id and account_id not in selected_accounts:
                cycle = (source['applicant_business_cycle'] if account_id == applicant_id else
                         source['partner_business_cycle']) if source else None
                recipients.setdefault(account_id, (application_id, cycle))
    legacy = dict(LegacyAccountMap.objects.filter(account_id__in=recipients).values_list('account_id', 'legacy_user_id'))
    for account_id, (application_id, cycle) in recipients.items():
        user_id = legacy.get(account_id)
        transaction.on_commit(lambda user_id=user_id, account_id=account_id, application_id=application_id, cycle=cycle:
            _application_notice_safe(recipient_id=user_id, recipient_account_id=account_id, title='报名结果已更新',
                recipient_business_cycle=cycle, require_cycle=True,
                preview=f'订单「{order.order_no}」已选择其他陪玩，本次报名结束。', msg_type='ORDER',
                related_order_id=order.pk, action_url=f'/pages/orders/index?application_id={application_id}'))


class MyApplicationDetailView(APIView):
    """Let a member revisit an existing invitation even while absent from the pool."""
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id, application_id):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, '仅陪玩可查看报名')
        row = (OrderApplication.objects.select_related('order', 'applicant', 'partner')
               .filter(order_id=order_id, pk=application_id, status__in=['PENDING', 'SELECTED', 'NOT_SELECTED', 'WITHDRAWN'])
               .filter(Q(applicant=request.account) | Q(partner=request.account))
               .order_by('-pk').first())
        if row is None:
            return error_from_status(404, '报名不存在或已处理')
        order = row.order
        if row.status == 'WITHDRAWN':
            from .serializers import OrderSerializer
            return Response({'code': 0, 'data': {
                'order': OrderSerializer(order, context={'request': request}).data,
                'application': dict(application_data(row, order, request=request), is_partner=row.partner_id == request.account.pk),
                'can_confirm': False, 'confirm_reason': '', 'closed_reason': '报名已撤回。',
            }})
        if row.status == 'SELECTED':
            from .serializers import OrderSerializer
            if order.status == Order.Status.PENDING:
                closed_reason = '本次报名曾被选中，订单已回到待接单池。'
            elif order.status == Order.Status.CANCELLED:
                closed_reason = '本次报名曾被选中，订单已取消。'
            elif order.applications.filter(status='SELECTED').order_by('-pk').values_list('pk', flat=True).first() != row.pk:
                closed_reason = '本次报名曾被选中，订单已有新的服务安排。'
            else:
                # A staff transfer changes the active team without creating a
                # new selection. Keep the old application but describe the
                # current arrangement using its actual participants.
                from club_accounts.models import LegacyAccountMap
                active = list(order.providers.filter(released_at__isnull=True).values_list('provider_account_id', 'provider_id'))
                if order.provider_account_id or order.provider_id:
                    active.append((order.provider_account_id, order.provider_id))
                missing = {legacy_id for account_id, legacy_id in active if not account_id and legacy_id}
                legacy_accounts = dict(LegacyAccountMap.objects.filter(legacy_user_id__in=missing).values_list('legacy_user_id', 'account_id'))
                accounts = [account_id or legacy_accounts.get(legacy_id) for account_id, legacy_id in active]
                selected = {row.applicant_id} | ({row.partner_id} if row.partner_id else set())
                changed = bool(accounts) and all(accounts) and set(accounts) != selected
                closed_reason = ('本次报名曾被选中，当前服务人员已调整。' if changed
                                 else '本次报名已选中，请查看订单状态。')
            return Response({'code': 0, 'data': {
                'order': OrderSerializer(order, context={'request': request}).data,
                'application': dict(application_data(row, order, request=request), is_partner=row.partner_id == request.account.pk),
                'can_confirm': False, 'confirm_reason': '', 'closed_reason': closed_reason,
            }})
        if row.status == 'NOT_SELECTED':
            from .serializers import OrderSerializer
            closed_reason = ('本次报名未被选中，订单现为待接单状态。' if order.status == Order.Status.PENDING else
                             '本次报名未被选中，订单现已取消。' if order.status == Order.Status.CANCELLED else
                             '订单已选择其他陪玩，本次报名结束。')
            return Response({'code': 0, 'data': {
                'order': OrderSerializer(order, context={'request': request}).data,
                'application': dict(application_data(row, order, request=request), is_partner=row.partner_id == request.account.pk),
                'can_confirm': False, 'confirm_reason': '', 'closed_reason': closed_reason,
            }})
        if order.status == Order.Status.CANCELLED:
            from .serializers import OrderSerializer
            return Response({'code': 0, 'data': {
                'order': OrderSerializer(order, context={'request': request}).data,
                'application': dict(application_data(row, order, request=request), is_partner=row.partner_id == request.account.pk),
                'can_confirm': False, 'confirm_reason': '', 'closed_reason': '订单已取消，本次报名结束。',
            }})
        try:
            public_order(order)
        except ApplicationError as exc:
            return error_from_status(409, str(exc))
        confirm_reason = ''
        if row.partner_id != request.account.pk:
            confirm_reason = '等待队友确认' if row.partner_id and not row.partner_confirmed else ''
        elif not row.partner_confirmed:
            confirm_reason = team_size_error(order, 2) or participant_acceptance_reason(order, row, request.account)
        # Confirmation and current selection eligibility are separate facts.
        # Another member's private acceptance reason is not returned here.
        selectable = None
        selection_reason = ''
        if not row.partner_id or row.partner_confirmed:
            selection_reason = (team_size_error(order, 2 if row.partner_id else 1) or
                                participant_acceptance_reason(order, row, request.account))
            selectable = not selection_reason
        from .serializers import OrderSerializer
        return Response({'code': 0, 'data': {
            'order': OrderSerializer(order, context={'request': request, '_provider_pool_view': True}).data,
            'application': dict(application_data(row, order, request=request), is_partner=row.partner_id == request.account.pk),
            'can_confirm': bool(row.partner_id == request.account.pk and not row.partner_confirmed and not confirm_reason),
            'confirm_reason': confirm_reason, 'selectable': selectable, 'selection_reason': selection_reason,
        }})


class MyApplicationListView(APIView):
    """Resolve older order-only notices without guessing between invitations."""
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, '仅陪玩可查看报名')
        rows = list(OrderApplication.objects.select_related('order', 'applicant', 'partner')
                    .filter(order_id=order_id, status='PENDING')
                    .filter(Q(applicant=request.account) | Q(partner=request.account)).order_by('pk'))
        if rows:
            try:
                public_order(rows[0].order)
            except ApplicationError as exc:
                return error_from_status(409, str(exc))
        registration_ended = application_registration_ended(rows[0].order) if rows else False
        return Response({'code': 0, 'data': {'applications': [
            dict(application_data(row, row.order, request=request, registration_ended=registration_ended),
                 is_partner=row.partner_id == request.account.pk)
            for row in rows
        ]}})


class ProviderApplicationHistoryView(APIView):
    """The provider's own invitations and applications, including closed rounds."""
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, '仅陪玩可查看报名')
        page_value = request.query_params.get('page', '1')
        if not page_value.isascii() or not page_value.isdigit() or int(page_value) < 1:
            return error_from_status(400, '页码须为正整数')
        rows = (OrderApplication.objects.filter(Q(applicant=request.account) | Q(partner=request.account))
                .select_related('order', 'applicant__escort_profile', 'partner__escort_profile')
                .order_by('-created_at', '-pk'))
        total = rows.count()
        page = min(int(page_value), max(1, (total + 19) // 20))
        now = timezone.now()
        def name(account):
            profile = getattr(account, 'escort_profile', None)
            return (profile.display_name if profile else account.nickname) or '陪玩'
        result = []
        for row in rows[(page - 1) * 20:page * 20]:
            order = row.order
            ended = (order.status != Order.Status.PENDING or order.payment_status != Order.PaymentStatus.PAID
                     or order.dispatch_route != Order.DispatchRoute.PUBLIC or not order.requires_boss_selection
                     or order.provider_id or order.provider_account_id or order.source_order_id or order.is_gift_snapshot
                     or (order.auto_cancel_at and order.auto_cancel_at <= now))
            result.append({'id': row.pk, 'order_id': order.pk, 'order_no': order.order_no,
                'service_name': order.service_name_snapshot or '陪玩服务', 'status': row.status,
                'order_status': order.status, 'registration_ended': bool(ended),
                'is_partner': row.partner_id == request.account.pk, 'partner_confirmed': row.partner_confirmed,
                'members': [name(row.applicant)] + ([name(row.partner)] if row.partner_id else []),
                'created_at': row.created_at})
        return Response({'code': 0, 'data': {'list': result, 'page': page, 'page_size': 20, 'total': total}})

class ApplyOrderView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    def post(self, request, order_id, *, recording_id=None, team_size=None, partner_id_override=None, require_audition=False):
        if request.account.account_type != 'PROVIDER':
            return error_from_status(403, '仅陪玩可报名抢单')
        size = team_size if team_size is not None else request.data.get('team_size', 1)
        partner_id = partner_id_override if team_size is not None else request.data.get('partner_id')
        if type(size) is not int or size not in (1,2) or (size == 1 and partner_id is not None) or (size == 2 and (type(partner_id) is not int or partner_id == request.account.pk)):
            return error_from_status(400, '请选择一人报名，或两人报名并指定另一名陪玩')
        try:
            partner = ClubAccount.objects.get(pk=partner_id, account_type='PROVIDER') if size == 2 else None
            lifecycle = _capture_lifecycle_accounts(
                [request.account.pk] + ([partner.pk] if partner else []), actor=request.account)
            ensure_provider_dispatch_locks([request.account.pk] + ([partner.pk] if partner else []))
            with transaction.atomic(), ExitStack() as stack:
                _lock_lifecycle_accounts(lifecycle)
                _validate_lifecycle_accounts(lifecycle, [request.account.pk, partner_id])
                order = Order.objects.select_for_update().get(pk=order_id)
                _enter_assignment_scope(stack, order)
                public_order(order)
                if require_audition and not audition_recordings_required(order):
                    raise ApplicationError('该订单不支持试音录音报名')
                error = team_size_error(order, size)
                if error:
                    raise ApplicationError(error)
                partner = None
                if size == 2:
                    partner = ClubAccount.objects.get(pk=partner_id, account_type='PROVIDER')
                # A non-forced ban uses the same provider locks, so the
                # account state and the newly created application cannot
                # cross a concurrent ban using a stale request.account.
                lock_provider_dispatch([request.account.pk] + ([partner.pk] if partner else []))
                eligible(order, request.account)
                partner_profile = None
                if partner:
                    partner_profile = eligible(order, partner)
                row = OrderApplication.objects.filter(order=order, applicant=request.account, status='PENDING').first()
                created_application = False
                if row:
                    if row.partner_id != partner_id:
                        raise ApplicationError('已有报名，请先撤回后修改人数或队友')
                else:
                    cycles = ({account.pk: account.business_cycle for account in lifecycle} if lifecycle is not None
                              else {account.pk: account.business_cycle for account in [request.account] + ([partner] if partner else [])})
                    row = OrderApplication.objects.create(order=order, applicant=request.account,
                        partner=partner, partner_confirmed=size == 1, status='PENDING',
                        applicant_business_cycle=cycles.get(request.account.pk),
                        partner_business_cycle=cycles.get(partner.pk) if partner else None)
                    created_application = True
                    if partner_profile:
                        from site_messages.order_application_notice import enabled, record
                        if enabled():
                            record(row, partner.pk, 'INVITE', title='收到组队邀请',
                                preview=f'有陪玩邀请你一起报名「{order.service_name_snapshot}」，请及时确认',
                                action_url=f'/pages/orders/index?application_id={row.pk}')
                        else:
                            transaction.on_commit(lambda user_id=partner_profile.user_id, account_id=partner.pk,
                                cycle=row.partner_business_cycle, current=order: _application_notice_safe(
                                recipient_id=user_id, recipient_account_id=account_id, title='收到组队邀请',
                                recipient_business_cycle=cycle, require_cycle=True,
                                preview=f'有陪玩邀请你一起报名「{current.service_name_snapshot}」，请及时确认',
                                msg_type='ORDER', action_url=f'/pages/orders/index?application_id={row.pk}', related_order_id=current.pk))
                _validate_application_cycles(row, lifecycle)
                voice_added = attach_voice(row, request.account, recording_id if recording_id is not None else request.data.get('recording_id'))
                notify_audition_boss_ready(row, changed=created_application or voice_added)
                transaction.on_commit(lambda: notify_order_update(order))
        except (Order.DoesNotExist, ClubAccount.DoesNotExist):
            return error_from_status(404, '订单或队友不存在')
        except ProviderLifecycleError:
            return error_from_status(503, '陪玩状态暂不可核验，请稍后重试')
        except ApplicationError as exc:
            return error_from_status(400, str(exc))
        return response_order(order, request, '报名成功，等待队友确认' if size == 2 else '报名成功，等待老板选择')

class ApplicationActionView(APIView):
    throttle_scope = 'order_write'
    permission_classes = [IsClubAccountAuthenticated]
    def post(self, request, order_id, application_id, *, recording_id=None, require_audition=False):
        action = request.data.get('action')
        if action not in ('CONFIRM_TEAM','SUBMIT_VOICE','WITHDRAW'):
            return error_from_status(400, '不支持的报名操作')
        try:
            participants = None
            if request.account.account_type == 'PROVIDER':
                participants = OrderApplication.objects.filter(pk=application_id, order_id=order_id).filter(
                    Q(applicant_id=request.account.pk) | Q(partner_id=request.account.pk)
                ).values_list('applicant_id', 'partner_id').first()
            lifecycle = _capture_lifecycle_accounts(participants or [], actor=request.account)
            if action == 'CONFIRM_TEAM':
                ensure_provider_dispatch_locks(participants or [])
            with transaction.atomic(), ExitStack() as stack:
                _lock_lifecycle_accounts(lifecycle)
                order = Order.objects.select_for_update().get(pk=order_id)
                _enter_assignment_scope(stack, order)
                public_order(order)
                if require_audition and not audition_recordings_required(order):
                    raise ApplicationError('该订单不支持试音录音报名')
                row = OrderApplication.objects.get(pk=application_id, order=order)
                if request.account.pk not in (row.applicant_id,row.partner_id) or request.account.account_type != 'PROVIDER':
                    return error_from_status(403, '只能处理自己的抢单报名')
                _validate_lifecycle_accounts(lifecycle, [row.applicant_id, row.partner_id],
                                             active=action == 'CONFIRM_TEAM')
                _validate_application_cycles(row, lifecycle)
                if lifecycle is not None and action == 'SUBMIT_VOICE':
                    from club_accounts.provider_lifecycle import provider_membership_current
                    if not provider_membership_current(request.account):
                        raise ApplicationError('陪玩门店身份已变化，请重新登录')
                if row.status != 'PENDING':
                    raise ApplicationError('该报名已处理')
                ready_changed = False
                if action == 'CONFIRM_TEAM':
                    if row.partner_id != request.account.pk:
                        raise ApplicationError('请由队友本人确认')
                    error = team_size_error(order, 2)
                    if error:
                        raise ApplicationError(error)
                    lock_provider_dispatch([row.applicant_id, row.partner_id])
                    error = participant_acceptance_reason(order, row, request.account)
                    if error:
                        raise ApplicationError(error)
                    voice_added = attach_voice(row, request.account, recording_id if recording_id is not None else request.data.get('recording_id'))
                    applicant_profile = EscortProfile.objects.get(account=row.applicant)
                    newly_confirmed = not row.partner_confirmed
                    row.partner_confirmed = True
                    ready_changed = newly_confirmed or voice_added
                    if newly_confirmed:
                        from site_messages.order_application_notice import enabled, record
                        if enabled():
                            record(row, row.applicant_id, 'CONFIRM', title='队友已确认组队',
                                preview=f'「{order.service_name_snapshot}」组队报名已确认，等待老板选择',
                                action_url=f'/pages/orders/index?application_id={row.pk}')
                        else:
                            transaction.on_commit(lambda user_id=applicant_profile.user_id, account_id=row.applicant_id,
                                cycle=row.applicant_business_cycle, current=order: _application_notice_safe(
                                recipient_id=user_id, recipient_account_id=account_id, title='队友已确认组队',
                                recipient_business_cycle=cycle, require_cycle=True,
                                preview=f'「{current.service_name_snapshot}」组队报名已确认，等待老板选择',
                                msg_type='ORDER', action_url=f'/pages/orders/index?application_id={row.pk}', related_order_id=current.pk))
                elif action == 'SUBMIT_VOICE':
                    if not audition_recordings_required(order):
                        raise ApplicationError('试音录音暂未启用')
                    # A pending partner confirms both the invitation and their
                    # recording together; supplementation cannot imply consent.
                    if row.partner_id == request.account.pk and not row.partner_confirmed:
                        raise ApplicationError('请在确认组队时提交录音')
                    ready_changed = attach_voice(row, request.account, recording_id if recording_id is not None else request.data.get('recording_id'))
                else:
                    row.status = 'WITHDRAWN'
                    if row.partner_id:
                        other_id = row.partner_id if request.account.pk == row.applicant_id else row.applicant_id
                        other_user_id = EscortProfile.objects.filter(account_id=other_id).values_list('user_id', flat=True).first()
                        if other_id:
                            declined = request.account.pk == row.partner_id and not row.partner_confirmed
                            title = '队友已拒绝组队邀请' if declined else '队友已撤回组队报名'
                            preview = (f'订单 {order.order_no} 的组队邀请已被拒绝，可重新报名或选择其他订单'
                                       if declined else f'订单 {order.order_no} 的组队报名已撤回，可重新报名或选择其他订单')
                            from site_messages.order_application_notice import enabled, record
                            if enabled():
                                record(row, other_id, 'WITHDRAW', title=title, preview=preview,
                                       action_url='/pages/orders/index?tab=pool')
                            else:
                                other_cycle = row.partner_business_cycle if other_id == row.partner_id else row.applicant_business_cycle
                                transaction.on_commit(lambda user_id=other_user_id, account_id=other_id,
                                    cycle=other_cycle, current=order, title=title, preview=preview: _application_notice_safe(
                                    recipient_id=user_id, recipient_account_id=account_id, title=title,
                                    recipient_business_cycle=cycle, require_cycle=True,
                                    preview=preview,
                                    msg_type='ORDER', related_order_id=current.pk,
                                    action_url='/pages/orders/index?tab=pool'))
                row.save(update_fields=['partner_confirmed','status','updated_at'])
                notify_audition_boss_ready(row, changed=ready_changed)
                transaction.on_commit(lambda: notify_order_update(order))
        except (Order.DoesNotExist, OrderApplication.DoesNotExist):
            return error_from_status(404, '报名不存在')
        except ProviderLifecycleError:
            return error_from_status(503, '陪玩状态暂不可核验，请稍后重试')
        except ApplicationError as exc:
            return error_from_status(400, str(exc))
        return response_order(order, request, {'CONFIRM_TEAM': '队伍已确认，等待老板选择',
            'SUBMIT_VOICE': '试音录音已提交', 'WITHDRAW': '报名已撤回'}[action])


class ApplicationRecordingSubmitView(APIView):
    """Upload into the owner's library, then use the normal application path.

    The upload has its own idempotent transaction. A failed application leaves
    the recording in the library and returns its id for safe recovery.
    """
    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = 'order_write'

    def post(self, request, order_id, application_id=None):
        action = request.data.get('action') if application_id is not None else None
        if application_id is not None and action not in ('CONFIRM_TEAM', 'SUBMIT_VOICE'):
            return error_from_status(400, '请选择确认组队或提交录音')
        if request.data.get('recording_id'):
            return error_from_status(400, '新录音和已有录音只能选择一种')
        size = None
        partner = None
        if application_id is None:
            raw_size = request.data.get('team_size', '1')
            raw_partner = request.data.get('partner_id')
            if (str(raw_size) not in ('1', '2') or (raw_partner and
                    (not str(raw_partner).isascii() or not str(raw_partner).isdigit()
                     or len(str(raw_partner)) > 19 or int(raw_partner) > 9223372036854775807))):
                return error_from_status(400, '报名人数或队友无效')
            size = int(raw_size)
            partner = int(raw_partner) if raw_partner else None
            if (size == 1 and partner is not None) or (size == 2 and (not partner or partner == request.account.pk)):
                return error_from_status(400, '请选择一人报名，或两人报名并指定另一名陪玩')
        from users.voice_views import upload_recording
        uploaded = upload_recording(request)
        if uploaded.data.get('code') != 0:
            return uploaded
        recording = uploaded.data['data']
        if application_id is None:
            result = ApplyOrderView().post(request, order_id, recording_id=recording['id'],
                                           team_size=size, partner_id_override=partner, require_audition=True)
        else:
            result = ApplicationActionView().post(request, order_id, application_id,
                                                  recording_id=recording['id'], require_audition=True)
        result.data['recording'] = recording
        result.data['recording_saved'] = True
        return result

class SelectApplicationView(APIView):
    throttle_scope = 'order_write'
    permission_classes = [IsClubAccountAuthenticated]
    def post(self, request, order_id, application_id):
        try:
            participants = None
            if request.account.account_type == 'BOSS':
                participants = OrderApplication.objects.filter(
                    pk=application_id, order_id=order_id,
                    order__customer_account_id=request.account.pk,
                ).values_list('applicant_id', 'partner_id').first()
                ensure_provider_dispatch_locks(participants or [])
            lifecycle = _capture_lifecycle_accounts(participants or [])
            with transaction.atomic(), ExitStack() as stack:
                _lock_lifecycle_accounts(lifecycle)
                order = Order.objects.select_for_update().get(pk=order_id)
                _enter_assignment_scope(stack, order)
                if request.account.account_type != 'BOSS' or order.customer_account_id != request.account.pk:
                    return error_from_status(403, '仅下单老板可以选择陪玩')
                row = OrderApplication.objects.get(pk=application_id, order=order)
                if row.status == 'SELECTED' and order.status in ('GRABBED','IN_SERVICE','COMPLETED'):
                    # Earlier rounds remain SELECTED for history. A replay is
                    # successful only for the selection currently on the order.
                    latest = order.applications.filter(status='SELECTED').order_by('-pk').values_list('pk', flat=True).first()
                    grab = order.status_logs.filter(to_status='GRABBED').order_by('-pk').first()
                    participants = set(order.providers.filter(released_at__isnull=True).values_list('provider_account_id', flat=True))
                    participants.discard(None)
                    if order.provider_account_id:
                        participants.add(order.provider_account_id)
                    selected = {row.applicant_id} | ({row.partner_id} if row.partner_id else set())
                    boss_grab = grab and grab.action == 'GRAB' and (
                        grab.operator_account_id == order.customer_account_id if grab.operator_account_id
                        else bool(grab.operator_id and grab.operator_id == order.customer_id)
                    )
                    # A provider may return after an in-service transfer.
                    # Matching participants then does not make this old
                    # selection the current assignment again.
                    transferred = bool(grab and order.status_logs.filter(action='TRANSFER', pk__gt=grab.pk).exists())
                    if latest == row.pk and boss_grab and participants == selected and not transferred:
                        return response_order(order, request, '已选择该陪玩')
                    raise ApplicationError('报名或订单状态已变化，请刷新后核对')
                _validate_lifecycle_accounts(lifecycle, [row.applicant_id, row.partner_id])
                _validate_application_cycles(row, lifecycle)
                public_order(order)
                if row.status != 'PENDING' or (row.partner_id and not row.partner_confirmed):
                    raise ApplicationError('报名已撤回或队友尚未确认')
                if audition_recordings_required(order):
                    from users.voice_availability import recording_available
                    expected = {row.applicant_id} | ({row.partner_id} if row.partner_id else set())
                    voices = {voice.owner_id: voice for voice in row.voices.select_related('recording')}
                    if not expected.issubset(voices):
                        raise ApplicationError('报名录音不完整，请等待陪玩提交')
                    if any(not recording_available(voices[owner].recording, verify_content=True) for owner in expected):
                        raise ApplicationError('报名录音暂不可用，请联系陪玩撤回后重新报名')
                accounts = [row.applicant] + ([row.partner] if row.partner_id else [])
                error = team_size_error(order, len(accounts))
                if error:
                    raise ApplicationError(error)
                lock_provider_dispatch([a.pk for a in accounts])
                profiles = [eligible(order,a) for a in accounts]
                if (order.commission_allocation_pending or
                        (not order.in_service_at and (order.game_commission_snapshot or {}).get('personal_rules'))):
                    from .delta_personal_commission import lock_providers
                    try:
                        locked_profiles = {p.account_id: p for p in lock_providers([a.pk for a in accounts])}
                        profiles = [locked_profiles[a.pk] for a in accounts]
                    except ValueError as exc:
                        raise ApplicationError(str(exc)) from exc
                unselected = list(order.applications.filter(status='PENDING').exclude(pk=row.pk)
                                  .values_list('pk', 'applicant_id', 'partner_id'))
                def assign(current):
                    current.provider = profiles[0].user
                    current.provider_account = accounts[0]
                    current.provider_name_snapshot = profiles[0].display_name
                    current.escort_mode = 'DOUBLE' if len(accounts) == 2 else 'SINGLE'
                    if len(accounts) == 1:
                        try:
                            sync_single_provider_share(current)
                        except ValueError as exc:
                            raise ApplicationError(str(exc)) from exc
                    else:
                        from .pricing import club_provider_specs
                        from .settlement import build_provider_shares, aggregate_order_split
                        personal_evidence = None
                        if (current.commission_allocation_pending or
                                (not current.in_service_at and (current.game_commission_snapshot or {}).get('personal_rules'))):
                            from .delta_personal_commission import pending_assignment_terms
                            try:
                                shares, split, personal_evidence = pending_assignment_terms(current, profiles, allow_reassignment=True)
                            except ValueError as exc:
                                raise ApplicationError(str(exc)) from exc
                            current.commission_allocation_pending = False
                            current.game_commission_snapshot = personal_evidence[0]
                        else:
                            specs = club_provider_specs(current, profiles, current.amount)
                            if specs is None:
                                specs = [{'commission_rate': current.commission_rate} for _ in profiles]
                            shares = build_provider_shares(current.amount,specs)
                            split = aggregate_order_split(current.amount, shares, order=current)
                        current.commission_rate = split.commission_rate
                        current.provider_income = split.provider_income
                        current.inviter_commission = split.inviter_commission
                        current.shop_income = split.shop_income
                        current.providers.filter(settled_at__isnull=True).update(released_at=timezone.now(), settlement_base=0, provider_income=0, commission_fixed=0)
                        for index, (profile, share) in enumerate(zip(profiles,shares)):
                            OrderProvider.objects.update_or_create(order=current,provider=profile.user,defaults={
                                'provider_account':profile.account,'provider_business_cycle':profile.account.business_cycle,
                                'provider_name_snapshot':profile.display_name,
                                'settlement_base':share.settlement_base,'commission_type':share.commission_type,
                                'commission_rate':share.commission_rate,'commission_fixed':share.commission_fixed,
                                'game_commission_snapshot':(personal_evidence[index] if personal_evidence is not None else current.game_commission_snapshot),
                                'provider_income':share.provider_income,'released_at':None})
                    from .precise_settlement import capture_application_choice
                    try:
                        capture_application_choice(current, row)
                    except ValueError as exc:
                        raise ApplicationError(str(exc)) from exc
                    mark_escort_busy(account_ids=[a.pk for a in accounts])
                    current.applications.filter(status='PENDING').exclude(pk=row.pk).update(status='NOT_SELECTED')
                    row.status='SELECTED';row.save(update_fields=['status','updated_at'])
                order = transition(order.pk,Order.Status.GRABBED,operator=request.legacy_user,operator_account=request.account,
                    reason='老板选择抢单陪玩',side_effect=assign,
                    update_fields=['provider','provider_account','provider_name_snapshot','escort_mode','commission_rate','provider_income','inviter_commission','shop_income','commission_allocation_pending','game_commission_snapshot'])
                from site_messages.order_application_notice import enabled, record
                recovery = enabled()
                selected_ids = {account.pk for account in accounts}
                if recovery:
                    seen = set(selected_ids)
                    for other in order.applications.filter(pk__in=[item[0] for item in unselected]).order_by('pk'):
                        for account_id in (other.applicant_id, other.partner_id):
                            if account_id and account_id not in seen:
                                seen.add(account_id)
                                record(other, account_id, 'NOT_SELECTED', title='报名结果已更新',
                                    preview=f'订单「{order.order_no}」已选择其他陪玩，本次报名结束。',
                                    action_url=f'/pages/orders/index?application_id={other.pk}')
                else:
                    notify_unselected_applicants(order, unselected, selected_ids)
                transaction.on_commit(lambda: notify_order_update(order))
                service_hint = service_arrangement_hint(order)
                for profile, account in zip(profiles, accounts):
                    if recovery:
                        record(row, account.pk, 'SELECTED', title='老板已选择你服务',
                            preview=f'你已被选中服务「{order.service_name_snapshot}」，{service_hint}', assignment_alert=True)
                    else:
                        cycle = row.applicant_business_cycle if account.pk == row.applicant_id else row.partner_business_cycle
                        transaction.on_commit(lambda user_id=profile.user_id, account_id=account.pk, cycle=cycle,
                            current=order, hint=service_hint: _application_notice_safe(
                            recipient_id=user_id, recipient_account_id=account_id, title='老板已选择你服务',
                            recipient_business_cycle=cycle, require_cycle=True,
                            preview=f'你已被选中服务「{current.service_name_snapshot}」，{hint}',
                            msg_type='ORDER', related_order_id=current.pk, assignment_alert=True))
        except (Order.DoesNotExist, OrderApplication.DoesNotExist):
            return error_from_status(404, '订单或报名不存在')
        except ProviderLifecycleError:
            return error_from_status(503, '陪玩状态暂不可核验，请稍后重试')
        except (ApplicationError, IllegalTransitionError) as exc:
            return error_from_status(400, str(exc))
        return response_order(order, request, '已选择陪玩，请等待开始服务')

class TeammateListView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        if request.account.account_type != 'PROVIDER':
            return error_from_status(403, '仅陪玩可选择队友')
        try:
            from .paid_service_scope import enabled as paid_scope_enabled
            orders = Order.objects.select_related('service__game_category', 'service__required_level')
            if paid_scope_enabled():
                orders = orders.select_related('paid_service_scope')
            order = orders.get(pk=order_id)
            public_order(order)
            if required_team_size(order) != 2:
                raise ApplicationError('单陪套餐不支持选择队友')
            eligible(order, request.account)
        except (Order.DoesNotExist, ApplicationError):
            return error_from_status(404, '订单不可报名')
        from .services import capacity_orders_for
        from wallet.club_rules import club_income_rules_enabled, deposit_target
        from wallet.models import get_pass_delay_seconds
        from wallet.refund_deposit import protection_enabled
        # Reuse the same active-order predicate as the final acceptance check,
        # but calculate it for the whole roster rather than querying per person.
        active = (capacity_orders_for(account_id=OuterRef('account_id')).order_by()
                  .values(group=Value(1)).annotate(total=Count('pk', distinct=True)).values('total'))
        profiles = list(EscortProfile.objects.select_related('account', 'user', 'level')
            .prefetch_related('qualifications__game_category', 'service_items__game_category', 'user__schedules')
            .filter(account__account_type='PROVIDER', account__is_active=True, account__can_login=True, is_verified=True)
            .exclude(account=request.account)
            .annotate(picker_active_count=Coalesce(Subquery(active, output_field=IntegerField()), 0)))
        if settings.PROVIDER_WECHAT_GATE_ENABLED:
            prefetch_related_objects([profile for profile in profiles
                                      if profile.account.is_openid_bound and not profile.account.openid],
                                     'account__wechat_identities')
        deficits = None
        if protection_enabled():
            from wallet.models import RefundDepositDeficit
            from wallet.refund_deposit_models import remaining_hundredths_expression
            deficits = {profile.account_id: [] for profile in profiles}
            for row in RefundDepositDeficit.objects.filter(account_id__in=deficits, remaining__gt=0).annotate(
                    remaining_hundredths=remaining_hundredths_expression()).values(
                    'account_id', 'profile_id', 'remaining_hundredths', 'created_at'):
                deficits[row['account_id']].append(row)
        cash_target = None
        if any(profile.deposit_mode != 'EARNINGS' for profile in profiles):
            try:
                cash_target = deposit_target('CASH')
            except ValueError:
                # Eligibility will consult the malformed target only for candidates that reach the cash check.
                pass
        rules_enabled = club_income_rules_enabled()
        capacity_limit = current_capacity_limit()
        tiers = {profile.account_id: profile.active_pass_tier for profile in profiles}
        delays = {tier: get_pass_delay_seconds(tier) for tier in set(tiers.values())}
        # 候选人招聘资格按 account_id 批量预取一次；未命中时保持逐人独立核验。
        from users.recruitment_eligibility import roster_recruitment_errors
        recruitment_errors = roster_recruitment_errors([profile.account for profile in profiles])
        members = []
        for profile in profiles:
            try:
                eligible(order, profile.account, profile=profile, active_count=profile.picker_active_count,
                         club_rules_enabled=rules_enabled, visibility_delay=delays[tiers[profile.account_id]],
                         capacity_limit=capacity_limit, deposit_required_override=cash_target,
                         refund_deficits=deficits[profile.account_id] if deficits is not None else None,
                         roster_recruitment_error=recruitment_errors.get(profile.account_id))
            except ApplicationError:
                continue
            members.append(member_data(profile.account, order, profiles={profile.account_id: profile}))
        members.sort(key=lambda item: (-item['level_rank'], item['id']))
        return Response({'code': 0, 'data': members})
