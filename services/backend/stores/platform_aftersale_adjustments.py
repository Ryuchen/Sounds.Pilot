"""Platform finance can review a store's offline-verified adjustment request."""
from django.db import DatabaseError, IntegrityError
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from orders.aftersale_income_adjustment import AlreadyReviewed, ApprovalRefused, PLATFORM_PERMISSION, review, serialize
from orders.models import AfterSaleIncomeAdjustment

from .context import store_context
from .dynamic_database import store_connection_ready
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication, account_for_token
from .platform_permissions import platform_stores_for
from .platform_views import admin_origin, fail


class PlatformAfterSaleAdjustmentView(APIView):
    compensation = False
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def _store(self, request, slug):
        if not admin_origin(request):
            raise PermissionDenied('平台财务请从管理后台入口访问')
        return platform_stores_for(request.platform_account, PLATFORM_PERMISSION).filter(slug=slug).first()

    @staticmethod
    def _reviewer(request, store):
        try:
            actor = account_for_token(request.auth)
        except TokenError as exc:
            raise AuthenticationFailed('平台登录已失效，请重新登录') from exc
        if not platform_stores_for(actor, PLATFORM_PERMISSION).filter(pk=store.pk, slug=store.slug,
                database_alias=store.database_alias, initialized_at=store.initialized_at).exists():
            raise PermissionDenied('调账所属门店的财务授权已变化')
        return actor

    def get(self, request, slug, pk=None):
        if pk is not None:
            return fail('请从门店调账列表查询', 405)
        try:
            store = self._store(request, slug)
            if not store:
                return fail('门店不存在或无权查看调账', 404)
            if not store_connection_ready(store):
                return fail('门店数据暂不可用', 503)
            page = serializers.IntegerField(min_value=1, max_value=100000).run_validation(request.query_params.get('page', 1))
            status = serializers.ChoiceField(choices=AfterSaleIncomeAdjustment.Status.choices).run_validation(
                request.query_params.get('status', AfterSaleIncomeAdjustment.Status.PENDING))
            with store_context(store):
                rows = AfterSaleIncomeAdjustment.objects.filter(
                    status=status, compensation_customer__isnull=not self.compensation).select_related(
                    'case__order', 'adjustment', 'original_income__wallet', 'compensation_credit__wallet',
                    'compensation_lot').order_by('-pk')
                total = rows.count()
                results = [serialize(row) for row in rows[(page - 1) * 30:page * 30]]
            self._reviewer(request, store)
        except DatabaseError:
            return fail('调账暂不可核验', 503, 'AFTERSALE_INCOME_ADJUSTMENT_UNAVAILABLE')
        return Response({'code': 0, 'data': {'page': page, 'total': total, 'results': results}},
                        headers={'Cache-Control': 'no-store'})

    def post(self, request, slug, pk=None):
        if pk is None:
            return fail('请选择具体的调账申请', 405)
        try:
            store = self._store(request, slug)
            if not store:
                return fail('门店不存在或无权审核调账', 404)
            if not store_connection_ready(store):
                return fail('门店数据暂不可用', 503)
            decision = serializers.ChoiceField(choices=('APPROVE', 'REJECT')).run_validation(request.data.get('decision'))
            reason = serializers.CharField(min_length=2, max_length=255).run_validation(request.data.get('reason'))
            key = serializers.CharField(min_length=1, max_length=64).run_validation(request.data.get('client_request_id'))
            with store_context(store):
                candidate = get_object_or_404(AfterSaleIncomeAdjustment.objects.select_related('case'), pk=pk,
                                              compensation_customer__isnull=not self.compensation)
                row = review(candidate, current_reviewer=lambda: self._reviewer(request, store), decision=decision,
                             reason=reason, key=key)
                return Response({'code': 0, 'data': serialize(row)}, headers={'Cache-Control': 'no-store'})
        except (AlreadyReviewed, ApprovalRefused) as exc:
            return fail(str(exc.detail), exc.status_code, exc.default_code)
        except IntegrityError:
            return fail('操作编号已用于其他调账审核', 409, 'REQUEST_ID_CONFLICT')
        except DatabaseError:
            return fail('调账结果暂不可核验，请按原操作编号重试', 503, 'AFTERSALE_INCOME_ADJUSTMENT_UNAVAILABLE')
