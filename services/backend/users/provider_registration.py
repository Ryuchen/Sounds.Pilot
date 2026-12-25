"""Public enrollment credentials never grant provider access before manual approval."""
import base64
import hashlib
import hmac
import json
import re
import warnings
from datetime import UTC, date
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from stores.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import IntegrityError
from stores.db import transaction
from django.utils import timezone
from PIL import Image, UnidentifiedImageError
from rest_framework import serializers
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from common.canonical_json import canonical_json
from engagement.db_conflict import api_lock_conflict
from stores.closure import closure_refusal_response
from stores.context import current_store
from users.models import CustomUser, ProviderRegistration
from users.recruitment_models import POSITION_CODE_PATTERN, RecruitmentPosition, RecruitmentPositionRule, RecruitmentResult
from wallet.club_rules import deposit_target, deposit_rules_for_api
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id
from common.api_envelope import error_from_status

IMAGE_FIELDS = ('id_front', 'id_back', 'deposit_proof')
RECRUITMENT_FIELDS = ('position_code', 'expected_position_version', 'client_request_id')


def _cipher(key):
    digest = hashlib.sha256(('pilot.registration.identity.v1:' + key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_identity(value):
    return _cipher(settings.SECRET_KEY).encrypt(value.encode()).decode()


def decrypt_identity(value):
    for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS):
        try:
            return _cipher(key).decrypt(value.encode()).decode()
        except InvalidToken:
            continue
    raise ValueError('实名资料解密失败')


def identity_hash(value, key=None):
    return hmac.new(
        (key or settings.SECRET_KEY).encode(),
        ('pilot.registration.identity.v1:' + value).encode(), hashlib.sha256,
    ).hexdigest()


def validate_identity(value):
    value = value.strip().upper()
    if not re.fullmatch(r'[1-9][0-9]{16}[0-9X]', value):
        raise serializers.ValidationError('请输入18位身份证号码')
    try:
        birth = date(int(value[6:10]), int(value[10:12]), int(value[12:14]))
        if birth > timezone.localdate() or birth.year < 1900:
            raise ValueError
    except ValueError:
        raise serializers.ValidationError('身份证出生日期不正确') from None
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    expected = '10X98765432'[sum(int(n) * weight for n, weight in zip(value[:17], weights)) % 11]
    if not hmac.compare_digest(value[-1], expected):
        raise serializers.ValidationError('身份证号码校验不通过，请检查')
    return value


def validate_picture(upload):
    if upload.size > 5 * 1024 * 1024:
        raise serializers.ValidationError('每张照片不能超过5MB')
    try:
        upload.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(upload) as picture:
                suffix = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}.get(picture.format)
                if not suffix or picture.width * picture.height > 30_000_000:
                    raise ValueError
                picture.verify()
            upload.seek(0)
            with Image.open(upload) as picture:
                picture.load()
        upload.seek(0)
    except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        raise serializers.ValidationError('请上传有效的JPG、PNG或WebP照片') from None
    upload.name = uuid4().hex + suffix
    return upload


class RegistrationCredentials(serializers.Serializer):
    username = serializers.CharField(max_length=32)
    password = serializers.CharField(min_length=8, max_length=128, trim_whitespace=False, write_only=True)

    def validate_username(self, value):
        value = value.strip().lower()
        if not re.fullmatch(r'[a-z0-9_]{4,32}', value):
            raise serializers.ValidationError('账号需为4至32位字母、数字或下划线')
        return value


