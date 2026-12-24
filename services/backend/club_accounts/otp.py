import base64
import hashlib
import hmac
import secrets
import struct
import uuid
from datetime import timedelta
from urllib.parse import quote, urlencode
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ValidationError
from stores.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.response import Response
from .models import ClubAccount, OtpCredential, OtpLoginChallenge
from common.api_envelope import error_response

def otp_required(account):
    return settings.LOGIN_OTP_REQUIRED and account.account_type in ('STAFF','PROVIDER')

def _cipher(key):
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('pilot:login-otp:v1:'+key).encode()).digest()))

def encrypt_secret(secret):
    return _cipher(settings.SECRET_KEY).encrypt(secret.encode()).decode()

def decrypt_secret(encrypted):
    for key in [settings.SECRET_KEY,*settings.SECRET_KEY_FALLBACKS]:
        try:return _cipher(key).decrypt(encrypted.encode()).decode()
        except (InvalidToken,UnicodeError):pass
    raise ValueError('动态验证码密钥无法读取，请联系管理员')

def hotp(secret,counter,digits=6):
    key=base64.b32decode(secret+'='*((8-len(secret)%8)%8))
    digest=hmac.new(key,struct.pack('>Q',counter),hashlib.sha1).digest()
    offset=digest[-1]&15
    value=struct.unpack('>I',digest[offset:offset+4])[0]&0x7fffffff
    return str(value%(10**digits)).zfill(digits)

def matching_counter(secret,code,last_counter=-1):
    if not isinstance(code,str) or len(code)!=6 or not code.isascii() or not code.isdigit():return None
    current=int(timezone.now().timestamp())//30
    for counter in (current,current-1,current+1):
        if counter>last_counter and hmac.compare_digest(hotp(secret,counter),code):return counter
    return None

def recovery_hash(code,key=None):
    return salted_hmac('pilot:otp:recovery:v1',code.replace('-','').replace(' ','').upper(),secret=key or settings.SECRET_KEY,algorithm='sha256').hexdigest()


def consume_bound_otp(credential, code):
    """Consume one proof on an already locked credential; return whether it was a recovery code."""
    if not isinstance(code, str) or len(code) > 32:
        raise ValueError('请输入动态验证码或备用恢复码')
    secret = decrypt_secret(credential.secret_ciphertext)
    if not secret:
        raise ValueError('绑定状态已变化，请重新登录')
    counter = matching_counter(secret, code, credential.last_counter)
    if counter is not None:
        credential.last_counter = counter
        credential.save(update_fields=['last_counter'])
        return False
    if len(code.replace('-', '').replace(' ', '')) == 16:
        hashes = [recovery_hash(code, key) for key in [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]]
        for saved in credential.recovery_hashes:
            if any(hmac.compare_digest(saved, candidate) for candidate in hashes):
                credential.recovery_hashes.remove(saved)
                credential.save(update_fields=['recovery_hashes'])
                return True
    raise ValueError('动态验证码错误、已使用或已过期')

def _failure(message):
    return error_response(400, 'OTP_INVALID', message)


def _generate_recovery_codes():
    codes = [secrets.token_hex(8).upper() for _ in range(8)]
    return [code[:8] + '-' + code[8:] for code in codes]


def _totp_enrollment_payload(account, scope, secret, challenge, *, requires_setup):
    # `requires_setup` mirrors the original enrollment branch (`credential is None`).
    # Replacement passes True because the new secret still has to be scanned and
    # confirmed before it takes effect; the old factor stays active until then.
    issuer = 'Pilot Esports'
    label = f'{issuer}:{scope}:{account.username}'
    uri = 'otpauth://totp/' + quote(label, safe='') + '?' + urlencode({
        'secret': secret, 'issuer': issuer, 'algorithm': 'SHA1', 'digits': 6, 'period': 30,
    })
    import qrcode, io
    image = qrcode.make(uri)
    output = io.BytesIO()
    image.save(output, format='PNG')
    return {
        'requiresOTP': True,
        'requiresOTPSetup': requires_setup,
        'otpChallenge': str(challenge.pk),
        'expiresIn': 600,
        'otpSecret': secret,
        'otpUri': uri,
        'otpQr': 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode(),
    }

