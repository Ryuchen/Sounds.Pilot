from datetime import timedelta
from collections.abc import Mapping
from contextlib import ExitStack, nullcontext
from functools import partial

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from stores.db import transaction
from stores.context import current_currency_name
from django.db.models import Avg, Count, Prefetch, Q, prefetch_related_objects
from django.utils import timezone
from rest_framework import serializers as rest_serializers
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.views import APIView

from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.permissions import IsClubAccountAuthenticated, resolve_club_account
from console.permissions import HasConsolePerm, get_account_permissions
from users.models import EscortProfile
from wallet.book_snapshot import wallet_book_read
from wallet.models import IdempotencyKey, ProviderReport, Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.receipts import fingerprint_for, fund_success, recover_fund_result
from wallet.services import (
    WalletAddressingError,
    claim_fund_write,
    get_wallet,
    peek_fund_write,
)
from common.logging_utils import log_money_event, new_trace_id
from common.media import build_media_url

from common.api_envelope import TransactionResponseMixin, error_response, error_from_status
from .traffic import OrderTrafficThrottle
from .capacity import current_capacity_limit
from .h5_order_admission import h5_order_entitlement_response, require_h5_order_entitlement

from .models import (
    Evaluation,
    GameCategory,
    KookDispatchRecord,
    Order,
    OrderProvider,
    OrderStatusLog,
    ServiceFavorite,
    ServiceItem,
    OrderApplication,
)
from .catalog import visible_service_q
from .kook_dispatch import enqueue_kook_dispatch
from .dispatching import enqueue_wecom_dispatch
from .notifier import notify_order_update, notify_evaluation_update
from .ratings import refresh_escort_rating
from .services import (
    count_capacity_orders,
    ensure_provider_dispatch_locks,
    lock_provider_dispatch,
    mark_escort_busy,
    pending_timeout_deadline,
    push_message_safe as _push_message_safe,
    refund_to_customer as _refund_to_customer,
    schedule_auto_cancel as _schedule_auto_cancel,
    complete_fulfillment,
    sync_single_provider_share,
)
from .settlement import SettlementError, assert_order_conserved, compute_split
from .payment_calculation import historical_referral
from .wallet_split import capture_wallet_split
from .amount_contract import order_amount_units
from .serializers import (
    CreateEvaluationSerializer,
    CreateOrderSerializer,
    EvaluationSerializer,
    OrderSerializer,
    ServiceItemDetailSerializer,
    ServiceItemSerializer,
)
from .state_machine import IllegalTransitionError, log_only, transition
from .order_operation_receipts import fulfillment_receipt, grab_receipt
from .purchase_benefits import account_service_q

from .account_fields import lock_and_validate
from .amount_contract import DISCOUNT_AMOUNTS
from .amount_contract import project_discount_option
from .applications import ApplicationError
from .applications import ApplyOrderView
from .applications import _enter_assignment_scope
from .applications import selected_audition_applications_data
from .commission import resolve
from .commission import snapshot
from .customer_ranking import customer_totals
from .customer_wallet_cancellation import CancellationReceiptConflict
from .customer_wallet_cancellation import REFUND_REASON
from .customer_wallet_cancellation import SCOPE
from .customer_wallet_cancellation import current_owner
from .customer_wallet_cancellation import record_sources
from .customer_wallet_cancellation import recover_cancellation
from .customer_wallet_cancellation import request_key
from .customer_wallet_cancellation import supports_receipt
from .customer_wallet_cancellation import verify_paid_cancellation
from .customer_wallet_cancellation import wallet_credit
from .delta_personal_commission import lock_and_verify_pending_snapshot
from .delta_personal_commission import lock_providers
from .delta_personal_commission import mixed_funding_unavailable
from .delta_personal_commission import points_funding_available
from .delta_personal_commission import verify_formal_points_checkout
from .direct_gift_refund import COMPAT_REASON_PREFIX
from .direct_payment import DirectPaymentCancellationUnconfirmed
from .direct_payment import require_cancel_channel_confirmation
from .direct_payment_models import DirectPaymentIntent
from .discount_recommendation import service_discount_options
from .discount_selection import lock_selected_discount
from .discount_selection import signed_option
from .early_completion_hours import apply_locked
from .early_completion_hours import detail_summary
from .evaluation_aftersale import register_low_rating
from .evaluation_replies import reply_notice_preview
from .evaluation_replies import valid_reply_version
from .evaluation_replies import write_reply_if_current
from .evaluation_targets import evaluation_targets
from .financial_lock import lock_order_money
from .fixed_wallet_commission import entitlement as fixed_entitlement
from .fixed_wallet_commission import lock_rule
from .game_commission import lock_and_verify_payment_snapshot
from .gift_basket import LineRequest
from .gift_basket import send_basket
from .gift_lifecycle import lock_and_check
from .gift_lifecycle import participants
from .gifts import GIFT_COMMISSION_RATE
from .gifts import GIFT_COMMISSION_THRESHOLD
from .gifts import MAX_GIFT_QUANTITY
from .gifts import MAX_LEDGER_AMOUNT
from .gifts import gift_available
from .gifts import gift_commission_rate
from .gifts import gift_context
from .gifts import naming_title
from .gifts import positive_id
from .gifts import recipient_data
from .grab_clock_contract import production_enabled
from .grab_customer_review import replay_cancellation
from .grab_customer_review import request_cancellation
from .grab_opening_intent import capture_isolated_payment
from .grab_original_facts import original_amount_facts
from .grab_pool_snapshot import initialize_entry
from .grab_pool_visibility import order_visibility_time
from .grab_single_flow import applies
from .grab_single_flow import cancel
from .grab_single_flow import enabled as single_grab_enabled
from .grab_single_flow import enabled as single_window_enabled
from .grab_single_flow import submit
from .grab_team_flow import applies as team_applies
from .grab_team_flow import cancel as team_cancel
from .grab_team_flow import enabled as team_grab_enabled
from .grab_team_flow import enabled as team_window_enabled
from .main_order_waiver import verified_waiver_order_ids
from .models import OrderGrabPoolOpeningIntent
from .models import OrderGrabPoolSnapshot
from .models import OrderGrabReviewCancellation
from .models import OrderOriginalShareTransfer
from .models import OrderPlatformSubsidy
from .original_attribution import completion_evidence
from .original_attribution import payment_created
from .ownership import owns_order_party
from .paid_service_scope import acceptance_error
from .paid_service_scope import capture as capture_paid_scope
from .paid_service_scope import enabled as paid_scope_enabled
from .paid_service_scope import record as record_paid_scope
from .paid_service_scope import verify as verify_paid_scope
from .participation_entry import pending_transfer_segments
from .platform_service_fee_cancellation import record_full_cancellation
from .points_business_access import checkout
from .points_business_access import checkout_shape_allowed
from .points_business_access import permits
from .points_business_access import permits as points_permits
from .points_business_access import service_order
from .points_checkout_test import assignment_enabled as points_assignment_enabled
from .points_checkout_test import quote_for_checkout
from .points_checkout_test import require_isolated_checkout
from .points_checkout_test import verify_checkout_quote
from .points_funding_plan import PointsFundingPlanError
from .points_redemption_preview import preview_service_points
from .points_report_test import verified_report_snapshot
from .points_service_payment import native_provider_entitlement
from .points_service_payment import needs_integrated_processing
from .points_service_payment import record_locked
from .points_service_payment import record_native_split
from .points_service_payment import uses_native_payment
from .points_service_timeout import refund_customer_cancel_locked
from .points_transfer_funding import plan_points_transfer
from .pool_visibility import visible_provider_pool
from .pool_visibility import with_pool_display_evidence
from .pool_visibility import with_provider_list_evidence
from .precise_discount import verify_commission
from .precise_discount_funding import supported_at_checkout
from .precise_round_completion import apply_locked as apply_rounds
from .precise_settlement import capture_selected_service
from .pricing import PricingError
from .provider_ranking import counts as provider_counts
from .purchase_benefits import is_experience
from .purchase_benefits import lock_purchase
from .purchase_benefits import record_paid_benefits
from .purchase_benefits import vip_safe_box_subsidy_basis
from .referral_cycle import capture
from .referral_cycle import lock
from .referral_cycle import record
from .referral_cycle import validate
from .refunds import RefundError
from .refunds import apply_admin_refund
from .refunds import negotiated_aftersale_blocks_completion
from .rooms import message_role
from .segment_financial_capture import enforcement_enabled
from .segment_financial_capture import register_subsidy
from .segment_financial_capture import subsidy_capture_enabled
from .segment_reports import enter_points_report_scope
from .segment_settlement_plan import build_segment_settlement_plan
from .settlement import ProviderShare
from .settlement import aggregate_order_split
from .settlement import build_provider_shares
from .staff_grab_funding import VERSION_KEY
from .staff_grab_funding import marked
from .subsidy_wallet import record_native_subsidy_entitlement
from .team_fulfillment import submit_team_evidence
from .team_rules import required_team_size
from .timeout import current_timeout_config
from .work_stints import personal_completion
from club_accounts.provider_lifecycle import ProviderLifecycleError
from club_accounts.provider_lifecycle import lock_active_provider_operations
from club_accounts.provider_lifecycle import lock_provider_operation
from console.payroll_event_barrier import lock_payment_refund_events
from coupons.benefits import applies_to
from coupons.pricing_terms import persist_checkout_coupon
from dataclasses import asdict
from dataclasses import replace
from django.db import DatabaseError
from engagement.funding_wallet import allocate_locked_order_funding
from engagement.funding_wallet import funding_quote
from engagement.funding_wallet import snapshot_service_funding_terms
from engagement.models import ClubOperationConfig
from engagement.models import ProviderFeedGift
from engagement.provider_feed_favorites import _lock_visible_publication
from engagement.selected_funding_precision import provider_entitlement
from engagement.service_funding_route import use_order_funding_allocation
from engagement.services import allocate_order_points
from engagement.services import award_gift_benefits
from engagement.services import award_order_points
from engagement.services import broadcast
from engagement.services import config as operation_config
from engagement.services import confirm_gift_vip_consumption
from engagement.services import grant_gift_naming
from engagement.services import wallet_funding_parts
from identifiers.services import entity_ids_for_code
from orders.purchase_benefits import usable_coupons
from site_messages.aftersale_open_notice import enabled as low_rating_notice_enabled
from site_messages.evaluation_notice import record as record_evaluation_notice
from site_messages.evaluation_notice import schedule as schedule_evaluation_notice
from site_messages.evaluation_reply_notice import enabled as reply_notice_enabled
from site_messages.evaluation_reply_notice import record as record_reply_notice
from site_messages.evaluation_reply_notice import schedule_immediate as schedule_reply_notice
from site_messages.gift_receipt_notice import enabled as gift_notice_enabled
from site_messages.gift_receipt_notice import record as record_gift_notice
from site_messages.low_rating_notice import record as record_low_rating_notice
from site_messages.order_assignment_notice import enabled as assignment_notice_enabled
from site_messages.order_assignment_notice import record_all
from site_messages.order_assignment_notice import schedule_immediate
from site_messages.order_customer_cancel_notice import prepare
from stores.certificate_admission import enabled as certificate_enforcement_enabled
from stores.closure import closure_refusal_response
from stores.context import current_store
from stores.context import store_context
from stores.display import provider_display_name
from stores.license_benefits import check_license_benefits
from stores.license_benefits import check_new_benefits
from support.assignment import selected_card
from types import SimpleNamespace
from users.qualifications import GRADES
from users.qualifications import KINDS
from users.qualifications import PLATFORMS
from users.qualifications import SECURITY
from wallet.book_snapshot import read_addressed_wallet
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookWritePaused
from wallet.book_write_gate import admit_wallet_write
from wallet.deposit_amounts import precise_cash_deposit_ready
from wallet.income import hold_gift_income
from wallet.models import RefundDepositDeficit
from wallet.models import Wallet
from wallet.notifier import notify_wallet_update
from wallet.refund_deposit import enabled as deficit_enabled
from wallet.refund_deposit import protection_enabled as deficit_protected
from wallet.refund_recovery_order import enabled as recovery_grab_enabled
from wallet.refund_recovery_order import reserve
from wallet.refund_recovery_order import reserve_many
from wallet.report_lifecycle import report_order_cycle_matches
from wallet.services import DERIVED_KEY_PREFIX
from wallet.services import MAX_REQUEST_ID_LENGTH
from wallet.settlement_clocks import ClockConflict
from wallet.settlement_clocks import ClockUnavailable
from wallet.settlement_clocks import require_clock
from wallet.store_card_bank import lock_store_card_directory
from wallet.store_card_payment import StoreCardOrderConflict
from wallet.store_card_payment import debit_locked_order_card
from wallet.store_card_payment import lock_card_for_order
from wallet.store_card_payment import seal_discounted_order_price
from wallet.store_card_payment import verified_original_card_payment
from wallet.store_card_payment import verify_card_order_replay
import logging

User = get_user_model()

# 商品详情页评价列表最多展示条数
MAX_SERVICE_EVALUATIONS = 20

# 订单列表 ?status= 的对外取值 -> 内部状态。
#
# 对外一律小写下划线，与内部枚举解耦：内部把「服务中」叫 IN_SERVICE，
# 对外历史上叫 in_progress，这层映射就是为了不让内部改名波及客户端。
# 未收录的取值一律 400（见 OrderListView），不再静默放行。
ORDER_STATUS_FILTER_MAP = {
    "pending": Order.Status.PENDING,
    "grabbed": Order.Status.GRABBED,
    "in_progress": Order.Status.IN_SERVICE,
    "completed": Order.Status.COMPLETED,
    "cancelled": Order.Status.CANCELLED,
}


def _account_for_legacy_user(user):
    if user is None:
        return None
    mapping = (
        LegacyAccountMap.objects.select_related("account")
        .filter(
            legacy_user_id=user.id,
        )
        .first()
    )
    return mapping.account if mapping else None


class ServiceListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        account = resolve_club_account(request)
        services = ServiceItem.objects.filter(visible_service_q(), account_service_q(account)).select_related(
            "gameplay", "game_category", "service_category", "required_level"
        )
        for key in ("gameplay", "platform", "security_level"):
            value = request.query_params.get(key)
            if value:
                if key == "gameplay" and not value.isdigit():
                    return error_from_status(400, "玩法参数无效")
                services = services.filter(**{key: value})
        category = request.query_params.get("category", "").upper()
        if category == "GIFT":
            services = services.filter(
                service_category__is_active=True,
                service_category__is_gift=True,
            )
        game_category = request.query_params.get("game_category")
        if game_category:
            services = services.filter(game_category_id=game_category)
        service_category = request.query_params.get("service_category")
        if service_category:
            services = services.filter(service_category_id=service_category)
        services = services.order_by("sort_order", "id")
        coupon_id = request.query_params.get("coupon_id")
        if coupon_id:
            if account is None:
                return error_from_status(401, "登录后可查看优惠券适用套餐")
            if not coupon_id.isascii() or not coupon_id.isdigit() or len(coupon_id) > 18:
                return error_from_status(400, "优惠券参数无效")
            coupon = usable_coupons(account).filter(pk=int(coupon_id)).first()
            if not coupon:
                return error_from_status(400, "优惠券已不可用，请返回我的券重新查看")
            services = [service for service in services if applies_to(coupon.coupon, service)]
        serializer = ServiceItemSerializer(services, many=True, context={"catalog_coin_units": order_amount_units()})
        return Response({"code": 0, "data": serializer.data})


class GameCategoryListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        categories = GameCategory.objects.filter(is_active=True).order_by("sort_order", "id")
        return Response(
            {
                "code": 0,
                "data": [
                    {
                        "id": item.id,
                        "name": item.name,
                        "remark": item.remark,
                        "icon_url": build_media_url(request, item.icon),
                    }
                    for item in categories
                ],
            }
        )


class ServiceDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, service_id):
        account = resolve_club_account(request)
        try:
            service = ServiceItem.objects.filter(visible_service_q(), account_service_q(account)).get(id=service_id)
        except ServiceItem.DoesNotExist:
            return error_from_status(404, "服务不存在")
        coupon_id = request.query_params.get("coupon_id")
        coupon = None
        if coupon_id:
            if account is None:
                return error_from_status(401, "登录后可查看优惠券适用套餐")
            if not coupon_id.isascii() or not coupon_id.isdigit() or len(coupon_id) > 18:
                return error_from_status(400, "优惠券参数无效")
            coupon = usable_coupons(account).filter(pk=int(coupon_id)).first()
            if not coupon or not applies_to(coupon.coupon, service):
                return error_from_status(400, "优惠券已不可用或不适用于此套餐，请返回重新选择")
        return Response(
            {
                "code": 0,
                "data": ServiceItemDetailSerializer(
                    service,
                    context={
                        "request": request,
                        "selected_coupon": coupon,
                        "catalog_coin_units": order_amount_units(),
                    },
                ).data,
            }
        )


class FavoriteListView(APIView):
    """我的收藏：返回当前老板收藏的服务列表。"""

    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        favorites = ServiceFavorite.objects.filter(
            account=request.account,
        ).select_related(
            "service",
            "service__gameplay",
            "service__game_category",
            "service__service_category",
            "service__required_level",
        )
        available_ids = set(
            ServiceItem.objects.filter(
                visible_service_q(),
                account_service_q(request.account),
                favorited_by__account=request.account,
            ).values_list("id", flat=True)
        )
        data = []
        context = {"catalog_coin_units": order_amount_units()}
        for fav in favorites:
            if fav.service_id in available_ids:
                item = dict(ServiceItemSerializer(fav.service, context=context).data, available=True)
            else:
                item = {
                    "id": fav.service_id,
                    "name": fav.service.name,
                    "description": "",
                    "price": None,
                    "available": False,
                }
            data.append(item)
        return Response({"code": 0, "data": data})


class FavoriteRemoveView(APIView):
    """Remove an existing favorite, including one no longer available."""

    permission_classes = [IsClubAccountAuthenticated]

    def delete(self, request, service_id):
        ServiceFavorite.objects.filter(account=request.account, service_id=service_id).delete()
        return Response({"code": 0, "msg": "已取消收藏", "data": {"favorited": False}})


class FavoriteToggleView(APIView):
    """收藏 / 取消收藏：幂等切换，返回当前是否已收藏。"""

    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        service_id = request.data.get("service_id")
        if not service_id:
            return error_from_status(400, "缺少 service_id")
        try:
            service = ServiceItem.objects.filter(visible_service_q(), account_service_q(request.account)).get(
                id=service_id
            )
        except ServiceItem.DoesNotExist:
            return error_from_status(404, "服务不存在")

        favorite = ServiceFavorite.objects.filter(
            account=request.account,
            service=service,
        ).first()
        if favorite:
            favorite.delete()
            return Response({"code": 0, "msg": "已取消收藏", "data": {"favorited": False}})

        ServiceFavorite.objects.create(
            user=request.legacy_user,
            account=request.account,
            service=service,
        )
        return Response({"code": 0, "msg": "已收藏", "data": {"favorited": True}})


