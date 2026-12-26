"""Calculate and verify the payment-time split for ordinary precise services."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from engagement.selected_funding_precision import (
    needs_precise_source_proof, uses_precise_funding, verify_sources as verify_selected_sources,
)
from wallet.models import ProviderReport, RefundDepositDeficit, Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.services import get_wallet
from wallet.settlement_clocks import require_clock, verify as verify_clock

from .payment_policy import freeze
from .precise_settlement_models import OrderPreciseSettlement, OrderPreciseSettlementShare
from .settlement import SettlementError, compute_provider_income


def _ordinary_service(order, *, original_price_discount=False):
    expected_mode = {1: order.EscortMode.SINGLE, 2: order.EscortMode.DOUBLE}.get(order.required_provider_count)
    return bool(expected_mode and order.escort_mode == expected_mode and order.amount > 0
        and (order.amount == order.original_amount or original_price_discount)
        and not order.experience_kind and not order.is_gift_snapshot
        and not order.inviter_id and not order.inviter_account_id and not order.inviter_commission
        and not order.source_order_id and (order.funding_terms is None or uses_precise_funding(order)))


def _principal_available(order, payment, paid):
    if not needs_precise_source_proof(order, payment):
        return paid
    try:
        from .compensation import collected
        sources = verify_selected_sources(order, payment)
        return sources['PREPAID'] + collected(order, sources['COMPENSATION'], units=payment.coin_units_per_coin)
    except ValidationError as exc:
        raise SettlementError('百分位订单选择的付款来源待核对') from exc


def legacy_wallet_conversion_supported(order, assignments):
    """Use the frozen old split for a service with its originally assigned seats."""
    if not _ordinary_service(order) or len(assignments) != order.required_provider_count:
        return False
    if any(not row.provider_id or not row.provider_account_id or row.released_at or not row.provider_business_cycle
           for row in assignments):
        return False
    from .models import OrderPrestartHandoff, OrderStatusLog
    return not (order.addon_intents.filter(payment__isnull=False).exists()
        or OrderPrestartHandoff.objects.filter(order=order).exists()
        or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists())


def capture_selected_service(order, payment, *, fixed_rule=None, vip_discount=False, discount_quote=None, coupon=None, grab_round=None):
    """The order, owner payment and selected assignments share one transaction."""
    count = order.required_provider_count
    if (payment.coin_units_per_coin != COIN_HUNDREDTHS
            or not _ordinary_service(order, original_price_discount=vip_discount or bool(discount_quote))):
        return
    assignments = list(order.providers.select_related('provider_account').order_by('pk'))
    mode = 'FIXED' if fixed_rule else 'PERCENT'
    if (len(assignments) != count or any(not row.provider_id or not row.provider_account_id or row.released_at
            or row.commission_type != mode or row.settlement_base * count != order.amount
            or row.provider_business_cycle != row.provider_account.business_cycle for row in assignments)):
        return
    units = payment.coin_units_per_coin
    vip_terms = None
    discount_terms = None
    if vip_discount:
        from .precise_vip_discount import capture_terms

        if count != 1 or fixed_rule:
            raise SettlementError('会员折扣百分位分账须使用原单陪比例抽成')
        vip_terms = capture_terms(order, payment, assignments[0])
    elif discount_quote:
        from .precise_discount import capture_terms

        if count != 1 or fixed_rule:
            raise SettlementError('百分位优惠分账须核对原指定陪玩与比例抽成')
        discount_terms = capture_terms(order, payment, assignments[0], discount_quote, coupon)
    shares = []
    for row in assignments:
        base = (discount_terms['original_coin_hundredths'] if discount_terms else
                convert_coin_units(row.settlement_base, LEGACY_COIN_UNITS, units))
        fixed = convert_coin_units(row.commission_fixed, LEGACY_COIN_UNITS, units) if fixed_rule else 0
        price_terms = discount_terms or vip_terms
        income = (price_terms['provider_coin_hundredths'] if price_terms else
                  compute_provider_income(base, mode, row.commission_rate, fixed))
        share = OrderPreciseSettlementShare(assignment=row, provider_id=row.provider_id,
            provider_account_id=row.provider_account_id, provider_business_cycle=row.provider_business_cycle,
            settlement_base=base, commission_type=mode, commission_rate=row.commission_rate,
            commission_fixed=fixed, fixed_rule=fixed_rule, provider_income=income)
        if fixed_rule:
            from .fixed_wallet_commission import verify_rule
            verify_rule(order, row, share, payment)
        shares.append(share)
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    principal = _principal_available(order, payment, paid)
    if fixed_rule and principal != paid:
        raise SettlementError('固定抽成的原付款须全部来自本金')
    if fixed_rule and order.funding_terms is None:
        from .fixed_wallet_commission import verify_default_sources
        verify_default_sources(order, payment)
    shop_income = principal - sum(row.provider_income for row in shares)
    from .precise_discount_funding import SHORTFALL_KEY, recorded
    from .staff_grab_funding import capture_shortfall, deferred_commission, marked, personal_commission, verify_personal_shares
    from .staff_grab_level_commission import applies as uses_levels, verify_shares as verify_levels
    if personal_commission(order):
        verify_personal_shares(order, assignments)
    if uses_levels(order):
        verify_levels(order, assignments)
    if marked(order) and (shop_income < 0 or deferred_commission(order)):
        capture_shortfall(order, payment, grab_round, max(0, -shop_income))
    elif shop_income < 0 and (not discount_terms or discount_terms.get(SHORTFALL_KEY) != -shop_income):
        raise SettlementError('百分位原本金不足以覆盖陪玩收益')
    if recorded(order) and not discount_terms:
        raise SettlementError('百分位补资缺少原优惠分账')
    plan = OrderPreciseSettlement.objects.create(order=order, payment=payment, paid_amount=paid,
        calculation_snapshot=freeze(order, payment, shares=shares, discount=bool(discount_terms), vip_terms=vip_terms),
        shop_income=max(shop_income, 0), coin_units_per_coin=units, vip_discount_terms=vip_terms, discount_terms=discount_terms)
    for share in shares:
        share.settlement = plan
    OrderPreciseSettlementShare.objects.bulk_create(shares)
    return plan


def _assignment_payment(order, *, opening=None):
    """Read original payment under the order lock, without acquiring funding locks."""
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from rest_framework.exceptions import ValidationError
    from .direct_payment_models import DirectPaymentIntent
    from .order_commission_override import OVERRIDE_SOURCE
    from .points_service_payment import needs_integrated_processing
    from .staff_grab_funding import marked

    snapshot = getattr(order, 'default_points_snapshot', None)
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet').order_by('pk')[:2])
    if (not any(row.coin_units_per_coin == COIN_HUNDREDTHS for row in payments)
            and not (snapshot and snapshot.coin_units_per_coin == COIN_HUNDREDTHS)):
        if ((opening or snapshot or payments)
                and (len(payments) != 1 or payments[0].coin_units_per_coin != LEGACY_COIN_UNITS
                     or payments[0].amount != -order.amount)):
            raise ValueError('原付款金额或单位待核对')
        return
    if (not _ordinary_service(order)
            or order.commission_source == OVERRIDE_SOURCE or order.commission_allocation_pending or needs_integrated_processing(order)
            or order.payment_status != order.PaymentStatus.PAID
            or len(payments) != 1 or payments[0].coin_units_per_coin != COIN_HUNDREDTHS
            or (order.funding_allocations.exists() and not marked(order)) or DirectPaymentIntent.objects.filter(order=order).exists()
            or OrderPreciseSettlement.objects.filter(order=order).exists()):
        raise ValueError('原百分位付款或派单条件待核对')
    payment = payments[0]
    if payment.wallet.user_id != order.customer_id:
        raise ValueError('百分位订单的原付款人待核对')
    try:
        if marked(order):
            if not opening:
                raise ValidationError('客服原付款的开池凭证缺失')
            verify_selected_sources(order, payment)
            return payment
        snapshot = verify_default_principal_posting(order, payment.wallet)
        # The order lock protects the payment and its allocations. This
        # snapshot must not acquire funding-lot locks after the winner profile.
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise ValueError('百分位订单的原本金来源待核对') from exc
    if any(row.kind != 'PREPAID' or row.refunded_amount for row in sources):
        raise ValueError('百分位订单的原本金来源待核对')
    return payment


def capture_grab_winner(order, round_):
    """The resolver already holds the order, round and winner's profile locks."""
    from .models import OrderGrabPoolOpeningIntent, OrderPaidServiceScope

    opening = OrderGrabPoolOpeningIntent.objects.filter(order=order).first()
    payment = _assignment_payment(order, opening=opening)
    if not payment:
        return
    if (order.requires_boss_selection or round_.pool.order_id != order.pk
            or round_.pool.required_provider_count != order.required_provider_count):
        raise ValueError('原百分位抢单轮次或席数待核对')
    if order.dispatch_route == order.DispatchRoute.STAFF and not OrderPaidServiceScope.objects.filter(order=order).exists():
        raise ValueError('百分位客服安排缺少原付款服务范围')
    if ((getattr(settings, 'GRAB_COMMITTED_OPENING_ENABLED', False) and not opening) or (
            opening and (opening.payment_id != payment.pk or opening.paid_amount != order.amount or opening.state != 'OBSERVED'))):
        raise ValueError('百分位抢单的原付款开池凭证待核对')
    try:
        plan = capture_selected_service(order, payment, grab_round=round_)
    except SettlementError as exc:
        raise ValueError(str(exc)) from exc
    if not plan:
        raise ValueError('百分位抢单的原陪玩份额待核对')


