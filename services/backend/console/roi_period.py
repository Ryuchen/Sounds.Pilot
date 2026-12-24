"""Actual customer payment and refund events for operating periods."""
from collections import Counter, defaultdict
from datetime import timedelta
from fractions import Fraction

from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from orders.compensation import collected, promotion_sources
from orders.models import (
    Order, OrderAddonPayment, OrderAddonRefund, OrderPointsRedemption, OrderPointsRefund, OrderRefund, OrderStatusLog,
)
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


CARD_PRINCIPAL_ORDER = Q(funding_confirmation__source='CARD_PRINCIPAL') | Q(store_card_payment__isnull=False)


def points_refund_event_time(proof):
    """Use the returned coin credit, or the points ledger for a points-only refund."""
    if proof.coin_units:
        if not proof.coin_transaction_id:
            raise ValueError('积分退款缺少店币入账')
        return proof.coin_transaction.created_at
    if proof.points_hundredths:
        if not proof.points_ledger_id:
            raise ValueError('积分退款缺少积分流水')
        return proof.points_ledger.created_at
    raise ValueError('积分退款没有真实返还资产')


def ordinary_refund_event_time(refund):
    """Time of the verified customer credit; zero agreements have no credit."""
    if not refund.amount:
        return refund.created_at
    from .payroll_refund_performance import verify_refund_wallet_event
    return verify_refund_wallet_event(refund).created_at


def gift_refund_event_time(refund):
    if not refund.amount:
        return refund.created_at
    tx = refund.customer_transaction
    from orders.gift_wallet_evidence import gift_uses_exact_refund_evidence
    if refund.order.is_gift_snapshot and gift_uses_exact_refund_evidence(refund.order):
        from orders.precise_gift_refunds import posted_gift_refund
        if posted_gift_refund(refund.order, refund) is None:
            raise ValueError('礼物退款钱包入账凭证待核对')
        return tx.created_at
    if (not tx or tx.order_id != refund.order_id or tx.wallet.account_id != refund.order.customer_account_id
            or tx.wallet.user_id != refund.order.customer_id or tx.tx_type != 'REFUND'
            or tx.status != 'SUCCESS' or tx.amount != refund.amount or tx.reversal_of_id or tx.reversals.exists()
            or tx.operator_id != refund.operator_id or tx.operator_account_id != refund.operator_account_id
            or tx.balance_after != tx.balance_before + tx.amount):
        raise ValueError('礼物退款钱包入账凭证待核对')
    return tx.created_at


def _valid_assignments(order, assignments):
    from rest_framework.exceptions import ValidationError
    from orders.settlement import compute_provider_income, ordinary_income_matches
    from orders.referral import terms
    try:
        frozen = terms(order)
        if frozen and frozen['points']:
            valid = (sum(row.settlement_base for row in assignments) == order.amount
                     and sum(row.provider_income for row in assignments) == order.provider_income)
        else:
            valid = ordinary_income_matches(order, assignments)
    except ValidationError:
        return False
    return (bool(assignments) and valid
            and all(row.provider_account_id and row.commission_type in ('PERCENT', 'FIXED')
                    and row.provider_income == compute_provider_income(row.settlement_base, row.commission_type,
                                                                        row.commission_rate, row.commission_fixed)
                    for row in assignments))


def _verified_addon_costs(addons, start, end, *, provider_units=LEGACY_COIN_UNITS, verified_as_of=False):
    from rest_framework.exceptions import ValidationError
    from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
    from orders.addon_payment import verify_receipt
    from orders.precise_addon import original_principal_split
    from orders.precise_addon_store_funding import verify as verify_own_funding

    result = {'provider': 0, 'gift_compensation': 0}
    try:
        for addon in addons:
            if not verified_as_of:
                verify_receipt(addon, mixed_refund_cutoff=end - timedelta(microseconds=1))
            precise = original_principal_split(addon)
            funding = verify_own_funding(addon)
            allocations = list(addon.allocations.select_related('lot').order_by('pk'))
            promo = promotion_sources(allocations, addon.buyer_transaction.wallet_id)
            returned = {row.pk: 0 for row in allocations}
            paid_at = addon.buyer_transaction.created_at
            if addon.paid_at > paid_at:
                return None
            if start <= paid_at < end:
                result['provider'] += (funding['income'] if funding else precise['provider_income'] if precise else
                                       convert_coin_units(addon.provider_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS))
                result['gift_compensation'] += addon.business_amount(sum(row.amount for row in allocations if row.pk in promo))
            refunds = addon.refund_records.select_related('proposal', 'buyer_transaction').order_by('created_at', 'pk')
            if verified_as_of:
                refunds = refunds.filter(buyer_transaction__created_at__lt=end)
            for refund in refunds:
                if refund.created_at < paid_at:
                    return None
                tx = refund.buyer_transaction
                if (refund.proposal.payment_id != addon.pk or refund.proposal.amount != refund.amount
                        or tx.order_id is not None or tx.wallet_id != addon.buyer_transaction.wallet_id
                        or tx.tx_type != 'REFUND' or tx.status != 'SUCCESS' or not refund.matches_buyer_credit_amount()
                        or tx.operator_id != refund.legacy_operator_id or tx.operator_account_id != refund.operator_id
                        or tx.created_at < paid_at or tx.reversal_of_id or tx.reversals.exists()
                        or tx.balance_after != tx.balance_before + tx.amount):
                    return None
                refund_at = tx.created_at
                expected = plan_refund([RefundablePart(row.pk, row.kind, row.amount, returned[row.pk])
                                        for row in allocations], addon.funding_amount(refund.amount),
                                       units=addon.coin_units_per_coin)
                expected_plan = [{'allocation_id': row.pk, 'kind': row.kind, 'amount_raw': expected[row.pk],
                                  **({'coin_units_per_coin': addon.coin_units_per_coin}
                                     if addon.coin_units_per_coin != LEGACY_COIN_UNITS else {})}
                                 for row in allocations if expected[row.pk]]
                if refund.proposal.source_plan != expected_plan:
                    return None
                for key, amount in expected.items():
                    returned[key] += amount
                if start <= refund_at < end:
                    pending = refund.proposal.precise_pending_plan
                    burden = (refund.addon_pending_deduction + refund.main_pending_deduction
                              + refund.wallet_deduction + refund.deposit_deduction)
                    result['provider'] -= (pending['amount'] if pending and (precise or funding) else
                                           convert_coin_units(burden, LEGACY_COIN_UNITS, COIN_HUNDREDTHS))
                    result['gift_compensation'] -= addon.business_amount(sum(
                        item['amount_raw'] for item in expected_plan if item['allocation_id'] in promo))
            if not verified_as_of and any(row.refunded_amount != returned[row.pk] for row in allocations):
                return None
    except (ValidationError, FundingPlanError):
        return None
    result['provider'] = result['provider'] * provider_units // COIN_HUNDREDTHS
    return result