def _challenge_fingerprint(account, *, setup_only=False):
    value = account.password
    if account.account_type in ('BOSS', 'PROVIDER'):
        value = f'{value}|membership:{account.business_cycle}'
    return hashlib.sha256(value.encode()).hexdigest()


def otp_login_gate(account,data,scope,*,existing_only=False,setup_only=False):
    if not existing_only and not setup_only and not otp_required(account):return None
    authenticated_password = account.password
    authenticated_cycle = account.business_cycle
    account_type = account.account_type
    if setup_only and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from stores.context import current_database
        if account._state.db != current_database():
            return _failure('账号所属门店已变化，请重新登录')
    with transaction.atomic():
        account=ClubAccount.objects.select_for_update().get(pk=account.pk)
        # The password was checked before acquiring this row lock. Do not
        # issue a fresh challenge or accept an existing one if credentials or
        # login access changed while authentication was waiting for the lock.
        if not account.is_active or not account.can_login or account.password != authenticated_password:
            return _failure('账号状态或密码已变更，请重新登录')
        if (account.account_type != account_type or (account_type in ('BOSS', 'PROVIDER')
                and account.business_cycle != authenticated_cycle)):
            return _failure('账号所属门店身份已变化，请重新登录')
        if (setup_only and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
                and (account.account_type != account_type or (account_type in ('BOSS', 'PROVIDER')
                     and (not account.license_membership_active or type(authenticated_cycle) is not int
                          or authenticated_cycle <= 0 or account.business_cycle != authenticated_cycle)))):
            return _failure('账号所属门店身份已变化，请重新登录')
        credential=OtpCredential.objects.select_for_update().filter(account=account).first()
        if existing_only and credential is None:return _failure('验证器未绑定或已失效，请重新选择短信验证')
        if setup_only and credential is not None:return _failure('验证器已绑定，不能重复绑定')
        attempts=OtpLoginChallenge.objects.filter(account=account,created_at__gte=timezone.now()-timedelta(minutes=5)).aggregate(total=Sum('attempts'))['total'] or 0
        if attempts>=20:return _failure('动态验证码尝试过多，请5分钟后再试')
        raw=data.get('otpChallenge')
        if not raw:
            secret='' if credential else base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')
            challenge=OtpLoginChallenge.objects.create(account=account,scope=scope,
                password_fingerprint=_challenge_fingerprint(account, setup_only=setup_only),
                secret_ciphertext=encrypt_secret(secret) if secret else '',
                expires_at=timezone.now()+timedelta(minutes=10))
            payload={'requiresOTP':True,'requiresOTPSetup':credential is None,'otpChallenge':str(challenge.pk),'expiresIn':600}
            if secret:
                payload=_totp_enrollment_payload(account,scope,secret,challenge,requires_setup=credential is None)
            return Response({'code':0,'msg':'请绑定验证器并输入动态验证码' if secret else '请输入验证器动态验证码','data':payload})
        if not isinstance(raw,str) or len(raw)!=36:return _failure('验证请求无效，请重新输入账号密码')
        try:challenge=OtpLoginChallenge.objects.select_for_update().get(pk=raw,account=account,scope=scope)
        except (OtpLoginChallenge.DoesNotExist,ValueError,ValidationError):
            return _failure('验证请求无效，请重新输入账号密码')
        if challenge.consumed or challenge.expires_at<=timezone.now() or challenge.attempts>=5 or challenge.password_fingerprint!=_challenge_fingerprint(account, setup_only=setup_only):
            return _failure('验证请求已失效，请重新输入账号密码')
        challenge.attempts+=1
        challenge.save(update_fields=['attempts'])
        code=data.get('otpCode','')
        if not isinstance(code,str) or len(code)>32:return _failure('请输入动态验证码或备用恢复码')
        recovery_used=False
        backup_codes=[]
        if credential is None:
            if not challenge.secret_ciphertext:return _failure('请重新开始绑定')
            try:secret=decrypt_secret(challenge.secret_ciphertext)
            except ValueError as exc:return _failure(str(exc))
            counter=matching_counter(secret,code)
            if counter is None:return _failure('动态验证码错误、已使用或已过期')
            backup_codes=_generate_recovery_codes()
            credential=OtpCredential.objects.create(account=account,secret_ciphertext=challenge.secret_ciphertext,
                last_counter=counter,recovery_hashes=[recovery_hash(code) for code in backup_codes])
        else:
            if challenge.secret_ciphertext:return _failure('账号已完成绑定，请重新登录')
            try:recovery_used=consume_bound_otp(credential,code)
            except ValueError as exc:return _failure(str(exc))
        challenge.consumed=True;challenge.save(update_fields=['consumed'])
        return {'otp_verified':True,'recoveryCodes':backup_codes,'recoveryCodeUsed':recovery_used}