def capture_application_choice(order, application):
    from .models import OrderGrabPoolOpeningIntent, OrderGrabPoolSnapshot

    payment = _assignment_payment(order)
    if not payment:
        return
    if (application.order_id != order.pk or not order.requires_boss_selection
            or order.dispatch_route != order.DispatchRoute.PUBLIC
            or OrderGrabPoolOpeningIntent.objects.filter(order=order).exists()
            or OrderGrabPoolSnapshot.objects.filter(order=order).exists()):
        raise ValueError('百分位报名订单的原选人方式待核对')
    candidates = {(application.applicant_id, application.applicant_business_cycle)}
    if application.partner_id:
        if not application.partner_confirmed:
            raise ValueError('百分位报名订单的队友确认待核对')
        candidates.add((application.partner_id, application.partner_business_cycle))
    assignments = set(order.providers.values_list('provider_account_id', 'provider_business_cycle'))
    if candidates != assignments or not capture_selected_service(order, payment):
        raise ValueError('百分位报名订单的原陪玩份额待核对')


def _valid_credit(tx, *, order_id, amount, kind, units):
    return bool(tx and tx.order_id == order_id and tx.amount == amount and tx.coin_units_per_coin == units
        and tx.tx_type == kind and tx.status == Transaction.Status.SUCCESS and not tx.reversal_of_id
        and tx.balance_before + tx.amount == tx.balance_after and not tx.reversals.exists())


