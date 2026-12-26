"""后台账号、陪玩、封禁、评价、角色与审计日志。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

from django.contrib.auth import get_user_model

from .ban_utils import active_ban_for, apply_ban, lift_ban
from .mixins import EnvelopeViewSetMixin, WalletBookReadViewSetMixin
from .models import AccountBan
from .permissions import IsConsoleUser, PERMISSION_GROUPS, get_account_permissions
from .serializers import (
    AdminAuditLogSerializer,
    AdminCreateEscortSerializer,
    AdminCreateMembershipSerializer,
    AdminDisposeRecordSerializer,
    AdminEscortSerializer,
    AdminEvaluationSerializer,
    AdminMembershipSerializer,
    AdminRoleSerializer,
    AdminUpdateMembershipSerializer,
    AdminUserSerializer,
    BanActionSerializer,
    BanRecordSerializer,
)
from club_accounts.models import ClubAccount, LegacyAccountMap
from collections.abc import Mapping
from common.api_envelope import error_response, error_from_status
from common.media import build_media_url
from common.params import parse_flag, truthy
from console.models import AdminAuditLog, AdminMembership, AdminRole
from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from orders.models import Evaluation, Order, OrderProvider
from orders.notifier import notify_evaluation_update, notify_order_update
from orders.ratings import refresh_escort_rating
from orders.services import (
    ACTIVE_ORDER_STATUSES,
    active_orders_for,
    ensure_provider_dispatch_locks,
    lock_provider_dispatch,
)
from rest_framework import serializers as rest_serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet
from stores.context import current_currency_name
from stores.db import transaction
from users.models import EscortProfile
from wallet.book_snapshot import wallet_book_read
from wallet.models import DisposeRecord, Transaction, Wallet
from wallet.receipts import fund_success, recover_fund_result
from wallet.services import WalletAddressingError, claim_fund_write, get_wallet, peek_fund_write

from .cash_deposit import list_topups
from .cash_deposit import register_topup
from .closure_recharge_accounts import account_create_closure_refusal
from .deposit_refund import preview_deposit_refund
from .deposit_refund import refund_deposit
from .deposit_refund import verify_return_receipt
from .dispatch_original_facts import today_dispatch_totals
from .dispose_receipts import require_dispose_operator
from .dispose_receipts import verify_dispose_receipt
from .invite_referral_binding import bind_invite
from .middleware import masked_audit_body
from club_accounts.provider_lifecycle import ProviderLifecycleError
from club_accounts.provider_lifecycle import ensure_provider_lifecycle
from club_accounts.provider_lifecycle import lock_provider_operation
from common.compliance import record_content_receipt
from django.db import DatabaseError
from django.db import InterfaceError
from engagement.models import ClubOperationConfig
from engagement.retirement import preview_retirement
from engagement.retirement import retire
from engagement.services import config
from engagement.vip_transition import transition_guard_enabled
from orders.evaluation_replies import reply_notice_preview
from orders.evaluation_replies import valid_reply_version
from orders.evaluation_replies import write_reply_if_current
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError
from site_messages.evaluation_reply_notice import enabled as reply_notice_enabled
from site_messages.evaluation_reply_notice import record as record_reply_notice
from site_messages.evaluation_reply_notice import schedule_immediate as schedule_reply_notice
from stores.license_audit import restrict_audit_logs
from users.qualification_serializers import save_qualifications
from users.qualifications import filtered_qualifications
from wallet.book_write_gate import admit_wallet_write
from wallet.config_amounts import config_coin_units
from wallet.models import new_wallet_coin_units
from wallet.money import COIN_HUNDREDTHS
from wallet.money import COIN_HUNDREDTHS_PER_LEGACY_UNIT
from wallet.money import LEGACY_COIN_UNITS
from wallet.money import coin_amount_limit
from wallet.money import convert_coin_units
from wallet.money import submitted_coin_units
from wallet.notifier import notify_wallet_update

User = get_user_model()

_BAN_BLOCKING_ORDER_SAMPLE = 20


def _actor_has_perm(request, code):
    """判断当前请求者是否持有某权限点。

    与 ``HasConsolePerm`` 同源：走 ``get_account_permissions``。用于 action 内部的**二次**细粒度判定
    （例如 force 强制封禁需要比进入 action 更高的权限）。
    """
    account = getattr(request, "account", None)
    if account is None:
        return False
    return code in get_account_permissions(account)


def _summarize_orders(queryset):
    """把在途订单查询集汇总成「真实总数 + 采样列表」。

    总数与采样必须分开算：拿 ``len(采样)`` 当总数，在超过 20 笔时会给运营
    一个错的数字（真有 25 笔却提示「还有 20 笔」）。

    Returns:
        tuple[int, list[tuple[int, str]]]: ``(真实总数, 采样的 (id, order_no) 列表)``，
            采样最多 ``_BAN_BLOCKING_ORDER_SAMPLE`` 条。
    """
    total = queryset.count()
    if not total:
        return 0, []
    sample = list(queryset.order_by("-created_at").values_list("id", "order_no")[:_BAN_BLOCKING_ORDER_SAMPLE])
    return total, sample


def _provider_active_orders(account):
    """账户作为**陪玩**的在途订单。

    口径完全复用 ``orders.services.active_orders_for``，双陪订单的
    ``OrderProvider`` 次陪维度也在内，不在这里重写 Q 条件。
    """
    return _summarize_orders(active_orders_for(account))


def _customer_active_orders(account):
    """账户作为**顾客（老板）**的在途订单。

    仅用于封禁成功后回传 ``orphaned_order_*`` 提示，**不参与阻断**。
    """
    return _summarize_orders(
        Order.objects.filter(
            customer_account=account,
            status__in=ACTIVE_ORDER_STATUSES,
        )
    )


def _do_ban(request, account, *, role):
    """执行封禁的公共流程，返回 DRF ``Response``。

    Args:
        request: DRF 请求。
        account: 被封禁的 ``ClubAccount``。
        role: ``'provider'`` 或 ``'boss'``，决定在途订单查哪个维度、是否阻断。

    两侧行为**有意不同**：

    - ``provider``：查陪玩维度（含双陪次席），有在途就**硬阻断 409**；
    - ``boss``：查顾客维度，**不阻断**，照常封禁，只在成功响应里回传
      ``orphaned_order_*``，让客服当场看见自己刚让哪几单失去了顾客侧。

    老板侧不阻断是刻意的，不是漏了，理由记在这里免得后人「补全」回去：

    1. 用户拍板的硬阻断只针对「有在途订单的**陪玩**」，扩到老板是自行加需求；
    2. 封老板的典型场景是欺诈/盗刷/拒付，客服要的是立刻生效。老板侧频繁弹 409
       会把客服训练成无脑勾 force，**连带陪玩侧那道真正重要的闸门一起失效**。
       一道所有人都习惯性绕过的闸门比没有闸门更糟；
    3. 老板只要挂一笔单不结就能让自己封不掉，等于给作恶者护身符。

    信息给到人，决策权留给人，不制造习惯化。

    其余规则：
      - 原因必填，空则 400；
      - 带 ``force=true`` 可跳过在途拦截，但需额外持有 ``user:ban_force``，
        否则 403。注意「有没有 force 权限」必须在「有没有在途订单」之前判，
        否则无权限者能靠观察 409 与 403 的响应差异探出目标是否在接单；
      - 重复封禁不报错：apply_ban 会收口旧记录并继承封禁前快照。

    真实 HTTP 状态码而非仅 envelope code：AdminAuditLog 中间件只对
    ``status_code < 400`` 落审计，被拦截的封禁本就没发生，不该留下成功流水。
    """
    payload = BanActionSerializer(data=request.data)
    payload.is_valid(raise_exception=True)

    reason = (payload.validated_data.get("reason") or "").strip()
    if not reason:
        return error_from_status(400, "封禁原因必填")
    expires_at = payload.validated_data.get("expires_at")
    if expires_at is not None and expires_at <= timezone.now():
        return error_from_status(400, "自动解封时间必须晚于当前时间")

    force = truthy(request.data.get("force", False))
    if force and not _actor_has_perm(request, "user:ban_force"):
        return error_from_status(403, "无强制封禁权限（user:ban_force）")

    if role == "provider":
        ensure_provider_dispatch_locks([account.pk])
    try:
        with transaction.atomic():
            # All dispatch paths acquire this same per-provider lock before
            # checking eligibility and claiming capacity. Hold it through the
            # active-order check and account update so a non-forced ban cannot
            # use a count made stale by a concurrently committed assignment.
            # The ban must not lock an order row after taking this lock: the
            # assignment lock order is order -> provider capacity lock.
            if role == "provider":
                lock_provider_dispatch([account.pk])
                active_count, active_sample = _provider_active_orders(account)
            else:
                # Boss bans intentionally do not block on active orders.
                active_count, active_sample = _customer_active_orders(account)

            if role == "provider" and not force and active_count:
                return error_from_status(
                           409,
                           f"该账户还有 {active_count} 笔在途订单，请先处理完再封禁",
                           data={
                            "active_order_count": active_count,
                            "active_order_ids": [row[0] for row in active_sample],
                            "active_order_nos": [row[1] for row in active_sample],
                            "truncated": active_count > len(active_sample),
                        },
                       )

            ban = apply_ban(
                account,
                reason=reason,
                operator=getattr(request, "legacy_user", None),
                operator_account=getattr(request, "account", None),
                expires_at=expires_at,
            )
    except ValueError as exc:
        return error_from_status(400, str(exc))

    data = BanRecordSerializer(ban).data
    if active_count:
        # 封禁已生效，但这几单的一侧当事人刚被锁掉，交给人去善后。
        data["orphaned_order_count"] = active_count
        data["orphaned_order_ids"] = [row[0] for row in active_sample]
        data["orphaned_order_nos"] = [row[1] for row in active_sample]
        data["orphaned_truncated"] = active_count > len(active_sample)
    return Response({"code": 0, "data": data})


def _do_unban(request, account):
    """执行解封的公共流程，返回 DRF ``Response``。

    幂等：账户当前没有生效封禁时返回成功（code 0），不报错——运营重复点两次
    「解封」不该看到红色报错，且并发下第二次请求本就无事可做。
    """
    payload = BanActionSerializer(data=request.data)
    payload.is_valid(raise_exception=True)
    reason = (payload.validated_data.get("reason") or "").strip()

    ban = active_ban_for(account)
    if ban is None:
        return Response({"code": 0, "data": None, "msg": "该账户当前没有生效的封禁"})

    ban = lift_ban(
        ban,
        lifted_by=getattr(request, "legacy_user", None),
        lifted_by_account=getattr(request, "account", None),
        reason=reason,
    )
    return Response({"code": 0, "data": BanRecordSerializer(ban).data})


def _ban_history(view, account):
    records = (
        AccountBan.objects.filter(account=account)
        .select_related(
            "account",
            "operator_account",
            "lifted_by_account",
        )
        .order_by("-banned_at", "-id")
    )
    page = view.paginate_queryset(records)
    response = view.get_paginated_response(BanRecordSerializer(page, many=True).data)
    active = records.filter(status=AccountBan.Status.ACTIVE).first()
    response.data["data"]["active"] = BanRecordSerializer(active).data if active else None
    response.data["data"]["account_active"] = account.is_active
    response.data["data"]["can_login"] = account.can_login
    return response


class BanViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """封禁审计列表：只读，供后台追溯谁在何时因何封了谁。

    写入一律走 users/escorts 的 ban/unban action，这里不开任何写口子，
    否则「审计表」自己就能被改，审计也就没了意义。
    """

    serializer_class = BanRecordSerializer
    default_perm = "user:view"

    def get_queryset(self):
        qs = AccountBan.objects.select_related(
            "account",
            "operator",
            "operator_account",
            "lifted_by",
            "lifted_by_account",
        ).order_by("-banned_at")
        account_id = self.request.query_params.get("account_id")
        if account_id:
            qs = qs.filter(account_id=account_id)
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        return qs


class UserViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminUserSerializer
    # post 仅为 ban/unban 两个 action 开放；本 ViewSet 不提供 create。
    http_method_names = ["get", "patch", "put", "post", "head", "options"]
    default_perm = "user:view"
    required_perms = {
        "update": "user:edit",
        "partial_update": "user:edit",
        "ban": "user:ban",
        "unban": "user:ban",
        "retire": "user:retire",
        "retire_preview": "user:retire",
    }

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Serialize profile edits with VIP recalculation so an older form
        # cannot write the previous grade back after a concurrent change.
        has_invite = (
            "invite_code" in request.query_params or isinstance(request.data, Mapping) and "invite_code" in request.data
        )
        if transition_guard_enabled():
            config()
            ClubOperationConfig.objects.select_for_update().get(pk=1)
            if not has_invite:
                list(
                    ClubAccount.objects.select_for_update()
                    .filter(pk=kwargs.get("pk"), account_type=ClubAccount.AccountType.BOSS)
                    .values_list("pk", flat=True)
                )
        if has_invite:
            return bind_invite(request, self.get_object().pk)
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        if request.data.get("confirm") is not True:
            raise rest_serializers.ValidationError("请确认退店清空内容")
        account = retire(
            self.get_object(), request.account, request.data.get("reason"), request.data.get("confirmation_token")
        )
        return Response(
            {
                "code": 0,
                "msg": "业务权益已重置，历史订单和财务记录已保留",
                "data": {"business_cycle": account.business_cycle},
            }
        )

    @action(detail=True, methods=["get"], url_path="retire-preview")
    def retire_preview(self, request, pk=None):
        return Response({"code": 0, "data": preview_retirement(self.get_object(), request.account)})

    def create(self, request, *args, **kwargs):
        """显式关闭建号入口：老板账户由老板端注册产生，后台不许凭空造。"""
        return error_from_status(405, "不支持在后台创建老板账户")

    def get_queryset(self):
        # 老板信息管理：仅业务账户中的老板，不含陪玩和后台人员。
        qs = (
            ClubAccount.objects.filter(account_type=ClubAccount.AccountType.BOSS)
            .select_related("wallet", "boss_type", "inviter")
            .order_by("-created_at")
        )
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get("boss_no")
        if boss_no:
            qs = qs.filter(account_no__icontains=boss_no)
        nickname = self.request.query_params.get("nickname")
        if nickname:
            qs = qs.filter(nickname__icontains=nickname)
        keyword = self.request.query_params.get("keyword", "").strip()
        if keyword:
            qs = qs.filter(
                Q(nickname__icontains=keyword) | Q(username__icontains=keyword) | Q(account_no__icontains=keyword)
            )
        phone = self.request.query_params.get("phone")
        if phone:
            qs = qs.filter(phone__icontains=phone)
        is_active = self.request.query_params.get("is_active")
        if is_active is not None and is_active != "":
            qs = qs.filter(is_active=truthy(is_active))
        return qs

    @action(detail=True, methods=["post"])
    def ban(self, request, pk=None):
        """封禁老板账户：必须给原因，落 AccountBan 审计记录。

        老板侧**不做在途订单阻断**（理由见 ``_do_ban`` docstring），
        但会在成功响应里回传 orphaned_order_* 供客服善后。
        """
        return _do_ban(request, self.get_object(), role="boss")

    @action(detail=True, methods=["post"])
    def unban(self, request, pk=None):
        """解封老板账户：幂等，按封禁前快照回滚开关。"""
        return _do_unban(request, self.get_object())

    @action(detail=True, methods=["get"], url_path="ban-history")
    def ban_history(self, request, pk=None):
        return _ban_history(self, self.get_object())


class EscortViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminEscortSerializer
    http_method_names = ["get", "patch", "put", "post", "head", "options"]
    default_perm = "escort:view"
    required_perms = {
        "create": "escort:edit",
        "update": "escort:edit",
        "partial_update": "escort:edit",
        "verify": "escort:verify",
        "dispose": "escort:dispose",
        # 押金退还是出账动作，与奖惩分开授权：能改档案的人未必能动押金池。
        "deposit_refund": "escort:deposit_refund",
        "deposit_topups": "escort:deposit_topup",
        # 封禁权限点跨老板/陪玩共用一套，运营心智里「封人」就是一件事。
        "ban": "user:ban",
        "unban": "user:ban",
    }

    def get_paginated_response(self, data):

        response = super().get_paginated_response(data)
        response.data["data"]["coin_units_per_coin"] = config_coin_units()
        return response

    def _require_current_editor(self, request, *, message):

        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = ClubAccount.objects.filter(
                pk=request.account.pk,
                account_type=ClubAccount.AccountType.STAFF,
                business_cycle=request.account.business_cycle,
            ).first()
            if "escort:edit" not in get_account_permissions(actor):
                raise PermissionDenied(message)

    def update(self, request, *args, **kwargs):
        if not isinstance(request.data, Mapping) or not {"price_per_hour", "qualifications"}.intersection(request.data):
            return super().update(request, *args, **kwargs)
        if "avatar" in request.data:
            # First-use inserts reference the account and must precede the wallet book gate.
            self.avatar_account_id = self.get_object().account_id
            ensure_provider_dispatch_locks([self.avatar_account_id], include_capacity=False)
        with transaction.atomic():
            admit_wallet_write()
            self._require_current_editor(request, message="本店陪玩档案编辑权限已变化，请重新登录核对")
            response = super().update(request, *args, **kwargs)
            self._record_price_config(request, response.data["data"], response.status_code)
            return response

    @staticmethod
    def _record_price_config(request, profile, status_code):

        json_request = request.content_type.split(";", 1)[0] == "application/json"
        values = masked_audit_body(request.data) if json_request else {}
        values.pop("qualification_prices", None)
        values.pop("price_per_hour", None)
        values["coin_units_per_coin"] = profile.get("coin_units_per_coin", LEGACY_COIN_UNITS)
        if request.method != "POST" and "price_per_hour" in request.data:
            values["price_per_hour"] = profile["price_per_hour"]
        if "qualifications" in request.data:
            values["qualification_prices"] = [
                {"id": item["id"], "price_per_hour": item["price_per_hour"]} for item in profile["qualifications"]
            ]
        AdminAuditLog.objects.create(
            operator=request.legacy_user,
            operator_account=request.account,
            operator_name=(request.account.nickname or request.account.username)[:150],
            method=request.method,
            path=request.path[:255],
            resource="escorts",
            object_id=str(profile["id"]),
            request_body=values,
            status_code=status_code,
            ip=request.META.get("REMOTE_ADDR") or None,
        )
        request._request._business_audit_recorded = True

    @action(detail=True, methods=["get"], url_path="ban-history")
    def ban_history(self, request, pk=None):
        profile = self.get_object()
        if not profile.account_id:
            return error_from_status(400, "该陪玩尚未绑定业务账户")
        return _ban_history(self, profile.account)

    @action(detail=True, methods=["get", "post"], url_path="deposit-refund")
    def deposit_refund(self, request, pk=None):
        """押金退还：把陪玩已缴押金按金额退回其钱包（DP-1）。

        账务编排全部收敛在 ``console.deposit_refund.refund_deposit``，
        这里只做路由层的前置分支与 ``{code,data,msg}`` 信封包装。
        """
        try:
            profile = self.get_object()
        except Http404:
            return error_from_status(404, "陪玩不存在")
        if profile.account_id is None:
            return error_from_status(403, "该陪玩未绑定业务账户")

        if request.method == "GET":
            return Response({"code": 0, "data": preview_deposit_refund(profile)})
        return self._deposit_refund_with_receipt(request, profile)

    def _deposit_refund_with_receipt(self, request, profile):

        if request.data.get("coin_units_per_coin") in (COIN_HUNDREDTHS, str(COIN_HUNDREDTHS)):
            response = self._recover_precise_deposit_refund(request, profile)
        else:
            response = self._recover_legacy_deposit_refund(request, profile)
        if response.data.get("errorCode") == "FUND_ALREADY_PROCESSED":
            original = response.data["fundResult"]
            data = original.get("data") if isinstance(original, dict) else None
            try:
                verify_return_receipt(profile, request, data)
            except ValueError as exc:
                return error_response(409, "DEPOSIT_REFUND_RECEIPT_REVIEW", str(exc))
            except DatabaseError:
                return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "原押金退还暂不可核对，可按原号重试")
        return response

    @recover_fund_result("deposit_refund")
    def _recover_legacy_deposit_refund(self, request, profile):
        return self._post_deposit_refund(request, profile)

    @recover_fund_result("deposit_refund.precise")
    def _recover_precise_deposit_refund(self, request, profile):
        return self._post_deposit_refund(request, profile)

    def _post_deposit_refund(self, request, profile):

        def record_receipt(scope, data):
            fund_success(request, scope, data=data, msg="押金退还成功")

        code, msg, data = refund_deposit(
            request,
            profile_id=profile.pk,
            amount=request.data.get("amount", 0),
            reason=request.data.get("reason", ""),
            client_request_id=request.data.get("client_request_id"),
            coin_units_per_coin=request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS),
            record_receipt=record_receipt,
        )
        response = {"code": code, "msg": msg, "data": data}
        if code in (400, 403, 404, 409):
            response["errorCode"] = "DEPOSIT_REFUND_REFUSED"
        return Response(response)

    @action(detail=True, methods=["get", "post"], url_path="deposit-topups")
    def deposit_topups(self, request, pk=None):
        profile = self.get_object()
        return list_topups(request, profile) if request.method == "GET" else register_topup(request, profile.pk)

    @action(detail=True, methods=["post"])
    def ban(self, request, pk=None):
        """封禁陪玩：作用于其绑定的业务账户。"""
        profile = self.get_object()
        if profile.account_id is None:
            return error_from_status(400, "该陪玩尚未绑定业务账户，无法封禁")
        return _do_ban(request, profile.account, role="provider")

    @action(detail=True, methods=["post"])
    def unban(self, request, pk=None):
        """解封陪玩：幂等，按封禁前快照回滚开关。"""
        profile = self.get_object()
        if profile.account_id is None:
            return error_from_status(400, "该陪玩尚未绑定业务账户，无法解封")
        return _do_unban(request, profile.account)

    def get_queryset(self):
        qs = (
            EscortProfile.objects.select_related(
                "account__wallet",
                "user__wallet",
            )
            .prefetch_related("game_categories", "service_items", "qualifications__game_category")
            .order_by("-created_at")
        )
        qualification_filter = filtered_qualifications(self.request.query_params, minimum=False)
        if qualification_filter is not None:
            qs = qs.filter(qualification_filter).distinct()
        gender = self.request.query_params.get("gender")
        if gender:
            qs = qs.filter(gender=gender)
        pass_tier = self.request.query_params.get("pass_tier")
        if pass_tier == "NONE":
            qs = qs.filter(Q(pass_tier="") | Q(pass_expires_at__lte=timezone.now()) | Q(pass_expires_at__isnull=True))
        elif pass_tier:
            qs = qs.filter(pass_tier=pass_tier, pass_expires_at__gt=timezone.now())
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        verified = self.request.query_params.get("is_verified")
        if verified is not None and verified != "":
            qs = qs.filter(is_verified=truthy(verified))
        account_username = self.request.query_params.get("account_username")
        if account_username is not None:
            account_username = account_username.strip()
            if not account_username or len(account_username) > 150:
                raise rest_serializers.ValidationError("登录账号参数无效")
            qs = qs.filter(account__username=account_username)
        game_id = self.request.query_params.get("game_category")
        if game_id:
            if not game_id.isascii() or not game_id.isdigit() or len(game_id) > 18:
                raise rest_serializers.ValidationError("游戏类目参数无效")
            qs = qs.filter(game_categories__id=int(game_id)).distinct()
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(display_name__icontains=keyword)
                | Q(account__username__icontains=keyword)
                | Q(account__phone__icontains=keyword)
            )
        return qs

    def create(self, request, *args, **kwargs):
        """客服后台为陪玩开户：建 PROVIDER 账号 + 陪玩档案（钱包由信号自动创建）。"""
        denied = account_create_closure_refusal()
        if denied is not None:
            return denied
        with transaction.atomic():
            admit_wallet_write()
            self._require_current_editor(request, message="本店开户权限已变化，请重新登录核对")
            denied = account_create_closure_refusal()
            if denied is not None:
                return denied
            serializer = AdminCreateEscortSerializer(data=request.data, context={"request": request})
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            account = ClubAccount.objects.create_account(
                username=data["username"],
                password=data["password"],
                nickname=data.get("nickname", ""),
                phone=data.get("phone") or None,
                account_type=ClubAccount.AccountType.PROVIDER,
                is_openid_bound=False,
            )
            user = User.objects.create_user(
                username=data["username"],
                password=data["password"],
                nickname=data.get("nickname", ""),
                phone=data.get("phone") or None,
                role=User.Role.PROVIDER,
                is_openid_bound=False,
            )
            LegacyAccountMap.objects.create(
                legacy_user_id=user.id,
                account=account,
                legacy_role=User.Role.PROVIDER,
            )
            profile = EscortProfile.objects.create(
                user=user,
                account=account,
                display_name=data["display_name"],
                gender=data.get("gender", EscortProfile.Gender.UNKNOWN),
                city=data.get("city", ""),
                escort_no=data.get("escort_no", ""),
                level=data.get("level"),
                deposit_required=data.get("deposit_required", 0),
                deposit_mode=data.get("deposit_mode", "CASH"),
                avatar=data.get("avatar"),
                avatar_source="STAFF_UPLOAD" if data.get("avatar") else "UNKNOWN",
                intro_video=data.get("intro_video"),
                cheat_proof=data.get("cheat_proof"),
            )
            game_categories = data.get("game_categories")
            if game_categories:
                profile.game_categories.set(game_categories)
            service_items = data.get("service_items")
            if service_items:
                profile.service_items.set(service_items)
            if "qualifications" in data:
                save_qualifications(profile, data["qualifications"])
            # 头像同步回填到 CustomUser.avatar_url，供 C 端订单/评价展示
            if profile.avatar:
                avatar_url = build_media_url(request, profile.avatar)
                account.avatar_url = avatar_url
                account.save(update_fields=["avatar_url"])
                user.avatar_url = avatar_url
                user.save(update_fields=["avatar_url"])
            Wallet.objects.filter(user=user).update(account=account)
            display_name_result = getattr(serializer, "_compliance_results", {}).get("PROVIDER_DISPLAY_NAME")
            if display_name_result is not None:
                record_content_receipt(
                    "escort_profile",
                    profile.pk,
                    "PROVIDER_DISPLAY_NAME",
                    display_name_result,
                    actor_account=request.account,
                )
            result = AdminEscortSerializer(profile, context=serializer.context).data
            if "qualifications" in data:
                self._record_price_config(request, result, 201)
            return Response({"code": 0, "data": result}, status=201)

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        profile = self.get_object()
        profile.is_verified = truthy(request.data.get("is_verified", True))
        profile.save(update_fields=["is_verified"])
        return Response({"code": 0, "data": self.get_serializer(profile).data})

    @action(detail=True, methods=["get", "post"])
    def dispose(self, request, pk=None):
        if request.method == "GET":
            return self._dispose_quote(request)
        profile = self.get_object()
        result = self._post_dispose(request, profile)
        precise = request.data.get("coin_units_per_coin") in (COIN_HUNDREDTHS, str(COIN_HUNDREDTHS))
        if (settings.WALLET_BOOK_WRITE_GATE_ENABLED or precise) and result.data.get(
            "errorCode"
        ) == "FUND_ALREADY_PROCESSED":
            try:
                verify_dispose_receipt(request, profile, result.data.get("fundResult"))
            except ValueError as exc:
                return error_response(409, "DISPOSE_RECEIPT_REVIEW", str(exc))
            except (DatabaseError, InterfaceError):
                return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "原奖罚回执暂不可核对，可按原号重试")
        return result

    @wallet_book_read
    def _dispose_quote(self, request):

        profile = self.get_object()
        try:
            wallet = get_wallet(
                user_id=profile.user_id, account_id=profile.account_id, create=False, bind_missing=False
            )
        except WalletAddressingError:
            return error_from_status(409, "陪玩钱包归属待核对")
        units = (
            wallet.coin_units_per_coin
            if wallet
            else (new_wallet_coin_units() if settings.WALLET_BOOK_WRITE_GATE_ENABLED else LEGACY_COIN_UNITS)
        )
        return Response({"code": 0, "data": {"profile_id": profile.pk, "coin_units_per_coin": units}})

    @recover_fund_result("admin.dispose")
    def _post_dispose(self, request, profile):

        dispose_type = request.data.get("dispose_type")
        dispose_type = dispose_type.strip().upper() if isinstance(dispose_type, str) else ""
        if dispose_type not in DisposeRecord.DisposeType.values:
            return error_response(400, "DISPOSE_REFUSED", "请选择奖励或罚款")
        try:
            units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
            raw = request.data.get("amount")
            if (
                units == COIN_HUNDREDTHS
                and type(raw) is not int
                and not (isinstance(raw, str) and raw.isascii() and raw.isdigit())
            ):
                raise ValueError("百分位金额须为整数")
            amount = rest_serializers.IntegerField(min_value=1, max_value=coin_amount_limit(units)).run_validation(raw)
        except (rest_serializers.ValidationError, ValueError):
            return error_response(400, "DISPOSE_REFUSED", f"请输入合法的{current_currency_name()}金额")
        reason = request.data.get("reason", "")
        if not isinstance(reason, str) or len(reason.strip()) > 255:
            return error_response(400, "DISPOSE_REFUSED", "原因须为255字以内的文本")
        reason = reason.strip()

        is_reward = dispose_type == DisposeRecord.DisposeType.REWARD
        signed = amount if is_reward else -amount
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        original_cycle = profile.account.business_cycle if book_enabled and profile.account_id else None

        lifecycle_provider = None
        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            lifecycle_provider = ClubAccount.objects.filter(
                pk=profile.account_id, account_type=ClubAccount.AccountType.PROVIDER
            ).first()
            if not lifecycle_provider:
                return error_from_status(409, "陪玩账号归属待核对")
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return error_from_status(503, "陪玩账号状态暂不可核验，请联系客服")

        with transaction.atomic():
            admit_wallet_write()
            if lifecycle_provider is not None:
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请联系客服")
                if not ClubAccount.objects.filter(
                    pk=lifecycle_provider.pk,
                    account_type=ClubAccount.AccountType.PROVIDER,
                    license_membership_active=True,
                    business_cycle=lifecycle_provider.business_cycle,
                ).exists():
                    return error_from_status(409, "陪玩账号周期已变化，请重新核对")
            locked_profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            if (locked_profile.account_id, locked_profile.user_id) != (profile.account_id, profile.user_id):
                return error_from_status(409, "陪玩档案归属已变化，请重新核对")
            if book_enabled:
                require_dispose_operator(request)
                current_provider = ClubAccount.objects.filter(
                    pk=locked_profile.account_id,
                    account_type=ClubAccount.AccountType.PROVIDER,
                    business_cycle=original_cycle,
                    license_membership_active=True,
                ).exists()
                if not current_provider:
                    return error_response(409, "DISPOSE_REFUSED", "原陪玩账号周期待核对")
            replayed, duplicate_reason = peek_fund_write(
                account=request.account, request_id=request.data.get("client_request_id")
            )
            if replayed:
                return error_from_status(409, duplicate_reason)
            wallet = get_wallet(
                user_id=locked_profile.user_id,
                account_id=locked_profile.account_id,
                for_update=True,
                create=not book_enabled,
                bind_missing=not book_enabled,
            )
            if book_enabled:
                if wallet and not wallet.is_active:
                    return error_response(409, "DISPOSE_REFUSED", "陪玩钱包归属或状态待核对")
                if wallet is None or not wallet.account_id or not wallet.user_id:
                    current_units = wallet.coin_units_per_coin if wallet else new_wallet_coin_units()
                    if current_units != units:
                        return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
                    if not LegacyAccountMap.objects.filter(
                        account_id=locked_profile.account_id, legacy_user_id=locked_profile.user_id
                    ).exists():
                        return error_response(409, "DISPOSE_REFUSED", "陪玩钱包归属待核对")
                    wallet = get_wallet(
                        user_id=locked_profile.user_id, account_id=locked_profile.account_id, for_update=True
                    )
                require_dispose_operator(request)
            if wallet.coin_units_per_coin != units:
                transaction.set_rollback(True)
                return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
            if wallet.balance + signed < 0:
                transaction.set_rollback(True)
                return error_response(400, "DISPOSE_REFUSED", "罚款后余额不能为负")
            if wallet.balance + signed > coin_amount_limit(units):
                transaction.set_rollback(True)
                return error_response(400, "DISPOSE_REFUSED", "奖励后余额超过系统范围")
            total_field = "total_reward" if is_reward else "total_penalty"
            tail_field = f"{total_field}_tail_hundredths"
            total = convert_coin_units(getattr(locked_profile, total_field), LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            total += getattr(locked_profile, tail_field) + convert_coin_units(amount, units, COIN_HUNDREDTHS)
            if total > coin_amount_limit(COIN_HUNDREDTHS):
                transaction.set_rollback(True)
                return error_response(400, "DISPOSE_REFUSED", "奖罚累计超过系统范围")
            allowed, duplicate_reason = claim_fund_write(
                account=request.account,
                request_id=request.data.get("client_request_id"),
                scope="admin.dispose",
                fingerprint=f"{profile.pk}:{dispose_type}:{amount}:{reason}",
            )
            if not allowed:
                transaction.set_rollback(True)
                return error_from_status(409, duplicate_reason)
            balance_before = wallet.balance
            wallet.balance += signed
            wallet.save(update_fields=["balance"])

            tx = Transaction.objects.create(
                wallet=wallet,
                amount=signed,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.REWARD if is_reward else Transaction.TxType.PENALTY,
                balance_before=balance_before,
                balance_after=wallet.balance,
                remark=reason or ("奖励" if is_reward else "罚款"),
                operator=request.legacy_user,
                operator_account=request.account,
            )

            whole, tail = divmod(total, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
            setattr(locked_profile, total_field, whole)
            setattr(locked_profile, tail_field, tail)
            locked_profile.save(update_fields=[total_field, tail_field])

            record = DisposeRecord.objects.create(
                user_id=profile.user_id,
                account_id=wallet.account_id,
                dispose_type=dispose_type,
                amount=amount,
                coin_units_per_coin=units,
                reason=reason,
                operator=request.legacy_user,
                operator_account=request.account,
                transaction=tx,
            )
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            return fund_success(
                request,
                "admin.dispose",
                data={
                    "record": AdminDisposeRecordSerializer(record).data,
                    "balance_after": wallet.balance,
                    **({"coin_units_per_coin": units, "profile_id": profile.pk} if units != LEGACY_COIN_UNITS else {}),
                },
                msg="奖罚已记账",
            )


class EvaluationViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """评价管理：作废时保留评价和已关联售后。"""

    serializer_class = AdminEvaluationSerializer
    default_perm = "evaluation:view"
    required_perms = {
        "reply": "evaluation:reply",
        "destroy": "evaluation:delete",
    }

    def get_queryset(self):
        qs = (
            Evaluation.objects.select_related("customer", "customer_account", "provider", "provider_account", "order")
            .prefetch_related("order__providers")
            .order_by("-created_at")
        )

        def account_match(role, field, value):
            return Q(**{f"{role}_account__{field}__icontains": value}) | (
                Q(**{f"{role}_account__isnull": True}) & Q(**{f"{role}__{field}__icontains": value})
            )

        score = self.request.query_params.get("score")
        if score:
            qs = qs.filter(score=score)
        low_rating = self.request.query_params.get("low_rating")
        if low_rating is not None:
            if parse_flag(low_rating) is not True:
                raise rest_serializers.ValidationError({"low_rating": "仅支持筛选低星评价"})
            qs = qs.filter(voided_at__isnull=True).filter(
                Q(score__lte=2) | Q(skill_score__lte=2) | Q(attitude_score__lte=2) | Q(communication_score__lte=2)
            )
        aftersale_state = self.request.query_params.get("low_rating_aftersale_state")
        if aftersale_state is not None:
            if aftersale_state not in ("OPENED", "ATTACHED", "CLOSED", "EXPIRED", "INELIGIBLE"):
                raise rest_serializers.ValidationError({"low_rating_aftersale_state": "低星售后状态无效"})
            qs = qs.filter(low_rating_aftersale_state=aftersale_state)
        only_unreplied = self.request.query_params.get("only_unreplied")
        if truthy(only_unreplied):
            qs = qs.filter(reply_content="", voided_at__isnull=True)
        if self.request.query_params.get("exclude_direct_test") == "1":
            qs = qs.filter(order__direct_payment__isnull=True)
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(order__order_no__icontains=keyword)
                | account_match("customer", "username", keyword)
                | account_match("customer", "nickname", keyword)
                | account_match("provider", "username", keyword)
                | account_match("provider", "nickname", keyword)
                | Q(
                    Exists(
                        OrderProvider.objects.filter(
                            order_id=OuterRef("order_id"),
                            provider_id=OuterRef("provider_id"),
                            released_at__isnull=True,
                            provider_name_snapshot__icontains=keyword,
                        )
                    )
                )
                | Q(order__provider_id=F("provider_id"), order__provider_name_snapshot__icontains=keyword)
            )
        order_no = self.request.query_params.get("order_no")
        if order_no:
            qs = qs.filter(order__order_no__icontains=order_no)
        customer_username = self.request.query_params.get("customer_username")
        if customer_username:
            qs = qs.filter(account_match("customer", "username", customer_username))
        customer_nickname = self.request.query_params.get("customer_nickname")
        if customer_nickname:
            qs = qs.filter(account_match("customer", "nickname", customer_nickname))
        provider_username = self.request.query_params.get("provider_username")
        if provider_username:
            qs = qs.filter(account_match("provider", "username", provider_username))
        provider_nickname = self.request.query_params.get("provider_nickname")
        if provider_nickname:
            qs = qs.filter(account_match("provider", "nickname", provider_nickname))
        return qs

    @action(detail=True, methods=["post"])
    def reply(self, request, pk=None):
        content = request.data.get("reply_content", "")
        if not isinstance(content, str) or len(content.strip()) > 1000:
            return error_from_status(400, "回复内容须为1000字以内的文本")
        content = content.strip()
        if not content:
            return error_from_status(400, "回复内容不能为空")
        evaluation = self.get_object()
        version = request.data.get("reply_version")
        if not valid_reply_version(version):
            return error_from_status(400, "请刷新评价后再回复")
        with transaction.atomic():
            reply_order = Order.objects.select_for_update().get(pk=evaluation.order_id)
            if not write_reply_if_current(evaluation, content, version, "STAFF"):
                return error_response(409, "EVALUATION_REPLY_CONFLICT", "回复已变化，请读取最新内容后核对")
            reply_preview = reply_notice_preview(evaluation)
            if reply_notice_enabled():
                record_reply_notice(evaluation, reply_order, staff=True, boss_preview=reply_preview)
            else:
                schedule_reply_notice(evaluation, reply_order, staff=True, boss_preview=reply_preview)
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=evaluation.order_id)))
            transaction.on_commit(notify_evaluation_update)
        return Response(
            {
                "code": 0,
                "data": self.get_serializer(evaluation).data,
                "msg": "已回复",
            }
        )

    def destroy(self, request, *args, **kwargs):
        version = request.data.get("reply_version")
        if not valid_reply_version(version):
            return error_from_status(400, "请刷新评价后再作废")
        reason = request.data.get("void_reason")
        if not isinstance(reason, str) or not 2 <= len(reason.strip()) <= 1000:
            return error_from_status(400, "请填写 2 至 1000 字作废原因")
        with transaction.atomic():
            evaluation = get_object_or_404(Evaluation.objects.select_for_update(), pk=kwargs["pk"])
            if evaluation.reply_version != version or evaluation.voided_at is not None:
                return error_response(409, "EVALUATION_REPLY_CONFLICT", "回复已变化，请读取最新评价后核对")
            evaluation.voided_at = timezone.now()
            evaluation.void_reason = reason.strip()
            evaluation.voided_by = request.account
            evaluation.reply_version += 1
            evaluation.save(update_fields=["voided_at", "void_reason", "voided_by", "reply_version", "updated_at"])
            refresh_escort_rating(evaluation.provider_id, provider_account_id=evaluation.provider_account_id)
            order_id = evaluation.order_id
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=order_id)))
            transaction.on_commit(notify_evaluation_update)
        return Response({"code": 0, "data": self.get_serializer(evaluation).data, "msg": "已作废"})


class RoleViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminRoleSerializer
    default_perm = "role:view"
    required_perms = {
        "create": "role:edit",
        "update": "role:edit",
        "partial_update": "role:edit",
        "destroy": "role:delete",
    }

    def get_queryset(self):
        return AdminRole.objects.all()

    def perform_destroy(self, instance):
        if instance.code == "super_admin":
            raise ValidationError("内置超级管理员角色不可删除")
        if instance.members.exists():
            raise ValidationError("该角色下仍有管理员，无法删除")
        instance.delete()


class PermissionTreeView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        return Response({"code": 0, "data": PERMISSION_GROUPS})


class AdminMembershipViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminMembershipSerializer
    default_perm = "admin:view"
    required_perms = {
        "create": "admin:edit",
        "update": "admin:edit",
        "partial_update": "admin:edit",
        "destroy": "admin:edit",
    }

    def get_queryset(self):
        qs = AdminMembership.objects.select_related("account", "user").prefetch_related("roles")
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__phone__icontains=keyword)
            )
        return qs

    def today_dispatch_metrics(self):
        if not hasattr(self, "_today_dispatch_metrics"):
            self._today_dispatch_metrics = today_dispatch_totals(as_of=timezone.now())
        return self._today_dispatch_metrics

    def create(self, request, *args, **kwargs):
        denied = account_create_closure_refusal()
        if denied is not None:
            return denied
        serializer = AdminCreateMembershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            admit_wallet_write()
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                actor = ClubAccount.objects.filter(
                    pk=request.account.pk,
                    account_type=ClubAccount.AccountType.STAFF,
                    business_cycle=request.account.business_cycle,
                ).first()
                if self.required_perms["create"] not in get_account_permissions(actor):
                    raise PermissionDenied("本店开户权限已变化，请重新登录核对")
            denied = account_create_closure_refusal()
            if denied is not None:
                return denied
            account = ClubAccount.objects.create_account(
                username=data["username"],
                password=data["password"],
                nickname=data.get("nickname", ""),
                phone=data.get("phone") or None,
                account_type=ClubAccount.AccountType.STAFF,
            )
            user = User.objects.create_user(
                username=data["username"],
                password=None,
                nickname=data.get("nickname", ""),
                phone=data.get("phone") or None,
                role=User.Role.ADMIN,
                is_staff=False,
            )
            LegacyAccountMap.objects.create(
                legacy_user_id=user.id,
                account=account,
                legacy_role=User.Role.ADMIN,
            )
            if get_wallet(account=account, user=user, for_update=True, create=False) is None:
                raise WalletAddressingError("原客服钱包初始化待核对")
            membership = AdminMembership.objects.create(
                user=user,
                account=account,
                remark=data.get("remark", ""),
            )
            membership.roles.set(data["roles"])
        membership = self.get_queryset().get(pk=membership.pk)
        return Response(
            {"code": 0, "data": AdminMembershipSerializer(membership).data},
            status=201,
        )

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        account = instance.account
        user = instance.user
        serializer = AdminUpdateMembershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            account_fields = []
            user_fields = []
            if "nickname" in data:
                nickname = (data.get("nickname") or "").strip()[:50]
                account.nickname = nickname
                account_fields.append("nickname")
                user.nickname = nickname
                user_fields.append("nickname")
            if "phone" in data:
                phone = (data.get("phone") or "").strip()[:20] or None
                if phone != account.phone:
                    account.is_phone_verified = False
                    user.is_phone_verified = False
                    account_fields.append("is_phone_verified")
                    user_fields.append("is_phone_verified")
                account.phone = phone
                account_fields.append("phone")
                user.phone = phone
                user_fields.append("phone")
            if account_fields:
                account.save(update_fields=account_fields)
            if user_fields:
                user.save(update_fields=user_fields)

            membership_fields = []
            if "remark" in data:
                instance.remark = (data.get("remark") or "").strip()[:255]
                membership_fields.append("remark")
            is_super_admin = instance.roles.filter(code="super_admin").exists() or bool(user and user.is_superuser)
            # 业务超管的角色与启用状态受保护，不依赖 Django 超级用户字段。
            if not is_super_admin:
                if "roles" in data:
                    instance.roles.set(data["roles"])
                if "is_active" in data:
                    instance.is_active = truthy(data.get("is_active"))
                    membership_fields.append("is_active")
            if membership_fields:
                instance.save(update_fields=membership_fields)

        instance = self.get_queryset().get(pk=instance.pk)
        return Response({"code": 0, "data": AdminMembershipSerializer(instance).data})

    def perform_destroy(self, instance):
        if instance.roles.filter(code="super_admin").exists() or bool(instance.user and instance.user.is_superuser):
            raise ValidationError("超级管理员不可删除")
        instance.delete()


class AuditLogViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminAuditLogSerializer
    default_perm = "audit:view"

    def get_queryset(self):
        qs = restrict_audit_logs(AdminAuditLog.objects.select_related("operator").exclude(resource="order-export"))
        operator = self.request.query_params.get("operator")
        if operator:
            qs = qs.filter(operator_id=operator)
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(operator_name__icontains=keyword) | Q(path__icontains=keyword) | Q(resource__icontains=keyword)
            )
        method = self.request.query_params.get("method")
        if method:
            qs = qs.filter(method=method.upper())
        start_date = self.request.query_params.get("start_date")
        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)
        end_date = self.request.query_params.get("end_date")
        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)
        return qs