# 排行榜返回条数
RANKING_LIMIT = 5

# 消费榜爵位阈值（累计浪花消费的内部账务值；从高到低，取首个达标）
CONSUME_TITLE_TIERS = [
    (100000 * 100, "王"),
    (50000 * 100, "公"),
    (10000 * 100, "侯"),
    (6000 * 100, "伯"),
    (3000 * 100, "子"),
    (0, "男"),
]

# 接单榜爵位阈值（累计接单量，单位：单；从高到低，取首个达标）
ORDER_TITLE_TIERS = [
    (200, "王"),
    (100, "公"),
    (60, "侯"),
    (30, "伯"),
    (10, "子"),
    (0, "男"),
]


def _title_for(value, tiers):
    for threshold, title in tiers:
        if value >= threshold:
            return title
    return tiers[-1][1]


class RankingView(APIView):
    """首页风云榜：老板消费榜 + 陪玩接单榜（基于已完成订单聚合）。
    支持 ?period=day|week|month，按 completed_at 过滤；默认 month。
    """

    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        # Only the public leaderboards are optional; dispatch ranking and
        # personal order statistics are core business and remain available.
        admission, _ = check_license_benefits("ACHIEVEMENTS_RANKINGS")
        if admission == "UNKNOWN":
            return error_from_status(503, "暂时无法核验门店授权，请联系平台后重试")
        if admission != "ALLOW":
            return error_from_status(403, "门店授权暂不允许查看排行榜，请联系门店管理员")
        period = request.query_params.get("period", "month")
        if period not in ("day", "week", "month"):
            period = "month"

        today = timezone.localdate()
        if period == "day":
            start_date = today
        elif period == "week":
            start_date = today - timedelta(days=today.weekday())
        else:
            start_date = today.replace(day=1)
        start_dt = timezone.make_aware(
            timezone.datetime.combine(start_date, timezone.datetime.min.time()),
            timezone.get_current_timezone(),
        )

        now = timezone.now()
        consume_rows, accounts, legacy_by_account = customer_totals(start=start_dt, now=now)
        ranking_complete = all(row["complete"] for row in consume_rows)
        consume_rows.sort(
            key=lambda row: (not row["complete"], -row["total"], row["account_id"] or 0, row["user_id"] or 0)
        )
        consume_rows = consume_rows[:RANKING_LIMIT]
        counts, order_ranking_complete = provider_counts(start_dt, now)
        profiles = {
            profile.account_id: profile
            for profile in EscortProfile.objects.select_related("account", "user").filter(account_id__in=counts)
        }
        facts = original_amount_facts(list(profiles), since=start_dt, as_of=now)
        ordered_accounts = sorted(profiles, key=lambda pk: (-counts[pk], pk))[:RANKING_LIMIT]
        user_ids = [row["user_id"] or legacy_by_account.get(row["account_id"]) for row in consume_rows]
        users = {u.id: u for u in User.objects.filter(id__in=user_ids)}

        def display(uid):
            user = users.get(uid)
            if not user:
                return "神秘用户", ""
            return (user.nickname or user.username or "用户"), (user.avatar_url or "")

        consume_rank = []
        for idx, row in enumerate(consume_rows):
            user_id = row["user_id"] or legacy_by_account.get(row["account_id"])
            account = accounts.get(row["account_id"])
            name, avatar = display(user_id)
            if account:
                name = account.nickname or account.username or name
                avatar = account.avatar_url or avatar
            total = row["total"] if row["complete"] else None
            consume_rank.append(
                {
                    "rank": idx + 1 if ranking_complete else None,
                    "user_id": user_id,
                    "customer_account_id": row["account_id"],
                    "nickname": name,
                    "avatar": avatar,
                    "total_amount": total,
                    "amount_complete": row["complete"],
                    "order_count": row["order_count"],
                    "title": _title_for(total, CONSUME_TITLE_TIERS) if total is not None else None,
                }
            )

        order_rank = []
        for idx, account_id in enumerate(ordered_accounts):
            profile = profiles[account_id]
            identity = profile.account
            count = counts[account_id]
            order_rank.append(
                {
                    "rank": idx + 1,
                    "user_id": profile.user_id,
                    "provider_account_id": (
                        account_id
                        if profile.is_verified and identity.is_active and identity.can_login and identity.can_view
                        else None
                    ),
                    "nickname": profile.display_name or identity.nickname or identity.username,
                    "display_name": provider_display_name(
                        profile.display_name or identity.nickname or identity.username
                    ),
                    "avatar": identity.avatar_url or "",
                    "order_count": count,
                    "total_amount": facts[account_id].amount,
                    "excess_refund_amount_raw": facts[account_id].excess_refund_units,
                    "title": _title_for(count, ORDER_TITLE_TIERS),
                }
            )

        return Response(
            {
                "code": 0,
                "data": {
                    "period": period,
                    "consume_rank": consume_rank,
                    "consume_rank_complete": ranking_complete,
                    "order_rank": order_rank,
                    "order_rank_complete": order_ranking_complete,
                },
            }
        )


