"""Platform closure notice API and store-domain public announcement."""
from collections.abc import Mapping

from django.db import DatabaseError, InterfaceError
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from common.api_envelope import error_from, json_response
from .closure import (
    ClosureError, _reason, _request_id, initiate_closure, public_announcement, read_platform_closure,
    withdraw_closure, withdrawal_summary,
)
from .closure_simple import auto_clear_noncash, require_open_closure
from .context import store_context
from .db import transaction as store_transaction
from .context import current_store
from .hosts import is_admin_host
from .models import Store
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication
from .platform_permissions import platform_may


def _unavailable():
    return json_response({
        'code': 503, 'errorCode': 'CLOSURE_UNAVAILABLE', 'msg': '闭店公示服务暂不可用，请稍后重试',
    }, 503)


class PlatformClosureBase(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def authorized_store(self, request, pk, action):
        if not is_admin_host(request.get_host()):
            raise ClosureError('需要平台管理入口', 403, 'PLATFORM_FORBIDDEN')
        store = Store.objects.filter(pk=pk).first()
        if store is None:
            raise ClosureError('门店不存在', 404, 'STORE_NOT_FOUND')
        if not platform_may(request.platform_account, action, store_slug=store.slug):
            raise ClosureError('缺少该门店的闭店平台权限', 403, 'PLATFORM_FORBIDDEN')
        return store


class PlatformStoreClosureView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            return json_response({'code': 0, 'data': read_platform_closure(store)})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            required = {'reason_category', 'reason', 'client_request_id'}
            if (not isinstance(request.data, Mapping)
                    or not required.issubset(set(request.data))
                    or set(request.data) - required - {'notice_days'}):
                raise ClosureError('请填写停业原因类别、原因和请求编号')
            notice, outcome = initiate_closure(
                request.platform_account, store_id=store.pk,
                reason_category=request.data['reason_category'], reason=request.data['reason'],
                client_request_id=request.data['client_request_id'],
                notice_days=request.data.get('notice_days', 0),
            )
            return json_response({
                'code': 0, 'msg': ('门店已停业，新增业务已停止' if notice.notice_days == 0
                                  else '停业公示已登记，新增业务已停止，公示期满后进入余额结清'),
                'data': {
                    'closure_id': str(notice.pk), 'started_at': notice.started_at.isoformat(),
                    'notice_policy_version': notice.notice_policy_version,
                    'notice_days': notice.notice_days,
                    'earliest_settlement_at': notice.earliest_settlement_at.isoformat(),
                    'outcome': outcome, 'replayed': outcome == 'REPLAY',
                    'already_started': outcome == 'EXISTING',
                },
            }, 201 if outcome == 'CREATED' else 200)
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureWithdrawView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if not isinstance(request.data, Mapping) or set(request.data) != {'reason', 'client_request_id'}:
                raise ClosureError('请填写撤回原因和请求编号')
            withdrawal, outcome = withdraw_closure(
                request.platform_account, store_id=store.pk, reason=request.data['reason'],
                client_request_id=request.data['client_request_id'],
            )
            return json_response({
                'code': 0, 'msg': '停业已撤销，门店恢复新增业务；原记录保留',
                'data': {
                    **withdrawal_summary(withdrawal), 'status': 'WITHDRAWN',
                    'store_status': store.status, 'outcome': outcome,
                    'replayed': outcome == 'REPLAY', 'already_withdrawn': outcome == 'EXISTING',
                },
            }, 201 if outcome == 'CREATED' else 200)
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PublicStoreClosureView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        store = current_store()
        if store is None:
            return json_response({'code': 404, 'errorCode': 'STORE_NOT_FOUND', 'msg': '门店不存在'}, 404)
        try:
            return json_response({'code': 0, 'data': public_announcement(store)})
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureClearNonCashView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if (not isinstance(request.data, Mapping)
                    or set(request.data) != {'reason', 'client_request_id'}):
                raise ClosureError('请填写清理原因和请求编号')
            require_open_closure(store)
            reason = _reason(request.data['reason'])
            request_id = _request_id(request.data['client_request_id'])
            with store_context(store), store_transaction.atomic():
                summary = auto_clear_noncash(request.platform_account, store, reason, request_id)
            return json_response({
                'code': 0,
                'msg': f"已自动作废清理 {summary['accounts_cleared']} 个账号的非现金余额并核销 {summary['grants_written_off']} 项会员权益",
                'data': summary,
            })
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