class RegistrationSubmission(RegistrationCredentials):
    phone = serializers.RegexField(r'^1[3-9][0-9]{9}$', max_length=11)
    real_name = serializers.CharField(min_length=2, max_length=50)
    id_number = serializers.CharField(max_length=18, validators=[validate_identity], write_only=True)
    display_name = serializers.CharField(max_length=50)
    id_front = serializers.ImageField(validators=[validate_picture])
    id_back = serializers.ImageField(validators=[validate_picture])
    deposit_mode = serializers.ChoiceField(choices=['CASH', 'EARNINGS'], default='CASH')
    deposit_proof = serializers.ImageField(validators=[validate_picture], required=False)
    position_code = serializers.RegexField(rf'\A{POSITION_CODE_PATTERN}\Z', max_length=32, required=False)
    expected_position_version = serializers.IntegerField(min_value=1, max_value=2147483647, required=False)
    client_request_id = serializers.CharField(max_length=64, required=False)

    def validate_display_name(self, value):
        if 'position_code' not in self.initial_data:
            self.check_display_name(value)
        return value

    def check_display_name(self, value):
        from common.compliance import check_content
        self._compliance_result = check_content('PROVIDER_REGISTRATION_DISPLAY_NAME', value)

    def validate(self, attrs):
        if attrs['deposit_mode'] == 'CASH' and not attrs.get('deposit_proof'):
            raise serializers.ValidationError({'deposit_proof': '现金押金须上传交付凭证'})
        attrs['id_number'] = validate_identity(attrs['id_number'])
        if any(field in attrs for field in RECRUITMENT_FIELDS):
            if not all(field in attrs for field in RECRUITMENT_FIELDS):
                raise serializers.ValidationError('岗位报名须填写岗位代码、规则版本和请求编号')
            request_id = normalize_request_id(attrs['client_request_id'])
            if request_id.startswith(DERIVED_KEY_PREFIX):
                raise serializers.ValidationError({'client_request_id': '请求编号不可使用服务端保留前缀'})
            attrs['client_request_id'] = request_id
        return attrs


def recruitment_summary(row):
    if row.recruitment_rule_id is None:
        return None
    rule = row.recruitment_rule
    return {'position_code': rule.position.code, 'version': rule.version}


def public_summary(row):
    summary = {
        'id': row.pk, 'username': row.username, 'display_name': row.display_name,
        'status': row.status, 'status_display': row.get_status_display(),
        'review_note': row.review_note, 'reviewed_at': row.reviewed_at,
        'submitted_at': row.submitted_at, 'revision': row.revision,
        'deposit_required': row.deposit_required, 'deposit_mode': row.deposit_mode,
        'level_name': row.level.name if row.level_id else '',
    }
    if row.recruitment_rule_id is not None:
        summary['recruitment'] = recruitment_summary(row)
    return summary


def public_recruitment_progress(row):
    results = RecruitmentResult.for_current_application(row)
    training = results.filter(stage=RecruitmentResult.Stage.TRAINING).first()
    assessment = results.filter(stage=RecruitmentResult.Stage.ASSESSMENT).first()
    valid_until = (assessment.valid_until.astimezone(UTC).isoformat()
                   if assessment and assessment.valid_until else None)
    return {
        'training': {'passed': training.passed} if training else None,
        'assessment': {'passed': assessment.passed, 'valid_until': valid_until} if assessment else None,
    }


def _error(message, status=400, fields=None):
    extra = {'data': {'fields': fields}} if fields else {}
    return error_from_status(status, message, **extra)


def _validate(serializer):
    if not serializer.is_valid():
        return _error('请检查注册资料', fields=serializer.errors)
    return None


def _duplicates(data, exclude=None):
    registrations = ProviderRegistration.objects.all()
    if exclude:
        registrations = registrations.exclude(pk=exclude)
    hashes = [identity_hash(data['id_number'], key) for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)]
    return (
        registrations.filter(username__iexact=data['username']).exists()
        or registrations.filter(phone=data['phone']).exists()
        or registrations.filter(id_number_hash__in=hashes).exists()
        or ClubAccount.objects.filter(username__iexact=data['username']).exists()
        or CustomUser.objects.filter(username__iexact=data['username']).exists()
        or ClubAccount.objects.filter(account_type='PROVIDER', phone=data['phone']).exists()
    )