class OrderListView(APIView):
    throttle_classes = [OrderTrafficThrottle]
    traffic_action = "pool"
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        account = request.account
        context = {"request": request}
        status_filter = request.query_params.get("status")
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            if status_filter == "pending":
                # 待接单池：返回尚未被接单的 PENDING 订单，供陪玩抢单
                context["_provider_pool_view"] = True
                orders, read_state = visible_provider_pool(account)
                orders = with_pool_display_evidence(orders, account.pk)
                if read_state is not None:
                    context["_provider_read_state"] = read_state[:4]
                    context["_provider_capacity_limit"] = read_state.capacity_limit
                    context["_provider_pool_visibility"] = read_state.visibility_times
                    context["_provider_pool_deadlines"] = read_state.deadline_states
                    context["_provider_pool_refund_deficits"] = read_state.refund_deficits

            else:
                # A rejected assignment is retained for history but has no
                # service share. Do not surface it as a current assignment
                # after another provider has accepted the same order.
                current_tabs = status_filter in ("grabbed", "in_progress")
                meaningful_share = (
                    Q(providers__released_at__isnull=True)
                    | Q(providers__settlement_base__gt=0)
                    | Q(providers__provider_income__gt=0)
                )
                member = Q(providers__provider_account=account)
                ownership = Q(provider_account=account) | (member & meaningful_share if current_tabs else member)
                if request.legacy_user:
                    legacy_member = Q(providers__provider_account__isnull=True, providers__provider=request.legacy_user)
                    ownership |= Q(provider_account__isnull=True, provider=request.legacy_user) | (
                        legacy_member & meaningful_share if current_tabs else legacy_member
                    )
                orders = Order.objects.filter(ownership).distinct()
        elif account.account_type == ClubAccount.AccountType.STAFF:
            if "order:view" not in get_account_permissions(account):
                return error_from_status(403, "无订单查看权限")
            orders = Order.objects.all()
            context["_staff_order_view"] = True
        else:
            ownership = Q(customer_account=account)
            if request.legacy_user:
                ownership |= Q(customer_account__isnull=True, customer=request.legacy_user)
            orders = Order.objects.filter(ownership)

        if status_filter and status_filter != "all":
            backend_status = ORDER_STATUS_FILTER_MAP.get(status_filter)
            if backend_status is None:
                # 不认识的筛选值以前会被静默忽略，于是前端拼错一个 status
                # （例如把 in_progress 写成 in_service）就会拿到「全部订单」，
                # 看上去像后端漏了过滤，实则是契约没对齐。直接报错，问题当场暴露。
                return error_from_status(400, f"不支持的订单状态筛选：{status_filter}；可选值 all/{'/'.join(ORDER_STATUS_FILTER_MAP)}")
            orders = orders.filter(status=backend_status)

        paginated = (
            account.account_type == ClubAccount.AccountType.PROVIDER
            and status_filter != "pending"
            and "page" in request.query_params
        )
        if paginated:
            page_value = request.query_params.get("page", "1")
            size_value = request.query_params.get("page_size", "20")
            if any(not value.isascii() or not value.isdigit() or int(value) < 1 for value in (page_value, size_value)):
                return error_from_status(400, "页码和每页数量须为正整数")
            page, page_size = int(page_value), min(int(size_value), 100)
            query = request.query_params.get("q", "").strip()
            if query:
                orders = orders.filter(
                    Q(order_no__icontains=query[:64]) | Q(pk__in=entity_ids_for_code(query[:64], "orders.order"))
                )

        for key in ("provider_kind", "platform", "security_level", "grade"):
            value = request.query_params.get(key, "")
            if value:
                if (
                    value
                    not in {"provider_kind": KINDS, "platform": PLATFORMS, "security_level": SECURITY, "grade": GRADES}[
                        key
                    ]
                ):
                    return error_from_status(400, "订单资格筛选参数无效")
                orders = orders.filter(**{"provider_requirement_snapshot__" + key: value})
        game = request.query_params.get("game_category", "")
        if game:
            if not game.isascii() or not game.isdigit():
                return error_from_status(400, "游戏类目参数无效")
            if paid_scope_enabled():
                orders = orders.filter(
                    Q(paid_service_scope__scope__game_category_id=int(game))
                    | Q(paid_service_scope__isnull=True, service__game_category_id=int(game))
                )
            else:
                orders = orders.filter(service__game_category_id=int(game))
        requester_assignments = Q(provider_account=account)
        if account.account_type == ClubAccount.AccountType.PROVIDER and request.legacy_user:
            # Historical shares can predate business-account backfill. Only
            # fall back to the matching legacy user when no account is stored.
            requester_assignments |= Q(provider_account__isnull=True, provider=request.legacy_user)
        rejection_actor = Q(operator_account=account)
        if account.account_type == ClubAccount.AccountType.PROVIDER and request.legacy_user:
            rejection_actor |= Q(operator_account__isnull=True, operator=request.legacy_user)
        application_fetch = Prefetch(
            "applications",
            queryset=OrderApplication.objects.select_related(
                "applicant__escort_profile__level", "partner__escort_profile__level"
            ).prefetch_related("voices__recording"),
            to_attr="application_list",
        )
        is_pool = context.get("_provider_pool_view", False)
        orders = (
            orders.select_related(
                "customer",
                "customer__boss_type",
                "provider",
                "service",
                "source_order",
                "service__service_category",
                "service__gameplay",
                "service__game_category",
                "service__required_level",
                "support_contact",
                "reservation",
                "direct_payment__fee_quote",
            )
            .prefetch_related(
                "evaluations",
                Prefetch(
                    "providers",
                    queryset=OrderProvider.objects.filter(requester_assignments | Q(released_at__isnull=True)).order_by(
                        "pk"
                    ),
                    to_attr="_visible_participants",
                ),
            )
            .order_by("-created_at", "-pk")
        )
        if not is_pool:
            orders = orders.prefetch_related(application_fetch)
        if paid_scope_enabled():
            orders = orders.select_related("paid_service_scope")
        if paginated:
            total = orders.count()
            page = min(page, max(1, (total + page_size - 1) // page_size))
            orders = orders[(page - 1) * page_size : page * page_size]
        if account.account_type == ClubAccount.AccountType.PROVIDER and not is_pool:
            orders = with_provider_list_evidence(orders, account.pk)
        orders = list(orders)
        if is_pool:
            prefetch_related_objects([order for order in orders if order._pool_has_applications], application_fetch)
            for order in orders:
                if not order._pool_has_applications:
                    order.application_list = []
        legacy_id = (
            getattr(request.legacy_user, "pk", None)
            if account.account_type == ClubAccount.AccountType.PROVIDER
            else None
        )
        for order in orders:
            order.requester_assignments = [
                row
                for row in order._visible_participants
                if row.provider_account_id == account.pk
                or (legacy_id and row.provider_account_id is None and row.provider_id == legacy_id)
            ]
            order.active_participants = [row for row in order._visible_participants if row.released_at is None]
        released = [order for order in orders if any(row.released_at for row in order.requester_assignments)]
        if released:
            prefetch_related_objects(
                released,
                Prefetch(
                    "status_logs",
                    queryset=OrderStatusLog.objects.filter(rejection_actor, action=OrderStatusLog.Action.REJECT).only(
                        "order_id", "created_at"
                    ),
                    to_attr="requester_rejections",
                ),
            )
        serializer = OrderSerializer(orders, many=True, context=context)
        if paginated:
            return Response(
                {"code": 0, "data": {"list": serializer.data, "total": total, "page": page, "page_size": page_size}}
            )
        return Response({"code": 0, "data": serializer.data})


class OrderDetailView(APIView):
    """A scoped detail endpoint for shared order links and realtime refreshes."""

    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        account = request.account
        orders = Order.objects.all()
        if account.account_type == ClubAccount.AccountType.BOSS:
            ownership = Q(customer_account=account)
            if request.legacy_user:
                ownership |= Q(customer_account__isnull=True, customer=request.legacy_user)
            orders = orders.filter(ownership)
        elif account.account_type == ClubAccount.AccountType.PROVIDER:
            ownership = Q(provider_account=account) | Q(providers__provider_account=account)
            if request.legacy_user:
                ownership |= Q(provider_account__isnull=True, provider=request.legacy_user) | Q(
                    providers__provider_account__isnull=True, providers__provider=request.legacy_user
                )
            orders = orders.filter(ownership).distinct()
        elif account.account_type != ClubAccount.AccountType.STAFF:
            orders = orders.none()
        elif "order:view" not in get_account_permissions(account):
            return error_from_status(403, "无订单查看权限")
        order = (
            orders.select_related(
                "customer",
                "customer__boss_type",
                "provider",
                "service",
                "source_order",
                "service__service_category",
                "support_contact",
            )
            .prefetch_related("evaluations")
            .filter(pk=order_id)
            .first()
        )
        context = {"request": request, "validate_application_readiness": True, "verify_segment_report_detail": True}
        if account.account_type == ClubAccount.AccountType.STAFF:
            context["_staff_order_view"] = True
        if order is None and account.account_type == ClubAccount.AccountType.PROVIDER:
            # Deep links must show exactly the same public facts as the pool;
            # never turn knowledge of an ID into access to an invisible order.
            pool, read_state = visible_provider_pool(account, order_id=order_id)
            order = (
                pool.annotate(_pool_snapshot_exists=Q(grab_pool_snapshot__isnull=False))
                .select_related(
                    "customer",
                    "customer__boss_type",
                    "provider",
                    "service",
                    "source_order",
                    "service__service_category",
                    "support_contact",
                )
                .prefetch_related("evaluations")
                .filter(pk=order_id)
                .first()
            )
            if order is not None and read_state is not None:
                context.update(
                    _provider_pool_view=True,
                    _provider_read_state=read_state[:4],
                    _provider_capacity_limit=read_state.capacity_limit,
                    _provider_pool_visibility=read_state.visibility_times,
                    _provider_pool_deadlines=read_state.deadline_states,
                    _provider_pool_refund_deficits=read_state.refund_deficits,
                )
        if order is None:
            return error_from_status(404, "订单不存在或无权查看")
        data = OrderSerializer(order, context=context).data
        if (
            account.account_type == ClubAccount.AccountType.BOSS
            and order.customer_account_id == account.pk
            and order.requires_boss_selection
        ):
            data["selected_audition_applications"] = selected_audition_applications_data(order, request)
        if not context.get("_provider_pool_view"):
            data["early_completion_hours"] = detail_summary(
                order, None if context.get("_staff_order_view") else account
            )
        if (
            settings.WALLET_BOOK_WRITE_GATE_ENABLED
            and account.account_type == ClubAccount.AccountType.BOSS
            and order.status == Order.Status.PENDING
            and order.payment_status == Order.PaymentStatus.PAID
        ):
            data["wallet_cancel_receipt_available"] = current_owner(account, order) and supports_receipt(order)
        return Response({"code": 0, "data": data})


class CreateOrderView(TransactionResponseMixin, APIView):
    throttle_classes = [OrderTrafficThrottle]
    traffic_action = "create"
    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = "order_write"

    @recover_fund_result("order.create")
    @h5_order_entitlement_response
    def post(self, request):
        if isinstance(request.data, Mapping) and "card_id" in request.data:
            return error_from_status(400, "店存卡订单付款尚未开放")
        return self._post_order(request)

    def _post_order(self, request, *, card_id=None):
        require_h5_order_entitlement(request.account)
        if request.account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.STAFF):
            denied = closure_refusal_response(current_store())
            if denied is not None:
                return denied
        has_points_token = isinstance(request.data, Mapping) and "points_checkout_test_token" in request.data
        if card_id is not None and has_points_token:
            raise StoreCardOrderConflict("店存卡付款暂不支持积分抵扣")
        # The ordinary route remains unchanged. A formal points attempt binds
        # this buyer and service across quote verification and the existing
        # atomic debit/receipt writer; downstream lifecycle gates still apply.
        if (
            getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True
            and has_points_token
            and request.data["points_checkout_test_token"]
        ):
            try:
                service_id = rest_serializers.IntegerField(min_value=1).run_validation(request.data.get("service_id"))
                service = ServiceItem.objects.filter(pk=service_id, is_active=True).first()
                if not service:
                    return error_from_status(404, "服务不存在或不可用")
                # Dispatch mutex rows must exist before entering the business
                # transaction; never create an FK row while holding service or wallet locks.
                raw_ids = request.data.get("provider_ids")
                if raw_ids is None:
                    raw_ids = [request.data.get("provider_id")] if request.data.get("provider_id") else []
                if isinstance(raw_ids, list) and 1 <= len(raw_ids) <= 2:
                    provider_ids = [
                        rest_serializers.IntegerField(min_value=1).run_validation(value) for value in raw_ids
                    ]
                    if len(set(provider_ids)) == len(provider_ids) and ClubAccount.objects.filter(
                        pk__in=provider_ids, account_type=ClubAccount.AccountType.PROVIDER
                    ).count() == len(provider_ids):
                        ensure_provider_dispatch_locks(provider_ids)
                referral_lifecycle = None
                if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
                    referral_lifecycle = capture(request.account, request.legacy_user, raw_ids)
                with transaction.atomic():
                    admit_wallet_write()
                    if referral_lifecycle is not None:
                        lock(referral_lifecycle)
                        request._ordinary_referral_lifecycle = referral_lifecycle
                    with checkout(account=request.account, service=service):
                        return self._post_impl(request, book_admitted=True)
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, _format_serializer_errors(exc.detail))
            except (ValueError, ProviderLifecycleError) as exc:
                return error_from_status(409, str(exc))
        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            raw_ids = request.data.get("provider_ids")
            if raw_ids is None:
                raw_ids = [request.data.get("provider_id")] if request.data.get("provider_id") else []
            try:
                snapshot = capture(request.account, request.legacy_user, raw_ids)
                ensure_provider_dispatch_locks(raw_ids)
                with transaction.atomic():
                    admit_wallet_write()
                    lock(snapshot)
                    request._ordinary_referral_lifecycle = snapshot
                    return self._post_impl(request, book_admitted=True, card_id=card_id)
            except (ProviderLifecycleError, ValueError) as exc:
                return error_from_status(409, str(exc))
        return self._post_impl(request, card_id=card_id)

    def _post_impl(self, request, *, book_admitted=False, card_id=None):
        if isinstance(request.data, Mapping) and "preview_points_hundredths" in request.data:
            return error_response(400, "POINTS_PAYMENT_UNAVAILABLE", "积分支付尚未开放，请移除积分试算后重新确认")
        serializer = CreateOrderSerializer(
            data=request.data, context={"request": request, "card_principal": card_id is not None}
        )
        if not serializer.is_valid():
            errors = serializer.errors
            if any(
                getattr(error, "code", None) == "GRAB_WINDOW_UNAVAILABLE"
                for error in errors.get(api_settings.NON_FIELD_ERRORS_KEY, ())
            ):
                return error_response(503, "GRAB_WINDOW_UNAVAILABLE", "抢单暂不可用，请稍后下单或联系客服")
            return error_from_status(400, _format_serializer_errors(errors))

        data = serializer.validated_data
        if card_id is not None:
            if (
                data["dispatch_mode"] != "BOSS_SELECT"
                or len(data["provider_accounts"]) != 1
                or data["amount"] <= 0
                or data["amount"] != data["original_amount"]
                or data.get("expected_amount") is None
                or data["commission_spec"].get("commission_type", "PERCENT") != "PERCENT"
                or any(
                    data.get(field)
                    for field in (
                        "promotion",
                        "user_coupon",
                        "discount_selection_token",
                        "points_checkout_test_token",
                        "gift_balance_amount",
                        "compensation_balance_amount",
                        "inviter_commission_rate",
                    )
                )
            ):
                raise StoreCardOrderConflict("店存卡当前只支持无其他优惠并指定一名陪玩的本店服务")
            if settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED and (
                settings.ORDER_SETTLEMENT_MODE != Order.SettlementMode.REPORT_APPROVAL
                or data.get("inviter") or data.get("inviter_account")
            ):
                raise StoreCardOrderConflict("计费店存卡仅支持无邀请分账的报单审核结算")
            if assignment_notice_enabled() or enforcement_enabled():
                raise StoreCardOrderConflict("本店订单通知或分账尚未接通店存卡付款")
        # Do not take payment for an order that must enter an automatic pool
        # when that pool cannot safely register and order requests.
        if not data["provider_accounts"] and (
            data["dispatch_mode"] == "AUTO_GRAB" or data["dispatch_route"] == Order.DispatchRoute.STAFF
        ):
            usable = team_window_enabled() if data["required_provider_count"] == 2 else single_window_enabled()
            if not usable:
                return error_response(503, "GRAB_WINDOW_UNAVAILABLE", "抢单暂不可用，请稍后下单或联系客服")

        service = serializer.validated_data["service"]
        game_rounds = serializer.validated_data["game_rounds"]
        remark = serializer.validated_data["remark"]
        game_region = serializer.validated_data["game_region"]
        game_nickname = serializer.validated_data["game_nickname"]
        game_uid = serializer.validated_data["game_uid"]
        provider_gender = serializer.validated_data["provider_gender"]
        amount = serializer.validated_data["amount"]
        gift_balance_amount = serializer.validated_data["gift_balance_amount"]
        compensation_balance_amount = serializer.validated_data["compensation_balance_amount"]
        if gift_balance_amount + compensation_balance_amount > amount:
            return error_from_status(400, "赠送和赔付不能超过应付金额")
        provider = serializer.validated_data.get("provider")
        providers = serializer.validated_data["providers"]
        provider_accounts = serializer.validated_data["provider_accounts"]
        support_contact = serializer.validated_data.get("support_contact")
        user_coupon = serializer.validated_data.get("user_coupon")
        inviter = serializer.validated_data.get("inviter")
        provider_account = provider_accounts[0] if provider_accounts else None
        inviter_account = serializer.validated_data["inviter_account"]
        inviter_commission_rate = serializer.validated_data["inviter_commission_rate"]
        promotion = serializer.validated_data.get("promotion")
        original_amount = serializer.validated_data["original_amount"]
        boss_discount = serializer.validated_data["boss_discount"]
        promo_discount = serializer.validated_data["promo_discount"]
        coupon_discount = serializer.validated_data["coupon_discount"]

        points_token = serializer.validated_data.get("points_checkout_test_token")
        points_quote = None
        if points_token:
            if permits(
                account=request.account, service=service, phase="checkout", kind="service"
            ) and not checkout_shape_allowed(serializer.validated_data):
                raise rest_serializers.ValidationError("当前订单暂不能使用积分抵扣，请调整下单方式或联系门店")
            try:
                points_quote, points_receipt_token = verify_checkout_quote(
                    request.account, serializer.validated_data, points_token
                )
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, _format_serializer_errors(exc.detail))
            pool_requested = (
                serializer.validated_data["dispatch_mode"] == "AUTO_GRAB"
                or serializer.validated_data["dispatch_route"] == Order.DispatchRoute.STAFF
            )
            team_grab = (
                pool_requested
                and serializer.validated_data["required_provider_count"] == 2
                and team_grab_enabled()
                and points_assignment_enabled()
            )
            single_grab = (
                pool_requested
                and serializer.validated_data["required_provider_count"] == 1
                and single_grab_enabled()
                and points_assignment_enabled()
            )
            specified_points_assignment = (
                provider is not None
                and serializer.validated_data["dispatch_mode"] == "BOSS_SELECT"
                and serializer.validated_data["dispatch_route"] == Order.DispatchRoute.PUBLIC
                and points_assignment_enabled()
            )
            if (provider is not None and not specified_points_assignment) or (
                provider is None
                and not (team_grab or single_grab)
                and (
                    serializer.validated_data["dispatch_route"] != Order.DispatchRoute.PUBLIC
                    or serializer.validated_data["dispatch_mode"] != "BOSS_SELECT"
                )
            ):
                raise rest_serializers.ValidationError("积分订单派单与收益尚未接通")
            amount = points_quote["calculation"]["payable_units"]
            if gift_balance_amount + compensation_balance_amount > amount:
                raise rest_serializers.ValidationError("赠送和赔付不能超过积分抵扣后的应付金额")

        commission_spec = serializer.validated_data["commission_spec"]
        commission_pending = serializer.validated_data.get("commission_allocation_pending", False)
        personal_game_snapshots = serializer.validated_data.get("personal_game_snapshots")
        mixed_unavailable = mixed_funding_unavailable(gift_balance_amount, compensation_balance_amount)
        formal_personal_points = bool(
            points_quote
            and personal_game_snapshots is not None
            and checkout_shape_allowed(serializer.validated_data)
            and points_permits(account=request.account, service=service, phase="checkout", kind="service")
        )
        formal_pending_points = bool(
            points_quote
            and commission_pending
            and checkout_shape_allowed(serializer.validated_data)
            and points_permits(account=request.account, service=service, phase="checkout", kind="service")
        )
        points_unavailable = bool(
            points_quote and not (points_funding_available() or formal_personal_points or formal_pending_points)
        )
        safe_box_subsidy_basis = 0
        if getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False) and not points_quote:
            safe_box_subsidy_basis = vip_safe_box_subsidy_basis(
                request.account, service, game_rounds, user_coupon, serializer.validated_data["pricing"]
            )
        if personal_game_snapshots is not None and (
            not providers or (amount <= 0 and not safe_box_subsidy_basis) or points_unavailable or mixed_unavailable
        ):
            raise rest_serializers.ValidationError("当前订单的陪玩资格或付款条件不满足，请重新选择或联系门店")
        if commission_pending:
            zero_pending = bool(
                amount == 0
                and safe_box_subsidy_basis
                and not providers
                and serializer.validated_data["required_provider_count"] == 1
                and (
                    serializer.validated_data["dispatch_mode"] == "AUTO_GRAB"
                    or serializer.validated_data["dispatch_route"] == Order.DispatchRoute.STAFF
                )
            )
            if zero_pending:
                zero_pending = bool(
                    production_enabled()
                    and single_window_enabled()
                    and subsidy_capture_enabled()
                    and paid_scope_enabled()
                    and getattr(settings, "ORIGINAL_ATTRIBUTION_ENABLED", False)
                )
            if providers or (amount <= 0 and not zero_pending) or points_unavailable or mixed_unavailable:
                raise rest_serializers.ValidationError("当前订单的派单或付款条件不满足，请重新选择或联系门店")
            split = SimpleNamespace(
                commission_rate=None,
                provider_income=None,
                inviter_commission=historical_referral(amount, inviter_commission_rate),
                shop_income=None,
            )
        else:
            split = compute_split(amount, inviter_commission_rate=inviter_commission_rate, **commission_spec)
        selected_shares = None
        if len(providers) == 2:
            selected_shares = build_provider_shares(amount, serializer.validated_data["provider_specs"])
            split = aggregate_order_split(amount, selected_shares, inviter_commission_rate)
        trace_id = new_trace_id()

        # 只读探测重放：首单成功后余额已扣，重放会先撞「余额不足」返回 400，
        # 把「上一单其实已经下成功了」这个真实原因盖掉。先明确回 409。
        replayed, replay_reason = peek_fund_write(
            account=request.account,
            request_id=request.data.get("client_request_id"),
        )
        if replayed:
            log_money_event(
                "order.create.duplicate",
                account_id=request.account.pk,
                trace_id=trace_id,
                idempotent_hit=True,
                reason=replay_reason,
            )
            return error_from_status(409, replay_reason)

        paid_scope = capture_paid_scope(service)
        native_subsidy_checkout = bool(
            safe_box_subsidy_basis and provider_account and data.get("coin_units_per_coin") == COIN_HUNDREDTHS
        )
        ensure_provider_dispatch_locks(account.pk for account in provider_accounts)
        with transaction.atomic():
            if not book_admitted:
                admit_wallet_write()
            referral_lifecycle = getattr(request, "_ordinary_referral_lifecycle", None)
            if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
                lock_payment_refund_events()
            if provider_accounts and getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
                try:
                    eligible = lock_active_provider_operations(provider_accounts)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩状态暂不可核验，请稍后重试")
                if not eligible:
                    return error_from_status(409, "陪玩门店身份已变化，请重新选择")
            current_owner = Q(account_id=request.account.pk)
            if request.legacy_user:
                current_owner |= Q(user_id=request.legacy_user.pk)
            if (
                card_id is not None
                or native_subsidy_checkout
                or (
                    len(provider_accounts) == 1
                    and (
                        data.get("coin_units_per_coin") == COIN_HUNDREDTHS
                        or Wallet.objects.filter(current_owner, coin_units_per_coin=COIN_HUNDREDTHS).exists()
                    )
                )
            ):
                lock_order_money()
            # Serialize a service's game mapping and the versioned store
            # dictionary with the final validation, before any funds move.
            locked_service = ServiceItem.objects.select_for_update().get(pk=service.pk)
            if locked_service.game_category_id != service.game_category_id:
                return error_response(409, "SERVICE_CHANGED", "服务资料规则已变化，请重新核对")

            def service_terms(item):
                return {
                    "name": item.name,
                    "price_unit": item.price_unit,
                    "service_type": item.service_type,
                    "game_category": item.game_category_id,
                    "billing_provider_count": item.billing_provider_count,
                    "fulfillment_provider_count": item.fulfillment_provider_count,
                    "unit_price": item.price,
                    "gameplay": item.gameplay_id,
                    "platform": item.platform,
                    "security_level": item.security_level,
                    "provider_kind": item.provider_kind,
                    "provider_grade": item.provider_grade,
                    "required_level": item.required_level_id,
                    "service_category": item.service_category_id,
                    "purchase_mode": item.purchase_mode,
                    "is_addon": item.is_addon,
                    "experience_kind": item.experience_kind,
                    "commission_type": item.commission_type,
                    "commission_fixed": item.commission_fixed,
                    "commission_rate": item.commission_rate,
                    "commission_policy": item.commission_policy,
                    "commission_override": item.commission_override,
                    "allows_discount_coupons": item.allows_discount_coupons,
                }

            current_terms = service_terms(locked_service)
            expected_service = serializer.validated_data.get("expected_service", {})
            if (
                not locked_service.is_active
                or current_terms != service_terms(service)
                or any(current_terms[key] != value for key, value in expected_service.items())
            ):
                return error_response(400, "SERVICE_CHANGED", "商品信息已变化，请刷新报价后重新确认")
            try:
                lock_and_validate(
                    locked_service, {"game_region": game_region, "game_nickname": game_nickname, "game_uid": game_uid}
                )
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, _format_serializer_errors(exc.detail))
            if paid_scope is not None:
                ServiceItem.objects.select_for_update().get(pk=service.pk)
            if serializer.validated_data.get("discount_selection_token"):
                # Lock service before wallet, consistently with other paid
                # service paths; final discount validation is under both.
                ServiceItem.objects.select_for_update().get(pk=service.pk)
            if getattr(settings, "GAME_COMMISSION_PAYMENT_ENABLED", False):
                # Keep the same service -> provider -> game rule lock order as
                # reservation conversion and staff dispatch.
                ServiceItem.objects.select_for_update().get(pk=service.pk)
            if provider_accounts:
                lock_provider_dispatch([account.pk for account in provider_accounts])
            locked_personal_profiles = {}
            if personal_game_snapshots is not None:
                try:
                    locked_personal_profiles = {
                        p.account_id: p for p in lock_providers([account.pk for account in provider_accounts])
                    }
                except ValueError as exc:
                    return error_from_status(409, str(exc))
            for selected_account in provider_accounts:
                current_profile = EscortProfile.objects.select_related("account", "user", "level").get(
                    account=selected_account
                )
                if current_profile.status == EscortProfile.Status.OFFLINE:
                    return error_from_status(400, "指定的大神当前不可接单")
                reason = current_profile.order_acceptance_error(
                    service, provider_gender=provider_gender, allow_refund_recovery=True
                )
                if reason:
                    return error_from_status(400, reason)
                if count_capacity_orders(selected_account) >= current_capacity_limit():
                    return error_from_status(400, "该大神接单名额已满，请重新选择")
            if getattr(settings, "GAME_COMMISSION_PAYMENT_ENABLED", False):
                try:
                    if commission_pending:
                        lock_and_verify_pending_snapshot(
                            service.pk, serializer.validated_data["commission_snapshot"]["game_commission_snapshot"]
                        )
                    elif personal_game_snapshots is not None:
                        for account, expected in zip(provider_accounts, personal_game_snapshots):
                            lock_and_verify_payment_snapshot(
                                service.pk, expected, provider=locked_personal_profiles[account.pk]
                            )
                        from .delta_personal_commission import verify_payment_shares

                        specs = (
                            serializer.validated_data["provider_specs"]
                            if len(provider_accounts) == 2
                            else [serializer.validated_data["commission_spec"]]
                        )
                        verify_payment_shares(provider_accounts, personal_game_snapshots, specs)
                    else:
                        lock_and_verify_payment_snapshot(
                            service.pk, serializer.validated_data["commission_snapshot"]["game_commission_snapshot"]
                        )
                        from .game_commission import verify_payment_shares

                        specs = (
                            serializer.validated_data["provider_specs"]
                            if len(provider_accounts) == 2
                            else [serializer.validated_data["commission_spec"]]
                            if provider_accounts
                            else []
                        )
                        verify_payment_shares(
                            serializer.validated_data["commission_snapshot"]["game_commission_snapshot"], specs
                        )
                except ValueError as exc:
                    return error_response(409, "COMMISSION_CHANGED", str(exc))
            if formal_personal_points or formal_pending_points:
                verify_formal_points_checkout(
                    serializer.validated_data, account=request.account, service=locked_service
                )
            try:
                verify_paid_scope(service.pk, paid_scope)
            except ValueError as exc:
                return error_response(409, "SERVICE_CHANGED", str(exc))
            if referral_lifecycle is not None:
                buyer_locked = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
                try:
                    validate(referral_lifecycle, buyer_locked, request.legacy_user, provider_accounts)
                except ValueError as exc:
                    return error_from_status(409, str(exc))
            native_subsidy_profile = None
            if native_subsidy_checkout:
                native_subsidy_profile = (
                    EscortProfile.objects.select_for_update().filter(account=provider_account).first()
                )
            wallet = card_funding = None
            if card_id is None:
                wallet = get_wallet(account=request.account, user=request.legacy_user, for_update=True)
                if not wallet.is_active:
                    return error_from_status(403, "钱包不可用")
            else:
                amount, card_funding = lock_card_for_order(request.account, card_id, locked_service, original_amount)
                if amount != original_amount:
                    try:
                        current_commission = resolve(locked_service, original_amount, profile=current_profile)
                    except PricingError as exc:
                        raise StoreCardOrderConflict(str(exc)) from exc
                    if (
                        snapshot(current_commission) != data["commission_snapshot"]
                        or current_commission["commission_rate"] != split.commission_rate
                    ):
                        raise StoreCardOrderConflict("陪玩原价抽成已变化，请重新确认")
                    if original_amount * split.commission_rate % 100:
                        raise StoreCardOrderConflict("陪玩原价应得无法按当前订单单位入账")
                    if amount < split.provider_income:
                        raise StoreCardOrderConflict("店存卡实付不足以覆盖陪玩原价应得，门店补资待核对")
                    split = replace(split, shop_income=amount - split.provider_income)
                    selected_shares = [
                        ProviderShare(amount, "PERCENT", split.commission_rate, 0, split.provider_income)
                    ]
            funding_allocated = wallet is not None and use_order_funding_allocation(
                amount=amount, funding_selection_enabled=getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
            )
            units = wallet.coin_units_per_coin if wallet is not None else LEGACY_COIN_UNITS
            expected_amount = data.get("expected_amount")
            expected_quote = data.get("expected_quote")
            submitted_units = data.get("coin_units_per_coin")
            if submitted_units is None and (expected_amount is not None or expected_quote is not None):
                submitted_units = LEGACY_COIN_UNITS
            if submitted_units is not None and submitted_units != units:
                return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
            quoted_amount = amount if card_id is not None else data["amount"]
            if expected_amount is not None and expected_amount != convert_coin_units(
                quoted_amount, LEGACY_COIN_UNITS, units
            ):
                return error_response(409, "PRICE_CHANGED", "价格或优惠已变化，请刷新报价后重新确认")
            if expected_quote is not None and any(
                convert_coin_units(data[key], LEGACY_COIN_UNITS, units) != value
                for key, value in expected_quote.items()
            ):
                return error_response(400, "PRICE_CHANGED", "价格或优惠已变化，请刷新报价后重新确认")
            native_subsidy = units != LEGACY_COIN_UNITS and bool(safe_box_subsidy_basis)
            if native_subsidy:
                if not subsidy_capture_enabled() or not provider or len(providers) != 1:
                    return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "当前钱包的免费安全箱须指定一名陪玩")
                if expected_amount is None or submitted_units != units:
                    return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包记账单位确认订单金额")
                if not precise_cash_deposit_ready(native_subsidy_profile):
                    return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "安全箱补贴的陪玩押金或退款补差待核对")
                recipient = get_wallet(
                    user=provider, account=provider_account, for_update=True, create=False, bind_missing=False
                )
                if (
                    not recipient
                    or not recipient.is_active
                    or recipient.coin_units_per_coin != units
                    or (recipient.user_id, recipient.account_id) != (provider.pk, provider_account.pk)
                    or not Wallet.objects.filter(
                        user__username=settings.PLATFORM_SYSTEM_USERNAME,
                        account__isnull=True,
                        is_active=True,
                        coin_units_per_coin=units,
                    ).exists()
                ):
                    return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "安全箱补贴的收款钱包待核对")
            precise_provider = None
            store_funding_required = 0
            fixed_rule = None
            precise_discount = (
                units == COIN_HUNDREDTHS
                and 0 < amount < original_amount
                and not points_quote
                and not native_subsidy
                and (
                    data.get("discount_selection_token")
                    or funding_allocated
                    or promo_discount
                    or coupon_discount
                    or user_coupon
                    or promotion
                )
            )
            fixed_precise = units == COIN_HUNDREDTHS and data["commission_spec"].get("commission_type") == "FIXED"
            profiles = []
            if units == COIN_HUNDREDTHS and len(provider_accounts) == 1 and not (points_quote or native_subsidy):
                profiles = list(EscortProfile.objects.select_for_update().filter(account=provider_accounts[0]))
                if profiles:
                    try:
                        fixed_rule = lock_rule(data, locked_service, profiles[0])
                    except SettlementError as exc:
                        return error_response(409, "COMMISSION_CHANGED", str(exc))
            if precise_discount:
                from .precise_discount import checkout_entitlement

                if expected_amount is None or submitted_units != units:
                    return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包记账单位确认优惠订单金额")
                try:
                    entitlement = checkout_entitlement(data, profiles)
                    if (gift_balance_amount or compensation_balance_amount) and not (
                        funding_allocated and not mixed_unavailable
                    ):
                        raise SettlementError("本单的赠送和赔付资金来源待核对")
                    principal = convert_coin_units(
                        amount - gift_balance_amount - compensation_balance_amount, LEGACY_COIN_UNITS, units
                    )
                    if principal < entitlement:
                        missing = entitlement - principal
                        if not funding_allocated or not supported_at_checkout(missing):
                            raise SettlementError("本单须有足以覆盖原陪玩收益的本金")
                        store_funding_required = missing
                except SettlementError as exc:
                    return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", str(exc))
                if funding_allocated:
                    precise_provider = entitlement
            elif units != LEGACY_COIN_UNITS and (funding_allocated or fixed_precise) and not points_quote:
                checkout_entitlement = None
                if profiles:
                    if funding_allocated:
                        precise_provider = provider_entitlement(data, payer=request.account, profiles=profiles)
                        checkout_entitlement = precise_provider
                    elif fixed_precise:
                        checkout_entitlement = fixed_entitlement(data, request.account, profiles)
                if fixed_precise and (checkout_entitlement is None or fixed_rule is None):
                    return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "固定抽成的原价本金或指定陪玩钱包待核对")
                if checkout_entitlement is not None:
                    if expected_amount is None or submitted_units != units:
                        return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包记账单位确认订单金额")
                    principal = convert_coin_units(
                        amount - gift_balance_amount - compensation_balance_amount, LEGACY_COIN_UNITS, units
                    )
                    if principal < checkout_entitlement:
                        return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "本单本金不足以覆盖陪玩收益")
            native_points_provider = None
            if points_quote and units == COIN_HUNDREDTHS and funding_allocated:
                if (
                    expected_amount is None
                    or submitted_units != units
                    or points_quote.get("wallet_coin_units_per_coin") != units
                ):
                    return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包记账单位确认积分订单金额")
                native_points_provider = native_provider_entitlement(data, request.account, amount)
            if (
                units != LEGACY_COIN_UNITS
                and native_points_provider is None
                and (points_quote or funding_allocated and precise_provider is None)
            ):
                return error_from_status(409, "该付款方式的钱包记账单位待核对")
            wallet_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
            if wallet is not None and wallet.balance < wallet_amount:
                return error_from_status(400, f"{current_currency_name()}不足，请联系企业微信客服充值")

            # The committed value observed here is the new order's immutable
            # snapshot; configuration edits need not serialize all payments.
            timeout_minutes = current_timeout_config().minutes
            expected_timeout = serializer.validated_data.get("expected_timeout_minutes")
            if expected_timeout is not None and expected_timeout != timeout_minutes:
                return error_response(409, "TIMEOUT_CHANGED", "待接单时限已变化，请刷新后重新确认")

            discount_token = serializer.validated_data.get("discount_selection_token")
            if discount_token:
                selected, locked_promotion, locked_coupon = lock_selected_discount(
                    request.account, service, game_rounds, discount_token
                )
                expected = serializer.validated_data["pricing"]
                if (
                    selected.original_amount,
                    selected.boss_discount,
                    selected.promo_discount,
                    selected.coupon_discount,
                    selected.amount,
                ) != (
                    expected.original_amount,
                    expected.boss_discount,
                    expected.promo_discount,
                    expected.coupon_discount,
                    expected.amount,
                ) or getattr(locked_promotion, "pk", None) != getattr(promotion, "pk", None):
                    raise rest_serializers.ValidationError("优惠条件已变化，请重新报价")
                if precise_discount:
                    try:
                        verify_commission(data, locked_service, profiles[0], locked_promotion)
                    except SettlementError as exc:
                        return error_response(409, "COMMISSION_CHANGED", str(exc))
            else:
                locked_coupon = lock_purchase(
                    request.account,
                    service,
                    game_rounds,
                    user_coupon,
                    serializer.validated_data["pricing"],
                    expected_promotion=promotion,
                )
            if (
                safe_box_subsidy_basis
                and vip_safe_box_subsidy_basis(
                    request.account, service, game_rounds, locked_coupon, serializer.validated_data["pricing"]
                )
                != safe_box_subsidy_basis
            ):
                raise rest_serializers.ValidationError("安全箱券或补贴条件已变化，请重新报价")
            # A request can cross the contract end while waiting for store locks.
            require_h5_order_entitlement(request.account)
            # 下单是出账动作。幂等键在「校验全过、即将扣款」这一刻抢占：
            # 弱网重试的第二个请求会在这里被拦下，而不是变成两笔扣款 + 两张单。
            # 放在校验之后，是因为视图里的 `return Response(400)` 属于正常返回，
            # atomic 会照常提交 —— 提前占键会让余额不足的用户充值后无法重试。
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=request.data.get("client_request_id"),
                scope="order.create",
                fingerprint=(
                    f"{service.id}|{amount}|{game_rounds}|{game_uid}|{provider_gender}|"
                    f"{','.join(str(account.pk) for account in provider_accounts)}"
                    f"|support={support_contact.pk if support_contact else ''}"
                    f"|gift={gift_balance_amount}|compensation={compensation_balance_amount}"
                    f"|discount={serializer.validated_data.get('discount_option_key', 'legacy')}"
                    + (
                        f"|points={points_quote['calculation']['points_hundredths']}"
                        f"|points_discount={points_quote['calculation']['discount_units']}"
                        if points_quote
                        else ""
                    )
                    + (
                        "|dispatch_route=STAFF"
                        if serializer.validated_data["dispatch_route"] == Order.DispatchRoute.STAFF
                        else ""
                    )
                    + (f"|card={card_id}" if card_id is not None else "")
                ),
            )
            if not allowed:
                log_money_event(
                    "order.create.duplicate",
                    account_id=request.account.pk,
                    amount=amount,
                    trace_id=trace_id,
                    idempotent_hit=True,
                    reason=reason,
                )
                return error_from_status(409, reason)

            support_contact = (
                selected_card(support_contact.pk, lock=True, expected_staff_id=support_contact.staff_account_id)
                if support_contact
                else None
            )
            persist_checkout_coupon(locked_coupon)
            order = Order.objects.create(
                customer=request.legacy_user,
                customer_account=request.account,
                provider=None,
                escort_mode=(
                    Order.EscortMode.DOUBLE
                    if serializer.validated_data["required_provider_count"] == 2
                    else Order.EscortMode.SINGLE
                ),
                service=service,
                support_contact=support_contact,
                responsible_staff_id=support_contact.staff_account_id if support_contact else None,
                amount=amount,
                game_rounds=game_rounds,
                remark=remark,
                game_region=game_region,
                game_nickname=game_nickname,
                game_uid=game_uid,
                provider_gender=provider_gender,
                dispatch_route=serializer.validated_data["dispatch_route"],
                status=Order.Status.PENDING,
                payment_status=Order.PaymentStatus.PAID,
                pending_timeout_minutes=timeout_minutes,
                # Keep the team-fulfilment contract used after selecting a
                # two-person application: each member supplies their evidence.
                requires_boss_selection=(provider is None or len(providers) == 2)
                and serializer.validated_data["dispatch_mode"] == "BOSS_SELECT"
                and serializer.validated_data["dispatch_route"] == Order.DispatchRoute.PUBLIC,
                auto_cancel_at=(None if provider is not None else pending_timeout_deadline(minutes=timeout_minutes)),
                original_amount=original_amount,
                boss_discount=boss_discount,
                promo_discount=promo_discount,
                coupon_discount=coupon_discount,
                promotion=promotion,
                **serializer.validated_data["commission_snapshot"],
                commission_allocation_pending=commission_pending,
                commission_rate=split.commission_rate,
                provider_income=split.provider_income,
                inviter=inviter,
                inviter_account=inviter_account,
                inviter_commission=split.inviter_commission,
                shop_income=split.shop_income,
            )
            if referral_lifecycle is not None:
                record(order, referral_lifecycle)
            try:
                grab_pool = initialize_entry(order)
            except ValueError as exc:
                raise rest_serializers.ValidationError(str(exc)) from exc
            record_paid_scope(order, paid_scope)
            # A points order cannot capture its deal basis until its payment
            # and points evidence have been written in this transaction.
            if not points_quote:
                payment_created(order)
            if getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
                basis = vip_safe_box_subsidy_basis(
                    request.account, service, game_rounds, locked_coupon, serializer.validated_data["pricing"]
                )
                if basis:
                    subsidy = OrderPlatformSubsidy.objects.create(
                        order=order, coupon_id_snapshot=locked_coupon.pk, basis=basis
                    )
                    register_subsidy(order, subsidy)
            card_payment = payment = None
            if card_funding is not None:
                card_payment = debit_locked_order_card(order, *card_funding, request.data.get("client_request_id"))
            else:
                balance_before = wallet.balance
                if funding_allocated:
                    check_adjustment_principal = (
                        precise_provider is not None
                        and not points_quote
                        and len(provider_accounts) == 1
                        and amount == original_amount
                    )
                    allocate_locked_order_funding(
                        order,
                        wallet,
                        gift=gift_balance_amount,
                        compensation=compensation_balance_amount,
                        points_checkout=bool(points_quote),
                        precise_provider=precise_provider,
                        precise_points_provider=native_points_provider,
                        store_funding_required=store_funding_required,
                        check_adjustment_principal=check_adjustment_principal,
                    )
                else:
                    allocate_order_points(order, wallet, balance_before, units=units)
                wallet.balance -= wallet_amount
                wallet.save(update_fields=["balance"])
                payment = Transaction.objects.create(
                    wallet=wallet,
                    order=order,
                    amount=-wallet_amount,
                    coin_units_per_coin=units,
                    tx_type=Transaction.TxType.PAY,
                    balance_before=balance_before,
                    balance_after=wallet.balance,
                    remark=f"订单支付：{order.order_no}",
                )
                if funding_allocated:
                    snapshot_service_funding_terms(
                        order,
                        paid_at=payment.created_at,
                        precise_payment=payment if precise_provider is not None else None,
                        store_funding_required=store_funding_required,
                    )
                if points_quote:
                    record_locked(order_id=order.pk, payment_id=payment.pk, token=points_receipt_token)
                    order.refresh_from_db()
                    payment_created(order)
                if amount == 0:
                    # Opening verifies the consumed benefits and zero-payment
                    # ledger in the same transaction.
                    record_paid_benefits(order, locked_coupon)
                capture_isolated_payment(order, payment, grab_pool)
                transaction.on_commit(lambda wallet=wallet: notify_wallet_update(wallet))
                log_money_event(
                    "order.create",
                    account_id=request.account.pk,
                    user_id=getattr(request.legacy_user, "pk", None),
                    order_no=order.order_no,
                    order_id=order.pk,
                    tx_type=Transaction.TxType.PAY,
                    amount=-wallet_amount,
                    coin_units_per_coin=units,
                    balance_before=balance_before,
                    balance_after=wallet.balance,
                    trace_id=trace_id,
                )

            if amount != 0:
                record_paid_benefits(order, locked_coupon)

            log_only(
                order,
                action=OrderStatusLog.Action.CREATE,
                operator=request.legacy_user,
                operator_account=request.account,
                reason="下单",
            )

            if provider is not None:

                def assign_selected(o):
                    o.provider = provider
                    o.provider_account = provider_account
                    o.provider_name_snapshot = (
                        provider.escort_profile.display_name or provider.nickname or provider.username
                    )
                    if selected_shares is None:
                        sync_single_provider_share(o)
                        if native_points_provider is not None:
                            record_native_split(
                                o,
                                o.providers.get(released_at__isnull=True),
                                native_points_provider,
                                coupon=locked_coupon,
                            )
                    else:
                        for index, (selected, selected_account, share) in enumerate(
                            zip(providers, provider_accounts, selected_shares)
                        ):
                            OrderProvider.objects.create(
                                order=o,
                                provider=selected,
                                provider_account=selected_account,
                                provider_business_cycle=selected_account.business_cycle,
                                provider_name_snapshot=selected.escort_profile.display_name
                                or selected.nickname
                                or selected.username,
                                settlement_base=share.settlement_base,
                                commission_type=share.commission_type,
                                commission_rate=share.commission_rate,
                                game_commission_snapshot=(
                                    personal_game_snapshots[index]
                                    if personal_game_snapshots is not None
                                    else o.game_commission_snapshot
                                ),
                                commission_fixed=share.commission_fixed,
                                provider_income=share.provider_income,
                            )
                    if recovery_grab_enabled():
                        try:
                            reserve_many(serializer.validated_data["provider_profiles"], o)
                        except ValueError as exc:
                            raise IllegalTransitionError(str(exc)) from exc
                    mark_escort_busy(
                        provider_ids=[selected.pk for selected in providers],
                        account_ids=[account.pk for account in provider_accounts],
                    )

                try:
                    order = transition(
                        order.id,
                        Order.Status.GRABBED,
                        operator=request.legacy_user,
                        operator_account=request.account,
                        action=OrderStatusLog.Action.ASSIGN,
                        reason="老板指定陪玩",
                        side_effect=assign_selected,
                        update_fields=["provider", "provider_account", "provider_name_snapshot"],
                    )
                except IllegalTransitionError as exc:
                    transaction.set_rollback(True)
                    return error_from_status(400, str(exc) or "指定陪玩失败")

                if assignment_notice_enabled():
                    assignment_log = (
                        order.status_logs.filter(
                            action=OrderStatusLog.Action.ASSIGN,
                            from_status=Order.Status.PENDING,
                            to_status=Order.Status.GRABBED,
                            operator_account=request.account,
                            reason="老板指定陪玩",
                        )
                        .order_by("-pk")
                        .first()
                    )
                    if not assignment_log:
                        raise ValueError("指定订单事件待核对")
                    record_all(order, payment, assignment_log, [item.pk for item in provider_accounts])
                else:
                    schedule_immediate(order)

            if native_subsidy:
                try:
                    record_native_subsidy_entitlement(order, payment)
                except SettlementError as exc:
                    raise rest_serializers.ValidationError(str(exc)) from exc
            elif units != LEGACY_COIN_UNITS and not points_quote:
                vip_discount = bool(
                    not precise_discount
                    and not funding_allocated
                    and len(provider_accounts) == 1
                    and not fixed_precise
                    and order.boss_discount
                    and not (order.promo_discount or order.coupon_discount or locked_coupon or order.promotion_id)
                )
                try:
                    plan = capture_selected_service(
                        order,
                        payment,
                        fixed_rule=fixed_rule,
                        vip_discount=vip_discount,
                        discount_quote=discount_token if precise_discount else None,
                        coupon=locked_coupon,
                    )
                except SettlementError as exc:
                    raise rest_serializers.ValidationError(str(exc)) from exc
                if (precise_provider is not None or fixed_precise or vip_discount or precise_discount) and plan is None:
                    raise rest_serializers.ValidationError("百分位分账原席位或付款凭证待核对")
            if (payment and units == LEGACY_COIN_UNITS and not points_quote and not funding_allocated
                    and not safe_box_subsidy_basis and not commission_pending and not fixed_precise):
                try:
                    capture_wallet_split(order, payment)
                except SettlementError as exc:
                    raise rest_serializers.ValidationError(str(exc)) from exc
            result_data = OrderSerializer(order, context={"request": request}).data
            if card_payment is not None:
                seal_discounted_order_price(order, card_payment)
                result_data["card_benefits"] = order.funding_confirmation["benefits"]
                result_data["payment"] = {
                    "source": "CARD_PRINCIPAL",
                    "card_id": card_payment.card_id,
                    "amount": card_payment.debited_hundredths,
                    "coin_units_per_coin": COIN_HUNDREDTHS,
                    "receipt_id": card_payment.pk,
                }
            elif units != LEGACY_COIN_UNITS:
                result_data["payment"] = {
                    "amount": -payment.amount,
                    "coin_units_per_coin": units,
                    "transaction_id": payment.pk,
                }
            result = fund_success(request, "order.create", msg="下单成功", data=result_data)
            if card_payment is not None:
                try:
                    verified_original_card_payment(order)
                except ValueError as exc:
                    raise StoreCardOrderConflict(str(exc)) from exc

        if provider is None:
            _schedule_auto_cancel(order)
            if order.dispatch_route == Order.DispatchRoute.PUBLIC and not order.requires_boss_selection:
                enqueue_kook_dispatch(order, KookDispatchRecord.Trigger.NEW_ORDER)
                enqueue_wecom_dispatch(order, KookDispatchRecord.Trigger.NEW_ORDER)
        notify_order_update(order)

        return result


