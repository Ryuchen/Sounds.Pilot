"""Store service fee reconciliation by original charge and actual refund period."""
from calendar import monthrange
from contextlib import nullcontext
from datetime import datetime, time, timedelta

from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from console.permissions import HasConsolePerm, IsConsoleUser
from stores.context import current_database, current_store
from stores.db import connection
from wallet.book_snapshot import read_wallet_book
from wallet.models import RefundDepositDeficit, SettlementClockEvidence, Transaction

from .models import (Order, OrderAddonPayment, OrderAddonRefund, OrderAddonSettlement, OrderRefund,
                     PlatformServiceFeeAccrual, PlatformServiceFeeReversal)
from .order_funds import OrderFunds
from .platform_service_fee import COIN_HUNDREDTHS, _addon_fee_scope, _team_addon_fee_scope, whole_coins
from .platform_service_fee_cancellation import CANCELLATION_MARKER
from .platform_service_fee_evidence import accrued_amount
from .platform_service_fee_refunds import _verified_history
from .precise_settlement_models import OrderPreciseSettlementShare
from .settlement import SettlementError


def _charge_for_order(funds, fees, start, end):
    from .precise_addon import team_addons_supported

    order = funds.order
    addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent', 'buyer_transaction__wallet'))
    if any(fee.card_payment_id for fee in fees):
        payments = funds.charge_ids
        if payments or addons or len(fees) != 1 or not start <= fees[0].settled_at < end:
            return None
        return accrued_amount(fees[0])
    plan = getattr(order, 'precise_settlement', None)
    if addons and plan and team_addons_supported(order, plan):
        period_fees = [fee for fee in fees if start <= fee.settled_at < end]
        if not _team_addon_fee_scope(order, plan, period_fees, start=start, end=end):
            return None
        from .fund_ledger import wallet_transactions

        # 只读按期核对：截止前流水与分类账仍双向见证，仅排除确属截止后的后续主单收入。
        wallet_transactions(order, exclude_income_after=end)
        amounts = [accrued_amount(fee, team_period_end=end, funds=funds) for fee in period_fees]
        return sum(amounts) if all(amount is not None for amount in amounts) else None
    payments = funds.charge_ids
    expected = payments | {addon.buyer_transaction_id for addon in addons}
    if (len(payments) != 1 or expected != {fee.payment_id for fee in fees}
            or any(not start <= fee.settled_at < end for fee in fees)
            or (addons and not _addon_fee_scope(order, addons, fees,
                                                mixed_refund_cutoff=end - timedelta(microseconds=1)))):
        return None
    amounts = [accrued_amount(fee, funds=funds) for fee in fees]
    return sum(amounts) if all(amount is not None for amount in amounts) else None


def _settled_service_orders():
    return Order.objects.filter(
        settled_at__isnull=False, amount__gt=0, is_gift_snapshot=False, direct_payment__isnull=True,
    )