def _unlinked_native_addon_refund_orders(start, end, linked_ids):
    from orders.points_service_payment import uses_native_payment
    from wallet.models import RefundDepositDeficit

    prefix, credit_suffix, debit_suffix = '订单 ', ' 加购退款', ' 加购退款承担'
    related = OrderAddonRefund.objects.filter(provider_transaction__created_at__gte=start,
        provider_transaction__created_at__lt=end).values_list('provider_transaction_id', flat=True)
    remarks = Transaction.objects.filter(Q(remark__endswith=credit_suffix) | Q(remark__endswith=debit_suffix),
        order__isnull=True, tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
        created_at__gte=start, created_at__lt=end, remark__startswith=prefix).exclude(
        pk__in=linked_ids).exclude(pk__in=related).values_list('remark', flat=True)
    numbers = {remark.removeprefix(prefix).removesuffix(debit_suffix).removesuffix(credit_suffix) for remark in remarks}
    deposit_ids = RefundDepositDeficit.objects.filter(addon_refund__isnull=False,
        source_store_transaction__created_at__gte=start, source_store_transaction__created_at__lt=end
        ).values_list('source_store_transaction_id', flat=True)
    deposit_orders = Transaction.objects.filter(order__isnull=False, tx_type=Transaction.TxType.DEPOSIT_INCOME,
        status=Transaction.Status.SUCCESS, created_at__gte=start, created_at__lt=end, remark__startswith='加购退款 ',
        remark__endswith=' 直接扣陪玩押金').exclude(pk__in=deposit_ids).values_list('order_id', flat=True)
    return {order.pk for order in Order.objects.filter(Q(order_no__in=numbers) | Q(pk__in=deposit_orders),
                                                      direct_payment__isnull=True)
            if uses_native_payment(order)}


