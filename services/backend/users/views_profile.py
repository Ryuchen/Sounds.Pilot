"""老板与陪玩本人的资料、头像、技能与资格选项。

从 users/views.py 按领域切出（第 14 轮）；import 路径由 users/views.py 保持不变。
"""

import uuid
import warnings
from PIL import Image, UnidentifiedImageError
from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.permissions import IsClubAccountAuthenticated, resolve_club_account
from common.catalog_images import bounded_public_image_url
from common.compliance import ComplianceUnavailable, ComplianceViolation, USER_NICKNAME, check_content, record_content_receipt
from common.media import build_media_url
from .companion_picker import companion_service_amounts, order_service_companions
from .companion_shortcuts import recent_provider_ids
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import (
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from engagement.models import MemberTag, ProviderNaming
from identifiers.services import get_entity_number
from .models import CustomerGameProfile, EscortProfile, ProviderQualification
from orders.capacity import CONFIG_KEY as CAPACITY_KEY, current_capacity_limit
from orders.catalog import skill_service_q, visible_service_q
from orders.models import GameCategory, ServiceItem
from orders.purchase_benefits import account_service_q
from orders.services import capacity_orders_for, ensure_provider_dispatch_locks, lock_provider_dispatch
from .qualifications import (
    filtered_qualifications,
    notification_options,
    options_payload,
    project_profile_prices,
    public_requirement,
    qualification_rows,
    scope_matches,
    serialize_qualification,
    service_requirement,
    service_skill,
)
from .recruitment_eligibility import annotate_roster_recruitment, annotated_roster_recruitment_errors
from rest_framework import serializers
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from stores.conf import settings
from stores.context import current_store
from stores.db import transaction
from stores.display import provider_display_name
from wallet.book_snapshot import wallet_book_read
from wallet.club_rules import DEPOSIT_TARGET_KEY, parse_deposit_targets
from wallet.config_amounts import config_coin_units, project_config_amounts
from wallet.models import RefundDepositDeficit, SystemConfig
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from wallet.refund_deposit import protection_enabled
from wallet.refund_recovery_order import RecoveryOfferRead, annotate_recovery_offer, enabled as recovery_order_enabled
from common.api_envelope import error_from_status, error_response


ROLE_REVERSE_MAP = {
    ClubAccount.AccountType.BOSS: "customer",
    ClubAccount.AccountType.PROVIDER: "provider",
    ClubAccount.AccountType.STAFF: "support",
}


def _validate_avatar(avatar):
    if avatar.size > 5 * 1024 * 1024:
        raise ValueError("头像不能超过 5MB")
    try:
        avatar.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(avatar) as picture:
                extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}.get(picture.format)
                if not extension or picture.width * picture.height > 20_000_000:
                    raise ValueError("请使用不超过 2000 万像素的 JPG、PNG 或 WebP 头像")
                picture.verify()
            avatar.seek(0)
            with Image.open(avatar) as picture:
                picture.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ValueError("头像图片内容无效") from exc
    avatar.seek(0)
    avatar.name = f"{uuid.uuid4().hex}.{extension}"


def _wechat_binding_info(account):
    wechat_bound = bool(account.is_openid_bound and (account.openid or account.wechat_identities.exists()))
    phone_verified = bool(account.phone and account.is_phone_verified)
    return {
        "isWechatBound": wechat_bound,
        "isH5WechatBound": account.wechat_identities.filter(
            channel="OFFICIAL_H5", appid=settings.WECHAT_H5_APPID
        ).exists(),
        "isPhoneVerified": phone_verified,
        "bindingState": "PHONE_BOUND"
        if wechat_bound and phone_verified
        else ("WECHAT_BOUND" if wechat_bound else "UNBOUND"),
    }


def _legacy_user_for_account(account):
    mapping = getattr(account, "legacy_mapping", None)
    return User.objects.filter(pk=mapping.legacy_user_id).first() if mapping else None