def _assign(row, data):
    row.username = data['username']
    row.phone = data['phone']
    row.password_hash = make_password(data['password'])
    row.real_name = data['real_name']
    row.id_number_ciphertext = encrypt_identity(data['id_number'])
    row.id_number_hash = identity_hash(data['id_number'])
    row.id_number_last4 = data['id_number'][-4:]
    row.display_name = data['display_name']
    row.deposit_mode = data['deposit_mode']
    row.deposit_required = deposit_target(row.deposit_mode)
    for field in IMAGE_FIELDS:
        setattr(row, field, data.get(field, ''))


def _delete_files(files):
    for storage, name in files:
        if name:
            storage.delete(name)


def _saved_files(row):
    return [(getattr(row, name).storage, getattr(row, name).name)
            for name in IMAGE_FIELDS if getattr(row, name)._committed]


def _recruitment_request_fingerprints(data):
    content = {field: value for field, value in data.items() if field not in (*IMAGE_FIELDS, 'password')}
    for field in IMAGE_FIELDS:
        if field not in data:
            continue
        upload = data[field]
        digest = hashlib.sha256()
        for chunk in upload.chunks():
            digest.update(chunk)
        upload.seek(0)
        content[field] = digest.hexdigest()
    payload = 'pilot.recruitment.initial.v1:' + canonical_json(content, ascii_safe=False, compact=False)
    return tuple(hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
                 for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS))


def _recruitment_replay(data, fingerprints):
    existing = ProviderRegistration.objects.filter(username__iexact=data['username'],
        recruitment_request_id=data['client_request_id'], recruitment_rule__isnull=False).first()
    if existing is None:
        return None
    if (not check_password(data['password'], existing.password_hash)
            or not any(hmac.compare_digest(existing.recruitment_request_fingerprint, fingerprint)
                       for fingerprint in fingerprints)):
        return _error('请求编号已用于其他报名内容，请查询申请状态', 409)
    response = existing.recruitment_initial_response
    if (not isinstance(response, dict) or response.get('id') != existing.pk
            or response.get('recruitment') != recruitment_summary(existing)
            or response.keys() != public_summary(existing).keys()):
        return _error('原报名凭证待核对，请查询申请状态', 409)
    return Response({'code': 0, 'data': response}, status=201, headers={'Cache-Control': 'no-store'})


class PublicRegistrationView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @api_lock_conflict
    def post(self, request):
        serializer = RegistrationSubmission(data=request.data)
        invalid = _validate(serializer)
        if invalid is not None:
            return invalid
        data = serializer.validated_data
        row = ProviderRegistration()
        fingerprints = _recruitment_request_fingerprints(data) if 'position_code' in data else ()
        try:
            with transaction.atomic():
                if fingerprints:
                    position = RecruitmentPosition.objects.select_for_update().filter(code=data['position_code']).first()
                    replay = _recruitment_replay(data, fingerprints)
                    if replay is not None:
                        return replay
                    rule = position.rules.order_by('-version').first() if position else None
                    if rule is None or not rule.accepting or rule.version != data['expected_position_version']:
                        return _error('岗位规则已变化或岗位暂停报名，请刷新后重试', 409)
                    try:
                        serializer.check_display_name(data['display_name'])
                    except serializers.ValidationError as exc:
                        return _error('请检查注册资料', fields={'display_name': exc.detail})
                    row.recruitment_rule = rule
                    row.recruitment_request_id = data['client_request_id']
                    row.recruitment_request_fingerprint = fingerprints[0]
                if _duplicates(data):
                    return _error('账号、手机号或实名资料已有申请，请查询申请状态或联系客服', 409)
                _assign(row, data)
                denied = closure_refusal_response(current_store())
                if denied is not None:
                    if denied.status_code == 409:
                        denied.data['msg'] = '本店处于闭店公示或待结清阶段，暂不接受新陪玩注册'
                    return denied
                row.save()
                from common.compliance import (
                    PROVIDER_REGISTRATION_DISPLAY_NAME, record_content_receipt,
                )
                if serializer._compliance_result is not None:
                    record_content_receipt(
                        'provider_registration', row.pk, PROVIDER_REGISTRATION_DISPLAY_NAME,
                        serializer._compliance_result, actor_label='PUBLIC_REGISTRATION',
                    )
                if fingerprints:
                    row.recruitment_initial_response = json.loads(JSONRenderer().render(public_summary(row)))
                    row.save(update_fields=['recruitment_initial_response'])
        except IntegrityError:
            _delete_files(_saved_files(row))
            if fingerprints:
                replay = _recruitment_replay(data, fingerprints)
                if replay is not None:
                    return replay
            return _error('该资料已有申请，请查询申请状态或联系客服', 409)
        except Exception:
            _delete_files(_saved_files(row))
            raise
        return Response({'code': 0, 'data': row.recruitment_initial_response or public_summary(row)},
                        status=201, headers={'Cache-Control': 'no-store'})