def shop_amount(plan, shares):
    current = next((share for share in shares.values()
                    if share.handoff_id or share.current_settlement_base != share.settlement_base), None)
    return current.current_settlement_base - current.current_income if current else plan.shop_income


def _before_cutoff(cutoff, *times):
    return any(at is not None and at < cutoff for at in times)


def verify_plan(order, plan, assignments, *, clock=None, mixed_refund_cutoff=None, team_period_end=None,
                _checked_mixed_waiver=None):
    """Verify ownership, original terms and every issued credit before paying another seat."""
    units = plan.coin_units_per_coin
    count = order.required_provider_count
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    payment = plan.payment
    from .early_completion_returns import posted_return
    from .main_order_waiver import has_partial_waivers, verify_partial_waivers
    from .reservation_pricing import HOURLY_UNITS
    completion = posted_return(order) if order.refund_records.exists() else None
    # The original negotiated refund checks its own historical prefix after
    # verifying the subsequent waiver receipts. Do not re-enter that check here.
    waiver = _checked_mixed_waiver
    if waiver is None and has_partial_waivers(order):
        from django.core.exceptions import ObjectDoesNotExist, MultipleObjectsReturned
        try:
            waiver = verify_partial_waivers(order)
        except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
            raise SettlementError('百分位分账的主单部分免单待核对') from exc
    returned = completion[1]['refund_amount'] if completion else 0
    refund_credit_at = (waiver.refunds[-1].customer_transaction.created_at if waiver else
                        order.refund_records.values_list('customer_transaction__created_at', flat=True).get() if returned else None)
    zero_refund_id = completion[1].get('refund_id') if completion and returned == paid else None
    commissioned_completion = bool(completion and completion[0].assignment.commission_rate)
    commissioned_hourly = commissioned_completion and order.price_unit_snapshot in HOURLY_UNITS
    vip_discount = plan.vip_discount_terms is not None
    discounted = plan.discount_terms is not None
    from .precise_discount_funding import SHORTFALL_KEY, require_verified_posting, recorded
    if (plan.order_id != order.pk or plan.paid_amount != paid or units != COIN_HUNDREDTHS
            or not _ordinary_service(order, original_price_discount=vip_discount or discounted)
            or (discounted and (vip_discount or completion or plan.finalized_handoff_id))
            or (recorded(order) and not discounted)
            or (waiver and (completion or discounted or vip_discount or waiver.payment.pk != payment.pk))
            or (not completion and not waiver and (
                order.refund_records.exists() or order.payment_status != order.PaymentStatus.PAID))
            or not _valid_credit(payment, order_id=order.pk, amount=-paid, kind=Transaction.TxType.PAY, units=units)
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id):
        raise SettlementError('百分位分账的原订单或付款流水待核对')
    movements = order.transactions.filter(status=Transaction.Status.SUCCESS)
    if team_period_end is not None:
        movements = movements.filter(created_at__lt=team_period_end)
    if not completion and (movements.filter(reversal_of__isnull=False).exists()
            or (not waiver and movements.filter(tx_type=Transaction.TxType.REFUND).exists())):
        raise SettlementError('百分位分账存在未核对退款或冲正')
    price_terms = None
    if vip_discount:
        from .precise_vip_discount import verify_terms

        price_terms = verify_terms(order, plan, assignments)
    elif discounted:
        from .precise_discount import verify_terms

        price_terms = verify_terms(order, plan, assignments)
    from .precise_prestart_handoff import verified_versions
    all_shares = list(plan.shares.select_related('income_transaction__wallet', 'provider_account', 'handoff',
                                                'transfer_event').order_by('assignment_id', 'version'))
    revisions = verified_versions(order, plan, assignments, all_shares)
    if revisions:
        current = revisions[-1]
        all_shares = [current]
        assignments = [row for row in assignments if row.pk == current.assignment_id]
    shares = {row.assignment_id: row for row in all_shares}
    if len(shares) != len(all_shares):
        raise SettlementError('百分位分账的原陪玩席位不能重复')
    if len(shares) != count or len(assignments) != count or set(shares) != {row.pk for row in assignments}:
        raise SettlementError('百分位分账的原陪玩席位待核对')
    if count == 1 and (order.provider_id, order.provider_account_id) != (
            assignments[0].provider_id, assignments[0].provider_account_id):
        raise SettlementError('百分位分账的原陪玩与单陪订单不一致')
    from .precise_addon import _mixed_deposit_debits, amounts_for_order, team_addons_supported, verified_credits
    from .staff_grab_funding import marked, personal_commission, verified_shortfall, verify_personal_shares, verify_winning_team
    if personal_commission(order):
        verify_personal_shares(order, assignments, verify_segments=True)
    from .staff_grab_level_commission import applies as uses_levels, verify_shares as verify_levels
    if uses_levels(order):
        verify_levels(order, assignments, verify_segments=True)
    team_addons = team_addons_supported(order, plan)
    staff_team = count == 2 and marked(order)
    if staff_team:
        try:
            verify_winning_team(order)
        except ValidationError as exc:
            raise SettlementError('客服双陪的原胜出队伍及席位待核对') from exc
        if not team_addons and order.addon_intents.filter(payment__isnull=False).exists():
            raise SettlementError('客服双陪混合主单的加购分账待核对')
    if team_period_end is not None and not (team_addons or staff_team):
        raise SettlementError('逐席费用须核对原双陪结算')
    addon = amounts_for_order(order, plan, mixed_refund_cutoff=mixed_refund_cutoff, team_period_end=team_period_end)
    main_deduction = addon.main_deduction if addon else 0
    zero_addon_refund_id = addon.zero_main_refund_id if addon else None
    posted = [share for share in shares.values() if share.posted_at]
    finalize_in_scope = True
    if team_period_end is not None:
        from wallet.models import SettlementClockEvidence

        clocks = SettlementClockEvidence.objects.filter(order=order, observed_at__lt=team_period_end)
        observed_shares = set(clocks.filter(subject_type='PRECISE_SHARE', operation='PERSON').values_list('subject_id', flat=True))
        if observed_shares - {share.pk for share in shares.values()}:
            raise SettlementError('双陪报告期间有未知的逐席结算回执')
        posted = [share for share in shares.values() if share.pk in observed_shares or _before_cutoff(
            team_period_end, share.posted_at, share.assignment.settled_at,
            share.income_transaction.created_at if share.income_transaction_id else None)]
        if any(not _before_cutoff(team_period_end, share.posted_at) for share in posted):
            raise SettlementError('双陪逐席结算与实际到账跨报告截止')
        finalize_in_scope = (clocks.filter(subject_type='PRECISE_ORDER', subject_id=plan.pk, operation='FINALIZE').exists()
            or _before_cutoff(team_period_end, plan.finalized_at, order.settled_at,
                              plan.shop_transaction.created_at if plan.shop_transaction_id else None))
        if finalize_in_scope and not _before_cutoff(team_period_end, plan.finalized_at):
            raise SettlementError('双陪主单结算与实际到账跨报告截止')
    posted_ids = {share.pk for share in posted}
    if clock or posted:
        clock = require_clock(clock)
        if refund_credit_at and refund_credit_at > clock.at:
            raise SettlementError('提前完成的实际返款晚于结算时钟')
        from .service_settlement import legacy_report_clock_chain_enabled, verify_legacy_service_reports
        if not legacy_report_clock_chain_enabled(order):
            raise SettlementError('百分位分账的原报单结算时钟待核对')
        provider_ids = None if team_period_end is None else {share.provider_id for share in posted}
        verify_legacy_service_reports(order, clock, require_approved=False, provider_ids=provider_ids)
    if posted:
        from engagement.confirmation import aftersale_deadline
        deadline = aftersale_deadline(order)
        if not deadline or order.service_freeze_hours is None:
            raise SettlementError('百分位分账的原收益时限待核对')
        reports = {report.provider_id: report for report in order.provider_reports.filter(
            status=ProviderReport.Status.APPROVED, provider_id__in=[share.provider_id for share in posted])}
    income_cycles = {}
    fixed_order = any(share.commission_type == 'FIXED' for share in shares.values())
    for row in assignments:
        share = shares[row.pk]
        in_scope = team_period_end is None or share.pk in posted_ids
        base = (price_terms['original_coin_hundredths'] if discounted else
                convert_coin_units(row.settlement_base, LEGACY_COIN_UNITS, units))
        fixed = convert_coin_units(row.commission_fixed, LEGACY_COIN_UNITS, units) if row.commission_type == 'FIXED' else 0
        provider_income = (price_terms['provider_coin_hundredths'] if price_terms else
                           compute_provider_income(base, share.commission_type, share.commission_rate, fixed))
        if (row.released_at or row.commission_type != share.commission_type or row.settlement_base * count != order.amount
                or (row.provider_id, row.provider_account_id, row.provider_business_cycle, row.commission_rate, base)
                != (share.provider_id, share.provider_account_id, share.provider_business_cycle, share.commission_rate,
                    share.settlement_base)
                or share.commission_fixed != fixed
                or share.provider_income != provider_income
                or (in_scope and row.settled_at != share.posted_at)):
            raise SettlementError('百分位分账与原陪玩席位或抽成不一致')
        if share.commission_type == 'FIXED':
            from .fixed_wallet_commission import verify_default_sources, verify_rule
            verify_rule(order, row, share, payment)
            if returned or main_deduction or plan.shop_income != fixed:
                raise SettlementError('固定抽成百分位分账的原店铺应收待核对')
            if order.funding_terms is None and not waiver:
                verify_default_sources(order, payment)
        if not in_scope:
            continue
        tx = share.income_transaction
        if share.posted_at:
            report = reports.get(share.provider_id)
            if (not report or not report.submitted_at or not report.audited_at
                    or share.posted_at < max(deadline, report.submitted_at + timedelta(hours=order.service_freeze_hours),
                                             report.audited_at, payment.created_at, refund_credit_at or payment.created_at)):
                raise SettlementError('百分位分账时间早于原付款、实际退款、售后期限或报单成熟时间')
            verify_clock(order, 'PRECISE_SHARE', share.pk, 'PERSON', share.posted_at, clock)
        share._verified_completion_refund = returned
        if waiver:
            share._verified_waiver_pending_deduction = waiver.deducted_pending
        zero_waiver_id = waiver.zero_income_refund.pk if (
            waiver and waiver.zero_income_refund and share.posted_at) else None
        if share.zero_waiver_refund_id != zero_waiver_id:
            raise SettlementError('部分免单后的零收益结算缺少原退款凭证')
        if share.zero_completion_refund_id != (zero_refund_id if share.posted_at else None):
            raise SettlementError('退清后的零收益结算缺少原退款凭证')
        if share.zero_addon_refund_id != (zero_addon_refund_id if share.posted_at else None):
            raise SettlementError('加购承担后的零收益结算缺少原退款凭证')
        provider_income = share.current_income - main_deduction
        if provider_income < 0:
            raise SettlementError('订单退差额超过原陪玩收益')
        if share.posted_at and provider_income:
            if (not _valid_credit(tx, order_id=order.pk, amount=provider_income,
                    kind=Transaction.TxType.INCOME, units=units)
                    or tx.wallet.account_id != share.provider_account_id or tx.wallet.user_id != share.provider_id):
                raise SettlementError('已入账陪玩收益流水待核对')
            income_cycles[tx.pk] = share.provider_business_cycle
            if waiver and waiver.prior_execution_id and tx.created_at != share.posted_at:
                raise SettlementError('普通退款续免后的陪玩到账时间与原结算时钟不符')
            if (commissioned_completion or discounted or waiver) and tx.created_at < share.posted_at:
                raise SettlementError('陪玩收益实际到账早于成熟时点')
            if fixed_order:
                from wallet.models import PreciseEarningsDeposit, RefundDepositIncomeApplication
                if (tx.created_at < share.posted_at
                        or RefundDepositIncomeApplication.objects.filter(source_transaction=tx).exists()
                        or PreciseEarningsDeposit.objects.filter(income_transaction=tx).exists()):
                    raise SettlementError('固定抽成的实际收益存在未核对的押金扣款')
        elif tx:
            raise SettlementError('未入账或零额席位不应关联收益流水')
    from wallet.precise_earnings_deposit import verify_order_deposits
    verified_addon_debits = set()
    later_addon_debits = ()
    if addon and not team_addons:
        cash_refund_payments = [line.payment.pk for line in addon.lines
                                if addon.store_funding_required is not None or line.payment.intent.gift or line.payment.intent.compensation]
        if cash_refund_payments:
            from wallet.models import RefundDepositDeficit

            verified_addon_debits = set(RefundDepositDeficit.objects.filter(
                addon_refund__payment_id__in=cash_refund_payments, source_kind='DIRECT').values_list('source_store_transaction_id', flat=True))
            if mixed_refund_cutoff is not None:
                later_addon_debits = _mixed_deposit_debits().filter(order_id=order.pk, created_at__gt=mixed_refund_cutoff
                    ).exclude(pk__in=verified_addon_debits).values('pk')
    try:
        refund_debits = verified_addon_debits | (waiver.deposit_debit_ids if waiver else set())
        verify_order_deposits(order, income_cycles=income_cycles, verified_addon_debits=refund_debits,
                              later_addon_debits=later_addon_debits, before=team_period_end)
    except ValueError as exc:
        raise SettlementError(str(exc)) from exc
    retained_shop = shop_amount(plan, shares)
    shortfall = price_terms.get(SHORTFALL_KEY, 0) if price_terms else 0
    principal = _principal_available(order, payment, paid)
    if marked(order):
        shortfall = verified_shortfall(order, plan, shares=shares.values(), principal=principal)
    if (sum(share.current_income for share in shares.values()) + retained_shop + returned
            + (waiver.refunded if waiver else 0) != principal + shortfall + (waiver.recovered if waiver else 0)):
        raise SettlementError('百分位陪玩及门店分账与原付款不一致')
    shop_income = retained_shop + (addon.main_shop_credit if addon else 0)
    credits = set(income_cycles)
    finalized_at = plan.finalized_at if finalize_in_scope else None
    tx = plan.shop_transaction if finalize_in_scope else None
    if finalize_in_scope and (finalized_at != order.settled_at or (finalized_at and len(posted) != len(shares))):
        raise SettlementError('百分位分账终态待核对')
    if plan.zero_completion_refund_id != (zero_refund_id if plan.finalized_at else None):
        raise SettlementError('退清后的门店零收益结算缺少原退款凭证')
    if plan.finalized_hourly_shop_income != (retained_shop if commissioned_hourly and plan.finalized_at else None):
        raise SettlementError('预约小时单门店保留额与成熟凭证不一致')
    funded_addon = addon and (shortfall or addon.store_funding_required is not None)
    if plan.finalized_addon_shop_income != (shop_income if funded_addon and plan.finalized_at else None):
        raise SettlementError('补资主单的加购退款与门店最终收益不一致')
    if plan.finalized_handoff_id != (revisions[-1].handoff_id if revisions and plan.finalized_at else None):
        raise SettlementError('百分位最终分账的改派版本待核对')
    if finalized_at:
        if finalized_at < max(row.posted_at for row in posted):
            raise SettlementError('百分位整单分账时间早于逐席入账')
        verify_clock(order, 'PRECISE_ORDER', plan.pk, 'FINALIZE', finalized_at, clock)
    if (shortfall or funded_addon) and posted:
        require_verified_posting(order, cutoff=min(share.posted_at for share in posted))
    if finalized_at and shop_income:
        if (not _valid_credit(tx, order_id=order.pk, amount=shop_income, kind=Transaction.TxType.SHOP_INCOME, units=units)
                or tx.wallet.account_id or not tx.wallet.user_id or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or ((fixed_order or commissioned_completion or discounted or waiver) and tx.created_at < plan.finalized_at)):
            raise SettlementError('已入账门店收益流水待核对')
        if waiver and waiver.prior_execution_id and tx.created_at != finalized_at:
            raise SettlementError('普通退款续免后的门店到账时间与原结算时钟不符')
        credits.add(tx.pk)
    elif tx:
        raise SettlementError('未入账或零额门店收益不应关联流水')
    addon_credits = verified_credits(order, plan, addon, shares, team_period_end=team_period_end)
    if credits & addon_credits:
        raise SettlementError('加购与主单收益不能引用同一笔实际入账')
    credits.update(addon_credits)
    income = movements.filter(
        tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
    observed = set(income.values_list('pk', flat=True))
    if observed != credits:
        raise SettlementError('百分位分账存在未核对收益流水')
    if fixed_order and set(order.transactions.filter(status=Transaction.Status.SUCCESS).values_list('pk', flat=True)) != (
            {payment.pk, *credits} | (waiver.transaction_ids if waiver else set())):
        raise SettlementError('固定抽成订单存在未核对流水')
    return shares


def assignment_precedes_deposit_gap(plan, share, gap):
    """Prove the original buyer-selected seat was already funded when the gap arose."""
    from .models import OrderStatusLog

    order, assignment = plan.order, share.assignment
    if (share.version != 0 or share.handoff_id or share.transfer_event_id
            or order.required_provider_count != 1 or order.funding_terms is not None
            or hasattr(order, 'reservation') or share.commission_type != 'PERCENT' or assignment.released_at
            or (gap.account_id, gap.account_business_cycle) != (share.provider_account_id, share.provider_business_cycle)
            or plan.payment_id >= gap.source_store_transaction_id
            or max(plan.payment.created_at, assignment.created_at) >= gap.created_at):
        return False
    return order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN, operator_account_id=order.customer_account_id,
        from_status=order.Status.PENDING, to_status=order.Status.GRABBED, reason='老板指定陪玩',
        created_at__lt=gap.created_at).count() == 1


