"""Conservative presentation facts; these do not move or release funds."""
from collections import defaultdict

from django.conf import settings
from django.db.models import BooleanField, Case, Count, Exists, F, OuterRef, Prefetch, Q, Sum, Value, When, prefetch_related_objects
from identifiers.serializers import EntityNumberListSerializer
from identifiers.services import prime_entity_numbers

from club_accounts.models import LegacyAccountMap
from orders.direct_payment_models import DirectPaymentIntent
from orders.models import (NegotiationExecution, OrderOrdinaryRefundAddonSettlementEvidence,
                           OrderPlatformSubsidyShare, OrderProvider, OrderRefund, OrderSegmentPersonSettlement,
                           OrderSegmentSettlementManifest, refund_summary_prefetch_queryset)
from .models import ProviderReport, Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

REVIEW = 'REVIEW'
WAITING = 'WAITING'
SETTLED = 'SETTLED'


def _legacy_round_income(order):
    """只读核验历史局单/小时单提前完成退差后的收益；不适用时返回 None。"""
    from orders.reservation_pricing import HOURLY_UNITS

    unit = getattr(order, 'price_unit_snapshot', None)
    if unit != '局' and unit not in HOURLY_UNITS:
        return None
    if order.payment_status not in ('PARTIALLY_REFUNDED', 'REFUNDED'):
        return None
    from orders import early_completion_returns, precise_round_completion
    from orders.settlement import SettlementError, compute_provider_income

    if not early_completion_returns.has_posted_return(order):
        return None
    hourly = unit in HOURLY_UNITS
    review = {'verified': False, 'provider_income': None, 'shop_income': None,
              'settled_at': None, 'coin_units_per_coin': LEGACY_COIN_UNITS}
    try:
        if hourly:
            from orders import early_completion_hours
            verified = early_completion_hours.posted_return(order)
        else:
            verified = precise_round_completion.posted_return(order)
    except SettlementError:
        return review
    if verified is None:
        return review
    original, state = verified
    if hourly:
        if original.mode != 'LEGACY' or original.payment.coin_units_per_coin != LEGACY_COIN_UNITS:
            return review
        net = state['retained_amount']
    else:
        if original.plan_id:
            return None
        if original.payment.coin_units_per_coin != LEGACY_COIN_UNITS:
            return review
        net = -original.payment.amount - state['refund_amount']
    settled_at = getattr(order, 'settled_at', None)
    if not settled_at and (original.assignment.settled_at or order.transactions.filter(
            tx_type__in=(Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME)).exists()):
        return review
    if settled_at:
        try:
            if hourly:
                from orders.early_completion_hours import verify_legacy_hourly_credits
                verify_legacy_hourly_credits(order)
            else:
                precise_round_completion.verify_legacy_round_credits(order)
        except SettlementError:
            return review
    provider_income = compute_provider_income(net, commission_rate=order.commission_rate)
    return {'verified': True, 'provider_income': provider_income,
            'shop_income': net - provider_income, 'coin_units_per_coin': LEGACY_COIN_UNITS,
            'settled_at': settled_at}


def legacy_customer_settlement_reason(order):
    """Explain why a completed historical order cannot mature automatically."""
    if (order and not order.is_gift_snapshot and order.status == 'COMPLETED'
            and order.payment_status in order.PAID_STATES and not order.settled_at
            and any(value is None for value in (order.service_clock_version, order.service_aftersale_hours,
                                                order.service_freeze_hours, order.service_deposit_percent))):
        return '订单结算时限快照不完整，请联系门店核对'
    if (order and order.status == 'COMPLETED' and order.payment_status == 'PAID'
            and not order.settled_at and not order.customer_account_id):
        return '历史订单缺少老板业务账号，请核对订单归属和付款记录后处理'
    return ''


