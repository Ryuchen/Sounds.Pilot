"""Store admin endpoints for pre-service gift liability registration, review, charge and release."""
from collections.abc import Mapping

from django.db.models import Exists, OuterRef
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import error_response
from orders.gift_liability import (
    GiftLiabilityInvalid,
    GiftLiabilityNotFound,
    charge_gift_liability,
    register_gift_liability,
    release_gift_liability,
    require_gift_liability_viewer,
    review_gift_liability,
    serialize_detail,
    serialize_liability,
)
from orders.gift_liability_models import OrderGiftLiability, OrderGiftLiabilityEvent


def _payload_mapping(data, required):
    if not isinstance(data, Mapping) or set(data.keys()) != set(required):
        raise GiftLiabilityInvalid('请求字段不完整或包含未支持字段')
    return data


def _positive_query_int(value, field):
    if isinstance(value, str) and value.isascii() and value.isdigit():
        number = int(value)
        if number > 0:
            return number
    raise GiftLiabilityInvalid(f'{field} 须为正整数')


class GiftLiabilityCollectionView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        require_gift_liability_viewer(request.account)
        params = request.query_params
        query = OrderGiftLiability.objects.annotate(
            has_shortfall=Exists(OrderGiftLiabilityEvent.objects.filter(
                liability_id=OuterRef('pk'), kind=OrderGiftLiabilityEvent.Kind.SHORTFALL)))
        if 'order_id' in params:
            query = query.filter(order_id=_positive_query_int(params['order_id'], 'order_id'))
        if 'provider_account_id' in params:
            query = query.filter(provider_account_id=_positive_query_int(
                params['provider_account_id'], 'provider_account_id'))
        if 'status' in params:
            if params['status'] not in OrderGiftLiability.Status.values:
                raise GiftLiabilityInvalid('status 无效')
            query = query.filter(status=params['status'])
        page = _positive_query_int(params['page'], 'page') if 'page' in params else 1
        page_size = _positive_query_int(params['page_size'], 'page_size') if 'page_size' in params else 20
        if page > 100000 or page_size > 100:
            raise GiftLiabilityInvalid('分页参数超出范围')
        total = query.count()
        rows = list(query.order_by('-created_at', '-pk')[(page - 1) * page_size:page * page_size])
        items = []
        for row in rows:
            data = serialize_liability(row)
            data['pending_shortfall'] = bool(
                row.status == OrderGiftLiability.Status.APPROVED and row.has_shortfall)
            items.append(data)
        return Response({'code': 0, 'data': {'list': items, 'total': total,
                                             'page': page, 'page_size': page_size}})

    def post(self, request):
        data = _payload_mapping(request.data, (
            'order_id', 'provider_account_id', 'amount_hundredths',
            'offline_reference', 'reason', 'client_request_id'))
        row = register_gift_liability(
            actor=request.account, order_id=data['order_id'],
            provider_account_id=data['provider_account_id'], amount_hundredths=data['amount_hundredths'],
            offline_reference=data['offline_reference'], reason=data['reason'],
            client_request_id=data['client_request_id'])
        return Response({'code': 0, 'data': serialize_liability(row)})


class GiftLiabilityDetailView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, pk):
        require_gift_liability_viewer(request.account)
        row = OrderGiftLiability.objects.filter(pk=pk).first()
        if not row:
            raise GiftLiabilityNotFound()
        return Response({'code': 0, 'data': serialize_detail(row)})


class GiftLiabilityReviewView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, pk):
        data = _payload_mapping(request.data, ('decision', 'reason', 'client_request_id'))
        row = review_gift_liability(
            actor=request.account, liability_id=pk, decision=data['decision'],
            reason=data['reason'], client_request_id=data['client_request_id'])
        return Response({'code': 0, 'data': serialize_detail(row)})


class GiftLiabilityChargeView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, pk):
        data = _payload_mapping(request.data, ('client_request_id',))
        result = charge_gift_liability(
            actor=request.account, liability_id=pk, client_request_id=data['client_request_id'])
        if result['shortfall']:
            return error_response(
                409, 'GIFT_LIABILITY_SHORTFALL', '实扣不足，已单列待追缴，补足后按原请求重试',
                data={'liability': serialize_detail(result['liability']),
                      'shortfall': result['shortfall']})
        payload = serialize_detail(result['liability'])
        payload.update(charged=result['charged'], replayed=result['replayed'])
        return Response({'code': 0, 'data': payload})


class GiftLiabilityReleaseView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, pk):
        data = _payload_mapping(request.data, ('release_reason', 'client_request_id'))
        row = release_gift_liability(
            actor=request.account, liability_id=pk, release_reason=data['release_reason'],
            client_request_id=data['client_request_id'])
        return Response({'code': 0, 'data': serialize_detail(row)})
