"""Share a boss's own store and membership cycle as a signed reference."""
from django.core import signing
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from stores.context import current_store

from .views import IsBoss


SOURCE_VERSION = 1
SIGNING_SALT = 'pilot.boss-invite-code'


class InviteCodeUnavailable(APIException):
    status_code = 409
    default_code = 'INVITE_CODE_UNAVAILABLE'
    default_detail = '邀请码无效或不适用于本店，请让邀请人重新获取'


def active_boss(account):
    return bool(account and account.account_type == ClubAccount.AccountType.BOSS
                and account.is_active and account.can_login and account.can_view and account.license_membership_active)


def invite_source(account, store):
    return {'version': SOURCE_VERSION, 'store_id': store.pk, 'store_slug': store.slug,
            'inviter_account_id': account.pk, 'inviter_business_cycle': account.business_cycle}


def read_invite_code(code, store):
    try:
        source = signing.Signer(salt=SIGNING_SALT).unsign_object(code)
    except (signing.BadSignature, ValueError):
        raise InviteCodeUnavailable() from None
    if (not isinstance(source, dict) or type(source.get('version')) is not int or source['version'] != SOURCE_VERSION
            or source.get('store_id') != store.pk or source.get('store_slug') != store.slug
            or type(source.get('inviter_account_id')) is not int or not 0 < source['inviter_account_id'] < 2 ** 63):
        raise InviteCodeUnavailable()
    return source


class BossInviteCodeView(APIView):
    permission_classes = [IsBoss]

    def get(self, request):
        store, account = current_store(), request.account
        if not store or account._state.db != store.database_alias or not active_boss(account):
            raise PermissionDenied('无法核验本店老板身份')
        if request.query_params:
            raise ValidationError('邀请码只从当前老板账号获取')
        code = signing.Signer(salt=SIGNING_SALT).sign_object(invite_source(account, store))
        return Response({'code': 0, 'data': {'invite_code': code, 'source_version': SOURCE_VERSION}},
                        headers={'Cache-Control': 'no-store'})
