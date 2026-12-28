"""Platform API for PC04 store-card principal refunds and closure card returns."""
from collections.abc import Mapping

from django.db import DatabaseError, InterfaceError
from django.utils.dateparse import parse_datetime

from common.api_envelope import error_from, json_response
from stores.context import store_context
from wallet.store_card_refund_case import (
    CardRefundError, card_refund_case_detail, card_refund_case_list,
    prepare_card_refund, record_card_refund_payment, release_card_refund,
)

from .closure import ClosureError, read_platform_closure
from .closure_simple import closure_cards_page, confirm_card_refund_offline
from .models import Store
from .platform_closure import PlatformClosureBase


def _unavailable(message='店存卡退卡服务暂不可用，请稍后重试', code='CARD_REFUND_UNAVAILABLE'):
    return json_response({'code': 503, 'errorCode': code, 'msg': message}, 503)


def _query_card_id(request):
    raw = request.query_params.get('card_id')
    if raw is None:
        return None
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2 ** 63 - 1:
        raise CardRefundError('店存卡编号无效', 400, 'CARD_REFUND_INVALID')
    return int(raw)


def _parse_payment_data(data):
    if not isinstance(data, Mapping):
        return data
    values = dict(data)
    if isinstance(values.get('occurred_at'), str):
        parsed_time = parse_datetime(values['occurred_at'])
        if parsed_time is None:
            raise CardRefundError('occurred_at 时间格式无效', 400, 'CARD_REFUND_INVALID')
        values['occurred_at'] = parsed_time
    return values


class PlatformStoreClosureCardReturnsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            try:
                page = int(request.query_params.get('page', '1'))
                page_size = int(request.query_params.get('page_size', '20'))
            except (TypeError, ValueError):
                raise CardRefundError('分页参数无效', 400, 'CARD_REFUND_INVALID') from None
            card_id = _query_card_id(request)
            with store_context(store):
                data = card_refund_case_list(card_id=card_id, page=page, page_size=page_size)
            return json_response({'code': 0, 'data': data})
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable('店存卡退卡清单暂不可用', 'CARD_REFUND_READ_UNAVAILABLE')

    def post(self, request, pk):
        return json_response({'code': 405, 'errorCode': 'METHOD_NOT_ALLOWED', 'msg': '请使用指定的准备接口'}, 405)


class PlatformStoreClosureCardReturnDetailView(PlatformClosureBase):
    def get(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            with store_context(store):
                data = card_refund_case_detail(case_id)
            return json_response({'code': 0, 'data': data})
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable('店存卡退卡详情暂不可用', 'CARD_REFUND_READ_UNAVAILABLE')


class PlatformStoreClosureCardReturnPrepareView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created, _event_id = prepare_card_refund(request.platform_account, store, data)
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureCardReturnPaymentView(PlatformClosureBase):
    def post(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            data = _parse_payment_data(request.data)
            result, created, _event_id = record_card_refund_payment(
                request.platform_account, store, case_id, data,
            )
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureCardReturnReleaseView(PlatformClosureBase):
    def post(self, request, pk, case_id):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if read_platform_closure(store)['status'] == 'FINALIZED' or store.status == Store.Status.DISABLED:
                raise CardRefundError('门店已完成停业，退卡单不可再解除冻结', 409, 'CLOSURE_ALREADY_FINALIZED')
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created, _event_id = release_card_refund(
                request.platform_account, store, case_id, data,
            )
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformClosureCardsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            page = int(request.query_params.get('page', '1'))
            page_size = int(request.query_params.get('page_size', '20'))
            if not 1 <= page <= 100000 or not 1 <= page_size <= 100:
                raise ValueError()
            return json_response({'code': 0, 'data': closure_cards_page(store, page=page, page_size=page_size)})
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (TypeError, ValueError):
            return json_response({'code': 400, 'errorCode': 'CARD_REFUND_INVALID', 'msg': '分页参数无效'}, 400)
        except (DatabaseError, InterfaceError):
            return _unavailable('店存卡列表暂不可用', 'CARD_REFUND_READ_UNAVAILABLE')


class PlatformClosureCardConfirmView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            result, _created = confirm_card_refund_offline(
                request.platform_account, store, _parse_payment_data(request.data),
            )
            return json_response({'code': 0, 'data': result})
        except (ClosureError, CardRefundError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