class RegistrationStatusView(PublicRegistrationView):
    def post(self, request):
        serializer = RegistrationCredentials(data=request.data)
        invalid = _validate(serializer)
        if invalid is not None:
            return invalid
        data = serializer.validated_data
        row = ProviderRegistration.objects.select_related('level', 'recruitment_rule__position').filter(
            username__iexact=data['username'],
        ).first()
        encoded = row.password_hash if row else make_password('nonexistent-registration')
        if not check_password(data['password'], encoded) or row is None:
            return _error('账号或密码不正确', 400)
        summary = public_summary(row)
        if row.recruitment_rule_id is not None:
            summary['recruitment_progress'] = public_recruitment_progress(row)
        return Response({'code': 0, 'data': summary}, headers={'Cache-Control': 'no-store'})


class RegistrationResubmitView(PublicRegistrationView):
    def post(self, request):
        serializer = RegistrationSubmission(data=request.data)
        invalid = _validate(serializer)
        if invalid is not None:
            return invalid
        data = serializer.validated_data
        if 'position_code' in data:
            return _error('补交资料沿用原岗位和规则版本，请移除首次报名字段')
        row = None
        new_files = []
        replaced_images = False
        try:
            with transaction.atomic():
                row = ProviderRegistration.objects.select_for_update().filter(username__iexact=data['username']).first()
                if row is None or not check_password(data['password'], row.password_hash):
                    return _error('账号或密码不正确', 400)
                if row.status != 'REJECTED':
                    return _error('仅需补充资料的申请可以重新提交', 409)
                if _duplicates(data, row.pk):
                    return _error('手机号或实名资料已有申请，请联系客服', 409)
                old_files = [(getattr(row, name).storage, getattr(row, name).name) for name in IMAGE_FIELDS]
                _assign(row, data)
                replaced_images = True
                row.status = 'PENDING'
                row.revision += 1
                row.review_note = ''
                row.reviewer = None
                row.reviewed_at = None
                row.submitted_at = timezone.now()
                row.save()
                from common.compliance import (
                    PROVIDER_REGISTRATION_DISPLAY_NAME, record_content_receipt,
                )
                if serializer._compliance_result is not None:
                    record_content_receipt(
                        'provider_registration', row.pk, PROVIDER_REGISTRATION_DISPLAY_NAME,
                        serializer._compliance_result, actor_label='PUBLIC_REGISTRATION',
                    )
                new_files = _saved_files(row)
                transaction.on_commit(lambda: _delete_files(old_files))
        except IntegrityError:
            _delete_files(_saved_files(row) if replaced_images else new_files)
            return _error('资料与其他申请冲突，请联系客服', 409)
        except Exception:
            _delete_files(_saved_files(row) if replaced_images else new_files)
            raise
        return Response({'code': 0, 'data': public_summary(row)}, headers={'Cache-Control': 'no-store'})


class PublicRegistrationRulesView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        rules = RecruitmentPositionRule.current_rules().filter(accepting=True).select_related('position')
        positions = [{'code': rule.position.code, 'title': rule.title, 'version': rule.version}
                     for rule in rules.order_by('position__code')]
        return Response({'code': 0, 'data': {**deposit_rules_for_api(), 'recruitment_positions': positions}})