def _late_return_events(service, start, end):
    cash = Transaction.objects.filter(order__in=service, tx_type=Transaction.TxType.REFUND,
        status=Transaction.Status.SUCCESS, amount__gt=0, created_at__gte=start, created_at__lt=end,
        created_at__gt=F('order__settled_at'))
    main = OrderRefund.objects.filter(order__in=service).filter(
        Q(created_at__gte=start, created_at__lt=end, created_at__gt=F('order__settled_at'))
        | Q(customer_transaction__created_at__gte=start, customer_transaction__created_at__lt=end,
            customer_transaction__created_at__gt=F('order__settled_at'))
    ).exclude(customer_transaction__order_id=F('order_id'), customer_transaction__status=Transaction.Status.SUCCESS,
              customer_transaction__tx_type=Transaction.TxType.REFUND, customer_transaction__amount__gt=0,
              customer_transaction__created_at__gt=F('order__settled_at'), created_at__gt=F('order__settled_at'))
    addon = OrderAddonRefund.objects.filter(order__in=service, buyer_transaction__created_at__gte=start,
        buyer_transaction__created_at__lt=end, buyer_transaction__created_at__gt=F('order__settled_at'))
    addon_review = OrderAddonRefund.objects.filter(order__in=service).filter(
        Q(created_at__gte=start, created_at__lt=end, created_at__gt=F('order__settled_at'))
        | Q(buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end,
            buyer_transaction__created_at__gt=F('order__settled_at'))
    ).exclude(buyer_transaction__order_id__isnull=True, buyer_transaction__status=Transaction.Status.SUCCESS,
              buyer_transaction__tx_type=Transaction.TxType.REFUND, buyer_transaction__amount__gt=0,
              buyer_transaction__created_at__gt=F('order__settled_at'), created_at__gt=F('order__settled_at'))
    return (list(cash.order_by('pk').values_list('order_id', 'pk', 'created_at', 'amount', 'coin_units_per_coin')),
            list(main.order_by('pk').values_list('order_id', 'pk', 'created_at', 'customer_transaction_id')),
            list(addon.order_by('pk').values_list('order_id', 'pk', 'buyer_transaction_id',
                'buyer_transaction__created_at', 'buyer_transaction__amount', 'buyer_transaction__coin_units_per_coin')),
            list(addon_review.order_by('pk').values_list('order_id', 'pk', 'created_at', 'buyer_transaction_id')))


