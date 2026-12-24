"""后台优惠券、公告、横幅、成就与签到。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

from announcements.models import Announcement, announcement_compliance_fields
from banners.models import Banner
from club_accounts.models import ClubAccount
from common.params import parse_flag, truthy
from coupons.models import Coupon, UserCoupon
from coupons.notifier import notify_coupon_catalog_changed, notify_coupon_claim_changed
from django.conf import settings
from django.db.models import Case, CharField, F, Q, Value, When
from django.utils import timezone
from .mixins import EnvelopeViewSetMixin, WalletBookReadViewSetMixin
from .serializer_content import _record_content_field
from orders.amount_contract import order_amount_units
from orders.catalog import visible_service_q
from orders.models import ServiceItem
from .permissions import IsConsoleUser, get_account_permissions, get_user_permissions
from rest_framework import serializers as rest_serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet
from .serializers import (
    AdminAchievementSerializer,
    AdminAnnouncementSerializer,
    AdminBannerSerializer,
    AdminCheckinGiftSerializer,
    AdminCheckinProgressSerializer,
    AdminCheckinRuleSerializer,
    AdminCouponSerializer,
    AdminUserCouponSerializer,
)
from stores.db import transaction
from stores.license_benefits import (
    check_new_benefits,
    content_deactivation_only,
    require_achievement_configuration,
    require_checkin_configuration,
    require_content_operations,
    require_promotion_configuration,
)
from users.models import Achievement, CheckinGift, CheckinMonthProgress, CheckinRuleConfig
from users.notifier import notify_checkin_config_after_commit
from wallet.book_snapshot import wallet_book_read
from wallet.book_write_gate import admit_wallet_write
from wallet.config_amounts import config_coin_units
from common.api_envelope import error_from_status


class CouponViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminCouponSerializer
    default_perm = "coupon:view"
    required_perms = {
        "create": "coupon:edit",
        "update": "coupon:edit",
        "partial_update": "coupon:edit",
        "destroy": "coupon:delete",
        "service_options": "coupon:edit",
    }

    def get_serializer_context(self):

        context = super().get_serializer_context()
        if not hasattr(self, "_coupon_amount_units"):
            self._coupon_amount_units = order_amount_units()
        context["_order_amount_units"] = self._coupon_amount_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get("code") == 0:
            response.data["data"]["coin_units_per_coin"] = self._coupon_amount_units
        return response

    def get_queryset(self):
        qs = Coupon.objects.all().order_by("sort_order", "-created_at")
        if self.action in ("update", "partial_update", "destroy"):
            qs = qs.select_for_update()
        is_active = self.request.query_params.get("is_active")
        if is_active is not None and is_active != "":
            qs = qs.filter(is_active=truthy(is_active))
        return qs

    def _admit_coupon_write(self, request):

        admit_wallet_write()
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = ClubAccount.objects.filter(
                pk=request.account.pk,
                account_type=ClubAccount.AccountType.STAFF,
                business_cycle=request.account.business_cycle,
            ).first()
            if self.required_perms[self.action] not in get_account_permissions(actor):
                raise PermissionDenied("本店优惠券配置权限已变化，请重新登录核对")

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        if serializer.validated_data.get("is_active", True) and serializer.validated_data.get("is_public", True):
            require_promotion_configuration()
        coupon = serializer.save()
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon.pk))

    def perform_update(self, serializer):
        if serializer.validated_data.get("is_active", serializer.instance.is_active) and serializer.validated_data.get(
            "is_public", serializer.instance.is_public
        ):
            require_promotion_configuration()
        protected = {
            "discount_type",
            "threshold",
            "amount",
            "discount_rate",
            "scope",
            "scope_variant",
            "service_ids",
            "limit_units",
            "valid_to",
            "max_discount",
            "experience_kind",
            "platform",
            "is_active",
            "is_public",
        }
        if (
            any(
                key in serializer.validated_data and serializer.validated_data[key] != getattr(serializer.instance, key)
                for key in protected
            )
            and serializer.instance.user_coupons.filter(vip_terms_locked_by_downgrade=True).exists()
        ):
            raise ValidationError("该券需保留已发条款，不能修改适用范围、折扣或有效状态")
        coupon = serializer.save()
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon.pk))

    @action(detail=False, methods=["get"], url_path="service-options")
    def service_options(self, request):
        services = (
            ServiceItem.objects.filter(visible_service_q(), is_addon=False, purchase_mode="DIRECT")
            .exclude(service_category__is_gift=True)
            .select_related("game_category")
        )
        return Response(
            {
                "code": 0,
                "data": [
                    {
                        "id": row.pk,
                        "name": " · ".join(
                            filter(
                                None,
                                [
                                    row.game_category.name if row.game_category_id else "",
                                    row.name,
                                    row.get_platform_display(),
                                    row.get_security_level_display(),
                                ],
                            )
                        ),
                    }
                    for row in services.order_by("sort_order", "id")
                ],
            }
        )

    def perform_destroy(self, instance):
        if instance.user_coupons.exists():
            raise ValidationError("该优惠券已被领取，请停用，保留领取与核销记录")
        coupon_id = instance.pk
        instance.delete()
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon_id))


class UserCouponViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminUserCouponSerializer
    default_perm = "coupon:view"

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data["data"]["claim_status_version"] = 1
        return response

    def get_queryset(self):
        now = timezone.now()
        expired = Q(expires_at__lte=now) | Q(expires_at__isnull=True, coupon__valid_to__lte=now)
        previous_cycle = Q(account__isnull=False) & ~Q(business_cycle=F("account__business_cycle"))
        qs = (
            UserCoupon.objects.select_related("user", "account", "coupon", "order")
            .annotate(
                admin_status=Case(
                    When(status=UserCoupon.Status.USED, then=Value("USED")),
                    When(status=UserCoupon.Status.EXPIRED, then=Value("EXPIRED")),
                    When(Q(status=UserCoupon.Status.UNUSED) & expired, then=Value("EXPIRED")),
                    When(status=UserCoupon.Status.UNUSED, coupon__is_active=False, then=Value("DISABLED")),
                    When(Q(status=UserCoupon.Status.UNUSED) & previous_cycle, then=Value("PREVIOUS_CYCLE")),
                    default=Value("UNUSED"),
                    output_field=CharField(),
                )
            )
            .order_by("-claimed_at", "-id")
        )
        status_filter = (self.request.query_params.get("status") or "").strip().upper()
        if status_filter:
            if status_filter not in ("UNUSED", "USED", "EXPIRED", "DISABLED", "PREVIOUS_CYCLE"):
                raise rest_serializers.ValidationError({"status": "无效的领取状态"})
            qs = qs.filter(admin_status=status_filter)
        coupon_id = self.request.query_params.get("coupon")
        if coupon_id:
            qs = qs.filter(coupon_id=coupon_id)
        return qs


class AnnouncementViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminAnnouncementSerializer
    default_perm = "announcement:view"
    required_perms = {
        "create": "announcement:edit",
        "update": "announcement:edit",
        "partial_update": "announcement:edit",
        "destroy": "announcement:delete",
    }

    def get_queryset(self):
        return Announcement.objects.all()

    def create(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        self._save_with_receipts(serializer)

    def perform_update(self, serializer):
        self._save_with_receipts(serializer)

    @staticmethod
    def _save_with_receipts(serializer):
        instance = serializer.save()
        for compliance_field in announcement_compliance_fields().values():
            _record_content_field(serializer, 'announcement', instance, compliance_field)


class BannerViewSet(EnvelopeViewSetMixin, ModelViewSet):
    queryset = Banner.objects.all()
    serializer_class = AdminBannerSerializer
    default_perm = "banner:view"
    required_perms = {
        "create": "banner:edit",
        "update": "banner:edit",
        "partial_update": "banner:edit",
        "destroy": "banner:delete",
    }

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action != "list":
            return qs
        params = self.request.query_params
        keyword = params.get("keyword", "").strip()
        if keyword:
            qs = qs.filter(Q(title__icontains=keyword) | Q(link_value__icontains=keyword))
        link_type = params.get("link_type", "").strip()
        if link_type:
            if link_type not in Banner.LinkType.values:
                raise ValidationError({"link_type": "无效的跳转类型"})
            qs = qs.filter(link_type=link_type)
        active = params.get("is_active", "").strip()
        if active:
            value = parse_flag(active)
            if value is None:
                raise ValidationError({"is_active": "无效的启用状态"})
            qs = qs.filter(is_active=value)
        return qs

    def _content_admission(self):
        outcome, _ = check_new_benefits("CONTENT_OPERATIONS")
        if outcome == "UNKNOWN":
            return error_from_status(503, "暂时无法核验门店授权，请联系平台后重试")
        if outcome != "ALLOW":
            return error_from_status(403, "门店授权暂不支持轮播配置，请联系平台")
        return None

    def create(self, request, *args, **kwargs):
        denied = self._content_admission()
        if denied is not None:
            return denied
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        # Validation, including image processing, may take time; use the
        # current tenant license again at the actual write boundary.
        require_content_operations()
        serializer.save()

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Inspect the locked record through the serializer so an expired
        # license cannot accidentally prevent taking a banner offline.
        self.queryset = self.get_queryset().select_for_update()
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        if not content_deactivation_only(serializer.instance, serializer.validated_data):
            require_content_operations()
        serializer.save()

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["request"] = self.request
        return ctx


class AchievementViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminAchievementSerializer
    default_perm = "achievement:view"
    required_perms = {
        "create": "achievement:edit",
        "update": "achievement:edit",
        "partial_update": "achievement:edit",
        "destroy": "achievement:delete",
    }

    def get_queryset(self):
        rows = Achievement.objects.all()
        return rows.select_for_update() if self.action in ("update", "partial_update", "destroy") else rows

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not hasattr(self, "_achievement_units"):
            self._achievement_units = config_coin_units()
        context["coin_units_per_coin"] = self._achievement_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get("code") == 0:
            response.data["data"]["coin_units_per_coin"] = self._achievement_units
        return response

    def _confirm_editor(self):

        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = self.request.account
            current = ClubAccount.objects.filter(
                pk=actor.pk, account_type=ClubAccount.AccountType.STAFF, business_cycle=actor.business_cycle
            ).first()
            if self.required_perms[self.action] not in get_account_permissions(current):
                raise PermissionDenied("本店成就配置权限已变化，请重新登录核对")

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        admit_wallet_write()
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        self._confirm_editor()
        require_achievement_configuration(account=self.request.account)
        serializer.save()

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        admit_wallet_write()
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        admit_wallet_write()
        return super().destroy(request, *args, **kwargs)

    def perform_update(self, serializer):
        self._confirm_editor()
        # Serialize edits before deciding whether this is only a safe stop.
        # Existing achievement progress remains available when the tier is
        # downgraded; changing thresholds or re-enabling needs entitlement.
        changed = {
            key for key, value in serializer.validated_data.items() if getattr(serializer.instance, key) != value
        }
        disabling_only = changed == {"is_active"} and serializer.validated_data["is_active"] is False
        if changed and not disabling_only:
            require_achievement_configuration(account=self.request.account)
        serializer.save()

    def perform_destroy(self, instance):
        self._confirm_editor()
        super().perform_destroy(instance)


def _confirm_checkin_editor(account):

    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        current = ClubAccount.objects.filter(
            pk=account.pk, account_type=ClubAccount.AccountType.STAFF, business_cycle=account.business_cycle
        ).first()
        if "checkin:edit" not in get_account_permissions(current):
            raise PermissionDenied("本店签到配置权限已变化，请重新登录核对")


class CheckinRuleConfigView(APIView):
    permission_classes = [IsConsoleUser]

    @wallet_book_read
    def get(self, request):
        if not {"checkin:view", "checkin:edit"}.intersection(get_account_permissions(request.account)):
            return error_from_status(403, "无操作权限")
        units = config_coin_units()
        rule = CheckinRuleConfig.objects.filter(pk=1).first() or CheckinRuleConfig()
        return Response(
            {"code": 0, "data": AdminCheckinRuleSerializer(rule, context={"coin_units_per_coin": units}).data}
        )

    @transaction.atomic
    def put(self, request):

        if "checkin:edit" not in get_user_permissions(request.account):
            return error_from_status(403, "无操作权限")
        admit_wallet_write()
        units = config_coin_units()
        rule, _ = CheckinRuleConfig.objects.select_for_update().get_or_create(pk=1)
        _confirm_checkin_editor(request.account)
        serializer = AdminCheckinRuleSerializer(
            rule, data=request.data, partial=True, context={"coin_units_per_coin": units}
        )
        serializer.is_valid(raise_exception=True)
        if any(getattr(rule, key) != value for key, value in serializer.validated_data.items()):
            require_checkin_configuration(account=request.account)
        serializer.save()
        notify_checkin_config_after_commit()
        return Response({"code": 0, "data": serializer.data, "msg": "签到规则已更新"})


class CheckinGiftViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminCheckinGiftSerializer
    default_perm = "checkin:view"
    required_perms = {
        "create": "checkin:edit",
        "update": "checkin:edit",
        "partial_update": "checkin:edit",
        "destroy": "checkin:edit",
    }

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not hasattr(self, "_checkin_units"):
            self._checkin_units = config_coin_units()
        context["coin_units_per_coin"] = self._checkin_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get("code") == 0:
            response.data["data"]["coin_units_per_coin"] = self._checkin_units
        return response

    def get_queryset(self):
        qs = CheckinGift.objects.all()
        return qs.select_for_update() if getattr(self, "_lock_checkin_gift", False) else qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        admit_wallet_write()
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        admit_wallet_write()
        self._lock_checkin_gift = True
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        admit_wallet_write()
        self._lock_checkin_gift = True
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        _confirm_checkin_editor(self.request.account)
        if serializer.validated_data.get("is_active", True):
            require_checkin_configuration(account=self.request.account)
        serializer.save()
        notify_checkin_config_after_commit()

    def perform_update(self, serializer):
        _confirm_checkin_editor(self.request.account)
        current, values = serializer.instance, serializer.validated_data
        changed = {key: value for key, value in values.items() if getattr(current, key) != value}
        disabling_only = changed == {"is_active": False}
        if changed and not disabling_only and (current.is_active or values.get("is_active", current.is_active)):
            require_checkin_configuration(account=self.request.account)
        serializer.save()
        notify_checkin_config_after_commit()

    def perform_destroy(self, instance):
        _confirm_checkin_editor(self.request.account)
        instance.delete()
        notify_checkin_config_after_commit()


class CheckinProgressViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminCheckinProgressSerializer
    default_perm = "checkin:view"

    def get_queryset(self):
        qs = CheckinMonthProgress.objects.select_related("user", "account")
        year = self.request.query_params.get("year")
        month = self.request.query_params.get("month")
        full = self.request.query_params.get("full_attendance")
        if year:
            qs = qs.filter(year=year)
        if month:
            qs = qs.filter(month=month)
        if truthy(full):
            qs = qs.filter(full_attendance_awarded=True)
        return qs