class MeView(APIView):
    """当前登录用户资料：GET 读取，PATCH 更新昵称/手机号/常用游戏资料。"""

    permission_classes = [IsClubAccountAuthenticated]

    def _serialize(self, account):
        game_profiles = [
            {
                "game_category": profile.game_category_id,
                "game_category_name": profile.game_category.name,
                "region": profile.region,
                "nickname": profile.nickname,
                "uid": profile.uid,
                "is_default": profile.is_default,
            }
            for profile in account.game_profiles.select_related("game_category").filter(
                game_category__is_active=True,
            )
        ]
        return {
            "id": str(account.id),
            "username": account.username,
            "nickname": account.nickname or account.username,
            "role": ROLE_REVERSE_MAP.get(account.account_type, "customer"),
            "phone": account.phone or "",
            "avatar": bounded_public_image_url(account.avatar_url or ""),
            "game_region": account.game_region,
            "game_nickname": account.game_nickname,
            "game_uid": account.game_uid,
            "game_profiles": game_profiles,
            **_wechat_binding_info(account),
        }

    def get(self, request):
        return Response({"code": 0, "data": self._serialize(request.account)})

    def patch(self, request):
        account = request.account
        legacy_user = getattr(request, "legacy_user", None)
        if "phone" in request.data:
            phone = request.data.get("phone") or ""
            if not isinstance(phone, str):
                return error_response(400, "INVALID_INPUT", "手机号格式错误")
            if account.account_type == ClubAccount.AccountType.BOSS and phone.strip() != (account.phone or ""):
                return error_response(400, "PHONE_VERIFICATION_REQUIRED", "请通过微信手机号授权修改绑定手机号")
        # Validate every scalar before game profile writes, so malformed mixed
        # updates cannot save one part and then report a validation failure.
        editable = {"nickname": 50, "phone": 20, "game_region": 50, "game_nickname": 50, "game_uid": 50}
        scalar_updates = {}
        for field, max_len in editable.items():
            if field not in request.data:
                continue
            value = request.data.get(field) or ""
            if not isinstance(value, str) or len(value.strip()) > max_len:
                return error_from_status(400, f"{field} 格式或长度无效")
            scalar_updates[field] = value.strip()
        game_profiles = request.data.get("game_profiles")
        normalized = []
        category_ids = []
        if game_profiles is not None:
            if account.account_type != ClubAccount.AccountType.BOSS:
                return error_from_status(403, "仅老板可维护常用游戏资料")
            if not isinstance(game_profiles, list):
                return error_from_status(400, "game_profiles 必须为数组")
            category_ids = [item.get("game_category") for item in game_profiles if isinstance(item, dict)]
            if len(category_ids) != len(game_profiles) or any(not isinstance(item, int) for item in category_ids):
                return error_from_status(400, "请选择有效的游戏类目")
            if len(set(category_ids)) != len(category_ids):
                return error_from_status(400, "游戏类目不能重复")
            active_categories = set(
                GameCategory.objects.filter(id__in=category_ids, is_active=True).values_list("id", flat=True)
            )
            if active_categories != set(category_ids):
                return error_from_status(400, "包含不存在或已停用的游戏类目")

            for item in game_profiles:
                values = {}
                for source, target in (("region", "region"), ("nickname", "nickname"), ("uid", "uid")):
                    raw_value = item.get(source) or ""
                    if not isinstance(raw_value, str):
                        return error_from_status(400, f"{source} 格式无效")
                    value = raw_value.strip()
                    if len(value) > 50:
                        return error_from_status(400, f"{source} 长度不能超过 50")
                    values[target] = value
                values["game_category_id"] = item["game_category"]
                values["is_default"] = bool(item.get("is_default"))
                normalized.append(values)

        try:
            with transaction.atomic():
                account = ClubAccount.objects.select_for_update().get(pk=account.pk)
                profile_results = []
                if game_profiles is not None:
                    if (
                        account.account_type != ClubAccount.AccountType.BOSS
                        or not account.is_active
                        or not account.can_login
                        or not account.license_membership_active
                        or account.business_cycle != request.account.business_cycle
                    ):
                        return error_from_status(409, "老板账号状态已变化，请重新登录")
                    existing_profiles = {
                        profile.game_category_id: profile
                        for profile in CustomerGameProfile.objects.select_for_update().filter(account=account)
                    }
                    for values in normalized:
                        if not any(values[field] for field in ("region", "nickname", "uid")):
                            continue
                        existing = existing_profiles.get(values["game_category_id"])
                        old_nickname = existing.nickname if existing is not None else ""
                        if values["nickname"] != old_nickname:
                            profile_results.append((
                                values["game_category_id"],
                                check_content(USER_NICKNAME, values["nickname"]),
                            ))
                nickname_result = None
                if "nickname" in scalar_updates and scalar_updates["nickname"] != account.nickname:
                    nickname_result = check_content(USER_NICKNAME, scalar_updates["nickname"])
                game_nickname_result = None
                if "game_nickname" in scalar_updates and scalar_updates["game_nickname"] != account.game_nickname:
                    game_nickname_result = check_content(USER_NICKNAME, scalar_updates["game_nickname"])

                saved_profiles = {}
                if game_profiles is not None:
                    default_assigned = False
                    saved = []
                    for values in normalized:
                        has_content = any(values[field] for field in ("region", "nickname", "uid"))
                        category_id = values["game_category_id"]
                        if not has_content:
                            CustomerGameProfile.objects.filter(
                                account=account,
                                game_category_id=category_id,
                            ).delete()
                            continue
                        is_default = values.pop("is_default") and not default_assigned
                        profile, _ = CustomerGameProfile.objects.update_or_create(
                            account=account,
                            game_category_id=values.pop("game_category_id"),
                            defaults={
                                **values,
                                "user": legacy_user,
                                "is_default": is_default,
                            },
                        )
                        if is_default:
                            default_assigned = True
                        saved.append(profile)
                        saved_profiles[category_id] = profile
                    CustomerGameProfile.objects.filter(account=account).exclude(
                        game_category_id__in=category_ids,
                    ).delete()
                    if saved and not default_assigned:
                        saved[0].is_default = True
                        saved[0].save(update_fields=["is_default"])
                        default_assigned = True
                    default_profile = next((item for item in saved if item.is_default), None)
                    if default_profile is None and saved:
                        default_profile = saved[0]
                    account.game_region = default_profile.region if default_profile else ""
                    account.game_nickname = default_profile.nickname if default_profile else ""
                    account.game_uid = default_profile.uid if default_profile else ""
                    account.save(update_fields=["game_region", "game_nickname", "game_uid"])
                    if legacy_user:
                        legacy_user.game_region = account.game_region
                        legacy_user.game_nickname = account.game_nickname
                        legacy_user.game_uid = account.game_uid
                        legacy_user.save(
                            update_fields=[
                                "game_region",
                                "game_nickname",
                                "game_uid",
                            ]
                        )

                updated_fields = []
                for field, value in scalar_updates.items():
                    if field == "phone" and value != (account.phone or ""):
                        account.is_phone_verified = False
                        updated_fields.append("is_phone_verified")
                    setattr(account, field, value)
                    updated_fields.append(field)

                if updated_fields:
                    account.save(update_fields=updated_fields)
                    if legacy_user:
                        for field in updated_fields:
                            setattr(legacy_user, field, getattr(account, field))
                        legacy_user.save(update_fields=updated_fields)

                for category_id, result in profile_results:
                    if result is not None:
                        record_content_receipt(
                            "customer_game_profile",
                            saved_profiles[category_id].pk,
                            USER_NICKNAME,
                            result,
                            actor_account=request.account,
                        )
                if nickname_result is not None:
                    record_content_receipt(
                        "club_account",
                        account.pk,
                        USER_NICKNAME,
                        nickname_result,
                        actor_account=request.account,
                    )
                if game_nickname_result is not None:
                    record_content_receipt(
                        "club_account",
                        account.pk,
                        USER_NICKNAME,
                        game_nickname_result,
                        actor_account=request.account,
                    )
        except ComplianceViolation as exc:
            return error_response(400, "CONTENT_COMPLIANCE_VIOLATION", exc.message)
        except ComplianceUnavailable as exc:
            return error_response(503, "COMPLIANCE_RULES_UNAVAILABLE", str(exc.detail))

        return Response({"code": 0, "msg": "已更新", "data": self._serialize(account)})