def _verified_zero_addon_deposit(addon, share, profile, wallet, gaps, *, clock):
    if (not gaps or not addon or addon.provider or share.current_income != addon.main_deduction
            or share.commission_type != 'PERCENT' or profile.deposit_mode != 'CASH'):
        return False
    cash_refund_payments = {line.payment.pk for line in addon.lines
                            if addon.store_funding_required is not None or line.payment.intent.gift or line.payment.intent.compensation}
    from .precise_addon import uses_cash_deposit
    if any((gap.profile_id, gap.account_id, gap.account_business_cycle, gap.source_kind)
           != (profile.pk, share.provider_account_id, share.provider_business_cycle, 'DIRECT')
           or not gap.addon_refund_id or gap.addon_refund.payment_id not in cash_refund_payments
           or not uses_cash_deposit(gap.addon_refund.proposal.precise_pending_plan) for gap in gaps):
        return False
    shortfall = convert_coin_units(profile.effective_deposit_required, LEGACY_COIN_UNITS,
                                   COIN_HUNDREDTHS) - profile.deposit_paid_hundredths
    if sum(gap.remaining_hundredths for gap in gaps) < shortfall:
        return False
    from wallet.cash_deposits import verify_cash_deposit_balance

    try:
        verify_cash_deposit_balance(profile, wallet, get_platform_wallet(for_update=True), now=clock.at)
    except ValueError as exc:
        raise SettlementError(str(exc)) from exc
    return True


