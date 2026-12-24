"""后台首页与陪玩首页的汇总数据。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

from chat.models import ChatSession
from club_accounts.models import ClubAccount
from .dashboard import DashboardRangeSerializer, player_order_metrics
from datetime import datetime, time, timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from engagement.models import RewardClaim
from engagement.queries import tags_ready_for_review
from engagement.serializers import with_claim_return_status
from orders.amount_contract import order_amount_units
from orders.models import AfterSale, Evaluation, Order, OrderRefund, Reservation
from orders.analytics import with_net_amount
from orders.reservation_expiration import expire_due_reservations
from orders.subsidies import pending_subsidy_shares, with_subsidy_obligation
from .permissions import IsConsoleUser, get_account_permissions, get_user_permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from .serializers import AdminOrderSerializer, AdminOrderWithIdentitySerializer
from .serializers_wallet import pending_report_order_block_q
from users.models import EscortProfile
from wallet.models import ProviderReport, Transaction, Wallet, WithdrawRequest
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from common.api_envelope import error_from_status


User = get_user_model()


class DashboardView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        permissions = get_account_permissions(request.account)
        if "dashboard:view" not in permissions:
            return error_from_status(403, "无操作权限")
        if "order:view" in permissions:
            expire_due_reservations()
        # The direct-payment domain is currently simulation-only and cannot
        # represent real customer payment. Keep its test orders out of the
        # operational snapshot until a distinct live payment source exists.
        orders = Order.objects.filter(direct_payment__isnull=True)
        order_units = order_amount_units()
        snapshot_at = timezone.now()
        operational_reports = ProviderReport.objects.filter(
            Q(order__isnull=True) | Q(order__direct_payment__isnull=True)
        )
        paid = with_net_amount(orders.filter(payment_status__in=Order.PAID_STATES)).aggregate(
            amount=Sum("_net_paid_amount"),
            count=Count("id"),
            gift_amount=Sum("_net_paid_amount", filter=Q(is_gift_snapshot=True)),
        )
        pending_paid = orders.filter(status=Order.Status.PENDING, payment_status=Order.PaymentStatus.PAID).aggregate(
            total=Count("id"),
            staff=Count("id", filter=Q(dispatch_route=Order.DispatchRoute.STAFF)),
            public=Count("id", filter=Q(dispatch_route=Order.DispatchRoute.PUBLIC)),
            overdue=Count("id", filter=Q(auto_cancel_at__lte=snapshot_at)),
        )
        pending_withdrawals = None
        pending_subsidies = None
        subsidy_units = None
        if "wallet:view" in permissions and getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
            subsidy_units = (
                Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME)
                .values_list("coin_units_per_coin", flat=True)
                .first()
                or LEGACY_COIN_UNITS
            )
            pending_subsidies = with_subsidy_obligation(pending_subsidy_shares()).aggregate(
                total=Count("subsidy__order_id", distinct=True),
                amount=Sum("obligation_hundredths"),
                unknown=Count("id", filter=Q(obligation_hundredths__isnull=True)),
            )
            try:
                pending_subsidies["amount"] = (
                    None
                    if pending_subsidies["unknown"]
                    else convert_coin_units(pending_subsidies["amount"] or 0, COIN_HUNDREDTHS, subsidy_units)
                )
            except ValueError:
                pending_subsidies["amount"] = None
        if "withdraw:view" in permissions:
            pending_withdrawals = WithdrawRequest.objects.filter(
                status=WithdrawRequest.Status.PENDING, workflow_version=2
            ).aggregate(
                total=Count("id"),
                unclaimed=Count("id", filter=Q(claimed_by_account__isnull=True)),
                mine=Count("id", filter=Q(claimed_by_account=request.account)),
            )
        pending_claims = None
        pending_tag_reviews = None
        ready_tag_reviews = None
        if "engagement:fulfill" in permissions:
            ready_tag_reviews = tags_ready_for_review(RewardClaim.objects.all()).count()
            pending_claims = RewardClaim.objects.aggregate(
                pending=Count("id", filter=Q(status=RewardClaim.Status.PENDING)),
                fulfilling=Count("id", filter=Q(status=RewardClaim.Status.FULFILLING)),
            )
            pending_tag_reviews = (
                with_claim_return_status(
                    RewardClaim.objects.filter(kind_snapshot="TAG", status=RewardClaim.Status.COMPLETED)
                )
                .filter(tag_needs_review=True)
                .count()
            )
        today = timezone.localdate(snapshot_at)
        zone = timezone.get_current_timezone()
        today_start = timezone.make_aware(datetime.combine(today, time.min), zone)
        today_subsidy = None
        if "wallet:view" in permissions and getattr(settings, "VIP_SAFE_BOX_SUBSIDY_ENABLED", False):
            subsidy_rows = list(
                Transaction.objects.filter(
                    Q(order__isnull=True) | Q(order__direct_payment__isnull=True),
                    wallet__user__username=settings.PLATFORM_SYSTEM_USERNAME,
                    tx_type=Transaction.TxType.SUBSIDY_EXPENSE,
                    status=Transaction.Status.SUCCESS,
                    created_at__gte=today_start,
                    created_at__lte=snapshot_at,
                )
                .order_by()
                .values("coin_units_per_coin")
                .annotate(
                    paid=Sum("amount", filter=Q(amount__lt=0)),
                    recovered=Sum("amount", filter=Q(amount__gt=0)),
                )
            )
            units = (
                max(subsidy_units, *(row["coin_units_per_coin"] for row in subsidy_rows))
                if subsidy_rows
                else subsidy_units
            )
            today_subsidy = {
                "coin_units_per_coin": units,
                **{
                    field: sum(
                        convert_coin_units(row[field] or 0, row["coin_units_per_coin"], units) for row in subsidy_rows
                    )
                    for field in ("paid", "recovered")
                },
            }
        today_refunds = OrderRefund.objects.filter(
            order__direct_payment__isnull=True,
            created_at__gte=today_start,
            created_at__lte=snapshot_at,
            amount__gt=0,
        ).aggregate(amount=Sum("amount"), operations=Count("id"), orders=Count("order_id", distinct=True))
        today_orders = orders.filter(created_at__date=today)
        today_counts = today_orders.aggregate(total=Count("id"), gifts=Count("id", filter=Q(is_gift_snapshot=True)))

        status_rows = orders.values("status").annotate(count=Count("id"))
        status_map = {row["status"]: row["count"] for row in status_rows}
        first_day = today - timedelta(days=6)
        start = timezone.make_aware(datetime.combine(first_day, time.min), zone)
        end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), zone)
        daily = (
            orders.filter(created_at__gte=start, created_at__lt=end)
            .annotate(
                day=TruncDate("created_at", tzinfo=zone),
            )
            .values("day")
            .annotate(count=Count("id"))
        )
        daily_counts = {row["day"]: row["count"] for row in daily}
        # Cohort net value follows the order's creation day, with refunds
        # reflected in the current snapshot rather than the refund day.
        daily_net = (
            with_net_amount(
                orders.filter(
                    created_at__gte=start,
                    created_at__lt=end,
                    payment_status__in=Order.PAID_STATES,
                )
            )
            .annotate(day=TruncDate("created_at", tzinfo=zone))
            .values("day")
            .annotate(
                amount=Sum("_net_paid_amount"),
            )
        )
        daily_net_amounts = {
            row["day"]: convert_coin_units(row["amount"] or 0, LEGACY_COIN_UNITS, order_units) for row in daily_net
        }
        paid_amount = convert_coin_units(paid["amount"] or 0, LEGACY_COIN_UNITS, order_units)

        return Response(
            {
                "code": 0,
                "data": {
                    "user_total": ClubAccount.objects.count(),
                    "customer_total": ClubAccount.objects.filter(
                        account_type=ClubAccount.AccountType.BOSS,
                    ).count(),
                    "provider_total": ClubAccount.objects.filter(
                        account_type=ClubAccount.AccountType.PROVIDER,
                    ).count(),
                    "order_total": orders.count(),
                    "today_order_total": today_counts["total"],
                    "today_service_order_total": today_counts["total"] - today_counts["gifts"],
                    "today_gift_order_total": today_counts["gifts"],
                    "today_refund_amount": convert_coin_units(
                        today_refunds["amount"] or 0, LEGACY_COIN_UNITS, order_units
                    ),
                    "today_refund_operations": today_refunds["operations"],
                    "today_refund_orders": today_refunds["orders"],
                    "today_subsidy_paid": -(today_subsidy["paid"] or 0) if today_subsidy is not None else None,
                    "today_subsidy_recovered": (today_subsidy["recovered"] or 0) if today_subsidy is not None else None,
                    "today_subsidy_coin_units_per_coin": today_subsidy["coin_units_per_coin"]
                    if today_subsidy
                    else None,
                    "snapshot_at": snapshot_at.isoformat(),
                    "timezone": str(zone),
                    "pending_paid_total": pending_paid["total"],
                    "pending_paid_overdue": pending_paid["overdue"],
                    "pending_paid_routes": {"staff": pending_paid["staff"], "public": pending_paid["public"]},
                    "pending_unpaid_total": orders.filter(
                        status=Order.Status.PENDING, payment_status=Order.PaymentStatus.UNPAID
                    ).count(),
                    "pending_report_total": operational_reports.filter(status=ProviderReport.Status.PENDING).count()
                    if "report:view" in permissions
                    else None,
                    "pending_subsidy_total": pending_subsidies["total"] if pending_subsidies is not None else None,
                    "pending_subsidy_amount": pending_subsidies["amount"] if pending_subsidies is not None else None,
                    "pending_subsidy_coin_units_per_coin": subsidy_units,
                    "pending_report_order_blocked_total": operational_reports.filter(
                        pending_report_order_block_q(operational_reports)
                    ).count()
                    if "report:view" in permissions
                    else None,
                    "unreplied_evaluation_total": Evaluation.objects.filter(
                        reply_content="", voided_at__isnull=True, order__direct_payment__isnull=True
                    ).count()
                    if "evaluation:view" in permissions
                    else None,
                    "pending_withdraw_total": pending_withdrawals["total"] if pending_withdrawals is not None else None,
                    "pending_withdraw_unclaimed": pending_withdrawals["unclaimed"]
                    if pending_withdrawals is not None
                    else None,
                    "pending_withdraw_mine": pending_withdrawals["mine"] if pending_withdrawals is not None else None,
                    "pending_claim_total": pending_claims["pending"] if pending_claims is not None else None,
                    "fulfilling_claim_total": pending_claims["fulfilling"] if pending_claims is not None else None,
                    "pending_tag_review_total": pending_tag_reviews,
                    "ready_tag_review_total": ready_tag_reviews,
                    "open_aftersale_order_total": orders.filter(
                        Exists(AfterSale.objects.filter(order_id=OuterRef("pk"), status="OPEN"))
                    ).count()
                    if "order:view" in permissions
                    else None,
                    "legacy_team_inflight_total": orders.filter(
                        escort_mode=Order.EscortMode.DOUBLE,
                        requires_boss_selection=False,
                        status__in=[Order.Status.GRABBED, Order.Status.IN_SERVICE],
                    ).count()
                    if "order:view" in permissions
                    else None,
                    "pending_reservation_total": Reservation.objects.filter(status=Reservation.Status.PENDING).count()
                    if "order:view" in permissions
                    else None,
                    "confirmed_reservation_total": Reservation.objects.filter(
                        status=Reservation.Status.CONFIRMED
                    ).count()
                    if "order:view" in permissions
                    else None,
                    "unread_chat_session_total": ChatSession.objects.filter(unread_support__gt=0).count()
                    if "chat:view" in permissions
                    else None,
                    "daily_new_orders": [
                        {
                            "date": (first_day + timedelta(days=i)).isoformat(),
                            "count": daily_counts.get(first_day + timedelta(days=i), 0),
                            "net_amount": daily_net_amounts.get(first_day + timedelta(days=i), 0),
                        }
                        for i in range(7)
                    ],
                    "order_coin_units_per_coin": order_units,
                    "order_amount_total": paid_amount,
                    "gift_order_net_amount": convert_coin_units(
                        paid["gift_amount"] or 0, LEGACY_COIN_UNITS, order_units
                    ),
                    "paid_amount_total": paid_amount,
                    "paid_order_total": paid["count"],
                    "order_status": status_map,
                    "recent_orders": (
                        AdminOrderWithIdentitySerializer if "order:view" in permissions else AdminOrderSerializer
                    )(
                        orders.select_related(
                            "customer",
                            "customer_account",
                            "provider__escort_profile",
                            "provider_account__escort_profile",
                            "source_order",
                        )
                        .prefetch_related(
                            "providers__provider_account__escort_profile", "providers__provider__escort_profile"
                        )
                        .order_by("-created_at")[:10],
                        many=True,
                        context={"_order_amount_units": order_units},
                    ).data,
                },
            }
        )


class PlayerDashboardView(APIView):
    """陪玩维度经营聚合看板。

    - KPI/排行榜：按「已支付」订单口径(payment_status=PAID)，支持日期区间筛选。
    - 二次 KPI（押金/罚款/奖励/钱包/冻结/已结算工资）：取全量当前快照，不受日期筛选影响。
    - 男陪/女陪：按陪玩档案 gender(MALE/FEMALE)拆分，UNKNOWN 计入总额但不进男女拆分。
    """

    permission_classes = [IsConsoleUser]

    def get(self, request):
        if "player_dashboard:view" not in get_user_permissions(request.account):
            return error_from_status(403, "无操作权限")

        snapshot_at = timezone.now()
        order_qs = Order.objects.filter(payment_status__in=Order.PAID_STATES, direct_payment__isnull=True)
        date_range = DashboardRangeSerializer(data=request.query_params)
        date_range.is_valid(raise_exception=True)
        start_date = date_range.validated_data.get("start_date")
        end_date = date_range.validated_data.get("end_date")
        if start_date:
            order_qs = order_qs.filter(created_at__date__gte=start_date)
        if end_date:
            order_qs = order_qs.filter(created_at__date__lte=end_date)

        kpi, rank, income_review, income_units = player_order_metrics(order_qs)
        return Response(
            {
                "code": 0,
                "data": {
                    "snapshot_at": snapshot_at.isoformat(),
                    "timezone": str(timezone.get_current_timezone()),
                    "kpi": kpi,
                    "secondary": self._build_secondary(),
                    "rank": rank,
                    "income_review": income_review,
                    "income_coin_units_per_coin": income_units,
                },
            }
        )

    @staticmethod
    def _build_secondary():

        escort_agg = EscortProfile.objects.aggregate(
            total_deposit=Sum("deposit_paid"),
            total_penalty=Sum("total_penalty"),
            total_reward=Sum("total_reward"),
            deposit_tail=Sum("deposit_paid_tail_hundredths"),
            penalty_tail=Sum("total_penalty_tail_hundredths"),
            reward_tail=Sum("total_reward_tail_hundredths"),
        )
        wallets = list(
            Wallet.objects.filter(
                Q(account__account_type=ClubAccount.AccountType.PROVIDER)
                | Q(account__isnull=True, user__role=User.Role.PROVIDER),
            )
            .order_by()
            .values("coin_units_per_coin")
            .annotate(balance=Sum("balance"), frozen=Sum("frozen_amount"))
        )
        withdrawals = list(
            WithdrawRequest.objects.filter(
                Q(workflow_version=1, status=WithdrawRequest.Status.APPROVED)
                | Q(
                    workflow_version=2,
                    status__in=(
                        WithdrawRequest.Status.PLATFORM_APPROVED,
                        WithdrawRequest.Status.PAYMENT_UNKNOWN,
                        WithdrawRequest.Status.PAID,
                    ),
                ),
            )
            .order_by()
            .values("coin_units_per_coin")
            .annotate(amount=Sum("amount"))
        )
        fields = ("deposit", "penalty", "reward")
        precise = any(escort_agg[f"{key}_tail"] for key in fields) or any(
            row["coin_units_per_coin"] == COIN_HUNDREDTHS for row in wallets + withdrawals
        )
        units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
        totals = {
            f"total_{key}": convert_coin_units(escort_agg[f"total_{key}"] or 0, LEGACY_COIN_UNITS, units)
            + (escort_agg[f"{key}_tail"] or 0)
            for key in fields
        }
        balance = sum(convert_coin_units(row["balance"], row["coin_units_per_coin"], units) for row in wallets)
        frozen = sum(convert_coin_units(row["frozen"], row["coin_units_per_coin"], units) for row in wallets)
        settled = sum(convert_coin_units(row["amount"], row["coin_units_per_coin"], units) for row in withdrawals)
        return {
            **totals,
            **({"coin_units_per_coin": units} if precise else {}),
            "total_wallet": balance + frozen,
            "frozen_amount": frozen,
            "settled_salary": settled,
        }
