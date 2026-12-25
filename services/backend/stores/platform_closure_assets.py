"""Platform API for SA02 non-principal asset disposal and closeout attestations."""
from collections.abc import Mapping
from contextlib import nullcontext

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.utils.dateparse import parse_datetime

from wallet.book_snapshot import read_wallet_book
from wallet.closure_asset_disposal import (
    ClosureAssetError, asset_disposal_overview, confirm_payroll, confirm_rights,
    dispose_account_assets, dispose_benefit_grant,
)
from stores.context import store_context

from common.api_envelope import error_from, json_response
from .closure import ClosureError, read_platform_closure
from .platform_closure import PlatformClosureBase


def _unavailable(message='闭店资产处置服务暂不可用，请稍后重试', code='CLOSURE_ASSET_UNAVAILABLE'):
    return json_response({'code': 503, 'errorCode': code, 'msg': message}, 503)


def _require_settlement(store):
    try:
        state = read_platform_closure(store)['status']
    except ClosureError as exc:
        raise ClosureAssetError(str(exc), exc.status, exc.code) from exc
    if state != 'SETTLEMENT_PENDING':
        raise ClosureAssetError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')


def _parse_data(data):
    if not isinstance(data, Mapping):
        return data
    values = dict(data)
    if isinstance(values.get('occurred_at'), str):
        try:
            values['occurred_at'] = parse_datetime(values['occurred_at'])
        except ValueError:
            values['occurred_at'] = None
    return values


class PlatformStoreClosureAssetDisposalsView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            _require_settlement(store)
            account_id = None
            raw = request.query_params.get('account_id')
            if raw is not None:
                if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2 ** 63 - 1:
                    raise ClosureAssetError('account_id 无效')
                account_id = int(raw)
            with store_context(store), (
                read_wallet_book() if settings.WALLET_BOOK_WRITE_GATE_ENABLED else nullcontext()
            ):
                data = asset_disposal_overview(store, account_id=account_id)
            return json_response({'code': 0, 'data': data})
        except (ClosureError, ClosureAssetError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError, ValueError):
            return _unavailable('闭店资产处置概览暂不可用', 'CLOSURE_ASSET_READ_UNAVAILABLE')

    def post(self, request, pk):
        return json_response(
            {'code': 405, 'errorCode': 'METHOD_NOT_ALLOWED', 'msg': '请使用指定的处置接口'}, 405,
        )


class PlatformStoreClosureAssetDisposeView(PlatformClosureBase):
    operation = staticmethod(dispose_account_assets)

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = _parse_data(request.data)
            result, created = self.operation(request.platform_account, store, data)
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, ClosureAssetError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureBenefitGrantDisposeView(PlatformClosureBase):
    operation = staticmethod(dispose_benefit_grant)

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created = self.operation(request.platform_account, store, data)
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, ClosureAssetError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosurePayrollConfirmView(PlatformClosureBase):
    operation = staticmethod(confirm_payroll)

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created = self.operation(request.platform_account, store, data)
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, ClosureAssetError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()


class PlatformStoreClosureRightsConfirmView(PlatformClosureBase):
    operation = staticmethod(confirm_rights)

    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            _require_settlement(store)
            data = dict(request.data) if isinstance(request.data, Mapping) else request.data
            result, created = self.operation(request.platform_account, store, data)
            return json_response({'code': 0, 'data': result}, 201 if created else 200)
        except (ClosureError, ClosureAssetError) as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return _unavailable()
