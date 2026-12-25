"""Store and platform HTTP endpoints for versioned store-card tiers (PC09)."""
from collections.abc import Mapping

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DatabaseError, InterfaceError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import NoStoreCacheMixin, error_response
from console.permissions import get_account_permissions, is_console_account
from stores.context import current_store
from stores.hosts import is_admin_host
from stores.models import Store
from stores.platform_auth import IsPlatformAuthenticated, PlatformAuthentication
from stores.platform_permissions import platform_may
from wallet.store_card_models import (
    PrepaidCardProduct, review_store_card_tier, save_store_card_draft, set_store_card_tier_enabled,
)


def tier_data(tier):
    return {
        'id': tier.pk,
        'name': tier.name,
        'version': tier.version,
        'opening_fen': tier.opening_fen,
        'minimum_renewal_fen': tier.minimum_renewal_fen,
        'principal_ceiling_fen': tier.principal_ceiling_fen,
        'price_rate': tier.price_rate,
        'eligible_service_ids': list(tier.eligible_service_ids or []),
        'promised_perks': list(tier.promised_perks or []),
        'enabled': tier.enabled,
        'review': tier.review,
    }


def _can_read_tiers(account):
    if not is_console_account(account):
        return False
    permissions = get_account_permissions(account)
    allowed = {'dictionary:view', 'dictionary:edit', 'engagement:fulfill', 'store_card_cash:verify', 'store_card_cash:register'}
    return bool(permissions & allowed)


def _error(exc):
    if isinstance(exc, DjangoPermissionDenied):
        return error_response(403, 'FORBIDDEN', str(exc) or '需要本店字典编辑权限')
    return error_response(400, 'VALIDATION_ERROR', str(exc))


class StoreCardTierListView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    def get(self, request):
        if not _can_read_tiers(request.account) or current_store() is None:
            return error_response(403, 'FORBIDDEN', '无店存卡档位查看权限')
        rows = PrepaidCardProduct.objects.order_by('-pk')[:200]
        return Response({'code': 0, 'data': {'results': [tier_data(row) for row in rows]}})

    def post(self, request):
        data = request.data
        if not isinstance(data, Mapping) or not {'configuration', 'expected_version'} <= set(data) or set(data) - {
            'configuration', 'expected_version', 'product_id',
        }:
            return error_response(400, 'VALIDATION_ERROR', '请提供完整且有效的卡档草稿字段')
        product_id = data.get('product_id')
        expected_version = data['expected_version']
        if type(expected_version) is not int or expected_version < 0 or expected_version > 2_147_483_647:
            return error_response(400, 'VALIDATION_ERROR', 'expected_version 无效')
        if product_id is not None and (type(product_id) is not int or not 0 < product_id <= 9223372036854775807):
            return error_response(400, 'VALIDATION_ERROR', 'product_id 无效')
        if (product_id is None) != (expected_version == 0):
            return error_response(400, 'VALIDATION_ERROR', '新卡档 expected_version 须为 0，修改已有卡档须传对应版本')
        try:
            product = None
            if product_id is not None:
                product = PrepaidCardProduct.objects.filter(pk=product_id).first()
                if product is None:
                    return error_response(404, 'NOT_FOUND', '店存卡档位不存在')
            tier = save_store_card_draft(
                request.account, configuration=data['configuration'], product=product,
                expected_version=expected_version,
            )
        except (DjangoPermissionDenied, ValueError) as exc:
            return _error(exc)
        return Response({'code': 0, 'data': tier_data(tier)})


class StoreCardTierEnableView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request, tier_id):
        data = request.data
        if not isinstance(data, Mapping) or set(data) != {'enabled', 'expected_version'}:
            return error_response(400, 'VALIDATION_ERROR', '请提供 enabled 和 expected_version')
        enabled = data['enabled']
        version = data['expected_version']
        if type(enabled) is not bool or type(version) is not int or version < 1:
            return error_response(400, 'VALIDATION_ERROR', '参数类型或版本无效')
        try:
            tier = PrepaidCardProduct.objects.filter(pk=tier_id).first()
            if tier is None:
                return error_response(404, 'NOT_FOUND', '店存卡档位不存在')
            updated = set_store_card_tier_enabled(
                request.account, tier, expected_version=version, enabled=enabled,
            )
        except (DjangoPermissionDenied, ValueError) as exc:
            return _error(exc)
        return Response({'code': 0, 'data': tier_data(updated)})


class PlatformStoreCardTierReviewView(NoStoreCacheMixin, APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request, pk):
        data = request.data
        required = {'tier_id', 'expected_version', 'decision', 'reason'}
        if not isinstance(data, Mapping) or set(data) != required:
            return error_response(400, 'VALIDATION_ERROR', '请提供 tier_id、expected_version、decision、reason')
        if (not is_admin_host(request.get_host())):
            return error_response(403, 'PLATFORM_FORBIDDEN', '请从管理后台入口访问')
        try:
            store = Store.objects.filter(pk=pk).first()
            if store is None:
                return error_response(404, 'NOT_FOUND', '门店不存在')
            if not platform_may(request.platform_account, 'stores:manage', store_slug=store.slug):
                return error_response(403, 'PLATFORM_FORBIDDEN', '需要平台卡档审核权限')
            tier = review_store_card_tier(
                request.auth, store_slug=store.slug, tier_id=data['tier_id'],
                expected_version=data['expected_version'], decision=data['decision'], reason=data['reason'],
            )
        except ValueError as exc:
            return error_response(400, 'VALIDATION_ERROR', str(exc))
        except (DatabaseError, InterfaceError):
            return error_response(503, 'STORE_UNAVAILABLE', '门店卡档审核暂不可用，请核对后重试')
        return Response({'code': 0, 'data': tier_data(tier)})
