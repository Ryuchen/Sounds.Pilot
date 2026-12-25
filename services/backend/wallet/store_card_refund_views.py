"""Store-staff PC04 card-refund endpoints and boss read-only self-service list."""
from collections.abc import Mapping

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DatabaseError, InterfaceError
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import NoStoreCacheMixin, error_response
from console.permissions import get_account_permissions, is_console_account
from stores.context import current_store
from wallet.store_card_models import BossCard
from wallet.store_card_owner_read import _owner_for_history, _owner_snapshot
from wallet.store_card_refund_case import (
    CardRefundError, card_refund_case_detail, card_refund_case_list,
    owned_card_refund_rows, prepare_card_refund, record_card_refund_payment, release_card_refund,
)


def _mapping(data):
    return dict(data) if isinstance(data, Mapping) else data


def _parse_payment_data(data):
    if not isinstance(data, Mapping):
        return data
    values = dict(data)
    if isinstance(values.get('occurred_at'), str):
        try:
            values['occurred_at'] = parse_datetime(values['occurred_at'])
        except ValueError:
            values['occurred_at'] = None
    return values


class _StaffCardRefundView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    def require_staff(self, request):
        account = getattr(request, 'account', None)
        if (current_store() is None or not is_console_account(account)
                or 'order:refund' not in get_account_permissions(account)):
            raise PermissionDenied('需要本店退卡办理权限')
        return account

    def error(self, exc):
        return error_response(exc.status, exc.code, str(exc))

    def write(self, request, operation, **fields):
        try:
            result, created, _event_id = operation(request.account, current_store(), **fields)
        except CardRefundError as exc:
            return self.error(exc)
        except (DatabaseError, InterfaceError):
            return error_response(503, 'CARD_REFUND_UNAVAILABLE', '店存卡退卡服务暂不可用，请稍后重试')
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': result}, status=201 if created else 200)

    def read(self, reader, **fields):
        try:
            return Response({'code': 0, 'data': reader(**fields)})
        except CardRefundError as exc:
            return self.error(exc)
        except (DatabaseError, InterfaceError):
            return error_response(503, 'CARD_REFUND_READ_UNAVAILABLE', '店存卡退卡记录暂不可用，请稍后重试')


class StoreCardRefundListView(_StaffCardRefundView):
    def get(self, request):
        self.require_staff(request)
        raw = request.query_params.get('card_id')
        card_id = None
        if raw is not None:
            if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2 ** 63 - 1:
                return error_response(400, 'CARD_REFUND_INVALID', '店存卡编号无效')
            card_id = int(raw)
        try:
            page = int(request.query_params.get('page', '1'))
            page_size = int(request.query_params.get('page_size', '20'))
        except (TypeError, ValueError):
            return error_response(400, 'CARD_REFUND_INVALID', '分页参数无效')
        return self.read(card_refund_case_list, card_id=card_id, page=page, page_size=page_size)


class StoreCardRefundDetailView(_StaffCardRefundView):
    def get(self, request, case_id):
        self.require_staff(request)
        return self.read(card_refund_case_detail, case_id=case_id)


class StoreCardRefundPrepareView(_StaffCardRefundView):
    def post(self, request):
        self.require_staff(request)
        return self.write(request, prepare_card_refund, data=_mapping(request.data))


class StoreCardRefundPaymentView(_StaffCardRefundView):
    def post(self, request, case_id):
        self.require_staff(request)
        return self.write(
            request, record_card_refund_payment, case_id=case_id,
            data=_parse_payment_data(request.data),
        )


class StoreCardRefundReleaseView(_StaffCardRefundView):
    def post(self, request, case_id):
        self.require_staff(request)
        return self.write(request, release_card_refund, case_id=case_id, data=_mapping(request.data))


class StoreCardRefundOwnerView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, card_id):
        try:
            with _owner_snapshot():
                owner = _owner_for_history(request.auth)
                rows = owned_card_refund_rows(owner, card_id)
            _owner_for_history(request.auth)
        except BossCard.DoesNotExist as exc:
            raise NotFound('店存卡不存在') from exc
        except DjangoPermissionDenied as exc:
            raise PermissionDenied(str(exc)) from exc
        return Response({'code': 0, 'data': rows})