def lock_recipients(plan, shares, profiles, *, clock, allow_cash_recovery=False, addon=None, waiver=None):
    from wallet.models import RefundDepositRecoveryPermit
    from wallet.refund_deposit import enabled as deficit_enabled
    from wallet.refund_recovery_order import tracking_enabled

    pending = sorted((share for share in shares.values() if not share.posted_at), key=lambda row: row.provider_account_id)
    limit = coin_amount_limit(plan.coin_units_per_coin)
    order = plan.order
    cash_recovery = (allow_cash_recovery and deficit_enabled() and tracking_enabled() and len(shares) == 1
                     and order.funding_terms is None and not hasattr(order, 'reservation'))
    recovery_accounts = set()
    for share in pending:
        account = share.provider_account
        profile = profiles.get(share.provider_id)
        if (not account.is_active or not account.license_membership_active or account.business_cycle != share.provider_business_cycle
                or not profile or profile.account_id != share.provider_account_id):
            raise SettlementError('陪玩钱包、押金或业务周期待核对')
        wallet = get_wallet(account_id=account.pk, user_id=share.provider_id, for_update=True, create=False)
        addon_income = sum(line.provider for line in addon.lines if line.payment.intent.provider_id == account.pk) if addon else 0
        if (not wallet or not wallet.is_active or wallet.coin_units_per_coin != plan.coin_units_per_coin
                or wallet.balance + share.current_income + addon_income > limit):
            raise SettlementError('陪玩钱包单位或余额范围待核对')
        gaps = RefundDepositDeficit.objects.filter(Q(account=account) | Q(profile=profile), remaining__gt=0)
        if gaps.exists():
            current_gaps = list(gaps.select_for_update().order_by('created_at', 'pk'))
            if (waiver and waiver.zero_income_refund and share.current_income == 0
                    and profile.deposit_mode == 'CASH'
                    and all((gap.profile_id, gap.account_id, gap.account_business_cycle)
                            == (profile.pk, share.provider_account_id, share.provider_business_cycle)
                            and gap.source_store_transaction_id in waiver.deposit_debit_ids for gap in current_gaps)):
                from wallet.cash_deposits import verify_cash_deposit_balance
                try:
                    verify_cash_deposit_balance(profile, wallet, get_platform_wallet(for_update=True), now=clock.at)
                except ValueError as exc:
                    raise SettlementError(str(exc)) from exc
                continue  # The original waiver proof shows no remaining income to recover.
            if _verified_zero_addon_deposit(addon, share, profile, wallet, current_gaps, clock=clock):
                recovery_accounts.add(account.pk)
                continue  # This order has no earnings to consume a recovery permit.
            if not cash_recovery or share.commission_type != 'PERCENT' or profile.deposit_mode != 'CASH':
                raise SettlementError('陪玩钱包、押金或业务周期待核对')
            current_permits = list(RefundDepositRecoveryPermit.objects.select_for_update().filter(
                Q(profile=profile) | Q(account=account), closed_at__isnull=True).order_by('pk'))
            shortfall = convert_coin_units(profile.effective_deposit_required, LEGACY_COIN_UNITS,
                                           COIN_HUNDREDTHS) - profile.deposit_paid_hundredths
            permitted = bool(current_permits and current_permits[0].order_id == order.pk)
            if (len(current_permits) > 1 or current_permits and
                    (current_permits[0].profile_id, current_permits[0].account_id) != (profile.pk, account.pk)
                    or any((gap.profile_id, gap.account_id, gap.account_business_cycle, gap.source_kind)
                           != (profile.pk, account.pk, share.provider_business_cycle, 'DIRECT') for gap in current_gaps)
                    or (not permitted and not all(assignment_precedes_deposit_gap(plan, share, gap) for gap in current_gaps))
                    or sum(gap.remaining_hundredths for gap in current_gaps) < shortfall):
                raise SettlementError('陪玩原补差接单凭证或实际缺口待核对')
            from wallet.refund_priority import cash_gap_service_is_first
            try:
                first = cash_gap_service_is_first(order, share, current_gaps,
                                                  current_permits[0].order_id if current_permits else None, clock)
            except ValidationError as exc:
                raise SettlementError(str(exc.detail[0])) from exc
            if not first:
                return None
            recovery_accounts.add(account.pk)
        if uses_precise_funding(plan.order) and profile.deposit_mode != 'CASH':
            raise SettlementError('选择式资金订单的陪玩现金押金状态已变化，待核对')
        if share.commission_type == 'FIXED':
            from wallet.deposit_amounts import precise_cash_deposit_ready
            if not precise_cash_deposit_ready(profile):
                raise SettlementError('固定抽成的陪玩现金押金或退款补差待核对')
        if profile.deposit_mode == 'EARNINGS':
            if RefundDepositRecoveryPermit.objects.filter(
                    profile=profile, closed_at__isnull=True).exists():
                raise SettlementError('收益抵扣押金的原席位或补差待核对')
        elif profile.deposit_mode != 'CASH' or (account.pk not in recovery_accounts
                                                and profile.deposit_paid < profile.effective_deposit_required):
            raise SettlementError('陪玩押金待核对')
    shop = get_platform_wallet(for_update=True)
    if not shop.is_active or shop.coin_units_per_coin != plan.coin_units_per_coin or shop.balance + shop_amount(plan, shares) > limit:
        raise SettlementError('门店钱包单位或余额范围待核对')
    return recovery_accounts


from .verify_memo import scoped_call as _scoped_call  # noqa: E402

verify_plan = _scoped_call(verify_plan)
