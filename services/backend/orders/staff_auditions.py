"""State, eligibility and private playback for a request before payment."""
from datetime import timedelta

from django.db.models import Q
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from chat.models import ChatSession
from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from site_messages.models import Message
from site_messages.notifier import notify_messages_after_commit
from stores.context import current_store
from stores.db import transaction
from stores.license_benefits import LicenseDecisionUnavailable, check_new_benefits
from users.models import EscortProfile, VoiceRecording
from users.voice_availability import recording_available

from .capacity import current_capacity_limit
from .models import StaffAudition, StaffAuditionGroup
from .reservation_clock import ClockUnavailable, sample
from .services import count_capacity_orders


ACTIVE = (StaffAudition.Status.OPEN, StaffAudition.Status.CONFIRMED)
WAITING = (StaffAudition.Status.REQUESTED, *ACTIVE)


class AuditionConflict(APIException):
    status_code = 409
    default_code = 'staff_audition_conflict'


def require_new_dispatch():
    from stores.closure import closure_refusal_response

    denied = closure_refusal_response(current_store())
    if denied is not None:
        if denied.status_code == 503:
            raise LicenseDecisionUnavailable(denied.data['msg'])
        raise AuditionConflict(denied.data['msg'])
    outcome, _ = check_new_benefits()
    if outcome == 'UNKNOWN':
        raise LicenseDecisionUnavailable()
    if outcome != 'ALLOW':
        raise PermissionDenied('门店当前无法新增派单，请联系门店')


def store_now(audition=None):
    try:
        current = sample().instant
    except ClockUnavailable as exc:
        raise ClockUnavailable('门店数据库时钟不可用，代派操作未确认') from exc
    if audition and current < (audition.opened_at or audition.created_at):
        raise ClockUnavailable('门店数据库时钟早于已记录的代派时点')
    return current


def creation_deadline(now):
    from .timeout import current_timeout_config
    return now + timedelta(minutes=current_timeout_config().minutes)


def staff_allowed(account):
    return is_console_account(account) and {'chat:view', 'order:dispatch'} <= set(get_account_permissions(account))


def check_staff(account, session, group=None, *, for_write=False):
    if not staff_allowed(account):
        raise PermissionDenied('需要客服派单和咨询权限')
    if session.claimed_by_id != account.pk and (for_write or 'chat:supervise' not in get_account_permissions(account)):
        raise NotFound('委托不存在或无权访问')
    if group and not group.members.filter(pk=account.pk).exists() and (
            for_write or 'chat:supervise' not in get_account_permissions(account)):
        raise NotFound('本组委托不存在或无权访问')


def check_boss(audition, account):
    if (account.account_type != ClubAccount.AccountType.BOSS or not account.is_active or not account.can_login
            or not account.license_membership_active or audition.boss_id != account.pk
            or audition.boss_cycle != account.business_cycle):
        raise NotFound('委托不存在或无权访问')


def locked_audition(audition_id, *, group_id=None):
    """Group first, then the audition. Open is the only operation changing its group."""
    try:
        base = StaffAudition.objects.only('group_id').get(pk=audition_id)
        matched_group = base.group_id or group_id
        group = StaffAuditionGroup.objects.select_for_update().get(pk=matched_group) if matched_group else None
        audition = StaffAudition.objects.select_for_update().get(pk=audition_id)
    except (StaffAudition.DoesNotExist, StaffAuditionGroup.DoesNotExist) as exc:
        raise NotFound('委托或派单组不存在') from exc
    if audition.group_id and (not group or audition.group_id != group.pk):
        raise AuditionConflict('委托接待组已变化，请刷新后重试')
    return audition, group


def locked_session(audition):
    session = ChatSession.objects.select_for_update().get(pk=audition.session_id)
    if session.account_id != audition.boss_id:
        raise AuditionConflict('咨询所属账号已变化，请刷新后核对')
    return session


def notice(audition, recipient_id, title, *, cycle=None, order_id=None, is_provider=False):
    account = ClubAccount.objects.filter(pk=recipient_id, is_active=True, can_login=True).first()
    if not account or (cycle is not None and (account.business_cycle != cycle or not account.license_membership_active)):
        return
    cycle = account.business_cycle if cycle is None else cycle
    message = Message.objects.create(recipient_account=account, recipient_business_cycle=cycle,
        type=Message.Type.ORDER, title=title, related_order_id=order_id,
        action_url=f'/staff-auditions/{audition.pk}' if not order_id else f'/pages/orderList/index?orderId={order_id}',
        assignment_alert=is_provider and order_id is not None)
    notify_messages_after_commit(account.pk, business_cycle=cycle,
        assignment_message_id=message.pk if message.assignment_alert else None)


