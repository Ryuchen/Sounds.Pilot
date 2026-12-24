"""Short-lived media capabilities, issued only to the resource's current reader.

Signed URLs expire after 15 minutes and every read rechecks the record.
SA05 audition recordings also require the original buyer's current Bearer login.
"""
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.conf import settings
from django.core import signing
from django.db import DatabaseError, InterfaceError
from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.static import serve
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.tokens import account_for_claims
from stores.context import current_store
from stores.media import media_root, store_slug, with_store_query

from .media_access import reader_for
from common.api_envelope import error_from_status

SALT = 'pilot.private-media.v1'
MAX_AGE = 15 * 60
PRIVATE_FIELDS = {
    'users.voicerecording': ('audio',),
    'users.providerregistration': ('id_front', 'id_back', 'deposit_proof'),
    'wallet.providerreport': ('proof_image', 'entry_image', 'completion_image'),
    'wallet.providerreportimage': ('image',),
    'orders.orderparticipationsegment': ('entry_image', 'completion_image'),
    'orders.ordersegmentreportimage': ('image',),
    'orders.ordersegmentreportsubmission': ('entry_image', 'completion_image'),
    'orders.ordersegmentsubmissionimage': ('image',),
    'wallet.rechargerecord': ('proof_image',),
    'wallet.cashdeposittopup': ('proof_image',),
    'wallet.storecardcashproof': ('proof_image',),
    'wallet.storecardbankentry': ('proof_image',),
    'users.escortprofile': ('cheat_proof',),
    'chat.chatmessage': ('image',),
    'orders.orderroommessageimage': ('image',),
}
PUBLIC_PREFIXES = (
    'accounts/avatars/', 'customers/avatars/', 'escorts/avatars/',
    'escorts/videos/', 'escorts/voice_cards/', 'game_categories/', 'banners/', 'club-catalog/',
    'stores/logos/', 'platform/logos/',
)


def public_media_path(url):
    """Fail closed for unknown media folders, including encoded traversal."""
    path = unquote(urlsplit(str(url)).path)
    if path.startswith(settings.MEDIA_URL):
        path = path[len(settings.MEDIA_URL):]
    if '\\' in path or any(part in ('.', '..', '') for part in path.split('/')):
        return False
    return path.startswith(PUBLIC_PREFIXES)


def may_read(account, obj, *, application_voice=None):
    """账号状态先过关，再交给文件所属 app 的读取判定。"""
    if not account or not account.is_active or not account.can_login:
        return False
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER):
        if not account.license_membership_active:
            return False
    reader = reader_for(obj._meta.label_lower)
    return reader is not None and reader(account, obj, application_voice)


def _fingerprint(field):
    return hashlib.sha256(field.name.encode('utf-8')).hexdigest()


def _ticket_matches_account(grant, account):
    """A link belongs to the identity and membership that received it."""
    if not account or grant.get('account') != account.pk or grant.get('account_type') != account.account_type:
        return False
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER):
        return (account.license_membership_active and type(grant.get('business_cycle')) is int
                and grant['business_cycle'] == account.business_cycle)
    return True


def _may_read_grant(account, obj, grant):
    if 'application_voice' in grant:
        proof = grant['application_voice']
        if ('audition_candidate' in grant or obj._meta.label_lower != 'users.voicerecording'
                or not isinstance(proof, dict)):
            return False
        return may_read(account, obj, application_voice=proof)
    if 'audition_candidate' not in grant:
        return may_read(account, obj)
    if (obj._meta.label_lower != 'users.voicerecording' or not account or not account.is_active
            or not account.can_login or not account.license_membership_active):
        return False
    from orders.staff_auditions import can_listen
    return can_listen(account, obj, grant['audition_candidate'])


def _signed_url(request, grant):
    ticket = signing.dumps(grant, salt=SALT, compress=True)
    url = with_store_query(f'/api/media/private/{ticket}/')
    return request.build_absolute_uri(url) if hasattr(request, 'build_absolute_uri') else url


def _reread_account(request, account_pk):
    """票据重核与批量签发共用的账号重读：正式会话取 claims，其余按原 pk 重读。"""
    if isinstance(getattr(request, 'successful_authenticator', None), ClubAccountAuthentication):
        return account_for_claims(request.auth)
    return ClubAccount.objects.filter(pk=account_pk).first()


