"""陪玩身份材料与语音样本的查看权限。"""
from django.conf import settings

from club_accounts.models import ClubAccount
from common.media_access import register_readers
from console.permissions import get_account_permissions, is_console_account
from stores.context import current_database


def _console_has(account, permission):
    return is_console_account(account) and permission in get_account_permissions(account)


_VOICE_CYCLE_UNMATCHED = object()


def _application_voice_cycle(application, owner):
    """owner 非报名双方时返回哨兵，否则返回对应业务周期。"""
    if owner.pk == application.applicant_id:
        return application.applicant_business_cycle
    if owner.pk == application.partner_id:
        return application.partner_business_cycle
    return _VOICE_CYCLE_UNMATCHED


def _order_belongs_to_account(account, application):
    return application.order.customer_account_id == account.pk


def _pending_owner_readable(owner, cycle):
    return (owner.business_cycle == cycle
            and owner.account_type == ClubAccount.AccountType.PROVIDER
            and owner.is_active and owner.can_login and owner.license_membership_active)


def _owner_profile_readable(owner):
    profile = getattr(owner, 'escort_profile', None)
    return bool(profile is not None and profile.user.is_active and profile.is_verified
                and not (settings.PROVIDER_WECHAT_GATE_ENABLED and profile.wechat_acceptance_error()))


def read_application_voice(account, recording, proof):
    """SA05 试听：老板按报名凭证看、陪玩只看自己的。"""
    if any(type(proof.get(key)) is not int or proof[key] <= 0 for key in ('id', 'application_id', 'order_id')):
        return False
    voice = recording.submissions.filter(pk=proof['id'], application_id=proof['application_id'],
        application__order_id=proof['order_id'], owner_id=recording.owner_id).select_related(
        'application__order', 'owner__escort_profile__user').first()
    if voice is None:
        return False
    application, owner = voice.application, voice.owner
    cycle = _application_voice_cycle(application, owner)
    if cycle is _VOICE_CYCLE_UNMATCHED:
        return False
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        return account.pk == owner.pk
    if account.account_type == ClubAccount.AccountType.BOSS:
        if not _order_belongs_to_account(account, application):
            return False
    elif not _console_has(account, 'order:view'):
        return False
    if application.status == 'SELECTED':
        return True
    if application.status != 'PENDING' or not _pending_owner_readable(owner, cycle):
        return False
    if not _owner_profile_readable(owner):
        return False
    from orders.applications import ApplicationError, check_application_intake
    try:
        check_application_intake(application.order)
    except ApplicationError:
        return False
    from users.recruitment_eligibility import recruitment_acceptance_error
    return not recruitment_acceptance_error(owner)


def readable_pending_voices(account, voices):
    """同一订单 PENDING 报名语音批量鉴权：返回可签发的现有 voice.pk 集合，仅供老板本人查看列表。"""
    database = current_database()
    if not account or account._state.db != database or not voices:
        return set()
    if account.account_type != ClubAccount.AccountType.BOSS or not (
            account.is_active and account.can_login and account.can_view and account.license_membership_active):
        return set()
    order_ids, old_by_pk = set(), {}
    for voice in voices:
        application, old_recording = voice.application, voice.recording
        if (voice._state.db != database or application is None or old_recording is None
                or application._state.db != database or old_recording._state.db != database
                or voice.application_id != application.pk or voice.recording_id != old_recording.pk):
            return set()
        if voice.pk in old_by_pk:
            return set()
        ids = (voice.pk, voice.application_id, voice.recording_id, voice.owner_id)
        if any(type(value) is not int or value <= 0 for value in ids):
            return set()
        old_by_pk[voice.pk] = voice
        order_ids.add(voice.application.order_id)
    if len(order_ids) != 1:
        return set()
    from orders.models import OrderApplicationVoice
    rows = {row.pk: row for row in OrderApplicationVoice.objects.filter(pk__in=old_by_pk).select_related(
        'recording', 'application__order', 'owner__escort_profile__user')}
    candidates = []
    for voice in voices:
        row = rows.get(voice.pk)
        if row is None:
            continue
        application, recording, owner = row.application, row.recording, row.owner
        old_recording = voice.recording
        if (row.application_id != voice.application_id
                or application.order_id != voice.application.order_id
                or row.recording_id != voice.recording_id
                or row.owner_id != voice.owner_id
                or row.owner_id != recording.owner_id
                or recording.owner_id != old_recording.owner_id
                or recording.audio.name != old_recording.audio.name
                or recording.request_fingerprint != old_recording.request_fingerprint
                or recording.title != old_recording.title
                or recording.size != old_recording.size
                or recording.content_type != old_recording.content_type):
            continue
        if application.status != 'PENDING':
            continue
        cycle = _application_voice_cycle(application, owner)
        if cycle is _VOICE_CYCLE_UNMATCHED:
            continue
        if not _order_belongs_to_account(account, application):
            continue
        if not _pending_owner_readable(owner, cycle) or not _owner_profile_readable(owner):
            continue
        candidates.append((voice.pk, application, owner))
    if not candidates:
        return set()
    from orders.applications import ApplicationError, check_application_intake
    try:
        check_application_intake(candidates[0][1].order)
    except ApplicationError:
        return set()
    from users.recruitment_eligibility import roster_recruitment_errors
    owners = {}
    for _, _, owner in candidates:
        owners.setdefault(owner.pk, owner)
    errors = roster_recruitment_errors(list(owners.values()))
    return {pk for pk, _, owner in candidates if owner.pk in errors and not errors[owner.pk]}


def read_voice_recording(account, recording, application_voice=None):
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER) and not account.can_view:
        return False
    if application_voice is not None:
        return read_application_voice(account, recording, application_voice)
    return account.account_type == ClubAccount.AccountType.PROVIDER and recording.owner_id == account.pk


def read_escort_profile(account, profile, application_voice=None):
    if account.account_type == ClubAccount.AccountType.PROVIDER and profile.account_id == account.pk:
        return True
    return _console_has(account, 'escort:view')


def read_provider_registration(account, registration, application_voice=None):
    return _console_has(account, 'registration:view')


READERS = {
    'users.voicerecording': read_voice_recording,
    'users.escortprofile': read_escort_profile,
    'users.providerregistration': read_provider_registration,
}
register_readers(READERS)