def _card_revenue(start, end):
    from rest_framework.exceptions import ValidationError
    from wallet.store_card_payment import verified_original_card_payment
    from .payroll_refund_performance import card_buyer_checkout_log
    from orders.store_card_evidence import verified_card_refund_posting

    debit_in_period = Q(store_card_payment__created_at__gte=start, store_card_payment__created_at__lt=end)
    posting_in_period = Q(refunded_at__gte=start, refunded_at__lt=end)
    refund_in_period = Exists(OrderRefund.objects.filter(order_id=OuterRef('pk')).filter(
        Q(created_at__gte=start, created_at__lt=end)
        | Q(negotiation_execution__created_at__gte=start, negotiation_execution__created_at__lt=end)
        | Q(negotiation_execution__termination_processed_at__gte=start,
            negotiation_execution__termination_processed_at__lt=end)))
    approval_in_period = Exists(OrderStatusLog.objects.filter(order_id=OuterRef('pk'),
        action=OrderStatusLog.Action.REFUND, created_at__gte=start, created_at__lt=end))
    checkout_in_period = Exists(card_buyer_checkout_log().filter(created_at__gte=start, created_at__lt=end))
    missing_debit = Q(store_card_payment__isnull=True, payment_status__in=Order.PAYMENT_HISTORY_STATES) & (
        Q(created_at__gte=start, created_at__lt=end) | Q(checkout_in_period))
    orders = Order.objects.filter(direct_payment__isnull=True, is_gift_snapshot=False).filter(
        CARD_PRINCIPAL_ORDER
    ).annotate(refund_observed=refund_in_period | approval_in_period).filter(
        debit_in_period | posting_in_period | Q(refund_observed=True) | missing_debit
    )

    paid, returned, invalid = {}, {}, set()
    for order in orders:
        try:
            payment = verified_original_card_payment(order)
            if start <= payment.created_at < end:
                paid[order.pk] = convert_coin_units(payment.debited_hundredths, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)

            # Keep review anchored to the refund and execution even when the posting time is damaged.
            refunded = order.payment_status in ('PARTIALLY_REFUNDED', 'REFUNDED')
            posted_before_end = order.refunded_at < end if order.refunded_at else refunded
            if not (order.refund_observed or posted_before_end):
                continue
            refund = order.refund_records.get()
            if refund.amount <= 0:
                raise ValueError('原卡退款缺少实退金额')
            posted_at, receipt = verified_card_refund_posting(refund)
            if start <= posted_at < end:
                returned[order.pk] = convert_coin_units(receipt.returned_hundredths,
                                                       COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
        except (ValidationError, ValueError, ObjectDoesNotExist, MultipleObjectsReturned):
            invalid.add(order.pk)
    return paid, returned, invalid


def period_revenue(start, end):
    """Sum verified store-coin movements at their own event times.

    Original order amounts, points returned, and provider debits are not
    customer coin income. Add-ons have independent payment/refund receipts.
    """
    payment_kind = Q(tx_type='PAY', order__is_gift_snapshot=False) | Q(tx_type='GIFT', order__is_gift_snapshot=True)
    payments = list(Transaction.objects.filter(payment_kind, order__isnull=False, order__direct_payment__isnull=True,
        status='SUCCESS', reversal_of__isnull=True, amount__lt=0, created_at__gte=start, created_at__lt=end)
        .select_related('order', 'wallet'))
    from .payroll_refund_performance import refund_event_queryset
    from orders.main_order_waiver import WAIVER_REFUND_QUERY, is_waiver_refund, read_waiver_credit, verify_posted_waiver
    from orders.points_main_order_waiver import POINTS_PROOF, partial_waiver_proof
    from orders.points_native_transfer_refund import applies as native_points_transfer, refund_evidence_query
    points_only = Q(amount=0) & refund_evidence_query()
    # The original record anchors the integrity check even if the points
    # ledger was removed or given an impossible timestamp outside this period.
    receipt_time_check = points_only | WAIVER_REFUND_QUERY
    card_payments, card_returns, card_review = _card_revenue(start, end)
    card_ids = set(card_payments) | set(card_returns) | card_review
    refund_candidates = list(refund_event_queryset(
        OrderRefund.objects.filter(order__direct_payment__isnull=True).exclude(order_id__in=card_ids),
        points_only=points_only).filter(
            Q(payroll_refund_time__gte=start, payroll_refund_time__lt=end)
            | (receipt_time_check & Q(created_at__gte=start, created_at__lt=end))).select_related('order'))
    refunds = [row for row in refund_candidates if start <= row.payroll_refund_time < end]
    refund_transactions = list(Transaction.objects.filter(order__isnull=False, order__direct_payment__isnull=True,
        wallet__account_id=F('order__customer_account_id'), tx_type='REFUND', status='SUCCESS', amount__gt=0,
        created_at__gte=start, created_at__lt=end).values_list('order_id', flat=True))
    from orders.addon_payment import addon_payment_period, unlinked_addon_debit_orders
    from orders.precise_addon import mixed_refund_movements
    from orders.precise_addon_store_funding import PAYMENT_SCOPE, PRINCIPAL_SOURCES

    funded_orders = OrderAddonPayment.objects.filter(PAYMENT_SCOPE).values('intent__order_id')
    addons = list(OrderAddonPayment.objects.filter(intent__order__direct_payment__isnull=True).filter(
        Q(buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end)
        | (Q(intent__order_id__in=funded_orders) & addon_payment_period(start=start, end=end))
    ).select_related('intent__order', 'buyer_transaction__wallet'))
    addon_refunds = list(OrderAddonRefund.objects.filter(order__direct_payment__isnull=True).filter(
        Q(buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end)
        | (Q(order_id__in=funded_orders) & mixed_refund_movements(start=start, end=end))
    ).select_related('payment__intent', 'payment__buyer_transaction__wallet', 'buyer_transaction__wallet'))
    unlinked_addons = _unlinked_native_addon_refund_orders(start, end, {row.buyer_transaction_id for row in addon_refunds})
    from orders.precise_addon import unlinked_mixed_refund_orders
    unlinked_addons.update(unlinked_mixed_refund_orders(start, end))
    unlinked_addons.update(unlinked_addon_debit_orders(start, end))
    points_refunds = list(OrderPointsRefund.objects.filter(refund__order__direct_payment__isnull=True,
        points_ledger__created_at__gte=start, points_ledger__created_at__lt=end)
        .select_related('redemption__order', 'refund', 'points_ledger'))
    from engagement.models import PointLedger
    from orders.models import OrderOriginalShareTransfer
    from orders.points_service_payment import NATIVE_WALLET_MARKER
    transfer_orders = OrderOriginalShareTransfer.objects.values('previous_segment__attribution__order_id')
    unlinked_points = set(PointLedger.objects.filter(order_id__in=transfer_orders,
        order__direct_payment__isnull=True, order__funding_terms__has_key=NATIVE_WALLET_MARKER,
        kind='ORDER_POINTS_RETURN', service_points_refund__isnull=True,
        created_at__gte=start, created_at__lt=end).order_by().values_list('order_id', flat=True))
    ids = ({row.order_id for row in payments} | {row.order_id for row in refund_candidates}
           | set(refund_transactions) | {row.intent.order_id for row in addons}
           | {row.order_id for row in addon_refunds} | unlinked_addons | unlinked_points
           | {row.refund.order_id for row in points_refunds})
    original = defaultdict(list)
    for row in Transaction.objects.filter(payment_kind, order_id__in=ids, status='SUCCESS',
                                          reversal_of__isnull=True, amount__lt=0).select_related('order', 'wallet'):
        original[row.order_id].append(row)
    expected, expected_period = defaultdict(Counter), defaultdict(Counter)
    invalid = unlinked_addons | unlinked_points
    invalid_waivers = set()
    from orders.legacy_funding_refunds import requires_proof, verify_posted as verify_mixed_return
    from orders.refunds import RefundError
    from orders.subsidy_prestart_cancel import verify_native_cancellation
    from orders.subsidy_wallet import requires_native_subsidy
    zero_cancellation_ids = set()
    for row in refunds:
        if row.amount or row.order.amount or not getattr(row.order, 'platform_subsidy', None):
            continue
        if requires_native_subsidy(row.order):
            try:
                verify_native_cancellation(row)
            except RefundError:
                invalid.add(row.order_id)
            else:
                zero_cancellation_ids.add(row.pk)
    originals_with_refund = OrderRefund.objects.filter(Q(amount__gt=0) | receipt_time_check, order_id__in=ids).select_related(
        'order', 'customer_transaction__wallet', 'hourly_completion')
    from orders.early_completion_returns import is_completion_refund, verify_refund
    from orders.legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verified_wallet_credit
    from orders.precise_discount import verify_prestart_return
    from orders.precise_negotiation import (
        requires_discount_refund_proof, requires_fixed_refund_proof, requires_selected_principal_refund_proof,
        requires_vip_renewal_refund_proof, verified_precise_refund_credit,
    )
    from engagement.default_funding_refunds import requires_staff_prestart_proof, verify_staff_prestart_refund
    from rest_framework.exceptions import ValidationError
    from orders.points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
    from orders.settlement import SettlementError
    from stores.db import transaction
    historical_refunds = list(refund_event_queryset(originals_with_refund, points_only=points_only).filter(
        Q(payroll_refund_time__lt=end) | (receipt_time_check & Q(created_at__lt=end))))
    cutover_points_ids = points_cutover_refund_ids(historical_refunds)
    bad_cutover_points = set(unlinked_points)
    verified_points_refunds = set()
    for row in historical_refunds:
        if not row.order.in_service_at:
            try:
                verify_prestart_return(row.order, row)
            except SettlementError:
                invalid.add(row.order_id)
        if is_waiver_refund(row):
            if partial_waiver_proof(row):
                try:
                    verify_posted_waiver(row)
                    verified_points_refunds.add(row.points_refund.pk)
                except (ValidationError, ValueError, ObjectDoesNotExist, MultipleObjectsReturned):
                    invalid.add(row.order_id)
                    invalid_waivers.add(row.order_id)
            elif read_waiver_credit(row) is None:
                invalid.add(row.order_id)
                invalid_waivers.add(row.order_id)
        elif row.pk in cutover_points_ids:
            try:
                with transaction.atomic():
                    returned = verify_refund_history_locked(row.pk)
                    verified_points_refunds.add(returned.pk)
            except ValidationError:
                invalid.add(row.order_id)
                bad_cutover_points.add(row.order_id)
        elif is_completion_refund(row):
            try:
                verify_refund(row.order, row)
            except SettlementError:
                invalid.add(row.order_id)
        elif requires_discount_refund_proof(row):
            try:
                verified_precise_refund_credit(row, basis_key='ordinary_discount')
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_selected_principal_refund_proof(row):
            try:
                verified_precise_refund_credit(row, basis_key='selected_principal')
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_fixed_refund_proof(row):
            try:
                verified_precise_refund_credit(row, basis_key='fixed_commission')
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_vip_renewal_refund_proof(row):
            try:
                verified_precise_refund_credit(row, basis_key='vip_renewal')
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_staff_prestart_proof(row):
            try:
                verify_staff_prestart_refund(row)
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_cutover_proof(row):
            try:
                verified_wallet_credit(row)
            except ValidationError:
                invalid.add(row.order_id)
        elif requires_proof(row):
            try:
                verify_mixed_return(row)
            except RefundError:
                invalid.add(row.order_id)
        if row.amount:
            expected[row.order_id][(row.amount, row.operator_id, row.operator_account_id)] += 1
            if row.payroll_refund_time >= start:
                expected_period[row.order_id][(row.amount, row.operator_id, row.operator_account_id)] += 1
    actual, actual_period = defaultdict(Counter), defaultdict(Counter)
    for row in Transaction.objects.filter(order_id__in=ids, tx_type='REFUND', status='SUCCESS', amount__gt=0,
                                          created_at__lt=end).select_related('wallet', 'order'):
        if (row.wallet.account_id == row.order.customer_account_id and row.wallet.user_id == row.order.customer_id
                and not row.reversal_of_id
                and row.balance_after == row.balance_before + row.amount and not row.reversals.exists()):
            try:
                amount = convert_coin_units(row.amount, row.coin_units_per_coin, LEGACY_COIN_UNITS)
            except ValueError:
                invalid.add(row.order_id)
                continue
            actual[row.order_id][(amount, row.operator_id, row.operator_account_id)] += 1
            if row.created_at >= start:
                actual_period[row.order_id][(amount, row.operator_id, row.operator_account_id)] += 1
    orders = Order.objects.filter(pk__in=ids).in_bulk()
    from engagement.selected_funding_precision import needs_precise_source_proof, verify_sources as verify_selected_sources
    from orders.points_service_payment import uses_native_payment
    from orders.segment_native_wallet import requires_transfer_proof, verify as verify_native_transfer
    for order_id in ids:
        rows = original[order_id]
        order = orders[order_id]
        payment_invalid = (len(rows) != (1 if order.amount else 0))
        if rows and not payment_invalid:
            tx = rows[0]
            payment_invalid = (tx.wallet.account_id != order.customer_account_id
                or tx.wallet.user_id != order.customer_id
                or tx.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, tx.coin_units_per_coin)
                or tx.balance_after != tx.balance_before + tx.amount
                or tx.reversal_of_id or tx.reversals.exists())
        if (payment_invalid or expected[order_id] != actual[order_id]
                or expected_period[order_id] != actual_period[order_id]):
            invalid.add(order_id)
        elif rows and not expected[order_id] and uses_native_payment(order):
            from orders.financial_lock import lock_existing_order_money
            from orders.points_service_refund import _plan as verify_points_payment
            try:
                with transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order_id)
                    lock_existing_order_money()
                    receipt, _, _ = verify_points_payment(locked, None, None, history_only=True)
                    if receipt.payment_id != rows[0].pk:
                        invalid.add(order_id)
            except (ValidationError, SettlementError):
                invalid.add(order_id)
                if native_points_transfer(order):
                    bad_cutover_points.add(order_id)
        elif rows and not expected[order_id] and needs_precise_source_proof(order, rows[0]):
            try:
                if requires_transfer_proof(order):
                    if verify_native_transfer(order) is None:
                        invalid.add(order_id)
                else:
                    verify_selected_sources(order, rows[0])
            except (ValidationError, SettlementError):
                invalid.add(order_id)
        elif order.is_gift_snapshot:
            from orders.gift_wallet_evidence import gift_uses_exact_refund_evidence, precise_gift_history
            if gift_uses_exact_refund_evidence(order) and precise_gift_history(order) is None:
                invalid.add(order_id)
    # A refund period may not include the original add-on payment. Verify
    # that original receipt as well before recognizing its refund as revenue.
    from rest_framework.exceptions import ValidationError
    from orders.addon_payment import requires_mixed_precise_receipt, verify_original_payment, verify_receipt
    from orders.addon_refund import _execution_receipt
    from orders.points_native_addon_refund import credited_amount
    from orders.precise_addon import is_precise_team_payment
    from orders.precise_addon_funding_release import verify_reporting_history
    from orders.precise_settlement import _ordinary_service
    related_addons = {row.pk: row for row in addons}
    related_addons.update({row.payment_id: row.payment for row in addon_refunds})
    grouped_orders = set(funded_orders.filter(intent__order_id__in=ids).values_list('intent__order_id', flat=True))
    observed_at = timezone.now()
    if ids - invalid - grouped_orders and end < observed_at:
        later_unlinked = unlinked_addon_debit_orders(end, observed_at, coin_units_per_coin=COIN_HUNDREDTHS)
        for order_id in (later_unlinked & ids) - invalid - grouped_orders:
            order = orders[order_id]
            if (order.required_provider_count == 1 and _ordinary_service(order) and not uses_native_payment(order)
                    and (not order.settled_at or order.settled_at >= end)
                    and original[order_id] and original[order_id][0].coin_units_per_coin == COIN_HUNDREDTHS):
                grouped_orders.add(order_id)
    for order_id in grouped_orders - invalid:
        try:
            verify_reporting_history(orders[order_id], before=end)
        except ValidationError:
            invalid.add(order_id)
    for row in related_addons.values():
        tx = row.buyer_transaction
        native_addon = uses_native_payment(row.intent.order)
        if row.intent.order_id not in grouped_orders and (native_addon or requires_mixed_precise_receipt(row)
                or isinstance(row.benefit_terms, dict) and PRINCIPAL_SOURCES in row.benefit_terms):
            try:
                verify_original_payment(row)
                if native_addon:
                    credited_amount(row)
            except ValidationError:
                invalid.add(row.intent.order_id)
                continue
        if (row.paid_at > tx.created_at or tx.order_id is not None or tx.wallet.account_id != row.intent.buyer_id or tx.tx_type != 'PAY'
                or tx.status != 'SUCCESS' or not row.matches_buyer_debit_amount()
                or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id or tx.reversals.exists()):
            invalid.add(row.intent.order_id)
    checked_team_payments = set()
    for row in addon_refunds:
        tx = row.buyer_transaction
        if (row.payment.intent.order_id != row.order_id or row.payment.buyer_transaction.created_at > row.created_at or tx.order_id is not None
                or tx.wallet_id != row.payment.buyer_transaction.wallet_id or tx.tx_type != 'REFUND'
                or tx.status != 'SUCCESS' or not row.matches_buyer_credit_amount()
                or not (start <= tx.created_at < end)
                or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id or tx.reversals.exists()):
            invalid.add(row.order_id)
            continue
        if row.order_id in grouped_orders or row.payment_id in checked_team_payments:
            continue
        if is_precise_team_payment(row.payment):
            try:
                verify_receipt(row.payment, refund_as_of=end)
            except ValidationError:
                invalid.add(row.order_id)
            checked_team_payments.add(row.payment_id)
        elif (requires_mixed_precise_receipt(row.payment)
              and not _execution_receipt(row.proposal, row, mixed_refund_cutoff=end - timedelta(microseconds=1))):
            invalid.add(row.order_id)
    points_orders = set(OrderPointsRedemption.objects.filter(order_id__in=ids).values_list('order_id', flat=True))
    refund_points = list(OrderPointsRefund.objects.filter(refund_id__in=[row.pk for row in refunds]))
    recorded_points_refunds = {row.refund_id for row in refund_points}
    invalid_points = {row.order_id for row in refunds
                      if row.order_id in points_orders and row.pk not in recorded_points_refunds} | bad_cutover_points
    invalid_points.update(row.refund.order_id for row in refund_points if row.points_hundredths and not row.points_ledger_id)
    points_value = 0
    for row in points_refunds:
        order, ledger = row.redemption.order, row.points_ledger
        effects = row.refund.benefit_effects
        waiver_partial = bool(partial_waiver_proof(row.refund)) or (
            not row.is_final and isinstance(effects, dict) and POINTS_PROOF in effects)
        native = native_points_transfer(order)
        if (row.refund.order_id != order.pk or row.refund.amount != row.coin_units
                or row.equivalent_units < row.coin_units
                or ((native or waiver_partial) and row.pk not in verified_points_refunds)
                or (row.points_hundredths and (not ledger or ledger.order_id != order.pk
                    or ledger.account_id != order.customer_account_id or ledger.kind != 'ORDER_POINTS_RETURN'
                    or not (start <= ledger.created_at < end)
                    or ledger.event_key != f'order:{order.pk}:points-return:{row.refund_id}'
                    or ledger.amount != row.points_hundredths or ledger.operator_id != row.refund.operator_account_id))):
            invalid_points.add(order.pk)
        elif native or waiver_partial:
            # Value only the actual points. Coin rounding can leave part of
            # the requested equivalent amount unreturned.
            points_value += Fraction(row.points_hundredths * row.redemption.group_coin_units,
                                     row.redemption.group_points_hundredths)
        else:
            points_value += row.equivalent_units - row.coin_units
    paid = sum(row.order.amount for row in payments) + sum(row.intent.amount for row in addons) + sum(card_payments.values())
    refunded = sum(row.amount for row in refunds) + sum(row.amount for row in addon_refunds) + sum(card_returns.values())
    invalid.update(card_review)
    return {'paid_units': None if invalid else paid, 'refunded_units': None if invalid else refunded,
            'net_units': None if invalid else paid - refunded, 'order_ids': ids | card_ids,
            'payment_order_ids': {row.order_id for row in payments} | card_payments.keys(),
            'refund_order_ids': ({row.order_id for row in refunds if row.pk not in zero_cancellation_ids}
                                 | card_returns.keys() | {row.refund.order_id for row in points_refunds}),
            'addon_order_ids': {row.intent.order_id for row in addons} | {row.order_id for row in addon_refunds}
                | unlinked_addons,
            'invalid_order_ids': sorted(invalid),
            'invalid_waiver_order_ids': invalid_waivers,
            'refunded_points_hundredths': None if invalid_points else sum(row.points_hundredths for row in points_refunds),
            'refunded_points_value_units': None if invalid_points else int(points_value),
            'invalid_points_order_ids': sorted(invalid_points)}


