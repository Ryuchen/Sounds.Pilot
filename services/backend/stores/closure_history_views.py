"""Store-domain read-only closure history endpoints and self-service session."""
from collections.abc import Mapping

from django.db import DatabaseError, InterfaceError
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount, OtpCredential
from club_accounts.otp import otp_login_gate
from club_accounts.services import authenticate_account
from common.api_envelope import error_from, error_response, json_response
from users.password_login import (
    PasswordSmsError, resend_password_sms, sms_payload, start_password_sms, verify_password_sms,
)
from users.sms_transport import SmsUnavailable

from .closure import ClosureError
from .closure_history import (
    assert_self_service_window, issue_closure_history_token, read_cards,
    read_closure_window, read_orders, read_transactions, read_withdrawals,
    staff_store_orders, staff_store_transactions,
)
from .context import current_database, current_store


def _unavailable():
    return json_response({
        'code': 503, 'errorCode': 'CLOSURE_HISTORY_UNAVAILABLE',
        'msg': '闭店历史查询服务暂不可用，请稍后重试',
    }, 503)


def _parse_account_id(request):
    raw = request.query_params.get('account_id')
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit() or not 0 < int(raw) < 2 ** 63:
        raise ClosureError('account_id 无效')
    return int(raw)


class IsClosureHistoryOwner(BasePermission):
    message = '请使用闭店历史本人只读令牌'

    def has_permission(self, request, view):
        account = getattr(request, 'account', None)
        token = getattr(request, 'auth', None)
        if account is None or token is None:
            return False
        return bool(token.get('closure_history_only') is True)


class IsClosureHistoryStoreStaff(BasePermission):
    message = '需要店内订单查看授权'

    def has_permission(self, request, view):
        account = getattr(request, 'account', None)
        if (not isinstance(account, ClubAccount)
                or account.account_type != ClubAccount.AccountType.STAFF
                or account._state.db != current_database()):
            return False
        from console.permissions import get_account_permissions, is_console_account
        if not is_console_account(account):
            return False
        return 'order:view' in get_account_permissions(account)