class StoreCardOrderCreateView(CreateOrderView):
    """Create one original-price service order against its selected owned card."""

    parser_classes = [JSONParser]
    request_fields = frozenset(
        {
            "card_id",
            "client_request_id",
            "service_id",
            "provider_id",
            "dispatch_mode",
            "game_rounds",
            "expected_amount",
            "coin_units_per_coin",
            "expected_quote",
            "expected_timeout_minutes",
            "expected_service",
            "support_contact_id",
            "provider_gender",
            "game_region",
            "game_nickname",
            "game_uid",
            "remark",
        }
    )

    def post(self, request):

        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return error_from_status(403, "仅店存卡所属老板可以付款或核对原订单")
        if not isinstance(request.data, Mapping):
            return error_from_status(400, "请提供店存卡付款资料")
        request_id = request.data.get("client_request_id")
        if (
            not isinstance(request_id, str)
            or not 1 <= len(request_id) <= MAX_REQUEST_ID_LENGTH
            or request_id != request_id.strip()
            or request_id.startswith(DERIVED_KEY_PREFIX)
        ):
            return error_from_status(400, "请提供有效的原交易编号")
        result = self._post_selected_card(request)
        if result.data.get("errorCode") == "FUND_ALREADY_PROCESSED":
            try:
                verify_card_order_replay(
                    request.account, request_id, request.data.get("card_id"), result.data["fundResult"]
                )
            except ValueError:
                return error_response(409, "FUND_RESULT_UNAVAILABLE", "原订单和店存卡扣款待核对，请保留原交易编号")
        return result

    @recover_fund_result("order.create")
    @h5_order_entitlement_response
    def _post_selected_card(self, request):

        if getattr(settings, "PREPAID_CARD_ENABLED", False) is not True:
            return error_from_status(403, "店存卡付款尚未开放")
        data = request.data
        if "points_checkout_test_token" in data or "preview_points_hundredths" in data:
            raise StoreCardOrderConflict("店存卡付款暂不支持积分抵扣")
        if data.keys() - self.request_fields:
            raise StoreCardOrderConflict("店存卡当前只支持指定一名陪玩并按卡价付款，请核对付款资料")
        if any(
            type(data.get(field)) is not int or not 0 < data[field] < 2**63
            for field in ("card_id", "service_id", "provider_id")
        ):
            return error_from_status(400, "请选择本店店存卡、服务和一名陪玩")
        if (
            data.get("dispatch_mode") != "BOSS_SELECT"
            or type(data.get("expected_amount")) is not int
            or data["expected_amount"] <= 0
        ):
            return error_from_status(400, "请指定一名陪玩并确认实付卡价")
        if type(data.get("coin_units_per_coin")) is not int or data["coin_units_per_coin"] != LEGACY_COIN_UNITS:
            return error_response(409, "WALLET_UNIT_CHANGED", "请按当前店存卡订单记账单位确认价格")
        store = current_store()
        if (
            not settings.ISOLATED_CONTROL_PLANE
            or store is None
            or store.database_alias == "default"
            or transaction.get_connection().in_atomic_block
        ):
            raise StoreCardOrderConflict("本店付款事务暂不可用，请稍后重试")
        card_id = data["card_id"]
        with ExitStack() as stack:
            try:
                locked = stack.enter_context(lock_store_card_directory())
            except ValueError as exc:
                raise StoreCardOrderConflict(str(exc)) from exc
            with store_context(locked):
                return self._post_after_directory_lock(request, locked, card_id=card_id)

    @recover_fund_result("order.create")
    def _post_after_directory_lock(self, request, store, *, card_id):
        # A previous attempt can commit in this store while this request waits.

        if store.status != store.Status.ACTIVE:
            raise StoreCardOrderConflict("本店当前不可发起新付款")
        return self._post_order(request, card_id=card_id)