class MeAvatarView(APIView):
    """用户主动选择微信头像后，仅更新当前登录老板的头像。"""

    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return error_from_status(403, "仅老板可通过此入口修改头像")
        avatar = request.FILES.get("avatar")
        if not avatar:
            return error_from_status(400, "请选择头像")
        try:
            _validate_avatar(avatar)
        except ValueError as exc:
            return error_response(400, "INVALID_AVATAR", str(exc))
        with transaction.atomic():
            account = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
            account.avatar = avatar
            account.save(update_fields=["avatar"])
            account.avatar_url = build_media_url(request, account.avatar)
            account.save(update_fields=["avatar_url"])
            if request.legacy_user:
                User.objects.filter(pk=request.legacy_user.pk).update(avatar_url=account.avatar_url)
        return Response({"code": 0, "data": {"avatar": account.avatar_url}})


def _provider_display_labels(account_ids):

    checked_at = timezone.now()
    names = (
        ProviderNaming.objects.filter(
            provider_id__in=account_ids,
            provider_business_cycle=F("provider__business_cycle"),
            is_visible=True,
            expires_at__gt=checked_at,
        )
        .order_by()
        .values_list("provider_id", "pk", "title", "expires_at", Value(False), Value(False))
    )
    tags = (
        MemberTag.objects.filter(
            account_id__in=account_ids,
            is_active=True,
            reviewed_at__isnull=False,
            suspended_at__isnull=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=checked_at))
        .order_by()
        .values_list(
            "account_id",
            "pk",
            "title",
            "expires_at",
            "highlighted",
            Value(True),
        )
    )
    naming_map = {}
    tag_map = {}
    for account_id, pk, title, expires_at, highlighted, is_tag in names.union(tags, all=True):
        label = {"id": pk, "title": title, "expires_at": expires_at}
        if is_tag:
            tag_map.setdefault(account_id, []).append(dict(label, highlighted=bool(highlighted)))
        else:
            naming_map.setdefault(account_id, []).append(label)
    for rows in naming_map.values():
        rows.sort(key=lambda row: row["expires_at"], reverse=True)
    for rows in tag_map.values():
        rows.sort(key=lambda row: row["id"], reverse=True)
        del rows[3:]
    return naming_map, tag_map


class EscortProfileListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, provider_id=None):
        return self._get(request, resolve_club_account(request), provider_id)

    @wallet_book_read
    def _get(self, request, account, provider_id):
        game = request.query_params.get("game", "").strip()
        game_category_id = request.query_params.get("game_category", "").strip()
        service_item_id = request.query_params.get("service_item", "").strip()
        gender = request.query_params.get("gender", "ANY")
        if gender not in ("ANY", "MALE", "FEMALE"):
            return error_from_status(400, "陪玩性别参数无效")
        detail = provider_id is not None
        shortcuts = not detail and request.query_params.get("shortcuts") == "1"
        picker = not detail and request.query_params.get("picker") == "1" and not shortcuts
        directory = detail or shortcuts or (request.query_params.get("directory") == "1" and not service_item_id)
        service = None
        if service_item_id:
            if not service_item_id.isascii() or not service_item_id.isdigit() or len(service_item_id) > 18:
                return error_from_status(400, "服务项目参数无效")
            service = (
                ServiceItem.objects.filter(visible_service_q(), pk=int(service_item_id))
                .select_related(
                    "game_category",
                    "required_level",
                    "service_category",
                )
                .first()
            )
            if service is None:
                if detail:
                    return error_from_status(404, "服务已下架，请返回重新选择")
                return Response({"code": 0, "data": []})
        if game_category_id and (
            not game_category_id.isascii() or not game_category_id.isdigit() or len(game_category_id) > 18
        ):
            return error_from_status(400, "游戏类目参数无效")
        profiles = (
            EscortProfile.objects.filter(
                is_verified=True,
                account__is_active=True,
                account__can_login=True,
                account__can_view=True,
            )
            .select_related("account", "user", "level")
            .prefetch_related(
                "game_categories",
                Prefetch("service_items", queryset=ServiceItem.objects.select_related("game_category")),
                "user__schedules",
                Prefetch("qualifications", queryset=ProviderQualification.objects.select_related("game_category")),
            )
        )
        if settings.PROVIDER_WECHAT_GATE_ENABLED:
            profiles = profiles.annotate(
                has_wechat_identity=Exists(
                    WechatIdentity.objects.filter(account_id=OuterRef("account_id")),
                )
            )
        if detail:
            profiles = profiles.filter(account_id=provider_id)
        qualification_filter = None if detail else filtered_qualifications(request.query_params)
        if qualification_filter is not None:
            profiles = profiles.filter(qualification_filter).distinct()
        recent_ids = []
        if shortcuts:
            if account is None:
                return error_from_status(401, "登录后可查看最近选择的陪玩")
            recent_ids = recent_provider_ids(account)
            profiles = profiles.filter(Q(account_id__in=recent_ids) | Q(recommendation_slot__isnull=False))
        if gender != "ANY" and not detail:
            profiles = profiles.filter(gender=gender)
        allow_refund_recovery = recovery_order_enabled()
        read_recovery_offer = protection_enabled()
        if read_recovery_offer:
            profiles = annotate_recovery_offer(profiles, allow_recovery=allow_refund_recovery)
        config_values = None
        cash_target = None
        if not directory:
            config_values = dict(
                SystemConfig.objects.filter(
                    key__in=(DEPOSIT_TARGET_KEY, CAPACITY_KEY),
                ).values_list("key", "value")
            )
            cash_target = parse_deposit_targets(config_values.get(DEPOSIT_TARGET_KEY))["cash_target"]
            deposit_rule = Q(deposit_mode="EARNINGS") | Q(deposit_paid__gte=cash_target)
            if allow_refund_recovery:
                deposit_rule |= Q(pk__in=RefundDepositDeficit.objects.filter(remaining__gt=0).values("profile_id"))
            profiles = profiles.filter(deposit_rule).exclude(status=EscortProfile.Status.OFFLINE)
        if detail:
            # A visible profile remains browsable when its current availability or
            # service qualification changes; only the selection action is blocked.
            pass
        elif service_item_id.isdigit():
            # Legacy services with no game category do not require an explicit
            # service skill, matching order_acceptance_error and direct orders.
            if service.game_category_id is not None:
                skills = Q(service_items__id=int(service_item_id))
                if service.catalog_family:
                    skills |= Q(
                        service_items__catalog_family=service.catalog_family,
                        service_items__game_category_id=service.game_category_id,
                        service_items__platform=service.platform,
                    )
                if service.gameplay_id:
                    skills |= Q(
                        service_items__gameplay_id=service.gameplay_id,
                        service_items__game_category_id=service.game_category_id,
                        service_items__platform=service.platform,
                    )
                profiles = profiles.filter(skills).distinct()
        elif game_category_id.isdigit():
            # 精准筛选：仅展示可接该游戏类目的陪玩（未配置可接游戏的陪玩不出现）
            profiles = profiles.filter(
                game_categories__id=int(game_category_id), game_categories__is_active=True
            ).distinct()
        elif game:
            profiles = profiles.filter(
                Q(service_area__icontains=game) | Q(user__received_orders__service__game_category__name__iexact=game)
            ).distinct()

        capacity_limit = current_capacity_limit(config_values=config_values)
        # Reuse the dispatch capacity predicate, including legacy IDs, double
        # providers and released shares, in one database round trip for the list.
        active_count = (
            capacity_orders_for(
                account_id=OuterRef("account_id"),
                provider_id=OuterRef("user_id"),
            )
            .order_by()
            .values(group=Value(1))
            .annotate(total=Count("pk", distinct=True))
            .values("total")
        )
        profiles = (
            profiles.annotate(
                active_order_count=Coalesce(Subquery(active_count, output_field=IntegerField()), 0),
                pass_priority=Case(
                    When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.BLACK, then=Value(4)),
                    When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.GOLD, then=Value(3)),
                    When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.SILVER, then=Value(2)),
                    When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.BRONZE, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
                review_count=Count(
                    "user__received_evaluations",
                    filter=Q(user__received_evaluations__voided_at__isnull=True),
                    distinct=True,
                ),
                positive_review_count=Count(
                    "user__received_evaluations",
                    filter=Q(
                        user__received_evaluations__score__gte=4, user__received_evaluations__voided_at__isnull=True
                    ),
                    distinct=True,
                ),
            )
            .annotate(
                favorable_rate=Case(
                    When(review_count=0, then=Value(0.0)),
                    default=ExpressionWrapper(
                        Value(100.0) * F("positive_review_count") / F("review_count"),
                        output_field=FloatField(),
                    ),
                    output_field=FloatField(),
                )
            )
            .order_by(
                "-pass_priority", "-favorable_rate", "-rating_avg", "-rating_count", "-completed_order_count", "id"
            )
        )

        eligible_variants = []
        eligible_catalog = detail and not service and request.query_params.get("eligible_catalog") == "1"
        if eligible_catalog:
            eligible_variants = list(
                ServiceItem.objects.filter(
                    visible_service_q(),
                    account_service_q(account),
                )
                .exclude(service_category__is_gift=True)
                .select_related("gameplay", "game_category", "service_category", "required_level")
            )
        elif detail and service:
            if service.catalog_family and not (service.service_category and service.service_category.is_gift):
                eligible_variants = list(
                    ServiceItem.objects.filter(
                        visible_service_q(),
                        account_service_q(account),
                        catalog_family=service.catalog_family,
                        gameplay_id=service.gameplay_id,
                        game_category_id=service.game_category_id,
                    )
                    .exclude(service_category__is_gift=True)
                    .select_related("gameplay", "game_category", "service_category", "required_level")
                )
            else:
                eligible_variants = [service]

        profiles = annotate_roster_recruitment(profiles)
        profiles = list(profiles)
        recruitment_errors = annotated_roster_recruitment_errors(profiles)
        store = current_store()
        store_prefix = getattr(store, "provider_name_prefix", "") if store else ""
        data = []
        listed_profiles = []
        for p in profiles:
            # Historical shortcuts may show availability, but never grant a new service qualification.
            if shortcuts and service and (not p.can_take_service(service) or not service_skill(p, service)):
                continue
            recovery_offer = RecoveryOfferRead.from_roster(p) if read_recovery_offer else None
            acceptance_error = p.order_acceptance_error(
                service,
                provider_gender=gender,
                deposit_required_override=cash_target,
                recovery_offer_read=recovery_offer,
                allow_refund_recovery=allow_refund_recovery,
                roster_recruitment_error=recruitment_errors[p.account_id],
            )
            if not acceptance_error and p.active_order_count >= capacity_limit:
                acceptance_error = "该陪玩当前接单已满，请稍后再约"
            if detail and not acceptance_error and p.status == EscortProfile.Status.OFFLINE:
                acceptance_error = "该陪玩暂不可接单，请稍后再约"
            can_order = not acceptance_error
            if shortcuts:
                can_order = can_order and p.status != EscortProfile.Status.OFFLINE
            if not directory and not can_order:
                continue
            identity = p.account or p.user
            qualified = qualification_rows(p)
            requirement = service_requirement(service) if service and not detail else None
            if requirement:
                qualified = [q for q in qualified if scope_matches(q, requirement)]
            qualified = [q for q in qualified if q.is_active]
            for key in ("provider_kind", "platform", "security_level"):
                if request.query_params.get(key):
                    qualified = [q for q in qualified if getattr(q, key) == request.query_params[key]]
            if game_category_id:
                qualified = [q for q in qualified if q.game_category_id == int(game_category_id)]
            reference = (
                qualified[0].price_per_hour
                if len(qualified) == 1 and qualified[0].price_per_hour is not None
                else p.price_per_hour
            )
            nickname = p.display_name or identity.nickname or identity.username
            item = {
                "id": p.account_id or p.user_id,
                "nickname": nickname,
                "display_name": provider_display_name(nickname),
                "store_prefix": store_prefix,
                "gender": p.gender,
                "recommendation_slot": p.recommendation_slot,
                "avatar": identity.avatar_url or "",
                "rank": p.rank_tier,
                "level_name": p.level.name if p.level_id and p.level.is_active else "",
                "rating": float(p.rating_avg),
                "ratingCount": p.rating_count,
                "favorableRate": round(float(p.favorable_rate or 0), 1),
                "orderCount": p.completed_order_count,
                "winRate": float(p.win_rate),
                "pricePerHour": reference or 0,
                "qualifications": [serialize_qualification(q) for q in qualified],
                "hasReferenceHourlyPrice": reference is not None,
                "bio": p.bio,
                "city": p.city,
                "status": p.status,
                "can_order": can_order,
                "is_verified": p.is_verified,
                "voice_card_url": build_media_url(request, p.voice_card),
                "game_category_ids": [c.id for c in p.game_categories.all()],
                "game_category_names": [c.name for c in p.game_categories.all() if c.is_active],
                "service_item_ids": [s.id for s in p.service_items.all()],
            }
            if detail:
                item["order_unavailable_reason"] = acceptance_error
                if service or eligible_catalog:
                    item["eligible_service_item_ids"] = [
                        variant.pk
                        for variant in eligible_variants
                        if p.status != EscortProfile.Status.OFFLINE
                        and p.active_order_count < capacity_limit
                        and not p.order_acceptance_error(
                            variant,
                            provider_gender=gender,
                            recovery_offer_read=recovery_offer,
                            allow_refund_recovery=allow_refund_recovery,
                            roster_recruitment_error=recruitment_errors[p.account_id],
                        )
                    ]
            data.append(item)
            listed_profiles.append(p)

        naming_map, tag_map = _provider_display_labels([p.account_id for p in listed_profiles])
        amounts = companion_service_amounts(listed_profiles, include_recent=picker)
        units = config_coin_units()
        for item in data:
            item["namings"] = naming_map.get(item["id"], [])
            item["display_tags"] = tag_map.get(item["id"], [])
            item["monthly_order_amount"] = amounts["monthly"].get(item["id"], 0)
            project_config_amounts(item, ("pricePerHour",), units)
            if units != LEGACY_COIN_UNITS:
                monthly = item["monthly_order_amount"]
                if monthly is not None:
                    item["monthly_order_amount"] = convert_coin_units(monthly, LEGACY_COIN_UNITS, units)
                for qualification in item["qualifications"]:
                    price = qualification["price_per_hour"]
                    if price is not None:
                        qualification["price_per_hour"] = convert_coin_units(price, LEGACY_COIN_UNITS, units)

        if detail:
            if not data:
                return error_from_status(404, "陪玩资料暂不可查看，请返回列表重新选择")
            return Response({"code": 0, "data": data[0]})
        if shortcuts:
            by_id = {row["id"]: row for row in data}
            recent = [by_id[pk] for pk in recent_ids if pk in by_id]
            recommended = sorted(
                (row for row in data if row["recommendation_slot"]), key=lambda row: row["recommendation_slot"]
            )[:4]
            return Response({"code": 0, "data": {"recent": recent, "recommended": recommended}})
        if picker:
            data = order_service_companions(data, listed_profiles, amounts["recent"])
        return Response({"code": 0, "data": data})