OTP_REPLACE_SCOPE = 'otp_replace'
OTP_REPLACE_COOLDOWN = timedelta(minutes=10)
OTP_REPLACE_CHALLENGE_TTL = timedelta(minutes=10)
OTP_REPLACE_MAX_PENDING = 5
OTP_REPLACE_MAX_ATTEMPTS = 5


class _ReplaceAbort(Exception):
    def __init__(self, response):
        self.response = response


def _replace_fingerprint(account, credential):
    base = _challenge_fingerprint(account, setup_only=True)
    return hashlib.sha256(f'{base}|otp-version:{credential.version}'.encode()).hexdigest()


def _audit_otp_replace(account, event, status, path):
    # Audit rows never carry secrets, dynamic codes or recovery codes.
    from console.models import AdminAuditLog
    AdminAuditLog.objects.create(
        operator_account=account,
        operator_name=account.username[:150],
        method='POST',
        path=(path or 'otp-setup')[:255],
        resource='otp_replace',
        object_id=str(account.pk),
        request_body={'event': event},
        status_code=status,
    )


def replace_otp(account, data, path=''):
    """Two-step authenticator replacement for the signed-in account's own factor."""
    if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from stores.context import current_database
        if account._state.db != current_database():
            return _failure('账号所属门店已变化，请重新登录')
    step = data.get('step') or ('confirm' if data.get('otpChallenge') else 'start')
    if step == 'start':
        return _start_otp_replace(account, data)
    if step == 'confirm':
        return _confirm_otp_replace(account, data, path)
    return _failure('换绑请求无效，请重新发起换绑')


def _start_otp_replace(account, data):
    authenticated_password = account.password
    authenticated_cycle = account.business_cycle
    account_type = account.account_type
    code = data.get('otpCode', '')
    try:
        with transaction.atomic():
            account = ClubAccount.objects.select_for_update().get(pk=account.pk)
            if not account.is_active or not account.can_login or account.password != authenticated_password:
                raise _ReplaceAbort(_failure('账号状态或密码已变更，请重新登录'))
            if (account.account_type != account_type or (account_type in ('BOSS', 'PROVIDER')
                    and account.business_cycle != authenticated_cycle)):
                raise _ReplaceAbort(_failure('账号所属门店身份已变化，请重新登录'))
            credential = OtpCredential.objects.select_for_update().filter(account=account).first()
            if credential is None:
                raise _ReplaceAbort(error_response(400, 'OTP_REPLACE_NOT_BOUND', '验证器尚未绑定，不能换绑'))
            now = timezone.now()
            if credential.enabled_at and now - credential.enabled_at < OTP_REPLACE_COOLDOWN:
                raise _ReplaceAbort(error_response(429, 'OTP_REPLACE_COOLDOWN', '换绑过于频繁，请10分钟后再试'))
            pending = OtpLoginChallenge.objects.filter(
                account=account, scope=OTP_REPLACE_SCOPE, consumed=False, expires_at__gt=now,
            ).count()
            if pending >= OTP_REPLACE_MAX_PENDING:
                raise _ReplaceAbort(error_response(429, 'OTP_REPLACE_LIMIT', '换绑请求过多，请稍后再试'))
            secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')
            challenge = OtpLoginChallenge.objects.create(
                account=account, scope=OTP_REPLACE_SCOPE,
                password_fingerprint=_replace_fingerprint(account, credential),
                secret_ciphertext=encrypt_secret(secret),
                expires_at=now + OTP_REPLACE_CHALLENGE_TTL,
            )
            try:
                consume_bound_otp(credential, code)
            except ValueError as exc:
                raise _ReplaceAbort(_failure(str(exc)))
            payload = _totp_enrollment_payload(
                account, OTP_REPLACE_SCOPE, secret, challenge, requires_setup=True,
            )
            return Response({'code': 0, 'msg': '请绑定新验证器并输入动态验证码', 'data': payload})
    except _ReplaceAbort as abort:
        return abort.response