def _period_candidates(complete_months, start, end):
    from .precise_addon import is_precise_team_payment, unlinked_mixed_refund_orders

    snapshot = (read_wallet_book() if connection.vendor == 'mysql' and not connection.in_atomic_block
                and connection.get_autocommit() else nullcontext())
    with snapshot:
        settled = _settled_service_orders()
        charges = list(settled.filter(settled_at__gte=start, settled_at__lt=end).order_by('pk')
                       .values_list('pk', 'settled_at'))
        recorded = list(PlatformServiceFeeAccrual.objects.filter(settled_at__gte=start, settled_at__lt=end)
                        .order_by('pk').values_list('order_id', 'pk', 'settled_at', 'fee_coin_hundredths'))
        team_addons = list(OrderAddonSettlement.objects.filter(precise_settlement__order__required_provider_count=2).filter(
            Q(settled_at__gte=start, settled_at__lt=end)
            | Q(income_transaction__created_at__gte=start, income_transaction__created_at__lt=end)
            | Q(shop_income_transaction__created_at__gte=start, shop_income_transaction__created_at__lt=end)
        ).order_by('pk').values_list('precise_settlement__order_id', 'pk', 'settled_at'))
        seat_payment = OrderAddonPayment.objects.filter(intent__order_id=OuterRef('settlement__order_id'),
                                                       intent__provider_id=OuterRef('provider_account_id'))
        seat_clock = SettlementClockEvidence.objects.filter(order_id=OuterRef('settlement__order_id'), subject_id=OuterRef('pk'),
            subject_type='PRECISE_SHARE', operation='PERSON', observed_at__gte=start, observed_at__lt=end)
        team_seats = list(OrderPreciseSettlementShare.objects.filter(settlement__order__required_provider_count=2)
            .filter(Exists(seat_payment)).filter(Q(Exists(seat_clock)) | Q(posted_at__gte=start, posted_at__lt=end)
                | Q(assignment__settled_at__gte=start, assignment__settled_at__lt=end)
                | Q(income_transaction__created_at__gte=start, income_transaction__created_at__lt=end))
            .order_by('pk').values_list('settlement__order_id', 'pk', 'posted_at'))
        cancellations = list(OrderRefund.objects.filter(benefit_effects__has_key=CANCELLATION_MARKER).filter(
            Q(customer_transaction__created_at__gte=start, customer_transaction__created_at__lt=end)
            | Q(customer_transaction__isnull=True, order__store_card_payment__isnull=True,
                created_at__gte=start, created_at__lt=end)
            | Q(order__store_card_payment__isnull=False, order__refunded_at__gte=start, order__refunded_at__lt=end)
        ).order_by('pk').values_list('order_id', 'pk', 'customer_transaction_id', 'customer_transaction__created_at',
                                    'customer_transaction__amount', 'customer_transaction__coin_units_per_coin', 'amount'))
        late = _late_return_events(settled, start, end)
        unlinked_ids = unlinked_mixed_refund_orders(start, end)
        posted_addon = OrderAddonSettlement.objects.filter(precise_settlement__order_id=OuterRef('pk'))
        unlinked = list(Order.objects.filter(pk__in=unlinked_ids).filter(
            Q(pk__in=settled.values('pk')) | (Q(required_provider_count=2) & Exists(posted_addon))
        ).order_by('pk').values_list('pk', flat=True))
        wallet_refunds = OrderAddonRefund.objects.filter(payment__intent__order__required_provider_count=2,
            provider_transaction__created_at__gte=start, provider_transaction__created_at__lt=end).select_related(
                'payment__intent__order__precise_settlement').order_by('pk')
        team_wallet_debits = [(row.payment.intent.order_id, row.pk, row.provider_transaction_id, row.order_id) for row in wallet_refunds
                              if is_precise_team_payment(row.payment)]
        deposit_refunds = RefundDepositDeficit.objects.filter(
            addon_refund__payment__intent__order__required_provider_count=2,
            source_store_transaction__created_at__gte=start, source_store_transaction__created_at__lt=end,
        ).select_related('addon_refund__payment__intent__order__precise_settlement').order_by('pk')
        team_deposit_debits = [(row.addon_refund.payment.intent.order_id, row.pk, row.source_store_transaction_id,
                               row.addon_refund.order_id) for row in deposit_refunds
                              if is_precise_team_payment(row.addon_refund.payment)]
        adjustments = list(PlatformServiceFeeReversal.objects.filter(
            Q(refund_month__in=complete_months) | Q(refunded_at__gte=start, refunded_at__lt=end)
        ).order_by('pk').values_list('accrual__order_id', 'pk', 'refund_month', 'refunded_at',
                                    'reversed_fee_coin_hundredths'))
    charge_orders = {row[0] for group in (charges, recorded, cancellations, team_addons, team_seats) for row in group}
    refund_review_orders = {row[0] for events in (late[1], late[3], team_wallet_debits, team_deposit_debits)
                            for row in events} | set(unlinked)
    # A reversal booked in this period must not disappear behind the history cutoff.
    zone = timezone.get_default_timezone()
    refund_review_orders.update(
        order_id for order_id, _, refund_month, refunded_at, _ in adjustments
        if refund_month in complete_months and (refunded_at is None
            or timezone.localdate(refunded_at, zone).replace(day=1) != refund_month)
    )
    returned_orders = {row[0] for events in (*late, adjustments) for row in events} | refund_review_orders
    return charge_orders, returned_orders, refund_review_orders, (charges, recorded, cancellations, team_addons,
        team_seats, late, adjustments, unlinked, team_wallet_debits, team_deposit_debits)


def _reversed_in_period(funds, fees, start, end):
    order = funds.order
    expected_ids = {tx.pk for tx in funds.refund_credits if order.settled_at and tx.created_at > order.settled_at
                    and start <= tx.created_at < end}
    addon_credits = order.addon_refunds.filter(
        buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end,
        buyer_transaction__created_at__gt=order.settled_at)
    expected_ids.update(addon_credits.values_list('buyer_transaction_id', flat=True))
    amounts = []
    verified_ids = set()
    for fee in fees:
        if fee.card_payment_id:
            return None
        if not fee.addon_settlement_id and fee.payment.order_id is None:
            continue  # There is no settled add-on charge to adjust.
        if accrued_amount(fee, funds=funds) is None:
            return None
        facts, complete = _verified_history(fee, cutoff=end, funds=funds)
        if not complete:
            return None
        for event in facts.values():
            if start <= event['refunded_at'] < end:
                amounts.append(event['reversed_fee_coin_hundredths'])
                verified_ids.add(event['refund_transaction_id'])
    return sum(amounts) if amounts and verified_ids == expected_ids else None


