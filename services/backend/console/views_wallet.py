"""后台钱包、报单、流水与提现。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

from .closure_recharge_accounts import recharge_closure_refusal
from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.provider_lifecycle import (
    ProviderLifecycleError,
    ensure_provider_lifecycle,
    lock_provider_operation,
    provider_membership_current,
)
from common.api_envelope import TransactionResponseMixin, error_response, error_from_status
from common.logging_utils import log_money_event, new_trace_id
from console.catalog_write_lock import lock_catalog
from console.models import AdminAuditLog
from console.payroll_event_barrier import lock_payment_refund_events
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from engagement.confirmation import refresh_report_clock
from engagement.models import PointFundingLot, RechargePackage
from engagement.recharge_pricing import (
    lock_recharge_packages,
    project_recharge_package,
    recharge_package_units,
    recharge_quote,
)
from engagement.services import record_recharge, record_wallet_adjustment
from identifiers.services import entity_ids_for_code
from .mixins import EnvelopeViewSetMixin, WalletBookReadViewSetMixin
from orders.aftersale_withdrawal_hold import active_holds
from orders.commission import FIXED_KEY, TYPE_KEY, global_config, integer
from orders.financial_lock import lock_order_money
from orders.models import (
    Order,
    OrderAddonPayment,
    OrderAddonRefund,
    OrderAddonRefundParticipant,
    OrderAddonSettlement,
    OrderSegmentAddonSettlement,
)
from orders.notifier import notify_report_update
from orders import payment_rules
from orders.payment_policy import sandbox_enabled
from orders.pricing import PricingError
from orders.service_settlement import legacy_report_clock_chain_enabled, legacy_report_review_subject_id
from orders.services import approve_order_report, push_message_safe, push_message_safe as _push_message_safe
from orders.settlement import SettlementError
from orders.subsidies import pending_subsidy_shares, subsidy_funds, with_subsidy_obligation
from .permissions import IsConsoleUser, get_account_permissions, get_user_permissions
from rest_framework import serializers, serializers as rest_serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ReadOnlyModelViewSet
from .serializers import (
    AdminDisposeRecordSerializer,
    AdminProviderReportSerializer,
    AdminRechargeRecordSerializer,
    AdminTransactionSerializer,
    AdminWalletSerializer,
    AdminWithdrawSerializer,
)
from .serializers_wallet import pending_report_order_block_q
from site_messages.order_cycle import recipient_cycle
from site_messages.recharge_receipt_notice import enabled as recharge_notice_enabled, record as record_recharge_notice
from site_messages.report_approval_notice import (
    enabled as notice_enabled,
    enabled as report_notice_enabled,
    record as record_notice,
    record as record_report_notice,
)
from site_messages.utils import create_message
from stores.context import current_currency_name
from stores.db import transaction
from .transaction_addons import addon_links_with_segments
from users.models import EscortProfile
from wallet.adjustment_receipts import (
    AdjustmentReceiptError,
    SCOPE,
    adjustment_fingerprint,
    find_adjustment_receipt,
    save_adjustment_receipt,
)
from wallet.book_snapshot import wallet_book_read
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.club_rules import order_hold_hours
from wallet.income import hold_provider_income
from wallet.models import (
    COMMISSION_RATE_KEY,
    DisposeRecord,
    IdempotencyKey,
    ProviderReport,
    RechargeGiftApproval,
    RechargeRecord,
    RefundDepositDeficit,
    SystemConfig,
    Transaction,
    Wallet,
    WithdrawRequest,
    get_platform_wallet,
    new_wallet_coin_units,
)
from wallet.money import (
    COIN_HUNDREDTHS,
    LEGACY_COIN_UNITS,
    coin_amount_limit,
    coin_cash_parts,
    convert_coin_units,
    submitted_coin_units,
)
from wallet.notifier import notify_wallet_update, notify_withdraw_update
from wallet.recharge_approval import RechargeApprovalError, resolve_recharge_gift
from wallet.recharge_posting import post_recharge_assets
from wallet.recharge_receipts import (
    RechargeReplayError,
    find as find_recharge,
    fingerprints as recharge_fingerprints,
    receipt_key,
    recharges_with_posted_principal,
    restore_by_receipt,
    save as save_recharge_receipt,
)
from wallet.report_lifecycle import report_order_cycle_matches
from wallet.reporting import legacy_report_commission, report_has_valid_order_share
from wallet.services import WalletAddressingError, claim_fund_write, get_wallet, normalize_request_id
from wallet.settlement_clocks import ClockConflict, ClockUnavailable, record, require_clock
from wallet.settlement_display import manual_report_credit
from wallet.store_card_receipts import claim_store_receipt
from wallet.wechat_recharge import RechargeIntentConflict
from wallet.wechat_recharge_models import WeChatRechargeIntent
from wallet.wechat_recharge_posting import _require_recharge_actor, post_verified_recharge
from wallet.wechat_recharge_views import reconcile_wechat_recharge, staff_recharge_snapshot
from wallet.withdraw_lifecycle import matches_cycle
from wallet.withdraw_notifications import withdrawal_message
from wallet.withdraw_release import release_locked
from wallet.withdraw_rules import WithdrawConfigChanged, save_withdraw_rules, withdrawal_setup_snapshot
from .withdraw_initial import rejection_replay, store_approve


User = get_user_model()


def _legacy_user_id_from_account_id(account_id):
    """Resolve an explicitly linked legacy identity without guessing from IDs."""
    raw = str(account_id or "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19 or not 0 < int(raw) <= 9223372036854775807:
        return None
    account_id = int(raw)
    mapped = LegacyAccountMap.objects.filter(account_id=account_id).values_list("legacy_user_id", flat=True).first()
    wallet_user = Wallet.objects.filter(account_id=account_id).values_list("user_id", flat=True).first()
    if wallet_user:
        return wallet_user
    if mapped and Wallet.objects.filter(user_id=mapped, account__isnull=False).exclude(account_id=account_id).exists():
        return None
    return mapped


class WalletViewSet(TransactionResponseMixin, WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminWalletSerializer
    default_perm = "wallet:view"
    required_perms = {
        "adjust": "wallet:adjust",
        "recharge": "wallet:recharge",
        "recharge_packages": "wallet:recharge",
        "recharge_quote": "wallet:recharge",
        "wechat_recharge_receipts": "wallet:recharge",
        "post_wechat_recharge": "wallet:recharge",
        "reconcile_wechat_recharge_order": "wallet:recharge",
        "platform_topup": "wallet:adjust",
    }

    @action(
        detail=False, methods=["get", "post"], url_path=r"wechat-recharge-orders/(?P<intent_id>[0-9]{1,19})/reconcile"
    )
    def reconcile_wechat_recharge_order(self, request, intent_id):

        if request.method in ("GET", "HEAD"):
            intent = get_object_or_404(
                WeChatRechargeIntent.objects.select_related(
                    "buyer", "channel_receipt__recharge", "channel_receipt__closure_refund"
                ),
                pk=intent_id,
            )
            return Response({"code": 0, "data": staff_recharge_snapshot(intent)}, headers={"Cache-Control": "no-store"})
        intent = get_object_or_404(WeChatRechargeIntent, pk=intent_id)
        return reconcile_wechat_recharge(
            intent,
            request.store,
            authorize_close=lambda: _require_recharge_actor(request.account),
            refresh_unposted=True,
        )

    @action(detail=False, methods=["get"], url_path="wechat-recharge-receipts")
    def wechat_recharge_receipts(self, request):

        page = rest_serializers.IntegerField(min_value=1, max_value=100000).run_validation(
            request.query_params.get("page", 1)
        )
        receipts = Q(
            channel_receipt__isnull=False,
            channel_receipt__recharge__isnull=True,
            channel_receipt__closure_refund__isnull=True,
        )
        observations = Q(channel_receipt__isnull=True) & (
            ~Q(refund_observation="") | Q(refund_transaction_id__isnull=False)
        )
        orders = (
            WeChatRechargeIntent.objects.filter(receipts | observations)
            .select_related("buyer", "channel_receipt__closure_refund")
            .order_by("-channel_receipt__pk", "-pk")
        )
        results = []
        for intent in orders[(page - 1) * 30 : page * 30]:
            snapshot = staff_recharge_snapshot(intent)
            paid_at = intent.channel_receipt.paid_at if snapshot["paid_fen"] is not None else None
            results.append(
                {
                    "intent_id": intent.pk,
                    "buyer_account_id": intent.buyer_id,
                    "buyer_account_no": intent.buyer.account_no,
                    "paid_fen": snapshot["paid_fen"],
                    "wechat_transaction_id": snapshot["wechat_transaction_id"],
                    "paid_at": paid_at,
                    "status": snapshot["status"],
                }
            )
        return Response(
            {"code": 0, "data": {"page": page, "total": orders.count(), "results": results}},
            headers={"Cache-Control": "no-store"},
        )

    @action(detail=False, methods=["post"], url_path=r"wechat-recharge-receipts/(?P<intent_id>\d+)/post")
    def post_wechat_recharge(self, request, intent_id):

        try:
            record = post_verified_recharge(intent_id, actor=request.account)
        except RechargeIntentConflict as exc:
            return error_from_status(409, str(exc))
        return Response(
            {"code": 0, "data": {"record": AdminRechargeRecordSerializer(record).data}},
            headers={"Cache-Control": "no-store"},
        )

    @action(detail=False, methods=["get"], url_path="platform-funds")
    def platform_funds(self, request):
        if not getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
            return Response({"code": 0, "data": {"enabled": False}})
        return self._platform_funds(request)

    @wallet_book_read
    def _platform_funds(self, request):
        unpaid = with_subsidy_obligation(pending_subsidy_shares())
        totals = unpaid.aggregate(
            orders=Count("subsidy__order_id", distinct=True),
            amount=Sum("obligation_hundredths"),
            unknown=Count("id", filter=Q(obligation_hundredths__isnull=True)),
        )
        raw_page = request.query_params.get("pending_page", "1")
        if not raw_page.isascii() or not raw_page.isdigit() or len(raw_page) > 9 or int(raw_page) < 1:
            return error_from_status(400, "待结算页码无效")
        pages = max(1, (totals["orders"] + 9) // 10)
        page = min(int(raw_page), pages)
        pending = {
            "order_count": totals["orders"],
            "amount": None if totals["unknown"] else totals["amount"] or 0,
            "orders": [],
            "page": page,
            "pages": pages,
        }
        if "order:view" in get_account_permissions(request.account):
            rows = (
                unpaid.values(
                    "subsidy__order_id",
                    "subsidy__order__order_no",
                    "subsidy__order__service_name_snapshot",
                    "subsidy__order__status",
                )
                .annotate(
                    amount=Sum("obligation_hundredths"),
                    unknown=Count("id", filter=Q(obligation_hundredths__isnull=True)),
                )
                .order_by("subsidy__order_id")[(page - 1) * 10 : page * 10]
            )
            pending["orders"] = [
                {
                    "id": row["subsidy__order_id"],
                    "order_no": row["subsidy__order__order_no"],
                    "service_name": row["subsidy__order__service_name_snapshot"],
                    "status": row["subsidy__order__status"],
                    "amount": None if row["unknown"] else row["amount"],
                }
                for row in rows
            ]
        wallet = Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME).first()
        units = wallet.coin_units_per_coin if wallet else new_wallet_coin_units()
        for row in [pending, *pending["orders"]]:
            try:
                row["amount"] = (
                    None if row["amount"] is None else convert_coin_units(row["amount"], COIN_HUNDREDTHS, units)
                )
            except ValueError:
                row["amount"] = None
        if not wallet:
            return Response(
                {
                    "code": 0,
                    "data": {
                        "enabled": True,
                        "wallet_id": None,
                        "funds_status": "NOT_INITIALIZED",
                        "balance": None,
                        "deposits": None,
                        "available": None,
                        "pending": pending,
                        "coin_units_per_coin": units,
                    },
                }
            )
        return Response(
            {
                "code": 0,
                "data": {
                    "enabled": True,
                    "wallet_id": wallet.pk,
                    "funds_status": "AVAILABLE",
                    **subsidy_funds(wallet),
                    "pending": pending,
                    **({"coin_units_per_coin": units} if units != LEGACY_COIN_UNITS else {}),
                },
            }
        )

    @action(detail=False, methods=["post"], url_path="platform-topup")
    def platform_topup(self, request):
        try:
            units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
            limit = coin_amount_limit(units)
            amount = serializers.IntegerField(min_value=1, max_value=limit).run_validation(request.data.get("amount"))
        except (serializers.ValidationError, ValueError):
            return error_from_status(400, "请输入合法的补入金额")
        _, tail = coin_cash_parts(amount, units)
        if tail:
            return error_from_status(400, "线下实收人民币须精确到分")
        reference = request.data.get("reference")
        if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 64:
            return error_from_status(400, "请填写1至64字线下资金凭据编号")
        reference = reference.strip()
        request_id = request.data.get("client_request_id")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
            return error_from_status(400, "缺少入账操作凭证")
        scope = "admin.platform_topup"
        fingerprint = f"{units}:{amount}:{reference}"

        def replay(*, lock=False):
            query = IdempotencyKey.objects.filter(account=request.account, request_id=normalize_request_id(request_id))
            prior = (query.select_for_update() if lock else query).first()
            if not prior:
                return None
            result = prior.response
            if prior.scope == scope and result is None:
                return error_from_status(409, "原补入未保存可核对回执，请核查线下凭据和流水")
            if prior.scope != scope or prior.request_fingerprint != fingerprint:
                return error_from_status(409, "该请求编号已使用或原补入内容不同")
            if (
                not isinstance(result, dict)
                or result.get("coin_units_per_coin") != units
                or type(result.get("wallet_id")) is not int
                or type(result.get("transaction_id")) is not int
                or result.get("amount") != amount
                or result.get("reference") != reference
                or type(result.get("balance")) is not int
                or not 0 <= result["balance"] <= limit
            ):
                return error_from_status(409, "原补入回执待核对")
            credit = Transaction.objects.filter(
                pk=result["transaction_id"],
                wallet_id=result["wallet_id"],
                wallet__user__username=settings.PLATFORM_SYSTEM_USERNAME,
                external_tx_id=reference,
                coin_units_per_coin=units,
                operator_account=request.account,
                amount=amount,
                reversal_of__isnull=True,
                order__isnull=True,
                remark=f"平台线下补入：{reference}",
                tx_type=Transaction.TxType.ADJUST,
                status=Transaction.Status.SUCCESS,
            ).first()
            if (
                not credit
                or credit.balance_after != result["balance"]
                or credit.reversals.exists()
                or credit.balance_before + credit.amount != credit.balance_after
            ):
                return error_from_status(409, "原补入流水待核对")
            return Response({"code": 0, "data": result, "msg": "平台资金已登记入账"})

        restored = replay()
        if restored is not None:
            return restored
        if not getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
            return error_from_status(400, "平台补贴功能尚未开放")
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                restored = replay()
                if restored is not None:
                    return restored
                raise
            lock_order_money()
            wallet = get_platform_wallet(for_update=True)
            restored = replay(lock=True)
            if restored is not None:
                return restored
            if wallet.coin_units_per_coin != units:
                return error_response(409, "WALLET_UNIT_CHANGED", "店币金额单位已变化，请刷新平台资金")
            if Transaction.objects.filter(
                wallet=wallet,
                tx_type=Transaction.TxType.ADJUST,
                external_tx_id=reference,
                status=Transaction.Status.SUCCESS,
            ).exists():
                return error_from_status(409, "该线下凭据已登记，请核对平台流水")
            if not wallet.is_active or wallet.balance + amount > limit:
                return error_from_status(400, "入账后平台余额超过系统范围")
            allowed, reason = claim_fund_write(
                account=request.account, request_id=request_id, scope=scope, fingerprint=fingerprint
            )
            if not allowed:
                return error_from_status(409, reason)
            before = wallet.balance
            wallet.balance += amount
            wallet.save(update_fields=["balance"])
            tx = Transaction.objects.create(
                wallet=wallet,
                amount=amount,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.ADJUST,
                balance_before=before,
                balance_after=wallet.balance,
                external_tx_id=reference,
                remark=f"平台线下补入：{reference}",
                operator=request.legacy_user,
                operator_account=request.account,
            )
            result = {
                "wallet_id": wallet.pk,
                "transaction_id": tx.pk,
                "balance": wallet.balance,
                "coin_units_per_coin": units,
                "amount": amount,
                "reference": reference,
            }
            changed = IdempotencyKey.objects.filter(
                account=request.account, request_id=normalize_request_id(request_id), scope=scope, response__isnull=True
            ).update(request_fingerprint=fingerprint, response=result)
            if changed != 1:
                raise serializers.ValidationError("补入请求和入账回执待核对")
            transaction.on_commit(lambda: notify_wallet_update(wallet))
        return Response({"code": 0, "data": result, "msg": "平台资金已登记入账"})

    @action(detail=False, methods=["get"], url_path="recharge-packages")
    @wallet_book_read
    def recharge_packages(self, request):

        units = recharge_package_units()
        packages = RechargePackage.objects.filter(active=True).values("id", "amount", "gift_amount")
        return Response(
            {
                "code": 0,
                "data": [
                    {
                        **project_recharge_package(row, units),
                        "coin_units_per_coin": units,
                        "points_rule": "VIP_AT_PAYMENT",
                    }
                    for row in packages
                ],
            }
        )

    @action(detail=False, methods=["get"], url_path="recharge-quote")
    def recharge_quote(self, request):
        try:
            units = submitted_coin_units(request.query_params.get("coin_units_per_coin", LEGACY_COIN_UNITS))
            amount = serializers.IntegerField(min_value=1, max_value=coin_amount_limit(units)).run_validation(
                request.query_params.get("amount")
            )
            quote = recharge_quote(amount, units)
        except (serializers.ValidationError, ValueError):
            return error_from_status(400, "充值金额或门店预存档位无效，请核对")
        return Response({"code": 0, "data": quote})

    def get_queryset(self):
        # 按门店业务身份区分钱包；陪玩只能调账，不能普通充值。
        account_type = self.request.query_params.get("account_type", "BOSS")
        if account_type not in ("BOSS", "PROVIDER"):
            raise ValidationError("请选择老板或打手钱包")
        role = User.Role.CUSTOMER if account_type == "BOSS" else User.Role.PROVIDER
        qs = (
            Wallet.objects.filter(Q(account__account_type=account_type) | Q(account__isnull=True, user__role=role))
            .select_related("user", "user__boss_type", "account", "account__boss_type")
            .order_by("-updated_at")
        )
        # 统一关键词在账户标识中任一匹配，仍与独立条件和账户类型叠加。
        keyword = (self.request.query_params.get("keyword") or "").strip()
        if keyword:
            qs = qs.filter(
                Q(account__account_no__icontains=keyword)
                | Q(account__isnull=True, user__boss_no__icontains=keyword)
                | Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__phone__icontains=keyword)
                | (
                    Q(account__isnull=True)
                    & (
                        Q(user__username__icontains=keyword)
                        | Q(user__nickname__icontains=keyword)
                        | Q(user__phone__icontains=keyword)
                    )
                )
            )
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get("boss_no")
        if boss_no:
            qs = qs.filter(
                Q(account__account_no__icontains=boss_no) | Q(account__isnull=True, user__boss_no__icontains=boss_no)
            )
        nickname = self.request.query_params.get("nickname")
        if nickname:
            qs = qs.filter(
                Q(account__nickname__icontains=nickname) | Q(account__isnull=True, user__nickname__icontains=nickname)
            )
        phone = self.request.query_params.get("phone")
        if phone:
            qs = qs.filter(Q(account__phone__icontains=phone) | Q(account__isnull=True, user__phone__icontains=phone))
        # 后台「账户状态」下拉只发送 1（正常）/ 0（停用），空值表示不过滤。
        is_active = (self.request.query_params.get("is_active") or "").strip().lower()
        if is_active:
            if is_active in ("1", "true"):
                qs = qs.filter(is_active=True)
            elif is_active in ("0", "false"):
                qs = qs.filter(is_active=False)
            else:
                raise ValidationError("账户状态无效")
        return qs

    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        try:
            units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
            limit = coin_amount_limit(units)
            amount = serializers.IntegerField(min_value=-limit, max_value=limit).run_validation(
                request.data.get("amount")
            )
        except (serializers.ValidationError, ValueError):
            return error_from_status(400, f"请输入合法的{current_currency_name()}调账金额")
        if amount == 0:
            return error_from_status(400, "调账金额不能为 0")
        remark = (request.data.get("remark") or "").strip()[:255]
        if not remark:
            return error_from_status(400, "请填写调账原因")
        balance_kind = request.data.get("balance_kind") or PointFundingLot.Kind.PREPAID
        valid_kinds = {PointFundingLot.Kind.PREPAID, PointFundingLot.Kind.GIFT, PointFundingLot.Kind.COMPENSATION}
        if balance_kind not in valid_kinds:
            return error_from_status(400, "请选择有效的资金类型")

        key = request.data.get("client_request_id")
        fingerprint = adjustment_fingerprint(pk, amount, balance_kind, remark, units)

        def replay(*, lock=False):
            try:
                result = find_adjustment_receipt(
                    request.account, key, fingerprint, pk, amount, remark, units, lock=lock
                )
            except AdjustmentReceiptError as exc:
                return error_from_status(409, str(exc))
            if result is not None:
                return Response({"code": 0, "data": result, "replayed": True, "msg": "已恢复原调账回执"})
            return None

        recovered = replay()
        if recovered is not None:
            return recovered
        lifecycle_provider = None
        wallet_identity = None
        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            wallet_identity = (
                Wallet.objects.filter(pk=pk).values("account_id", "account__account_type", "user__role").first()
            )
            if wallet_identity and (
                wallet_identity["account__account_type"] == ClubAccount.AccountType.PROVIDER
                or (not wallet_identity["account_id"] and wallet_identity["user__role"] == User.Role.PROVIDER)
            ):
                lifecycle_provider = ClubAccount.objects.filter(
                    pk=wallet_identity["account_id"], account_type=ClubAccount.AccountType.PROVIDER
                ).first()
                if not lifecycle_provider:
                    return error_from_status(409, "陪玩钱包账号归属待核对")
                try:
                    ensure_provider_lifecycle(lifecycle_provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请稍后重试")
        try:
            with transaction.atomic():
                admit_wallet_write()
                if lifecycle_provider:
                    try:
                        lock_provider_operation(lifecycle_provider)
                    except ProviderLifecycleError:
                        return error_from_status(503, "陪玩账号状态暂不可核验，请稍后重试")
                wallet = get_object_or_404(
                    Wallet.objects.select_for_update().filter(
                        Q(account__account_type__in=(ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER))
                        | Q(account__isnull=True, user__role__in=(User.Role.CUSTOMER, User.Role.PROVIDER))
                    ),
                    pk=pk,
                )
                is_provider = (
                    wallet.account.account_type == ClubAccount.AccountType.PROVIDER
                    if wallet.account_id
                    else wallet.user.role == User.Role.PROVIDER
                )
                if wallet_identity is not None and (
                    wallet.account_id != wallet_identity["account_id"]
                    or is_provider
                    != (
                        wallet_identity["account__account_type"] == ClubAccount.AccountType.PROVIDER
                        or (not wallet_identity["account_id"] and wallet_identity["user__role"] == User.Role.PROVIDER)
                    )
                ):
                    return error_from_status(409, "钱包归属已变化，请刷新后重试")
                if is_provider and balance_kind != PointFundingLot.Kind.PREPAID:
                    return error_from_status(400, "陪玩钱包调账不支持老板资金类型")
                recovered = replay(lock=True)
                if recovered is not None:
                    return recovered
                if wallet.coin_units_per_coin != units:
                    return error_response(409, "WALLET_COIN_UNITS_CHANGED", "钱包记账单位已变化，请刷新后核对调账金额")
                if lifecycle_provider and (
                    wallet.account_id != lifecycle_provider.pk or not provider_membership_current(lifecycle_provider)
                ):
                    return error_from_status(409, "陪玩账号或钱包归属已变化，请刷新后重试")
                if not wallet.is_active:
                    return error_from_status(403, "该钱包已停用，无法调账")
                if wallet.balance + amount < 0:
                    return error_from_status(400, "调账后余额不能为负")
                if wallet.balance + amount > limit:
                    return error_from_status(400, "调账后余额超过系统范围")
                if amount > 0 and not wallet.account_id and balance_kind != PointFundingLot.Kind.PREPAID:
                    return error_from_status(400, "该旧账号尚未关联门店账户，暂不能登记赠送或赔款")
                allowed, reason = claim_fund_write(
                    account=request.account,
                    request_id=key,
                    scope=SCOPE,
                )
                if not allowed:
                    return error_from_status(409, reason)
                balance_before = wallet.balance
                wallet.balance += amount
                wallet.save(update_fields=["balance"])
                tx = Transaction.objects.create(
                    wallet=wallet,
                    amount=amount,
                    coin_units_per_coin=units,
                    tx_type=Transaction.TxType.ADJUST,
                    balance_before=balance_before,
                    balance_after=wallet.balance,
                    remark=remark,
                    operator=request.legacy_user,
                    operator_account=request.account,
                )
                if not is_provider:
                    record_wallet_adjustment(wallet=wallet, tx=tx, kind=balance_kind)
                result = save_adjustment_receipt(request.account, key, fingerprint, wallet, tx)
                if units == LEGACY_COIN_UNITS:
                    result = {**self.get_serializer(wallet).data, **result}
                transaction.on_commit(lambda: notify_wallet_update(wallet))
        except WalletBookWritePaused:
            recovered = replay()
            if recovered is not None:
                return recovered
            raise
        return Response({"code": 0, "data": result, "msg": "调账成功"})

    @action(detail=False, methods=["post"])
    def recharge(self, request):
        """确认企微客服收款，并按 1:10 兑换规则录入浪花。

        用户标识收口：前端 user 选择器返回 ``ClubAccount.id``，统一用 ``account_id``
        字段透传；legacy ``CustomUser.id`` 仍可由 ``user_id`` 字段兼容传入（旧后台 /
        内部工具）。两者是不同的 ID 空间，分字段传入可彻底避免"两套 ID 空间错充"。
        """
        try:
            units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
        except ValueError as exc:
            return error_from_status(400, str(exc))
        limit = coin_amount_limit(units)
        key = request.data.get("client_request_id")
        trade_no = str(request.data.get("trade_no") or "").strip()
        proof_for_receipt = request.FILES.get("proof_image")
        signatures = recharge_fingerprints(request.data, proof_for_receipt, units=units)
        request_fingerprint, receipt_fingerprint = signatures

        def replay_response(record):
            approval = getattr(record, "gift_approval", None)
            return Response(
                {
                    "code": 0,
                    "msg": "已恢复原充值结果，本次未重复入账",
                    "data": {
                        "wallet": self.get_serializer(record.recharge_tx.wallet).data,
                        "record": AdminRechargeRecordSerializer(record).data,
                        "credited_coins": record.total_amount // record.coin_units_per_coin,
                        "exchange_rate": 10,
                        "gift_approval_pending": bool(
                            approval and approval.status == RechargeGiftApproval.Status.PENDING
                        ),
                        "replayed": True,
                    },
                }
            )

        try:
            prior = find_recharge(request.account, key, signatures)
            if prior is None:
                prior = restore_by_receipt(request.account, key, trade_no, signatures)
        except RechargeReplayError as exc:
            return error_from_status(409, str(exc))
        if prior:
            log_money_event(
                "wallet.recharge.duplicate",
                account_id=request.account.pk,
                amount=prior.amount,
                trace_id=new_trace_id(),
                idempotent_hit=True,
                reason="收款流水号已入账，恢复原充值结果",
            )
            return replay_response(prior)

        # 原成功回执已在上方恢复；从这里开始才属于新增充值。
        denied = recharge_closure_refusal()
        if denied is not None:
            return denied

        account_id = request.data.get("account_id")
        user_id = request.data.get("user_id")
        target_account = None
        if account_id not in (None, ""):
            raw = str(account_id)
            if not raw.isascii() or not raw.isdigit() or len(raw) > 19 or not 0 < int(raw) <= 9223372036854775807:
                return error_from_status(400, "非法的用户标识")
            target_account = ClubAccount.objects.filter(pk=int(raw)).first()
            if target_account is None:
                return error_from_status(404, "用户不存在")
            if target_account.account_type != ClubAccount.AccountType.BOSS:
                return error_from_status(403, "仅老板可充值；陪玩钱包请按权限调账")
            if not target_account.is_active:
                return error_from_status(403, "该账号已停用，无法充值")
            mapping = LegacyAccountMap.objects.filter(account=target_account).first()
            linked_wallet = Wallet.objects.filter(account=target_account).first()
            if mapping and linked_wallet and linked_wallet.user_id and mapping.legacy_user_id != linked_wallet.user_id:
                return error_from_status(409, "账号与钱包归属不一致，请先核对")
            legacy_user_id = (linked_wallet.user_id if linked_wallet else None) or (
                mapping.legacy_user_id if mapping else None
            )
        elif user_id not in (None, ""):
            try:
                legacy_user_id = int(user_id)
            except (TypeError, ValueError):
                return error_from_status(400, "非法的用户标识")
            target = User.objects.filter(pk=legacy_user_id).first()
            if not target:
                legacy_user_id = None
            elif target.role != User.Role.CUSTOMER:
                return error_from_status(403, "仅老板可充值；陪玩钱包请按权限调账")
            elif not target.is_active:
                return error_from_status(403, "该账号已停用，无法充值")
        else:
            return error_from_status(400, "请指定充值用户")
        if legacy_user_id is None and target_account is None:
            return error_from_status(404, "账号尚未关联钱包，请联系客服核对")

        try:
            amount = serializers.IntegerField(min_value=1, max_value=limit).run_validation(
                request.data.get("amount", 0)
            )
            requested_gift = (
                serializers.IntegerField(min_value=0, max_value=limit).run_validation(request.data["gift_amount"])
                if request.data.get("gift_amount") not in (None, "")
                else None
            )
        except serializers.ValidationError:
            return error_from_status(400, f"请输入合法的{current_currency_name()}金额")
        if amount <= 0:
            return error_from_status(400, "实充金额必须大于 0")
        remark = (request.data.get("remark") or "").strip()[:255]
        if len(trade_no) > 64:
            return error_from_status(400, "收款流水号不能超过64位")
        proof_image = request.FILES.get("proof_image")
        if getattr(settings, "REQUIRE_RECHARGE_PROOF", True) and (not trade_no or not proof_image):
            return error_from_status(400, "请填写收款流水号并上传收款凭证，核实收款后再充值")
        if proof_image:
            try:
                serializers.ImageField(max_length=None).run_validation(proof_image)
            except (serializers.ValidationError, DjangoValidationError):
                return error_from_status(400, "收款凭证必须为有效图片")

        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                try:
                    prior = find_recharge(request.account, key, signatures)
                except RechargeReplayError as exc:
                    return error_from_status(409, str(exc))
                if prior:
                    log_money_event(
                        "wallet.recharge.duplicate",
                        account_id=request.account.pk,
                        amount=prior.amount,
                        trace_id=new_trace_id(),
                        idempotent_hit=True,
                        reason="收款流水号已入账，恢复原充值结果",
                    )
                    return replay_response(prior)
                raise
            if getattr(settings, "PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED", False):
                lock_payment_refund_events()
            lock_recharge_packages()
            try:
                prior = find_recharge(request.account, key, signatures, lock=True)
                if prior is None:
                    prior = restore_by_receipt(request.account, key, trade_no, signatures, write_gate_held=True)
            except RechargeReplayError as exc:
                return error_from_status(409, str(exc))
            if prior:
                log_money_event(
                    "wallet.recharge.duplicate",
                    account_id=request.account.pk,
                    amount=prior.amount,
                    trace_id=new_trace_id(),
                    idempotent_hit=True,
                    reason="收款流水号已入账，恢复原充值结果",
                )
                return replay_response(prior)
            if (
                trade_no
                and WeChatRechargeIntent.objects.filter(
                    Q(refund_transaction_id__iexact=trade_no)
                    | (
                        Q(channel_receipt__transaction_id__iexact=trade_no)
                        & (~Q(refund_observation="") | Q(channel_receipt__external_refunds__isnull=False))
                    )
                ).exists()
            ):
                return error_response(
                    409, "WECHAT_RECHARGE_REFUND_REVIEW", "该微信交易已转入退款，须核对渠道结果后处理"
                )
            # 等待档位/钱包锁期间可能开始闭店；持久回执之后再次守住新写。
            denied = recharge_closure_refusal()
            if denied is not None:
                return denied
            try:
                bonus = recharge_quote(amount, units)
            except ValueError as exc:
                return error_from_status(409, str(exc))
            expected_bonus_version = request.data.get("bonus_version")
            if expected_bonus_version and expected_bonus_version != bonus["version"]:
                return error_response(409, "RECHARGE_BONUS_CHANGED", "预存档位已变化，请重新核对赠送金额")
            pending_gift = requested_gift is not None and requested_gift != bonus["gift_amount"]
            gift_amount = 0 if pending_gift else bonus["gift_amount"]
            try:
                wallet = (
                    get_wallet(account_id=target_account.pk, user_id=legacy_user_id, for_update=True)
                    if target_account
                    else get_wallet(user_id=legacy_user_id, for_update=True)
                )
            except WalletAddressingError:
                return error_from_status(409, "账号与钱包归属不一致，请先核对")
            if wallet.coin_units_per_coin != units:
                transaction.set_rollback(True)
                return error_response(409, "RECHARGE_COIN_UNITS_CHANGED", "钱包记账单位已变化，请重新确认充值金额")
            # 旧 user_id 可能映射到陪玩的业务账户；不得借旧身份绕过限制。
            if wallet.account_id and wallet.account.account_type != ClubAccount.AccountType.BOSS:
                transaction.set_rollback(True)
                return error_from_status(403, "仅老板可充值；陪玩钱包请按权限调账")
            if not wallet.account_id and (gift_amount or pending_gift):
                transaction.set_rollback(True)
                return error_from_status(409, "该历史钱包尚未关联老板账号，请先核对后再登记赠送")
            if not wallet.is_active:
                return error_from_status(403, "该钱包已停用，无法充值")
            recharge_cycle = None
            if wallet.account_id:
                # Retirement uses the same wallet -> account lock order.  A
                # successful request is replayed above before this check; a
                # new recharge must belong to the current active membership.
                recharge_account = (
                    ClubAccount.objects.select_for_update()
                    .filter(pk=wallet.account_id, account_type=ClubAccount.AccountType.BOSS)
                    .first()
                )
                if (
                    not recharge_account
                    or not recharge_account.is_active
                    or not recharge_account.license_membership_active
                ):
                    transaction.set_rollback(True)
                    return error_from_status(409, "老板已退店或账号停用，请先恢复本店身份后充值")
                recharge_cycle = recharge_account.business_cycle
            if (
                max(
                    wallet.balance + amount + gift_amount,
                    wallet.total_recharge + amount,
                    wallet.total_gift + gift_amount,
                )
                > limit
            ):
                return error_from_status(400, "充值后余额或累计金额超过系统范围，请核对金额")
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=key,
                scope="admin.recharge",
                fingerprint=f"{legacy_user_id if legacy_user_id is not None else 'account:' + str(wallet.account_id)}:{amount}:{requested_gift}:{trade_no}",
            )
            if not allowed:
                return error_from_status(409, reason)
            if trade_no:
                try:
                    if not claim_store_receipt(trade_no, purpose="WALLET"):
                        raise ValueError("该收款流水已登记，请先核对原充值回执")
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return error_response(409, "RECHARGE_RECEIPT_CLAIM_CONFLICT", str(exc))
            try:
                with transaction.atomic():
                    record = RechargeRecord.objects.create(
                        user_id=legacy_user_id,
                        account_id=wallet.account_id,
                        account_business_cycle=recharge_cycle,
                        amount=amount,
                        gift_amount=gift_amount,
                        trade_no=trade_no,
                        bonus_snapshot=bonus,
                        receipt_key=receipt_key(trade_no),
                        receipt_fingerprint=receipt_fingerprint if trade_no else None,
                        proof_image=proof_image,
                        remark=remark,
                        operator=request.legacy_user,
                        operator_account=request.account,
                    )
            except IntegrityError:
                transaction.set_rollback(True)
                return error_from_status(409, "该收款流水已入账，请勿重复充值")
            post_recharge_assets(
                record,
                wallet,
                default_topup_remark=f"企微客服充值兑换{current_currency_name()}",
                default_gift_remark=f"客服赠送{current_currency_name()}",
            )
            if pending_gift:
                RechargeGiftApproval.objects.create(
                    recharge=record, standard_amount=bonus["gift_amount"], requested_amount=requested_gift
                )
            record_recharge(record)
            save_recharge_receipt(request.account, key, request_fingerprint, record)
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            log_values = dict(
                account_id=record.account_id,
                user_id=record.user_id,
                tx_type=Transaction.TxType.TOPUP,
                amount=record.amount,
                coin_units_per_coin=units,
                balance_before=record.recharge_tx.balance_before,
                balance_after=record.recharge_tx.balance_after,
                trace_id=new_trace_id(),
                request_id=normalize_request_id(key),
                operator_id=request.account.pk,
                reason="企微客服充值",
            )
            transaction.on_commit(lambda: log_money_event("wallet.recharge", **log_values), robust=True)
            # Bind the notice to this recharge's membership and currency.
            # A delayed callback must not deliver an old recharge to a boss
            # who has since left and rejoined the store.
            if recharge_notice_enabled():
                record_recharge_notice(record, gift_pending=bool(pending_gift))
            else:
                recharge_currency = current_currency_name()
                transaction.on_commit(
                    lambda: _push_message_safe(
                        recipient_id=legacy_user_id,
                        recipient_account_id=wallet.account_id,
                        title="充值已到账",
                        preview=(
                            f"客服确认收款，本金到账 {amount // units} {recharge_currency}，赠送待审批"
                            if pending_gift
                            else f"客服确认收款，到账 {(amount + gift_amount) // units} {recharge_currency}"
                        ),
                        recipient_business_cycle=recharge_cycle,
                        require_cycle=bool(wallet.account_id),
                    )
                )

        return Response(
            {
                "code": 0,
                "msg": "本金已到账，赠送待审批" if pending_gift else "已按 1:10 兑换规则入账店币",
                "data": {
                    "wallet": self.get_serializer(wallet).data,
                    "record": AdminRechargeRecordSerializer(record).data,
                    "credited_coins": (amount + gift_amount) // units,
                    "exchange_rate": 10,
                    "gift_approval_pending": pending_gift,
                },
            }
        )


class RechargeRecordViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """老板充值记录：列表 / 筛选。"""

    serializer_class = AdminRechargeRecordSerializer
    default_perm = "recharge:view"
    required_perms = {"gift_decision": "recharge:gift_approve"}

    @action(detail=True, methods=["post"], url_path="gift-decision")
    def gift_decision(self, request, pk=None):
        decision = request.data.get("decision")
        reason = request.data.get("reason", "")
        if not isinstance(reason, str) or len(reason.strip()) > 255:
            return error_from_status(400, "审批说明不能超过 255 字")
        try:
            resolve_recharge_gift(pk, decision, reason.strip(), request.account, request.legacy_user)
        except RechargeGiftApproval.DoesNotExist:
            return error_from_status(404, "充值赠送审批不存在")
        except RechargeApprovalError as exc:
            return error_from_status(409, str(exc))
        record = self.get_queryset().get(pk=pk)
        message = "审批完成，赠送已按结果入账" if record.gift_amount else "审批完成，本次无赠送金额"
        return Response({"code": 0, "msg": message, "data": self.get_serializer(record).data})

    def get_queryset(self):
        qs = (
            RechargeRecord.objects.select_related(
                "user",
                "user__boss_type",
                "operator",
                "operator_account",
                "account",
                "account__boss_type",
                "gift_approval",
                "recharge_tx",
                "wechat_receipt__intent",
            )
            .annotate(verified_principal=Exists(recharges_with_posted_principal().filter(pk=OuterRef("pk"))))
            .order_by("-created_at")
        )
        approval_status = self.request.query_params.get("gift_approval_status")
        if approval_status:
            if approval_status not in ("PENDING", "APPROVED", "REJECTED"):
                raise ValidationError("请选择有效的赠送审批状态")
            qs = qs.filter(gift_approval__status=approval_status)
        wallet_id = self.request.query_params.get("wallet_id")
        if wallet_id:
            if (
                not wallet_id.isascii()
                or not wallet_id.isdigit()
                or len(wallet_id) > 19
                or not 0 < int(wallet_id) <= 9223372036854775807
            ):
                raise ValidationError("钱包编号无效")
            # Explicit account ownership takes precedence over legacy mapping.
            # Unlinked historical records retain the legacy wallet association.
            qs = qs.filter(
                Q(account__wallet__pk=int(wallet_id)) | Q(account__isnull=True, user__wallet__pk=int(wallet_id))
            )
        trade_no = self.request.query_params.get("trade_no", "").strip()
        if trade_no:
            qs = qs.filter(trade_no__iexact=trade_no)
        account_id = self.request.query_params.get("account_id")
        user_id = self.request.query_params.get("user_id")
        if account_id:
            if (
                not account_id.isascii()
                or not account_id.isdigit()
                or len(account_id) > 19
                or not 0 < int(account_id) <= 9223372036854775807
            ):
                return qs.none()
            account_id = int(account_id)
            legacy_user_id = _legacy_user_id_from_account_id(account_id)
            qs = qs.filter(
                Q(account_id=account_id)
                | Q(account__isnull=True, user_id=legacy_user_id if legacy_user_id is not None else -1)
            )
        elif user_id:
            qs = qs.filter(user_id=user_id)
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get("boss_no")
        if boss_no:
            qs = qs.filter(
                Q(account__account_no__icontains=boss_no) | Q(account__isnull=True, user__boss_no__icontains=boss_no)
            )
        nickname = self.request.query_params.get("nickname")
        if nickname:
            qs = qs.filter(
                Q(account__nickname__icontains=nickname) | Q(account__isnull=True, user__nickname__icontains=nickname)
            )
        phone = self.request.query_params.get("phone")
        if phone:
            qs = qs.filter(Q(account__phone__icontains=phone) | Q(account__isnull=True, user__phone__icontains=phone))
        return qs


class DisposeRecordViewSet(WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    """奖励罚款记录：列表 / 筛选。"""

    serializer_class = AdminDisposeRecordSerializer
    default_perm = "dispose:view"

    def get_queryset(self):
        qs = DisposeRecord.objects.select_related("user", "account", "operator", "operator_account").order_by(
            "-created_at"
        )
        account_id = self.request.query_params.get("account_id")
        user_id = self.request.query_params.get("user_id")
        if account_id:
            legacy_user_id = _legacy_user_id_from_account_id(account_id)
            valid_id = (
                int(account_id)
                if account_id.isascii()
                and account_id.isdigit()
                and len(account_id) <= 19
                and 0 < int(account_id) <= 9223372036854775807
                else -1
            )
            qs = qs.filter(
                Q(account_id=valid_id)
                | Q(account__isnull=True, user_id=legacy_user_id if legacy_user_id is not None else -1)
            )
        elif user_id:
            qs = qs.filter(user_id=user_id)
        dispose_type = self.request.query_params.get("dispose_type")
        if dispose_type:
            qs = qs.filter(dispose_type=dispose_type.upper())
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | (
                    Q(account__isnull=True)
                    & (Q(user__username__icontains=keyword) | Q(user__nickname__icontains=keyword))
                )
            )
        return qs


class TransactionViewSet(WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminTransactionSerializer
    default_perm = "transaction:view"

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        if args:
            instances = args[0] if kwargs.get("many") else [args[0]]
            serializer.context["addon_links"] = addon_links_with_segments(instances)
        return serializer

    def get_queryset(self):
        qs = Transaction.objects.select_related(
            "wallet", "wallet__user", "wallet__account", "operator", "operator_account", "order"
        ).order_by("-created_at")
        order_no = self.request.query_params.get("order_no_exact", "").strip()
        if order_no:
            matches = Order.objects.filter(
                Q(order_no=order_no) | Q(pk__in=entity_ids_for_code(order_no, "orders.order", exact=True))
            )
            addon_payments = OrderAddonPayment.objects.filter(intent__order__in=matches).values("buyer_transaction_id")
            addon_refunds = OrderAddonRefund.objects.filter(order__in=matches)
            addon_participants = OrderAddonRefundParticipant.objects.filter(proposal__refund__order__in=matches).values(
                "provider_transaction_id"
            )
            addon_income = OrderAddonSettlement.objects.filter(payment__intent__order__in=matches).values(
                "income_transaction_id"
            )
            segment_addon_income = OrderSegmentAddonSettlement.objects.filter(
                payment__intent__order__in=matches
            ).values("income_transaction_id")
            addon_deposits = RefundDepositDeficit.objects.filter(addon_refund__order__in=matches).values(
                "source_store_transaction_id"
            )
            qs = qs.filter(
                Q(order__in=matches)
                | Q(pk__in=addon_payments)
                | Q(pk__in=addon_refunds.values("buyer_transaction_id"))
                | Q(pk__in=addon_refunds.values("provider_transaction_id"))
                | Q(pk__in=addon_participants)
                | Q(pk__in=addon_income)
                | Q(pk__in=segment_addon_income)
                | Q(pk__in=addon_deposits)
            )
        wallet_id = self.request.query_params.get("wallet_id")
        if wallet_id:
            if (
                not wallet_id.isascii()
                or not wallet_id.isdigit()
                or len(wallet_id) > 19
                or not 0 < int(wallet_id) <= 9223372036854775807
            ):
                raise ValidationError("钱包编号无效")
            qs = qs.filter(wallet_id=int(wallet_id))
        tx_type = self.request.query_params.get("tx_type")
        if tx_type:
            qs = qs.filter(tx_type=tx_type.upper())
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(tx_no__icontains=keyword)
                | Q(wallet__account__username__icontains=keyword)
                | Q(wallet__account__nickname__icontains=keyword)
                | (Q(wallet__account__isnull=True) & Q(wallet__user__username__icontains=keyword))
                | (Q(wallet__account__isnull=True) & Q(wallet__user__nickname__icontains=keyword))
            )
        return qs


class ProviderReportViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminProviderReportSerializer
    default_perm = "report:view"
    required_perms = {
        "approve": "report:audit",
        "reject": "report:audit",
    }

    def get_queryset(self):
        qs = (
            ProviderReport.objects.select_related(
                "provider",
                "provider__escort_profile__level",
                "provider_account",
                "provider_account__escort_profile",
                "auditor",
                "order",
            )
            .prefetch_related(
                "result_images",
                "order__providers",
            )
            .exclude(status=ProviderReport.Status.DRAFT)
            .order_by("-created_at")
        )
        if self.request.query_params.get("exclude_direct_test") == "1":
            qs = qs.filter(Q(order__isnull=True) | Q(order__direct_payment__isnull=True))
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())

        def provider_match(field, value):
            return Q(**{f"provider_account__{field}__icontains": value}) | (
                Q(provider_account__isnull=True) & Q(**{f"provider__{field}__icontains": value})
            )

        def profile_name_match(value):
            return Q(provider_account__escort_profile__display_name__icontains=value) | (
                Q(provider_account__isnull=True) & Q(provider__escort_profile__display_name__icontains=value)
            )

        def profile_no_match(value):
            return Q(provider_account__escort_profile__escort_no__icontains=value) | (
                Q(provider_account__isnull=True) & Q(provider__escort_profile__escort_no__icontains=value)
            )

        keyword = (self.request.query_params.get("keyword") or "").strip()
        report_id = None
        if keyword.startswith('#'):
            digits = keyword[1:]
            if 1 <= len(digits) <= 19 and digits.isascii() and digits.isdigit():
                candidate = int(digits)
                if 1 <= candidate <= 9223372036854775807:
                    report_id = candidate
        if report_id is not None:
            qs = qs.filter(pk=report_id)
        elif keyword:
            qs = qs.filter(
                Q(game_name__icontains=keyword)
                | provider_match("username", keyword)
                | provider_match("nickname", keyword)
                | profile_name_match(keyword)
                | profile_no_match(keyword)
                | Q(order__order_no__icontains=keyword)
                | Q(order_id__in=entity_ids_for_code(keyword, "orders.order"))
            )
        game_name = self.request.query_params.get("game_name")
        if game_name:
            qs = qs.filter(game_name__icontains=game_name)
        provider_username = self.request.query_params.get("provider_username")
        if provider_username:
            qs = qs.filter(provider_match("username", provider_username))
        provider_nickname = self.request.query_params.get("provider_nickname")
        if provider_nickname:
            qs = qs.filter(
                provider_match("nickname", provider_nickname)
                | profile_name_match(provider_nickname)
                | profile_no_match(provider_nickname)
            )
        if self.request.query_params.get("order_blocked") == "1":
            qs = qs.filter(pending_report_order_block_q(qs, verify_formal_points=self.request.method == "GET"))
        return qs

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("exclude_direct_test") == "1" and response.data.get("code") == 0:
            response.data["data"]["exclude_direct_test_applied"] = True
        return response

    def _manual_approval_result(self, report, credit, *, replayed=False):
        data = self.get_serializer(report).data
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            data["wallet_credit"] = {
                "amount": credit.amount,
                "coin_units_per_coin": credit.coin_units_per_coin,
                "transaction_id": credit.pk,
            }
        return Response({"code": 0, "data": data, "msg": "已核对原报单入账" if replayed else "已通过并入账"})

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        initial = self.get_object()
        if initial.order_id:
            try:
                report = approve_order_report(
                    initial.pk,
                    operator=request.legacy_user,
                    operator_account=request.account,
                )
            except ClockUnavailable as exc:
                return error_from_status(503, str(exc))
            except ClockConflict as exc:
                return error_from_status(409, str(exc))
            except (SettlementError, WalletAddressingError) as exc:
                return error_from_status(400, str(exc))
            return Response({"code": 0, "data": self.get_serializer(report).data, "msg": "凭证审核通过"})
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        original_approval = book_enabled and initial.status == ProviderReport.Status.APPROVED
        lifecycle_provider = None
        if not original_approval and getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            lifecycle_provider = ClubAccount.objects.filter(
                pk=initial.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER
            ).first()
            if not lifecycle_provider:
                return error_from_status(409, "报单陪玩账号归属待核对")
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return error_from_status(503, "报单陪玩账号状态暂不可核验")
        with transaction.atomic():
            paused = None
            if not original_approval:
                try:
                    admit_wallet_write()
                except WalletBookWritePaused as exc:
                    paused = exc
            if lifecycle_provider and paused is None:
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "报单陪玩账号状态暂不可核验")
            report = ProviderReport.objects.select_for_update().get(pk=pk)
            auditor = request.account
            if book_enabled:
                if report.order_id is not None:
                    return error_from_status(409, "报单已关联订单，请重新核对审核入口")
                auditor = ClubAccount.objects.filter(
                    pk=auditor.pk, business_cycle=auditor.business_cycle, account_type=ClubAccount.AccountType.STAFF
                ).first()
                if "report:audit" not in get_account_permissions(auditor):
                    raise PermissionDenied("报单审核权限已变化，请重新登录核对")
                if report.status == ProviderReport.Status.APPROVED:
                    if report.auditor_account_id != auditor.pk:
                        return error_from_status(409, "请使用原审核账号核对报单入账")
                    credit = manual_report_credit(report, require_audit=True)
                    if not credit:
                        return error_response(409, "REPORT_PAYMENT_REVIEW", "原报单入账待核对")
                    return self._manual_approval_result(report, credit, replayed=True)
            if paused is not None:
                raise paused
            if original_approval or report.status != ProviderReport.Status.PENDING:
                return error_from_status(400, "该报单已审核，无法重复操作")
            if report.transaction_id:
                return error_from_status(409, "历史报单已有入账关联，请先核对")
            if book_enabled:
                if (
                    not request.legacy_user
                    or auditor.admin_membership.user_id != request.legacy_user.pk
                    or not LegacyAccountMap.objects.filter(
                        account_id=auditor.pk, legacy_user_id=request.legacy_user.pk
                    ).exists()
                    or (report.provider_id, report.provider_account_id)
                    != (initial.provider_id, initial.provider_account_id)
                    or not report.provider_account_id
                    or not report_has_valid_order_share(report)
                ):
                    return error_response(409, "REPORT_PAYMENT_REVIEW", "报单原审核人或陪玩账号待核对")
            if lifecycle_provider and (
                report.order_id is not None
                or report.provider_account_id != lifecycle_provider.pk
                or report.provider_id != initial.provider_id
                or not ClubAccount.objects.filter(
                    pk=lifecycle_provider.pk,
                    account_type=ClubAccount.AccountType.PROVIDER,
                    business_cycle=lifecycle_provider.business_cycle,
                ).exists()
            ):
                return error_from_status(409, "报单陪玩归属或账号周期已变化，请刷新后核对")

            rate, source_label = legacy_report_commission(report)

            payout = report.amount * (100 - rate) // 100
            profile = EscortProfile.objects.select_for_update().filter(user_id=report.provider_id).first()

            wallet = get_wallet(
                user_id=report.provider_id,
                account_id=report.provider_account_id,
                for_update=True,
            )
            units = wallet.coin_units_per_coin
            wallet_income = convert_coin_units(payout, LEGACY_COIN_UNITS, units)
            balance_before = wallet.balance
            if balance_before + wallet_income > coin_amount_limit(units):
                return error_from_status(409, "报单入账超出钱包余额范围，请先核对")
            wallet.balance += wallet_income
            wallet.save(update_fields=["balance"])
            tx = Transaction.objects.create(
                wallet=wallet,
                amount=wallet_income,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.INCOME,
                balance_before=balance_before,
                balance_after=wallet.balance,
                operator=request.legacy_user,
                operator_account=auditor,
                remark=(
                    f"报单入账：{report.game_name}"
                    f"（金额{report.amount // LEGACY_COIN_UNITS}{current_currency_name()}，抽成{rate}%，{source_label}）"
                ),
            )

            report.status = ProviderReport.Status.APPROVED
            try:
                hold_provider_income(tx, profile=profile, hold_hours=order_hold_hours())
            except ClockUnavailable as exc:
                transaction.set_rollback(True)
                return error_from_status(503, str(exc))
            except (ClockConflict, ValueError) as exc:
                transaction.set_rollback(True)
                return error_from_status(409, str(exc))
            report.commission_rate = rate
            report.payout_amount = payout
            report.auditor = request.legacy_user
            report.auditor_account = auditor
            report.transaction = tx
            report.audited_at = tx.created_at
            report.save(
                update_fields=[
                    "status",
                    "commission_rate",
                    "payout_amount",
                    "auditor",
                    "auditor_account",
                    "transaction",
                    "audited_at",
                ]
            )
            recipient_cycle = wallet.account.business_cycle if wallet.account_id else None
            transaction.on_commit(lambda: notify_report_update(report))
            preview = f"{report.game_name} 报单已通过，入账 {wallet_income // units} {current_currency_name()}"
            detail = (
                f"报单金额 {report.amount // LEGACY_COIN_UNITS} {current_currency_name()}，"
                f"平台抽成 {rate}%（{source_label}），实际入账 {wallet_income // units} {current_currency_name()}。"
            )
            recorded_notice = bool(book_enabled and notice_enabled() and report.provider_account_id and recipient_cycle)
            if recorded_notice:
                record_notice(report, None, recipient_cycle, preview, detail=detail)

        if not recorded_notice:
            create_message(
                recipient_id=report.provider_id,
                recipient_account_id=wallet.account_id,
                recipient_business_cycle=recipient_cycle,
                title="报单审核通过",
                preview=preview,
                detail=detail,
                action_url="/pages/report/index",
            )
        return self._manual_approval_result(report, tx)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        audit_remark = (request.data.get("audit_remark") or "").strip()[:255]
        if not audit_remark:
            return error_from_status(400, "请填写驳回原因")
        initial = self.get_object()
        lifecycle_provider = None
        if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
            lifecycle_provider = ClubAccount.objects.filter(
                pk=initial.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER
            ).first()
            if lifecycle_provider is None:
                return error_from_status(409, "报单陪玩账号归属待核对")
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return error_from_status(503, "报单陪玩账号状态暂不可核验")
        with transaction.atomic():
            if lifecycle_provider:
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "报单陪玩账号状态暂不可核验")
            if initial.order_id:
                report_order = Order.objects.select_for_update().get(pk=initial.order_id)
                if lifecycle_provider:
                    if not report_order_cycle_matches(report_order, lifecycle_provider):
                        return error_from_status(409, "订单陪玩来源周期待核对")
            report = ProviderReport.objects.select_for_update().get(pk=pk)
            if lifecycle_provider and (
                report.order_id != initial.order_id
                or report.provider_account_id != lifecycle_provider.pk
                or report.provider_id != initial.provider_id
                or not ClubAccount.objects.filter(
                    pk=lifecycle_provider.pk,
                    account_type=ClubAccount.AccountType.PROVIDER,
                    business_cycle=lifecycle_provider.business_cycle,
                ).exists()
            ):
                return error_from_status(409, "报单陪玩归属或账号周期已变化，请刷新后核对")
            if report.status != ProviderReport.Status.PENDING:
                return error_from_status(400, "该报单已审核，无法重复操作")
            clock = None
            review_subject_id = None
            if initial.order_id:
                if legacy_report_clock_chain_enabled(report_order):
                    try:
                        clock = require_clock()
                        review_subject_id = legacy_report_review_subject_id(
                            report_order,
                            report,
                            clock,
                            approved=False,
                        )
                    except ClockUnavailable as exc:
                        return error_from_status(503, str(exc))
                    except ClockConflict as exc:
                        return error_from_status(409, str(exc))
            report.status = ProviderReport.Status.REJECTED
            report.audit_remark = audit_remark
            report.auditor = request.legacy_user
            report.auditor_account = request.account
            report.audited_at = clock.at if clock is not None else timezone.now()
            report.save(
                update_fields=[
                    "status",
                    "audit_remark",
                    "auditor",
                    "auditor_account",
                    "audited_at",
                ]
            )
            if clock is not None:
                record(report_order, "SUBMISSION", review_subject_id, "REVIEW", clock)
            if report.order_id:
                refresh_report_clock(report.order)
                report_cycle = recipient_cycle(report.order, report.provider_account_id)
                if report_notice_enabled():
                    record_report_notice(
                        report,
                        report.order,
                        report_cycle,
                        f"{report.game_name} 报单被驳回",
                        kind="REJECTED",
                        detail=f"驳回原因：{audit_remark}",
                    )
                else:
                    transaction.on_commit(
                        lambda: push_message_safe(
                            recipient_id=report.provider_id,
                            recipient_account_id=report.provider_account_id,
                            recipient_business_cycle=report_cycle,
                            require_cycle=True,
                            title="报单审核未通过",
                            preview=f"{report.game_name} 报单被驳回",
                            detail=f"驳回原因：{audit_remark}",
                            msg_type="ORDER",
                            related_order_id=report.order_id,
                            action_url="/pages/report/index",
                        )
                    )
            transaction.on_commit(lambda: notify_report_update(report))

        if not report.order_id:
            create_message(
                recipient_id=report.provider_id,
                recipient_account_id=report.provider_account_id,
                title="报单审核未通过",
                preview=f"{report.game_name} 报单被驳回",
                detail=f"驳回原因：{audit_remark}",
                msg_type="SYSTEM",
                action_url="/pages/report/index",
            )
        return Response({"code": 0, "data": self.get_serializer(report).data, "msg": "已驳回"})


class PaymentRulesView(APIView):
    permission_classes = [IsConsoleUser]

    def _handle(self, request, method):
        if not request.account.license_membership_active or payment_rules.PERMISSION not in get_account_permissions(request.account):
            return error_from_status(403, '无权管理资金规则')
        try:
            if method == 'preview':
                result = payment_rules.preview(request.data)
            else:
                enabled = sandbox_enabled()
                if method == 'save' and not enabled:
                    return error_from_status(403, '当前环境尚未开放资金规则发布')
                row = payment_rules.publish(request.account, request.data) if method == 'save' else payment_rules.current()
                result = dict(payment_rules.public(row), can_publish=enabled)
        except payment_rules.ConfigChanged:
            return error_response(409, 'PAYMENT_RULE_CHANGED', '资金规则已更新或请求号冲突，请重新读取')
        except (ValueError, KeyError, TypeError, OverflowError):
            return error_from_status(400, '请核对比例、金额及责任席位的可退份额')
        return Response({'code': 0, 'data': result, 'msg': '资金规则已核对'})

    def get(self, request):
        return self._handle(request, 'read')

    def post(self, request):
        return self._handle(request, 'preview')

    def put(self, request):
        return self._handle(request, 'save')


class CommissionConfigView(APIView):
    """平台抽成率配置：GET 读取，PUT 修改（需 report:audit）。"""

    permission_classes = [IsConsoleUser]

    def put(self, request):
        if "report:audit" not in get_user_permissions(request.account):
            return error_from_status(403, "无操作权限")
        mode = request.data.get("commission_type", "PERCENT")
        try:
            if mode not in ("PERCENT", "FIXED"):
                raise PricingError("请选择百分比或整单固定金额")
            fixed = integer(request.data.get("commission_fixed"), "整单固定抽成金额") if mode == "FIXED" else 0
            rate_value = request.data.get("rate", request.data.get("commission_rate"))
            rate = integer(rate_value, "抽成率", 100) if mode == "PERCENT" or rate_value is not None else None
        except PricingError as exc:
            return error_from_status(400, str(exc))
        with transaction.atomic():
            lock_catalog()
            SystemConfig.objects.update_or_create(
                key=TYPE_KEY, defaults={"value": mode, "remark": "订单抽成方式；自动策略除外"}
            )
            SystemConfig.objects.update_or_create(
                key=FIXED_KEY, defaults={"value": str(fixed), "remark": "整单固定抽成；内部账务单位"}
            )
            # Standalone historical/manual reports still use this percentage.
            if rate is not None:
                SystemConfig.objects.update_or_create(
                    key=COMMISSION_RATE_KEY, defaults={"value": str(rate), "remark": "默认百分比抽成(%)"}
                )
        data = global_config()
        data["rate"] = data["commission_rate"]
        return Response({"code": 0, "data": data, "msg": "订单抽成配置已更新"})

    def get(self, request):
        if not {"report:view", "report:audit"}.intersection(get_account_permissions(request.account)):
            return error_from_status(403, "无操作权限")
        data = global_config()
        data["rate"] = data["commission_rate"]
        return Response({"code": 0, "data": data})


def _withdraw_claim_is_current(withdraw, expected_claimed_at):
    """Bind a review to the claim the operator actually inspected."""
    if not isinstance(expected_claimed_at, str):
        return False
    try:
        expected = parse_datetime(expected_claimed_at)
    except (TypeError, ValueError):
        return False
    return bool(expected and timezone.is_aware(expected) and withdraw.claimed_at == expected)


class WithdrawRequestViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminWithdrawSerializer
    default_perm = "withdraw:view"
    required_perms = {
        "claim": "withdraw:audit",
        "release_claim": ["withdraw:view", "withdraw:release"],
        "approve": "withdraw:audit",
        "reject": "withdraw:audit",
    }

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        claim_scope = request.query_params.get("claim_scope", "")
        if claim_scope:
            response.data["data"]["claim_scope_applied"] = claim_scope
        if request.query_params.get("status", "").upper() == "PENDING":
            response.data["data"]["pending_order"] = "oldest_first"
        return response

    def get_queryset(self):

        restricted = active_holds().filter(
            provider_account_id=OuterRef("account_id"), provider_business_cycle=OuterRef("account_business_cycle")
        )
        qs = (
            WithdrawRequest.objects.select_related(
                "user", "account", "auditor", "auditor_account", "claimed_by_account"
            )
            .annotate(withdrawal_restricted=Exists(restricted))
            .order_by("-created_at")
        )
        # Queue filters only apply to listing; a stale list URL must never
        # hide the record during a claim or review action.
        if self.action == "list":
            claim_scope = self.request.query_params.get("claim_scope", "")
            if claim_scope:
                qs = qs.filter(workflow_version=2)
            if claim_scope == "unclaimed":
                qs = qs.filter(claimed_by_account__isnull=True)
            elif claim_scope == "mine":
                qs = qs.filter(claimed_by_account=self.request.account)
            elif claim_scope == "other":
                qs = qs.filter(claimed_by_account__isnull=False).exclude(claimed_by_account=self.request.account)
            elif claim_scope:
                raise rest_serializers.ValidationError({"claim_scope": "领取范围无效"})

        def provider_match(field, value):
            return Q(**{f"account__{field}__icontains": value}) | Q(
                account__isnull=True, **{f"user__{field}__icontains": value}
            )

        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
            if self.action == "list" and status_filter.upper() == "PENDING":
                qs = qs.order_by("created_at", "id")
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                provider_match("username", keyword)
                | provider_match("nickname", keyword)
                | Q(payee_name__icontains=keyword)
                | Q(payee_account__icontains=keyword)
            )
        provider_username = self.request.query_params.get("provider_username")
        if provider_username:
            qs = qs.filter(provider_match("username", provider_username))
        provider_nickname = self.request.query_params.get("provider_nickname")
        if provider_nickname:
            qs = qs.filter(provider_match("nickname", provider_nickname))
        payee_name = self.request.query_params.get("payee_name")
        if payee_name:
            qs = qs.filter(payee_name__icontains=payee_name)
        payee_account = self.request.query_params.get("payee_account")
        if payee_account:
            qs = qs.filter(payee_account__icontains=payee_account)
        payee_method = (self.request.query_params.get("payee_method") or "").strip().upper()
        if payee_method:
            if payee_method not in WithdrawRequest.PayeeMethod.values:
                raise rest_serializers.ValidationError({"payee_method": "收款方式无效"})
            qs = qs.filter(payee_method=payee_method)
        return qs

    @action(detail=True, methods=["post"])
    def claim(self, request, pk=None):
        # Conditional UPDATE is atomic across workers and also works in SQLite;
        # a retry by the same claimant is idempotent.
        with transaction.atomic():
            updated = WithdrawRequest.objects.filter(
                pk=pk,
                status=WithdrawRequest.Status.PENDING,
                workflow_version=2,
                claimed_by_account__isnull=True,
            ).update(claimed_by_account=request.account, claimed_at=timezone.now())
            # List query parameters must not hide a claim that was just
            # written and turn a successful mutation into a false 404.
            withdraw = (
                WithdrawRequest.objects.select_related(
                    "user",
                    "account",
                    "auditor",
                    "auditor_account",
                    "claimed_by_account",
                )
                .filter(pk=pk)
                .first()
            )
            if not withdraw:
                return error_from_status(404, "提现申请不存在")
            if withdraw.workflow_version != 2:
                return error_from_status(409, "历史提现须先人工核实付款状态")
            if withdraw.status != WithdrawRequest.Status.PENDING:
                return error_from_status(409, "该提现已审核，请刷新列表")
            if withdraw.claimed_by_account_id != request.account.pk:
                return error_from_status(409, "该申请已由其他客服领取，请刷新列表")
            if updated:
                transaction.on_commit(lambda: notify_withdraw_update(withdraw))
        return Response({"code": 0, "data": self.get_serializer(withdraw).data, "msg": "已领取"})

    @action(detail=True, methods=["post"], url_path="release-claim")
    def release_claim(self, request, pk=None):

        reason = request.data.get("reason")
        expected_account = request.data.get("expected_claimed_by_account")
        expected_time = request.data.get("expected_claimed_at")
        if request.data.get("confirmed_unpaid") is not True:
            return error_from_status(400, "请确认已核实该申请尚未打款")
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 255:
            return error_from_status(400, "请填写 255 字以内的释放原因")
        if type(expected_account) is not int or expected_account < 1 or not isinstance(expected_time, str):
            return error_from_status(400, "领取信息已变化，请刷新后重新核实")
        try:
            expected_time_value = parse_datetime(expected_time)
        except (TypeError, ValueError):
            expected_time_value = None
        if not expected_time_value or timezone.is_naive(expected_time_value):
            return error_from_status(400, "领取时间无效，请刷新后重新核实")

        with transaction.atomic():
            withdraw = WithdrawRequest.objects.select_for_update().filter(pk=pk).first()
            if not withdraw:
                return error_from_status(404, "提现申请不存在")
            if withdraw.workflow_version != 2:
                return error_from_status(409, "历史提现须先人工核实付款状态")
            if (
                withdraw.status != WithdrawRequest.Status.PENDING
                or not withdraw.claimed_by_account_id
                or withdraw.claimed_by_account_id != expected_account
                or withdraw.claimed_at != expected_time_value
            ):
                return error_from_status(409, "申请状态或领取人已变化，请刷新后重新核实")

            old_claimed_at = withdraw.claimed_at.isoformat()
            withdraw.claimed_by_account = None
            withdraw.claimed_at = None
            withdraw.save(update_fields=["claimed_by_account", "claimed_at"])
            AdminAuditLog.objects.create(
                operator=request.legacy_user,
                operator_account=request.account,
                operator_name=(request.account.nickname or request.account.username)[:150],
                method="POST",
                path=request.path[:255],
                resource="withdrawals",
                object_id=str(withdraw.pk),
                request_body={
                    "reason": reason.strip(),
                    "confirmed_unpaid": True,
                    "previous_claimed_by_account": expected_account,
                    "previous_claimed_at": old_claimed_at,
                },
                status_code=200,
                ip=request.META.get("REMOTE_ADDR") or None,
            )
            transaction.on_commit(lambda: notify_withdraw_update(withdraw))
        request._request._business_audit_recorded = True
        return Response({"code": 0, "data": self.get_serializer(withdraw).data, "msg": "已释放，可由其他客服领取"})

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return store_approve(self, request, pk)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):

        audit_remark = (request.data.get("audit_remark") or "").strip()[:255]
        if not audit_remark:
            return error_from_status(400, "请填写驳回原因")
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                replay = rejection_replay(self, request, WithdrawRequest.objects.filter(pk=pk).first(), audit_remark)
                if replay is not None:
                    return replay
                raise
            provider = None
            if getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False):
                provider_id = WithdrawRequest.objects.filter(pk=pk).values_list("account_id", flat=True).first()
                provider = ClubAccount.objects.filter(pk=provider_id, account_type="PROVIDER").first()
                if provider is None:
                    return error_from_status(409, "提现所属陪玩待核对")
                try:
                    lock_provider_operation(provider)
                except ProviderLifecycleError:
                    return error_from_status(503, "陪玩账号状态暂不可核验，请联系平台")
            withdraw = WithdrawRequest.objects.select_for_update().get(pk=pk)
            if provider is not None and withdraw.account_id != provider.pk:
                return error_from_status(409, "提现所属陪玩已变化，请重新核对")
            if withdraw.workflow_version != 2:
                return error_from_status(409, "历史提现须先人工核实付款状态，不能直接驳回")
            replay = rejection_replay(self, request, withdraw, audit_remark)
            if replay is not None:
                return replay
            if not matches_cycle(withdraw):
                return error_from_status(409, "提现申请账号周期待核对")
            if withdraw.status != WithdrawRequest.Status.PENDING:
                return error_from_status(400, "该提现已审核，无法重复操作")
            if withdraw.claimed_by_account_id != request.account.pk:
                return error_from_status(409, "请先领取该申请；已由其他客服领取的申请不能审核")
            if not _withdraw_claim_is_current(withdraw, request.data.get("expected_claimed_at")):
                return error_from_status(409, "领取状态已变化，请刷新后重新核对打款和申请信息")

            wallet = get_wallet(
                user_id=withdraw.user_id,
                account_id=withdraw.account_id,
                for_update=True,
                create=False,
            )
            if wallet is None:
                return error_from_status(400, "申请人钱包不存在，无法驳回")
            try:
                release_locked(withdraw, wallet, actor_kind="STORE", actor_account=request.account, reason=audit_remark)
            except ValueError:
                transaction.set_rollback(True)
                return error_from_status(400, "冻结金额异常，无法驳回")

            withdraw.status = WithdrawRequest.Status.REJECTED
            withdraw.audit_remark = audit_remark
            withdraw.auditor = request.legacy_user
            withdraw.auditor_account = request.account
            withdraw.audited_at = timezone.now()
            withdraw.save(
                update_fields=[
                    "status",
                    "audit_remark",
                    "auditor",
                    "auditor_account",
                    "audited_at",
                ]
            )
            withdrawal_message(withdraw, "store_rejected", reason=audit_remark)
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            transaction.on_commit(lambda: notify_withdraw_update(withdraw))

        return Response({"code": 0, "data": self.get_serializer(withdraw).data, "msg": "已驳回"})


class WithdrawConfigView(APIView):
    """提现规则各门店独立保存，编辑与提交共用配置锁。"""

    permission_classes = [IsConsoleUser]

    @transaction.atomic
    def put(self, request):
        if "withdraw:config" not in get_user_permissions(request.account):
            return error_from_status(403, "无操作权限")

        def whole(value, maximum):
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError()
            raw = str(value).strip()
            if not raw.isascii() or not raw.isdigit() or len(raw) > max(10, len(str(maximum))) or int(raw) > maximum:
                raise ValueError()
            return int(raw)

        try:
            units = submitted_coin_units(request.data.get("coin_units_per_coin", LEGACY_COIN_UNITS))
            maximum = coin_amount_limit(units)
            min_amount = whole(request.data.get("min_amount"), maximum)
            tax_rate = whole(request.data.get("tax_rate"), 100)
            threshold = (
                whole(request.data["balance_threshold"], maximum) if "balance_threshold" in request.data else None
            )
        except (TypeError, ValueError):
            return error_from_status(400, "请填写有效的最低金额、余额门槛和 0–100 的整数费率")
        version = request.data.get("expected_version")
        if version is not None and (not isinstance(version, str) or len(version) != 64):
            return error_from_status(400, "配置版本无效，请刷新")
        try:
            current = save_withdraw_rules(min_amount, tax_rate, threshold, version=version, coin_units_per_coin=units)
        except WithdrawConfigChanged as exc:
            return error_response(409, "WITHDRAW_CONFIG_CHANGED", str(exc))
        except ValueError:
            return error_from_status(503, "本店提现金额规则待核对")
        return Response(
            {
                "code": 0,
                "data": current,
                "msg": "提现配置已更新",
            }
        )

    def get(self, request):
        if not {"withdraw:view", "withdraw:audit", "withdraw:config"}.intersection(
            get_account_permissions(request.account)
        ):
            return error_from_status(403, "无操作权限")
        try:
            rules = withdrawal_setup_snapshot()["rules"]
        except ValueError:
            return error_from_status(503, "本店提现金额规则待核对")
        return Response({"code": 0, "data": rules})