def _confirm_otp_replace(account, data, path=''):
    raw = data.get('otpChallenge')
    if not isinstance(raw, str) or len(raw) != 36:
        return _failure('换绑请求无效，请重新发起换绑')
    code = data.get('otpCode', '')
    with transaction.atomic():
        account = ClubAccount.objects.select_for_update().get(pk=account.pk)
        if not account.is_active or not account.can_login:
            return _failure('账号状态或密码已变更，请重新登录')
        credential = OtpCredential.objects.select_for_update().filter(account=account).first()
        if credential is None:
            return error_response(400, 'OTP_REPLACE_NOT_BOUND', '验证器尚未绑定，不能换绑')
        try:
            challenge = OtpLoginChallenge.objects.select_for_update().get(
                pk=raw, account=account, scope=OTP_REPLACE_SCOPE)
        except (OtpLoginChallenge.DoesNotExist, ValueError, ValidationError):
            return _failure('换绑请求无效，请重新发起换绑')
        now = timezone.now()
        if challenge.consumed or challenge.expires_at <= now:
            return _failure('换绑请求已失效，请重新发起换绑')
        if challenge.password_fingerprint != _replace_fingerprint(account, credential):
            challenge.consumed = True
            challenge.save(update_fields=['consumed'])
            _audit_otp_replace(account, 'fingerprint_mismatch', 400, path)
            return _failure('换绑状态已变化，请重新发起')
        if challenge.attempts >= OTP_REPLACE_MAX_ATTEMPTS:
            challenge.consumed = True
            challenge.save(update_fields=['consumed'])
            return _failure('换绑验证码尝试过多，请重新发起换绑')
        challenge.attempts += 1
        update_fields = ['attempts']
        if challenge.attempts >= OTP_REPLACE_MAX_ATTEMPTS:
            # Release the pending quota as soon as the attempt budget is spent.
            challenge.consumed = True
            update_fields.append('consumed')
        challenge.save(update_fields=update_fields)
        if not isinstance(code, str) or len(code) > 32:
            return _failure('请输入动态验证码')
        if not challenge.secret_ciphertext:
            return _failure('换绑请求已失效，请重新发起换绑')
        try:
            secret = decrypt_secret(challenge.secret_ciphertext)
        except ValueError as exc:
            return _failure(str(exc))
        counter = matching_counter(secret, code)
        if counter is None:
            return _failure('动态验证码错误、已使用或已过期')
        recovery_codes = _generate_recovery_codes()
        credential.secret_ciphertext = challenge.secret_ciphertext
        credential.version = uuid.uuid4()
        credential.last_counter = counter
        credential.recovery_hashes = [recovery_hash(value) for value in recovery_codes]
        credential.enabled_at = now
        credential.save(update_fields=[
            'secret_ciphertext', 'version', 'last_counter', 'recovery_hashes', 'enabled_at',
        ])
        challenge.consumed = True
        challenge.save(update_fields=['consumed'])
        OtpLoginChallenge.objects.filter(
            account=account, consumed=False, scope__in=('setup', OTP_REPLACE_SCOPE),
        ).update(consumed=True)
        _audit_otp_replace(account, 'replaced', 200, path)
        return Response({'code': 0, 'data': {
            'isOtpBound': True, 'recoveryCodes': recovery_codes,
        }})
