"""后台订单视图：从 console/views.py 按领域切出。

第 11 轮迁移：订单相关视图与三个解析帮手整体搬到这里，
`console/views.py` 只保留 re-export，调用方 import 路径不变。
"""

import json
import logging
from contextlib import ExitStack, nullcontext
from datetime import datetime, time, timedelta
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.conf import settings
from stores.db import transaction
from stores.context import current_currency_name
from django.db.models import Count, Exists, F, IntegerField, Max, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework import serializers as rest_serializers
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet
from club_accounts.models import ClubAccount, LegacyAccountMap
from console.models import AdminAuditLog
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from orders.models import AfterSale, KookDispatchRecord, Order, OrderProvider, OrderStatusLog, ServiceItem
from orders.gift_refund_lifecycle import protect_gift_refund
from orders.settlement import SettlementError, aggregate_order_split, build_provider_shares, compute_split
from orders.state_machine import IllegalTransitionError, log_only, transition
from orders.services import (
    count_capacity_orders,
    ensure_provider_dispatch_locks,
    lock_provider_dispatch,
    mark_escort_busy,
    pending_timeout_deadline,
    push_message_safe as _push_message_safe,
    refresh_escort_status,
    refund_to_customer,
    schedule_auto_cancel as _schedule_auto_cancel,
    complete_fulfillment,
)
from orders.notifier import notify_order_update, notify_report_update
from orders.refunds import RefundError, build_refund_plan
from orders.kook_dispatch import enqueue_kook_dispatch
from orders.dispatching import dispatch_preview, enqueue_wecom_dispatch, queue_dispatch
from users.models import EscortProfile, EscortSchedule
from wallet.models import ProviderReport, Transaction
from wallet.services import WalletAddressingError, claim_fund_write, get_wallet, peek_fund_write
from wallet.receipts import fund_success, recover_fund_result
from common.api_envelope import error_response, error_from_status
from .mixins import EnvelopeViewSetMixin
from .permissions import get_account_permissions
from .serializers import (
    AdminOrderLogSerializer,
    AdminOrderDetailSerializer,
    AdminOrderSerializer,
    AdminOrderWithIdentitySerializer,
)
from .closure_new_orders import manual_order_closure_refusal
from club_accounts.provider_lifecycle import ProviderLifecycleError
from console.catalog_write_lock import lock_catalog
from console.payroll_event_barrier import lock_payment_refund_events
from coupons.pricing_terms import persist_checkout_coupon
from dataclasses import asdict
from django.db import DatabaseError
from django.db import InterfaceError
from engagement.funding_wallet import allocate_locked_order_funding
from engagement.funding_wallet import funding_quote
from engagement.funding_wallet import parse_funding_selection
from engagement.funding_wallet import snapshot_service_funding_terms
from engagement.service_funding_route import use_order_funding_allocation
from engagement.services import allocate_order_points
from identifiers.services import entity_ids_for_code
from orders.account_fields import FIELDS as ORDER_ACCOUNT_FIELDS
from orders.account_fields import effective
from orders.account_fields import lock_and_validate
from orders.amount_contract import DISCOUNT_AMOUNTS
from orders.amount_contract import project_discount_option
from orders.applications_models import OrderApplication
from orders.capacity import current_capacity_limit
from orders.commission import fixed_specs
from orders.commission import integer
from orders.commission import override_from
from orders.commission import quote
from orders.commission import resolve
from orders.commission import snapshot
from orders.customer_wallet_cancellation import CancellationReceiptConflict
from orders.customer_wallet_cancellation import record_sources
from orders.customer_wallet_cancellation import request_key as request_key__customer_wallet_cancellation
from orders.customer_wallet_cancellation import supports_receipt
from orders.delta_personal_commission import lock_and_verify_pending_snapshot
from orders.delta_personal_commission import lock_providers
from orders.delta_personal_commission import mixed_funding_unavailable
from orders.delta_personal_commission import points_funding_available
from orders.delta_personal_commission import verify_formal_points_checkout
from orders.direct_payment import DirectPaymentCancellationUnconfirmed
from orders.direct_payment import require_cancel_channel_confirmation
from orders.direct_payment_models import DirectPaymentIntent
from orders.discount_recommendation import service_discount_options
from orders.discount_selection import lock_selected_discount
from orders.discount_selection import preview_selected_discount
from orders.discount_selection import signed_option
from orders.early_completion_hours import require_provider_completion
from orders.financial_lock import lock_order_money
from orders.game_commission import lock_and_verify_payment_snapshot
from orders.game_commission import lock_transfer_snapshot
from orders.gameplay import validate_service_gameplay
from orders.grab_clock_contract import production_enabled
from orders.grab_customer_review import PendingGrabCancellationReview
from orders.grab_customer_review import require_no_pending_review
from orders.grab_opening_intent import capture_isolated_payment
from orders.grab_pool_snapshot import initialize_entry
from orders.grab_round_facts import GrabRoundReviewRequired
from orders.grab_round_facts import latest_round_state
from orders.grab_single_flow import enabled as single_grab_enabled
from orders.grab_single_flow import enabled as single_window_enabled
from orders.grab_team_flow import enabled as team_grab_enabled
from orders.inviter import buyer_inviter
from orders.models import NegotiationExecution
from orders.models import OrderAddonPayment
from orders.models import OrderOriginalAttribution
from orders.models import OrderOriginalShareTransfer
from orders.models import OrderPlatformSubsidy
from orders.models import OrderPlatformSubsidyShare
from orders.models import OrderPointsFundingAllocation
from orders.models import OrderProvider as _OP
from orders.models import OrderRefund
from orders.models import OrderSegmentFinancialCoverage
from orders.models import OrderTransferNegotiationEvidence
from orders.models import OrdinaryPostRefundTransferRevision
from orders.models import OrdinaryTransferFollowupRound
from orders.models import Reservation
from orders.negotiated_refunds import apply as apply__negotiated_refunds
from orders.negotiated_refunds import options as options__negotiated_refunds
from orders.negotiated_refunds import plan
from orders.negotiation_zero import marked_execution_id
from orders.ordinary_positive_pretransfer import verify as verify_positive_pretransfer
from orders.ordinary_post_refund_release import record_locked as release_post_refund
from orders.ordinary_post_refund_release import record_locked as release_pre_main_transfer
from orders.ordinary_post_refund_release import record_locked as release_transfer_funding
from orders.ordinary_post_refund_transfer import record_pre_main_locked
from orders.ordinary_transfer_capability import enabled as refunded_transfer_enabled
from orders.ordinary_transfer_capability import permits as ordinary_transfer_permits
from orders.ordinary_transfer_capability import permits as refunded_transfer_permits
from orders.ordinary_transfer_receipt import SCOPE as ordinary_transfer_scope
from orders.ordinary_transfer_receipt import replay_transfer as replay_ordinary
from orders.ordinary_zero_post_addon import terminated_before_transfer
from orders.original_attribution import payment_created
from orders.original_attribution import service_transferred
from orders.paid_service_scope import acceptance_error
from orders.paid_service_scope import capture as capture_paid_scope
from orders.paid_service_scope import enabled as paid_scope_enabled
from orders.paid_service_scope import record as record_paid_scope
from orders.paid_service_scope import verify as verify_paid_scope
from orders.participation_entry import pending_transfer_segments
from orders.platform_service_fee_cancellation import record_full_cancellation
from orders.points_addon_receipt_usage import prelock as prelock_order_receipts
from orders.points_business_access import checkout
from orders.points_business_access import permits as points_permits
from orders.points_checkout_test import assignment_enabled
from orders.points_checkout_test import quote_for_checkout
from orders.points_checkout_test import require_isolated_checkout
from orders.points_checkout_test import verify_checkout_quote
from orders.points_funding_evidence import verify_order_funding
from orders.points_funding_plan import plan_verified_order
from orders.points_post_refund_transfer import record_locked as record_points_refunded_transfer
from orders.points_service_payment import needs_integrated_processing
from orders.points_service_payment import record_locked as record_locked__points_service_payment
from orders.points_service_payment import uses_native_payment
from orders.points_staff_checkout import pending_quote_data
from orders.points_third_transfer import capture_locked
from orders.points_third_transfer import record_locked as record_third_transfer
from orders.points_transfer_capture import enabled as points_transfer_capture_enabled
from orders.points_transfer_capture import locked_deal
from orders.points_transfer_followup_funding import plan_locked
from orders.points_transfer_refund_access import verification_scope
from orders.points_transfer_refunded_funding import plan_refunded_transfer
from orders.points_transfer_revision import record_latest_revision_locked
from orders.points_transfer_revision_scope import active as funding_revision_active
from orders.points_transfer_revision_scope import revision_scope
from orders.precise_discount_aftersale import applies as supports_completed_negotiation
from orders.precise_prestart_handoff import HandoffReceiptReview
from orders.precise_prestart_handoff import HandoffRequestConflict
from orders.precise_prestart_handoff import replay
from orders.precise_round_completion import agreed_precise_rounds
from orders.precise_settlement import capture_selected_service
from orders.precise_settlement_models import OrderPreciseSettlement
from orders.prestart_handoff import _commands
from orders.prestart_handoff import reassign
from orders.pricing import DiscountResult
from orders.pricing import PricingError
from orders.pricing import club_provider_specs
from orders.pricing import promotion_available_for_new_order
from orders.pricing import resolve_active_promotion
from orders.pricing import resolve_commission_rate
from orders.principal_segments import enabled_for_order
from orders.purchase_benefits import is_experience
from orders.purchase_benefits import lock_purchase
from orders.purchase_benefits import prepare_purchase
from orders.purchase_benefits import record_paid_benefits
from orders.purchase_benefits import vip_safe_box_subsidy_basis
from orders.referral_cycle import capture
from orders.referral_cycle import lock
from orders.referral_cycle import record
from orders.referral_cycle import validate
from orders.refunds import apply_admin_refund
from orders.refunds import negotiated_aftersale_blocks_completion
from orders.reservation_permissions import staff_can
from orders.reservation_services import ReservationError
from orders.reservation_services import find_conflicting_reservations
from orders.reservation_services import validate_reservation_schedule
from orders.room_completion_review import invalidate_for_transfer_locked
from orders.segment_financial_capture import TRANSFER_RATE_REVIEW
from orders.segment_financial_capture import TRANSFER_REVIEW
from orders.segment_financial_capture import enabled as segment_capture_enabled
from orders.segment_financial_capture import enforcement_enabled as segment_enforcement_enabled
from orders.segment_financial_capture import register_subsidy
from orders.segment_financial_capture import subsidy_capture_enabled
from orders.segment_native_wallet import prepare
from orders.segment_native_wallet import record as record_native_transfer
from orders.segment_settlement import completion_transfer_order_eligible
from orders.segment_settlement import enabled as segment_settlement_enabled
from orders.segment_transfer_commission import lock_standard_transfer_plans
from orders.staff_audition_checkout import EXECUTION_SCOPE
from orders.staff_auditions import notice
from orders.staff_dispatch_readiness import dispatch_assignment_allowed
from orders.staff_dispatch_readiness import staff_dispatch_candidate_q
from orders.staff_grab_funding import quoted_shortfall
from orders.staff_grab_funding import required_principal
from orders.staff_grab_funding import verify_checkout_receipt
from orders.staff_grab_level_commission import quote as staff_level_quote
from orders.staff_wallet_cancellation import AUDIT_RESOURCE
from orders.staff_wallet_cancellation import CancellationStateChanged
from orders.staff_wallet_cancellation import SCOPE
from orders.staff_wallet_cancellation import audit_body
from orders.staff_wallet_cancellation import current_staff
from orders.staff_wallet_cancellation import recover_cancellation
from orders.staff_wallet_cancellation import verify_staff_cancellation
from orders.subsidies import _locked_subsidy_shares
from orders.subsidies import settle_platform_subsidy_share
from orders.subsidy_negotiation import apply as apply__subsidy_negotiation
from orders.subsidy_negotiation import options as options__subsidy_negotiation
from orders.subsidy_negotiation import preview
from orders.subsidy_segment_capture import transfer_testing_enabled
from orders.subsidy_transfer_capture import sync_transfer_shares
from orders.team_fulfillment import require_staff_team_evidence
from orders.team_rules import required_team_size
from orders.timeout import current_timeout_config
from orders.transfer_lifecycle import capture as capture_transfer_lifecycle
from orders.transfer_lifecycle import lock as lock_transfer_lifecycle
from orders.transfer_lifecycle import lock_incoming_cycles
from orders.transfer_limit import verified_terminated_segment
from orders.transfer_penalties import NATIVE_TRANSFER_SCOPE
from orders.transfer_penalties import SCOPE as penalty_scope
from orders.transfer_penalties import TransferPenaltyConflict
from orders.transfer_penalties import TransferPenaltyUnitChanged
from orders.transfer_penalties import current_staff as current_transfer_staff
from orders.transfer_penalties import participant_id
from orders.transfer_penalties import post_penalty
from orders.transfer_penalties import replay as replay_penalty
from orders.transfer_penalties import request_key as request_key__transfer_penalties
from orders.work_stints import transferred as record_work_transfer
from site_messages.prestart_handoff_notice import enabled as durable_handoff_notice
from site_messages.service_transfer_assignment_notice import record_or_schedule
from site_messages.staff_start_notice import enabled
from stores.display import provider_display_name
from support.assignment import selected_card
from types import SimpleNamespace
from wallet.book_snapshot import read_addressed_wallet
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookWritePaused
from wallet.book_write_gate import admit_wallet_write
from wallet.money import COIN_HUNDREDTHS
from wallet.money import LEGACY_COIN_UNITS
from wallet.money import coin_amount_limit
from wallet.money import convert_coin_units
from wallet.money import submitted_coin_units
from wallet.notifier import notify_wallet_update
from wallet.refund_recovery_order import enabled as recovery_enabled
from wallet.refund_recovery_order import reserve_many
from wallet.services import DERIVED_KEY_PREFIX
from wallet.services import normalize_request_id
from wallet.store_card_payment import is_card_principal_order

User = get_user_model()


def _locked_transfer_events(order, transfer_at):
    """在各分支原有锁序中读取本次交接，逐席限制由调用方核对。"""
    return list(
        OrderOriginalShareTransfer.objects.select_for_update()
        .filter(previous_segment__attribution__order=order, created_at=transfer_at)
        .order_by("pk")
    )


def _legacy_user_for_account(account):
    mapping = getattr(account, "legacy_mapping", None)
    if mapping is None:
        raise User.DoesNotExist
    return User.objects.get(pk=mapping.legacy_user_id)


def _business_account(account_id, account_type):
    """Resolve a business account, accepting a legacy ID during test cut-over."""
    if getattr(settings, "LEGACY_FORCE_AUTH_COMPAT", False):
        mapping = (
            LegacyAccountMap.objects.select_related("account")
            .filter(
                legacy_user_id=account_id,
                account__account_type=account_type,
            )
            .first()
        )
        if mapping is not None:
            return mapping.account
    account = ClubAccount.objects.filter(
        id=account_id,
        account_type=account_type,
    ).first()
    if account is not None or not getattr(settings, "LEGACY_FORCE_AUTH_COMPAT", False):
        return account
    role = User.Role.CUSTOMER if account_type == ClubAccount.AccountType.BOSS else User.Role.PROVIDER
    legacy_user = User.objects.filter(id=account_id, role=role).first()
    if legacy_user is None:
        return None
    account = get_or_create_account_for_legacy_user(legacy_user)
    link_legacy_relations(legacy_user, account)
    return account


def _capacity_reject_reason(account_id, *, display_name="", exclude_order_ids=()):
    """产能闸门：把一笔订单交给该陪玩前问一句「他还接得下吗」。

    陪玩端自助抢单（``orders.views.GrabOrderView``）和 C 端派单
    (``orders.views``) 都查 :attr:`Order.MAX_CONCURRENT_ORDERS`，唯独后台的
    三条派单入口（指派 / 转单 / 快捷派单）从来不查——客服可以把第 4、第 5 单
    压给同一个人，绕过全站唯一的产能保护。这个 helper 就是给那三条补上的，
    口径与 ``orders.services.count_active_orders`` 同源，不另写 Q 条件。

    Args:
        account_id: 目标陪玩的 ``ClubAccount`` 主键。
        display_name: 用于拼报错文案的展示名；留空回落「该陪玩」。
        exclude_order_ids: 计数时排除的订单。**调用方几乎总要传当前这笔单**，
            原因见下。

    为什么必须能排除当前订单：``active_orders_for`` 的条件是
    ``provider_account`` 外键 **或** ``OrderProvider`` 中间表命中，转单场景下
    转入方很可能**已经在本单里**（双陪把 A 转给同单的 B；或同一批次把多名旧
    打手转给同一个新人——``transfer`` 的 ``seen_new`` 只 add 不查重）。不排除
    本单就会把「他已经在跑的这一单」当成「他又要多背一单」，误判超限。排除后
    语义收敛成一句话：**他在别的单上是不是已经占满了**。

    为什么判定是 ``>=`` 而不是 ``>``：``others`` 是排除本单后的数量，接下这单
    之后总数是 ``others + 1``；要求 ``others + 1 <= MAX`` 即 ``others < MAX``，
    取反就是 ``others >= MAX``。

    事务中的最终校验必须先取得 ``lock_provider_dispatch`` 名额锁。
    ``active_orders_for`` 会排除已转出或已结算的成员明细。

    Returns:
        str | None: 还接得下返回 ``None``；超限返回给客服看的拒绝理由。
    """
    others = count_capacity_orders(
        account_id=account_id,
        exclude_order_ids=exclude_order_ids,
    )
    capacity_limit = current_capacity_limit()
    if others < capacity_limit:
        return None
    who = display_name or "该陪玩"
    return f"{who}已达同时进行 {capacity_limit} 单上限（当前在途 {others} 单）"


STAFF_DIRECT_VERIFY_LIMIT = 500


class OrderViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminOrderSerializer
    default_perm = "order:view"
    required_perms = {
        "refund": "order:refund",
        "refund_preview": "order:refund",
        "negotiated_refund_options": "order:refund",
        "subsidy_negotiation_options": "order:refund",
        "subsidy_negotiation_preview": "order:refund",
        "subsidy_negotiation_confirm": "order:refund",
        "negotiated_refund_preview": "order:refund",
        "negotiated_refund": "order:refund",
        "cancel": "order:cancel",
        "quick_dispatch": "order:dispatch",
        "enable_team_evidence": "order:dispatch",
        "dispatch_message": "order:dispatch",
        "dispatch_quote": "order:dispatch",
        "assign": "order:dispatch",
        "start": "order:dispatch",
        "transfer": "order:dispatch",
        "complete": "order:settle",
    }

    def get_serializer_class(self):
        if self.action == "retrieve":
            return AdminOrderDetailSerializer
        if self.action == "list":
            return AdminOrderWithIdentitySerializer
        return super().get_serializer_class()

    def retrieve(self, request, *args, **kwargs):

        order = self.get_object()
        data = self.get_serializer(order).data
        data["can_open_completed_negotiation"] = bool(
            data["can_aftersale"]
            and supports_completed_negotiation(order)
            and not order.is_gift_snapshot
            and "support:edit" in get_account_permissions(request.account)
        )
        if (
            settings.WALLET_BOOK_WRITE_GATE_ENABLED
            and "order:cancel" in get_account_permissions(request.account)
            and order.status == Order.Status.PENDING
            and order.payment_status == Order.PaymentStatus.PAID
        ):
            data["wallet_cancel_receipt_available"] = supports_receipt(order)
        return Response({"code": 0, "data": data})

    @action(detail=True, methods=["post"], url_path="enable-team-evidence")
    @transaction.atomic
    def enable_team_evidence(self, request, pk=None):
        """Operator-confirmed upgrade for a legacy team that has not started."""
        if request.data.get("confirmed") is not True:
            return error_from_status(400, "请先与双方核实服务尚未开始")
        order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
        if (
            order.escort_mode != Order.EscortMode.DOUBLE
            or order.requires_boss_selection
            or order.status != Order.Status.GRABBED
            or order.payment_status != Order.PaymentStatus.PAID
        ):
            return error_from_status(409, "订单状态已变化，请刷新后核对")
        members = list(
            order.providers.filter(released_at__isnull=True).values_list("provider_id", "provider_account_id")
        )
        if ProviderReport.objects.filter(order=order).exists():
            return error_from_status(409, "订单已有报单，无法切换；请按原流程完成服务，由双方分别补齐凭证并提交报单")
        if (
            len(members) != 2
            or not all(user_id and account_id for user_id, account_id in members)
            or len({account_id for _, account_id in members}) != 2
            or order.status_logs.filter(
                action__in=[OrderStatusLog.Action.START, OrderStatusLog.Action.TRANSFER]
            ).exists()
        ):
            return error_from_status(409, "订单已有履约记录或成员待核对，请联系双方人工处理")
        order.requires_boss_selection = True
        order.save(update_fields=["requires_boss_selection", "updated_at"])
        log_only(
            order,
            action=OrderStatusLog.Action.TEAM_WORKFLOW,
            operator=request.legacy_user,
            operator_account=request.account,
            reason="客服核实服务尚未开始，启用双方凭证流程",
        )
        transaction.on_commit(lambda: notify_order_update(order))
        for user_id, account_id in members:
            transaction.on_commit(
                lambda user_id=user_id, account_id=account_id: _push_message_safe(
                    recipient_id=user_id,
                    recipient_account_id=account_id,
                    title="双陪履约方式已更新",
                    preview=f"「{order.service_name_snapshot}」请两位陪玩分别提交入队和结单截图。",
                    msg_type="ORDER",
                    related_order_id=order.pk,
                )
            )
        transaction.on_commit(
            lambda: _push_message_safe(
                recipient_id=order.customer_id,
                recipient_account_id=order.customer_account_id,
                title="双陪服务进度已更新",
                preview=f"「{order.service_name_snapshot}」将由两位陪玩分别提交入队和结单截图，可在订单中查看进度。",
                msg_type="ORDER",
                related_order_id=order.pk,
            )
        )
        return Response({"code": 0, "msg": "已启用双方凭证流程", "data": self.get_serializer(order).data})

    def get_queryset(self):
        qs = (
            Order.objects.select_related(
                "customer",
                "customer_account",
                "provider__escort_profile",
                "provider_account__escort_profile",
                "service__service_category",
                "direct_payment__fee_quote",
                "source_order",
            )
            .prefetch_related(
                "providers__provider__escort_profile", "providers__provider_account__escort_profile", "aftersales"
            )
            .order_by("-created_at", "-pk")
        )
        if self.action == "retrieve":
            pending = OrderApplication.objects.filter(
                order_id=OuterRef("pk"), status=OrderApplication.Status.PENDING
            ).order_by()

            def count_subquery(rows):
                return Coalesce(
                    Subquery(
                        rows.values("order_id").annotate(n=Count("pk")).values("n")[:1], output_field=IntegerField()
                    ),
                    Value(0),
                )

            qs = qs.annotate(
                _pending_applications=count_subquery(pending),
                _waiting_partner_applications=count_subquery(
                    pending.filter(partner__isnull=False, partner_confirmed=False)
                ),
            )
        if self.request.query_params.get("exclude_direct_test") == "1":
            qs = qs.filter(direct_payment__isnull=True)
        kind = self.request.query_params.get("order_kind")
        if kind:
            if kind not in ("SERVICE", "GIFT"):
                raise rest_serializers.ValidationError("订单类型无效")
            qs = qs.filter(is_gift_snapshot=(kind == "GIFT"))
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        payment = self.request.query_params.get("payment_status")
        if payment:
            qs = qs.filter(payment_status=payment.upper())
        dispatch_route = self.request.query_params.get("dispatch_route")
        if dispatch_route:
            qs = qs.filter(dispatch_route=dispatch_route.upper())
        if self.request.query_params.get("overdue_pending") == "1":
            qs = qs.filter(
                status=Order.Status.PENDING, payment_status=Order.PaymentStatus.PAID, auto_cancel_at__lte=timezone.now()
            )
        if self.request.query_params.get("legacy_team") == "1":
            qs = qs.filter(
                escort_mode=Order.EscortMode.DOUBLE,
                requires_boss_selection=False,
                status__in=[Order.Status.GRABBED, Order.Status.IN_SERVICE],
            )
        actionable_staff = self.request.query_params.get("actionable_staff") == "1"
        if self.request.query_params.get("aftersale_open") == "1":
            open_ticket = AfterSale.objects.filter(order_id=OuterRef("pk"), status="OPEN")
            qs = qs.filter(Exists(open_ticket))
            if not actionable_staff:
                # Queue age belongs to the current request, not the order's
                # original creation date; a resolved case can be reopened.
                qs = qs.annotate(_open_aftersale_at=Subquery(open_ticket.values("created_at")[:1])).order_by(
                    "_open_aftersale_at", "pk"
                )

        def customer_field_match(field, value):
            # Match the same identity displayed in AdminOrderSerializer. A
            # linked business account takes precedence over legacy fields.
            return Q(**{f"customer_account__{field}__icontains": value}) | (
                Q(customer_account__isnull=True) & Q(**{f"customer__{field}__icontains": value})
            )

        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(order_no__icontains=keyword)
                | Q(pk__in=entity_ids_for_code(keyword, "orders.order"))
                | customer_field_match("username", keyword)
                | customer_field_match("phone", keyword)
            )
        order_no = self.request.query_params.get("order_no")
        if order_no:
            qs = qs.filter(Q(order_no__icontains=order_no) | Q(pk__in=entity_ids_for_code(order_no, "orders.order")))
        order_no_exact = self.request.query_params.get("order_no_exact")
        if order_no_exact:
            qs = qs.filter(
                Q(order_no=order_no_exact) | Q(pk__in=entity_ids_for_code(order_no_exact, "orders.order", exact=True))
            )
        created_day = self.request.query_params.get("created_day")
        if created_day:
            try:
                day = datetime.strptime(created_day, "%Y-%m-%d").date()
                if day.isoformat() != created_day or not 1000 <= day.year <= 9998:
                    raise ValueError
            except ValueError:
                raise rest_serializers.ValidationError("订单创建日期无效")
            zone = timezone.get_current_timezone()
            start = timezone.make_aware(datetime.combine(day, time.min), zone)
            end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), zone)
            qs = qs.filter(created_at__gte=start, created_at__lt=end)
            self._created_day_applied = {"date": created_day, "timezone": str(zone)}
        refund_day = self.request.query_params.get("refund_day")
        if refund_day:
            try:
                day = datetime.strptime(refund_day, "%Y-%m-%d").date()
                if day.isoformat() != refund_day or not 1000 <= day.year <= 9998:
                    raise ValueError
            except ValueError:
                raise rest_serializers.ValidationError("退款日期无效")
            zone = timezone.get_current_timezone()
            start = timezone.make_aware(datetime.combine(day, time.min), zone)
            end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), zone)
            refunds = OrderRefund.objects.filter(
                order_id=OuterRef("pk"),
                amount__gt=0,
                created_at__gte=start,
                created_at__lt=end,
            ).order_by()
            totals = refunds.values("order_id").annotate(
                amount=Sum("amount"), count=Count("pk"), latest=Max("created_at")
            )
            qs = qs.filter(Exists(refunds)).annotate(
                _refund_day_amount=Subquery(totals.values("amount")[:1]),
                _refund_day_count=Subquery(totals.values("count")[:1]),
                _refund_day_latest=Subquery(totals.values("latest")[:1]),
            )
            self._refund_day_applied = {"date": refund_day, "timezone": str(zone)}
        customer_account_id = self.request.query_params.get("customer_account_id")
        if customer_account_id:
            if (
                not customer_account_id.isascii()
                or not customer_account_id.isdigit()
                or len(customer_account_id) > 18
                or int(customer_account_id) <= 0
            ):
                raise rest_serializers.ValidationError("老板账户编号无效")
            account_id = int(customer_account_id)
            legacy_ids = LegacyAccountMap.objects.filter(account_id=account_id).values("legacy_user_id")
            qs = qs.filter(
                Q(customer_account_id=account_id) | Q(customer_account__isnull=True, customer_id__in=legacy_ids)
            )
        customer_username = self.request.query_params.get("customer_username")
        if customer_username:
            qs = qs.filter(customer_field_match("username", customer_username))
        customer_nickname = self.request.query_params.get("customer_nickname")
        if customer_nickname:
            qs = qs.filter(customer_field_match("nickname", customer_nickname))
        customer_phone = self.request.query_params.get("customer_phone")
        if customer_phone:
            qs = qs.filter(customer_field_match("phone", customer_phone))
        if actionable_staff:
            # Verify a bounded set of direct-payment candidates *before*
            # pagination and COUNT. Balance orders do not go through this
            # scan and remain visible even if the direct-payment bound is hit.
            now = timezone.now()
            candidate_q = staff_dispatch_candidate_q(now=now)
            base = qs.filter(
                Q(auto_cancel_at__isnull=True) | Q(auto_cancel_at__gt=now),
                dispatch_route=Order.DispatchRoute.STAFF,
                status=Order.Status.PENDING,
                payment_status=Order.PaymentStatus.PAID,
                provider__isnull=True,
                provider_account__isnull=True,
            )
            # Check the earliest deadlines first before applying the bounded
            # direct-payment verification, then use the same order for pages.
            queue_order = (F("auto_cancel_at").asc(nulls_last=True), "created_at", "pk")
            candidates = qs.filter(candidate_q).order_by(*queue_order)
            needs_review = base.filter(direct_payment__isnull=False).exclude(candidate_q).exists()
            direct_rows = list(
                candidates.filter(direct_payment__isnull=False).select_related("direct_payment__fee_quote")[
                    : STAFF_DIRECT_VERIFY_LIMIT + 1
                ]
            )
            if len(direct_rows) > STAFF_DIRECT_VERIFY_LIMIT:
                needs_review = True
                direct_rows = direct_rows[:STAFF_DIRECT_VERIFY_LIMIT]
            valid_ids = []
            for order in direct_rows:
                try:
                    if dispatch_assignment_allowed(order, now=now):
                        valid_ids.append(order.pk)
                    else:
                        needs_review = True
                except DatabaseError:
                    raise
                except Exception:
                    # Do not leak or silently count malformed financial data.
                    logging.getLogger(__name__).warning("待派订单校验失败: order_id=%s", order.pk)
                    needs_review = True
            self._staff_queue_needs_review = needs_review
            qs = candidates.filter(Q(direct_payment__isnull=True) | Q(pk__in=valid_ids)).order_by(*queue_order)
        elif (
            self.request.query_params.get("overdue_pending") == "1"
            and self.request.query_params.get("aftersale_open") != "1"
        ):
            qs = qs.order_by("auto_cancel_at", "created_at", "pk")
        elif refund_day and self.request.query_params.get("aftersale_open") != "1":
            qs = qs.order_by("-_refund_day_latest", "-pk")
            self._refund_day_order = "latest_desc"
        return qs

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("order_kind") in ("SERVICE", "GIFT") and response.data.get("code") == 0:
            response.data["data"]["order_kind_applied"] = request.query_params["order_kind"]
        if request.query_params.get("exclude_direct_test") == "1" and response.data.get("code") == 0:
            response.data["data"]["exclude_direct_test_applied"] = True
        if request.query_params.get("legacy_team") == "1" and response.data.get("code") == 0:
            response.data["data"]["legacy_team_applied"] = True
        if request.query_params.get("overdue_pending") == "1" and response.data.get("code") == 0:
            response.data["data"]["overdue_pending_applied"] = True
            if (
                request.query_params.get("actionable_staff") != "1"
                and request.query_params.get("aftersale_open") != "1"
            ):
                response.data["data"]["overdue_pending_order"] = "deadline_asc"
        if (
            request.query_params.get("aftersale_open") == "1"
            and request.query_params.get("actionable_staff") != "1"
            and response.data.get("code") == 0
        ):
            response.data["data"]["aftersale_queue_order"] = "opened_asc"
        if request.query_params.get("order_no_exact") and response.data.get("code") == 0:
            response.data["data"]["order_no_exact_applied"] = True
        if request.query_params.get("customer_account_id") and response.data.get("code") == 0:
            response.data["data"]["customer_account_id_applied"] = str(int(request.query_params["customer_account_id"]))
        if request.query_params.get("created_day") and response.data.get("code") == 0:
            response.data["data"]["created_day_applied"] = getattr(self, "_created_day_applied", None)
        if request.query_params.get("refund_day") and response.data.get("code") == 0:
            response.data["data"]["refund_day_applied"] = getattr(self, "_refund_day_applied", None)
            response.data["data"]["refund_day_order"] = getattr(self, "_refund_day_order", None)
        if request.query_params.get("actionable_staff") == "1" and response.data.get("code") == 0:
            response.data["data"]["staff_queue_needs_review"] = bool(getattr(self, "_staff_queue_needs_review", True))
            response.data["data"]["staff_queue_order"] = "deadline_asc"
        return response

    @action(detail=False, methods=["get"], url_path="dispatch-quote")
    def dispatch_quote(self, request):

        try:
            rounds = int(request.query_params.get("game_rounds", 1))
            if not 1 <= rounds <= 999:
                raise ValueError
            service = ServiceItem.objects.get(pk=int(request.query_params.get("service_id", 0)), is_active=True)
            boss = ClubAccount.objects.select_related("boss_type").get(
                pk=int(request.query_params.get("customer_id", 0)),
                account_type=ClubAccount.AccountType.BOSS,
                is_active=True,
            )
        except (ValueError, TypeError, ServiceItem.DoesNotExist, ClubAccount.DoesNotExist):
            return error_from_status(400, "请选择有效的老板、服务和局数")
        coupon_id = rest_serializers.IntegerField(min_value=1, allow_null=True).run_validation(
            request.query_params.get("user_coupon_id")
        )
        token = request.query_params.get("discount_selection_token")
        options = []
        selected = None
        recommended = None
        if (
            not is_experience(service)
            and not service.is_addon
            and not (service.service_category_id and service.service_category.is_gift)
        ):
            recommended = asdict(service_discount_options(boss, service, rounds)[0])
        discount_enabled = getattr(settings, "DISCOUNT_COMBINATIONS_PAYMENT_ENABLED", False) and not is_experience(
            service
        )
        if discount_enabled:
            if coupon_id:
                raise rest_serializers.ValidationError("请通过优惠组合选择优惠券")
            candidates = service_discount_options(boss, service, rounds)
            options = [
                {**asdict(item), "selection_token": signed_option(boss, service, rounds, item)} for item in candidates
            ]
            token = token or options[0]["selection_token"]
            selected, promotion, coupon = preview_selected_discount(boss, service, rounds, token)
            pricing = DiscountResult(
                selected.original_amount,
                selected.boss_discount,
                selected.promo_discount,
                selected.coupon_discount,
                selected.amount,
            )
            for option in options:
                if option["key"] == selected.key:
                    option["selection_token"] = token
                    break
        else:
            if token:
                raise rest_serializers.ValidationError("优惠组合付款暂未开放")
            pricing, promotion, coupon = prepare_purchase(boss, service, rounds, coupon_id)
        points_quote = None
        points_token = None
        if "preview_points_hundredths" in request.query_params:
            formal_points = getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True
            if not formal_points:
                require_isolated_checkout()
            selected_points = rest_serializers.IntegerField(min_value=0).run_validation(
                request.query_params["preview_points_hundredths"]
            )
            gift, compensation = parse_funding_selection(request.query_params)
            quote_data = {
                **asdict(pricing),
                "service": service,
                "promotion": promotion,
                "game_rounds": rounds,
                "gift_balance_amount": gift,
                "compensation_balance_amount": compensation,
                "user_coupon": coupon,
                "discount_selection_token": token,
            }
            if formal_points:
                if service.fulfillment_provider_count not in (1, 2) or not (
                    team_grab_enabled() if service.fulfillment_provider_count == 2 else single_grab_enabled()
                ):
                    raise rest_serializers.ValidationError("当前积分抢单报价暂不可用")
                quote_data = pending_quote_data(quote_data)
                with transaction.atomic(), checkout(account=boss, service=service):
                    if quote_data.get("commission_allocation_pending"):
                        locked_service = ServiceItem.objects.select_for_update().get(pk=service.pk)
                        verify_formal_points_checkout(quote_data, account=boss, service=locked_service)
                    points_quote, points_token = quote_for_checkout(boss, quote_data, selected_points)
            else:
                points_quote, points_token = quote_for_checkout(boss, quote_data, selected_points)
        data = asdict(pricing)
        if points_quote:
            data["points_checkout"] = {
                **points_quote["calculation"],
                "checkout_test_token": points_token,
                "test_only": not formal_points,
            }
        data.update(
            {
                "discount_selection_enabled": discount_enabled,
                "discount_selection_token": token if discount_enabled else None,
                "discount_option_key": selected.key if selected else None,
                "discount_options": options,
                "recommended_discount": recommended,
            }
        )
        try:
            data["account_fields"] = effective(service)
        except ValueError as exc:
            return error_from_status(409, str(exc))
        try:
            selection_units = submitted_coin_units(request.query_params.get("coin_units_per_coin", LEGACY_COIN_UNITS))
        except ValueError as exc:
            return error_from_status(400, str(exc))
        gift, compensation = parse_funding_selection(request.query_params, units=selection_units)
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        funding_selection = getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
        payable = points_quote["calculation"]["payable_units"] if points_quote else pricing.amount
        data["user_coupon_id"] = coupon.pk if coupon else None
        data["commission_policy"] = "EXPERIENCE" if service.experience_kind else service.commission_policy
        snapshot = read_wallet_book() if book_enabled else nullcontext()
        try:
            with snapshot:
                wallet = (
                    read_addressed_wallet(account=boss, user=None)
                    if book_enabled
                    else get_wallet(account=boss, create=False, bind_missing=False)
                )
                units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
                try:
                    override = override_from(request.query_params)
                    level_plan = staff_level_quote(service) if units == COIN_HUNDREDTHS and not points_quote else None
                    data.update(level_plan or quote(service, pricing.amount, promotion=promotion, override=override))
                except PricingError as exc:
                    return error_from_status(400, str(exc))
                if (gift or compensation or "coin_units_per_coin" in request.query_params) and selection_units != units:
                    return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
                principal_required = None
                staff_shortfall = 0
                if units != LEGACY_COIN_UNITS:
                    seats = service.fulfillment_provider_count
                    if seats not in (1, 2) or not (single_grab_enabled() if seats == 1 else team_grab_enabled()):
                        return error_response(503, "GRAB_WINDOW_UNAVAILABLE", "抢单暂不可用，请稍后代下单")
                    legacy_id = (
                        LegacyAccountMap.objects.filter(account=boss).values_list("legacy_user_id", flat=True).first()
                    )
                    legacy_boss = User.objects.filter(pk=legacy_id).first() if legacy_id else None
                    inviter, inviter_account, _ = buyer_inviter(boss, legacy_boss)
                    selected_funding = use_order_funding_allocation(
                        amount=payable, funding_selection_enabled=funding_selection
                    )
                    if selected_funding and funding_selection:
                        principal_required = required_principal(service, data, payable)
                        staff_shortfall = quoted_shortfall(principal_required, payable, gift, compensation)
                    if (
                        not paid_scope_enabled()
                        or service.is_addon
                        or is_experience(service)
                        or points_quote
                        or discount_enabled
                        or (service.service_category_id and service.service_category.is_gift)
                        or inviter
                        or inviter_account
                        or coupon
                        or promotion
                        or pricing.amount <= 0
                        or pricing.amount != pricing.original_amount
                        or pricing.amount % seats
                        or (selected_funding and principal_required is None)
                        or data["commission_type"] != "PERCENT"
                        or (data.get("commission_allocation_pending") and principal_required is None)
                    ):
                        return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "该服务的百分位代下单条件待核对")
                if funding_selection or units != LEGACY_COIN_UNITS:
                    data.update(
                        funding_quote(
                            wallet,
                            payable,
                            gift,
                            compensation,
                            default_wallet_units=not points_quote,
                            precise_provider=principal_required,
                            store_funding_required=staff_shortfall,
                            account_id=boss.pk if book_enabled else None,
                        )
                    )
                    if data.get("commission_allocation_pending"):
                        data.pop("store_funding_required", None)
                else:
                    data["funding_selection_enabled"] = False
                data.pop("staff_level_rules", None)
        except (DatabaseError, ValueError, WalletAddressingError) as exc:
            if book_enabled:
                return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
            if not isinstance(exc, WalletAddressingError):
                raise
            return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "该老板的钱包归属待核对")
        if units != LEGACY_COIN_UNITS:
            for field in DISCOUNT_AMOUNTS:
                data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, units)
            data["discount_options"] = [project_discount_option(option, units) for option in options]
            data["recommended_discount"] = project_discount_option(recommended, units)
            data["coin_units_per_coin"] = units
        return Response({"code": 0, "data": data})

    @action(detail=True, methods=["get", "post"], url_path="dispatch-message")
    def dispatch_message(self, request, pk=None):
        order = self.get_object()
        if request.method == "GET":
            return Response({"code": 0, "data": dispatch_preview(order)})
        channels = request.data.get("channels")
        if (
            not isinstance(channels, list)
            or not 1 <= len(channels) <= 2
            or any(c not in ("KOOK", "WECOM") for c in channels)
            or len(set(channels)) != len(channels)
        ):
            return error_from_status(400, "请选择有效的发单渠道")
        expected = request.data.get("confirmation_keys")
        if (
            not isinstance(expected, dict)
            or set(expected) != set(channels)
            or any(not isinstance(value, str) or len(value) != 64 for value in expected.values())
        ):
            return error_from_status(400, "请先读取发单预览并确认渠道")
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            preview, plans = dispatch_preview(order, include_plans=True)
            if not preview["can_send"]:
                return error_from_status(409, preview["reason"])
            current = {item["channel"]: item["confirmation_key"] for item in preview["channels"]}
            if any(current[channel] != expected[channel] for channel in channels):
                return error_response(409, "DISPATCH_PREVIEW_CHANGED", "订单、渠道或文案已变化，请刷新并重新确认")
            if any(not plans[c]["ready"] for c in channels):
                return error_from_status(400, "所选渠道尚未配置，可先复制文案")
            for channel in channels:
                queue_dispatch(order, channel, manual=True, prepared=plans[channel])
        return Response({"code": 0, "data": dispatch_preview(order), "msg": "已处理发单请求"})

    @action(detail=True, methods=["get"])
    def logs(self, request, pk=None):
        order = self.get_object()
        logs = order.status_logs.select_related("operator").all()
        return Response({"code": 0, "data": AdminOrderLogSerializer(logs, many=True).data})

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        """New service orders are allocated by the pool or by the boss's audition choice."""
        self.get_object()
        return error_from_status(409, "客服安排的新单由抢单池自动分发；试音由老板选人，已安排订单请使用改派或转单流程")

    @action(detail=True, methods=["post"])
    def transfer(self, request, pk=None):
        """转单：服务中订单将部分或全部打手转交新打手。

        对每一名被转出的旧打手：按客服填写的比例/固定额保留其应得份额，
        剩余份额转给新打手。审核结算单须旧、新及留守打手全部报单通过后入账；
        旧完成结算模式保留转出时立即入账的行为。
        同时对旧打手扣除罚款。旧打手余额（含本次刚结算入账的分钱）不足以扣罚款时，
        整笔转单失败并回滚。旧打手状态恢复可接单，新打手置忙碌。
        """
        order = self.get_object()
        requested_handoff = request.data.get("prestart_handoff") is True
        requested_native = request.data.get("native_wallet_transfer") is True
        original_id = request.data.get("client_request_id")
        original_transfer = replay_ordinary(order, request) or replay_penalty(order, request)
        if original_transfer is not None:
            return original_transfer
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED

        def replay_handoff():
            if (
                not isinstance(original_id, str)
                or not original_id
                or not order.prestart_handoffs.filter(client_request_id=original_id).exists()
            ):
                return None
            try:
                commands, reason = _commands(request.data)
                with read_wallet_book() if book_enabled else transaction.atomic():
                    orders = Order.objects.all() if book_enabled else Order.objects.select_for_update()
                    original_order = orders.get(pk=order.pk)
                    staff = current_transfer_staff(request.account) if book_enabled else request.account
                    original = replay(original_order, request.data, commands, reason, staff)
                    if original is None:
                        raise HandoffReceiptReview("原改派回执待核对")
                    data = {**self.get_serializer(original_order).data, "prestart_handoff_receipt": original}
                if book_enabled:
                    current_transfer_staff(request.account)
            except HandoffRequestConflict as exc:
                return error_response(409, "PRESTART_HANDOFF_REQUEST_CONFLICT", str(exc))
            except IllegalTransitionError as exc:
                return error_response(409, "PRESTART_HANDOFF_RECEIPT_REVIEW", str(exc))
            except (DatabaseError, ValueError, WalletAddressingError):
                if not book_enabled:
                    raise
                return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
            return Response({"code": 0, "data": data, "msg": "原改派已核对"})

        original_handoff = replay_handoff()
        if original_handoff is not None:
            return original_handoff
        if requested_handoff and order.status != Order.Status.GRABBED:
            return error_response(409, "PRESTART_HANDOFF_STATE_CHANGED", "订单当前已不可开工前改派，请重新读取")
        if requested_native and order.status != Order.Status.IN_SERVICE:
            return error_response(409, "SERVICE_TRANSFER_STATE_CHANGED", "订单当前已不可服务中转单，请重新读取")
        if order.status == Order.Status.GRABBED:
            if not getattr(settings, "PRESTART_HANDOFF_ENABLED", False):
                return error_from_status(400, "服务开始前的改派尚未开放")
            try:
                order, changes = reassign(
                    order.pk, request.data, operator=request.account, operator_user=request.legacy_user
                )
            except WalletBookWritePaused:
                original_handoff = replay_handoff()
                if original_handoff is not None:
                    return original_handoff
                raise
            except HandoffRequestConflict as exc:
                return error_response(409, "PRESTART_HANDOFF_REQUEST_CONFLICT", str(exc))
            except HandoffReceiptReview as exc:
                return error_response(409, "PRESTART_HANDOFF_RECEIPT_REVIEW", str(exc))
            except IllegalTransitionError as exc:
                return error_from_status(400, str(exc))
            send_immediate = (
                changes if not (hasattr(order, "_precise_handoff_receipt") and durable_handoff_notice()) else []
            )
            for old_id, new_id in send_immediate:
                _push_message_safe(
                    recipient_account_id=old_id,
                    title="订单服务安排已调整",
                    preview=f"「{order.service_name_snapshot}」已由其他陪玩接替，无需提交本单报单",
                    msg_type="ORDER",
                    related_order_id=order.pk,
                )
                _push_message_safe(
                    recipient_account_id=new_id,
                    title="客服为你安排订单",
                    preview=f"请查看「{order.service_name_snapshot}」并按约定开始服务",
                    msg_type="ORDER",
                    assignment_alert=True,
                    related_order_id=order.pk,
                )
            if send_immediate:
                _push_message_safe(
                    recipient_id=order.customer_id,
                    recipient_account_id=order.customer_account_id,
                    title="订单服务安排已调整",
                    preview=f"「{order.service_name_snapshot}」已更换陪玩",
                    msg_type="ORDER",
                    related_order_id=order.pk,
                )
            data = self.get_serializer(order).data
            if hasattr(order, "_precise_handoff_receipt"):
                data["prestart_handoff_receipt"] = order._precise_handoff_receipt
            return Response({"code": 0, "data": data, "msg": "改派成功"})
        game_transfer_enabled = bool(
            getattr(settings, "SEGMENT_GAME_TRANSFER_ENABLED", False) and segment_capture_enabled()
        )
        standard_transfer_enabled = bool(
            getattr(settings, "SEGMENT_STANDARD_TRANSFER_ENABLED", False) and segment_capture_enabled()
        )
        zero_id = marked_execution_id(order)
        positive_before_first_hint = bool(
            refunded_transfer_enabled()
            and not zero_id
            and not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            and NegotiationExecution.objects.filter(
                refund__order=order, termination_processed_at__isnull=False
            ).exists()
        )
        refunded_transfer_hint = bool(
            refunded_transfer_enabled()
            and (
                OrderTransferNegotiationEvidence.objects.filter(
                    order=order, execution__termination_processed_at__isnull=False
                ).exists()
                or (
                    zero_id
                    and OrdinaryPostRefundTransferRevision.objects.filter(
                        order=order, snapshot__zero_pretransfer_execution_id=zero_id
                    ).exists()
                )
                or positive_before_first_hint
                or OrdinaryPostRefundTransferRevision.objects.filter(
                    order=order, snapshot__positive_pretransfer_execution_id__isnull=False
                ).exists()
            )
        )
        standard_transfer_enabled = standard_transfer_enabled or enabled_for_order(order) or refunded_transfer_hint
        game_transfer_enabled = game_transfer_enabled or bool(refunded_transfer_hint and order.game_commission_snapshot)
        completion_transfer_test = (
            order.settlement_mode == Order.SettlementMode.COMPLETION
            and standard_transfer_enabled
            and (completion_transfer_order_eligible(order) or refunded_transfer_hint)
        )
        if order.settlement_mode == Order.SettlementMode.COMPLETION and not completion_transfer_test:
            return error_from_status(400, "该订单的逐段报单及结算尚未接通，暂不能转单")
        if not order.game_commission_snapshot and not standard_transfer_enabled:
            return error_from_status(400, "转入陪玩的抽成快照尚未接通，暂不能转单")
        recovery_transfer_enabled = bool(
            recovery_enabled()
            and segment_settlement_enabled()
            and (game_transfer_enabled if order.game_commission_snapshot else standard_transfer_enabled)
            and order.settlement_mode == Order.SettlementMode.REPORT_APPROVAL
        )
        if order.game_commission_snapshot and not game_transfer_enabled:
            return error_from_status(400, "游戏抽成订单的转入快照尚未完成，请暂勿转单")
        if order.status != Order.Status.IN_SERVICE:
            return error_from_status(400, "仅服务中的订单可转单")
        if DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
            return error_from_status(400, "微信支付订单转单及结算尚未开放")

        transfers = request.data.get("transfers")
        if not isinstance(transfers, list) or not transfers:
            return error_from_status(400, "请至少选择一名要转出的打手")
        try:
            penalty_units = submitted_coin_units(request.data.get("penalty_coin_units_per_coin", LEGACY_COIN_UNITS))
        except ValueError as exc:
            return error_response(400, "TRANSFER_PENALTY_REFUSED", str(exc))

        # ---- 解析并校验每条转单指令 ----
        parsed = []
        seen_old = set()
        seen_new = set()
        for item in transfers:
            if not isinstance(item, dict):
                return error_from_status(400, "转单席位格式无效")
            try:
                old_provider_id = participant_id(item.get("old_provider_id"))
                new_provider_id = participant_id(item.get("new_provider_id"))
            except ValueError:
                return error_response(400, "TRANSFER_PENALTY_REFUSED", "请完整选择转出与转入打手")
            if old_provider_id in seen_old:
                return error_from_status(400, "同一打手不能重复转出")
            if old_provider_id == new_provider_id:
                return error_from_status(400, "新打手不能与原打手相同")
            split_type = item.get("split_type") or OrderProvider.CommissionType.PERCENT
            item_reason = item.get("reason") or ""
            if not isinstance(split_type, str) or split_type.upper() not in OrderProvider.CommissionType.values:
                return error_response(400, "TRANSFER_PENALTY_REFUSED", "分钱方式不合法")
            if not isinstance(item_reason, str):
                return error_response(400, "TRANSFER_PENALTY_REFUSED", "罚款原因须为文本")
            split_type = split_type.upper()
            try:
                split_value = int(item.get("split_value", 0))
                raw_penalty = item.get("penalty_amount", 0)
                if (
                    penalty_units == COIN_HUNDREDTHS
                    and type(raw_penalty) is not int
                    and not (isinstance(raw_penalty, str) and raw_penalty.isascii() and raw_penalty.isdigit())
                ):
                    raise ValueError("罚款须按整数百分位填写")
                penalty = int(raw_penalty)
                if penalty > coin_amount_limit(penalty_units):
                    raise ValueError("罚款金额超出范围")
            except (TypeError, ValueError):
                return error_response(400, "TRANSFER_PENALTY_REFUSED", "请输入合法的分钱比例和罚款金额")
            if split_value < 0 or penalty < 0:
                return error_from_status(400, "分钱与罚款金额不能为负")
            if split_type == OrderProvider.CommissionType.PERCENT and split_value > 100:
                return error_from_status(400, "分钱比例不能超过 100%")

            new_provider_account = (
                ClubAccount.objects.select_related(
                    "escort_profile__level",
                    "legacy_mapping",
                )
                .filter(
                    id=new_provider_id,
                    account_type=ClubAccount.AccountType.PROVIDER,
                )
                .first()
            )
            if new_provider_account is None:
                return error_from_status(404, "转入打手不存在")
            try:
                new_provider = _legacy_user_for_account(new_provider_account)
            except User.DoesNotExist:
                return error_from_status(404, "转入打手兼容映射不存在")
            new_profile = getattr(new_provider_account, "escort_profile", None)
            if new_profile is None:
                return error_from_status(400, f"{new_provider.nickname or new_provider.username} 当前不可接单")
            seen_old.add(old_provider_id)
            seen_new.add(new_provider_id)
            parsed.append(
                {
                    "old_provider_account_id": old_provider_id,
                    "new_provider": new_provider,
                    "new_provider_account": new_provider_account,
                    "new_profile": new_profile,
                    "split_type": split_type,
                    "split_value": split_value,
                    "penalty": penalty,
                    "reason": item_reason.strip()[:255],
                    "original_share": item.get("original_share"),
                }
            )

        reason = request.data.get("reason") or "转单"
        if not isinstance(reason, str):
            return error_response(400, "TRANSFER_PENALTY_REFUSED", "转单原因须为文本")
        reason = reason.strip()[:255]
        precise_penalty = penalty_units == COIN_HUNDREDTHS and any(cmd["penalty"] for cmd in parsed)
        if precise_penalty and not request_key__transfer_penalties(original_id):
            return error_response(400, "TRANSFER_PENALTY_REFUSED", "罚款须提供原操作编号")
        incoming_ids = {cmd["new_provider_account"].pk for cmd in parsed}
        penalty_ids = {cmd["old_provider_account_id"] for cmd in parsed if precise_penalty and cmd["penalty"]}
        participant_ids = incoming_ids | {cmd["old_provider_account_id"] for cmd in parsed}
        try:
            lifecycle = capture_transfer_lifecycle(
                [(cmd["old_provider_account_id"], cmd["new_provider_account"].pk) for cmd in parsed]
            )
            ensure_provider_dispatch_locks(participant_ids)
            with transaction.atomic(), ExitStack() as scopes:
                admit_wallet_write()
                # The formal points scope already locks the order and store funds.
                lock_transfer_lifecycle(lifecycle)
                scopes.enter_context(
                    revision_scope(
                        order.pk,
                        outgoing_accounts={cmd["old_provider_account_id"] for cmd in parsed},
                        native_command=requested_native,
                    )
                )
                lifecycle_cycles = (
                    {account.pk: account.business_cycle for account in lifecycle[0]} if lifecycle is not None else None
                )
                locked_order = Order.objects.select_for_update().get(pk=order.pk)
                if locked_order.wallet_split_snapshot is not None:
                    raise IllegalTransitionError('该订单已按原陪玩冻结分账，暂不支持改派或转单')
                original_transfer = replay_ordinary(locked_order, request) or replay_penalty(locked_order, request)
                if original_transfer is not None:
                    return original_transfer
                if locked_order.status != Order.Status.IN_SERVICE:
                    raise IllegalTransitionError("订单状态已变更，无法转单")
                # Serialize persisted payment evidence with refund and settlement
                # before using it to authorize any part of this transfer.
                lock_order_money()
                precise_plan = OrderPreciseSettlement.objects.select_for_update().filter(order=locked_order).first()
                native_points = requested_native and uses_native_payment(locked_order)
                if requested_native and precise_plan is None and not native_points:
                    raise IllegalTransitionError("原百分位付款或分账已变化，请刷新订单")
                if (
                    precise_plan is None
                    and not native_points
                    and locked_order.transactions.filter(
                        tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS
                    ).exists()
                ):
                    raise IllegalTransitionError("百分位转单的原付款分账待核对")
                prelock_order_receipts(locked_order)
                in_flight_principal = enabled_for_order(locked_order)
                in_flight_refund = refunded_transfer_permits(locked_order)
                positive_execution = None
                if positive_before_first_hint and not in_flight_refund:
                    try:
                        positive_execution = verify_positive_pretransfer(locked_order, before=timezone.now())[0]
                        in_flight_refund = bool(positive_execution)
                    except DjangoValidationError as exc:
                        raise IllegalTransitionError("转单前退款原协商待核对") from exc
                if positive_before_first_hint and in_flight_refund:
                    attribution = (
                        OrderOriginalAttribution.objects.select_for_update().filter(order=locked_order).first()
                    )
                    coverage = (
                        OrderSegmentFinancialCoverage.objects.select_for_update()
                        .filter(attribution=attribution)
                        .first()
                        if attribution
                        else None
                    )
                    review_reason = "协商退款后原价份额待核对"
                    if (
                        not attribution
                        or not coverage
                        or attribution.status != "REVIEW"
                        or attribution.review_reason != review_reason
                        or coverage.status != "REVIEW"
                        or coverage.review_reason != review_reason
                        or coverage.source != "WALLET_NO_POINTS"
                        or coverage.deal_amount != locked_order.amount
                        or attribution.original_amount != locked_order.original_amount
                        or sum(attribution.segments.values_list("original_share", flat=True))
                        != attribution.original_amount + attribution.rounding_surplus
                    ):
                        raise IllegalTransitionError("退款后的原价参与份额待核对")
                    attribution.status, attribution.review_reason = "ACTIVE", ""
                    attribution.save(update_fields=["status", "review_reason"])
                    coverage.status, coverage.review_reason = "ACTIVE", ""
                    coverage.save(update_fields=["status", "review_reason"])
                if refunded_transfer_hint and not in_flight_refund:
                    raise IllegalTransitionError("退款后转单资金凭证已变化，请先核对")
                if (
                    standard_transfer_enabled
                    and not segment_capture_enabled()
                    and not in_flight_principal
                    and not in_flight_refund
                ):
                    raise IllegalTransitionError("订单付款或分段事实已变化，请先核对")
                if (
                    completion_transfer_test
                    and not completion_transfer_order_eligible(locked_order)
                    and not in_flight_refund
                ):
                    raise IllegalTransitionError("订单付款或退款状态已变化，请先核对")
                subsidy_segment = OrderSegmentFinancialCoverage.objects.filter(
                    attribution__order=locked_order, source="PLATFORM_SUBSIDY"
                ).exists()
                if OrderPlatformSubsidy.objects.filter(order=locked_order).exists():
                    if (
                        not subsidy_segment
                        or not transfer_testing_enabled()
                        or locked_order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
                    ):
                        raise IllegalTransitionError("安全箱服务中转单的逐段补贴和结算尚未接通")
                if (
                    locked_order.room_required_snapshot is True
                    and locked_order.settlement_mode == Order.SettlementMode.COMPLETION
                ):
                    raise IllegalTransitionError("房间订单仍使用旧结算模式，请先核对并迁移后再转单")
                if segment_enforcement_enabled() or in_flight_principal:
                    if OrderSegmentFinancialCoverage.objects.filter(attribution__order=locked_order).exists():
                        if not segment_capture_enabled() and not in_flight_principal and not in_flight_refund:
                            raise IllegalTransitionError("分段成交记录暂不可用，请先恢复记录后再转单")
                        if (
                            locked_order.settlement_mode == Order.SettlementMode.COMPLETION
                            and not completion_transfer_test
                        ):
                            raise IllegalTransitionError("该订单仍使用旧结算模式，请先完成结算规则迁移")
                        if any(cmd["split_value"] for cmd in parsed):
                            raise IllegalTransitionError("分段订单不支持手工填写旧收益分配，请按原价份额核算")
                if negotiated_aftersale_blocks_completion(locked_order):
                    raise IllegalTransitionError("售后处理中，请先处理售后再转单")
                if DirectPaymentIntent.objects.filter(order_id=locked_order.pk).exists():
                    raise IllegalTransitionError("微信支付订单转单及结算尚未开放")
                if subsidy_segment:
                    try:
                        _locked_subsidy_shares(locked_order)
                    except SettlementError as exc:
                        raise IllegalTransitionError("安全箱原补贴及抽成快照待核对") from exc
                third_transfer_capture = None
                if needs_integrated_processing(locked_order) and not native_points:
                    if not points_transfer_capture_enabled():
                        raise IllegalTransitionError("积分订单转单的资金处理尚未接通")
                    try:
                        if locked_order.refund_records.exists():
                            with verification_scope(locked_order):
                                if locked_order.refund_records.count() >= 3:
                                    third_transfer_capture = capture_locked(locked_order)
                                elif locked_order.refund_records.count() == 2:
                                    plan_locked(locked_order.pk, allow_in_service=True)
                                else:
                                    plan_refunded_transfer(locked_order.pk)
                                if locked_order.refund_records.count() < 3:
                                    verify_order_funding(locked_order.pk, allow_unstarted=True)
                        elif funding_revision_active(locked_order):
                            locked_deal(locked_order, allow_existing_allocations=True)
                            verify_order_funding(locked_order.pk, allow_unstarted=True)
                        elif not OrderOriginalShareTransfer.objects.filter(
                            previous_segment__attribution__order=locked_order
                        ).exists():
                            locked_deal(locked_order)
                            plan_verified_order(locked_order.pk)
                        else:
                            locked_deal(locked_order)
                    except (rest_serializers.ValidationError, ValueError, DatabaseError) as exc:
                        raise IllegalTransitionError("积分订单付款或收益快照待核对") from exc
                game_catalog = None
                if locked_order.game_commission_snapshot or standard_transfer_enabled:
                    coverage = (
                        OrderSegmentFinancialCoverage.objects.select_for_update()
                        .filter(attribution__order=locked_order)
                        .first()
                    )
                    if (
                        (locked_order.game_commission_snapshot and not game_transfer_enabled)
                        or not coverage
                        or coverage.attribution.status != "ACTIVE"
                        or (
                            coverage.status != "ACTIVE"
                            and not (
                                coverage.status == "REVIEW"
                                and coverage.review_reason in (TRANSFER_REVIEW, TRANSFER_RATE_REVIEW)
                            )
                        )
                    ):
                        raise IllegalTransitionError("游戏订单的分段资金记录不完整，请先核对")
                    game_catalog = ServiceItem.objects.select_for_update().get(pk=locked_order.service_id)
                    locked_order._state.fields_cache["service"] = game_catalog
                lock_provider_dispatch(participant_ids)
                provider_cycles = (
                    lifecycle_cycles
                    if lifecycle_cycles is not None
                    else lock_incoming_cycles(incoming_ids | penalty_ids)
                )
                if any(
                    type(provider_cycles.get(pk)) is not int or provider_cycles[pk] <= 0
                    for pk in incoming_ids | penalty_ids
                ):
                    raise IllegalTransitionError("转入陪玩业务周期待核对")
                if not locked_order.providers.exists() and locked_order.provider_id:
                    OrderProvider.objects.create(
                        order=locked_order,
                        provider_id=locked_order.provider_id,
                        provider_account_id=locked_order.provider_account_id,
                        provider_name_snapshot=locked_order.provider_name_snapshot,
                        settlement_base=locked_order.amount,
                        provider_income=locked_order.provider_income,
                        commission_rate=locked_order.commission_rate,
                        commission_type=locked_order.commission_type,
                        commission_fixed=locked_order.commission_fixed
                        if locked_order.commission_type == "FIXED"
                        else 0,
                    )
                rows = {
                    row.provider_account_id: row
                    for row in locked_order.providers.select_for_update().all()
                    if row.provider_account_id
                }
                if lifecycle_cycles is not None and any(
                    row.provider_account_id in lifecycle_cycles
                    and row.provider_business_cycle != lifecycle_cycles[row.provider_account_id]
                    for row in rows.values()
                ):
                    raise IllegalTransitionError("转单陪玩原席位来源周期待核对")

                terminated_segment = None
                if required_team_size(locked_order) == 2:
                    active_ids = {row.provider_account_id for row in rows.values() if not row.released_at}
                    closed_account = terminated_before_transfer(locked_order)
                    if closed_account is None and not marked_execution_id(locked_order) and in_flight_refund:
                        earlier_transfer = (
                            OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=locked_order)
                            .order_by("created_at", "pk")
                            .first()
                        )
                        try:
                            prior_execution = (
                                positive_execution
                                or verify_positive_pretransfer(
                                    locked_order,
                                    before=earlier_transfer.created_at if earlier_transfer else timezone.now(),
                                )[0]
                            )
                            if len(prior_execution.proposal.affected_accounts) == 1:
                                closed_account = prior_execution.proposal.affected_accounts[0]
                                terminated_segment = verified_terminated_segment(locked_order, prior_execution)
                        except DjangoValidationError:
                            # Other supported transferred-order agreements use
                            # their existing team-size rules.
                            pass
                    if closed_account is not None and (
                        len(active_ids) != 1 or any(cmd["old_provider_account_id"] not in active_ids for cmd in parsed)
                    ):
                        raise IllegalTransitionError("请从当前仍在履约的席位安排转单")
                    for cmd in parsed:
                        active_ids.discard(cmd["old_provider_account_id"])
                        active_ids.add(cmd["new_provider_account"].pk)
                    if len(active_ids) != (1 if closed_account is not None else 2):
                        raise IllegalTransitionError("双陪转单后须保留两名不同的在单陪玩，不能合并为一人")

                # Cash-deposit refunds lock profile -> wallet. Lock every old
                # and new profile up front in one deterministic order; taking
                # an old wallet first would invert that order even at zero fine.
                profile_user_ids = {row.provider_id for row in rows.values() if row.provider_id}
                profile_user_ids.update(cmd["new_provider"].pk for cmd in parsed)
                locked_profiles = {
                    profile.user_id: profile
                    for profile in EscortProfile.objects.select_for_update()
                    .filter(user_id__in=profile_user_ids)
                    .order_by("user_id")
                }
                # A converted reservation still owns its original time slot.
                # Check the incoming provider while holding the same profile
                # lock used by reservation creation, then transfer the active
                # assignment in this transaction. The old slot is released by
                # the assignment change only after this check succeeds.
                booking = Reservation.objects.filter(
                    order_id=locked_order.pk, status=Reservation.Status.CONVERTED
                ).first()
                if booking:
                    for cmd in parsed:
                        account = cmd["new_provider_account"]
                        profile = locked_profiles.get(cmd["new_provider"].pk)
                        if not profile or profile.account_id != account.pk:
                            raise IllegalTransitionError("转入陪玩档案已变化，请刷新后重试")
                        try:
                            validate_reservation_schedule(profile, booking.start_time, booking.end_time)
                        except ReservationError as exc:
                            raise IllegalTransitionError("转入陪玩设置的接单档期未覆盖原预约时段") from exc
                        if (
                            find_conflicting_reservations(
                                account, booking.start_time, booking.end_time, exclude_id=booking.pk
                            )
                            .select_for_update()
                            .exists()
                        ):
                            raise IllegalTransitionError("转入陪玩在原预约时段已有其他预约")

                # ---- 产能闸门：转入方还接不接得下 ----
                #
                # 必须在锁内做：入参解析段（上面那个 for item in transfers）跑在
                # 事务外，那里查完到这里落库之间是敞开的。
                #
                # 这里用「已校验过的 account 集合」而不是 {account_id: 新增数}
                # 计数器，因为 transfer 是 detail action，整批指令作用于**同一笔**
                # locked_order —— 一个人在本批次里最多新增 1 单，不存在累加。
                # 同一个新打手被重复指定也只占一个名额；双陪已在上方校验
                # 最终人数，历史单陪仍保留合并份额的兼容行为。
                #
                # 转出方释放自己的名额，不能抵扣另一名转入方的占用。
                capacity_checked = set()
                for cmd in parsed:
                    new_account_id = cmd["new_provider_account"].pk
                    if new_account_id in capacity_checked:
                        continue
                    capacity_checked.add(new_account_id)
                    new_profile = cmd["new_profile"]
                    new_provider = cmd["new_provider"]
                    new_profile.refresh_from_db()
                    new_name = new_provider.nickname or new_provider.username
                    if new_profile.status == EscortProfile.Status.OFFLINE:
                        raise IllegalTransitionError(f"{new_name} 当前不可接单")
                    if not EscortSchedule.provider_is_scheduled_now(new_provider):
                        raise IllegalTransitionError(f"{new_name} 当前不在接单档期")
                    reject = acceptance_error(
                        new_profile,
                        locked_order,
                        allow_refund_recovery=recovery_transfer_enabled,
                        refund_recovery_order_id=locked_order.pk if recovery_transfer_enabled else None,
                    )
                    if reject:
                        raise IllegalTransitionError(reject)
                    reject = _capacity_reject_reason(
                        new_account_id,
                        display_name=(new_profile.display_name or new_provider.nickname or new_provider.username),
                        exclude_order_ids=[locked_order.pk],
                    )
                    if reject:
                        raise IllegalTransitionError(reject)

                if game_catalog is not None:
                    if locked_order.game_commission_snapshot:
                        for cmd in parsed:
                            cmd["_segment_game_plan"] = lock_transfer_snapshot(
                                locked_order, game_catalog, provider=cmd["new_profile"]
                            )
                    else:
                        plans = lock_standard_transfer_plans(
                            locked_order,
                            game_catalog,
                            [cmd["new_profile"] for cmd in parsed],
                            capture_fixed_rule=precise_plan is not None,
                        )
                        for cmd in parsed:
                            cmd["_segment_commission_plan"] = plans[cmd["new_provider_account"].pk]
                native_transfer = None
                if precise_plan or native_points:
                    if not request_key__transfer_penalties(original_id):
                        raise IllegalTransitionError("百分位转单须提供原操作编号")
                    native_transfer = prepare(
                        locked_order,
                        precise_plan,
                        list(rows.values()),
                        parsed,
                        locked_profiles,
                        penalty_units=penalty_units,
                    )
                from orders.transfer_limit import record_locked

                penalty_operator = request.account
                outgoing_wallets = {}
                if precise_penalty:
                    for account_id in sorted(penalty_ids):
                        assignment = rows.get(account_id)
                        if assignment is None or assignment.settled_at or assignment.released_at:
                            raise IllegalTransitionError("所选原打手不在本单未结算打手中")
                        outgoing_wallets[account_id] = get_wallet(
                            user_id=assignment.provider_id, account_id=account_id, for_update=True
                        )
                receipt_scope = NATIVE_TRANSFER_SCOPE if native_transfer else penalty_scope
                ordinary_request = terminated_segment is not None and not (native_transfer or precise_penalty)
                ordinary_revision = None
                if ordinary_request:
                    if not request_key__transfer_penalties(original_id):
                        raise IllegalTransitionError("普通主退后转单须提供原操作编号")
                    receipt_scope = ordinary_transfer_scope
                if native_transfer or precise_penalty or ordinary_request:
                    penalty_operator = current_transfer_staff(request.account)
                    allowed, duplicate = claim_fund_write(
                        account=request.account, request_id=original_id, scope=receipt_scope
                    )
                    if not allowed:
                        raise TransferPenaltyConflict(duplicate)
                seat_events = record_locked(
                    locked_order,
                    [(cmd["old_provider_account_id"], cmd["new_provider_account"].pk) for cmd in parsed],
                    terminated_segment=terminated_segment,
                )
                last_new_provider = None
                last_new_provider_account = None
                transfer_at = timezone.now()
                penalty_receipts = []
                for cmd, seat_event in zip(parsed, seat_events, strict=True):
                    old_row = rows.get(cmd["old_provider_account_id"])
                    if old_row is None or old_row.settled_at or old_row.released_at:
                        raise IllegalTransitionError("所选原打手不在本单未结算打手中")
                    funded_share = None
                    funded_old = funded_new = 0
                    if getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
                        funded_share = (
                            OrderPlatformSubsidyShare.objects.select_for_update().filter(assignment=old_row).first()
                        )
                        if funded_share:
                            if funded_share.paid_at:
                                raise IllegalTransitionError("原陪玩的平台补贴已结算，请核对后处理")
                            current_pool = funded_share.amount - funded_share.retained_amount
                            if current_pool < 0:
                                raise IllegalTransitionError("历史补贴份额待核对")
                            kept = (
                                min(cmd["split_value"], current_pool)
                                if cmd["split_type"] == OrderProvider.CommissionType.FIXED
                                else current_pool * cmd["split_value"] // 100
                            )
                            funded_old = funded_share.retained_amount + kept
                            funded_new = current_pool - kept
                    pool = old_row.provider_income
                    if cmd["split_type"] == OrderProvider.CommissionType.FIXED:
                        old_income = min(cmd["split_value"], pool)
                    else:
                        old_income = pool * cmd["split_value"] // 100
                    new_income = pool - old_income
                    # 结算基数同步拆分：旧行定格到它实拿的部分，剩余基数随份额
                    # 转给新行，保证全单 sum(settlement_base) 始终等于实付金额。
                    old_base_kept = min(old_income, old_row.settlement_base)
                    transferred_base = old_row.settlement_base - old_base_kept

                    # 旧打手：结算入账应得份额
                    old_wallet = outgoing_wallets.get(old_row.provider_account_id) or get_wallet(
                        user_id=old_row.provider_id,
                        account_id=old_row.provider_account_id,
                        for_update=True,
                    )
                    post_old_income = (
                        old_income
                        and locked_order.settlement_mode == Order.SettlementMode.COMPLETION
                        and not completion_transfer_test
                    )
                    if old_wallet.coin_units_per_coin != LEGACY_COIN_UNITS and post_old_income:
                        raise IllegalTransitionError("原陪玩收益的记账单位待核对")
                    if post_old_income:
                        before = old_wallet.balance
                        old_wallet.balance += old_income
                        old_wallet.save(update_fields=["balance"])
                        Transaction.objects.create(
                            wallet=old_wallet,
                            order=locked_order,
                            amount=old_income,
                            tx_type=Transaction.TxType.INCOME,
                            balance_before=before,
                            balance_after=old_wallet.balance,
                            remark=f"转单结算：{locked_order.order_no}",
                        )
                    # 旧打手：扣罚款（余额不足则整笔失败）
                    penalty = cmd["penalty"]
                    if penalty:
                        old_profile = locked_profiles.get(old_row.provider_id)
                        if not old_profile or (
                            precise_penalty
                            and old_row.provider_business_cycle != provider_cycles.get(old_row.provider_account_id)
                        ):
                            raise IllegalTransitionError("转单罚款的原陪玩档案或周期待核对")
                        penalty_receipts.append(
                            post_penalty(
                                locked_order,
                                old_wallet,
                                old_profile,
                                seat_event,
                                amount=penalty,
                                units=penalty_units,
                                reason=cmd["reason"],
                                operator=penalty_operator,
                                operator_user=request.legacy_user,
                            )
                        )
                        transaction.on_commit(lambda wallet=old_wallet: notify_wallet_update(wallet))

                    # 旧打手行：定格已结算份额与对应基数，并标记已结算
                    old_row.provider_income = old_income
                    old_row.settlement_base = old_base_kept
                    if locked_order.commission_type == "FIXED":
                        old_row.commission_type = OrderProvider.CommissionType.FIXED
                        old_row.commission_rate = 0
                        old_row.commission_fixed = old_base_kept - old_income
                    old_row.released_at = transfer_at
                    if (
                        locked_order.settlement_mode == Order.SettlementMode.COMPLETION
                        and not completion_transfer_test
                        and not (funded_share and funded_old)
                    ):
                        old_row.settled_at = timezone.now()
                    old_row.save(
                        update_fields=[
                            "provider_income",
                            "settlement_base",
                            "settled_at",
                            "released_at",
                            "commission_type",
                            "commission_rate",
                            "commission_fixed",
                        ]
                    )
                    # 旧打手退出本单：按他手上是否还有别的单来定状态，
                    # 不能一律置空闲（他可能同时在跑另一笔订单）。
                    refresh_escort_status(
                        account_ids=[old_row.provider_account_id],
                        provider_ids=[old_row.provider_id],
                        exclude_order_ids=[locked_order.pk],
                    )

                    # 新打手行：承接剩余份额与剩余基数，订单完成时结算。
                    # 基数必须跟着份额一起转移，不能再取整单金额，
                    # 否则 sum(settlement_base) 会膨胀，超额分账又会重新打开。
                    new_provider = cmd["new_provider"]
                    new_name = cmd["new_profile"].display_name or new_provider.nickname or new_provider.username
                    new_row, created = OrderProvider.objects.get_or_create(
                        order=locked_order,
                        provider_account=cmd["new_provider_account"],
                        defaults={
                            "provider": new_provider,
                            "provider_business_cycle": provider_cycles[cmd["new_provider_account"].pk],
                            "provider_name_snapshot": new_name,
                            "settlement_base": transferred_base,
                            "commission_type": OrderProvider.CommissionType.FIXED
                            if locked_order.commission_type == "FIXED"
                            else OrderProvider.CommissionType.PERCENT,
                            "commission_rate": 0
                            if locked_order.commission_type == "FIXED"
                            else locked_order.commission_rate,
                            "commission_fixed": transferred_base - new_income
                            if locked_order.commission_type == "FIXED"
                            else 0,
                            "provider_income": new_income,
                        },
                    )
                    if not created:
                        if (
                            funded_share
                            and OrderPlatformSubsidyShare.objects.filter(
                                assignment=new_row, paid_at__isnull=False
                            ).exists()
                        ):
                            raise IllegalTransitionError("该陪玩已收到本单平台补贴，不能重新转入")
                        if new_row.settled_at and new_row.provider_income > 0:
                            raise IllegalTransitionError("该打手已收到本单转单结算收益，不能重新转入同一历史订单")
                        if new_row.released_at and locked_order.escort_mode == Order.EscortMode.DOUBLE:
                            # Keep the old report image as evidence, but require
                            # a fresh completion action for this assignment.
                            new_row.team_completion_pending = True
                        new_row.provider_income += new_income
                        new_row.settlement_base += transferred_base
                        if locked_order.commission_type == "FIXED":
                            new_row.commission_type = OrderProvider.CommissionType.FIXED
                            new_row.commission_rate = 0
                            new_row.commission_fixed = new_row.settlement_base - new_row.provider_income
                        new_row.settled_at = None
                        new_row.released_at = None
                        new_row.provider_business_cycle = provider_cycles[cmd["new_provider_account"].pk]
                        new_row.save(
                            update_fields=[
                                "provider_income",
                                "settlement_base",
                                "settled_at",
                                "released_at",
                                "commission_type",
                                "commission_rate",
                                "commission_fixed",
                                "team_completion_pending",
                                "provider_business_cycle",
                            ]
                        )
                    if funded_share:
                        funded_share.amount = funded_old
                        funded_share.save(update_fields=["amount"])
                        if (
                            locked_order.settlement_mode == Order.SettlementMode.COMPLETION
                            and funded_old
                            and not locked_order.aftersales.filter(status="OPEN").exists()
                        ):
                            if settle_platform_subsidy_share(funded_share.pk, transferring_order=locked_order):
                                old_row.settled_at = timezone.now()
                                old_row.save(update_fields=["settled_at"])
                        replacement, was_created = OrderPlatformSubsidyShare.objects.get_or_create(
                            subsidy=funded_share.subsidy, assignment=new_row, defaults={"amount": funded_new}
                        )
                        if not was_created:
                            replacement.retained_amount = replacement.amount
                            replacement.amount += funded_new
                            replacement.save(update_fields=["amount", "retained_amount"])
                    mark_escort_busy(
                        provider_ids=[new_provider.id],
                        account_ids=[cmd["new_provider_account"].pk],
                    )
                    last_new_provider = new_provider
                    last_new_provider_account = cmd["new_provider_account"]

                # 订单主打手快照更新为最后转入的新打手
                if last_new_provider is not None:
                    locked_order.provider = last_new_provider
                    locked_order.provider_account = last_new_provider_account
                    profile = getattr(last_new_provider, "escort_profile", None)
                    locked_order.provider_name_snapshot = (
                        (profile.display_name if profile else "")
                        or last_new_provider.nickname
                        or last_new_provider.username
                    )
                    locked_order.save(
                        update_fields=[
                            "provider",
                            "provider_account",
                            "provider_name_snapshot",
                        ]
                    )

                # Existing evidence drafts were created at entry with the old
                # share. Keep those drafts aligned with the transferred shares;
                # submitted/audited reports remain historical records.
                changed_accounts = {cmd["old_provider_account_id"] for cmd in parsed}
                changed_accounts.update(cmd["new_provider_account"].pk for cmd in parsed)
                changed_shares = {
                    row.provider_account_id: row
                    for row in locked_order.providers.filter(provider_account_id__in=changed_accounts)
                }
                for draft in ProviderReport.objects.select_for_update().filter(
                    order=locked_order, provider_account_id__in=changed_accounts, status=ProviderReport.Status.DRAFT
                ):
                    share = changed_shares.get(draft.provider_account_id)
                    if share and (
                        draft.amount != share.settlement_base or draft.commission_rate != share.commission_rate
                    ):
                        draft.amount = share.settlement_base
                        draft.commission_rate = share.commission_rate
                        draft.save(update_fields=["amount", "commission_rate", "updated_at"])
                        transaction.on_commit(lambda draft=draft: notify_report_update(draft))

                try:
                    record_work_transfer(locked_order, parsed, at=transfer_at, operator=request.account)
                except ValueError as exc:
                    raise IllegalTransitionError(str(exc)) from exc
                service_transferred(
                    locked_order,
                    parsed,
                    operator=request.account,
                    at=transfer_at,
                    terminated_segment=terminated_segment,
                )
                zero_followup_transfer = False
                if not needs_integrated_processing(locked_order):
                    zero_id = marked_execution_id(locked_order)
                    if (
                        zero_id
                        and OrdinaryPostRefundTransferRevision.objects.filter(
                            order=locked_order, snapshot__zero_pretransfer_execution_id=zero_id
                        ).exists()
                        and OrdinaryTransferFollowupRound.objects.filter(
                            order=locked_order, execution__termination_processed_at__isnull=False
                        ).exists()
                    ):
                        from orders.ordinary_post_refund_transfer import record_locked

                        events = _locked_transfer_events(locked_order, transfer_at)
                        if len(events) != len(parsed):
                            raise IllegalTransitionError("追加退款后转单的履约事实缺失")
                        try:
                            for event in events:
                                revision = record_locked(locked_order, event)
                                release_transfer_funding(revision)
                        except (rest_serializers.ValidationError, ValueError) as exc:
                            raise IllegalTransitionError("追加退款后转单资金版本待核对") from exc
                        zero_followup_transfer = True
                if (
                    not zero_followup_transfer
                    and not needs_integrated_processing(locked_order)
                    and not locked_order.refund_records.exists()
                    and not OrderTransferNegotiationEvidence.objects.filter(order=locked_order).exists()
                ):
                    zero_before_transfer = bool(marked_execution_id(locked_order))
                    if zero_before_transfer or (
                        OrderAddonPayment.objects.filter(intent__order=locked_order).exists()
                        and OrderPointsFundingAllocation.objects.filter(service_order=locked_order).exists()
                    ):
                        events = _locked_transfer_events(locked_order, transfer_at)
                        if len(events) != len(parsed):
                            raise IllegalTransitionError("主单退款前转单的履约事实缺失")
                        try:
                            for event in events:
                                revision = record_pre_main_locked(locked_order, event)
                                release_pre_main_transfer(revision)
                        except (rest_serializers.ValidationError, ValueError) as exc:
                            raise IllegalTransitionError("主单退款前转单资金版本待核对") from exc
                if not needs_integrated_processing(locked_order) and (
                    positive_before_first_hint
                    or OrderTransferNegotiationEvidence.objects.filter(
                        order=locked_order, execution__termination_processed_at__isnull=False
                    ).exists()
                    or OrdinaryPostRefundTransferRevision.objects.filter(
                        order=locked_order, snapshot__positive_pretransfer_execution_id__isnull=False
                    ).exists()
                ):
                    if ordinary_transfer_permits(locked_order):
                        from orders.ordinary_post_refund_transfer import record_locked

                        events = _locked_transfer_events(locked_order, transfer_at)
                        if len(events) != len(parsed):
                            raise IllegalTransitionError("退款后转单的履约事实缺失")
                        try:
                            for event in events:
                                revision = record_locked(locked_order, event)
                                release_post_refund(revision)
                                ordinary_revision = revision
                        except (rest_serializers.ValidationError, ValueError) as exc:
                            raise IllegalTransitionError("退款后转单资金版本待核对") from exc
                if subsidy_segment:
                    try:
                        sync_transfer_shares(locked_order)
                    except SettlementError as exc:
                        raise IllegalTransitionError("安全箱逐段补贴待核对") from exc
                if (
                    needs_integrated_processing(locked_order)
                    and funding_revision_active(locked_order)
                    and not native_points
                ):
                    try:
                        if locked_order.refund_records.exists():
                            events = _locked_transfer_events(locked_order, transfer_at)
                            if len(events) != 1 or len(parsed) != 1:
                                raise IllegalTransitionError("积分退款后转单须逐席办理")
                            with verification_scope(locked_order):
                                if locked_order.refund_records.count() >= 3:
                                    if third_transfer_capture is None:
                                        raise IllegalTransitionError("第三轮转单缺少原资金预核")
                                    record_third_transfer(locked_order, events[0], third_transfer_capture)
                                else:
                                    record_points_refunded_transfer(locked_order, events[0], allow_pending=True)
                        else:
                            record_latest_revision_locked(locked_order)
                    except (rest_serializers.ValidationError, ValueError, DatabaseError) as exc:
                        raise IllegalTransitionError("积分转单补资调整凭证待核对") from exc
                if recovery_transfer_enabled and not native_transfer:
                    try:
                        reserve_many([cmd["new_profile"] for cmd in parsed], locked_order, allow_in_service=True)
                    except ValueError as exc:
                        raise IllegalTransitionError(str(exc)) from exc
                invalidate_for_transfer_locked(locked_order, request.account)
                transfer_log = log_only(
                    locked_order,
                    action=OrderStatusLog.Action.TRANSFER,
                    operator=request.legacy_user,
                    operator_account=request.account,
                    reason=reason,
                )
                if native_transfer:
                    penalty = {"line": penalty_receipts[0], "reason": parsed[0]["reason"]} if penalty_receipts else None
                    native_event = record_native_transfer(
                        locked_order, native_transfer, transfer_at, seat_events[0], transfer_log, penalty=penalty
                    )
                record_or_schedule(
                    locked_order,
                    transfer_log,
                    seat_events,
                    rows,
                    transferred_at=transfer_at,
                    subsidy_segment=subsidy_segment,
                )
                order = locked_order
                transaction.on_commit(lambda: notify_order_update(order))
                if ordinary_request:
                    if not ordinary_revision or len(seat_events) != 1:
                        raise IllegalTransitionError("原转单及资金凭证待核对")
                    data = {
                        **self.get_serializer(order).data,
                        "ordinary_transfer_receipt": {
                            "client_request_id": original_id,
                            "operator_cycle": request.account.business_cycle,
                            "revision_id": ordinary_revision.pk,
                            "seat_event_id": seat_events[0].pk,
                            "transfer_log_id": transfer_log.pk,
                        },
                    }
                    return fund_success(request, receipt_scope, data=data, msg="转单成功")
                if native_transfer or precise_penalty:
                    data = dict(self.get_serializer(order).data)
                    if native_transfer:
                        data["native_transfer_receipt"] = {
                            "order_id": order.pk,
                            "client_request_id": original_id,
                            "operator_cycle": penalty_operator.business_cycle,
                            "transfer_log_id": transfer_log.pk,
                            "event_id": native_event.pk,
                        }
                    if precise_penalty:
                        data["transfer_penalty_receipt"] = {
                            "order_id": order.pk,
                            "client_request_id": original_id,
                            "operator_cycle": penalty_operator.business_cycle,
                            "coin_units_per_coin": penalty_units,
                            "transfer_log_id": transfer_log.pk,
                            "penalties": penalty_receipts,
                        }
                    return fund_success(request, receipt_scope, data=data, msg="转单成功")
        except TransferPenaltyUnitChanged as exc:
            return error_response(409, "WALLET_UNIT_CHANGED", str(exc))
        except TransferPenaltyConflict as exc:
            original_transfer = replay_ordinary(order, request) or replay_penalty(order, request)
            if original_transfer is not None:
                return original_transfer
            return error_response(409, "REQUEST_ID_CONFLICT", str(exc))
        except WalletBookWritePaused:
            original_transfer = replay_ordinary(order, request) or replay_penalty(order, request)
            if original_transfer is not None:
                return original_transfer
            raise
        except WalletAddressingError:
            if not precise_penalty:
                raise
            return error_response(409, "TRANSFER_PENALTY_REFUSED", "转单罚款的钱包归属待核对")
        except IllegalTransitionError as exc:
            return Response(
                {
                    "code": 400,
                    "msg": str(exc) or "转单失败",
                    **(
                        {"errorCode": "TRANSFER_PENALTY_REFUSED"}
                        if precise_penalty
                        else {"errorCode": "SERVICE_TRANSFER_REFUSED"}
                        if requested_native
                        else {}
                    ),
                }
            )

        return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "转单成功"})

    @action(detail=False, methods=["get"], url_path="suggest-commission")
    def suggest_commission(self, request):
        """派单时按 service_id + provider_id 解析适用抽成率(%)。

        返回 source（来源层级）与 source_label（可读来源），便于客服知晓抽成依据。
        """

        service_id = request.query_params.get("service_id")
        provider_id = request.query_params.get("provider_id")
        if not service_id:
            return error_from_status(400, "缺少 service_id")
        try:
            service = ServiceItem.objects.get(id=service_id)
        except ServiceItem.DoesNotExist:
            return error_from_status(404, "服务不存在")
        escort_profile = None
        if provider_id:
            escort_profile = (
                EscortProfile.objects.filter(
                    account_id=provider_id,
                    account__account_type=ClubAccount.AccountType.PROVIDER,
                )
                .select_related("level")
                .first()
            )
        promotion = resolve_active_promotion(service) if promotion_available_for_new_order() else None
        try:
            amount = integer(
                request.query_params.get("amount", service.price * service.billing_provider_count), "订单金额"
            )
            data = quote(
                service,
                amount,
                profile=escort_profile,
                promotion=promotion,
                override=override_from(request.query_params),
            )
        except PricingError as exc:
            return error_from_status(400, str(exc))
        source = data["commission_source"]
        label_map = {
            "promotion": f"活动定价（{promotion.title}）" if promotion else "活动定价",
            "level": f"等级抽成（{escort_profile.level.name}）"
            if escort_profile and getattr(escort_profile, "level", None)
            else "等级抽成",
            "service": "商品抽成",
            "global": "全局默认",
            "club_companion": "陪玩单统一20%",
            "club_experience": "体验单：低于100元整单抽3元，100元及以上抽10%",
        }
        if source in label_map:
            data["source_label"] = data["commission_source_label"] = label_map[source]
        return Response({"code": 0, "data": data})

    @action(detail=False, methods=["post"], url_path="dispatch")
    def quick_dispatch(self, request):
        result = self._recoverable_dispatch(request)
        if (
            "fundResult" not in result.data
            or str(request.data.get("coin_units_per_coin")) != "100"
            or transaction.get_connection().vendor != "mysql"
        ):
            return result

        try:
            with read_wallet_book():
                actor = ClubAccount.objects.filter(
                    pk=request.account.pk, business_cycle=request.account.business_cycle
                ).first()
                if actor and getattr(settings, "LEGACY_FORCE_AUTH_COMPAT", False):
                    actor._legacy_is_superuser = getattr(request.account, "_legacy_is_superuser", False)
                if not staff_can(actor, "order:dispatch"):
                    return error_from_status(403, "无权查看原代单付款回执")
                saved = result.data["fundResult"]
                verify_checkout_receipt(actor, request.data, saved.get("data") if isinstance(saved, dict) else None)
        except rest_serializers.ValidationError:
            return error_response(409, "DISPATCH_PAYMENT_RECEIPT_REVIEW", "原代单付款凭证待核对，请保留原请求编号")
        except (DatabaseError, InterfaceError, ValueError):
            return error_response(503, "WALLET_BOOK_READ_UNAVAILABLE", "钱包账本暂不可核对，请稍后重试")
        return result

    @recover_fund_result("admin.dispatch")
    def _recoverable_dispatch(self, request):

        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            customer = _business_account(request.data.get("customer_id"), ClubAccount.AccountType.BOSS)
            if not customer:
                return error_from_status(404, "老板不存在")
            mapping = LegacyAccountMap.objects.filter(account=customer).first()
            legacy = User.objects.filter(pk=mapping.legacy_user_id).first() if mapping else None
            try:
                snapshot = capture(customer, legacy, [])
                with transaction.atomic():
                    admit_wallet_write()
                    lock(snapshot)
                    request._dispatch_referral_lifecycle = (customer.pk, snapshot)
                    return self._quick_dispatch_entry(request)
            except (ProviderLifecycleError, ValueError) as exc:
                return error_from_status(409, str(exc))
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            with transaction.atomic():
                admit_wallet_write()
                return self._quick_dispatch_entry(request)
        return self._quick_dispatch_entry(request)

    def _quick_dispatch_entry(self, request):
        if getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True and request.data.get(
            "points_checkout_test_token"
        ):
            customer = _business_account(request.data.get("customer_id"), ClubAccount.AccountType.BOSS)
            service = ServiceItem.objects.filter(pk=request.data.get("service_id"), is_active=True).first()
            if not customer or not service or service.fulfillment_provider_count not in (1, 2):
                raise rest_serializers.ValidationError("老板或服务不存在")
            with transaction.atomic(), checkout(account=customer, service=service):
                return self._quick_dispatch(request)
        return self._quick_dispatch(request)

    def _quick_dispatch(self, request, *, audition_payment=None):
        """普通客服代下单入抢单池；只有锁定的站内试音确认可以指定已选陪玩。"""
        replayed, replay_reason = peek_fund_write(
            account=request.account,
            request_id=request.data.get("client_request_id"),
        )
        if replayed:
            return error_from_status(409, replay_reason)
        closure_denied = manual_order_closure_refusal(request)
        if closure_denied is not None:
            return closure_denied
        # ---- 入参校验 ----
        customer_id = request.data.get("customer_id")
        service_id = request.data.get("service_id")
        if not customer_id:
            return error_from_status(400, "请选择下单老板")
        if not service_id:
            return error_from_status(400, "请选择服务")
        try:
            game_rounds = int(request.data.get("game_rounds", 1))
        except (TypeError, ValueError):
            return error_from_status(400, "局数必须为整数")
        if not 1 <= game_rounds <= 999:
            return error_from_status(400, "购买数量必须为 1 至 999 的整数")
        remark = (request.data.get("remark") or "").strip()[:255]
        game_fields = {
            field: rest_serializers.CharField(max_length=50, allow_blank=True).run_validation(
                request.data.get(field, "")
            )
            for field in ORDER_ACCOUNT_FIELDS
        }

        try:
            if audition_payment is not None:
                customer_account = ClubAccount.objects.filter(pk=customer_id, account_type="BOSS").first()
            else:
                customer_account = _business_account(customer_id, ClubAccount.AccountType.BOSS)
            if customer_account is None:
                raise ClubAccount.DoesNotExist
            mapping = LegacyAccountMap.objects.filter(account=customer_account).first()
            customer = User.objects.filter(pk=mapping.legacy_user_id).first() if mapping else None
            if mapping and customer is None:
                raise User.DoesNotExist
        except (ClubAccount.DoesNotExist, User.DoesNotExist):
            return error_from_status(404, "老板不存在")
        try:
            service = ServiceItem.objects.get(id=service_id, is_active=True)
        except ServiceItem.DoesNotExist:
            return error_from_status(404, "服务不存在或已下架")

        if service.service_category and service.service_category.is_gift:
            return error_from_status(400, "礼物由老板在赠礼入口确认金额后赠送，不进入派单流程")

        provider_gender = request.data.get("provider_gender", "ANY")
        if provider_gender not in Order.ProviderGender.values:
            return error_from_status(400, "陪玩性别参数无效")
        if provider_gender != "ANY" and service.service_type != "COMPANION":
            return error_from_status(400, "仅陪玩服务可选择男陪或女陪")
        validate_service_gameplay(
            service, game_rounds, companion_assignment=request.data.get("escort_mode") == "DOUBLE"
        )

        # ---- 打手入参：escort_mode + providers[]（兼容旧的单 provider_id）----
        escort_mode = (request.data.get("escort_mode") or Order.EscortMode.SINGLE).upper()
        if escort_mode not in Order.EscortMode.values:
            return error_from_status(400, "陪玩模式无效")
        if service.fulfillment_provider_count == 2 and escort_mode != Order.EscortMode.DOUBLE:
            return error_from_status(400, "该套餐须由两名陪玩履约，请选择双陪")
        if service.fulfillment_provider_count != 2 and escort_mode == Order.EscortMode.DOUBLE:
            return error_from_status(400, "单陪套餐不能按双陪派单，请选择明确的双陪套餐")
        providers_input = request.data.get("providers")
        if not providers_input:
            # 兼容旧参数：单个 provider_id
            legacy_id = request.data.get("provider_id")
            providers_input = [{"provider_id": legacy_id}] if legacy_id else []
        if not isinstance(providers_input, list) or any(not isinstance(p, dict) for p in providers_input):
            return error_from_status(400, "providers 格式错误")
        try:
            override_from(request.data)
            for item in providers_input:
                if any(
                    item.get(key) not in (None, "")
                    for key in ("commission_type", "commission_rate", "commission_fixed", "commission_fixed_total")
                ):
                    raise PricingError("不允许修改单笔订单抽成，请使用门店适用规则")
        except PricingError as exc:
            return error_from_status(400, str(exc))
        # 去除空项
        providers_input = [p for p in providers_input if p and p.get("provider_id")]
        if audition_payment is None and (providers_input or request.data.get("provider_id")):
            return error_from_status(400, "客服代下新单统一进入抢单池，请勿指定陪玩")
        window_available = team_grab_enabled() if escort_mode == Order.EscortMode.DOUBLE else single_grab_enabled()
        if audition_payment is None and not window_available:
            return error_response(503, "GRAB_WINDOW_UNAVAILABLE", "抢单暂不可用，请稍后代下单")
        expected = 2 if escort_mode == Order.EscortMode.DOUBLE else 1
        if (providers_input or audition_payment is not None) and len(providers_input) != expected:
            return error_from_status(400, f"{'双陪需指定 2 名' if expected == 2 else '单陪最多 1 名'}打手")
        if escort_mode == Order.EscortMode.DOUBLE and len(providers_input) != 2 and not team_grab_enabled():
            return error_from_status(400, "双陪需指定 2 名打手")
        # 不可重复指派同一打手
        picked_ids = [str(p["provider_id"]) for p in providers_input]
        if len(set(picked_ids)) != len(picked_ids):
            return error_from_status(400, "不可重复指派同一打手")

        provider_objs = []
        for item in providers_input:
            try:
                if audition_payment is not None:
                    provider_account = ClubAccount.objects.filter(
                        pk=item["provider_id"], account_type="PROVIDER"
                    ).first()
                else:
                    provider_account = _business_account(item["provider_id"], ClubAccount.AccountType.PROVIDER)
                if provider_account is None:
                    raise ClubAccount.DoesNotExist
                pu = _legacy_user_for_account(provider_account)
            except (ClubAccount.DoesNotExist, User.DoesNotExist):
                return error_from_status(404, "指定的陪玩不存在")
            profile = getattr(provider_account, "escort_profile", None)
            if profile is None:
                return error_from_status(400, "陪玩资料未建立")
            if profile.status == EscortProfile.Status.OFFLINE:
                return error_from_status(400, "该陪玩当前不可接单")
            reject = profile.order_acceptance_error(service, provider_gender=provider_gender)
            if reject:
                return error_from_status(400, reject)
            if not EscortSchedule.provider_is_scheduled_now(pu):
                return error_from_status(400, f"{profile.display_name}当前不在接单档期")
            if not profile.can_take_service(service):
                return error_from_status(400, f"{profile.display_name}档位不满足该服务要求")
            # 产能闸门前置在扣款之前：这条路径会先扣老板的钱再建单，等到建完
            # 才发现打手接不下，钱已经出去了。picked_ids 上面已去重，双陪的
            # 两名打手各算各的，不会互相顶名额。
            reject = _capacity_reject_reason(
                provider_account.pk,
                display_name=profile.display_name,
            )
            if reject:
                return error_from_status(400, reject)
            provider_objs.append((provider_account, pu, item))

        # 主打手（回填 Order.provider 兼容旧字段与流转）
        provider_account = provider_objs[0][0] if provider_objs else None
        provider = provider_objs[0][1] if provider_objs else None

        coupon_id = rest_serializers.IntegerField(min_value=1, allow_null=True).run_validation(
            request.data.get("user_coupon_id")
        )
        discount_token = request.data.get("discount_selection_token")
        discount_enabled = getattr(settings, "DISCOUNT_COMBINATIONS_PAYMENT_ENABLED", False) and not is_experience(
            service
        )
        if discount_enabled:
            if coupon_id or not discount_token:
                raise rest_serializers.ValidationError("请先读取并确认优惠组合")
            selected, promotion, user_coupon = preview_selected_discount(
                customer_account, service, game_rounds, discount_token
            )
            pricing = DiscountResult(
                selected.original_amount,
                selected.boss_discount,
                selected.promo_discount,
                selected.coupon_discount,
                selected.amount,
            )
        else:
            if discount_token:
                raise rest_serializers.ValidationError("优惠组合付款暂未开放")
            pricing, promotion, user_coupon = prepare_purchase(customer_account, service, game_rounds, coupon_id)
        amount = pricing.amount
        try:
            submitted_units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
        except ValueError as exc:
            raise rest_serializers.ValidationError(str(exc)) from exc
        gift_balance_amount, compensation_balance_amount = parse_funding_selection(request.data, units=submitted_units)
        points_token = request.data.get("points_checkout_test_token")
        points_quote = None
        if points_token:
            if not assignment_enabled() or (escort_mode == Order.EscortMode.SINGLE and not single_grab_enabled()):
                raise rest_serializers.ValidationError("积分抢单链路尚未开放")
            quote_data = {
                **asdict(pricing),
                "service": service,
                "promotion": promotion,
                "game_rounds": game_rounds,
                "gift_balance_amount": gift_balance_amount,
                "compensation_balance_amount": compensation_balance_amount,
                "user_coupon": user_coupon,
                "discount_selection_token": discount_token,
            }
            if getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True:
                quote_data = pending_quote_data(quote_data)
            points_quote, points_receipt_token = verify_checkout_quote(customer_account, quote_data, points_token)
            amount = points_quote["calculation"]["payable_units"]
        boss_confirmation_method = request.data.get("boss_confirmation_method", "")
        confirmation_required = bool(
            audition_payment
            or points_quote
            or getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
            or discount_enabled
        )
        if confirmation_required:
            if not isinstance(boss_confirmation_method, str) or not 2 <= len(boss_confirmation_method.strip()) <= 50:
                raise rest_serializers.ValidationError("请记录老板确认方式")
            boss_confirmation_method = boss_confirmation_method.strip()
        boss_confirmation = request.data.get("boss_confirmation", "")
        if confirmation_required:
            if not isinstance(boss_confirmation, str) or not 2 <= len(boss_confirmation.strip()) <= 500:
                return error_from_status(400, "请记录老板明确确认的付款选择")
            boss_confirmation = boss_confirmation.strip()
        else:
            boss_confirmation = ""

        # 旧的结算基数仍沿用现有计算，单笔抽成不接受客服覆盖。
        provider_specs = []
        for row_account, pu, item in provider_objs:
            escort_profile = row_account.escort_profile
            provider_specs.append(
                {
                    "commission_type": _OP.CommissionType.PERCENT,
                    "commission_rate": resolve_commission_rate(service, escort_profile, promotion),
                }
            )

        profiles = [account.escort_profile for account, _pu, _item in provider_objs]
        try:
            requested = override_from(request.data)
            level_plan = (
                staff_level_quote(service)
                if submitted_units == COIN_HUNDREDTHS and not profiles and not points_quote and audition_payment is None
                else None
            )
            commission_plan = level_plan or resolve(
                service, amount, profile=profiles[0] if profiles else None, promotion=promotion, override=requested
            )
            if commission_plan.get("commission_allocation_pending"):
                selected_specs = []
            elif commission_plan["commission_type"] == "FIXED":
                selected_specs = fixed_specs(amount, len(profiles), commission_plan["commission_fixed"])
            elif commission_plan["commission_override"]:
                selected_specs = [{"commission_rate": commission_plan["commission_rate"]} for _ in profiles]
            else:
                club_specs = club_provider_specs(service, profiles, amount)
                selected_specs = club_specs if club_specs is not None else provider_specs
        except PricingError as exc:
            return error_from_status(400, str(exc))
        commission_pending = bool(commission_plan.get("commission_allocation_pending"))
        mixed_unavailable = mixed_funding_unavailable(gift_balance_amount, compensation_balance_amount)
        formal_pending_points = bool(
            points_quote
            and commission_pending
            and points_permits(account=customer_account, service=service, phase="checkout", kind="service")
            and quote_data.get("commission_allocation_pending")
            and quote_data.get("commission_snapshot") == snapshot(commission_plan)
        )
        points_unavailable = bool(points_quote and not (points_funding_available() or formal_pending_points))
        safe_box_subsidy_basis = 0
        if (
            commission_pending
            and not level_plan
            and not profiles
            and service.fulfillment_provider_count == 1
            and getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False)
            and not points_quote
        ):
            safe_box_subsidy_basis = vip_safe_box_subsidy_basis(
                customer_account, service, game_rounds, user_coupon, pricing
            )
        zero_pending = bool(
            commission_pending
            and amount == 0
            and safe_box_subsidy_basis
            and not profiles
            and service.fulfillment_provider_count == 1
        )
        if zero_pending:
            zero_pending = bool(
                production_enabled()
                and single_window_enabled()
                and subsidy_capture_enabled()
                and paid_scope_enabled()
                and getattr(settings, "ORIGINAL_ATTRIBUTION_ENABLED", False)
                and getattr(settings, "GRAB_COMMITTED_OPENING_ENABLED", False)
            )
        if zero_pending and not confirmation_required:
            boss_confirmation_method = request.data.get("boss_confirmation_method", "")
            boss_confirmation = request.data.get("boss_confirmation", "")
            if (
                not isinstance(boss_confirmation_method, str)
                or not 2 <= len(boss_confirmation_method.strip()) <= 50
                or not isinstance(boss_confirmation, str)
                or not 2 <= len(boss_confirmation.strip()) <= 500
            ):
                return error_from_status(400, "请记录老板明确确认的用券选择和确认方式")
            boss_confirmation_method, boss_confirmation = boss_confirmation_method.strip(), boss_confirmation.strip()
        if commission_pending and (
            profiles or (amount <= 0 and not zero_pending) or points_unavailable or mixed_unavailable
        ):
            return error_from_status(400, "待分配抽成暂仅支持未指定陪玩的普通店币付款")
        personal_game_snapshots = None
        if not commission_pending and commission_plan.get("game_commission_snapshot", {}).get("personal_rules"):
            if not profiles or amount <= 0 or points_unavailable or mixed_unavailable:
                return error_from_status(400, "三角洲本人抽成当前仅支持指定陪玩的普通店币付款")
            try:
                personal_game_snapshots = [
                    resolve(service, amount, profile=person, promotion=promotion)["game_commission_snapshot"]
                    for person in profiles
                ]
            except PricingError as exc:
                return error_from_status(400, str(exc))
        shares = build_provider_shares(amount, selected_specs)
        provider_rows = [
            {
                "provider_account": row_account,
                "provider": pu,
                "settlement_base": share.settlement_base,
                "commission_type": share.commission_type,
                "commission_rate": share.commission_rate,
                "commission_fixed": share.commission_fixed,
                "provider_income": share.provider_income,
            }
            for (row_account, pu, _item), share in zip(provider_objs, shares)
        ]

        # 订单级拆账汇总，保证打手实得总和 + 推荐分佣 + 平台留存 == 实付。
        inviter, inviter_account, inviter_rate = buyer_inviter(customer_account, customer)
        if commission_pending:
            split = SimpleNamespace(
                commission_rate=None,
                provider_income=None,
                inviter_commission=amount * inviter_rate // 100,
                shop_income=None,
            )
        elif shares:
            try:
                split = aggregate_order_split(amount, shares, inviter_rate)
            except SettlementError as exc:
                return error_from_status(400, str(exc))
        else:
            split = compute_split(
                amount,
                inviter_commission_rate=inviter_rate,
                commission_type=commission_plan["commission_type"],
                commission_fixed=commission_plan["commission_fixed"],
                commission_rate=commission_plan["commission_rate"],
            )
        paid_scope = capture_paid_scope(service)
        ensure_provider_dispatch_locks(row_account.pk for row_account, _pu, _item in provider_objs)
        # ---- 扣款建单 ----
        with transaction.atomic():
            if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
                lock_payment_refund_events()
            if level_plan:
                lock_catalog()
            referral_lifecycle = getattr(request, "_dispatch_referral_lifecycle", None)
            locked_service = ServiceItem.objects.select_for_update().get(pk=service.pk)
            if (
                locked_service.game_category_id != service.game_category_id
                or locked_service.fulfillment_provider_count != service.fulfillment_provider_count
                or locked_service.billing_provider_count != service.billing_provider_count
            ):
                return error_from_status(409, "服务资料规则已变化，请重新核对")
            if level_plan:
                try:
                    if staff_level_quote(locked_service) != level_plan:
                        raise PricingError("档位或门店默认抽成已变化，请刷新后重试")
                except PricingError as exc:
                    return error_response(409, "COMMISSION_CHANGED", str(exc))
            try:
                lock_and_validate(locked_service, game_fields)
            except rest_serializers.ValidationError as exc:
                return error_from_status(400, str(exc.detail[0]))
            if getattr(settings, "GAME_COMMISSION_PAYMENT_ENABLED", False) or discount_token or paid_scope is not None:
                ServiceItem.objects.select_for_update().get(pk=service.pk)
            # 所有目标打手先按固定顺序取名额锁；拒绝发生在扣款之前。
            lock_provider_dispatch(row_account.pk for row_account, _pu, _item in provider_objs)
            if formal_pending_points:
                verify_formal_points_checkout(quote_data, account=customer_account, service=locked_service)
            locked_personal_profiles = {}
            if personal_game_snapshots is not None:
                try:
                    locked_personal_profiles = {
                        p.account_id: p for p in lock_providers([account.pk for account, _pu, _item in provider_objs])
                    }
                except ValueError as exc:
                    return error_from_status(409, str(exc))
            current_profiles = []
            for row_account, _pu, _item in provider_objs:
                profile = EscortProfile.objects.select_related("account", "user", "level").get(account=row_account)
                current_profiles.append(profile)
                reject = profile.order_acceptance_error(service, provider_gender=provider_gender)
                if reject:
                    return error_from_status(400, reject)
                reject = _capacity_reject_reason(
                    row_account.pk,
                    display_name=row_account.escort_profile.display_name,
                )
                if reject:
                    return error_from_status(400, reject)

            if getattr(settings, "GAME_COMMISSION_PAYMENT_ENABLED", False) and not level_plan:
                try:
                    if commission_pending:
                        lock_and_verify_pending_snapshot(service.pk, commission_plan["game_commission_snapshot"])
                    elif personal_game_snapshots is not None:
                        for (account, _pu, _item), expected in zip(provider_objs, personal_game_snapshots):
                            lock_and_verify_payment_snapshot(
                                service.pk, expected, provider=locked_personal_profiles[account.pk]
                            )
                        from orders.delta_personal_commission import verify_payment_shares

                        verify_payment_shares(
                            [account for account, _pu, _item in provider_objs], personal_game_snapshots, selected_specs
                        )
                    else:
                        lock_and_verify_payment_snapshot(
                            service.pk, commission_plan.get("game_commission_snapshot", {})
                        )
                        from orders.game_commission import verify_payment_shares

                        verify_payment_shares(commission_plan.get("game_commission_snapshot", {}), selected_specs)
                except ValueError as exc:
                    return error_response(409, "COMMISSION_CHANGED", str(exc))

            try:
                verify_paid_scope(service.pk, paid_scope)
            except ValueError as exc:
                return error_response(409, "SERVICE_CHANGED", str(exc))

            def check_dispatch_referral():
                if referral_lifecycle is None:
                    return None
                buyer_id, referral_snapshot = referral_lifecycle
                if customer_account.pk != buyer_id:
                    return error_from_status(409, "老板账号已变化，请重新下单")
                buyer_locked = ClubAccount.objects.select_for_update().get(pk=buyer_id)
                try:
                    validate(referral_snapshot, buyer_locked, customer, [row[0] for row in provider_objs])
                except ValueError as exc:
                    return error_from_status(409, str(exc))

            if audition_payment is None and (denied := check_dispatch_referral()) is not None:
                return denied
            wallet = get_wallet(
                user=customer,
                account=customer_account,
                for_update=True,
            )
            # Match boss retirement's wallet -> account lock order when using
            # the audition authorization, including installations without referral integration.
            if audition_payment is not None:
                if (denied := check_dispatch_referral()) is not None:
                    return denied
                if referral_lifecycle is None:
                    ClubAccount.objects.select_for_update().get(pk=customer_account.pk)
            if not wallet.is_active:
                return error_from_status(403, "该老板钱包不可用")
            units = wallet.coin_units_per_coin
            if audition_payment is not None:
                audition_payment.verify_wallet_unit(units)
            funding_allocated = use_order_funding_allocation(
                amount=amount, funding_selection_enabled=getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
            )
            if (
                "expected_amount" in request.data
                or "coin_units_per_coin" in request.data
                or units == COIN_HUNDREDTHS
                and (gift_balance_amount or compensation_balance_amount)
            ):
                if submitted_units != units:
                    return error_response(409, "WALLET_UNIT_CHANGED", "钱包记账单位已变化，请刷新后重新确认")
            wallet_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
            if "expected_amount" in request.data:
                expected_amount = rest_serializers.IntegerField(min_value=0).run_validation(
                    request.data["expected_amount"]
                )
                if expected_amount != wallet_amount:
                    return error_response(409, "PRICE_CHANGED", "价格或优惠已变化，请确认最新报价后重新派单")
            principal_required = None
            staff_shortfall = 0
            if (
                units == COIN_HUNDREDTHS
                and amount > 0
                and funding_allocated
                and audition_payment is None
                and not provider_objs
                and getattr(settings, "BOSS_FUNDING_SELECTION_ENABLED", False)
            ):
                principal_required = required_principal(locked_service, commission_plan, amount)
                staff_shortfall = quoted_shortfall(
                    principal_required, amount, gift_balance_amount, compensation_balance_amount
                )
            if units != LEGACY_COIN_UNITS and (
                not paid_scope
                or points_quote
                or discount_enabled
                or service.is_addon
                or is_experience(service)
                or promotion
                or user_coupon
                or amount <= 0
                or amount != pricing.original_amount
                or inviter
                or inviter_account
                or funding_allocated
                and principal_required is None
                or (commission_pending and principal_required is None)
                or commission_plan["commission_type"] != "PERCENT"
                or service.fulfillment_provider_count not in (1, 2)
                or amount % service.fulfillment_provider_count
            ):
                return error_response(409, "WALLET_PAYMENT_UNAVAILABLE", "该服务的百分位代下单条件待核对")
            if principal_required is not None:
                dispatch_request_id = normalize_request_id(request.data.get("client_request_id"))
                if not dispatch_request_id or dispatch_request_id.startswith(DERIVED_KEY_PREFIX):
                    return error_from_status(400, "请提交有效的代单操作编号")
                if submitted_units != units or "expected_amount" not in request.data:
                    return error_response(409, "WALLET_UNIT_CHANGED", "请按当前钱包单位重新确认报价")
                current_buyer = (
                    ClubAccount.objects.select_for_update()
                    .filter(
                        pk=customer_account.pk,
                        account_type="BOSS",
                        is_active=True,
                        can_login=True,
                        license_membership_active=True,
                        business_cycle=customer_account.business_cycle,
                    )
                    .first()
                )
                if not current_buyer:
                    return error_from_status(409, "老板账号已变化，请重新下单")
                actor = ClubAccount.objects.filter(
                    pk=request.account.pk, business_cycle=request.account.business_cycle
                ).first()
                if actor and getattr(settings, "LEGACY_FORCE_AUTH_COMPAT", False):
                    actor._legacy_is_superuser = getattr(request.account, "_legacy_is_superuser", False)
                if not staff_can(actor, "order:dispatch"):
                    return error_from_status(403, "代派单权限已变化")
            if wallet.balance < wallet_amount:
                if audition_payment is not None:
                    return error_from_status(409, "老板钱包余额不足，请通知老板核对")
                return error_from_status(400, f"该老板{current_currency_name()}不足，请先通过企微客服充值")
            funding = funding_quote(
                wallet,
                amount,
                gift_balance_amount,
                compensation_balance_amount,
                default_wallet_units=units != LEGACY_COIN_UNITS,
                precise_provider=principal_required,
                store_funding_required=staff_shortfall,
            )
            if not funding["balance_sufficient"]:
                return error_from_status(400, "所选资金来源余额不足，请重新核对")

            timeout_minutes = current_timeout_config().minutes
            if discount_token:
                locked, locked_promotion, locked_coupon = lock_selected_discount(
                    customer_account, service, game_rounds, discount_token
                )
                if (
                    locked.original_amount,
                    locked.boss_discount,
                    locked.promo_discount,
                    locked.coupon_discount,
                    locked.amount,
                ) != (
                    pricing.original_amount,
                    pricing.boss_discount,
                    pricing.promo_discount,
                    pricing.coupon_discount,
                    pricing.amount,
                ) or getattr(locked_promotion, "pk", None) != getattr(promotion, "pk", None):
                    raise rest_serializers.ValidationError("优惠条件已变化，请重新报价")
            else:
                locked_coupon = lock_purchase(
                    customer_account,
                    locked_service if units != LEGACY_COIN_UNITS else service,
                    game_rounds,
                    user_coupon,
                    pricing,
                    expected_promotion=promotion,
                )
            if (
                safe_box_subsidy_basis
                and vip_safe_box_subsidy_basis(customer_account, service, game_rounds, locked_coupon, pricing)
                != safe_box_subsidy_basis
            ):
                raise rest_serializers.ValidationError("安全箱优惠资格已变化，请重新报价")
            receipt_scope = "admin.dispatch"
            if audition_payment is not None:
                audition_payment.verify_locked(
                    locked_service,
                    current_profiles,
                    pricing,
                    promotion,
                    locked_coupon,
                    gift_balance_amount,
                    compensation_balance_amount,
                    units=units,
                    staff=request.account,
                )
                receipt_scope = EXECUTION_SCOPE
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=request.data.get("client_request_id"),
                scope=receipt_scope,
                fingerprint=(
                    f"{customer_account.pk}:{service.pk}:{game_rounds}:{amount}:{picked_ids}:{provider_gender}"
                    f":support={request.data.get('support_contact_id') or ''}"
                    f":gift={gift_balance_amount}:compensation={compensation_balance_amount}:confirmation={boss_confirmation}"
                    f":method={boss_confirmation_method}:points={points_quote['calculation']['points_hundredths'] if points_quote else 0}"
                    f":discount={selected.key if discount_enabled else 'legacy'}"
                    f":game={json.dumps(game_fields, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}"
                ),
            )
            if not allowed:
                return error_from_status(409, reason)

            balance_before = wallet.balance

            support_contact = selected_card(request.data.get("support_contact_id"), lock=True)
            persist_checkout_coupon(locked_coupon)
            order = Order.objects.create(
                customer=customer,
                customer_account=customer_account,
                support_contact=support_contact,
                responsible_staff_id=(
                    request.account.pk
                    if audition_payment is not None
                    else support_contact.staff_account_id
                    if support_contact
                    else None
                ),
                provider=provider,
                provider_account=provider_account,
                service=service,
                amount=amount,
                game_rounds=game_rounds,
                **game_fields,
                remark=remark,
                status=Order.Status.PENDING,
                dispatch_route=(
                    Order.DispatchRoute.STAFF
                    if (
                        audition_payment is not None
                        or getattr(settings, "GRAB_POOL_ENTRY_SNAPSHOT_ENABLED", False)
                        or getattr(settings, "GRAB_COMMITTED_OPENING_ENABLED", False)
                    )
                    else Order.DispatchRoute.PUBLIC
                ),
                escort_mode=escort_mode,
                # Team fulfilment requires each assigned provider's evidence;
                # this existing flag distinguishes the current team workflow
                # from historical DOUBLE orders which used single-step actions.
                requires_boss_selection=(
                    escort_mode == Order.EscortMode.DOUBLE and (bool(provider_rows) or not team_grab_enabled())
                ),
                provider_gender=provider_gender,
                payment_status=Order.PaymentStatus.PAID,
                pending_timeout_minutes=timeout_minutes,
                auto_cancel_at=None
                if audition_payment is not None
                else pending_timeout_deadline(minutes=timeout_minutes),
                original_amount=pricing.original_amount,
                boss_discount=pricing.boss_discount,
                promo_discount=pricing.promo_discount,
                coupon_discount=pricing.coupon_discount,
                promotion=promotion,
                **snapshot(commission_plan),
                commission_allocation_pending=commission_pending,
                commission_rate=split.commission_rate,
                provider_income=split.provider_income,
                inviter=inviter,
                inviter_account=inviter_account,
                inviter_commission=split.inviter_commission,
                shop_income=split.shop_income,
            )
            if referral_lifecycle is not None:
                record(order, referral_lifecycle[1])
            try:
                grab_pool = initialize_entry(order)
            except ValueError as exc:
                raise rest_serializers.ValidationError(str(exc)) from exc
            record_paid_scope(order, paid_scope)
            if not points_quote:
                payment_created(order)
            if safe_box_subsidy_basis:
                subsidy = OrderPlatformSubsidy.objects.create(
                    order=order, coupon_id_snapshot=locked_coupon.pk, basis=safe_box_subsidy_basis
                )
                register_subsidy(order, subsidy)
            record_paid_benefits(order, locked_coupon)
            # 打手明细落库
            if boss_confirmation:
                order.funding_confirmation = {
                    "actor_account_id": request.account.pk,
                    "confirmation": boss_confirmation,
                    "method": boss_confirmation_method,
                    "service_id": service.pk,
                    "game_rounds": game_rounds,
                    "original_amount": pricing.original_amount,
                    "deal_amount": pricing.amount,
                    "payable_amount": amount,
                    "coupon_id": getattr(locked_coupon, "pk", None),
                    "discount_selection": selected.key if discount_enabled else None,
                    "gift_balance_amount": gift_balance_amount,
                    "compensation_balance_amount": compensation_balance_amount,
                    "points_hundredths": points_quote["calculation"]["points_hundredths"] if points_quote else 0,
                    "recorded_at": timezone.now().isoformat(),
                }
                if audition_payment is not None:
                    order.funding_confirmation.update(audition_payment.audit())
                if principal_required is not None:
                    order.funding_confirmation["client_request_id"] = dispatch_request_id
                    order.funding_confirmation["required_provider_count"] = order.required_provider_count
                    if staff_shortfall and not commission_pending:
                        order.funding_confirmation["expected_store_funding"] = staff_shortfall
                order.save(update_fields=["funding_confirmation"])
            if funding_allocated:
                allocate_locked_order_funding(
                    order,
                    wallet,
                    gift=gift_balance_amount,
                    compensation=compensation_balance_amount,
                    points_checkout=bool(points_quote),
                    precise_provider=principal_required,
                    store_funding_required=staff_shortfall,
                )
            else:
                allocate_order_points(order, wallet, balance_before, units=units)
            wallet.balance -= wallet_amount
            wallet.save(update_fields=["balance"])
            for index, row in enumerate(provider_rows):
                pu = row["provider"]
                OrderProvider.objects.create(
                    order=order,
                    provider=pu,
                    provider_account=row["provider_account"],
                    provider_business_cycle=row["provider_account"].business_cycle,
                    provider_name_snapshot=row["provider_account"].escort_profile.display_name
                    or pu.nickname
                    or pu.username,
                    settlement_base=row["settlement_base"],
                    commission_type=row["commission_type"],
                    commission_rate=row["commission_rate"],
                    game_commission_snapshot=(
                        personal_game_snapshots[index]
                        if personal_game_snapshots is not None
                        else order.game_commission_snapshot
                    ),
                    commission_fixed=row["commission_fixed"],
                    provider_income=row["provider_income"],
                )
            payment = Transaction.objects.create(
                wallet=wallet,
                order=order,
                amount=-wallet_amount,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.PAY,
                balance_before=balance_before,
                balance_after=wallet.balance,
                remark=f"客服代派单：{order.order_no}",
                operator=request.legacy_user,
                operator_account=request.account,
            )
            if funding_allocated:
                snapshot_service_funding_terms(
                    order,
                    paid_at=payment.created_at,
                    precise_payment=payment if principal_required is not None else None,
                    staff_grab=principal_required is not None,
                    staff_personal_limit=staff_shortfall
                    if principal_required is not None and commission_pending
                    else None,
                    staff_level_rules={
                        "payment_snapshot": level_plan["staff_level_rules"],
                        "maximum_shortfall": staff_shortfall,
                    }
                    if level_plan
                    else None,
                )
            if points_quote:
                record_locked__points_service_payment(
                    order_id=order.pk, payment_id=payment.pk, token=points_receipt_token
                )
                order.refresh_from_db()
                payment_created(order)
            opening = capture_isolated_payment(order, payment, grab_pool)
            if units == COIN_HUNDREDTHS:
                if audition_payment is not None:
                    try:
                        if not capture_selected_service(order, payment):
                            raise SettlementError("百分位试音缺少原陪玩分账凭证")
                    except SettlementError as exc:
                        raise rest_serializers.ValidationError(str(exc)) from exc
                elif not (grab_pool or opening):
                    raise rest_serializers.ValidationError("百分位代下单缺少原付款开池凭证")
            transaction.on_commit(lambda wallet=wallet: notify_wallet_update(wallet))
            log_only(
                order,
                action=OrderStatusLog.Action.CREATE,
                operator=request.legacy_user,
                operator_account=request.account,
                reason="客服代派单",
            )

            # ---- 可选指派陪玩 ----
            if provider is not None:
                all_provider_ids = [row["provider"].id for row in provider_rows]

                def side_effect(o):
                    o.provider = provider
                    o.provider_account = provider_account
                    o.provider_name_snapshot = (
                        provider_account.escort_profile.display_name or provider.nickname or provider.username
                    )
                    mark_escort_busy(provider_ids=all_provider_ids)

                try:
                    order = transition(
                        order.id,
                        Order.Status.GRABBED,
                        operator=request.legacy_user,
                        operator_account=request.account,
                        action=OrderStatusLog.Action.ASSIGN,
                        reason="客服根据老板试音确认派单" if audition_payment is not None else "",
                        side_effect=side_effect,
                        update_fields=["provider", "provider_account", "provider_name_snapshot"],
                    )
                except IllegalTransitionError as exc:
                    transaction.set_rollback(True)
                    return error_from_status(400, str(exc) or "指派失败")

                if audition_payment is not None:
                    audition = audition_payment.audition
                    for row in provider_rows:
                        account = row["provider_account"]
                        notice(
                            audition,
                            account.pk,
                            "客服已按试音确认派单",
                            cycle=account.business_cycle,
                            order_id=order.pk,
                            is_provider=True,
                        )
                    notice(
                        audition,
                        audition.boss_id,
                        "客服已按你的试音确认付款派单",
                        cycle=audition.boss_cycle,
                        order_id=order.pk,
                    )
                else:
                    for row in provider_rows:
                        _push_message_safe(
                            recipient_id=row["provider"].id,
                            recipient_account_id=row["provider_account"].pk,
                            title="客服派单给你",
                            preview=f"客服为你派单「{order.service_name_snapshot}」，请尽快开始服务",
                            msg_type="ORDER",
                            assignment_alert=True,
                            related_order_id=order.id,
                        )
                    participant_names = [
                        row["provider_account"].escort_profile.display_name
                        or row["provider"].nickname
                        or row["provider"].username
                        for row in provider_rows
                    ]
                    participant_names = [provider_display_name(name) for name in participant_names]
                    _push_message_safe(
                        recipient_id=order.customer_id,
                        recipient_account_id=order.customer_account_id,
                        title="已为你指派双陪" if len(participant_names) == 2 else "已为你指派大神",
                        preview=f"{'、'.join(participant_names)}已接单你的「{order.service_name_snapshot}」",
                        msg_type="ORDER",
                        related_order_id=order.id,
                    )
            else:
                # quick_dispatch itself is atomic: workers must not receive an
                # order ID before its debit and order have committed.
                transaction.on_commit(lambda order=order: _schedule_auto_cancel(order))
                enqueue_kook_dispatch(order, KookDispatchRecord.Trigger.NEW_ORDER)
                enqueue_wecom_dispatch(order, KookDispatchRecord.Trigger.NEW_ORDER)
                _push_message_safe(
                    recipient_id=order.customer_id,
                    recipient_account_id=order.customer_account_id,
                    recipient_business_cycle=order.business_cycle,
                    title="客服已为你下单",
                    preview=f"客服为你下单「{order.service_name_snapshot}」，正在为你匹配大神",
                    msg_type="ORDER",
                    related_order_id=order.id,
                )

            # A rolled-back order must not be broadcast to other clients.
            transaction.on_commit(lambda order=order: notify_order_update(order))
            result = (
                {"id": order.pk, "order_no": order.order_no} if audition_payment else self.get_serializer(order).data
            )
            if units != LEGACY_COIN_UNITS:
                result["payment"] = {
                    "amount": wallet_amount,
                    "coin_units_per_coin": units,
                    "transaction_id": payment.pk,
                }
            return fund_success(request, receipt_scope, data=result, msg="派单成功")

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        """客服推进：已接单 → 服务中（保留中间流转过程）。"""
        order = self.get_object()
        booked = Reservation.objects.filter(order_id=order.pk, status=Reservation.Status.CONVERTED).exists()
        start_accounts = set()
        if booked:
            participant_accounts = list(
                order.providers.filter(released_at__isnull=True).values_list("provider_account_id", flat=True)
            )
            if (
                participant_accounts and any(account_id is None for account_id in participant_accounts)
            ) or not order.provider_account_id:
                return error_from_status(400, "预约陪玩账号尚未核对，不能开始服务")
            start_accounts = set(participant_accounts) | {order.provider_account_id}
            ensure_provider_dispatch_locks(start_accounts)

        def pre_check(o):
            if o.payment_status != Order.PaymentStatus.PAID:
                raise IllegalTransitionError("订单未支付或已退款，不能开始服务")
            if not o.provider_id:
                raise IllegalTransitionError("请先指派陪玩")
            require_staff_team_evidence(o, "入队截图")
            if booked:
                current_accounts = set(
                    o.providers.filter(released_at__isnull=True).values_list("provider_account_id", flat=True)
                ) | {o.provider_account_id}
                if current_accounts != start_accounts:
                    raise IllegalTransitionError("预约陪玩已变更，请刷新后重新开始")

        def side_effect(o):
            if enabled():
                return
            guarded = getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False)
            for row in o.providers.filter(released_at__isnull=True):
                if row.provider_id:
                    if guarded and (not row.provider_account_id or not row.provider_business_cycle):
                        logging.getLogger(__name__).warning(
                            "客服开工通知原周期待核对 order=%s assignment=%s", o.pk, row.pk
                        )
                        continue
                    preview = f"「{o.service_name_snapshot}」已进入服务中"
                    transaction.on_commit(
                        lambda user_id=row.provider_id, account_id=row.provider_account_id, cycle=row.provider_business_cycle, order_id=o.pk, preview=preview: (
                            _push_message_safe(
                                recipient_id=user_id,
                                recipient_account_id=account_id,
                                recipient_business_cycle=cycle,
                                require_cycle=guarded,
                                title="订单已开始服务",
                                preview=preview,
                                msg_type="ORDER",
                                related_order_id=order_id,
                            )
                        )
                    )

        try:
            order = transition(
                order.id,
                Order.Status.IN_SERVICE,
                operator=request.legacy_user,
                operator_account=request.account,
                action=OrderStatusLog.Action.START,
                pre_check=pre_check,
                side_effect=side_effect,
                dispatch_account_ids=start_accounts,
            )
        except IllegalTransitionError as exc:
            return error_from_status(400, str(exc) or "当前状态不允许开始服务")
        notify_order_update(order)
        return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "已开始服务"})

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        """服务中 → 已完成；新单释放名额并待报单审核，旧单保留原结算方式。"""
        order = self.get_object()

        def pre_check(o):
            if o.payment_status != Order.PaymentStatus.PAID:
                raise IllegalTransitionError("订单未支付或已退款，不能完成服务")
            require_provider_completion(o)
            if agreed_precise_rounds(o):
                raise IllegalTransitionError("双方已确认提前完成局数，请由本单陪玩提交结单凭证")
            if not o.provider_id:
                raise IllegalTransitionError("订单没有履约陪玩，请先核对派单")
            if pending_transfer_segments(o).exists():
                raise IllegalTransitionError("有转入陪玩尚未确认入队，请先核对")
            require_staff_team_evidence(o, "结单截图")

        def side_effect(o):
            # 与打手端共用履约完成服务，结算时机由订单快照决定。
            complete_fulfillment(
                o,
                operator=request.legacy_user,
                operator_account=request.account,
            )

        try:
            with transaction.atomic():
                admit_wallet_write()
                order = transition(
                    order.id,
                    Order.Status.COMPLETED,
                    operator=request.legacy_user,
                    operator_account=request.account,
                    action=OrderStatusLog.Action.COMPLETE,
                    pre_check=pre_check,
                    side_effect=side_effect,
                )
        except IllegalTransitionError as exc:
            return error_from_status(400, str(exc) or "当前状态不允许完成")
        except SettlementError as exc:
            # 分账超额已阻断，事务整体回滚，订单保持原状待人工核对
            return error_from_status(400, f"{exc}，请先核对该单打手分账明细")
        except WalletAddressingError as exc:
            return error_from_status(400, f"钱包数据异常：{exc}")
        notify_order_update(order)
        _push_message_safe(
            recipient_id=order.customer_id,
            title="订单已完成",
            preview=f"你的「{order.service_name_snapshot}」已完成，可在订单中评价",
            msg_type="ORDER",
            related_order_id=order.id,
        )
        return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "订单已完成"})

    @action(detail=True, methods=["post"])
    @protect_gift_refund("order", protect_book=True)
    def refund(self, request, pk=None):
        order = self.get_object()
        reason = (request.data.get("reason") or "").strip()[:255]
        if not reason:
            return error_from_status(400, "请填写退款原因")
        try:
            order = self._do_refund(
                order.id,
                request.legacy_user,
                request.account,
                reason,
                plan_token=request.data.get("plan_token"),
                refund_amount=request.data.get("refund_amount"),
                refund_amount_units=request.data.get("coin_units_per_coin"),
                client_request_id=request.data.get("client_request_id"),
                book_admitted=getattr(request, "_admin_refund_book_admitted", False),
                gift_direct_request=request,
            )
        except RefundError as exc:
            if exc.code in ("GRAB_ROUND_REVIEW", "GRAB_CANCEL_REVIEW_PENDING", "REFUND_RECEIPT_REVIEW"):
                return error_response(409, exc.code, str(exc))
            conflict = exc.code in ("REFUND_PLAN_CHANGED", "REFUND_REQUEST_CONFLICT")
            return error_response(
                       409 if conflict and is_card_principal_order(order) else 200,
                       exc.code,
                       str(exc),
                       data=exc.data,
                   )
        except (IllegalTransitionError, SettlementError, WalletAddressingError) as exc:
            return error_from_status(400, str(exc) or "当前状态不允许退款")
        return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "已退款"})

    @action(detail=True, methods=["get"], url_path="refund-preview")
    def refund_preview(self, request, pk=None):
        order = self.get_object()
        from orders.amount_contract import order_amount_units, project_refund_preview
        from orders.refunds import refund_amount_from_api
        from orders.segment_refund_preview import segment_refund_preview_enabled
        from orders.points_service_payment import needs_integrated_processing
        from orders.models import Reservation

        try:
            requested_amount = refund_amount_from_api(
                order, request.query_params.get("refund_amount"), request.query_params.get("coin_units_per_coin")
            )
        except RefundError as exc:
            return error_response(400, exc.code, str(exc), data=exc.data)
        if (
            needs_integrated_processing(order)
            and Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).exists()
            and (
                getattr(settings, "SERVICE_POINTS_RESERVATION_CANCEL_TESTING", False)
                or getattr(settings, "SERVICE_POINTS_MYSQL_ENABLED", False) is True
            )
        ):
            from orders.points_reserved_cancel_test import preview
            from orders.refunds import parse_refund_amount

            try:
                amount = parse_refund_amount(requested_amount, order.amount)
                if amount != order.amount:
                    raise RefundError("预约未开始时仅支持按原支付构成全额退款")
                return Response({"code": 0, "data": preview(order.pk, operator_account=request.account)})
            except RefundError as exc:
                return error_response(400, exc.code, str(exc), data=exc.data)
        if (
            needs_integrated_processing(order)
            and order.status == Order.Status.GRABBED
            and not Reservation.objects.filter(order=order).exists()
        ):
            from orders.points_assigned_cancel import preview
            from orders.refunds import parse_refund_amount

            try:
                amount = parse_refund_amount(requested_amount, order.amount)
                if amount != order.amount:
                    raise RefundError("未开始的积分订单仅支持按原支付构成全额退款")
                return Response({"code": 0, "data": preview(order.pk, operator_account=request.account)})
            except RefundError as exc:
                return error_response(400, exc.code, str(exc), data=exc.data)
        if (
            getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False)
            and order.status in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            and order.in_service_at
        ):
            from orders.models import OrderPlatformSubsidy

            if OrderPlatformSubsidy.objects.filter(order=order).exists():
                return error_response(400, "SUBSIDY_NEGOTIATION_REQUIRED", "安全箱订单须核对协商报酬")
        try:
            preview, _ = build_refund_plan(order, refund_amount=requested_amount)
            return Response({"code": 0, "data": project_refund_preview(preview)})
        except RefundError as exc:
            data = exc.data
            if exc.code == "SEGMENT_SETTLEMENT_REFUND_REVIEW" and segment_refund_preview_enabled():
                data = {
                    **data,
                    "segment_refund_preview": {"kind": "ORDINARY", "coin_units_per_coin": order_amount_units()},
                }
            return error_response(400, exc.code, str(exc), data=data)

    @action(detail=True, methods=["get"], url_path="negotiated-refund-options")
    def negotiated_refund_options(self, request, pk=None):
        try:
            return Response({"code": 0, "data": options__negotiated_refunds(self.get_object())})
        except RefundError as exc:
            return error_response(400, exc.code, str(exc), data=exc.data)

    @action(detail=True, methods=["get"], url_path="subsidy-negotiation-options")
    def subsidy_negotiation_options(self, request, pk=None):
        try:
            return Response({"code": 0, "data": options__subsidy_negotiation(self.get_object())})
        except RefundError as exc:
            return error_response(400, exc.code, str(exc), data=exc.data)

    @action(detail=True, methods=["post"], url_path="subsidy-negotiation-preview")
    def subsidy_negotiation_preview(self, request, pk=None):
        try:
            return Response({"code": 0, "data": preview(self.get_object(), request.data.get("allocations"))})
        except RefundError as exc:
            return error_response(400, exc.code, str(exc), data=exc.data)

    @action(detail=True, methods=["post"], url_path="subsidy-negotiation-confirm")
    def subsidy_negotiation_confirm(self, request, pk=None):
        if request.data.get("reviewed") is not True:
            return error_response(400, "REFUND_REVIEW_REQUIRED", "请先核对协商结果")
        try:
            order = apply__subsidy_negotiation(
                self.get_object().pk,
                request.data.get("allocations"),
                reason=request.data.get("reason"),
                request_id=request.data.get("client_request_id"),
                plan_token=request.data.get("plan_token"),
                operator=request.legacy_user,
                operator_account=request.account,
            )
            return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "订单已协商终止"})
        except RefundError as exc:
            return error_response(
                       409 if exc.code in ("REFUND_PLAN_CHANGED", "REFUND_REQUEST_CONFLICT") else 400,
                       exc.code,
                       str(exc),
                       data=exc.data,
                   )

    @action(detail=True, methods=["post"], url_path="negotiated-refund-preview")
    def negotiated_refund_preview(self, request, pk=None):
        try:
            preview, _ = plan(self.get_object(), request.data.get("refund_amount"), request.data.get("allocations"))
            return Response({"code": 0, "data": preview})
        except RefundError as exc:
            return error_response(400, exc.code, str(exc), data=exc.data)

    @action(detail=True, methods=["post"], url_path="negotiated-refund")
    def negotiated_refund(self, request, pk=None):
        reason = (request.data.get("reason") or "").strip()[:255]
        if not reason:
            return error_from_status(400, "请填写退款原因")
        if request.data.get("reviewed") is not True:
            return error_response(400, "REFUND_REVIEW_REQUIRED", "请先核对协商资料和各方承担金额")
        try:
            order = apply__negotiated_refunds(
                self.get_object().pk,
                amount=request.data.get("refund_amount"),
                allocation=request.data.get("allocations"),
                reason=reason,
                request_id=request.data.get("client_request_id"),
                plan_token=request.data.get("plan_token"),
                operator=request.legacy_user,
                operator_account=request.account,
            )
            return Response({"code": 0, "data": self.get_serializer(order).data, "msg": "协商退款已完成"})
        except RefundError as exc:
            return error_response(
                       409 if exc.code in ("REFUND_PLAN_CHANGED", "REFUND_REQUEST_CONFLICT") else 400,
                       exc.code,
                       str(exc),
                       data=exc.data,
                   )
        except (IllegalTransitionError, SettlementError, WalletAddressingError) as exc:
            return error_from_status(400, str(exc))

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = self.get_object()
        reason = (request.data.get("reason") or "").strip()[:255]
        reason = reason or "后台取消"
        key = request_key__customer_wallet_cancellation(request) if settings.WALLET_BOOK_WRITE_GATE_ENABLED else ""
        replay = recover_cancellation(request, order.pk, key, reason)
        if replay is not None:
            return replay
        if order.status != Order.Status.PENDING:
            return error_from_status(400, "仅待接单订单可直接取消，其它状态请用退款")
        try:
            with transaction.atomic():
                order = self._do_refund(
                    order.id,
                    request.legacy_user,
                    request.account,
                    reason,
                    action=OrderStatusLog.Action.CANCEL,
                    client_request_id=key,
                )
                data = self.get_serializer(order).data
                refund = getattr(order, "_cancel_receipt_refund", None)
                if refund:
                    actor = refund.operator_account
                    verify_staff_cancellation(order, refund, actor, key, reason)
                    AdminAuditLog.objects.create(
                        operator=request.legacy_user,
                        operator_account=actor,
                        operator_name=(actor.nickname or actor.username)[:150],
                        method="POST",
                        path=request.path[:255],
                        resource=AUDIT_RESOURCE,
                        object_id=str(order.pk),
                        request_body=audit_body(refund, actor),
                        status_code=200,
                    )
                    response = fund_success(request, SCOPE, msg="已取消", data=data)
                    request._request._business_audit_recorded = True
                    return response
        except DirectPaymentCancellationUnconfirmed as exc:
            return error_response(409, "DIRECT_PAYMENT_CANCELLATION_UNCONFIRMED", str(exc))
        except GrabRoundReviewRequired as exc:
            return error_response(409, "GRAB_ROUND_REVIEW", str(exc))
        except PendingGrabCancellationReview as exc:
            return error_response(409, "GRAB_CANCEL_REVIEW_PENDING", str(exc))
        except (WalletBookWritePaused, CancellationReceiptConflict):
            replay = recover_cancellation(request, order.pk, key, reason)
            if replay is not None:
                return replay
            raise
        except (IllegalTransitionError, SettlementError, WalletAddressingError) as exc:
            replay = recover_cancellation(request, order.pk, key, reason)
            if replay is not None:
                return replay
            return error_from_status(400, str(exc) or "当前状态不允许取消")
        return Response({"code": 0, "data": data, "msg": "已取消"})

    @staticmethod
    @transaction.atomic
    def _do_refund(
        order_id,
        operator,
        operator_account,
        reason,
        action=OrderStatusLog.Action.REFUND,
        plan_token=None,
        refund_amount=None,
        refund_amount_units=None,
        client_request_id=None,
        book_admitted=False,
        gift_direct_request=None,
    ):
        if action == OrderStatusLog.Action.REFUND:
            order = apply_admin_refund(
                order_id,
                reason=reason,
                operator=operator,
                operator_account=operator_account,
                plan_token=plan_token,
                refund_amount=refund_amount,
                client_request_id=client_request_id,
                notify=False,
                refund_amount_units=refund_amount_units,
                book_admitted=book_admitted,
                gift_direct_request=gift_direct_request,
            )
            if not getattr(order, "_refund_replayed", False):
                transaction.on_commit(lambda: notify_order_update(order))
            return order

        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        external = book_enabled and DirectPaymentIntent.objects.filter(order_id=order_id).exists()
        if book_enabled and not external:
            admit_wallet_write()
        if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
            lock_payment_refund_events()

        def pre_check(order):
            if book_enabled:
                current_staff(operator_account)
            if external and not DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
                raise IllegalTransitionError("订单原付款渠道待核对")
            # The initial view lookup is not locked: a provider may have
            # accepted the order before transition acquired its row lock.
            if action == OrderStatusLog.Action.CANCEL and order.status != Order.Status.PENDING:
                raise IllegalTransitionError("仅待接单订单可直接取消，其它状态请用退款")
            if action == OrderStatusLog.Action.CANCEL:
                latest_round_state(order.pk, seats=order.required_provider_count, lock=True)
                require_no_pending_review(order.pk)
            if order.status == Order.Status.CANCELLED:
                raise IllegalTransitionError("订单已是终态，无法退款")
            require_cancel_channel_confirmation(order)

        def side_effect(order):
            record_receipt = bool(client_request_id)
            if record_receipt and (order.payment_status != Order.PaymentStatus.PAID or not supports_receipt(order)):
                raise CancellationStateChanged()

            def claim_receipt():
                current_staff(operator_account)
                if not claim_fund_write(account=operator_account, request_id=client_request_id, scope=SCOPE)[0]:
                    raise CancellationReceiptConflict()

            refund = refund_to_customer(
                order,
                reason=reason,
                operator=operator,
                operator_account=operator_account,
                plan_token=plan_token,
                client_request_id=client_request_id if record_receipt else None,
                before_post=claim_receipt if record_receipt else None,
            )
            if record_receipt:
                record_sources(order, refund)
                order._cancel_receipt_refund = refund
            order.cancel_reason = reason
            provider_ids = list(order.providers.values_list("provider_id", flat=True))
            account_ids = list(order.providers.values_list("provider_account_id", flat=True))
            if order.provider_id:
                provider_ids.append(order.provider_id)
            if order.provider_account_id:
                account_ids.append(order.provider_account_id)
            # 按剩余在跑的单重算状态，避免把还在服务其它订单的陪玩标成空闲。
            refresh_escort_status(
                provider_ids=provider_ids,
                account_ids=account_ids,
                exclude_order_ids=[order.pk],
            )

        order = transition(
            order_id,
            Order.Status.CANCELLED,
            operator=operator,
            operator_account=operator_account,
            action=action,
            reason=reason,
            pre_check=pre_check,
            side_effect=side_effect,
            update_fields=["cancel_reason", "payment_status", "refunded_at"],
            allow_settled_refund=action == OrderStatusLog.Action.REFUND,
        )
        record_full_cancellation(order)
        # Refund and cancel share this commit boundary. Never announce a state
        # that an enclosing transaction may still roll back.
        transaction.on_commit(lambda: notify_order_update(order))
        return order