class ResolveOrderRequestView(TransactionResponseMixin, APIView):
    """Serialize resolution with order.create's wallet lock; seal only an unused key."""

    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = "order_write"

    def post(self, request):

        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return error_from_status(403, "仅下单老板可以核对请求")
        request_id = request.data.get("client_request_id")
        payload = request.data.get("payload")
        if (
            not isinstance(request_id, str)
            or not request_id
            or request_id != request_id.strip()
            or len(request_id) > 64
            or request_id.startswith("auto:")
            or not isinstance(payload, dict)
            or payload.get("client_request_id") != request_id
        ):
            return error_from_status(400, "请提供原下单请求和有效交易编号")
        # Preserve any deployment SCRIPT_NAME prefix used by the original URL.
        create_path = request.path[: -len("resolve/")]
        fingerprint = fingerprint_for(create_path, payload)
        receipts = IdempotencyKey.objects.filter(account=request.account, request_id=request_id)
        receipt = receipts.first()
        if receipt is None:
            try:
                with transaction.atomic():
                    admit_wallet_write()
                    # Keep the same wallet lock as CreateOrderView before sealing the key.
                    get_wallet(account=request.account, user=request.legacy_user, for_update=True)
                    receipt, _ = receipts.get_or_create(
                        account=request.account,
                        request_id=request_id,
                        defaults={"scope": "order.create.sealed", "request_fingerprint": fingerprint},
                    )
            except WalletBookWritePaused:
                receipt = receipts.first()
                if receipt is None:
                    raise
        if receipt.scope not in ("order.create", "order.create.sealed") or (
            receipt.request_fingerprint and receipt.request_fingerprint != fingerprint
        ):
            return error_response(409, "REQUEST_ID_CONFLICT", "交易编号已用于其他操作，请联系客服核对")
        if not receipt.request_fingerprint or receipt.scope == "order.create" and receipt.response is None:
            return error_response(409, "FUND_RESULT_UNAVAILABLE", "无法确认历史交易结果，请联系客服核对")
        if receipt.scope == "order.create.sealed":
            return Response({"code": 0, "data": {"status": "SEALED"}})
        return Response({"code": 0, "data": {"status": "COMMITTED", "fundResult": receipt.response}})


class OrderDiscountOptionsPreviewView(APIView):
    """Opt-in, read-only recommendation preview; never authorizes a debit."""

    throttle_classes = [OrderTrafficThrottle]
    traffic_action = "quote"
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        payment_enabled = bool(getattr(settings, "DISCOUNT_COMBINATIONS_PAYMENT_ENABLED", False))
        if not getattr(settings, "DISCOUNT_OPTIONS_PREVIEW_ENABLED", False) and not payment_enabled:
            return error_response(404, "DISCOUNT_PREVIEW_DISABLED", "优惠组合预览尚未开放")
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return error_from_status(403, "仅老板本人可查看优惠组合")
        return self._preview(request, payment_enabled)

    @wallet_book_read
    def _preview(self, request, payment_enabled):
        try:
            service_id = rest_serializers.IntegerField(min_value=1).run_validation(request.data.get("service_id"))
            units = rest_serializers.IntegerField(min_value=1, max_value=999).run_validation(
                request.data.get("game_rounds", 1)
            )
        except rest_serializers.ValidationError:
            return error_from_status(400, "请选择有效的服务及数量")
        service = (
            ServiceItem.objects.filter(visible_service_q(), pk=service_id)
            .select_related("service_category", "gameplay")
            .first()
        )
        if service is None:
            return error_from_status(404, "服务不存在或不可用")
        if (
            is_experience(service)
            or (service.service_category_id and service.service_category.is_gift)
            or service.is_addon
        ):
            return Response(
                {
                    "code": 0,
                    "data": {
                        "applicable": False,
                        "options": [],
                        "payment_selection_enabled": False,
                        "preview_only": True,
                    },
                }
            )
        options = service_discount_options(request.account, service, units)
        coin_units = order_amount_units()
        return Response(
            {
                "code": 0,
                "data": {
                    "applicable": True,
                    "options": [
                        project_discount_option(
                            {**asdict(item), "selection_token": signed_option(request.account, service, units, item)},
                            coin_units,
                        )
                        for item in options
                    ],
                    **({"coin_units_per_coin": coin_units} if coin_units != LEGACY_COIN_UNITS else {}),
                    "recommended_key": options[0].key,
                    "preview_only": not payment_enabled,
                    "payment_selection_enabled": payment_enabled,
                },
            }
        )


class OrderQuoteView(TransactionResponseMixin, APIView):
    throttle_classes = [OrderTrafficThrottle]
    traffic_action = "quote"
    """下单试算：与正式下单复用同一校验和计价器，但不扣款、不占券。"""

    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):

        preview_requested = isinstance(request.data, Mapping) and "preview_points_hundredths" in request.data
        selected_points = request.data.get("preview_points_hundredths") if preview_requested else None
        if preview_requested:
            if not getattr(settings, "POINTS_REDEMPTION_PREVIEW_ENABLED", False):
                return error_response(400, "POINTS_PREVIEW_DISABLED", "积分试算尚未开放")
            if request.account.account_type != ClubAccount.AccountType.BOSS:
                return error_from_status(403, "仅老板本人可查看积分试算")
            if type(selected_points) is not int or not 0 <= selected_points <= 2147483647:
                return error_from_status(400, "请选择有效的积分数量")
        serializer = CreateOrderSerializer(data=request.data, context={"request": request})
        if not serializer.is_valid():
            return error_from_status(400, _format_serializer_errors(serializer.errors))

        data = serializer.validated_data
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        wallet = None if book_enabled else get_wallet(user=request.legacy_user, account=request.account)
        promotion = data.get("promotion")
        amount = data["amount"]
        points_preview = None
        formal_payable = None
        points_wallet_units = None
        native_points_provider = None
        if preview_requested:
            try:
                points_preview = preview_service_points(
                    account=request.account,
                    service=data["service"],
                    deal_amount=amount,
                    selected_points=selected_points,
                )
            except ValueError as exc:
                return error_response(409, "POINTS_PREVIEW_UNAVAILABLE", str(exc))
            if getattr(settings, "SERVICE_POINTS_CHECKOUT_TESTING", False) and points_preview.get("selected_groups"):
                require_isolated_checkout()
                _, points_preview["checkout_test_token"] = quote_for_checkout(request.account, data, selected_points)
                points_preview["checkout_test_only"] = True
            elif getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True and points_preview.get(
                "selected_groups"
            ):
                if checkout_shape_allowed(data):
                    if data.get("commission_allocation_pending"):
                        grab_ready = (
                            team_grab_enabled() if data["required_provider_count"] == 2 else single_grab_enabled()
                        )
                        if not grab_ready:
                            raise rest_serializers.ValidationError("抢单暂不可用，请稍后重新报价")
                    try:
                        if data.get("personal_game_snapshots") is not None:
                            ensure_provider_dispatch_locks([item.pk for item in data["provider_accounts"]])
                        with transaction.atomic(), checkout(account=request.account, service=data["service"]):
                            if data.get("personal_game_snapshots") is not None or data.get(
                                "commission_allocation_pending"
                            ):
                                locked_service = ServiceItem.objects.select_for_update().get(pk=data["service"].pk)
                                if data["provider_accounts"]:
                                    lock_provider_dispatch([item.pk for item in data["provider_accounts"]])
                                verify_formal_points_checkout(data, account=request.account, service=locked_service)
                            calculation, token = quote_for_checkout(request.account, data, selected_points)
                            formal_payable = calculation["calculation"]["payable_units"]
                            points_wallet_units = calculation.get("wallet_coin_units_per_coin", LEGACY_COIN_UNITS)
                            if points_wallet_units == COIN_HUNDREDTHS:
                                native_points_provider = native_provider_entitlement(
                                    data, request.account, formal_payable
                                )
                    except rest_serializers.ValidationError as exc:
                        return error_from_status(409, _format_serializer_errors(exc.detail))
                    points_preview.update(
                        checkout_test_token=token,
                        checkout_test_only=False,
                        preview_only=False,
                        notice="报价按当前余额与规则计算，付款时会重新核对",
                    )
        gift = data["gift_balance_amount"]
        compensation = data["compensation_balance_amount"]
        default_wallet_units = not preview_requested and not use_order_funding_allocation(
            amount=amount, funding_selection_enabled=getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
        )
        snapshot = read_wallet_book() if book_enabled else nullcontext()
        try:
            with snapshot:
                account_id = request.account.pk if book_enabled else None
                if book_enabled:
                    wallet = read_addressed_wallet(account=request.account, user=request.legacy_user)
                units = wallet.coin_units_per_coin
                if formal_payable is not None:
                    if points_wallet_units != units:
                        return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请重新试算积分")
                    try:
                        points_funding = funding_quote(
                            wallet,
                            formal_payable,
                            gift,
                            compensation,
                            precise_provider=native_points_provider,
                            account_id=account_id,
                        )
                    except rest_serializers.ValidationError as exc:
                        return error_from_status(409, _format_serializer_errors(exc.detail))
                    points_preview["payment_available"] = points_funding["balance_sufficient"]
                precise_provider = None
                store_funding_required = 0
                fixed_precise = units == COIN_HUNDREDTHS and data["commission_spec"].get("commission_type") == "FIXED"
                if units != LEGACY_COIN_UNITS and not preview_requested and (not default_wallet_units or fixed_precise):
                    if data.get("coin_units_per_coin", LEGACY_COIN_UNITS) != units and (gift or compensation):
                        return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包记账单位选择赠送和赔付余额")
                    if default_wallet_units:
                        precise_provider = fixed_entitlement(data, request.account, data["provider_profiles"])
                    else:
                        precise_provider = provider_entitlement(data, payer=request.account)
                    if fixed_precise and precise_provider is None:
                        return error_response(
                            409, "WALLET_PAYMENT_UNAVAILABLE", "固定抽成的原价本金或指定陪玩钱包待核对"
                        )
                    if (
                        not default_wallet_units
                        and data.get("discount_selection_token")
                        and 0 < amount < data["original_amount"]
                        and precise_provider is not None
                    ):
                        missing = precise_provider - convert_coin_units(
                            amount - gift - compensation, LEGACY_COIN_UNITS, units
                        )
                        if supported_at_checkout(missing):
                            store_funding_required = missing
                check_adjustment_principal = (
                    precise_provider is not None
                    and not preview_requested
                    and not default_wallet_units
                    and len(data["provider_accounts"]) == 1
                    and amount == data["original_amount"]
                )
                funding = funding_quote(
                    wallet,
                    amount,
                    gift,
                    compensation,
                    default_wallet_units=default_wallet_units,
                    precise_provider=native_points_provider if formal_payable is not None else precise_provider,
                    store_funding_required=store_funding_required,
                    account_id=account_id,
                    check_adjustment_principal=check_adjustment_principal,
                )
        except (DatabaseError, ValueError, WalletAddressingError):
            if not book_enabled:
                raise
            return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
        recommended = None
        service = data["service"]
        if (
            not is_experience(service)
            and not service.is_addon
            and not (service.service_category_id and service.service_category.is_gift)
        ):
            recommended = asdict(service_discount_options(request.account, service, data["game_rounds"])[0])
        quoted_amounts = {key: convert_coin_units(data[key], LEGACY_COIN_UNITS, units) for key in DISCOUNT_AMOUNTS}
        recommended = project_discount_option(recommended, units)
        if points_preview and points_preview.get("applicable") and units == COIN_HUNDREDTHS:
            for key in ("discount_units", "estimated_payable_units"):
                points_preview[key] = convert_coin_units(points_preview[key], LEGACY_COIN_UNITS, units)
            rules = points_preview["config"]
            points_preview["config"] = {
                **rules,
                "group_coin_units": convert_coin_units(rules["group_coin_units"], LEGACY_COIN_UNITS, units),
            }
            points_preview["coin_units_per_coin"] = units
        return Response(
            {
                "code": 0,
                "data": {
                    **quoted_amounts,
                    **({"coin_units_per_coin": units} if units != LEGACY_COIN_UNITS else {}),
                    "pending_timeout_minutes": current_timeout_config().minutes,
                    "promotion": ({"id": promotion.id, "title": promotion.title} if promotion else None),
                    "user_coupon_id": data["user_coupon"].pk if data.get("user_coupon") else None,
                    "recommended_discount": recommended,
                    "wallet_balance": wallet.balance,
                    **({"points_preview": points_preview} if preview_requested else {}),
                    **funding,
                },
            }
        )


class GiftContextView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):

        license_admission, _ = check_new_benefits("GIFTS")
        if license_admission == "UNKNOWN":
            return error_response(503, "LICENSE_UNAVAILABLE", "本店授权状态暂时无法核验，请稍后重试或联系门店")
        try:
            if (
                request.query_params.get("browse") == "1"
                and not request.query_params.get("order_id")
                and not request.query_params.get("provider_id")
            ):
                if request.account.account_type != ClubAccount.AccountType.BOSS:
                    raise rest_serializers.ValidationError("仅老板可以赠送礼物")
                source = None
                recipients = EscortProfile.objects.select_related("account", "user").filter(
                    is_verified=True,
                    account__account_type=ClubAccount.AccountType.PROVIDER,
                    account__is_active=True,
                    account__can_login=True,
                    account__can_view=True,
                )
                search = request.query_params.get("search", "").strip()[:50]
                if search:
                    recipients = recipients.filter(
                        Q(display_name__icontains=search) | Q(account__nickname__icontains=search)
                    )
                recipients = list(recipients.order_by("id")[:50])
            else:
                source, recipients = gift_context(
                    request,
                    order_id=request.query_params.get("order_id"),
                    provider_id=request.query_params.get("provider_id"),
                )
        except rest_serializers.ValidationError as exc:
            return error_from_status(400, str(exc.detail[0]))
        gifts = (
            ServiceItem.objects.filter(
                is_active=True,
                service_category__is_active=True,
                service_category__is_gift=True,
                purchase_mode="DIRECT",
                is_addon=False,
                gameplay__isnull=True,
            )
            .select_related("service_category", "game_category", "required_level")
            .order_by("sort_order", "id")
        )
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        lookup = read_addressed_wallet if book_enabled else get_wallet
        try:
            with read_wallet_book() if book_enabled else nullcontext():
                wallet = lookup(account=request.account, user=request.legacy_user)
                principal = wallet_funding_parts(
                    wallet, account_id=request.account.pk if book_enabled else wallet.account_id
                )["prepaid_balance"]
        except (DatabaseError, ValueError, WalletAddressingError):
            return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
        units = wallet.coin_units_per_coin
        available_gifts = [gift for gift in gifts if gift_available(gift)] if license_admission == "ALLOW" else []
        gift_prices = ServiceItemSerializer(available_gifts, many=True).data
        for gift in gift_prices:
            price = convert_coin_units(gift["unit_price"], LEGACY_COIN_UNITS, units)
            gift.update(price=price, unit_price=price)
        return Response(
            {
                "code": 0,
                "data": {
                    "source_order": {"id": source.pk, "order_no": source.order_no} if source else None,
                    "recipients": [recipient_data(item) for item in recipients],
                    "gifts": gift_prices,
                    "gifting_available": license_admission == "ALLOW",
                    "gifting_unavailable_reason": (
                        "" if license_admission == "ALLOW" else "本店当前授权暂不支持新增赠礼，请联系门店管理员"
                    ),
                    "balance": wallet.balance,
                    "prepaid_balance": principal,
                    "wallet_active": wallet.is_active,
                    "coin_units_per_coin": units,
                    "commission_threshold": convert_coin_units(GIFT_COMMISSION_THRESHOLD, LEGACY_COIN_UNITS, units),
                    "default_commission_rate": GIFT_COMMISSION_RATE,
                    "max_quantity": MAX_GIFT_QUANTITY,
                },
            }
        )