class ClosureHistorySessionView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = 'login'

    def post(self, request):
        try:
            store = current_store()
            if store is None:
                raise ClosureError('请从所属门店入口访问', 404, 'STORE_NOT_FOUND')
            finalization, expires_at, now = read_closure_window(store)
            assert_self_service_window(finalization, now)
            if not isinstance(request.data, Mapping):
                raise ClosureError('登录请求格式不正确')
            username = request.data.get('username') or ''
            password = request.data.get('password') or ''
            if (not isinstance(username, str) or not isinstance(password, str)
                    or len(username) > 200 or len(password) > 4096):
                raise ClosureError('账号和密码格式不正确')
            username = username.strip()
            if not username or not password:
                raise ClosureError('请输入账号和密码')
            account = None
            for account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER):
                candidate = authenticate_account(username, password, account_type=account_type)
                if candidate is not None:
                    account = candidate
                    break
            if (account is None or account._state.db != current_database()
                    or not account.license_membership_active):
                raise ClosureError('账号或密码错误', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
            data = request.data
            has_otp = OtpCredential.objects.filter(account=account).exists()
            use_sms = data.get('verificationMethod') == 'sms' or bool(data.get('smsChallenge'))
            if not use_sms and (data.get('otpChallenge') or has_otp):
                otp = otp_login_gate(account, data, 'closure', existing_only=True)
                if isinstance(otp, Response):
                    return json_response(otp.data, status=otp.status_code)
                credential = OtpCredential.objects.filter(account=account).first()
                if credential is None:
                    raise ClosureError('验证器未绑定或已失效，请重新选择短信验证', 401,
                                       'CLOSURE_HISTORY_AUTH_FAILED')
                token, token_expires_at = issue_closure_history_token(
                    account, expires_at, auth_method='password_otp', otp_credential=credential,
                )
                return self._issued(account, token, token_expires_at, expires_at)
            raw = data.get('smsChallenge')
            try:
                if data.get('resend') is True:
                    challenge = resend_password_sms(account, 'closure', raw)
                    return json_response({'code': 0, 'data': sms_payload(challenge)})
                if not raw:
                    challenge = start_password_sms(account, 'closure')
                    return json_response({'code': 0, 'data': sms_payload(challenge)})
                account = verify_password_sms(account, 'closure', raw, data.get('smsCode'))
                if account._state.db != current_database():
                    raise ClosureError('账号或密码错误', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
                token, token_expires_at = issue_closure_history_token(
                    account, expires_at, auth_method='password_sms',
                )
                return self._issued(account, token, token_expires_at, expires_at)
            except PasswordSmsError as error:
                return error_response(error.status, error.error_code, str(error))
            except SmsUnavailable as error:
                return error_response(503, 'SMS_UNAVAILABLE', str(error))
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()

    @staticmethod
    def _issued(account, token, token_expires_at, self_service_expires_at):
        return json_response({'code': 0, 'data': {
            'token': token,
            'expires_at': token_expires_at.isoformat(),
            'self_service_expires_at': self_service_expires_at.isoformat(),
            'account_id': account.pk,
            'account_type': account.account_type,
            'nickname': account.nickname or account.username,
        }})


class ClosureHistoryOwnerBase(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClosureHistoryOwner]

    def owner_window(self):
        store = current_store()
        if store is None:
            raise ClosureError('请从所属门店入口访问', 404, 'STORE_NOT_FOUND')
        finalization, expires_at, now = read_closure_window(store)
        assert_self_service_window(finalization, now)
        return finalization, expires_at, now


class ClosureHistoryMeSummaryView(ClosureHistoryOwnerBase):
    def get(self, request):
        try:
            account = request.account
            finalization, expires_at, now = self.owner_window()
            return json_response({'code': 0, 'data': {
                'account_id': account.pk,
                'account_type': account.account_type,
                'nickname': account.nickname or account.username,
                'finalized_at': finalization.finalized_at.isoformat(),
                'self_service_expires_at': expires_at.isoformat(),
                'now': now.isoformat(),
            }})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryMeTransactionsView(ClosureHistoryOwnerBase):
    def get(self, request):
        try:
            account = request.account
            finalization, expires_at, now = self.owner_window()
            items, meta = read_transactions(account.pk, account.account_type, request.query_params)
            data = {
                'finalized_at': finalization.finalized_at.isoformat(),
                'self_service_expires_at': expires_at.isoformat(),
                'now': now.isoformat(),
                'account_id': account.pk,
                'account_type': account.account_type,
                **meta,
                'items': items,
            }
            return json_response({'code': 0, 'data': data})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryMeOrdersView(ClosureHistoryOwnerBase):
    def get(self, request):
        try:
            account = request.account
            finalization, expires_at, now = self.owner_window()
            items, meta = read_orders(account.pk, account.account_type, request.query_params)
            data = {
                'finalized_at': finalization.finalized_at.isoformat(),
                'self_service_expires_at': expires_at.isoformat(),
                'now': now.isoformat(),
                'account_id': account.pk,
                'account_type': account.account_type,
                **meta,
                'items': items,
            }
            return json_response({'code': 0, 'data': data})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryMeCardsView(ClosureHistoryOwnerBase):
    def get(self, request):
        try:
            account = request.account
            finalization, expires_at, now = self.owner_window()
            items, meta = read_cards(account.pk, account.account_type, request.query_params)
            data = {
                'finalized_at': finalization.finalized_at.isoformat(),
                'self_service_expires_at': expires_at.isoformat(),
                'now': now.isoformat(),
                'account_id': account.pk,
                'account_type': account.account_type,
                **meta,
                'items': items,
            }
            return json_response({'code': 0, 'data': data})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryMeWithdrawalsView(ClosureHistoryOwnerBase):
    def get(self, request):
        try:
            account = request.account
            finalization, expires_at, now = self.owner_window()
            items, meta = read_withdrawals(account.pk, account.account_type, request.query_params)
            data = {
                'finalized_at': finalization.finalized_at.isoformat(),
                'self_service_expires_at': expires_at.isoformat(),
                'now': now.isoformat(),
                'account_id': account.pk,
                'account_type': account.account_type,
                **meta,
                'items': items,
            }
            return json_response({'code': 0, 'data': data})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryStoreOrdersView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClosureHistoryStoreStaff]

    def get(self, request):
        try:
            account_id = _parse_account_id(request)
            items, meta = staff_store_orders(account_id, request.query_params)
            return json_response({'code': 0, 'data': {**meta, 'items': items}})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class ClosureHistoryStoreTransactionsView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClosureHistoryStoreStaff]

    def get(self, request):
        try:
            account_id = _parse_account_id(request)
            items, meta = staff_store_transactions(account_id, request.query_params)
            return json_response({'code': 0, 'data': {**meta, 'items': items}})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