def _recheck_application_voice(request, obj, grant):
    """Recheck the original reader and verified recording after file I/O."""
    try:
        account = _reread_account(request, grant['account'])
        if not _ticket_matches_account(grant, account):
            return False
        current = type(obj).objects.filter(pk=obj.pk, owner_id=obj.owner_id, audio=obj.audio.name,
            request_fingerprint=obj.request_fingerprint, title=obj.title, size=obj.size,
            content_type=obj.content_type).first()
        return current is not None and _may_read_grant(account, current, grant)
    except TokenError:
        return False
    except (DatabaseError, InterfaceError) as exc:
        raise ClubAccountAuthenticationUnavailable() from exc


def _voice_availability():
    """按需取 users 的录音校验函数，避免加载期 common 反向依赖 users。"""
    from users import voice_availability
    return voice_availability


def _media_grant(account, field, *, audition_candidate=None, application_voice=None):
    """纯构造票据；账号、门店与字段白名单不通过时返回 None。"""
    if not account or not field:
        return None
    obj = field.instance
    label = obj._meta.label_lower
    if not obj.pk or field.field.name not in PRIVATE_FIELDS.get(label, ()):
        return None
    grant = {
        'account': account.pk, 'account_type': account.account_type,
        'business_cycle': account.business_cycle if account.account_type in
            (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER) else None,
        'model': label, 'pk': obj.pk,
        'field': field.field.name, 'file': _fingerprint(field),
        'store_slug': store_slug(),
        **({'audition_candidate': audition_candidate} if audition_candidate is not None else {}),
    }
    if application_voice is not None:
        grant['application_voice'] = {
            'id': application_voice.pk, 'application_id': application_voice.application_id,
            'order_id': application_voice.application.order_id,
        }
    return grant


def private_media_url(request, field, *, audition_candidate=None, application_voice=None):
    if current_store() is None:
        return ''
    account = getattr(request, 'account', None)
    grant = _media_grant(account, field, audition_candidate=audition_candidate,
                         application_voice=application_voice)
    if grant is None:
        return ''
    obj = field.instance
    if not _may_read_grant(account, obj, grant):
        return ''
    if application_voice is not None:
        if not _voice_availability().recording_available(obj, verify_content=True) or not _recheck_application_voice(request, obj, grant):
            return ''
    return _signed_url(request, grant)


def pending_application_voice_urls(request, voices):
    """本店老板同一订单报名列表批量签发，避免逐条录音重复查库。"""
    if current_store() is None:
        return {}
    account = getattr(request, 'account', None)
    if not account or not voices:
        return {}
    from users.media_access import read_voice_recording, readable_pending_voices
    if reader_for('users.voicerecording') is not read_voice_recording:
        return {}
    allowed = readable_pending_voices(account, voices)
    if not allowed:
        return {}
    availability = _voice_availability()
    verified = [voice for voice in voices
                if voice.pk in allowed and availability.recording_available(voice.recording, verify_content=True)]
    if not verified:
        return {}
    try:
        current_account = _reread_account(request, account.pk)
        recheck = readable_pending_voices(current_account, verified)
    except TokenError:
        return {}
    except (DatabaseError, InterfaceError) as exc:
        raise ClubAccountAuthenticationUnavailable() from exc
    if current_account is None:
        return {}
    urls = {}
    for voice in verified:
        if voice.pk not in recheck:
            continue
        grant = _media_grant(account, voice.recording.audio, application_voice=voice)
        if grant is None or not _ticket_matches_account(grant, current_account):
            continue
        urls[voice.pk] = _signed_url(request, grant)
    return urls


class RenewPrivateMediaView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        """Reissue a capability after rechecking the current reader and file."""
        ticket = request.data.get('ticket', '')
        try:
            if not isinstance(ticket, str) or len(ticket) > 2048:
                raise Http404
            if current_store() is None:
                raise Http404
            # An expired signature identifies the file only; current API login,
            # account identity, ownership and permissions are required anew.
            grant = signing.loads(ticket, salt=SALT)
            if grant.get('store_slug') != store_slug():
                raise Http404
            if not _ticket_matches_account(grant, request.account):
                raise Http404
            if grant['field'] not in PRIVATE_FIELDS.get(grant['model'], ()):
                raise Http404
            obj = apps.get_model(grant['model']).objects.filter(pk=grant['pk']).first()
            if obj is None or not _may_read_grant(request.account, obj, grant):
                raise Http404
            field = getattr(obj, grant['field'])
            if not field or _fingerprint(field) != grant['file']:
                raise Http404
            if grant['model'] == 'users.voicerecording':
                if not _voice_availability().recording_available(obj, verify_content=True):
                    raise Http404
                if 'application_voice' in grant and not _recheck_application_voice(request, obj, grant):
                    raise Http404
            url = (private_media_url(request, field, audition_candidate=grant['audition_candidate'])
                   if 'audition_candidate' in grant else _signed_url(request, grant))
            return Response({'code': 0, 'data': {'url': url}})
        except (signing.BadSignature, KeyError, TypeError, ValueError, Http404):
            return error_from_status(404, '图片已变更或无查看权限，请刷新列表')


