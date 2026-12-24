from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist

from club_accounts.models import ClubAccount
from club_accounts.services import (
    get_or_create_account_for_legacy_user,
    link_legacy_relations,
)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from .models import Order, ServiceItem
from .serializers_orders import ExpectedQuoteSerializer, ExpectedServiceSerializer


class CreateOrderSerializer(serializers.Serializer):
    dispatch_mode = serializers.ChoiceField(choices=["BOSS_SELECT", "AUTO_GRAB"], default="AUTO_GRAB")
    dispatch_route = serializers.ChoiceField(choices=Order.DispatchRoute.choices, default=Order.DispatchRoute.PUBLIC)
    service_id = serializers.IntegerField(required=False, allow_null=True)
    product_id = serializers.IntegerField(required=False, allow_null=True)
    provider_id = serializers.IntegerField(required=False, allow_null=True)
    provider_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        max_length=2,
        allow_empty=True,
    )
    support_contact_id = serializers.IntegerField(required=False, allow_null=True)
    user_coupon_id = serializers.IntegerField(required=False, allow_null=True)
    discount_selection_token = serializers.CharField(required=False, max_length=8192, allow_blank=False)
    points_checkout_test_token = serializers.CharField(required=False, max_length=8192, allow_blank=False)
    game_rounds = serializers.IntegerField(required=False, min_value=1, default=1)
    coin_units_per_coin = serializers.ChoiceField(choices=[LEGACY_COIN_UNITS, COIN_HUNDREDTHS], required=False)
    expected_amount = serializers.IntegerField(required=False, min_value=0)
    gift_balance_amount = serializers.IntegerField(required=False, min_value=0, default=0)
    compensation_balance_amount = serializers.IntegerField(required=False, min_value=0, default=0)
    expected_quote = ExpectedQuoteSerializer(required=False)
    expected_timeout_minutes = serializers.IntegerField(required=False, min_value=1, max_value=1440)
    expected_service = ExpectedServiceSerializer(required=False)
    game_region = serializers.CharField(required=False, allow_blank=True, max_length=50, default="")
    game_nickname = serializers.CharField(required=False, allow_blank=True, max_length=50, default="")
    game_uid = serializers.CharField(required=False, allow_blank=True, max_length=50, default="")
    provider_gender = serializers.ChoiceField(choices=Order.ProviderGender.choices, default=Order.ProviderGender.ANY)
    remark = serializers.CharField(required=False, allow_blank=True, max_length=255, default="")

    def validate(self, attrs):
        request = self.context["request"]
        gift_amount = attrs["gift_balance_amount"]
        compensation_amount = attrs["compensation_balance_amount"]
        funding_units = attrs.get("coin_units_per_coin", LEGACY_COIN_UNITS)
        if gift_amount % funding_units or compensation_amount % funding_units:
            raise serializers.ValidationError("赠送和赔付金额须为整数店币")
        if (gift_amount or compensation_amount) and not getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False):
            raise serializers.ValidationError("赠送和赔付余额选择暂未开放")
        if funding_units != LEGACY_COIN_UNITS:
            from wallet.money import convert_coin_units

            attrs["gift_balance_amount"] = convert_coin_units(gift_amount, funding_units, LEGACY_COIN_UNITS)
            attrs["compensation_balance_amount"] = convert_coin_units(
                compensation_amount, funding_units, LEGACY_COIN_UNITS
            )
        account = request.account
        user = request.legacy_user
        if account.account_type not in (
            ClubAccount.AccountType.BOSS,
            ClubAccount.AccountType.STAFF,
        ):
            raise serializers.ValidationError("仅玩家或客服可下单")

        service_id = attrs.get("service_id") or attrs.get("product_id")
        if not service_id:
            raise serializers.ValidationError("请选择服务")

        try:
            service = ServiceItem.objects.get(id=service_id, is_active=True)
        except ServiceItem.DoesNotExist as exc:
            raise serializers.ValidationError("服务不存在或不可用") from exc

        if service.service_category and service.service_category.is_gift:
            raise serializers.ValidationError("礼物请从赠送礼物入口购买")

        from .gameplay import validate_service_gameplay

        # A purchased double package can enter the existing two-person
        # application flow, or be assigned to a complete selected team.
        validate_service_gameplay(
            service, attrs.get("game_rounds", 1), companion_assignment=service.fulfillment_provider_count == 2
        )
        attrs["service"] = service
        attrs["required_provider_count"] = service.fulfillment_provider_count
        if attrs["provider_gender"] != "ANY" and service.service_type != "COMPANION":
            raise serializers.ValidationError("仅陪玩服务可选择男陪或女陪")

        # 老板分级折扣由 coupons.benefits.effective_boss_rate 统一推导，
        # 这里只做入参校验，不再本地重复计算一份无人使用的折扣值。

        # A specified provider is a direct arrangement. Unspecified requests
        # enter the pool unless the buyer explicitly chooses voice audition.
        if "dispatch_mode" not in self.initial_data and (attrs.get("provider_id") or attrs.get("provider_ids")):
            attrs["dispatch_mode"] = "BOSS_SELECT"
        if attrs["dispatch_route"] == Order.DispatchRoute.STAFF:
            attrs["dispatch_mode"] = "AUTO_GRAB"

        from .grab_clock_contract import grab_window_available
        seats = service.fulfillment_provider_count
        if attrs["dispatch_mode"] == "AUTO_GRAB":
            if seats not in (1, 2):
                raise serializers.ValidationError("多人服务自动抢单尚未开放")
            if seats == 2 and not grab_window_available(seats):
                raise serializers.ValidationError("多人服务自动抢单尚未开放", code="GRAB_WINDOW_UNAVAILABLE")

        # 指定陪玩下单（可选）：需在解析抽成率前确定，等级抽成依赖陪玩
        provider_id = attrs.get("provider_id")
        selected_ids = attrs.get("provider_ids")
        if selected_ids is not None and provider_id:
            if selected_ids != [provider_id]:
                raise serializers.ValidationError("指定陪玩参数不一致，请重新选择")
        selected_ids = selected_ids if selected_ids is not None else ([provider_id] if provider_id else [])
        if selected_ids and attrs["dispatch_mode"] == "AUTO_GRAB":
            raise serializers.ValidationError("指定陪玩和自动抢单不能同时选择")
        if seats == 1 and attrs["dispatch_route"] == Order.DispatchRoute.STAFF and not grab_window_available(seats):
            raise serializers.ValidationError("客服安排暂不可用，请稍后重试", code="GRAB_WINDOW_UNAVAILABLE")
        if len(set(selected_ids)) != len(selected_ids):
            raise serializers.ValidationError("不能重复选择同一位陪玩")
        if selected_ids and len(selected_ids) != service.fulfillment_provider_count:
            raise serializers.ValidationError(f"该套餐须选择{service.fulfillment_provider_count}位陪玩")
        providers, provider_accounts, provider_profiles = [], [], []
        for selected_id in selected_ids:
            try:
                provider_account = None
                # The array contract always addresses business accounts. The
                # historical scalar retains legacy-ID fixture compatibility.
                if "provider_ids" not in attrs and getattr(settings, "LEGACY_FORCE_AUTH_COMPAT", False):
                    legacy_provider = (
                        get_user_model()
                        .objects.filter(
                            id=selected_id,
                            role="PROVIDER",
                        )
                        .first()
                    )
                    if legacy_provider is not None:
                        provider_account = get_or_create_account_for_legacy_user(
                            legacy_provider,
                        )
                        link_legacy_relations(legacy_provider, provider_account)
                if provider_account is None:
                    provider_account = (
                        ClubAccount.objects.select_related(
                            "escort_profile__level",
                            "legacy_mapping",
                        )
                        .filter(
                            id=selected_id,
                            account_type=ClubAccount.AccountType.PROVIDER,
                        )
                        .first()
                    )
                if provider_account is None:
                    raise ClubAccount.DoesNotExist
                provider = get_user_model().objects.get(
                    id=provider_account.legacy_mapping.legacy_user_id,
                )
            except ObjectDoesNotExist as exc:
                raise serializers.ValidationError("指定的大神不存在") from exc
            profile = getattr(provider_account, "escort_profile", None)
            reservation_conversion = self.context.get("reservation_conversion") is True
            if profile is None or profile.status == profile.Status.OFFLINE:
                raise serializers.ValidationError("指定的大神当前不可接单")
            reason = profile.order_acceptance_error(
                service,
                provider_gender=attrs["provider_gender"],
                allow_refund_recovery=not reservation_conversion,
                reservation_confirmed_at=self.context.get("reservation_confirmations", {}).get(provider_account.pk),
            )
            if reason:
                raise serializers.ValidationError(reason)
            from .services import count_capacity_orders
            from .capacity import current_capacity_limit

            if not reservation_conversion and count_capacity_orders(provider_account) >= current_capacity_limit():
                raise serializers.ValidationError("该大神接单名额已满，请重新选择")
            providers.append(provider)
            provider_accounts.append(provider_account)
            provider_profiles.append(profile)
        if len({account.pk for account in provider_accounts}) != len(provider_accounts):
            raise serializers.ValidationError("不能重复选择同一位陪玩")
        attrs["providers"] = providers
        attrs["provider_accounts"] = provider_accounts
        attrs["provider_profiles"] = provider_profiles
        attrs["provider"] = providers[0] if providers else None

        from support.assignment import selected_card

        attrs["support_contact"] = selected_card(attrs.get("support_contact_id"))

        from .purchase_benefits import is_experience, prepare_purchase

        reservation_minutes = self.context.get("reservation_minutes")
        token = attrs.get("discount_selection_token")
        discount_enabled = getattr(settings, "DISCOUNT_COMBINATIONS_PAYMENT_ENABLED", False)
        if token and not discount_enabled:
            raise serializers.ValidationError("优惠组合付款暂未开放")
        if token and attrs.get("user_coupon_id"):
            raise serializers.ValidationError("请通过优惠组合选择优惠券")
        if discount_enabled and not is_experience(service) and not token and not self.context.get("card_principal"):
            raise serializers.ValidationError("请先读取并确认优惠组合")
        if token:
            from .discount_selection import preview_selected_discount
            from .pricing import DiscountResult

            selected, promotion, user_coupon = preview_selected_discount(
                account, service, attrs.get("game_rounds", 1), token, reservation_minutes
            )
            if "user_coupon_id" in attrs and attrs["user_coupon_id"] is None and selected.coupon_id is not None:
                raise serializers.ValidationError("已选择不使用优惠券，请重新确认优惠组合")
            attrs["discount_option_key"] = selected.key
            result = DiscountResult(
                original_amount=selected.original_amount,
                boss_discount=selected.boss_discount,
                promo_discount=selected.promo_discount,
                coupon_discount=selected.coupon_discount,
                amount=selected.amount,
            )
        else:
            result, promotion, user_coupon = prepare_purchase(
                account, service, attrs.get("game_rounds", 1), attrs.get("user_coupon_id"), reservation_minutes
            )
        attrs["promotion"] = promotion
        attrs["original_amount"] = result.original_amount
        attrs["boss_discount"] = result.boss_discount
        attrs["promo_discount"] = result.promo_discount
        attrs["coupon_discount"] = result.coupon_discount
        attrs["amount"] = result.amount
        attrs["user_coupon"] = user_coupon
        attrs["pricing"] = result

        # 拆账参数：抽成率 活动>陪玩等级>店铺；推荐人分佣按下单老板配置计提
        escort_profile = provider_profiles[0] if provider_profiles else None
        from .commission import resolve, snapshot
        from .pricing import PricingError

        commission_basis = result.amount
        if getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
            from .purchase_benefits import vip_safe_box_subsidy_basis

            commission_basis = (
                vip_safe_box_subsidy_basis(account, service, attrs.get("game_rounds", 1), user_coupon, result)
                or result.amount
            )
        try:
            plan = resolve(service, commission_basis, profile=escort_profile, promotion=promotion)
        except PricingError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        attrs["commission_snapshot"] = snapshot(plan)
        attrs["commission_rate"] = plan["commission_rate"]
        attrs["commission_allocation_pending"] = bool(plan.get("commission_allocation_pending"))
        if plan.get("game_commission_snapshot", {}).get("personal_rules") and provider_profiles:
            try:
                attrs["personal_game_snapshots"] = [
                    resolve(service, commission_basis, profile=person, promotion=promotion)["game_commission_snapshot"]
                    for person in provider_profiles
                ]
            except PricingError as exc:
                raise serializers.ValidationError(str(exc)) from exc
        from .pricing import club_provider_specs

        specs = (
            None
            if attrs["commission_allocation_pending"]
            else club_provider_specs(service, [escort_profile], commission_basis)
        )
        attrs["commission_spec"] = (
            {"commission_type": "FIXED", "commission_fixed": plan["commission_fixed"], "commission_rate": 0}
            if plan["commission_type"] == "FIXED"
            else specs[0]
            if specs
            else {"commission_rate": attrs["commission_rate"]}
        )
        if len(provider_profiles) == 2:
            from .commission import fixed_specs

            if plan["commission_type"] == "FIXED":
                selected_specs = fixed_specs(result.amount, 2, plan["commission_fixed"])
            else:
                try:
                    selected_specs = club_provider_specs(service, provider_profiles, result.amount)
                except PricingError as exc:
                    raise serializers.ValidationError(str(exc)) from exc
                if selected_specs is None:
                    selected_specs = [
                        {
                            "commission_rate": resolve(service, result.amount, profile=profile, promotion=promotion)[
                                "commission_rate"
                            ]
                        }
                        for profile in provider_profiles
                    ]
            attrs["provider_specs"] = selected_specs
        from .inviter import buyer_inviter

        attrs["inviter"], attrs["inviter_account"], attrs["inviter_commission_rate"] = buyer_inviter(account, user)

        return attrs