def end(audition, status, now, actor=None):
    audition.status = status
    audition.active_group_id = None
    audition.ended_at = now
    audition.ended_by = actor
    audition.save(update_fields=['status', 'active_group', 'ended_at', 'ended_by'])
    title = '客服代派试音已超时' if status == StaffAudition.Status.EXPIRED else '客服代派试音已撤回'
    notice(audition, audition.boss_id, title, cycle=audition.boss_cycle)
    if audition.session.claimed_by_id:
        notice(audition, audition.session.claimed_by_id, title)
    notify_ended_candidates(audition)


def candidate_recipients(audition):
    recipients = set()
    for lead, lead_cycle, partner, partner_cycle in audition.candidates.filter(withdrawn_at__isnull=True).values_list(
            'lead_id', 'lead_cycle', 'partner_id', 'partner_cycle'):
        recipients.add((lead, lead_cycle))
        if partner:
            recipients.add((partner, partner_cycle))
    return sorted(recipients)


def notify_ended_candidates(audition, *, excluding=()):
    excluded = set(excluding)
    for account_id, cycle in candidate_recipients(audition):
        if account_id not in excluded:
            notice(audition, account_id, '客服代派试音已结束', cycle=cycle)


def expire_if_due(audition, now):
    if audition.status in WAITING and now >= audition.expires_at:
        end(audition, StaffAudition.Status.EXPIRED, now)
        return True
    return False


def expire_due_auditions():
    ids = list(StaffAudition.objects.filter(status__in=WAITING, expires_at__lte=store_now())
               .order_by('expires_at', 'pk').values_list('pk', flat=True)[:200])
    expired = 0
    for pk in ids:
        with transaction.atomic():
            audition, _ = locked_audition(pk)
            expired += int(expire_if_due(audition, store_now(audition)))
    return expired


def eligibility(service, gender, account, *, profile=None):
    if account.account_type != ClubAccount.AccountType.PROVIDER:
        raise AuditionConflict('陪玩账号不可参与试音')
    if profile is None:
        profile = EscortProfile.objects.filter(account=account).select_related('account', 'user', 'level').first()
    if profile is None or profile.status == EscortProfile.Status.OFFLINE:
        raise AuditionConflict('陪玩当前不可接单')
    reason = profile.order_acceptance_error(service, provider_gender=gender)
    if reason:
        raise AuditionConflict(reason)
    if count_capacity_orders(account) >= current_capacity_limit():
        raise AuditionConflict('陪玩接单名额已满')
    return profile


def own_recording(account, recording_id):
    row = VoiceRecording.objects.select_for_update().filter(owner=account, pk=recording_id,
                                                              deleted_at__isnull=True).first()
    if row is None or not recording_available(row, verify_content=True):
        raise AuditionConflict('请选择本人可用的试音录音')
    return row


def members(candidate):
    seats = [(candidate.lead, candidate.lead_cycle, candidate.lead_recording)]
    if candidate.partner_id:
        seats.append((candidate.partner, candidate.partner_cycle, candidate.partner_recording))
    return seats


def recording_is_current(account, cycle, recording, *, verify_content=False):
    return (account.business_cycle == cycle and account.is_active and account.can_login
            and account.license_membership_active and recording is not None and recording.owner_id == account.pk
            and recording_available(recording, verify_content=verify_content))


def verify_candidate(audition, candidate):
    if (candidate.audition_id != audition.pk or candidate.withdrawn_at
            or len(candidate.provider_ids) != audition.terms['fulfillment_provider_count']):
        raise AuditionConflict('试音报名已变化，请重新选择')
    for account, cycle, recording in members(candidate):
        if not recording_is_current(account, cycle, recording, verify_content=True):
            raise AuditionConflict('陪玩身份或本人录音尚待核验')
        eligibility(audition.service, audition.details['provider_gender'], account)


def can_listen(account, recording, candidate_id):
    from .models import StaffAuditionCandidate

    candidate = StaffAuditionCandidate.objects.filter(pk=candidate_id, withdrawn_at__isnull=True,
        audition__boss_id=account.pk, audition__boss_cycle=account.business_cycle).select_related(
        'audition', 'lead', 'partner').filter(Q(lead_recording=recording) | Q(partner_recording=recording)).first()
    if account.account_type != ClubAccount.AccountType.BOSS or candidate is None:
        return False
    audition = candidate.audition
    if audition.status in ACTIVE:
        try:
            if store_now(audition) >= audition.expires_at:
                return False
        except ClockUnavailable:
            return False
    elif (audition.status != StaffAudition.Status.EXECUTED or audition.confirmations.order_by('-pk').values_list(
            'candidate_id', flat=True).first() != candidate.pk):
        return False
    if candidate.lead_recording_id == recording.pk:
        return recording_is_current(candidate.lead, candidate.lead_cycle, recording)
    return recording_is_current(candidate.partner, candidate.partner_cycle, recording)