def prepare_order_settlement_display(orders, *, points_prepared=False, order_list_only=False):
    """Batch only the non-sensitive evidence needed for display, in bounded chunks."""
    orders = list(orders)
    for start in range(0, len(orders), 200):
        chunk = orders[start:start + 200]
        if points_prepared:
            if any(not hasattr(order, '_display_points_evidence') for order in chunk):
                raise ValueError('积分展示凭证未完整准备')
        else:
            from orders.points_service_payment import prepare_points_display
            prepare_points_display(chunk)
        if not order_list_only:
            from orders.segment_financial_capture import prepare_transfer_display
            prepare_transfer_display(chunk)
        subsidies = defaultdict(dict)
        if getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            for item in OrderPlatformSubsidyShare.objects.filter(subsidy__order_id__in=[order.pk for order in chunk]).select_related('subsidy', 'expense_transaction__wallet__user', 'income_transaction'):
                subsidies[item.subsidy.order_id][item.assignment_id] = item
        direct_ids = {order.pk for order in chunk if order._state.fields_cache.get('direct_payment') is not None}
        uncached_ids = {order.pk for order in chunk if 'direct_payment' not in order._state.fields_cache}
        if uncached_ids:
            direct_ids.update(DirectPaymentIntent.objects.filter(order_id__in=uncached_ids).values_list('order_id', flat=True))
        eligible_ids = {order.pk for order in chunk if order.pk not in direct_ids and order.payment_status == 'PAID'}
        refunded_ids = {order.pk for order in chunk if order.pk not in direct_ids
                        and order.payment_status in ('PARTIALLY_REFUNDED', 'REFUNDED')}
        completion_return_ids = set()
        no_precise_evidence_ids = set()
        no_cutover_refund_ids = set()
        if refunded_ids:
            from orders.early_completion_models import EarlyCompletionHours
            from orders.precise_round_completion import RECEIPT
            from orders.precise_settlement_models import OrderPreciseSettlement
            sources = (
                EarlyCompletionHours.objects.filter(order_id__in=refunded_ids,
                    refund__isnull=False, applied_at__isnull=False),
                OrderRefund.objects.filter(order_id__in=refunded_ids, benefit_effects__has_key=RECEIPT),
                OrderPreciseSettlement.objects.filter(order_id__in=refunded_ids, zero_completion_refund__isnull=False),
            )
            ids = [rows.order_by().values_list('order_id', flat=True) for rows in sources]
            completion_return_ids.update(ids[0].union(*ids[1:], all=True))
            eligible_ids.update(completion_return_ids)
            if order_list_only:
                from orders.segment_financial_capture import prepare_transfer_display
                prepare_transfer_display([order for order in chunk if order.pk in refunded_ids])
            # 只复用本次查询明确排除的结果。有记录时仍需逐单核验。
            from orders.legacy_negotiation_wallet import cutover_refund_filter
            precise_hit_ids = set(NegotiationExecution.objects.filter(
                refund__order_id__in=refunded_ids, proposal__precise_basis__isnull=False
            ).values_list('refund__order_id', flat=True))
            cutover_hit_ids = set(OrderRefund.objects.filter(order_id__in=refunded_ids)
                                  .filter(cutover_refund_filter()).values_list('order_id', flat=True))
            no_precise_evidence_ids = refunded_ids - precise_hit_ids
            no_cutover_refund_ids = refunded_ids - cutover_hit_ids
        # An order list's unsettled PENDING status returns before consulting
        # shares or identities. Report displays require the full data even for
        # partially settled orders, and therefore never use this shortcut.
        detailed_ids = {order.pk for order in chunk if order.pk in eligible_ids and
                        (not order_list_only or order.status != 'PENDING' or order.settled_at)}
        shares = defaultdict(list)
        entries = defaultdict(list)
        refund_ids = set()
        legacy_accounts = {}
        if eligible_ids:
            # OrderListSerializer already loads the complete refund collection.
            known_refunds = {order.pk: bool(order.refund_records.all()) for order in chunk
                             if order_list_only and order.pk in eligible_ids
                             and 'refund_records' in getattr(order, '_prefetched_objects_cache', {})}
            refund_ids = {pk for pk, has_refund in known_refunds.items() if has_refund}
            refund_ids.update(OrderRefund.objects.filter(order_id__in=eligible_ids - known_refunds.keys())
                              .values_list('order_id', flat=True))
            for row in OrderProvider.objects.filter(order_id__in=detailed_ids).only(
                    'id', 'order_id', 'provider_id', 'provider_account_id', 'settlement_base',
                    'provider_income', 'settled_at', 'released_at', 'provider_business_cycle',
                    'commission_type', 'commission_rate'):
                shares[row.order_id].append(row)
            reversals = Transaction.objects.filter(reversal_of_id=OuterRef('pk'))
            bad = (Q(reversal_of__isnull=False) | Q(has_reversal=True) | Q(tx_type='REFUND')
                   | Q(tx_type='PAY', amount__gt=0) | Q(tx_type='INCOME', amount__lte=0)
                   | (Q(tx_type__in=['PAY', 'INCOME']) &
                      (~Q(status='SUCCESS') | ~Q(balance_after=F('balance_before') + F('amount')))))
            for row in Transaction.objects.filter(order_id__in=eligible_ids).annotate(
                    has_reversal=Exists(reversals),
                    is_referral=Case(When(Q(remark__startswith='推荐分佣：') | Q(remark__startswith='礼物推荐分佣：'), then=Value(True)),
                                     default=Value(False), output_field=BooleanField())).values('order_id', 'wallet__user_id',
                    'wallet__account_id', 'tx_type', 'is_referral', 'coin_units_per_coin',
                    'order__precise_settlement__id').annotate(total=Sum('amount'), count=Count('id'),
                                                               bad=Count('id', filter=bad)):
                entries[row['order_id']].append(row)
            detailed_orders = [order for order in chunk if order.pk in detailed_ids]
            expected_account_users = {order.customer_id for order in detailed_orders if order.customer_account_id}
            expected_account_users.update(row.provider_id for values in shares.values() for row in values
                                          if row.provider_account_id and row.provider_id)
            expected_account_users.update(order.provider_id for order in detailed_orders
                                          if order.provider_account_id and order.provider_id)
            expected_account_users.update(order.inviter_id for order in detailed_orders
                                          if order.inviter_account_id and order.inviter_id)
            if expected_account_users:
                legacy_accounts = dict(LegacyAccountMap.objects.filter(legacy_user_id__in=expected_account_users)
                                       .values_list('legacy_user_id', 'account_id'))
        matured_ids = [order.pk for order in chunk if order.settled_at and
                       (order.pk in eligible_ids or order.pk in refunded_ids)]
        precise_manifests = {row.order_id: row for row in OrderSegmentSettlementManifest.objects.filter(
            Q(legacy_wallet_cutover__isnull=False) | Q(plan__has_key='native_wallet_transfer'),
            order_id__in=matured_ids)}
        for order in chunk:
            if hasattr(order, '_display_precise_projection'):
                del order._display_precise_projection
            if hasattr(order, '_display_precise_refunded_share'):
                del order._display_precise_refunded_share
            if hasattr(order, '_display_cutover_refund'):
                del order._display_cutover_refund
            order._display_has_direct = order.pk in direct_ids
            order._display_shares = shares[order.pk]
            order._display_entries = entries[order.pk]
            order._display_has_refund = order.pk in refund_ids
            # 只有本页确实查过退款的订单，才能据此排除混合免单。
            order._display_no_refunds = not order_list_only and order.pk in eligible_ids and order.pk not in refund_ids
            order._display_completion_return = order.pk in completion_return_ids
            order._display_legacy_accounts = legacy_accounts
            order._display_subsidies = subsidies[order.pk]
            order._display_segment_cutover_manifest = precise_manifests.get(order.pk)
            order._display_order_only = bool(order_list_only and order.pk in eligible_ids and order.pk not in detailed_ids)
            if order.pk in no_precise_evidence_ids:
                order._display_precise_refunded_share = None
            if order.pk in no_cutover_refund_ids:
                order._display_cutover_refund = None


