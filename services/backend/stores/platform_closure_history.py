"""Platform closure-history overview, post-window grants and disposal approvals."""
from collections.abc import Mapping

from django.db import DatabaseError, InterfaceError

from common.api_envelope import error_from, json_response
from .closure import ClosureError
from .closure_history import (
    create_disposal_approval, create_grant, list_disposal_approvals, list_grants, overview,
    read_granted_records,
)
from .context import store_context
from .models import StoreClosureHistoryAccessGrant
from .platform_closure import PlatformClosureBase


def _unavailable(message='闭店历史平台服务暂不可用，请稍后重试'):
    return json_response({
        'code': 503, 'errorCode': 'CLOSURE_HISTORY_UNAVAILABLE', 'msg': message,
    }, 503)


class PlatformStoreClosureHistoryOverviewView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            return json_response({'code': 0, 'data': overview(store)})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureHistoryGrantsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            items, meta = list_grants(store, request.query_params)
            return json_response({'code': 0, 'data': {**meta, 'items': items}})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if not isinstance(request.data, Mapping):
                raise ClosureError('请填写目标账号、原因、身份核验说明和请求编号')
            grant, created = create_grant(request.platform_account, store, request.data)
            return json_response({
                'code': 0,
                'msg': '已登记届满后本人凭证查阅授权',
                'data': grant,
            }, 201 if created else 200)
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureHistoryGrantRecordsView(PlatformClosureBase):
    def get(self, request, pk, grant_id):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            grant = StoreClosureHistoryAccessGrant.objects.select_related('created_by').filter(
                pk=grant_id, store=store,
            ).first()
            if grant is None:
                raise ClosureError('闭店历史查阅授权不存在', 404, 'CLOSURE_HISTORY_GRANT_NOT_FOUND')
            kind = request.query_params.get('kind') or None
            with store_context(store):
                records = read_granted_records(grant, kind, request.query_params)
            return json_response({'code': 0, 'data': {
                'grant_id': str(grant.pk),
                'target_account_id': grant.target_account_id,
                'target_account_type': grant.target_account_type,
                'expires_at': grant.expires_at.isoformat(),
                **records,
            }})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()

    def post(self, request, pk, grant_id):
        return json_response({
            'code': 405, 'errorCode': 'METHOD_NOT_ALLOWED', 'msg': '授权查阅仅支持只读查询',
        }, 405)


class PlatformStoreClosureDisposalApprovalsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            items, meta = list_disposal_approvals(store, request.query_params)
            return json_response({'code': 0, 'data': {**meta, 'items': items}})
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if not isinstance(request.data, Mapping):
                raise ClosureError('请填写到期处置审批证据与请求编号')
            approval, created = create_disposal_approval(
                request.platform_account, store, request.data,
            )
            return json_response({
                'code': 0,
                'msg': '到期处置审批已留痕；不删除任何业务账本或凭证数据',
                'data': approval,
            }, 201 if created else 200)
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