def unverified_points_waiver_arrivals(start, end):
    """Find suspect waiver credits even when payment and refund are outside this period."""
    from django.db import connections
    from django.db.models import CharField
    from django.db.models.fields.json import KT
    from django.db.models.functions import Cast, Collate
    from rest_framework.exceptions import ValidationError
    from orders.main_order_waiver import AUDIT_RESOURCE, SOURCE, verify_posted_waiver
    from orders.points_main_order_waiver import PARTIAL_EQUIVALENT, POINTS_PROOF
    from .models import AdminAuditLog

    movements = Transaction.objects.filter(order_id=OuterRef('order_id'), created_at__gte=start, created_at__lt=end,
        tx_type__in=(Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME))
    object_id_cast = Cast(OuterRef('order_id'), CharField())
    if connections[AdminAuditLog.objects.all().db].vendor == 'mysql':
        # MySQL 连接默认排序规则与列不一致会报 1267，显式按 utf8mb4_bin 比较。
        object_id_cast = Collate(object_id_cast, 'utf8mb4_bin')
    approval = AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE,
        object_id=object_id_cast, operator_account_id=OuterRef('operator_account_id'),
        operator_id=OuterRef('operator_id'), request_body__has_key=PARTIAL_EQUIVALENT,
    ).alias(approved_request=KT('request_body__request_id')).filter(approved_request=OuterRef('client_request_id'))
    # Look up the original source or approval independently of the refund's proof key.
    linked_partial_waiver = Q(
        points_refund__is_final=False,
        order__points_settlement__redemption_id=F('points_refund__redemption_id'),
    ) & (
        Q(points_refund__points_ledger__isnull=False) | Q(points_refund__coin_transaction__isnull=False)
    ) & (Q(benefit_effects__source=SOURCE) | Q(Exists(approval)))
    candidates = OrderRefund.objects.filter(
        Q(**{f'benefit_effects__{POINTS_PROOF}__has_key': PARTIAL_EQUIVALENT})
        | Q(benefit_effects__has_key=POINTS_PROOF, points_refund__is_final=False)
        | linked_partial_waiver,
        order__direct_payment__isnull=True,
    ).filter(
        Q(Exists(movements))
        | Q(order__settled_at__gte=start, order__settled_at__lt=end)
        | Q(order__points_settlement__finalized_at__gte=start, order__points_settlement__finalized_at__lt=end)
        | Q(order__points_settlement__store_transaction__created_at__gte=start,
            order__points_settlement__store_transaction__created_at__lt=end)
        | Q(order__points_settlement__persons__income_transaction__created_at__gte=start,
            order__points_settlement__persons__income_transaction__created_at__lt=end),
    ).select_related('order').distinct()
    invalid = set()
    for refund in candidates:
        try:
            verify_posted_waiver(refund)
        except (ValidationError, ValueError, ObjectDoesNotExist, MultipleObjectsReturned):
            invalid.add(refund.order_id)
    return invalid