class OrderSettlementListSerializer(EntityNumberListSerializer):
    def to_representation(self, data):
        rows = list(data.all() if hasattr(data, 'all') else data)
        if rows:
            prefetch_related_objects(rows, Prefetch('refund_records', queryset=refund_summary_prefetch_queryset()), 'providers')
            order_providers = {order.pk: list(order.providers.all()) for order in rows}
            prime_entity_numbers([*rows, *(item for values in order_providers.values() for item in values)])
            self.context['_page_order_rows'] = rows
            self.context.setdefault('_transfer_pending_cache', {})
        prepare_order_settlement_display(rows)
        from orders.team_progress import prepare_team_progress
        prepare_team_progress(rows)
        return super().to_representation(rows)


class ReportSettlementListSerializer(EntityNumberListSerializer):
    def to_representation(self, data):
        rows = list(data.all() if hasattr(data, 'all') else data)
        if rows:
            prefetch_related_objects(rows, Prefetch('order__refund_records', queryset=refund_summary_prefetch_queryset()))
            self.context['_page_order_rows'] = list({report.order.pk: report.order for report in rows if report.order_id}.values())
        for start in range(0, len(rows), 200):
            chunk = rows[start:start + 200]
            prefetch_related_objects(chunk, 'order__providers', 'order__aftersales')
            orders = [report.order for report in chunk if report.order_id]
            prime_entity_numbers(orders)
            from orders.refunds import prepare_provider_refund_evidence
            account = getattr(self.context.get('request'), 'account', None)
            prepare_provider_refund_evidence(orders, account)
            identity_users = {report.provider_id for report in chunk if report.provider_account_id and report.provider_id}
            identity_map = dict(LegacyAccountMap.objects.filter(legacy_user_id__in=identity_users)
                                .values_list('legacy_user_id', 'account_id')) if identity_users else {}
            for report in chunk:
                report._display_report_identity = (not report.provider_account_id
                    or identity_map.get(report.provider_id) == report.provider_account_id)
            manual = [report for report in chunk if not report.order_id and report.transaction_id]
            prefetch_related_objects(manual, 'transaction__wallet')
            precise_manual = {report.transaction_id for report in manual
                              if report.transaction.coin_units_per_coin == COIN_HUNDREDTHS}
            shared = set(ProviderReport.objects.filter(transaction_id__in=precise_manual).order_by()
                         .values('transaction_id').annotate(n=Count('pk')).filter(n__gt=1)
                         .values_list('transaction_id', flat=True)) if precise_manual else set()
            reversed_ids = set(Transaction.objects.filter(
                reversal_of_id__in={report.transaction_id for report in manual}).values_list('reversal_of_id', flat=True)) if manual else set()
            for report in manual:
                report._display_manual_has_reversal = report.transaction_id in reversed_ids
                report._display_manual_shared_credit = report.transaction_id in shared
            missing_users = {report.transaction.wallet.user_id for report in manual
                             if not report.transaction.wallet.account_id}
            accounts = dict(LegacyAccountMap.objects.filter(legacy_user_id__in=missing_users)
                            .values_list('legacy_user_id', 'account_id')) if missing_users else {}
            for report in manual:
                wallet = report.transaction.wallet
                report._display_wallet_account = wallet.account_id or accounts.get(wallet.user_id)
            prepare_order_settlement_display(orders)
        return super().to_representation(rows)


def order_settlement_status(order):
    if hasattr(order, '_display_has_direct'):
        if getattr(order, '_display_order_only', False) and (order.status != 'PENDING' or order.settled_at):
            prepare_order_settlement_display([order])
        return _order_settlement_status(order)
    prepare_order_settlement_display([order])
    try:
        return _order_settlement_status(order)
    finally:
        for name in ('_display_has_direct', '_display_shares', '_display_entries', '_display_has_refund', '_display_legacy_accounts', '_display_subsidies', '_display_points_evidence', '_display_order_only', '_display_segment_cutover_manifest'):
            delattr(order, name)


def _precise_projection(order):
    if hasattr(order, '_display_precise_projection'):
        return order._display_precise_projection
    if not hasattr(order, '_display_entries'):
        prepare_order_settlement_display([order])
    plan_id = next((row['order__precise_settlement__id'] for row in order._display_entries
                    if row['order__precise_settlement__id']), None)
    if plan_id is None:
        return None
    if getattr(order, '_display_order_only', False):
        prepare_order_settlement_display([order])
    from orders.precise_settlement import verify_plan
    from orders.precise_settlement_models import OrderPreciseSettlement
    from orders.precise_addon import amounts_for_order
    from orders.settlement import SettlementError
    plan = OrderPreciseSettlement.objects.select_related(
        'payment__wallet', 'shop_transaction__wallet__user').get(pk=plan_id, order=order)
    try:
        shares = verify_plan(order, plan, order._display_shares)
        addon = amounts_for_order(order, plan)
    except SettlementError:
        result = (plan, None, None)
    else:
        result = (plan, shares, addon)
    order._display_precise_projection = result
    return result