class TipOrderView(APIView):
    """直接赠礼、订单赠礼和动态赠礼共用扣款和结算。"""

    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = "order_write"
    receipt_scope = "order.tip"

    @staticmethod
    def _admission_refusal():
        admission, _ = check_new_benefits("GIFTS")
        if admission == "UNKNOWN":
            return error_response(503, "LICENSE_UNAVAILABLE", "本店授权状态暂时无法核验，请稍后重试或联系门店")
        if admission != "ALLOW":
            return error_response(403, "LICENSE_GIFTS_UNAVAILABLE", "本店当前授权暂不支持新增赠礼，请联系门店管理员")

    @recover_fund_result("order.tip")
    def post(self, request, order_id=None):
        return self.send_gift(request, order_id)

    def send_gift(self, request, order_id=None, *, feed_publication=None):
        denied = self._admission_refusal()
        if denied is not None:
            return denied
        if order_id is None and request.account.account_type == ClubAccount.AccountType.BOSS:
            closure_denied = closure_refusal_response(current_store())
            if closure_denied is not None:
                return closure_denied
        if "items" in request.data:
            return send_basket(self, request, order_id=order_id)
        return self.create_one(request, order_id, feed_publication=feed_publication)

    def create_one(self, request, order_id=None, *, book_admitted=False, feed_publication=None):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return error_from_status(403, "仅老板可以赠送礼物")
        try:
            gift_service_id = positive_id(request.data.get("gift_service_id"), "礼物")
        except rest_serializers.ValidationError as exc:
            return error_from_status(400, str(exc.detail[0]))
        quantity = request.data.get("quantity", 1)
        if type(quantity) is not int or not 1 <= quantity <= MAX_GIFT_QUANTITY:
            return error_from_status(400, f"赠送数量须为 1–{MAX_GIFT_QUANTITY} 的整数")

        trace_id = new_trace_id()
        # 只读探测重放：首单成功后余额已扣，重放会先撞「余额不足」返回 400，
        # 把「上一单其实已经下成功了」这个真实原因盖掉。先明确回 409。
        replayed, replay_reason = peek_fund_write(
            account=request.account,
            request_id=request.data.get("client_request_id"),
        )
        if replayed:
            log_money_event(
                "order.tip.duplicate",
                account_id=request.account.pk,
                trace_id=trace_id,
                idempotent_hit=True,
                reason=replay_reason,
            )
            return error_from_status(409, replay_reason)

        selected_id = (
            feed_publication.approval.review.author_id
            if feed_publication is not None
            else request.data.get("provider_id")
        )
        lifecycle_participants = None
        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            if feed_publication is not None:
                lifecycle_participants = (feed_publication.approval.review.author, None)
            elif isinstance(request, LineRequest):
                lifecycle_participants = request.lifecycle_participants
                if lifecycle_participants is None:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请联系客服")
            else:
                try:
                    lifecycle_participants = participants(request, order_id)
                except rest_serializers.ValidationError as exc:
                    return error_from_status(400, str(exc.detail[0]))

        if feed_publication is not None:
            ensure_provider_dispatch_locks([selected_id], include_capacity=False)
        with transaction.atomic():
            if not book_admitted:
                admit_wallet_write()
            if lifecycle_participants and not isinstance(request, LineRequest):
                try:
                    active = lock_and_check(*lifecycle_participants)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请联系客服")
                if not active:
                    return error_from_status(409, "收礼陪玩状态已变化，请重新选择")
            if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
                lock_payment_refund_events()
            if feed_publication is not None:
                lock_order_money()
            try:
                # A source-order refund uses order -> money mutex -> wallets.
                # Gifting follows that direction so neither can hold the
                # buyer wallet while waiting for the other's source order.
                source_order, recipients = gift_context(request, order_id=order_id, provider_id=selected_id, lock=True)
                gift_catalog = (
                    ServiceItem.objects.select_for_update()
                    .select_related("service_category")
                    .filter(
                        is_active=True,
                        service_category__is_active=True,
                        service_category__is_gift=True,
                        purchase_mode="DIRECT",
                        is_addon=False,
                        gameplay__isnull=True,
                    )
                )
                if feed_publication is None:
                    lock_order_money()
                else:
                    # Skill edits and transfers lock catalog rows before the provider mutex.
                    gift_service = gift_catalog.get(pk=gift_service_id)
                    lock_provider_dispatch([selected_id], include_capacity=False)
                # Retirement and recharge lock this wallet before the buyer account.
                # A missing wallet or legacy binding must not write an account FK before rechecking the publication.
                customer_wallet = get_wallet(
                    user=request.legacy_user,
                    account=request.account,
                    for_update=True,
                    create=feed_publication is None,
                    bind_missing=feed_publication is None,
                )
                if feed_publication is None:
                    gift_service = gift_catalog.get(pk=gift_service_id)
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, str(exc.detail[0]))
            except ServiceItem.DoesNotExist:
                return error_from_status(400, "礼物不存在或已下架")
            if not gift_available(gift_service):
                return error_from_status(400, "该限定礼物不在售卖时间内或价格未符合起步价")
            try:
                title = naming_title(request.data.get("naming_title", ""), required=gift_service.gift_naming_days > 0)
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, str(exc.detail[0]))
            if selected_id is None and len(recipients) > 1:
                return error_from_status(400, "请选择本次服务的收礼陪玩")
            profile = (
                next((item for item in recipients if item.account_id == int(selected_id)), recipients[0])
                if selected_id is not None
                else recipients[0]
            )
            if lifecycle_participants and profile.account_id != lifecycle_participants[0].pk:
                return error_from_status(409, "收礼陪玩已变化，请重新选择")
            if deficit_protected():
                # Deposit-refund applications lock the profile before its provider account.
                profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            if feed_publication is not None:
                feed_publication = _lock_visible_publication(request.account, feed_publication.pk)
                review = feed_publication.approval.review
                if request.data["published_version"] != review.draft_version:
                    return error_response(409, "PROVIDER_FEED_VERSION_CHANGED", "动态发布版本已变化，请刷新后重试")
                try:
                    _, current_recipients = gift_context(request, provider_id=review.author_id)
                except rest_serializers.ValidationError as exc:
                    return error_from_status(400, str(exc.detail[0]))
                current_profile = current_recipients[0]
                if profile.pk != current_profile.pk or selected_id != current_profile.account_id:
                    return error_from_status(409, "收礼陪玩已变化，请重新选择")
                profile = current_profile
                if customer_wallet is None:
                    return error_from_status(400, f"{current_currency_name()}不足，请联系企业微信客服充值")
                if customer_wallet.account_id is None or customer_wallet.user_id is None:
                    customer_wallet = get_wallet(
                        user=request.legacy_user, account=request.account, for_update=True, create=False
                    )
            provider, provider_account = profile.user, profile.account
            amount = gift_service.price * quantity
            if not 0 < amount <= MAX_LEDGER_AMOUNT:
                return error_from_status(400, "礼物总金额超出支持范围")
            units = customer_wallet.coin_units_per_coin
            submitted_units = request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS)
            if type(submitted_units) is not int or submitted_units != units:
                return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
            wallet_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
            expected_amount = request.data.get("expected_amount")
            if expected_amount is not None or units != LEGACY_COIN_UNITS:
                if isinstance(expected_amount, bool) or not isinstance(expected_amount, int) or expected_amount < 0:
                    return error_from_status(400, "礼物确认金额无效")
                if expected_amount != wallet_amount:
                    return error_response(409, "PRICE_CHANGED", "礼物价格已变化，请刷新后重新确认")
            if not customer_wallet.is_active:
                return error_from_status(403, "钱包不可用")
            if customer_wallet.balance < wallet_amount:
                return error_from_status(400, f"{current_currency_name()}不足，请联系企业微信客服充值")
            if wallet_funding_parts(customer_wallet)["prepaid_balance"] < wallet_amount:
                return error_from_status(400, "本金余额不足，礼物只能使用本金支付")

            commission_rate = gift_commission_rate(gift_service, amount)
            # Referral commission applies to service orders only.  A gift is
            # an independent order and its entire platform cut stays with the store.
            split = compute_split(amount, commission_rate)
            posting = split if units == LEGACY_COIN_UNITS else compute_split(wallet_amount, commission_rate)
            if units != LEGACY_COIN_UNITS:
                gaps = RefundDepositDeficit.objects.filter(
                    Q(account=provider_account) | Q(profile=profile), remaining__gt=0
                )
                if gaps.exists() and (
                    not deficit_enabled()
                    or profile.deposit_mode != "CASH"
                    or gaps.exclude(source_kind="DIRECT", profile=profile, account=provider_account).exists()
                ):
                    return error_from_status(409, "收礼陪玩的收益补押金待核对")
            provider_wallet = get_wallet(user=provider, account=provider_account, for_update=True)
            if provider_wallet.coin_units_per_coin != units:
                return error_response(409, "WALLET_UNIT_CHANGED", "收礼陪玩钱包单位待核对")
            if not provider_wallet.is_active:
                return error_from_status(400, "收礼陪玩钱包不可用")
            if provider_wallet.balance + posting.provider_income > coin_amount_limit(units):
                return error_from_status(400, "收礼陪玩余额超出支持范围，请联系客服")
            if provider_wallet.frozen_amount + posting.provider_income > coin_amount_limit(units):
                return error_from_status(400, "收礼陪玩冻结余额超出支持范围，请联系客服")

            # 资金守恒闸门：礼物单同样必须满足
            # 陪玩实得 + 推荐分佣 + 平台留存 <= 老板实付。
            # 必须在建单之前校验 —— 视图里的 `return` 会让 atomic 正常提交，
            # 建完单再返回 400 会留下一张没付过钱的「已完成」礼物单。
            try:
                assert_order_conserved(
                    wallet_amount,
                    [posting.provider_income],
                    posting.inviter_commission,
                    posting.shop_income,
                )
            except SettlementError as exc:
                return error_from_status(400, str(exc))

            # 校验全部通过后再占幂等键：连点两次只会送出一份礼物。
            # （校验失败的 `return` 会正常提交事务，提前占键会误伤合法重试。）
            fingerprint = f"{order_id}|{provider_account.pk}|{gift_service_id}|{quantity}|{wallet_amount}"
            if units != LEGACY_COIN_UNITS:
                fingerprint = f"{fingerprint}|{units}"
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=request.data.get("client_request_id"),
                scope=self.receipt_scope,
                fingerprint=fingerprint,
            )
            if not allowed:
                log_money_event(
                    "order.tip.duplicate",
                    account_id=request.account.pk,
                    order_id=order_id,
                    trace_id=trace_id,
                    idempotent_hit=True,
                    reason=reason,
                )
                return error_from_status(409, reason)

            operation_config()
            gift_vip_enabled = ClubOperationConfig.objects.select_for_update().get(pk=1).vip_enabled
            if certificate_enforcement_enabled():
                denied = self._admission_refusal()
                if denied is not None:
                    transaction.set_rollback(True)
                    return denied
            if units != LEGACY_COIN_UNITS:
                now = require_clock().at
            else:
                now = timezone.now()
            # 礼物单必须和普通订单一样写全 account 维度。
            # 历史实现只写了 legacy user 外键，导致后台按 account 统计
            # （陪玩收益榜、老板消费榜、邀请人分佣报表）整批漏掉打赏流水 ——
            # 钱确实到账了，报表上却查无此单。
            gift_order = Order.objects.create(
                customer=request.legacy_user,
                customer_account=request.account,
                provider=provider,
                provider_account=provider_account,
                service=gift_service,
                gift_provider_business_cycle=(
                    lifecycle_participants[0].business_cycle
                    if lifecycle_participants
                    else provider_account.business_cycle
                ),
                source_order=source_order,
                support_contact=source_order.support_contact if source_order else None,
                amount=amount,
                original_amount=amount,
                game_rounds=quantity,
                status=Order.Status.COMPLETED,
                payment_status=Order.PaymentStatus.PAID,
                gift_vip_enabled_snapshot=gift_vip_enabled,
                completed_at=now,
                settlement_mode=Order.SettlementMode.COMPLETION,
                settled_at=now,
                remark=f"赠送给{profile.display_name or provider.nickname or provider.username}，共 {quantity} 件",
                provider_name_snapshot=profile.display_name or provider.nickname or provider.username,
                commission_rate=split.commission_rate,
                provider_income=split.provider_income,
                inviter_commission=split.inviter_commission,
                shop_income=split.shop_income,
            )

            customer_before = customer_wallet.balance
            allocate_order_points(gift_order, customer_wallet, customer_before, principal_only=True, units=units)
            if units == LEGACY_COIN_UNITS:
                award_order_points(gift_order)
            award_gift_benefits(gift_order)
            grant_gift_naming(gift_order, title)
            customer_wallet.balance -= wallet_amount
            customer_wallet.save(update_fields=["balance"])
            gift_payment = Transaction.objects.create(
                wallet=customer_wallet,
                order=gift_order,
                amount=-wallet_amount,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.GIFT,
                balance_before=customer_before,
                balance_after=customer_wallet.balance,
                remark=f"礼物打赏：{gift_service.name}",
            )
            if units != LEGACY_COIN_UNITS:
                award_order_points(gift_order)
            confirm_gift_vip_consumption(gift_order)
            provider_before = provider_wallet.balance
            provider_wallet.balance += posting.provider_income
            provider_wallet.save(update_fields=["balance"])
            gift_income = Transaction.objects.create(
                wallet=provider_wallet,
                order=gift_order,
                amount=posting.provider_income,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.GIFT,
                balance_before=provider_before,
                balance_after=provider_wallet.balance,
                remark=f"收到礼物：{gift_service.name}",
            )
            try:
                hold_gift_income(
                    gift_income,
                    paid_at=now,
                    aftersale_hours=gift_order.gift_aftersale_hours,
                    freeze_hours=gift_order.gift_freeze_hours,
                )
            except ClockUnavailable as exc:
                if units == LEGACY_COIN_UNITS:
                    raise
                transaction.set_rollback(True)
                return error_from_status(503, str(exc))
            except (ClockConflict, ValueError, rest_serializers.ValidationError) as exc:
                if units == LEGACY_COIN_UNITS:
                    raise
                transaction.set_rollback(True)
                return error_from_status(409, str(exc))
            changed_wallets = [customer_wallet, provider_wallet]
            if posting.shop_income:
                platform_wallet = get_platform_wallet(for_update=True)
                if platform_wallet.coin_units_per_coin != units or (
                    units != LEGACY_COIN_UNITS
                    and (
                        not platform_wallet.is_active
                        or platform_wallet.balance + posting.shop_income > coin_amount_limit(units)
                    )
                ):
                    transaction.set_rollback(True)
                    return error_from_status(409, "门店钱包单位或余额范围待核对")
                platform_before = platform_wallet.balance
                platform_wallet.balance += posting.shop_income
                platform_wallet.save(update_fields=["balance"])
                Transaction.objects.create(
                    wallet=platform_wallet,
                    order=gift_order,
                    amount=posting.shop_income,
                    coin_units_per_coin=units,
                    tx_type=Transaction.TxType.SHOP_INCOME,
                    balance_before=platform_before,
                    balance_after=platform_wallet.balance,
                    remark=f"礼物平台收入：{gift_order.order_no}",
                )
                changed_wallets.append(platform_wallet)
            for event, ledger in (("order.tip.pay", gift_payment), ("order.tip.income", gift_income)):
                record_money = partial(
                    log_money_event,
                    event,
                    account_id=ledger.wallet.account_id,
                    user_id=ledger.wallet.user_id,
                    order_no=gift_order.order_no,
                    order_id=gift_order.pk,
                    tx_type=ledger.tx_type,
                    amount=ledger.amount,
                    coin_units_per_coin=units,
                    balance_before=ledger.balance_before,
                    balance_after=ledger.balance_after,
                    trace_id=trace_id,
                )
                if units != LEGACY_COIN_UNITS:
                    transaction.on_commit(record_money, robust=True)
                else:
                    record_money()
            for wallet in {wallet.pk: wallet for wallet in changed_wallets}.values():
                transaction.on_commit(lambda wallet=wallet: notify_wallet_update(wallet))
            log_only(
                gift_order,
                action=OrderStatusLog.Action.CREATE,
                operator=request.legacy_user,
                reason=f"完成订单赠礼，来源订单 {source_order.order_no}" if source_order else "老板直接赠礼",
            )
            gift_preview = f"{request.account.nickname or getattr(request.legacy_user, 'nickname', '') or '老板'}送给你「{gift_service.name}」×{quantity}"
            if gift_notice_enabled():
                record_gift_notice(gift_order, gift_payment, gift_income, preview=gift_preview)
            data = OrderSerializer(gift_order, context={"request": request}).data
            if feed_publication is not None:
                ProviderFeedGift.objects.create(order=gift_order, publication=feed_publication)
                data["source_publication"] = {
                    "id": feed_publication.pk,
                    "published_version": feed_publication.approval.review.draft_version,
                }
            if units != LEGACY_COIN_UNITS or feed_publication is not None:
                data["gift_payment"] = {"amount": wallet_amount, "coin_units_per_coin": units}
            result = fund_success(request, self.receipt_scope, msg="礼物已送达", data=data)

        if not gift_notice_enabled():
            guarded = getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False)
            gift_cycle = gift_order.gift_provider_business_cycle
            if guarded and not gift_cycle:
                logging.getLogger(__name__).warning("赠礼通知原周期待核对 order=%s", gift_order.pk)
            else:
                transaction.on_commit(
                    lambda: _push_message_safe(
                        recipient_id=provider.id,
                        recipient_account_id=provider_account.pk,
                        title="收到老板礼物",
                        preview=gift_preview,
                        msg_type="PROMOTION",
                        related_order_id=gift_order.id,
                        recipient_business_cycle=gift_cycle,
                        require_cycle=guarded,
                    )
                )
        transaction.on_commit(lambda: notify_order_update(gift_order))
        return result


