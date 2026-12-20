"""Recover a current boss's password in the database selected by the store host."""
import hmac
import secrets
import uuid
from collections.abc import Mapping
from datetime import timedelta
from functools import partial

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount, LegacyAccountMap, OtpCredential
from club_accounts.otp import consume_bound_otp
from stores.context import current_store
from stores.db import transaction

from common.api_envelope import error_response, error_from_status
from .password_login import password_fingerprint, valid_boss_password, valid_sms_phone
from .sms_transport import SmsUnavailable, send_verification_code
from .web_login_models import BossPasswordRecoveryChallenge


COOLDOWN = timedelta(seconds=60)
LIFETIME = timedelta(minutes=5)
MAX_ATTEMPTS = 5


def _digest(purpose, value):
    return salted_hmac('pilot:boss-password-recovery:' + purpose, value, algorithm='sha256').hexdigest()


def _phone_key(phone):
    return _digest('phone', f'{current_store().slug}:{phone}')


def _binding(account, credential):
    return _digest('binding', f'{account.pk}:{password_fingerprint(account)}:{account.boss_verified_phone_version}:'
                   f'{account.boss_session_generation}:{credential.version if credential else ""}')


def _locked_owner(phone):
    owners = list(ClubAccount.objects.select_for_update().filter(
        account_type=ClubAccount.AccountType.BOSS, phone=phone,
    ).order_by('pk')[:2])
    if len(owners) != 1:
        return None, None
    owner = owners[0]
    if not (owner.is_active and owner.can_login and owner.license_membership_active and owner.business_cycle > 0
            and owner.is_phone_verified and owner.boss_verified_phone_version):
        return None, None
    credential = OtpCredential.objects.select_for_update().filter(account=owner).first()
    return owner, credential


def _current_binding(row):
    if not row.account_id:
        return None, None
    phone = ClubAccount.objects.filter(pk=row.account_id).values_list('phone', flat=True).first()
    if not phone or not hmac.compare_digest(_phone_key(phone), row.phone_key):
        return None, None
    account, credential = _locked_owner(phone)
    if (account is None or account.pk != row.account_id
            or not hmac.compare_digest(_binding(account, credential), row.binding_hash)):
        return None, None
    return account, credential


def _usable(row):
    return (row is not None and row.requested_at is not None and not row.consumed and row.attempts < MAX_ATTEMPTS
            and row.requested_at + LIFETIME > timezone.now())


@transaction.atomic
def request_sms(phone):
    from .tasks import deliver_boss_recovery_sms

    row, _ = BossPasswordRecoveryChallenge.objects.select_for_update().get_or_create(phone_key=_phone_key(phone))
    now = timezone.now()
    if row.requested_at and (row.requested_at + COOLDOWN > now or
            (row.attempts >= MAX_ATTEMPTS and row.requested_at + LIFETIME > now)):
        return row.nonce
    account, credential = _locked_owner(phone)
    row.account = account
    row.binding_hash = _binding(account, credential) if account else ''
    row.nonce, row.requested_at = uuid.uuid4(), now
    row.sms_hash, row.attempts, row.consumed = '', 0, False
    row.save()
    # Queue the same opaque ticket for every number; channel timing cannot reveal an owner.
    transaction.on_commit(partial(deliver_boss_recovery_sms.delay, str(row.nonce)), robust=True)
    return row.nonce


def deliver_sms(nonce):
    with transaction.atomic():
        row = BossPasswordRecoveryChallenge.objects.select_for_update().filter(nonce=nonce).first()
        if not _usable(row) or row.sms_hash:
            return
        account, _ = _current_binding(row)
        if account is None or not _usable(row):
            return
        phone = account.phone
        code = f'{secrets.randbelow(1000000):06d}'
        row.sms_hash = _digest('sms', f'{row.nonce}:{code}')
        row.save(update_fields=['sms_hash'])
    # A transport timeout can follow delivery. Keep the original proof and its cooldown.
    try:
        send_verification_code(phone, code)
    except SmsUnavailable:
        pass


@transaction.atomic
def reset_password(nonce, code, otp_code, password):
    row = BossPasswordRecoveryChallenge.objects.select_for_update().filter(nonce=nonce).first()
    if not _usable(row):
        return False
    row.attempts += 1
    row.save(update_fields=['attempts'])
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit()
            or not hmac.compare_digest(row.sms_hash, _digest('sms', f'{row.nonce}:{code}'))):
        return False
    account, credential = _current_binding(row)
    if account is None:
        return False
    mapping = LegacyAccountMap.objects.select_for_update().filter(account=account).first()
    legacy = None
    if mapping:
        user = get_user_model()
        legacy = user.objects.select_for_update().filter(
            pk=mapping.legacy_user_id, role=user.Role.CUSTOMER, can_login=True, is_active=True).first()
        if legacy is None or mapping.legacy_role not in ('', user.Role.CUSTOMER):
            return False
    # The account, factor or mapped user may have been locked longer than the SMS lifetime.
    if row.requested_at + LIFETIME <= timezone.now():
        return False
    if credential:
        try:
            consume_bound_otp(credential, otp_code)
        except ValueError:
            return False
    account.set_password(password)
    account.boss_session_generation += 1
    account._save_account(update_fields=['password', 'boss_session_generation', 'updated_at'])
    if legacy:
        legacy.password = account.password
        legacy.save(update_fields=['password'])
    row.consumed = True
    row.save(update_fields=['consumed'])
    return True


class BossRecoverySmsView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = 'login'

    def post(self, request):
        data = request.data
        phone = data.get('phone') if isinstance(data, Mapping) and set(data) == {'phone'} else None
        if not valid_sms_phone(phone):
            return error_from_status(400, '请填写有效的手机号')
        nonce = request_sms(phone)
        return Response({'code': 0, 'msg': '请留意本机短信，稍后可重新申请。', 'data': {
            'smsChallenge': str(nonce), 'retryAfter': 60, 'expiresIn': 300,
        }}, status=202, headers={'Cache-Control': 'no-store'})


class BossRecoveryView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = 'login'

    def post(self, request):
        data = request.data
        invalid = error_response(400, 'BOSS_RECOVERY_INVALID', '验证未通过，请核对输入或重新申请。')
        if not isinstance(data, Mapping) or set(data) - {'smsChallenge', 'smsCode', 'otpCode', 'password'}:
            return invalid
        password = data.get('password')
        if not valid_boss_password(password):
            return error_from_status(400, '登录密码须为 8–128 位')
        raw = data.get('smsChallenge')
        if not isinstance(raw, str) or len(raw) != 36:
            return invalid
        try:
            nonce = uuid.UUID(raw)
        except ValueError:
            return invalid
        if not reset_password(nonce, data.get('smsCode'), data.get('otpCode'), password):
            return invalid
        return Response({'code': 0, 'msg': '密码已设置，请重新登录。'}, headers={'Cache-Control': 'no-store'})