def _expects_level_settlement(order):
    from orders.staff_grab_level_commission import applies

    return bool(order.provider_account_id and applies(order))


def _precise_refunded_share(order):
    if not hasattr(order, '_display_precise_refunded_share'):
        from orders.precise_negotiation import settled_refund_evidence
        order._display_precise_refunded_share = settled_refund_evidence(order)
    return order._display_precise_refunded_share


def _cutover_refund_evidence(order):
    if not hasattr(order, '_display_cutover_refund'):
        from orders.legacy_negotiation_wallet import has_cutover_refund, verified_execution
        from rest_framework.exceptions import ValidationError

        evidence = None
        if order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED and has_cutover_refund(order):
            evidence = (None, None)
            refunds = list(order.refund_records.all()[:2])
            if len(refunds) == 1:
                try:
                    evidence = verified_execution(refunds[0], check_finalized=True)
                except ValidationError:
                    pass
        order._display_cutover_refund = evidence
    return order._display_cutover_refund


def _precise_direct_subsidy(order):
    """Find the funded share that needs the original or actual exact unit."""
    if order.amount or order.is_gift_snapshot:
        return None
    if hasattr(order, '_display_subsidies'):
        rows = order._display_subsidies.values()
    else:
        rows = OrderPlatformSubsidyShare.objects.filter(subsidy__order=order).select_related(
            'assignment', 'subsidy', 'income_transaction__wallet', 'expense_transaction__wallet__user', 'precise_entitlement',
        )
    from orders.subsidy_wallet import requires_native_subsidy
    return next((row for row in rows if row.payout_coin_units_per_coin == COIN_HUNDREDTHS
                 or any(tx and tx.coin_units_per_coin == COIN_HUNDREDTHS
                        for tx in (row.income_transaction, row.expense_transaction))
                 or requires_native_subsidy(order, row)), None)


def _display_native_transfer(order):
    if hasattr(order, '_display_native_transfer'):
        return order._display_native_transfer
    from orders.segment_native_wallet import has_transfer
    return has_transfer(order)