class EscortProfileDetailView(EscortProfileListView):
    """Use the same public identity, visibility and current metrics as the roster."""


class EscortMeView(APIView):
    """陪玩本人资料：GET 读取，PATCH 更新可自助维护字段。

    可编辑：display_name/bio/city/service_area/gender。
    受保护（仅展示）：price_per_hour/level/rating/抽成/认证/押金等由后台维护。
    """

    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    GENDER_VALUES = {choice.value for choice in EscortProfile.Gender}

    def _get_profile(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return None
        return (
            EscortProfile.objects.filter(account=request.account)
            .prefetch_related("qualifications__game_category")
            .first()
        )

    def _file_url(self, field, request=None):
        return build_media_url(request, field)

    def _serialize(self, profile, request=None):
        tags = (
            MemberTag.objects.filter(
                account=profile.account, is_active=True, reviewed_at__isnull=False, suspended_at__isnull=True
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
            .order_by("-id")[:3]
        )
        units = config_coin_units()
        data = {
            "entity_no": get_entity_number(profile.account),
            "display_tags": [
                {"id": tag.pk, "title": tag.title, "highlighted": tag.highlighted, "expires_at": tag.expires_at}
                for tag in tags
            ],
            "dispatch_notification_options": notification_options(profile),
            "dispatch_notification_preferences": profile.dispatch_notification_preferences,
            "qualifications": [serialize_qualification(q) for q in qualification_rows(profile)],
            "active_pass_tier": profile.active_pass_tier,
            "display_name": profile.display_name,
            "isWechatBound": bool(
                profile.account.is_openid_bound
                and (profile.account.openid or profile.account.wechat_identities.exists())
            ),
            "isWechatH5Bound": bool(
                profile.account.is_openid_bound
                and profile.account.wechat_identities.filter(
                    channel="OFFICIAL_H5", appid=settings.WECHAT_H5_APPID
                ).exists()
            ),
            "wechatAvatarReady": bool(profile.wechat_avatar_legacy_exempt or profile.wechat_avatar_verified_at),
            "wechatAvatarLegacyExempt": profile.wechat_avatar_legacy_exempt,
            "avatarSource": profile.avatar_source,
            "isPhoneVerified": profile.account.is_phone_verified,
            "gender": profile.gender,
            "bio": profile.bio,
            "city": profile.city,
            "service_area": profile.service_area,
            "price_per_hour": (profile.price_per_hour or 0) if units == LEGACY_COIN_UNITS else profile.price_per_hour,
            "rank_tier": profile.rank_tier,
            "status": profile.status,
            "is_verified": profile.is_verified,
            "rating_avg": float(profile.rating_avg),
            "rating_count": profile.rating_count,
            "completed_order_count": profile.completed_order_count,
            "avatar_url": self._file_url(profile.avatar, request)
            or bounded_public_image_url(profile.account.avatar_url or ""),
            "intro_video_url": self._file_url(profile.intro_video, request),
            "voice_card_url": self._file_url(profile.voice_card, request),
            "cheat_proof_url": self._file_url(profile.cheat_proof, request),
            "game_category_ids": list(profile.game_categories.values_list("id", flat=True)),
            "service_item_ids": list(profile.service_items.values_list("id", flat=True)),
        }
        return project_profile_prices(data, units)

    @wallet_book_read
    def get(self, request):
        profile = self._get_profile(request)
        if profile is None:
            return error_from_status(403, "当前账号未创建大神资料")
        return Response({"code": 0, "data": self._serialize(profile, request)})

    def patch(self, request):
        profile = self._get_profile(request)
        if profile is None:
            return error_from_status(403, "当前账号未创建大神资料")

        if "qualifications" in request.data:
            return error_from_status(403, "接单资格只能由管理后台配置")
        # 可编辑文本字段及最大长度
        editable = {
            "display_name": 50,
            "bio": 500,
            "city": 50,
            "service_area": 255,
        }
        changes = {}
        if "dispatch_notification_preferences" in request.data:
            raw = request.data["dispatch_notification_preferences"]
            allowed = {row["key"]: row["eligible"] for row in notification_options(profile)}
            if not isinstance(raw, dict) or any(k not in allowed or type(v) is not bool for k, v in raw.items()):
                return error_from_status(400, "派单通知设置无效")
            if any(value and not allowed[key] for key, value in raw.items()):
                return error_from_status(400, "只能开启已认证的护航类型通知")
            changes["dispatch_notification_preferences"] = raw
        for field, max_len in editable.items():
            if field not in request.data:
                continue
            value = request.data.get(field)
            if not isinstance(value, str):
                return error_from_status(400, f"{field} 必须为文本")
            value = value.strip()
            if len(value) > max_len:
                return error_from_status(400, f"{field} 长度不能超过 {max_len}")
            if field == "display_name" and not value:
                return error_from_status(400, "昵称不能为空")
            changes[field] = value

        if "gender" in request.data:
            gender = request.data.get("gender")
            if not isinstance(gender, str) or gender.strip().upper() not in self.GENDER_VALUES:
                return error_from_status(400, "性别取值非法")
            changes["gender"] = gender.strip().upper()

        try:
            remove_voice = serializers.BooleanField().run_validation(request.data.get("remove_voice_card", False))
        except serializers.ValidationError:
            return error_from_status(400, "移除语音卡参数无效")
        if remove_voice:
            if "voice_card" in request.FILES:
                return error_from_status(400, "更换和移除语音卡不能同时操作")
            changes["voice_card"] = None

        upload_rules = {
            "avatar": (5 * 1024 * 1024, "头像不能超过 5MB"),
            "intro_video": (50 * 1024 * 1024, "介绍视频不能超过 50MB"),
            "voice_card": (10 * 1024 * 1024, "语音卡不能超过 10MB"),
            "cheat_proof": (10 * 1024 * 1024, "查外挂凭证不能超过 10MB"),
        }
        for field, (max_size, error_message) in upload_rules.items():
            upload = request.FILES.get(field)
            if upload is None:
                continue
            if upload.size > max_size:
                return error_from_status(400, error_message)
            try:
                if field == "avatar":
                    _validate_avatar(upload)
                else:
                    validator = serializers.ImageField() if field == "cheat_proof" else serializers.FileField()
                    validator.run_validation(upload)
                EscortProfile._meta.get_field(field).run_validators(upload)
            except (ValueError, serializers.ValidationError, DjangoValidationError):
                return error_from_status(
                           400,
                           "语音卡请使用 MP3、M4A、WAV、AAC 或 OGG 文件"
                            if field == "voice_card"
                            else "请上传有效的图片或文件",
                       )
            changes[field] = upload

        # 可接服务项：陪玩自助勾选。传入服务项 ID 列表后覆盖设置，
        # 并同步把这些服务项所属游戏并入 game_categories（勾服务项即隐含可接该游戏）。
        item_ids = None
        if "service_items" in request.data:
            raw = request.data.get("service_items")
            if isinstance(raw, str):
                # multipart/表单可能以逗号分隔字符串传入
                raw = [seg for seg in raw.split(",") if seg.strip()]
            if not isinstance(raw, (list, tuple)) or any(
                not isinstance(v, (int, str))
                or isinstance(v, bool)
                or not str(v).strip().isascii()
                or not str(v).strip().isdigit()
                or len(str(v).strip()) > 19
                or int(v) <= 0
                or int(v) > 9223372036854775807
                for v in raw
            ):
                return error_from_status(400, "请选择有效的服务项目")
            item_ids = {int(v) for v in raw}

        if "avatar" in changes:
            ensure_provider_dispatch_locks([request.account.pk], include_capacity=False)
        # 全部校验通过后一次写入；头像同步账号，保证老板端立即显示最新头像。
        with transaction.atomic():
            # Checkout and transfer lock service before provider; keep skill
            # changes in that order so personal commission snapshots can
            # safely hold the provider lock while checking authorization.
            items = (
                list(ServiceItem.objects.select_for_update().filter(skill_service_q(), id__in=item_ids).order_by("id"))
                if item_ids is not None
                else None
            )
            if "avatar" in changes:
                lock_provider_dispatch([request.account.pk], include_capacity=False)
            # The profile precedes its account, as in deposit and gift writes.
            profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            if "avatar" in changes:
                if profile.account_id != request.account.pk:
                    return error_from_status(409, "陪玩资料已变化，请刷新后重试")
                account = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
                if (
                    account.account_type != ClubAccount.AccountType.PROVIDER
                    or not account.is_active
                    or not account.can_login
                    or not account.license_membership_active
                    or account.business_cycle != request.account.business_cycle
                ):
                    return error_from_status(409, "账号状态已变化，请重新登录后修改头像")
            display_name_result = None
            if "display_name" in changes and changes["display_name"] != profile.display_name:
                display_name_result = check_content("PROVIDER_DISPLAY_NAME", changes["display_name"])
            if item_ids is not None:
                previous = set(profile.service_items.values_list("pk", flat=True))
                if any(item.pk not in previous and not profile.can_take_service(item) for item in items):
                    return error_from_status(400, "所选服务超出当前接单资格，请联系运营认证")
                if len(items) != len(item_ids):
                    return error_from_status(400, "部分服务已下架或不存在，请刷新后重选")
            if "avatar" in changes:
                changes["avatar_source"] = "UPLOAD"
            for field, value in changes.items():
                if field == "dispatch_notification_preferences":
                    value = dict(profile.dispatch_notification_preferences, **value)
                setattr(profile, field, value)
            if changes:
                profile.save(update_fields=list(changes))
            if display_name_result is not None:
                record_content_receipt(
                    "escort_profile",
                    profile.pk,
                    "PROVIDER_DISPLAY_NAME",
                    display_name_result,
                    actor_account=request.account,
                )
            if "avatar" in changes:
                avatar_url = build_media_url(request, profile.avatar)
                ClubAccount.objects.filter(pk=profile.account_id).update(avatar_url=avatar_url)
                if profile.user_id:
                    User.objects.filter(pk=profile.user_id).update(avatar_url=avatar_url)
            if item_ids is not None:
                profile.service_items.set(items)
                profile.game_categories.set(
                    {item.game_category_id for item in items if item.game_category_id}
                    | set(profile.qualifications.values_list("game_category_id", flat=True))
                )

            return Response({"code": 0, "msg": "已更新", "data": self._serialize(profile, request)})

    # Taro.uploadFile 使用 POST 上传 multipart；与 PATCH 共用同一更新逻辑。
    post = patch


class EscortSkillOptionsView(APIView):
    """陪玩「我的技能」可选项树：按游戏分组返回其下启用的服务项，供陪玩勾选可接项目。"""

    permission_classes = [IsClubAccountAuthenticated]

    @wallet_book_read
    def get(self, request):

        units = config_coin_units()
        items = (
            ServiceItem.objects.filter(skill_service_q())
            .select_related("game_category", "required_level")
            .order_by("game_category__sort_order", "game_category_id", "sort_order", "id")
        )
        profile = (
            EscortProfile.objects.filter(account=request.account)
            .prefetch_related("qualifications__game_category")
            .first()
        )
        groups = {}
        order = []
        for item in items:
            game = item.game_category
            if game.id not in groups:
                groups[game.id] = {
                    "game_category_id": game.id,
                    "game_category_name": game.name,
                    "items": [],
                }
                order.append(game.id)
            groups[game.id]["items"].append(
                project_config_amounts(
                    {
                        "id": item.id,
                        "name": item.name,
                        "price": item.price,
                        "price_unit": item.price_unit,
                        "provider_requirement": public_requirement(item),
                        "qualified": bool(profile and profile.can_take_service(item)),
                        "required_level_name": item.required_level.name if item.required_level_id else "",
                        "platform": item.platform,
                        "platform_name": item.get_platform_display() if item.platform else "",
                        "security_level": item.security_level,
                        "security_level_name": item.get_security_level_display() if item.security_level else "",
                    },
                    ("price",),
                    units,
                )
            )
        return Response({"code": 0, "data": [groups[gid] for gid in order]})


class QualificationOptionsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        data = options_payload()
        account = resolve_club_account(request)
        if account is None or account.account_type != "STAFF":
            for scope in data["scopes"]:
                for grade in scope["grades"]:
                    grade.pop("commission_rate", None)
        return Response({"code": 0, "data": data})


User = get_user_model()