def _local_file(field):
    """Existing local storage only. Never serve outside MEDIA_ROOT via symlinks."""
    name = field.name
    if not name or '\\' in name or PurePosixPath(name).is_absolute() or '..' in name.split('/'):
        raise Http404
    root = media_root()
    path = Path(field.path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Http404
    return path


@never_cache
@require_safe
def private_media(request, ticket):
    try:
        if current_store() is None:
            raise Http404
        grant = signing.loads(ticket, salt=SALT, max_age=MAX_AGE)
        if grant.get('store_slug') != store_slug():
            raise Http404
        label, field_name = grant['model'], grant['field']
        if field_name not in PRIVATE_FIELDS.get(label, ()):
            raise Http404
        audition_candidate = grant.get('audition_candidate')
        if 'audition_candidate' in grant:
            if type(audition_candidate) is not int or audition_candidate <= 0:
                raise Http404
            authenticated = ClubAccountAuthentication().authenticate(request)
            account = request.account if authenticated is not None else None
        else:
            account = ClubAccount.objects.filter(pk=grant['account']).first()
        obj = apps.get_model(label).objects.filter(pk=grant['pk']).first()
        if (obj is None or not _ticket_matches_account(grant, account)
                or not _may_read_grant(account, obj, grant)):
            raise Http404
        field = getattr(obj, field_name)
        if not field or _fingerprint(field) != grant['file']:
            raise Http404
        # Infer the media type from actual image bytes, never a user filename.
        handle = _local_file(field).open('rb')
        try:
            if label in ('orders.orderroommessageimage', 'wallet.storecardcashproof', 'wallet.storecardbankentry'):
                from orders.room_image_integrity import image_matches
                if not image_matches(handle, obj.content_sha256):
                    raise Http404
                handle.seek(0)
            if label == 'users.voicerecording':
                if not _voice_availability().recording_matches(obj, handle, verify_content=True):
                    raise Http404
                if 'application_voice' in grant and not _recheck_application_voice(request, obj, grant):
                    raise Http404
                handle.seek(0)
                from .audio_ranges import audio_response
                response = audio_response(request, handle, obj.content_type)
                response['Cache-Control'] = 'private, no-store, max-age=0'
                response['Referrer-Policy'] = 'no-referrer'
                response['X-Content-Type-Options'] = 'nosniff'
                return response
            picture = Image.open(handle)
            content_type = Image.MIME.get(picture.format)
            if content_type not in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'):
                raise Http404
            handle.seek(0)
            from .catalog_images import DISPLAY_MAX_BYTES, compress_catalog_image
            # Bank evidence must match the digest used for financial review.
            if label != 'wallet.storecardbankentry' and field.size > DISPLAY_MAX_BYTES:
                display, _ = compress_catalog_image(handle)
                handle.close()
                handle = BytesIO(display)
                content_type = 'image/jpeg'
            response = FileResponse(handle, content_type=content_type)
        except Exception:
            handle.close()
            raise
    except ClubAccountAuthenticationUnavailable:
        response = HttpResponse(status=503)
    except (signing.BadSignature, KeyError, TypeError, ValueError, OSError,
            UnidentifiedImageError, Image.DecompressionBombError, Http404, AuthenticationFailed):
        response = HttpResponse(status=404)
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_safe
def public_media(request, path):
    if not public_media_path(path):
        raise Http404
    if path.startswith('platform/logos/'):
        root = Path(settings.MEDIA_ROOT).resolve() / 'platform'
        path = path[len('platform/'):]
    else:
        root = media_root()
    if not (root / path).resolve().is_relative_to(root):
        raise Http404
    return serve(request, path, document_root=root)