def precise_order_income(order):
    from .dual_hourly_display import for_order as dual_hourly_display
    dual = dual_hourly_display(order)
    if dual is not None:
        known = dual.status != REVIEW
        return {'coin_units_per_coin': LEGACY_COIN_UNITS,
                'provider_income': sum(seat.expected_income for seat in dual.seats.values()) if known else None,
                'shop_income': dual.shop_income if known else None}

    from orders.segment_wallet_cutover import POINTS_ADDON_CUTOVER

    refund = order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED
    versions = (2, POINTS_ADDON_CUTOVER) if refund else (POINTS_ADDON_CUTOVER,)
    points_cutover = (OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False,
                      legacy_wallet_cutover__version__in=versions).first()
                      if order.settled_at and (refund or order.room_required_snapshot) else None)
    if points_cutover or _display_native_transfer(order):
        from orders.segment_settlement import verify_finalized
        from orders.settlement import SettlementError
        data = {'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_income': None, 'shop_income': None}
        manifest = points_cutover or OrderSegmentSettlementManifest.objects.filter(
            order=order, finalized_at__isnull=False).first()
        if manifest:
            try:
                plan = verify_finalized(order, manifest)
            except SettlementError:
                return data
            return {**data,
                    'provider_income': convert_coin_units(sum(person.income for person in plan.persons),
                                                          plan.coin_units_per_coin, COIN_HUNDREDTHS),
                    'shop_income': convert_coin_units(plan.store_income, plan.coin_units_per_coin, COIN_HUNDREDTHS)}
        return data
    from orders.points_service_payment import uses_native_payment
    if uses_native_payment(order):
        from django.db import DatabaseError
        from rest_framework.exceptions import ValidationError
        from orders.financial_lock import lock_existing_order_money
        from orders.models import Order
        from orders.points_funding_plan import PointsFundingPlanError, plan_verified_order
        from orders.points_native_addon import verified_purchases
        from orders.points_settlement import verified_order_settlement_display
        from orders.settlement import SettlementError
        from stores.db import transaction

        data = {'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_income': None, 'shop_income': None}
        try:
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                plan = plan_verified_order(locked.pk, allow_finalized=True)
                if locked.settled_at and verified_order_settlement_display(locked) != SETTLED:
                    return data
                purchases = verified_purchases(locked)
                return {**data,
                        'provider_income': plan.wallet_provider_income + sum(
                            split['provider_income'] - split['main_pending_deduction'] for _, split in purchases),
                        'shop_income': plan.wallet_store_income + sum(split['shop_income'] for _, split in purchases)}
        except (PointsFundingPlanError, SettlementError, ValidationError, DatabaseError, Order.DoesNotExist):
            return data
    if order.is_gift_snapshot:
        from orders.gift_wallet_evidence import gift_uses_exact_refund_evidence, precise_gift_history
        if gift_uses_exact_refund_evidence(order):
            proof = precise_gift_history(order)
            return {'coin_units_per_coin': COIN_HUNDREDTHS,
                    'provider_income': convert_coin_units(proof.provider_net, proof.income.coin_units_per_coin,
                                                          COIN_HUNDREDTHS) if proof else None,
                    'shop_income': convert_coin_units(proof.shop_net, proof.income.coin_units_per_coin,
                                                      COIN_HUNDREDTHS) if proof else None}
    funded = _precise_direct_subsidy(order)
    if funded:
        from orders.subsidy_wallet import precise_subsidy_income
        income = precise_subsidy_income(order, funded)['expected_income']
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_income': income,
                'shop_income': 0 if income is not None else None}
    refunded = _precise_refunded_share(order)
    if refunded:
        from orders.precise_negotiation import exact_terms
        from orders.precise_team_negotiation import required_team_funding, team_rebalances_funding
        basis = refunded.execution.proposal.precise_basis
        terms = exact_terms(basis)
        provider_total = convert_coin_units(refunded.retained_income, refunded.coin_units_per_coin, COIN_HUNDREDTHS)
        previous = getattr(refunded, '_verified_previous_share', None)
        both = getattr(refunded, '_verified_team_shares', None)
        shop_total = terms['shop_income'] if terms else 0
        if both:
            provider_total = sum(share.retained_income for share in both)
            shop_total += convert_coin_units(refunded.execution.rounding_to_store_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        elif previous:
            provider_total += previous.retained_income
        elif team := basis.get('team'):
            provider_total += sum(seat['income'] for seat in team['seats'] if seat['account_id'] != refunded.account_id)
        data = {'coin_units_per_coin': COIN_HUNDREDTHS,
                'provider_income': provider_total,
                'shop_income': shop_total}
        if team_rebalances_funding(basis):
            data['settlement_store_funding'] = required_team_funding(basis) if refunded.execution.finalized_at else None
        elif terms and 'required_after_refund' in terms:
            data['settlement_store_funding'] = terms['required_after_refund'] if refunded.settled_at else None
        elif staff_grab := basis.get('staff_grab'):
            required = staff_grab['shortfall'] if basis.get('partial_refund') else 0
            data['settlement_store_funding'] = required if refunded.execution.finalized_at else None
        elif required := required_team_funding(basis):
            data['settlement_store_funding'] = required if refunded.execution.finalized_at else None
        return data
    cutover = _cutover_refund_evidence(order)
    if cutover is not None:
        _, share = cutover
        return {'coin_units_per_coin': COIN_HUNDREDTHS,
                'provider_income': convert_coin_units(share.retained_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if share else None,
                'shop_income': convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if share else None}
    projection = _precise_projection(order)
    if projection is None:
        if _expects_level_settlement(order):
            return {'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_income': None, 'shop_income': None,
                    'settlement_store_funding': None}
        legacy = _legacy_round_income(order)
        if legacy is not None:
            known = legacy['verified']
            return {'coin_units_per_coin': legacy['coin_units_per_coin'],
                    'provider_income': legacy['provider_income'] if known else None,
                    'shop_income': legacy['shop_income'] if known else None}
        return None
    plan, shares, addon = projection
    from orders.precise_settlement import shop_amount
    from orders.staff_grab_funding import SHORTFALL_KEY, needs_shortfall_evidence
    provider_total = sum(row.current_income for row in shares.values()) if shares else None
    shop_total = shop_amount(plan, shares) if shares else None
    if addon:
        provider_total += addon.provider - addon.main_deduction
        shop_total += addon.shop + addon.main_shop_credit
    data = {'coin_units_per_coin': plan.coin_units_per_coin,
            'provider_income': provider_total, 'shop_income': shop_total}
    if addon and addon.store_funding_required is not None:
        data['settlement_store_funding'] = addon.store_funding_required if plan.finalized_at else None
    if needs_shortfall_evidence(order):
        data['settlement_store_funding'] = order.funding_terms[SHORTFALL_KEY]['amount'] if shares and plan.finalized_at else None
    return data


def precise_report_income(report, *, include_addons=True):
    if not report.order_id:
        if not report.transaction_id or report.transaction.coin_units_per_coin != COIN_HUNDREDTHS:
            return None
        credit = manual_report_credit(report)
        amount = credit.amount if credit else None
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': amount, 'posted_income': amount,
                'posted_at': credit.created_at if credit else None}
    from orders.negotiation_settlement import mixed_waiver_income

    mixed = mixed_waiver_income(report.order, report.provider_account_id, report.provider_id, report=report, display_only=True)
    if mixed is not None:
        return mixed
    from .dual_hourly_display import for_report as dual_hourly_display
    dual = dual_hourly_display(report)
    if dual is not None:
        return dual.amounts()
    if not report.provider_account_id:
        return None
    return precise_provider_income(report.order, report.provider_account_id, report.provider_id, report=report,
                                   include_addons=include_addons)


def precise_provider_income(order, account_id, user_id, *, report=None, include_addons=True):
    if _display_native_transfer(order):
        from orders.segment_settlement import verified_person_credit
        amount = None
        if report is None and LegacyAccountMap.objects.filter(account_id=account_id, legacy_user_id=user_id).exists():
            _, amount = verified_person_credit(order, account_id, native=True)
        posted_at = OrderSegmentPersonSettlement.objects.filter(manifest__order=order, account_id=account_id).values_list(
            'settled_at', flat=True).first() if amount is not None else None
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': amount,
                'posted_income': amount, 'posted_at': posted_at}
    from orders.points_service_payment import uses_native_payment
    if uses_native_payment(order):
        from orders.points_settlement import native_provider_income_display
        return native_provider_income_display(order, account_id, user_id, report=report, include_addons=include_addons)
    funded = _precise_direct_subsidy(order)
    if funded and (funded.assignment.provider_account_id, funded.assignment.provider_id) == (account_id, user_id):
        from .reporting import report_has_valid_order_share
        from orders.subsidy_wallet import precise_subsidy_income
        data = precise_subsidy_income(order, funded)
        if report is not None and not report_has_valid_order_share(report):
            return {**data, 'expected_income': None, 'posted_income': None, 'posted_at': None}
        return data
    from orders.negotiation_settlement import mixed_waiver_income

    mixed = mixed_waiver_income(order, account_id, user_id, report=report, display_only=True)
    if mixed is not None:
        return mixed
    refunded = _precise_refunded_share(order)
    previous = getattr(refunded, '_verified_previous_share', None)
    both = getattr(refunded, '_verified_team_shares', None)
    if both:
        refunded = next((share for share in both if (share.account_id, share.assignment.provider_id) == (account_id, user_id)), None)
        if not refunded:
            return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': None, 'posted_income': None, 'posted_at': None}
    elif previous and (previous.account_id, previous.assignment.provider_id) == (account_id, user_id):
        refunded = previous
    if refunded and (refunded.account_id, refunded.assignment.provider_id) == (account_id, user_id):
        from .reporting import report_has_valid_order_share
        amount = convert_coin_units(refunded.retained_income, refunded.coin_units_per_coin, COIN_HUNDREDTHS)
        known = report is None or (
            report_has_valid_order_share(report)
            and (not refunded.settled_at or refunded.settled_report_id == report.pk)
        )
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': amount if known else None,
                'posted_income': amount if known and refunded.settled_at else None,
                'posted_at': refunded.settled_at if known else None}
    if refunded and not previous and (team := refunded.execution.proposal.precise_basis.get('team')):
        from .reporting import report_has_valid_order_share

        seat = next((seat for seat in team['seats'] if (seat['account_id'], seat['user_id']) == (account_id, user_id)), None)
        evidence = refunded.execution.unaffected_report_evidence
        posted = evidence.get(str(seat['assignment_id'])) if seat else None
        known = seat and (report is None or report_has_valid_order_share(report)
                          and (not posted or posted['report_id'] == report.pk))
        from django.utils.dateparse import parse_datetime
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': seat['income'] if known else None,
                'posted_income': seat['income'] if known and posted else None,
                'posted_at': parse_datetime(posted['settled_at']) if known and posted else None}
    cutover = _cutover_refund_evidence(order)
    if cutover is not None and (order.provider_account_id, order.provider_id) == (account_id, user_id):
        from .reporting import report_has_valid_order_share
        _, share = cutover
        known = share and (report is None or (report_has_valid_order_share(report)
            and (not share.settled_at or share.settled_report_id == report.pk)))
        amount = convert_coin_units(share.retained_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if known else None
        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': amount,
                'posted_income': amount if known and share.settled_at else None,
                'posted_at': share.settled_at if known else None}
    projection = _precise_projection(order)
    if projection is None:
        if _expects_level_settlement(order):
            return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': None, 'posted_income': None, 'posted_at': None}
        legacy = _legacy_round_income(order)
        if legacy is not None and (order.provider_account_id, order.provider_id) == (account_id, user_id):
            from .reporting import report_has_valid_order_share
            known = legacy['verified'] and (report is None or report_has_valid_order_share(report))
            amount = legacy['provider_income'] if known else None
            posted_at = legacy['settled_at'] if known else None
            return {'coin_units_per_coin': legacy['coin_units_per_coin'], 'expected_income': amount,
                    'posted_income': amount if known and posted_at else None, 'posted_at': posted_at}
        return None
    plan, shares, addon = projection
    share = (next((row for row in shares.values() if row.provider_id == user_id
                   and row.provider_account_id == account_id), None) if shares else None)
    known = share is not None
    if known and report is not None:
        from .reporting import report_has_valid_order_share
        known = report_has_valid_order_share(report)
    income = share.current_income if known else None
    if addon and known:
        income -= addon.main_deduction
        if include_addons:
            income += sum(line.provider for line in addon.lines if line.payment.intent.provider_id == account_id)
    return {'coin_units_per_coin': plan.coin_units_per_coin,
            'expected_income': income,
            'posted_income': income if known and share.posted_at else None,
            'posted_at': share.posted_at if known else None}