class GrabOrderView(APIView):
    throttle_classes = [OrderTrafficThrottle]
    traffic_action = "grab"
    throttle_scope = "order_write"
    permission_classes = [IsClubAccountAuthenticated]

    @grab_receipt
    def post(self, request, order_id):
        if applies(order_id):
            return submit(request, order_id)
        if Order.objects.filter(pk=order_id, requires_boss_selection=True).exists():
            return ApplyOrderView().post(request, order_id)
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅大神用户可接单")

        # The old direct grab would assign the first caller, bypassing the
        # ordered window. An unsnapshotted paid order remains cancellable by
        # its owner, but must not be falsely assigned without a round.
        if Order.objects.filter(
            pk=order_id,
            status=Order.Status.PENDING,
            payment_status=Order.PaymentStatus.PAID,
            provider__isnull=True,
            provider_account__isnull=True,
            requires_boss_selection=False,
            source_order__isnull=True,
            is_gift_snapshot=False,
            required_provider_count=1,
            escort_mode=Order.EscortMode.SINGLE,
        ).exists():
            # A concurrent opening may have committed after the route read.
            # The timed receipt must start outside the legacy transaction.
            if not transaction.get_connection().in_atomic_block and applies(order_id):
                return submit(request, order_id)
            return error_from_status(503, "抢单暂不可用，请联系客服核对订单")

        try:
            escort_profile = request.account.escort_profile
        except EscortProfile.DoesNotExist:
            return error_from_status(403, "当前账号未创建大神资料，无法接单")
        reason = escort_profile.order_acceptance_error(allow_refund_recovery=True)
        if reason:
            return error_from_status(400, reason)

        active_count = count_capacity_orders(request.account)
        capacity_limit = current_capacity_limit()
        if active_count >= capacity_limit:
            return error_from_status(400, f"最多同时进行 {capacity_limit} 单，请完成当前订单后再接单")

        ensure_provider_dispatch_locks([request.account.pk])

        def pre_check(order):
            if (
                order.dispatch_route != Order.DispatchRoute.PUBLIC
                and not OrderGrabPoolSnapshot.objects.filter(order=order).exists()
            ):
                raise IllegalTransitionError("该订单由客服派单")
            if order.provider_account_id is not None or order.provider_id is not None:
                raise IllegalTransitionError("订单已被其他大神接单")
            if required_team_size(order) != 1:
                raise IllegalTransitionError("双陪套餐须两名陪玩组队报名，不能单人直接抢单")
            if order.escort_mode != Order.EscortMode.SINGLE or order.source_order_id or order.is_gift_snapshot:
                raise IllegalTransitionError("该订单不能进入公共抢单流程")
            if order.payment_status != Order.PaymentStatus.PAID:
                raise IllegalTransitionError("订单未支付，不能接单")
            current_profile = EscortProfile.objects.select_related("account", "user", "level").get(pk=escort_profile.pk)
            reason = acceptance_error(current_profile, order, allow_refund_recovery=True)
            if reason:
                raise IllegalTransitionError(reason)
            if order.auto_cancel_at and order.auto_cancel_at <= timezone.now():
                raise IllegalTransitionError("订单已超时，请刷新抢单池")
            try:
                visible_at = order_visibility_time(order, current_profile)
            except ValueError as exc:
                raise IllegalTransitionError(str(exc)) from exc
            if timezone.now() < visible_at:
                remaining = max(1, int((visible_at - timezone.now()).total_seconds()) + 1)
                raise IllegalTransitionError(f"当前通行证需等待 {remaining} 秒后才能抢此单")
            # 二次校验并发上限，规避拉取抢单池到点击抢单之间的间隙
            capacity_limit = current_capacity_limit()
            if count_capacity_orders(request.account) >= capacity_limit:
                raise IllegalTransitionError(f"最多同时进行 {capacity_limit} 单，请完成当前订单后再接单")

        def side_effect(order):
            order.provider = request.legacy_user
            order.provider_account = request.account
            order.provider_name_snapshot = (
                escort_profile.display_name
                or request.account.nickname
                or request.legacy_user.nickname
                or request.legacy_user.username
            )
            sync_single_provider_share(order)
            if recovery_grab_enabled():
                try:
                    reserve(escort_profile, order)
                except ValueError as exc:
                    raise IllegalTransitionError(str(exc)) from exc
            # BUSY 表示已有履约中的订单；并发上限由名额计数独立控制。
            mark_escort_busy(
                provider_ids=[request.legacy_user.id],
                account_ids=[request.account.pk],
            )

        try:
            order = transition(
                order_id,
                Order.Status.GRABBED,
                operator=request.legacy_user,
                operator_account=request.account,
                pre_check=pre_check,
                side_effect=side_effect,
                dispatch_account_ids=[request.account.pk],
                update_fields=["provider", "provider_account", "provider_name_snapshot"],
            )
        except Order.DoesNotExist:
            return error_from_status(404, "订单不存在")
        except IllegalTransitionError as exc:
            return error_from_status(400, str(exc) or "当前订单状态不允许接单")

        transaction.on_commit(lambda: notify_order_update(order))

        display_name = provider_display_name(order.provider_name_snapshot) or "大神"
        transaction.on_commit(
            lambda display_name=display_name: _push_message_safe(
                recipient_id=order.customer_id,
                recipient_account_id=order.customer_account_id,
                title="大神已接单",
                preview=f"{display_name}接单了你的「{order.service_name_snapshot}」",
                msg_type="ORDER",
                related_order_id=order.id,
            )
        )

        return Response(
            {
                "code": 0,
                "msg": "接单成功",
                "data": OrderSerializer(order, context={"request": request}).data,
            }
        )


class StartOrderServiceView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @fulfillment_receipt("start", "entry_image")
    def post(self, request, order_id):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅大神用户可开始服务")

        entry_image = request.FILES.get("entry_image")
        if settings.REQUIRE_ORDER_EVIDENCE_IMAGES and not entry_image:
            return error_from_status(400, "请上传入队截图")
        if entry_image:
            try:
                rest_serializers.ImageField().run_validation(entry_image)
            except (rest_serializers.ValidationError, DjangoValidationError):
                return error_from_status(400, "入队截图必须为有效图片")

        if Order.objects.filter(pk=order_id, escort_mode="DOUBLE", requires_boss_selection=True).exists():
            return submit_team_evidence(request, order_id, "entry_image", entry_image)

        # Serialize a booking starting with new claims on this provider's
        # capacity. Starting the confirmed booking itself is never refused
        # just because the ordinary capacity limit is already reached.
        ensure_provider_dispatch_locks([request.account.pk])

        def pre_check(order):
            # The team workflow may be enabled after the initial routing read
            # but before transition() obtains this order's row lock.
            if order.escort_mode == Order.EscortMode.DOUBLE and order.requires_boss_selection:
                raise IllegalTransitionError("双陪凭证流程已更新，请刷新后分别提交入队截图")
            if not owns_order_party(order, request, "provider"):
                raise IllegalTransitionError("仅订单关联的大神可开始服务")
            if not report_order_cycle_matches(order, request.account):
                raise IllegalTransitionError("订单陪玩所属周期待核对，请联系客服")
            if request.legacy_user is None:
                raise IllegalTransitionError("陪玩账号缺少关联档案，请联系客服核对")
            if order.payment_status != Order.PaymentStatus.PAID:
                raise IllegalTransitionError("订单未支付，不能开始服务")

        def side_effect(order):
            # 开始服务落库入队截图：为该订单+陪玩建立/更新报单草稿。
            snapshot = None
            if needs_integrated_processing(order):
                try:
                    snapshot = verified_report_snapshot(order, request.account.pk, request.legacy_user.pk)
                except PointsFundingPlanError as exc:
                    raise IllegalTransitionError("积分订单报单或收益快照待核对") from exc
            report, _ = ProviderReport.objects.get_or_create(
                provider=request.legacy_user,
                order=order,
                defaults={
                    "provider_account": request.account,
                    "game_name": order.service_name_snapshot or (order.service.name if order.service_id else ""),
                    "description": order.remark,
                    "amount": snapshot.incoming_basis if snapshot else order.amount,
                    **({"commission_rate": snapshot.commission_rate} if snapshot else {}),
                    "status": ProviderReport.Status.DRAFT,
                },
            )
            if snapshot and (
                report.provider_account_id != request.account.pk
                or report.amount != snapshot.incoming_basis
                or report.commission_rate != snapshot.commission_rate
            ):
                raise IllegalTransitionError("积分订单报单归属或金额待核对")
            if entry_image:
                report.entry_image = entry_image
                report.save(update_fields=["entry_image", "updated_at"])

        def start_transition():
            return transition(
                order_id,
                Order.Status.IN_SERVICE,
                operator=request.legacy_user,
                operator_account=request.account,
                pre_check=pre_check,
                side_effect=side_effect,
                dispatch_account_ids=[request.account.pk],
            )

        try:
            candidate = Order.objects.filter(pk=order_id).first()
            if (
                candidate
                and getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True
                and needs_integrated_processing(candidate)
            ):
                with transaction.atomic(), service_order(order_id, phase="report"):
                    order = start_transition()
            else:
                order = start_transition()
        except Order.DoesNotExist:
            return error_from_status(404, "订单不存在")
        except IllegalTransitionError as exc:
            return error_from_status(400, str(exc) or "当前订单状态不允许开始服务")

        transaction.on_commit(lambda: notify_order_update(order))

        return Response(
            {
                "code": 0,
                "msg": "订单已进入服务中",
                "data": OrderSerializer(order, context={"request": request}).data,
            }
        )


class CompleteOrderView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @fulfillment_receipt("complete", "completion_image")
    def post(self, request, order_id):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅大神用户可完成订单")

        # Room orders use this endpoint only to collect each provider's
        # fulfilment evidence. Boss confirmation remains a separate transition.
        room_order = Order.objects.filter(pk=order_id, room_required_snapshot=True).first()
        if room_order:
            if message_role(room_order, request.account) != "PROVIDER":
                return error_from_status(404, "订单不存在")
            if not getattr(settings, "ROOM_COMPLETION_REVIEW_ENABLED", False):
                return error_from_status(409, "房间订单需经客服核实并由老板确认，结单流程尚未开放")

        completion_image = request.FILES.get("completion_image")
        if settings.REQUIRE_ORDER_EVIDENCE_IMAGES and not completion_image:
            return error_from_status(400, "请上传结单截图")
        if completion_image:
            try:
                rest_serializers.ImageField().run_validation(completion_image)
            except (rest_serializers.ValidationError, DjangoValidationError):
                return error_from_status(400, "结单截图必须为有效图片")

        if Order.objects.filter(pk=order_id, escort_mode="DOUBLE", requires_boss_selection=True).exists():
            return submit_team_evidence(request, order_id, "completion_image", completion_image)

        def pre_check(order):
            if not owns_order_party(order, request, "provider"):
                raise IllegalTransitionError("仅订单关联的大神可完成订单")
            if not report_order_cycle_matches(order, request.account):
                raise IllegalTransitionError("订单陪玩所属周期待核对，请联系客服")
            if pending_transfer_segments(order, account_id=request.account.pk).exists():
                raise IllegalTransitionError("请先确认本次转入并提交入队凭证")
            if request.legacy_user is None:
                raise IllegalTransitionError("陪玩账号缺少关联档案，请联系客服核对")
            if order.payment_status != Order.PaymentStatus.PAID:
                raise IllegalTransitionError("订单未支付，不能完成订单")
            if negotiated_aftersale_blocks_completion(order):
                raise IllegalTransitionError("售后处理中，暂不能结单，请等待客服处理")

        def side_effect(order):
            # 顺序很关键：先把结单截图落库，再结算。
            # settle_order 里的凭证闸门查的就是这张报单，若先结算后存图，
            # 陪玩每次点「完成」都会因为「缺结单截图」被自己刚上传的图卡住。
            if (
                needs_integrated_processing(order)
                and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            ):
                try:
                    if uses_native_payment(order):
                        build_segment_settlement_plan(order)
                    else:
                        plan_points_transfer(order.pk)
                except (PointsFundingPlanError, SettlementError) as exc:
                    raise IllegalTransitionError("积分转单履约和资金凭证待核对") from exc
                if completion_image:
                    completion_evidence(order, request.account.pk, completion_image)
                return
            snapshot = None
            if needs_integrated_processing(order):
                try:
                    snapshot = verified_report_snapshot(order, request.account.pk, request.legacy_user.pk)
                except PointsFundingPlanError as exc:
                    raise IllegalTransitionError("积分订单报单或收益快照待核对") from exc
            report, _ = ProviderReport.objects.get_or_create(
                provider=request.legacy_user,
                order=order,
                defaults={
                    "provider_account": request.account,
                    "game_name": order.service_name_snapshot or (order.service.name if order.service_id else ""),
                    "description": order.remark,
                    "amount": snapshot.incoming_basis if snapshot else order.amount,
                    **({"commission_rate": snapshot.commission_rate} if snapshot else {}),
                    "status": ProviderReport.Status.DRAFT,
                },
            )
            if snapshot and (
                report.provider_account_id != request.account.pk
                or report.amount != snapshot.incoming_basis
                or report.commission_rate != snapshot.commission_rate
            ):
                raise IllegalTransitionError("积分订单报单归属或金额待核对")
            if room_order and report.status not in (ProviderReport.Status.DRAFT, ProviderReport.Status.REJECTED):
                raise IllegalTransitionError("当前报单不可修改结单凭证")
            if completion_image:
                report.completion_image = completion_image
            # 完成履约生成待提交草稿；新订单在全体报单通过后结算。
            report.status = ProviderReport.Status.DRAFT
            report.save(
                update_fields=[
                    *(["completion_image"] if completion_image else []),
                    "status",
                    "updated_at",
                ]
            )
            if completion_image:
                completion_evidence(order, request.account.pk, report.completion_image.name)

        def finish_order(order):
            apply_locked(order, operator=request.legacy_user, actor=request.account)
            apply_rounds(order, operator=request.legacy_user, actor=request.account)
            side_effect(order)
            complete_fulfillment(order, operator=request.legacy_user, operator_account=request.account)

        try:
            if room_order:
                with transaction.atomic(), ExitStack() as scopes:
                    order = Order.objects.select_for_update().get(pk=order_id)
                    if (
                        order.room_required_snapshot is not True
                        or order.status != Order.Status.IN_SERVICE
                        or message_role(order, request.account) != "PROVIDER"
                    ):
                        raise IllegalTransitionError("房间订单状态或参与人已变化")
                    if order.room.completion_requests.filter(
                        status="VERIFIED", confirmation__status__in=["RUNNING", "PAUSED"]
                    ).exists():
                        raise IllegalTransitionError("结单申请已核实，凭证不能再修改")
                    pre_check(order)
                    order = enter_points_report_scope(
                        scopes, order, include_untransferred=order.payment_status == Order.PaymentStatus.PAID
                    )
                    side_effect(order)
                    personal_completion(order, request.account.pk)
                    transaction.on_commit(lambda: notify_order_update(order))
                return Response(
                    {
                        "code": 0,
                        "msg": "结单凭证已保存，请继续提交房间结单申请",
                        "data": OrderSerializer(order, context={"request": request}).data,
                    }
                )
            with transaction.atomic(), ExitStack() as scopes:

                def check_completion(order):
                    pre_check(order)
                    enter_points_report_scope(
                        scopes, order, include_untransferred=order.payment_status == Order.PaymentStatus.PAID
                    )

                order = transition(
                    order_id,
                    Order.Status.COMPLETED,
                    operator=request.legacy_user,
                    operator_account=request.account,
                    pre_check=check_completion,
                    side_effect=finish_order,
                    customer_completion_notice=True,
                )
        except Order.DoesNotExist:
            return error_from_status(404, "订单不存在")
        except IllegalTransitionError as exc:
            return error_from_status(400, str(exc) or "当前订单状态不允许完成")
        except SettlementError as exc:
            # 分账超额已被闸门阻断，整笔事务回滚，订单保持服务中待人工核对
            return error_from_status(400, f"{exc}，请联系客服核对分账")
        except WalletAddressingError as exc:
            return error_from_status(400, f"钱包数据异常：{exc}")

        transaction.on_commit(lambda: notify_order_update(order))

        return Response(
            {
                "code": 0,
                "msg": "订单已完成",
                "data": OrderSerializer(order, context={"request": request}).data,
            }
        )