def main_order_waiver_cost(refunds, start, end):
    """Keep the original payable share and recognize the verified burden on refund."""
    from rest_framework.exceptions import ValidationError
    from orders.main_order_waiver import PARTIAL_PROOF, read_waiver_credit, verify_posted_waiver, waiver_evidence
    from orders.points_main_order_waiver import partial_waiver_proof

    refund = refunds[0]
    proof = waiver_evidence(refund)
    points_partial = bool(partial_waiver_proof(refund))
    if points_partial:
        try:
            verify_posted_waiver(refund)
        except (ValidationError, ValueError, ObjectDoesNotExist, MultipleObjectsReturned):
            return None
    elif read_waiver_credit(refund) is None:
        return None
    paid_at = Transaction.objects.values_list('created_at', flat=True).filter(pk=proof['payment_id']).first()
    if paid_at is None:
        return None
    original_income = (proof['pending_before'] if points_partial or PARTIAL_PROOF in refund.benefit_effects
                       else proof['pending_deduction'])
    provider_cost = original_income if start <= paid_at < end else 0
    for row in refunds:
        refund_at = row.created_at if points_partial else row.customer_transaction.created_at
        if start <= refund_at < end:
            terms = waiver_evidence(row)
            provider_cost -= terms['pending_deduction'] + terms['wallet_deduction'] + terms['deposit_deduction']
    return {'provider': provider_cost, 'referral': 0, 'gift_compensation': 0,
            'coin_units_per_coin': proof['coin_units_per_coin']}


def precise_staff_team_refund_cost(payment, receipts, start, end):
    """Project verified mixed-payment liabilities in the period they changed."""
    basis = receipts[0][0].proposal.precise_basis
    selected = basis['selected_principal']
    paid_in_period = start <= payment.created_at < end
    provider = sum(seat['income'] for seat in basis['team']['seats']) if paid_in_period else 0
    promo = selected['gift_hundredths'] + selected['compensation_hundredths'] if paid_in_period else 0
    principal_remaining = selected['principal_hundredths']
    for execution, burden in receipts:
        refund = execution.customer_transaction
        returned_promo = max(0, refund.amount - principal_remaining)
        principal_remaining = max(0, principal_remaining - refund.amount)
        if start <= refund.created_at < end:
            provider -= burden
            promo -= returned_promo
    return {'provider': provider, 'referral': 0, 'coin_units_per_coin': COIN_HUNDREDTHS,
            'gift_compensation': convert_coin_units(promo, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)}