def _order_settlement_status(order):
    manifest = order._display_segment_cutover_manifest
    if manifest is not None:
        from orders.segment_settlement import verify_finalized
        from orders.settlement import SettlementError
        try:
            verify_finalized(order, manifest)
        except SettlementError:
            return REVIEW
        return SETTLED
    refunded = _precise_refunded_share(order)
    if refunded:
        return SETTLED if refunded.execution.finalized_at else WAITING
    cutover = _cutover_refund_evidence(order)
    if cutover is not None:
        execution, _ = cutover
        return (SETTLED if execution.finalized_at else WAITING) if execution else REVIEW
    if getattr(order, '_display_completion_return', False):
        projection = _precise_projection(order)
        if projection is None:
            legacy = _legacy_round_income(order)
            if legacy is None:
                return REVIEW
            if not legacy['verified']:
                return REVIEW
            return SETTLED if legacy['settled_at'] else WAITING
        if not projection[1]:
            return REVIEW
        return SETTLED if projection[0].finalized_at else WAITING
    from orders.points_service_payment import display_has_points
    from orders.points_checkout import ordinary_settlement_order
    if display_has_points(order) or ordinary_settlement_order(order):
        from orders.points_settlement import verified_order_settlement_display
        return verified_order_settlement_display(order)
    # Test-domain paid records are not evidence of live channel settlement.
    cache = order._state.fields_cache
    has_direct = (order._display_has_direct if hasattr(order, '_display_has_direct')
                  else cache['direct_payment'] is not None if 'direct_payment' in cache
                  else DirectPaymentIntent.objects.filter(order_id=order.pk).exists())
    if has_direct:
        return REVIEW
    if order._display_subsidies:
        from .reporting import subsidy_agreement_evidence_valid
        if not subsidy_agreement_evidence_valid(order):
            return REVIEW
    if order.is_gift_snapshot:
        from orders.gift_wallet_evidence import gift_uses_exact_refund_evidence, precise_gift_history
        if gift_uses_exact_refund_evidence(order):
            return SETTLED if precise_gift_history(order) else REVIEW
    if order.payment_status != 'PAID':
        return REVIEW
    if order._display_has_refund or any(entry['bad'] for entry in order._display_entries):
        return REVIEW
    funded = _precise_direct_subsidy(order)
    if funded:
        from orders.subsidy_wallet import precise_subsidy_income
        data = precise_subsidy_income(order, funded)
        if data['expected_income'] is None or bool(order.settled_at) != bool(data['posted_at']):
            return REVIEW
        return SETTLED if data['posted_at'] else WAITING
    expects_precision = _expects_level_settlement(order)
    precise = _precise_projection(order) if expects_precision or not getattr(order, '_display_order_only', False) else None
    if precise is not None:
        plan, shares, _ = precise
        return (SETTLED if plan.finalized_at else WAITING) if shares else REVIEW
    if expects_precision:
        return REVIEW
    if not order.settled_at:
        if legacy_customer_settlement_reason(order):
            return REVIEW
        return WAITING
    payments = [entry for entry in order._display_entries if entry['tx_type'] == 'PAY']
    if (len(payments) != 1 or payments[0]['count'] != 1 or payments[0]['coin_units_per_coin'] != LEGACY_COIN_UNITS
            or payments[0]['total'] != -order.amount
            or (order.customer_id and payments[0]['wallet__user_id'] != order.customer_id)
            or (order.customer_id and order.customer_account_id and order._display_legacy_accounts.get(order.customer_id) != order.customer_account_id)
            or (order.customer_account_id and order.customer_account_id != (
                payments[0]['wallet__account_id'] or order._display_legacy_accounts.get(order.customer_id)))):
        return REVIEW
    referral = [entry for entry in order._display_entries if entry['tx_type'] == 'INCOME' and entry['is_referral']]
    if order.inviter_commission:
        if len(referral) != 1 or referral[0]['count'] != 1 or referral[0]['total'] != order.inviter_commission:
            return REVIEW
        entry = referral[0]
        if order.inviter_account_id:
            if order.inviter_account_id != (entry['wallet__account_id'] or order._display_legacy_accounts.get(entry['wallet__user_id'])):
                return REVIEW
        elif not order.inviter_id or entry['wallet__user_id'] != order.inviter_id:
            return REVIEW
    elif referral:
        return REVIEW
    rows = order._display_shares
    active = [row for row in rows if not row.released_at]
    if order.required_provider_count not in (1, 2) or (rows and len(active) != order.required_provider_count):
        return REVIEW
    rows = [row for row in rows if not row.released_at or row.settled_at]
    if rows:
        if sum(row.settlement_base for row in rows) != order.amount:
            return REVIEW
        shares = []
        for row in rows:
            if not row.settled_at:
                continue
            funded = order._display_subsidies.get(row.pk)
            extra = 0
            if funded:
                if not funded.paid_at:
                    return REVIEW
                extra = funded.amount
                if extra:
                    from orders.subsidy_wallet import verified_subsidy_wallet_pair
                    pair = verified_subsidy_wallet_pair(funded, order=order)
                    if not pair:
                        return REVIEW
            shares.append((row.provider_id, row.provider_account_id, row.provider_income + extra))
        if len(shares) != len(rows):
            return REVIEW
    elif order.provider_id and order.required_provider_count == 1:
        shares = [(order.provider_id, order.provider_account_id, order.provider_income)]
    else:
        return REVIEW
    for user_id, account_id, amount in shares:
        if not user_id:
            return REVIEW
        if account_id and order._display_legacy_accounts.get(user_id) != account_id:
            return REVIEW
        credits = [entry for entry in order._display_entries
                   if entry['tx_type'] == 'INCOME' and entry['wallet__user_id'] == user_id and not entry['is_referral']]
        if amount == 0:
            if credits:
                return REVIEW
        elif (len(credits) != 1 or credits[0]['count'] != 1 or credits[0]['total'] != convert_coin_units(
                amount, LEGACY_COIN_UNITS, credits[0]['coin_units_per_coin'])
              or (account_id and account_id != (credits[0]['wallet__account_id']
                                                or order._display_legacy_accounts.get(user_id)))):
            return REVIEW
    if any(entry['coin_units_per_coin'] == COIN_HUNDREDTHS and entry['tx_type'] in ('INCOME', 'SHOP_INCOME')
           for entry in order._display_entries):
        from orders.precise_settlement import legacy_wallet_conversion_supported
        if not legacy_wallet_conversion_supported(order, active):
            return REVIEW
        shops = list(order.transactions.filter(tx_type=Transaction.TxType.SHOP_INCOME).select_related('wallet__user')[:2])
        if len(shops) != (1 if order.shop_income else 0):
            return REVIEW
        if shops:
            shop = shops[0]
            if (shop.status != Transaction.Status.SUCCESS or shop.reversal_of_id or shop.reversals.exists()
                    or not shop.wallet.user_id or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                    or shop.wallet.account_id or shop.balance_before + shop.amount != shop.balance_after
                    or shop.amount != convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, shop.coin_units_per_coin)):
                return REVIEW
    return SETTLED


