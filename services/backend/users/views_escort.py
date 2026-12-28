"""陪玩排班、接单状态、统计与通行证。

从 users/views.py 按领域切出（第 14 轮）；import 路径由 users/views.py 保持不变。
"""

from .closure_purchase import provider_pass_closure_refusal
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.provider_lifecycle import (
    ProviderLifecycleError,
    lock_active_provider_operation,
    lock_provider_accounts_for_read,
)
from common.api_envelope import error_response, error_from_status
from datetime import timedelta
from django.conf import settings as django_settings
from django.db.models import BigIntegerField, Case, F, Q, Sum, When
from django.db.models.functions import TruncDate
from django.utils import timezone
from engagement.services import change_points, locked_profile as locked_points_profile
from .models import EscortProfile, EscortSchedule, ProviderPassPointRedemption, ProviderPassPurchase
from orders.capacity import current_capacity_limit
from orders.main_order_waiver import verified_waiver_order_ids
from orders.models import Order, OrderParticipationSegment, OrderProvider
from orders.services import active_orders_for, count_capacity_orders
from .pass_history import HISTORY_LINKS, owned_pass_purchases, pass_purchase_data
from .pass_license import refusal, status as pass_license_status
from .pass_points import available, available as points_payment_available, lock_and_verify
from .pass_rules import lock_pass_config, pass_purchase_block_reason
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from stores.certificate_admission import enabled as certificate_enforcement_enabled
from stores.conf import settings
from stores.context import current_currency_name
from stores.db import transaction
from wallet.book_snapshot import read_addressed_wallet, wallet_book_read
from wallet.book_write_gate import admit_wallet_write
from wallet.models import Transaction, get_pass_daily_price, get_pass_delay_seconds, get_platform_wallet
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units, submitted_coin_units
from wallet.notifier import notify_wallet_update
from wallet.receipts import fund_success, recover_fund_result
from wallet.services import WalletAddressingError, claim_fund_write, get_wallet, peek_fund_write
from engagement.db_conflict import api_lock_conflict


class UpdateEscortStatusView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅陪玩可操作")

        try:
            profile = request.account.escort_profile
        except EscortProfile.DoesNotExist:
            return error_from_status(403, "未创建大神资料")

        status = request.data.get("status", "").upper()
        if status not in ("AVAILABLE", "BUSY", "OFFLINE"):
            return error_from_status(400, "状态非法")

        profile.status = getattr(EscortProfile.Status, status)
        profile.save(update_fields=["status"])
        return Response({"code": 0, "msg": "状态已更新"})


class ProviderStatsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    INCOME_TREND_DAYS = 7

    def _income_trend(self, incomes, amount, today):
        """近 N 日陪玩收益趋势（INCOME+SUCCESS 按自然日聚合，缺失日补零）。"""
        start_date = today - timedelta(days=self.INCOME_TREND_DAYS - 1)
        buckets = {(start_date + timedelta(days=i)).isoformat(): 0 for i in range(self.INCOME_TREND_DAYS)}
        rows = (
            incomes.filter(created_at__date__gte=start_date, created_at__date__lte=today)
            .annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(total=Sum(amount))
        )
        for row in rows:
            buckets[row["day"].isoformat()] = row["total"] or 0
        return [{"date": day, "income": amount} for day, amount in buckets.items()]

    def _income_stats(self, request, today):

        unknown = {"total_income": None, "income_trend": None}
        try:
            if django_settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                wallet = read_addressed_wallet(account=request.account, user=request.legacy_user)
            else:
                wallet = get_wallet(account=request.account, user=request.legacy_user, create=False, bind_missing=False)
        except WalletAddressingError:
            return unknown
        units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
        incomes = (
            Transaction.objects.filter(
                wallet=wallet, tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS
            )
            if wallet
            else Transaction.objects.none()
        )
        amount = F("amount")
        if units != LEGACY_COIN_UNITS:
            amount = Case(
                When(coin_units_per_coin=LEGACY_COIN_UNITS, then=F("amount") * (units // LEGACY_COIN_UNITS)),
                default=F("amount"),
                output_field=BigIntegerField(),
            )
        elif incomes.exclude(coin_units_per_coin=LEGACY_COIN_UNITS).exists():
            return unknown
        return {
            "total_income": incomes.aggregate(total=Sum(amount))["total"] or 0,
            "income_trend": self._income_trend(incomes, amount, today),
            **({"coin_units_per_coin": units} if units != LEGACY_COIN_UNITS else {}),
        }

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅陪玩可查看")
        return self._stats(request)

    @wallet_book_read
    def _stats(self, request):
        account = request.account
        # A service can have two players or several successive participants.
        # A released pre-start assignment with no share is not a completed job.
        meaningful = (
            Q(providers__released_at__isnull=True)
            | Q(providers__settlement_base__gt=0)
            | Q(providers__provider_income__gt=0)
        )
        identity = (
            Q(provider_account=account)
            | (Q(providers__provider_account=account) & meaningful)
            | Q(
                original_attribution__segments__provider_account=account,
                original_attribution__segments__started_at__isnull=False,
            )
        )
        if request.legacy_user:
            identity |= Q(provider_account__isnull=True, provider=request.legacy_user)
            identity |= (
                Q(providers__provider_account__isnull=True, providers__provider=request.legacy_user) & meaningful
            )
        orders = Order.objects.filter(identity, is_gift_snapshot=False).distinct()
        today_date = timezone.localdate()
        today_segments = OrderParticipationSegment.objects.filter(
            provider_account=account, accepted_at__date=today_date
        ).values("attribution__order_id")
        today_legacy_shares = OrderProvider.objects.filter(
            provider_account=account, order__original_attribution__isnull=True, created_at__date=today_date
        ).values("order_id")
        today = orders.filter(
            Q(pk__in=today_segments)
            | Q(pk__in=today_legacy_shares)
            | Q(original_attribution__isnull=True, provider_account=account, created_at__date=today_date)
        )
        if request.legacy_user:
            today = orders.filter(
                Q(pk__in=today_segments)
                | Q(pk__in=today_legacy_shares)
                | Q(original_attribution__isnull=True, provider_account=account, created_at__date=today_date)
                | Q(
                    original_attribution__isnull=True,
                    provider_account__isnull=True,
                    provider=request.legacy_user,
                    created_at__date=today_date,
                )
            )

        profile = EscortProfile.objects.filter(account=account).first()

        completed_orders = orders.filter(status=Order.Status.COMPLETED).exclude(
            payment_status=Order.PaymentStatus.REFUNDED, points_redemption__isnull=True
        )
        waived = verified_waiver_order_ids(completed_orders.values("pk"))
        total_completed = completed_orders.exclude(pk__in=waived).count()
        total_cancelled = orders.filter(status=Order.Status.CANCELLED).count()
        finished = total_completed + total_cancelled
        completion_rate = round(total_completed / finished * 100) if finished else 0

        active_orders = count_capacity_orders(request.account)

        return Response(
            {
                "code": 0,
                "data": {
                    "today_orders": today.count(),
                    "serving": active_orders_for(account, provider_id=getattr(request.legacy_user, "pk", None))
                    .filter(status=Order.Status.IN_SERVICE, is_gift_snapshot=False)
                    .count(),
                    "active_orders": active_orders,
                    "max_concurrent_orders": current_capacity_limit(),
                    "total_completed": total_completed,
                    "pending": orders.filter(status=Order.Status.PENDING).count(),
                    "rating_avg": float(profile.rating_avg) if profile else 0,
                    "rating_count": profile.rating_count if profile else 0,
                    **self._income_stats(request, today_date),
                    "completion_rate": completion_rate,
                    "escort_status": profile.status if profile else EscortProfile.Status.OFFLINE,
                },
            }
        )


class ProviderPassView(APIView):
    """陪玩通行证：余额购买，决定公共单池的提前可见时间。

    档位价格与延迟已下沉到 ``SystemConfig``（``wallet.models`` 的
    ``get_pass_daily_price`` / ``get_pass_delay_seconds``），运营调价即时生效、
    无需发版；未配置时回落出厂默认值，与历史硬编码完全一致。
    """

    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = "wallet_write"

    def _profile(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return None
        return (
            EscortProfile.objects.filter(account=request.account)
            .prefetch_related("qualifications__game_category")
            .first()
        )

    def _data(self, request, profile, *, wallet):
        units = wallet.coin_units_per_coin
        products = []
        for tier, label in EscortProfile.PassTier.choices:
            products.append(
                {
                    "tier": tier,
                    "name": label,
                    "daily_price": convert_coin_units(get_pass_daily_price(tier), LEGACY_COIN_UNITS, units),
                    "delay_seconds": get_pass_delay_seconds(tier),
                }
            )
        history_qs = (
            owned_pass_purchases(request.account, profile.user_id, getattr(request.legacy_user, "pk", None))
            .select_related(*HISTORY_LINKS)
            .order_by("-created_at", "-pk")
        )
        # Keep every historical queued purchase reachable even when more than
        # twenty later purchases are present in the normal history page.
        recent = list(history_qs[:20])
        known = {item.pk for item in recent}
        pending = list(history_qs.filter(starts_at__gt=timezone.now(), refund__isnull=True))
        history = recent + [item for item in pending if item.pk not in known]
        now = timezone.now()
        license_status = pass_license_status()
        return {
            "balance": wallet.balance,
            **({"coin_units_per_coin": units} if units != LEGACY_COIN_UNITS else {}),
            "license_status": license_status,
            "license_purchase_allowed": license_status == "ALLOW",
            "points_payment_available": points_payment_available(),
            "active_tier": profile.active_pass_tier,
            "active_tier_display": dict(EscortProfile.PassTier.choices).get(
                profile.active_pass_tier,
                "无通行证",
            ),
            "expires_at": profile.pass_expires_at,
            "current_delay_seconds": profile.order_visibility_delay_seconds,
            "no_pass_delay_seconds": get_pass_delay_seconds(""),
            "purchase_block_reason": (
                "本店已暂停销售通行证"
                if license_status == "DISABLED"
                else "门店授权状态暂时无法核验，请稍后重试"
                if license_status == "UNKNOWN"
                else "门店授权暂不允许购买通行证，请联系平台"
                if license_status != "ALLOW"
                else pass_purchase_block_reason(profile)
            ),
            "products": products,
            "history": [
                pass_purchase_data(item, now=now, units=units, account_id=request.account.pk) for item in history
            ],
        }

    @wallet_book_read
    def get(self, request):
        profile = self._profile(request)
        if profile is None:
            return error_from_status(403, "仅陪玩可购买通行证")
        try:
            wallet = read_addressed_wallet(account=request.account, user=request.legacy_user)
        except WalletAddressingError:
            return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
        return Response({"code": 0, "data": self._data(request, profile, wallet=wallet)})

    @api_lock_conflict
    @recover_fund_result("provider.pass")
    def post(self, request):
        profile = self._profile(request)
        if profile is None:
            return error_from_status(403, "仅陪玩可购买通行证")
        # 装饰器已先核对持久资金回执；这里只守卫真正的新购买。
        denied = provider_pass_closure_refusal()
        if denied is not None:
            return denied
        points_requested = "points_quote_token" in request.data
        points_token = request.data.get("points_quote_token")
        if points_requested:
            if not available():
                return error_from_status(400, "通行证积分抵扣暂未开放")
            if not isinstance(points_token, str) or not points_token:
                return error_from_status(400, "积分报价无效，请重新核对")
        tier = str(request.data.get("tier") or "").upper()
        if tier not in dict(EscortProfile.PassTier.choices):
            return error_from_status(400, "请选择有效通行证")
        try:
            days = serializers.IntegerField(min_value=1, max_value=1).run_validation(request.data.get("days", 1))
        except serializers.ValidationError:
            return error_from_status(400, "购买天数非法")
        if days != 1:
            return error_from_status(400, "通行证按日采购，每次有效期 1 天")
        try:
            requested_units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
        except ValueError as exc:
            return error_from_status(400, str(exc))

        with transaction.atomic():
            admit_wallet_write()
            denied = refusal(pass_license_status())
            if denied is not None:
                return denied
            if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
                try:
                    active = lock_active_provider_operation(request.account)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请联系客服")
                if not active:
                    return error_from_status(409, "陪玩账号状态已变化，请重新登录")
            lock_pass_config()
            # Serialize the final sale decision with the store's switch.
            denied = refusal(pass_license_status(lock=True))
            if denied is not None:
                return denied
            daily_price = get_pass_daily_price(tier, lock=True)
            if daily_price < 1 or daily_price > 2147483647:
                return error_from_status(400, "通行证价格配置异常，请联系客服")
            if "expected_daily_price" in request.data and request.data["expected_daily_price"] != convert_coin_units(
                daily_price, LEGACY_COIN_UNITS, requested_units
            ):
                return error_from_status(400, "通行证价格已更新，请刷新后确认购买")
            original_amount = daily_price * days
            paid_amount = original_amount
            locked_profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            replayed, reason = peek_fund_write(
                account=request.account, request_id=request.data.get("client_request_id")
            )
            if replayed:
                return error_from_status(409, reason)
            # 等待价格/档案锁期间可能开始闭店；持久回执之后再次守住新写。
            denied = provider_pass_closure_refusal()
            if denied is not None:
                return denied
            reason = pass_purchase_block_reason(locked_profile)
            if reason:
                return error_from_status(400, reason)
            wallet = get_wallet(
                account=request.account,
                user=request.legacy_user,
                for_update=True,
            )
            if not wallet.is_active:
                return error_from_status(403, "钱包不可用")
            units = wallet.coin_units_per_coin
            if requested_units != units and (
                "expected_daily_price" in request.data or "coin_units_per_coin" in request.data
            ):
                return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
            point_terms = None
            point_profile = None
            if points_token is not None:
                locked_account = lock_provider_accounts_for_read([request.account.pk]).get(request.account.pk)
                if (
                    not locked_account
                    or not locked_account.is_active
                    or not locked_account.can_login
                    or locked_account.business_cycle != request.account.business_cycle
                ):
                    raise ValidationError("陪玩账号状态已变化，请重新登录")
                point_profile = locked_points_profile(locked_account)
                point_terms = lock_and_verify(locked_account, tier, daily_price, points_token, point_profile)
                paid_amount = point_terms["calculation"]["payable_units"]
            wallet_amount = convert_coin_units(paid_amount, LEGACY_COIN_UNITS, units)
            if wallet.balance < wallet_amount:
                if points_token is not None:
                    transaction.set_rollback(True)
                return error_from_status(400, f"{current_currency_name()}余额不足，请联系客服核对")
            platform_wallet = get_platform_wallet(for_update=True)
            if platform_wallet.coin_units_per_coin != units or (
                units != LEGACY_COIN_UNITS and not platform_wallet.is_active
            ):
                if points_token is not None:
                    transaction.set_rollback(True)
                return error_from_status(409, "陪玩和门店钱包单位待核对")
            if platform_wallet.balance + wallet_amount > coin_amount_limit(units):
                if points_token is not None:
                    transaction.set_rollback(True)
                return error_from_status(400, "平台入账金额超过系统范围，请联系客服")
            if certificate_enforcement_enabled():
                denied = refusal(pass_license_status(lock=True))
                if denied is not None:
                    transaction.set_rollback(True)
                    return denied
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=request.data.get("client_request_id"),
                scope="provider.pass",
                fingerprint=f"{tier}:{days}:{paid_amount}",
            )
            if not allowed:
                if points_token is not None:
                    transaction.set_rollback(True)
                return error_from_status(409, reason)
            starts_at = timezone.now()
            expires_at = starts_at + timedelta(days=days)
            before = wallet.balance
            wallet.balance -= wallet_amount
            wallet.save(update_fields=["balance"])
            tx = Transaction.objects.create(
                wallet=wallet,
                amount=-wallet_amount,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.PASS_PURCHASE,
                balance_before=before,
                balance_after=wallet.balance,
                remark=f"{dict(EscortProfile.PassTier.choices)[tier]} {days}天",
            )
            purchase = ProviderPassPurchase.objects.create(
                provider=request.legacy_user,
                account=request.account,
                business_cycle=request.account.business_cycle,
                tier=tier,
                days=days,
                daily_price=daily_price,
                original_amount=original_amount,
                discount_amount=0,
                point_discount_amount=original_amount - paid_amount,
                paid_amount=paid_amount,
                starts_at=starts_at,
                expires_at=expires_at,
                transaction=tx,
            )
            if point_terms and point_terms["calculation"]["points_hundredths"]:
                calculation, rules = point_terms["calculation"], point_terms["rules"]
                ledger = change_points(
                    point_profile,
                    -calculation["points_hundredths"],
                    f"pass:{purchase.pk}:points",
                    "PASS_POINTS",
                    f"通行证购买 #{purchase.pk} 积分抵扣",
                )
                ProviderPassPointRedemption.objects.create(
                    purchase=purchase,
                    ledger=ledger,
                    points_hundredths=calculation["points_hundredths"],
                    discount_units=calculation["discount_units"],
                    group_points_hundredths=rules["group_point_hundredths"],
                    group_coin_units=rules["group_coin_units"],
                    max_ratio_basis_points=rules["max_ratio_basis_points"],
                    config_version=rules["version"],
                    groups=calculation["selected_groups"],
                )
            platform_before = platform_wallet.balance
            platform_wallet.balance += wallet_amount
            platform_wallet.save(update_fields=["balance"])
            Transaction.objects.create(
                wallet=platform_wallet,
                amount=wallet_amount,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.PASS_INCOME,
                balance_before=platform_before,
                balance_after=platform_wallet.balance,
                external_tx_id=tx.tx_no,
                remark=f"通行证购买 #{purchase.pk}：{tx.remark}",
            )
            locked_profile.pass_tier = tier
            locked_profile.pass_expires_at = expires_at
            locked_profile.save(update_fields=["pass_tier", "pass_expires_at"])
            result = fund_success(
                request, "provider.pass", msg="通行证购买成功", data=self._data(request, locked_profile, wallet=wallet)
            )
            transaction.on_commit(lambda: notify_wallet_update(wallet))

        return result


class EscortScheduleView(APIView):
    """陪玩每周循环档期：GET 读取已设时段，PUT 整表覆盖。

    PUT 接收 slots 列表，每项 {weekday, start_minute, end_minute}，
    结束分钟小于开始分钟表示次日；在事务内锁定本人档案并整表替换。
    """

    permission_classes = [IsClubAccountAuthenticated]

    def _serialize(self, account):
        user_id = EscortProfile.objects.filter(account=account).values_list("user_id", flat=True).first()
        owned = Q(account=account)
        if user_id:
            owned |= Q(account__isnull=True, provider_id=user_id)
        return [
            {
                "weekday": s.weekday,
                "start_minute": s.start_minute,
                "end_minute": s.end_minute,
            }
            for s in EscortSchedule.objects.filter(owned).order_by("weekday", "start_minute", "end_minute", "pk")
        ]

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅陪玩可查看档期")
        return Response({"code": 0, "data": self._serialize(request.account)})

    def put(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅陪玩可设置档期")

        slots = request.data.get("slots")
        if not isinstance(slots, list):
            return error_from_status(400, "档期数据格式非法")

        def integer(value):
            if type(value) is int:
                return value
            if (
                isinstance(value, str)
                and value.strip().isascii()
                and value.strip().isdigit()
                and len(value.strip()) <= 4
            ):
                return int(value.strip())
            raise ValueError("invalid integer")

        cleaned = set()
        for slot in slots:
            try:
                weekday = integer(slot["weekday"])
                start_minute = integer(slot["start_minute"])
                end_minute = integer(slot["end_minute"])
            except (KeyError, TypeError, ValueError):
                return error_from_status(400, "档期数据格式非法")
            if weekday < 0 or weekday > 6:
                return error_from_status(400, "星期取值非法")
            if not 0 <= start_minute < 1440 or not 0 <= end_minute <= 1440 or start_minute == end_minute:
                return error_from_status(400, "开始或结束时间无效，请选择不同的起止时间")
            cleaned.add((weekday, start_minute, end_minute))

        with transaction.atomic():
            profile = EscortProfile.objects.select_for_update().filter(account=request.account).first()
            if not profile:
                return error_from_status(403, "未创建陪玩资料")
            owned = Q(account=request.account) | Q(account__isnull=True, provider_id=profile.user_id)
            EscortSchedule.objects.filter(owned).delete()
            EscortSchedule.objects.bulk_create(
                [
                    EscortSchedule(
                        provider_id=profile.user_id,
                        account=request.account,
                        weekday=weekday,
                        start_minute=start_minute,
                        end_minute=end_minute,
                    )
                    for weekday, start_minute, end_minute in sorted(cleaned)
                ]
            )
            saved = self._serialize(request.account)

        return Response(
            {
                "code": 0,
                "msg": "档期已保存",
                "data": saved,
            }
        )