def ordinary_negotiation_cost(order, start, end):
    """Return period costs for a provable single ordinary negotiated refund.

    Payment establishes the original liabilities; the refund changes them at
    its own time. Already paid referral income is never clawed back.
    Other refund and handoff paths remain with their existing review handling.
    """
    from rest_framework.exceptions import ValidationError
    from django.core.exceptions import ValidationError as DjangoValidationError
    from stores.db import transaction
    from engagement.models import OrderFundingAllocation
    from orders.models import (NegotiationExecution, OrderAddonHandover, OrderOriginalShareTransfer,
                               OrderPlatformSubsidy, OrderPrestartHandoff)
    from orders.negotiation_execution import verify_execution
    from orders.referral_evidence import ReferralEvidenceError, paid_referral_credits
    from orders.refund_math import RefundCalculationError, wallet_source_refund
    from orders.early_completion_returns import has_posted_return

    if has_posted_return(order):
        return _precise_service_payment_cost(order.pk, start, end)

    addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                  .select_related('intent', 'buyer_transaction__wallet'))
    if (order.is_gift_snapshot or not order.amount or OrderPointsRedemption.objects.filter(order=order).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or NegotiationExecution.objects.filter(zero_order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderAddonHandover.objects.filter(payment__in=addons, status='ACCEPTED').exists()):
        return None
    refunds = list(order.refund_records.order_by('created_at', 'pk'))
    if len(refunds) != 1 or not refunds[0].amount:
        return None
    refund = refunds[0]
    execution = (NegotiationExecution.objects.filter(refund=refund)
                 .select_related('proposal__case__order', 'refund', 'customer_transaction').first())
    if execution and execution.proposal.precise_basis is not None:
        from orders.financial_lock import lock_order_money
        from orders.negotiation_termination import verify_termination_evidence
        from orders.precise_negotiation import terms_unit
        from orders.precise_team_negotiation import staff_team_basis
        try:
            with transaction.atomic():
                from django.conf import settings
                if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                    from .payroll_event_barrier import lock_payment_refund_events
                    lock_payment_refund_events()
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_order_money()
                execution = NegotiationExecution.objects.select_for_update().get(pk=execution.pk)
                shares = verify_execution(execution)
                verify_termination_evidence(execution)
                payment = order.precise_settlement.payment
                basis = execution.proposal.precise_basis
                if staff_team_basis(basis):
                    return precise_staff_team_refund_cost(payment,
                        [(execution, sum(share.burden for share in shares))], start, end)
                refund_at = ordinary_refund_event_time(execution.refund)
                units = terms_unit(basis)
                if team := basis.get('team'):
                    original_income = sum(seat['income'] for seat in team['seats'])
                else:
                    original_income = (order.precise_settlement.shares.get().provider_income
                                       if units == COIN_HUNDREDTHS else order.provider_income)
                paid_in_period = start <= payment.created_at < end
                refunded_in_period = start <= refund_at < end
                selected = basis.get('selected_principal')
                gift_compensation = 0
                if selected and selected['version'] in (2, 3, 4):
                    sources = list(order.funding_allocations.select_related('lot'))
                    promo = promotion_sources(sources, payment.wallet_id)
                    if paid_in_period:
                        gift_compensation = convert_coin_units(sum(r.amount for r in sources if r.pk in promo),
                                                               COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                    if selected['version'] in (3, 4) and refunded_in_period:
                        gift_compensation -= convert_coin_units(sum(r.refunded_amount for r in sources if r.pk in promo),
                                                                COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                return {'provider': (original_income if paid_in_period else 0)
                                    - (sum(share.burden for share in shares) if refunded_in_period else 0),
                        'referral': 0, 'gift_compensation': gift_compensation,
                        **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {})}
        except (ValidationError, DjangoValidationError):
            return None
    payments = list(order.transactions.filter(tx_type='PAY', status='SUCCESS', amount__lt=0))
    assignments = list(order.providers.all())
    sources = list(OrderFundingAllocation.objects.filter(order=order).select_related('lot'))
    if (not execution or len(payments) != 1 or not _valid_assignments(order, assignments) or not sources
            or payments[0].created_at > refund.created_at
            or any(addon.buyer_transaction.created_at < payments[0].created_at for addon in addons)
            or sum(row.amount for row in sources) != order.amount):
        return None
    payment = payments[0]
    if (payment.amount != -order.amount or payment.wallet.account_id != order.customer_account_id
            or payment.wallet.user_id != order.customer_id or payment.reversal_of_id
            or payment.reversals.exists() or payment.balance_after != payment.balance_before + payment.amount):
        return None
    try:
        with transaction.atomic():
            from django.conf import settings
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from console.payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            order = Order.objects.select_for_update().get(pk=order.pk)
            from orders.financial_lock import lock_order_money
            lock_order_money()
            refunds = list(order.refund_records.order_by('created_at', 'pk'))
            if len(refunds) != 1 or refunds[0].pk != refund.pk:
                return None
            refund = refunds[0]
            execution = (NegotiationExecution.objects.filter(refund=refund)
                         .select_related('proposal__case__order', 'refund', 'customer_transaction').first())
            if not execution:
                return None
            sources = list(OrderFundingAllocation.objects.filter(order=order).select_related('lot'))
            if not sources or sum(row.amount for row in sources) != order.amount:
                return None
            shares = verify_execution(execution)
            addon_costs = _verified_addon_costs(addons, start, end)
            if addon_costs is None:
                return None
            amounts = {kind: sum(row.amount for row in sources if row.kind == kind)
                       for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
            returned = wallet_source_refund(coin_units=refund.amount,
                paid_prepaid_units=amounts['PREPAID'], paid_gift_units=amounts['GIFT'],
                paid_compensation_units=amounts['COMPENSATION'])
            promo = promotion_sources(sources, payments[0].wallet_id)
            expected_returned = {'PREPAID': returned.prepaid_units, 'GIFT': returned.gift_units,
                                 'COMPENSATION': returned.compensation_units}
            if any(sum(row.refunded_amount for row in sources if row.kind == kind) != value
                   for kind, value in expected_returned.items()):
                return None
            credits = paid_referral_credits(order, list(order.transactions.filter(
                status='SUCCESS', tx_type__in=['INCOME', 'GIFT'], amount__gt=0,
                reversal_of__isnull=True).select_related('wallet')))
            if any(tx.reversals.exists() or tx.balance_after != tx.balance_before + tx.amount for tx in credits):
                return None
            refund_at = ordinary_refund_event_time(refund)
            before = [tx for tx in credits if tx.created_at <= refund_at]
            after = [tx for tx in credits if tx.created_at > refund_at]
            from orders.referral import history as referral_history
            original_referral, net_referral = referral_history(order, sources, sum(row.provider_income for row in assignments),
                [(refund.amount, returned.prepaid_units, sum(row.burden for row in shares))])
            if (order.inviter_commission != original_referral or len(credits) > 1
                    or any(tx.created_at == refund_at for tx in credits)):
                return None
            if ((before and (after or sum(tx.amount for tx in before) != order.inviter_commission))
                    or (after and sum(tx.amount for tx in after) != net_referral)
                    or (order.settled_at and not credits and net_referral > 0)):
                return None
    except (ValidationError, DjangoValidationError, RefundCalculationError, ReferralEvidenceError):
        return None
    paid_in_period = start <= payments[0].created_at < end
    refund_in_period = start <= ordinary_refund_event_time(refund) < end
    return {
        'provider': (sum(row.provider_income for row in assignments) if paid_in_period else 0)
                    - (sum(row.burden for row in shares) if refund_in_period else 0)
                    + addon_costs['provider'],
        'referral': (order.inviter_commission if paid_in_period else 0)
                    - ((order.inviter_commission - net_referral) if refund_in_period and not before else 0),
        'gift_compensation': (sum(r.amount for r in sources if r.pk in promo) if paid_in_period else 0)
                    - (sum(r.refunded_amount for r in sources if r.pk in promo) if refund_in_period else 0)
                    + addon_costs['gift_compensation'],
    }


def points_negotiation_cost(order, start, end):
    """Recognize a verified points-service negotiation at payment and refund."""
    from rest_framework.exceptions import ValidationError
    from django.core.exceptions import ValidationError as DjangoValidationError
    from stores.db import transaction
    from orders.models import (NegotiationExecution, OrderAddonHandover, OrderOriginalShareTransfer, OrderPrestartHandoff,
                               PointsNegotiationPosting)
    from orders.points_negotiation_execution import verify_posting_locked
    from orders.referral_evidence import ReferralEvidenceError, paid_referral_credits

    from orders.points_native_transfer_refund import applies as native_transfer_refund
    if native_transfer_refund(order):
        return _precise_service_payment_cost(order.pk, start, end)

    addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                  .select_related('intent', 'buyer_transaction__wallet'))
    if (order.is_gift_snapshot or not order.amount
            or NegotiationExecution.objects.filter(zero_order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderAddonHandover.objects.filter(payment__in=addons, status='ACCEPTED').exists()):
        return None
    refunds = list(order.refund_records.order_by('created_at', 'pk'))
    if len(refunds) != 1:
        return None
    refund = refunds[0]
    posting = (PointsNegotiationPosting.objects.filter(points_refund__refund=refund)
               .select_related('points_refund__redemption__payment', 'proposal').first())
    if not posting:
        return None
    proof = posting.points_refund
    payment = proof.redemption.payment
    if payment.created_at > refund.created_at or any(addon.buyer_transaction.created_at < payment.created_at for addon in addons):
        return None
    try:
        with transaction.atomic():
            from contextlib import ExitStack
            from django.conf import settings
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from console.payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            order = Order.objects.select_for_update().get(pk=order.pk)
            from orders.financial_lock import lock_order_money
            lock_order_money()
            from orders.points_business_access import case_refund_scope
            if order.refund_records.count() != 1:
                return None
            with ExitStack() as stack:
                stack.enter_context(case_refund_scope(posting.proposal.case_id))
                verified = verify_posting_locked(posting)
            if not isinstance(verified.participants, list):
                return None
            addon_costs = _verified_addon_costs(addons, start, end)
            if addon_costs is None:
                return None
            sources = list(order.funding_allocations.all())
            if not sources or sum(row.amount for row in sources) != order.amount:
                return None
            promo = promotion_sources(sources, payment.wallet_id)
            original_income = sum(row['income_at_entry'] for row in verified.participants)
            burden = sum(verified.shares.values_list('burden', flat=True))
            credits = paid_referral_credits(order, list(order.transactions.filter(
                status='SUCCESS', tx_type__in=['INCOME', 'GIFT'], amount__gt=0,
                reversal_of__isnull=True).select_related('wallet')))
            if any(tx.reversals.exists() or tx.balance_after != tx.balance_before + tx.amount for tx in credits):
                return None
            refund_at = points_refund_event_time(proof)
            before = [tx for tx in credits if tx.created_at <= refund_at]
            after = [tx for tx in credits if tx.created_at > refund_at]
            from orders.referral import history as referral_history
            original_referral, net_referral = referral_history(order, sources, original_income,
                [(refund.amount, proof.prepaid_units, burden)])
            if (order.inviter_commission != original_referral or len(credits) > 1
                    or any(tx.created_at == refund_at for tx in credits)):
                return None
            if ((before and (after or sum(tx.amount for tx in before) != original_referral))
                    or (after and sum(tx.amount for tx in after) != net_referral)
                    or (order.settled_at and not credits and net_referral > 0)):
                return None
    except (ValidationError, DjangoValidationError, ReferralEvidenceError):
        return None
    paid_in_period = start <= payment.created_at < end
    refund_in_period = start <= points_refund_event_time(proof) < end
    original_gift = sum(row.amount for row in sources if row.pk in promo)
    return {
        'provider': ((original_income if paid_in_period else 0) - (burden if refund_in_period else 0)
                     + addon_costs['provider']),
        'referral': (original_referral if paid_in_period else 0)
                    - ((original_referral - net_referral) if refund_in_period and not before else 0),
        'gift_compensation': ((original_gift if paid_in_period else 0)
                    - (sum(r.refunded_amount for r in sources if r.pk in promo) if refund_in_period else 0)
                    + addon_costs['gift_compensation']),
    }


def _funded_addon_payment_cost(order, plan, start, end):
    from engagement.selected_funding_precision import verify_sources as verify_selected_sources
    from orders.precise_addon_funding_release import verify_reporting_history
    from orders.precise_discount_funding import recorded
    from orders.precise_settlement import _ordinary_service
    from orders.settlement import compute_provider_income

    discount_funded = recorded(order)
    if (not _ordinary_service(order, original_price_discount=discount_funded) or order.required_provider_count != 1
            or order.payment_status != order.PaymentStatus.PAID
            or (plan.discount_terms is not None) != discount_funded or plan.vip_discount_terms is not None or plan.finalized_handoff_id
            or order.transactions.filter(status='SUCCESS', created_at__lt=end).filter(
                Q(tx_type__in=('REFUND', 'INCOME', 'SHOP_INCOME')) | Q(reversal_of__isnull=False)).exists()):
        return None
    shares = list(plan.shares.select_related('assignment')[:2])
    if len(shares) != 1:
        return None
    share = shares[0]
    seat = share.assignment
    settled_base = order.original_amount if discount_funded else order.amount
    if (share.version or share.handoff_id or share.transfer_event_id or share.commission_type != 'PERCENT'
            or seat.order_id != order.pk or seat.released_at or order.providers.count() != 1
            or (seat.provider_id, seat.provider_account_id) != (order.provider_id, order.provider_account_id)
            or (seat.provider_id, seat.provider_account_id, seat.provider_business_cycle, seat.commission_type,
                seat.commission_rate) != (share.provider_id, share.provider_account_id, share.provider_business_cycle,
                                         share.commission_type, share.commission_rate)
            or seat.settlement_base != order.amount
            or share.settlement_base != convert_coin_units(settled_base, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or share.commission_fixed
            or (not discount_funded and (plan.paid_amount != share.settlement_base
                                        or plan.paid_amount != share.provider_income + plan.shop_income))
            or share.provider_income != compute_provider_income(share.settlement_base, commission_rate=share.commission_rate)):
        return None
    addons = verify_reporting_history(order, before=end, plan=plan)
    costs = _verified_addon_costs(addons, start, end, provider_units=COIN_HUNDREDTHS, verified_as_of=True)
    if costs is None:
        return None
    main = 0
    if start <= plan.payment.created_at < end:
        main = share.provider_income
        if discount_funded:
            sources = verify_selected_sources(order, plan.payment)
            costs['gift_compensation'] += convert_coin_units(sources['GIFT'] + sources['COMPENSATION'] - collected(
                order, sources['COMPENSATION'], units=COIN_HUNDREDTHS),
                                                           COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
    return {**costs, 'provider': main + costs['provider'], 'coin_units_per_coin': COIN_HUNDREDTHS, 'referral': 0}


def _precise_service_payment_cost(order_id, start, end):
    from django.conf import settings
    from rest_framework.exceptions import ValidationError
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from engagement.selected_funding_precision import uses_precise_funding, verify_sources as verify_selected_sources
    from orders.addon_payment import addon_payment_period, has_later_unlinked_precise_addon_debit
    from orders.financial_lock import lock_order_money
    from orders.points_funding_plan import PointsFundingPlanError, plan_verified_order
    from orders.points_native_addon import verified_purchases
    from orders.points_service_payment import uses_native_payment
    from orders.points_settlement import verified_order_settlement_display
    from orders.precise_addon import team_addons_supported
    from orders.precise_addon_store_funding import recorded_payments
    from orders.precise_round_completion import posted_return, verify_legacy_round_credits
    from orders.precise_settlement import verify_plan
    from orders.precise_settlement_models import OrderPreciseSettlement
    from orders.settlement import SettlementError, compute_provider_income
    from stores.db import transaction

    try:
        with transaction.atomic():
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from .payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            order = Order.objects.select_for_update().get(pk=order_id)
            lock_order_money()
            if uses_native_payment(order):
                from orders.segment_native_wallet import requires_transfer_proof
                if requires_transfer_proof(order):
                    from orders.points_native_transfer import provider_cost
                    return provider_cost(order, start, end)
                funding = plan_verified_order(order.pk, allow_finalized=True)
                if order.settled_at and verified_order_settlement_display(order) != 'SETTLED':
                    return None
                payment = order.points_redemption.payment
                main = funding.wallet_provider_income if start <= payment.created_at < end else 0
                buys = [row for row, _ in verified_purchases(order)]
                addons = _verified_addon_costs(buys, start, end, provider_units=COIN_HUNDREDTHS)
                if addons is None:
                    return None
                return {'provider': main + addons['provider'], 'coin_units_per_coin': COIN_HUNDREDTHS,
                        'referral': 0, 'gift_compensation': 0}
            plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
            if not plan:
                posted = posted_return(order)
                if posted is None:
                    return None
                original, state = posted
                if (original.plan_id is not None
                        or original.payment.coin_units_per_coin != LEGACY_COIN_UNITS
                        or original.payment.amount != -order.amount
                        or order.price_unit_snapshot != '局'
                        or OrderAddonPayment.objects.filter(intent__order=order).exists()):
                    return None
                if order.settled_at:
                    verify_legacy_round_credits(order)
                provider_income = order.provider_income
                main = provider_income if start <= original.payment.created_at < end else 0
                refund_created_at = order.refund_records.get().customer_transaction.created_at
                if start <= refund_created_at < end:
                    main -= provider_income - compute_provider_income(
                        -original.payment.amount - state['refund_amount'],
                        commission_rate=order.commission_rate)
                return {'provider': main, 'coin_units_per_coin': LEGACY_COIN_UNITS,
                        'referral': 0, 'gift_compensation': 0}
            team = team_addons_supported(order, plan)
            if (not team and (not order.settled_at or order.settled_at >= end)
                    and (recorded_payments(order).exists() or has_later_unlinked_precise_addon_debit(order, end))):
                return _funded_addon_payment_cost(order, plan, start, end)
            shares = verify_plan(order, plan, list(order.providers.order_by('pk')),
                                 mixed_refund_cutoff=end - timedelta(microseconds=1),
                                 team_period_end=end if team else None)
            returned = sum(share.settlement_base - share.current_settlement_base for share in shares.values())
            gift_compensation = 0
            if uses_precise_funding(order):
                original = verify_selected_sources(order, plan.payment)
                if start <= plan.payment.created_at < end:
                    gift_compensation = convert_coin_units(original['GIFT'] + original['COMPENSATION'] - collected(
                order, original['COMPENSATION'], units=COIN_HUNDREDTHS),
                                                          plan.coin_units_per_coin, LEGACY_COIN_UNITS)
            else:
                original = verify_default_principal_posting(order, plan.payment.wallet)
                sources = verified_sources(order, original)
                if any(row.kind != 'PREPAID' for row in sources) or sum(row.refunded_amount for row in sources) != returned:
                    return None
            addons = OrderAddonPayment.objects.filter(intent__order=order).select_related('intent', 'buyer_transaction__wallet')
            if team:
                addons = addons.filter(addon_payment_period(end=end))
            units = plan.coin_units_per_coin
            costs = _verified_addon_costs(addons, start, end, provider_units=units, verified_as_of=team)
            if costs is None:
                return None
            main = sum(row.provider_income for row in shares.values()) if start <= plan.payment.created_at < end else 0
            if returned and start <= order.refund_records.get().customer_transaction.created_at < end:
                main -= sum(share.provider_income - share.current_income for share in shares.values())
            return {'provider': main + costs['provider'],
                    'coin_units_per_coin': units, 'referral': 0,
                    'gift_compensation': gift_compensation + costs['gift_compensation']}
    except (SettlementError, ValidationError, PointsFundingPlanError, ValueError):
        return None


def service_payment_cost(order, start, end):
    """Cost a main payment and any add-on events with intact snapshots.

    Add-on refunds may consume earnings from this main order or other add-ons;
    their full verified provider burden is recognized once at refund time.
    """
    from rest_framework.exceptions import ValidationError
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.core.exceptions import ObjectDoesNotExist
    from stores.db import transaction
    from engagement.funding_wallet import validate_order_funding_sources
    from engagement.models import OrderFundingAllocation
    from orders.models import (NegotiationExecution, OrderAddonHandover, OrderOriginalShareTransfer,
                               OrderPlatformSubsidy, OrderPrestartHandoff)
    from orders.points_funding_plan import PointsFundingPlanError, plan_verified_order
    from orders.referral_evidence import ReferralEvidenceError, paid_referral_credits
    from orders.settlement import SettlementError
    from orders.points_service_payment import uses_native_payment
    from orders.segment_native_wallet import requires_transfer_proof

    if uses_native_payment(order) and requires_transfer_proof(order):
        return _precise_service_payment_cost(order.pk, start, end)

    addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                  .select_related('intent', 'buyer_transaction__wallet'))
    if (order.is_gift_snapshot or not order.amount or order.refund_records.exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or NegotiationExecution.objects.filter(zero_order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderAddonHandover.objects.filter(payment__in=addons, status='ACCEPTED').exists()):
        return None
    payments = list(order.transactions.filter(tx_type='PAY', status='SUCCESS', amount__lt=0).select_related('wallet'))
    if len(payments) == 1 and payments[0].coin_units_per_coin == COIN_HUNDREDTHS:
        return _precise_service_payment_cost(order.pk, start, end)
    if OrderPrestartHandoff.objects.filter(order=order).exists():
        return None
    assignments = list(order.providers.all())
    sources = list(OrderFundingAllocation.objects.filter(order=order).select_related('lot'))
    if (len(payments) != 1 or not _valid_assignments(order, assignments) or not sources
            or sum(row.amount for row in sources) != order.amount or any(row.refunded_amount for row in sources)):
        return None
    payment = payments[0]
    if (payment.amount != -order.amount or payment.wallet.account_id != order.customer_account_id
            or payment.wallet.user_id != order.customer_id or payment.reversal_of_id or payment.reversals.exists()
            or payment.balance_after != payment.balance_before + payment.amount
            or any(addon.buyer_transaction.created_at < payment.created_at for addon in addons)):
        return None
    partial_evidence = None
    try:
        with transaction.atomic():
            from django.conf import settings
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from console.payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            order = Order.objects.select_for_update().get(pk=order.pk)
            from orders.financial_lock import lock_order_money
            lock_order_money()
            sources = list(OrderFundingAllocation.objects.filter(order=order).select_related('lot'))
            if (order.refund_records.exists() or not sources or sum(row.amount for row in sources) != order.amount
                    or any(row.refunded_amount for row in sources)):
                return None
            addons = list(OrderAddonPayment.objects.filter(intent__order=order)
                          .select_related('intent', 'buyer_transaction__wallet'))
            validate_order_funding_sources(order, sources)
            points = OrderPointsRedemption.objects.filter(order=order).exists()
            plan = plan_verified_order(order.pk, allow_finalized=True) if points else None
            main_provider = plan.provider_income_units if plan else sum(row.provider_income for row in assignments)
            from orders.referral import original as original_commission
            main_referral = plan.inviter_income_units if plan else original_commission(order, income=main_provider)
            if order.inviter_commission != main_referral:
                return None
            credits = paid_referral_credits(order, list(order.transactions.filter(
                status='SUCCESS', tx_type__in=['INCOME', 'GIFT'], amount__gt=0,
                reversal_of__isnull=True).select_related('wallet')))
            if ((order.settled_at and main_referral > 0 and not credits)
                    or (credits and (sum(row.amount for row in credits) != main_referral
                        or any(row.reversals.exists() or row.balance_after != row.balance_before + row.amount
                               for row in credits)))):
                return None
            addon_costs = _verified_addon_costs(addons, start, end)
            if addon_costs is None:
                return None
            promo = promotion_sources(sources, payment.wallet_id)
            if not points and not order.settled_at and len(addons) >= 2:
                from orders.models import OrderPointsSettlement
                has_cross = any(refund.earning_deductions.exclude(payment_id=addon.pk).exists()
                                for addon in addons for refund in addon.refund_records.all())
                if has_cross and OrderPointsSettlement.objects.filter(order=order, persons__isnull=False).exists():
                    from .ordinary_addon_partial_roi import evidence
                    partial_evidence = evidence(order, addons, sources, start, end)
    except (ValidationError, DjangoValidationError, PointsFundingPlanError, ReferralEvidenceError,
            SettlementError, ObjectDoesNotExist, ValueError, KeyError, TypeError):
        return None
    paid_in_period = start <= payment.created_at < end
    result = {'provider': main_provider if paid_in_period else 0,
              'referral': main_referral if paid_in_period else 0,
              'gift_compensation': sum(row.amount for row in sources if row.pk in promo)
                                   if paid_in_period else 0}
    result['provider'] += addon_costs['provider']
    result['gift_compensation'] += addon_costs['gift_compensation']
    if partial_evidence is not None:
        result['partial_settlement'] = partial_evidence
    return result