def _report_settlement_status(read):
    report = read.report
    if report.order_id:
        if not hasattr(report.order, '_display_entries'):
            prepare_order_settlement_display([report.order])
        precise = read.precise
        if precise is not None:
            if precise['expected_income'] is None:
                return REVIEW
            return SETTLED if report.status == report.Status.APPROVED and precise['posted_at'] else WAITING
        from django.conf import settings
        if (getattr(settings, 'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING', False)
                and OrderOrdinaryRefundAddonSettlementEvidence.objects.filter(settlement__order_id=report.order_id).exists()):
            from orders.negotiation_settlement import report_settlement_snapshot
            status = report_settlement_snapshot(report)
            return status[0] if status is not None else REVIEW
        if read.person_settlement:
            return read.settlement[0]
    from .reporting import report_has_valid_order_share
    if not report_has_valid_order_share(report):
        return REVIEW
    if report.order_id:
        negotiated = read.settlement
        if negotiated is not None:
            return negotiated[0]
        from .reporting import report_order_share
        order = report.order
        if getattr(order, '_display_order_only', False):
            prepare_order_settlement_display([order])
        if read.transfer_pending:
            return REVIEW
        share = report_order_share(report)
        # A double order can remain open while this participant's own share
        # has already been credited. Verify that share and its actual ledger
        # before presenting it as settled; do not infer from an order status.
        if order.service_clock_version is not None and not order.settled_at and share and share.settled_at:
            if not hasattr(order, '_display_has_direct'):
                prepare_order_settlement_display([order])
            if (report.status != report.Status.APPROVED or report.payout_amount != share.provider_income
                    or order._display_has_direct or order._display_has_refund
                    or (share.provider_account_id and order._display_legacy_accounts.get(share.provider_id)
                        != share.provider_account_id)):
                return REVIEW
            credits = [entry for entry in order._display_entries if entry['tx_type'] == 'INCOME'
                       and entry['wallet__user_id'] == share.provider_id and not entry['is_referral']]
            has_subsidy, subsidy_amount, subsidy_paid_at = read.subsidy
            if has_subsidy and (subsidy_amount is None or subsidy_paid_at is None):
                return REVIEW
            income_amount = subsidy_amount if has_subsidy else share.provider_income
            if income_amount == 0:
                return SETTLED if not credits else REVIEW
            if any(entry['coin_units_per_coin'] != LEGACY_COIN_UNITS for entry in credits):
                from orders.precise_settlement import legacy_wallet_conversion_supported
                if has_subsidy or not legacy_wallet_conversion_supported(order, order._display_shares):
                    return REVIEW
            if (len(credits) == 1 and credits[0]['count'] == 1 and credits[0]['bad'] == 0
                    and credits[0]['total'] == convert_coin_units(
                        income_amount, LEGACY_COIN_UNITS, credits[0]['coin_units_per_coin'])
                    and (not share.provider_account_id or credits[0]['wallet__account_id'] == share.provider_account_id)):
                return SETTLED
            return REVIEW
        status = order_settlement_status(report.order)
        if status != SETTLED:
            return status
        if report.status != report.Status.APPROVED or not report_has_valid_order_share(report):
            return REVIEW
        if share:
            # A transferred-out participant can retain a settled share. The
            # order-level evidence check already verifies that share and its
            # corresponding credit; release alone does not undo settlement.
            if not share.settled_at or report.payout_amount != share.provider_income:
                return REVIEW
        elif report.payout_amount != report.order.provider_income:
            return REVIEW
        return SETTLED
    if report.status != report.Status.APPROVED:
        return WAITING
    return SETTLED if manual_report_credit(report) else REVIEW