class CancelOrderView(APIView):
    """客户主动取消未接单订单（仅 PENDING 状态可取消，全额退款）"""

    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, order_id):
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        raw_reason = request.data.get("reason")
        reason = raw_reason.strip()[:255] if isinstance(raw_reason, str) else ""
        precise_staff_grab = Order.objects.filter(
            pk=order_id, customer_account_id=request.account.pk, funding_terms__has_key=VERSION_KEY
        ).exists()
        key = (
            request_key(request)
            if (book_enabled or precise_staff_grab) and request.account.account_type == ClubAccount.AccountType.BOSS
            else ""
        )
        replay = recover_cancellation(request, order_id, key, reason)
        if replay is not None:
            return replay
        replay = replay_cancellation(request, order_id)
        if replay is not None:
            return replay
        if applies(order_id):
            return cancel(request, order_id)
        if team_applies(order_id):
            return team_cancel(request, order_id)
        if OrderGrabPoolOpeningIntent.objects.filter(
            order_id=order_id, state="REVIEW", order__grab_pool_snapshot__isnull=True
        ).exists():
            return request_cancellation(request, order_id, request_key=request.data.get("client_request_id"))
        if raw_reason is not None and not isinstance(raw_reason, str):
            return error_from_status(400, "取消原因必须为文本")
        external = book_enabled and DirectPaymentIntent.objects.filter(order_id=order_id).exists()
        refund_fact = {}
        stored_response = None
        record_receipt = False

        class GrabCancellationReroute(Exception):
            def __init__(self, route):
                self.route = route

        def pre_check(order):
            if request.account.account_type != ClubAccount.AccountType.BOSS or not owns_order_party(
                order, request, "customer"
            ):
                raise IllegalTransitionError("仅订单所属客户可取消")
            if (
                (book_enabled or marked(order))
                and order.customer_account_id
                and not current_owner(request.account, order)
            ):
                raise IllegalTransitionError("老板门店账号或订单周期已变化，请重新登录")
            if external and not DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
                raise IllegalTransitionError("订单原付款渠道待核对")
            if order.status != Order.Status.PENDING:
                raise IllegalTransitionError("订单已被接单，无法取消")
            # The opening worker uses this same order lock. Its round may have
            # committed after the initial unlocked route check above.
            if applies(order.pk):
                raise GrabCancellationReroute("single")
            if team_applies(order.pk):
                raise GrabCancellationReroute("team")
            if OrderGrabReviewCancellation.objects.select_for_update().filter(order=order, status="PENDING").exists():
                raise GrabCancellationReroute("review")
            if OrderGrabPoolOpeningIntent.objects.filter(
                order=order, state="REVIEW", order__grab_pool_snapshot__isnull=True
            ).exists():
                raise GrabCancellationReroute("review")
            require_cancel_channel_confirmation(order)

        def side_effect(order):
            points_paid = needs_integrated_processing(order)
            if points_paid:
                refund_fact["refund"] = refund_customer_cancel_locked(
                    order, operator=request.legacy_user, operator_account=request.account
                )
                order._points_cancel_refunded = True
            elif record_receipt:

                def claim_receipt():
                    if not current_owner(request.account, order):
                        raise IllegalTransitionError("老板门店账号或订单周期已变化，请重新登录")
                    if not claim_fund_write(account=request.account, request_id=key, scope=SCOPE)[0]:
                        raise CancellationReceiptConflict()

                refund_fact["refund"] = _refund_to_customer(
                    order,
                    reason=REFUND_REASON,
                    client_request_id=key,
                    operator=request.legacy_user,
                    operator_account=request.account,
                    before_post=claim_receipt,
                    staff_grab_before_open=marked(order),
                )
            else:
                refund_fact["refund"] = _refund_to_customer(order, reason=REFUND_REASON)
            order.cancel_reason = reason or "客户取消"

        try:
            with transaction.atomic(), ExitStack() as stack:
                if book_enabled and not external:
                    admit_wallet_write()
                if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
                    lock_payment_refund_events()
                locked = Order.objects.select_for_update().get(pk=order_id)
                pre_check(locked)
                if marked(locked) and not key:
                    return error_from_status(400, "请提交原取消操作编号")
                record_receipt = bool(
                    key and locked.payment_status == Order.PaymentStatus.PAID and supports_receipt(locked)
                )
                try:
                    _enter_assignment_scope(stack, locked)
                except ApplicationError as exc:
                    raise SettlementError(str(exc)) from exc
                order = transition(
                    order_id,
                    Order.Status.CANCELLED,
                    operator=request.legacy_user,
                    operator_account=request.account,
                    action=OrderStatusLog.Action.CANCEL,
                    reason=reason,
                    pre_check=pre_check,
                    side_effect=side_effect,
                    update_fields=["cancel_reason", "payment_status", "refunded_at"],
                )
                prepare(order, refund=refund_fact.get("refund"))
                success_msg = (
                    f"订单已取消，款项已退回{current_currency_name()}余额"
                    + ("，抵扣积分已退回" if getattr(order, "_points_cancel_refunded", False) else "")
                    if order.payment_status == Order.PaymentStatus.REFUNDED and order.amount > 0
                    else "订单已取消"
                )
                if record_receipt:
                    record_sources(order, refund_fact["refund"])
                    refund = verify_paid_cancellation(order, request.account, key, reason)
                    record_full_cancellation(order)
                    data = dict(OrderSerializer(order, context={"request": request}).data)
                    data.update(client_request_id=key, wallet_credit=wallet_credit(refund))
                    stored_response = fund_success(request, SCOPE, msg=success_msg, data=data)
        except GrabCancellationReroute as exc:
            # record_intent owns its outer transactions, so dispatch only
            # after the ordinary cancellation transaction has rolled back.
            if exc.route == "single":
                return cancel(request, order_id)
            if exc.route == "team":
                return team_cancel(request, order_id)
            return request_cancellation(request, order_id, request_key=request.data.get("client_request_id"))
        except Order.DoesNotExist:
            return error_from_status(404, "订单不存在")
        except DirectPaymentCancellationUnconfirmed as exc:
            return error_response(409, "DIRECT_PAYMENT_CANCELLATION_UNCONFIRMED", str(exc))
        except (WalletBookWritePaused, CancellationReceiptConflict):
            replay = recover_cancellation(request, order_id, key, reason)
            if replay is not None:
                return replay
            raise
        except (IllegalTransitionError, SettlementError, WalletAddressingError) as exc:
            replay = recover_cancellation(request, order_id, key, reason)
            if replay is not None:
                return replay
            return error_from_status(400, str(exc) or "当前状态不允许取消")

        transaction.on_commit(lambda: notify_order_update(order))

        # 若有陪玩抢单后又被取消（理论不会到这里，因 pre_check 限定 PENDING），仍保护性推送
        if order.provider_id:
            _push_message_safe(
                recipient_id=order.provider_id,
                title="订单已被取消",
                preview=f"你接的「{order.service_name_snapshot}」已被客户取消",
                msg_type="ORDER",
                related_order_id=order.id,
            )

        return (
            stored_response
            if stored_response is not None
            else Response(
                {
                    "code": 0,
                    "msg": success_msg,
                    "data": OrderSerializer(order, context={"request": request}).data,
                }
            )
        )


class RejectOrderView(APIView):
    """Keep the legacy endpoint safe for already installed clients."""

    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, order_id):
        # No order lookup is needed: the action is unavailable for every
        # account and state, so a stale or forged client cannot mutate a paid
        # assignment or obtain any information about someone else's order.
        return error_response(400, "ORDER_SELF_REJECTION_DISABLED", "订单已分配后不能自行拒单，请联系客服协调处理")


class RefundOrderView(APIView):
    """运营强制退款：支持 GRABBED / IN_SERVICE 状态，全额退款"""

    permission_classes = [IsClubAccountAuthenticated, HasConsolePerm]
    default_perm = "order:refund"

    from .gift_refund_lifecycle import protect_gift_refund

    @protect_gift_refund("id", protect_book=True)
    def post(self, request, order_id):
        if request.account.account_type != ClubAccount.AccountType.STAFF:
            return error_from_status(403, "仅客服可强制退款")

        reason = (request.data.get("reason") or "").strip()[:255]
        if not reason:
            return error_from_status(400, "请填写退款原因")

        try:
            order = apply_admin_refund(
                order_id,
                reason=f"{COMPAT_REASON_PREFIX}{reason}",
                operator=request.legacy_user,
                operator_account=request.account,
                plan_token=request.data.get("plan_token"),
                refund_amount=request.data.get("refund_amount"),
                client_request_id=request.data.get("client_request_id"),
                notify=False,
                refund_amount_units=request.data.get("coin_units_per_coin"),
                book_admitted=getattr(request, "_admin_refund_book_admitted", False),
                gift_direct_request=request,
            )
        except Order.DoesNotExist:
            return error_from_status(404, "订单不存在")
        except (IllegalTransitionError, SettlementError, WalletAddressingError) as exc:
            if isinstance(exc, RefundError):
                return error_response(
                           409 if exc.code in ("REFUND_PLAN_CHANGED", "REFUND_REQUEST_CONFLICT") else 400,
                           exc.code,
                           str(exc),
                           data=exc.data,
                       )
            return error_from_status(400, str(exc) or "当前状态不允许退款")

        if getattr(order, "_refund_replayed", False):
            return Response(
                {"code": 0, "msg": "退款已处理", "data": OrderSerializer(order, context={"request": request}).data}
            )
        transaction.on_commit(lambda: notify_order_update(order))

        return Response(
            {
                "code": 0,
                "msg": "订单已强制退款",
                "data": OrderSerializer(order, context={"request": request}).data,
            }
        )


class EvaluateOrderView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        serializer = CreateEvaluationSerializer(data=request.data, context={"request": request})
        if not serializer.is_valid():
            return error_from_status(400, _format_serializer_errors(serializer.errors))

        order = serializer.context["order"]
        score = serializer.validated_data["score"]
        target = serializer.validated_data["evaluation_target"]

        from .rating_aftersale_lifecycle import capture, verify

        try:
            rating_provider = capture(
                order,
                target,
                (
                    score,
                    serializer.validated_data["skill_score"],
                    serializer.validated_data["attitude_score"],
                    serializer.validated_data["communication_score"],
                ),
            )
        except ProviderLifecycleError:
            return error_from_status(409, "评价陪玩或售后来源周期待核对")

        with transaction.atomic():
            if rating_provider is not None:
                try:
                    lock_provider_operation(rating_provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请稍后重试")
            # Serialize simultaneous submissions for the same completed order.
            # Validation happens before the transaction, so another request may
            # have created the evaluation while this request was waiting.
            order = Order.objects.select_for_update().get(pk=order.pk)
            if rating_provider is not None and not verify(order, rating_provider):
                return error_from_status(409, "评价陪玩或售后来源周期待核对")
            current = next(
                (
                    item
                    for item in evaluation_targets(order)
                    if item["provider_legacy_id"] == target["provider_legacy_id"]
                    and item["provider_account_id"] == target["provider_account_id"]
                ),
                None,
            )
            if order.status != Order.Status.COMPLETED or current is None:
                return error_from_status(400, "订单或陪玩状态已变化，请刷新后重试")
            if Evaluation.objects.filter(order_id=order.pk, provider_id=current["provider_legacy_id"]).exists():
                return error_from_status(400, "该陪玩已评价，请查看订单详情")
            evaluation = Evaluation.objects.create(
                order=order,
                customer=order.customer,
                provider_id=current["provider_legacy_id"],
                customer_account=request.account,
                provider_account_id=current["provider_account_id"],
                score=score,
                skill_score=serializer.validated_data["skill_score"],
                attitude_score=serializer.validated_data["attitude_score"],
                communication_score=serializer.validated_data["communication_score"],
                content=serializer.validated_data.get("content", ""),
                is_anonymous=serializer.validated_data.get("is_anonymous", False),
            )
            register_low_rating(evaluation, order)
            # 回写陪玩师评分聚合
            refresh_escort_rating(evaluation.provider_id, provider_account_id=evaluation.provider_account_id)
            if score >= 4:
                broadcast(
                    "REVIEW",
                    f"evaluation:{evaluation.pk}",
                    account=request.account,
                    anonymous=evaluation.is_anonymous,
                    provider=current["name"],
                )
            if (
                low_rating_notice_enabled()
                and min(
                    evaluation.score, evaluation.skill_score, evaluation.attitude_score, evaluation.communication_score
                )
                <= 2
            ):
                record_low_rating_notice(evaluation, order)
            elif min(
                evaluation.score, evaluation.skill_score, evaluation.attitude_score, evaluation.communication_score
            ) > 2 and getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
                if getattr(settings, "EVALUATION_NOTICE_RECOVERY_ENABLED", False):
                    record_evaluation_notice(evaluation, order)
                else:
                    schedule_evaluation_notice(evaluation, order)
            else:
                transaction.on_commit(
                    lambda: _push_message_safe(
                        recipient_id=evaluation.provider_id,
                        recipient_account_id=evaluation.provider_account_id,
                        title="收到新的服务评价",
                        preview=f"「{order.service_name_snapshot}」收到评价，可在订单中查看并回复",
                        msg_type="ORDER",
                        related_order_id=order.pk,
                    )
                )
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=order.pk)))
            transaction.on_commit(notify_evaluation_update)

        aftersale_state = evaluation.low_rating_aftersale_state
        message = {
            "OPENED": "评价成功，已为该陪玩创建售后",
            "ATTACHED": "评价成功，已关联该陪玩的处理中售后",
            "CLOSED": "评价成功，本次未新建或重开售后",
            "EXPIRED": "评价成功，售后期已结束，本次低星不会创建售后",
            "INELIGIBLE": "评价成功，当前订单不符合创建售后的条件",
        }.get(aftersale_state, "评价成功")
        data = dict(EvaluationSerializer(evaluation).data)
        data["low_rating_aftersale_state"] = aftersale_state
        return Response({"code": 0, "msg": message, "data": data})


class ServiceEvaluationListView(APIView):
    """C 端商品详情页：某服务的评价列表 + 平均分。"""

    permission_classes = [AllowAny]

    def get(self, request, service_id):
        evaluations = (
            Evaluation.objects.filter(order__service_id=service_id, voided_at__isnull=True)
            .select_related("customer", "customer_account", "provider", "provider_account", "order")
            .prefetch_related("order__providers")
            .order_by("-created_at")
        )
        total = evaluations.count()
        avg = evaluations.aggregate(avg=Avg("score"))["avg"] or 0
        limited = evaluations[:MAX_SERVICE_EVALUATIONS]
        return Response(
            {
                "code": 0,
                "data": {
                    "list": EvaluationSerializer(limited, many=True).data,
                    "total": total,
                    "avg_score": round(float(avg), 1),
                },
            }
        )


class MyEvaluationListView(APIView):
    """陪玩端：我收到的评价列表 + 平均分。"""

    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅陪玩可查看收到的评价")
        ownership = Q(provider_account=request.account)
        if request.legacy_user is not None:
            ownership |= Q(provider_account__isnull=True, provider=request.legacy_user)
        evaluations = (
            Evaluation.objects.filter(ownership, voided_at__isnull=True)
            .select_related("customer", "customer_account", "provider", "provider_account", "order")
            .prefetch_related("order__providers")
            .order_by("-created_at", "-id")
        )
        totals = evaluations.aggregate(
            avg=Avg("score"), total=Count("id"), pending=Count("id", filter=Q(reply_content=""))
        )
        filtered = evaluations
        for field, parameter in (("order_id", "order_id"), ("id", "evaluation_id")):
            value = request.query_params.get(parameter)
            if value is not None:
                if not value.isascii() or not value.isdigit() or int(value) < 1:
                    return error_from_status(400, "评价查询参数无效")
                filtered = filtered.filter(**{field: int(value)})
        filtered_total = filtered.count() if filtered is not evaluations else totals["total"]
        page_value = request.query_params.get("page")
        page_size_value = request.query_params.get("page_size")
        page = page_size = None
        if page_value is not None or page_size_value is not None:
            page_value, page_size_value = page_value or "1", page_size_value or "20"
            if any(
                not value.isascii() or not value.isdigit() or int(value) < 1 for value in (page_value, page_size_value)
            ):
                return error_from_status(400, "分页参数无效")
            page, page_size = int(page_value), min(int(page_size_value), 100)
            filtered = filtered[(page - 1) * page_size : page * page_size]
        return Response(
            {
                "code": 0,
                "data": {
                    "list": EvaluationSerializer(filtered, many=True).data,
                    "total": totals["total"],
                    "pending_total": totals["pending"],
                    "filtered_total": filtered_total,
                    "page": page,
                    "page_size": page_size,
                    "avg_score": round(float(totals["avg"] or 0), 1),
                },
            }
        )


class ReplyEvaluationView(APIView):
    """陪玩端：回复自己收到的评价。"""

    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, evaluation_id):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, "仅被评价的陪玩可回复")
        content = request.data.get("reply_content", "")
        if not isinstance(content, str) or len(content.strip()) > 1000:
            return error_from_status(400, "回复内容须为1000字以内的文本")
        content = content.strip()
        if not content:
            return error_from_status(400, "回复内容不能为空")
        try:
            evaluation = Evaluation.objects.get(id=evaluation_id, voided_at__isnull=True)
        except Evaluation.DoesNotExist:
            return error_from_status(404, "评价不存在")
        owns_evaluation = (
            evaluation.provider_account_id == request.account.pk
            if evaluation.provider_account_id
            else (request.legacy_user is not None and evaluation.provider_id == request.legacy_user.pk)
        )
        if not owns_evaluation:
            return error_from_status(403, "仅被评价的陪玩可回复")
        version = request.data.get("reply_version")
        if not valid_reply_version(version):
            return error_from_status(400, "请刷新评价后再回复")
        with transaction.atomic():
            reply_order = Order.objects.select_for_update().get(pk=evaluation.order_id)
            if not write_reply_if_current(evaluation, content, version, "PROVIDER"):
                return error_response(409, "EVALUATION_REPLY_CONFLICT", "回复已变化，请刷新评价后核对")
            reply_preview = reply_notice_preview(evaluation)
            if reply_notice_enabled():
                record_reply_notice(evaluation, reply_order, staff=False, boss_preview=reply_preview)
            else:
                schedule_reply_notice(evaluation, reply_order, staff=False, boss_preview=reply_preview)
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=evaluation.order_id)))
            transaction.on_commit(notify_evaluation_update)
        return Response(
            {
                "code": 0,
                "msg": "回复成功",
                "data": EvaluationSerializer(evaluation).data,
            }
        )


class AssignOrderView(APIView):
    """Customer-service new orders are allocated through the grab pool."""

    permission_classes = [IsClubAccountAuthenticated, HasConsolePerm]
    default_perm = "order:dispatch"

    def post(self, request, order_id):
        if not Order.objects.filter(pk=order_id).exists():
            return error_from_status(404, "订单不存在")
        return error_from_status(409, "客服安排的新单由抢单池自动分发，不能直接指定陪玩；已安排订单请使用改派或转单流程")


class OrderStatsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        account = request.account
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            orders = Order.objects.filter(
                Q(provider_account=account) | Q(providers__provider_account=account)
            ).distinct()
        elif account.account_type == ClubAccount.AccountType.STAFF:
            orders = Order.objects.all()
        else:
            orders = Order.objects.filter(customer_account=account)

        total = orders.count()
        pending = orders.filter(status=Order.Status.PENDING).count()
        grabbed = orders.filter(status=Order.Status.GRABBED).count()
        in_service = orders.filter(status=Order.Status.IN_SERVICE).count()
        completed_orders = orders.filter(status=Order.Status.COMPLETED)
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            waived = verified_waiver_order_ids(completed_orders.values("pk"))
            completed_orders = completed_orders.exclude(pk__in=waived)
        completed = completed_orders.count()
        cancelled = orders.filter(status=Order.Status.CANCELLED).count()

        return Response(
            {
                "code": 0,
                "data": {
                    "total": total,
                    "pending": pending,
                    "grabbed": grabbed,
                    "in_service": in_service,
                    "completed": completed,
                    "cancelled": cancelled,
                },
            }
        )


# ---------- 内部工具函数 ----------
#
# 结算 / 退款 / 站内信推送 / 超时投递等实现已收口到 orders.services，
# 本模块顶部按旧名 import 进来（_refund_to_customer / _push_message_safe /
# _schedule_auto_cancel），调用点保持不变。


def _format_serializer_errors(errors):
    """把 DRF 的嵌套错误结构压成一句人话，用于统一信封的 msg 字段。"""
    if isinstance(errors, dict):
        first_value = next(iter(errors.values()))
        return _format_serializer_errors(first_value)
    if isinstance(errors, list) and errors:
        return _format_serializer_errors(errors[0])
    return str(errors)