def _fee_totals(start, end, complete_months):
    charge_orders, returned_orders, refund_review_orders, inventory = _period_candidates(complete_months, start, end)

    fees = PlatformServiceFeeAccrual.objects.select_related('payment').order_by('pk')
    orders = Order.objects.filter(pk__in=charge_orders | returned_orders).prefetch_related(
        Prefetch('platform_service_fees', queryset=fees))
    accrued = reversed_amount = 0
    pending_charges, pending_returns = [], list(refund_review_orders)
    for order in orders:
        funds = OrderFunds(order)
        entries = list(order.platform_service_fees.all())
        if order.pk in charge_orders:
            try:
                amount = _charge_for_order(funds, entries, start, end)
            except (SettlementError, ValidationError, ValueError):
                amount = None
            if amount is None:
                pending_charges.append(order.pk)
            else:
                accrued += amount
        if order.pk in returned_orders and order.pk not in refund_review_orders:
            try:
                amount = _reversed_in_period(funds, entries, start, end)
            except (SettlementError, ValidationError, ValueError):
                amount = None
            if amount is None:
                pending_returns.append(order.pk)
            else:
                reversed_amount += amount
    current_charges, current_returns, _, current_inventory = _period_candidates(complete_months, start, end)
    changed = inventory != current_inventory
    if changed:
        pending_charges = sorted(charge_orders | current_charges)
        pending_returns = sorted(returned_orders | current_returns)
    net = accrued - reversed_amount if not changed and not pending_charges and not pending_returns else None
    return {
        'status': 'VERIFIED' if net is not None else 'REVIEW',
        'coin_units_per_coin': COIN_HUNDREDTHS,
        'accrued_coin_hundredths': accrued if not changed and not pending_charges else None,
        'reversed_coin_hundredths': reversed_amount if not changed and not pending_returns else None,
        'accrued_coins': whole_coins(accrued) if not changed and not pending_charges else None,
        'reversed_coins': whole_coins(reversed_amount) if not changed and not pending_returns else None,
        'verified_accrued_coin_hundredths': accrued if not changed else None,
        'verified_reversed_coin_hundredths': reversed_amount if not changed else None,
        'net_coin_hundredths': net, 'net_coins': whole_coins(net),
        'pending_accrual_order_ids': sorted(pending_charges), 'pending_refund_order_ids': sorted(pending_returns),
        'snapshot_changed': changed,
    }


def fee_period(month):
    from console.payroll_calculation import month_bounds

    with timezone.override(timezone.get_default_timezone()):
        start, end = month_bounds(month)
    return {'month': month.strftime('%Y-%m'), **_fee_totals(start, end, (month,))}


def fee_date_range(first, last):
    zone = timezone.get_default_timezone()
    start = timezone.make_aware(datetime.combine(first, time.min), zone)
    end = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min), zone)
    complete_months = []
    month = first.replace(day=1)
    while month <= last:
        month_last = month.replace(day=monthrange(month.year, month.month)[1])
        if first <= month and month_last <= last:
            complete_months.append(month)
        if month_last >= last:
            break
        month = month_last + timedelta(days=1)
    return _fee_totals(start, end, complete_months)


class PlatformServiceFeePeriodView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = ('order:view', 'order:platform_fee_view')

    def get(self, request):
        from console.payroll_calculation import parse_month

        if not current_store() or request.account._state.db != current_database():
            raise PermissionDenied('无法核验本店平台服务费查看权限')
        month = parse_month(request.query_params.get('month'))
        return Response({'code': 0, 'data': fee_period(month)}, headers={'Cache-Control': 'no-store'})