def manual_report_credit(report, *, require_audit=False):
    if report.order_id or report.status != report.Status.APPROVED or not report.transaction_id:
        return None
    tx = report.transaction
    has_reversal = (report._display_manual_has_reversal if hasattr(report, '_display_manual_has_reversal')
                    else tx.reversals.exists())
    wallet_account = (report._display_wallet_account if hasattr(report, '_display_wallet_account')
                      else tx.wallet.account_id or LegacyAccountMap.objects.filter(
                          legacy_user_id=tx.wallet.user_id).values_list('account_id', flat=True).first())
    if (tx.order_id is not None or tx.status != Transaction.Status.SUCCESS or tx.reversal_of_id
            or tx.tx_type != Transaction.TxType.INCOME or tx.wallet.user_id != report.provider_id
            or (report.provider_account_id and report.provider_account_id != wallet_account)
            or tx.amount != convert_coin_units(report.payout_amount, LEGACY_COIN_UNITS, tx.coin_units_per_coin)
            or tx.balance_after != tx.balance_before + tx.amount
            or has_reversal):
        return None
    if require_audit or tx.coin_units_per_coin == COIN_HUNDREDTHS:
        from .reporting import report_has_valid_order_share
        shared = (report._display_manual_shared_credit if hasattr(report, '_display_manual_shared_credit') else
                  ProviderReport.objects.filter(transaction_id=tx.pk).exclude(pk=report.pk).exists())
        if (shared or not report_has_valid_order_share(report) or tx.wallet.coin_units_per_coin < tx.coin_units_per_coin
                or not report.auditor_account_id or not report.auditor_id
                or (tx.operator_id, tx.operator_account_id, tx.created_at)
                    != (report.auditor_id, report.auditor_account_id, report.audited_at)
                or not 0 <= report.commission_rate <= 100
                or report.payout_amount != report.amount * (100 - report.commission_rate) // 100):
            return None
        if require_audit and not LegacyAccountMap.objects.filter(account_id=report.auditor_account_id,
                                                               legacy_user_id=report.auditor_id).exists():
            return None
    return tx
