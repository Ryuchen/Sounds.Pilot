"""Platform API for SA02 per-account closure principal returns."""
from collections.abc import Mapping
from contextlib import nullcontext

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.utils.dateparse import parse_datetime

from wallet.book_snapshot import read_wallet_book
from wallet.closure_return_audit import already_recorded, mark_pending, mark_recorded, publish_committed_event
from wallet.closure_returns import (
    ClosureReturnError, closure_return_detail, closure_return_list, prepare_return,
    record_payment, release_return, settle_tail,
)
from stores.context import store_context

from common.api_envelope import error_from, json_response
from .closure import ClosureError, read_platform_closure
from .closure_simple import confirm_wallet_refund_offline
from .platform_closure import PlatformClosureBase


def _unavailable(message='闭店返还结果暂不可核验，请使用原请求编号重试', code='CLOSURE_RETURN_UNAVAILABLE'):
    return json_response({'code': 503, 'errorCode': code, 'msg': message}, 503)


def _require_settlement(store, *, allow_finalized=False):
    state = read_platform_closure(store)['status']
    allowed = ('SETTLEMENT_PENDING', 'FINALIZED') if allow_finalized else ('SETTLEMENT_PENDING',)
    if state not in allowed:
        raise ClosureReturnError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')


def _committed_response(store, result, created, event_id, *, created_status=200):
    """Tenant money is committed before this best-effort control audit phase."""
    try:
        if created or not settings.WALLET_BOOK_WRITE_GATE_ENABLED or not already_recorded(store, event_id):
            audit, _created = publish_committed_event(store, event_id)
            mark_recorded(store, event_id, audit.pk)
    except (DatabaseError, InterfaceError):
        mark_pending(store, event_id)
        return _unavailable(code='CLOSURE_RETURN_AUDIT_UNAVAILABLE')
    except ValueError:
        mark_pending(store, event_id, 'AUDIT_REVIEW_REQUIRED')
        return _unavailable('店库结果已保留，平台审计待核对；请使用原请求编号恢复',
                            'CLOSURE_RETURN_AUDIT_REVIEW')
    return json_response({'code': 0, 'data': result}, created_status if created else 200)


def _read_returns(store, reader, **arguments):
    with store_context(store), (read_wallet_book() if settings.WALLET_BOOK_WRITE_GATE_ENABLED else nullcontext()):
        return reader(**arguments)


class PlatformStoreClosureReturnsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            _require_settlement(store, allow_finalized=True)
            try:
                page = int(request.query_params.get('page', '1'))
                page_size = int(request.query_params.get('page_size', '20'))
                if not 1 <= page <= 100000 or not 1 <= page_size <= 100:
                    raise ValueError()
            except (TypeError, ValueError):
                raise ClosureReturnError('分页参数无效') from None
            data = _read_returns(store, closure_return_list, page=page, page_size=page_size)
            return json_response({'code': 0, 'data': data})
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError, ValueError):
            return _unavailable('闭店返还清单暂不可用', 'CLOSURE_RETURN_READ_UNAVAILABLE')

    def post(self, request, pk):
        return json_response({'code': 405, 'errorCode': 'METHOD_NOT_ALLOWED', 'msg': '请使用指定的准备接口'}, 405)


class PlatformStoreClosureReturnPrepareView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created, event_id = prepare_return(request.platform_account, store, data)
            return _committed_response(store, result, created, event_id, created_status=201)
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureReturnDetailView(PlatformClosureBase):
    def get(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            _require_settlement(store)
            data = _read_returns(store, closure_return_detail, case_id=case_id)
            return json_response({'code': 0, 'data': data})
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError, ValueError):
            return _unavailable('闭店返还详情暂不可用', 'CLOSURE_RETURN_READ_UNAVAILABLE')


class PlatformStoreClosureReturnPaymentView(PlatformClosureBase):
    def post(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            if not isinstance(request.data, Mapping):
                raise ClosureReturnError('请求格式无效')
            data = dict(request.data)
            if isinstance(data.get('occurred_at'), str):
                parsed_time = parse_datetime(data['occurred_at'])
                if parsed_time is None:
                    raise ClosureReturnError('occurred_at 时间格式无效')
                data['occurred_at'] = parsed_time
            result, created, event_id = record_payment(request.platform_account, store, case_id, data)
            return _committed_response(store, result, created, event_id)
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureReturnReleaseView(PlatformClosureBase):
    operation = staticmethod(release_return)

    def post(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created, event_id = self.operation(request.platform_account, store, case_id, data)
            return _committed_response(store, result, created, event_id)
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureReturnTailView(PlatformStoreClosureReturnReleaseView):
    operation = staticmethod(settle_tail)


class PlatformClosureRefundConfirmView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            body = dict(request.data) if isinstance(request.data, Mapping) else request.data
            if isinstance(body, dict) and isinstance(body.get('occurred_at'), str):
                try:
                    body['occurred_at'] = parse_datetime(body['occurred_at'])
                except ValueError:
                    body['occurred_at'] = None
            result, created, event_ids = confirm_wallet_refund_offline(request.platform_account, store, body)
            if not event_ids:
                return json_response({'code': 0, 'data': result})
            for event_id in event_ids:
                try:
                    if created or not settings.WALLET_BOOK_WRITE_GATE_ENABLED or not already_recorded(store, event_id):
                        audit, _created = publish_committed_event(store, event_id)
                        mark_recorded(store, event_id, audit.pk)
                except (DatabaseError, InterfaceError):
                    mark_pending(store, event_id)
                    return _unavailable(code='CLOSURE_RETURN_AUDIT_UNAVAILABLE')
                except ValueError:
                    mark_pending(store, event_id, 'AUDIT_REVIEW_REQUIRED')
                    return _unavailable('店库结果已保留，平台审计待核对；请使用原请求编号恢复',
                                        'CLOSURE_RETURN_AUDIT_REVIEW')
            return json_response({'code': 0, 'data': result})
        except (ClosureError, ClosureReturnError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
