"""Release eligible service shares after overlapping order/report clocks.

The caller holds the order row in a tenant-routed atomic transaction.  The
order remains open for settlement until every required share is posted; the
inviter and shop portions are posted once in the same final transaction.
"""
from contextlib import nullcontext

from django.conf import settings
from django.db.models import Q

from club_accounts.models import LegacyAccountMap
from users.models import EscortProfile
from wallet.models import ProviderReport, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import get_wallet
from wallet.settlement_clocks import (
    ClockConflict, clock_scope, receipt as clock_receipt, record as record_clock, require_clock,
    sample, validate_receipt,
)
from .report_eligibility import missing_report_evidence, settlement_wait_reason
from .payment_policy import isolated_split
from .reservation_pricing import HOURLY_UNITS
from .wallet_split import verify_wallet_split
from .order_funds import OrderFunds
from .settlement import SettlementError, assert_order_conserved, compute_split


def supports_partial_service_settlement(order):
    if order.is_gift_snapshot or order.service_clock_version is None:
        return False
    # Existing zero-payment safety-box subsidy accounting uses a separate
    # funding protocol and must not be bypassed by the ordinary paid path.
    if getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
        from .models import OrderPlatformSubsidy
        if OrderPlatformSubsidy.objects.filter(order=order).exists():
            return False
    return True


def legacy_report_clock_chain_enabled(order):
    """Only the ordinary versioned service path uses legacy report receipts."""
    from engagement.selected_funding_precision import uses_precise_funding
    if (not supports_partial_service_settlement(order) or (order.funding_terms is not None and not uses_precise_funding(order))
            or order.source_order_id):
        return False
    if order.refund_records.exists():
        from .models import NegotiationExecution
        from .early_completion_hours import applied_dual_hourly_refund
        from .early_completion_returns import has_posted_return
        from .main_order_waiver import has_partial_waivers
        supported_return = (applied_dual_hourly_refund(order) or has_posted_return(order) or has_partial_waivers(order))
        if not supported_return and not NegotiationExecution.objects.filter(
                Q(proposal__precise_basis__commissioned_full_refund__isnull=False)
                | Q(proposal__precise_basis__partial_refund__isnull=False), refund__order=order,
                refund__recovered_coin_units_per_coin=COIN_HUNDREDTHS).exists():
            return False
    from .models import OrderOriginalShareTransfer, OrderPlatformSubsidy, OrderSegmentSettlementManifest
    from .direct_payment_models import DirectPaymentIntent
    from .points_service_payment import needs_integrated_processing

    other_paths = [query.order_by().values_list('pk') for query in (
        OrderPlatformSubsidy.objects.filter(order=order),
        OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order),
        OrderSegmentSettlementManifest.objects.filter(order=order),
        DirectPaymentIntent.objects.filter(order=order))]
    return not (other_paths[0].union(*other_paths[1:], all=True).exists() or needs_integrated_processing(order))


# The receipt key is global across tables. Encode the report and review round
# instead of colliding with raw segment-submission IDs. Rejected reviews use a
# separate outcome namespace, so flipping status cannot invent an approval.
_LEGACY_REPORT_BASE = 1 << 62
_LEGACY_REPORT_REJECT_OFFSET = 1 << 61
_LEGACY_REPORT_ROUND_STRIDE = 1024
_LEGACY_REPORT_MAX_ID = (1 << 63) - 1


def _legacy_report_bounds(report_id):
    if type(report_id) is not int or report_id < 1:
        raise ClockConflict('旧报单时钟主体编号无效')
    start = _LEGACY_REPORT_BASE + report_id * _LEGACY_REPORT_ROUND_STRIDE
    if start + _LEGACY_REPORT_ROUND_STRIDE - 1 + _LEGACY_REPORT_REJECT_OFFSET > _LEGACY_REPORT_MAX_ID:
        raise ClockConflict('旧报单时钟主体编号超出可核对范围')
    return start


def _legacy_report_subject_id(report_id, round_id):
    start = _legacy_report_bounds(report_id)
    if type(round_id) is not int or not 1 <= round_id < _LEGACY_REPORT_ROUND_STRIDE:
        raise ClockConflict('旧报单轮次超出可核对范围')
    return start + round_id


def _legacy_report_latest_receipt(order, report_id, operation):
    from wallet.models import SettlementClockEvidence
    start = _legacy_report_bounds(report_id)
    return SettlementClockEvidence.objects.filter(
        order=order, subject_type='SUBMISSION', operation=operation,
        subject_id__gt=start, subject_id__lt=start + _LEGACY_REPORT_ROUND_STRIDE,
    ).order_by('-subject_id').first()


def legacy_report_next_subject_id(order, report_id):
    latest = _legacy_report_latest_receipt(order, report_id, 'SUBMIT')
    start = _legacy_report_bounds(report_id)
    round_id = 0 if latest is None else latest.subject_id - start
    return _legacy_report_subject_id(report_id, round_id + 1)


def verify_legacy_report_submission(order, report, clock):
    clock = require_clock(clock)
    latest = _legacy_report_latest_receipt(order, report.pk, 'SUBMIT')
    if (report.order_id != order.pk or not report.submitted_at or latest is None
            or latest.observed_at != report.submitted_at):
        raise ClockConflict('旧报单原提交回执缺失或时间已变化')
    validate_receipt(latest.clock_evidence, latest.observed_at, clock)
    return latest.subject_id


def legacy_report_review_subject_id(order, report, clock, *, approved):
    subject_id = verify_legacy_report_submission(order, report, clock)
    return subject_id if approved else subject_id + _LEGACY_REPORT_REJECT_OFFSET


def _verify_legacy_report_review(order, report, clock):
    subject_id = verify_legacy_report_submission(order, report, clock)
    if (report.status != ProviderReport.Status.APPROVED or not report.audited_at
            or not (report.auditor_id or report.auditor_account_id)
            or report.audited_at < report.submitted_at):
        raise ClockConflict('旧报单原审核事实不完整')
    review = clock_receipt(order, 'SUBMISSION', subject_id, 'REVIEW')
    if review is None or review.observed_at != report.audited_at:
        raise ClockConflict('旧报单原审核通过回执缺失或时间已变化')
    validate_receipt(review.clock_evidence, review.observed_at, clock)


def verify_legacy_service_reports(order, clock, *, require_approved, provider_ids=None, require_chain=False,
                                  funds=None):
    """Verify current report rounds and their original provider economics."""
    if not legacy_report_clock_chain_enabled(order):
        if require_chain:
            raise SettlementError('双陪小时单报单时钟凭证待核对')
        return
    clock = require_clock(clock)
    from .services import required_report_providers
    funds = funds or OrderFunds(order)
    required = required_report_providers(order, rows=funds.providers)
    if provider_ids is not None:
        if not provider_ids <= set(required):
            raise SettlementError('旧报单陪玩不属于本订单')
        required = provider_ids
    reports = [report for report in funds.reports if report.provider_id in required]
    by_provider = {}
    for report in reports:
        if report.provider_id in by_provider:
            raise SettlementError('旧报单陪玩身份重复，需人工核对')
        by_provider[report.provider_id] = report
    assignments = {row.provider_id: row for row in funds.providers}
    settled_ids = {row.provider_id for row in funds.providers if row.settled_at}
    for user_id in required:
        report = by_provider.get(user_id)
        if report is None or report.status != ProviderReport.Status.APPROVED:
            if require_approved or user_id in settled_ids:
                raise SettlementError('旧报单审核状态与原结算事实不一致')
            continue
        _verify_legacy_report_review(order, report, clock)
        assignment = assignments.get(user_id)
        if assignment is not None:
            expected = (assignment.provider_account_id, assignment.settlement_base,
                        assignment.provider_income, assignment.commission_rate)
        elif not assignments and order.provider_id == user_id and order.required_provider_count == 1:
            expected = (order.provider_account_id, order.amount, order.provider_income, order.commission_rate)
        else:
            raise SettlementError('旧报单陪玩不属于本订单')
        actual = (report.provider_account_id, report.amount, report.payout_amount, report.commission_rate)
        if report.order_id != order.pk or actual != expected:
            raise SettlementError('旧报单订单、陪玩或金额与原份额不一致')


def settle_due_service_shares(order, *, operator=None, operator_account=None, trace_id=None):
    from .points_service_payment import needs_integrated_processing
    from .early_completion_hours import early_hourly_return_mode, all_paid_addons_refunded
    mode = early_hourly_return_mode(order)
    if needs_integrated_processing(order) and mode != 'LEGACY_POINTS':
        raise SettlementError('积分订单收益结算尚未开放，请联系客服核对')
    if (mode and order.addon_intents.filter(payment__isnull=False).exists()
            and not all_paid_addons_refunded(order)):
        raise SettlementError('提前完成小时单存在未退款加购，须先核对加购结算')
    from stores.db import transaction
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('服务收益结算必须在门店业务事务内执行')
    from engagement.confirmation import aftersale_wait_elapsed
    from wallet.income import hold_provider_income
    from wallet.notifier import notify_wallet_update
    from .financial_lock import lock_order_money
    from .services import _credit_wallet, finish_provider_settlement
    from common.logging_utils import new_trace_id, log_money_event
    from wallet.store_card_payment import is_card_principal_order, lock_existing_order_card

    if order.settled_at:
        return []
    from .early_completion_hours import applied_dual_hourly_refund, dual_hourly_fee_basis, verify_dual_hourly_refund
    from .early_completion_returns import has_posted_return
    from .main_order_waiver import has_partial_waivers, has_pending_waiver, verify_partial_waivers
    dual_refund = applied_dual_hourly_refund(order)
    if not dual_refund:
        clock = require_clock()
        if not aftersale_wait_elapsed(order, clock=clock):
            return []
    completion_return = (order.payment_status in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED)
                         and has_posted_return(order))
    partial_waiver = order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED and has_partial_waivers(order)
    if (order.status != order.Status.COMPLETED or (order.payment_status != order.PaymentStatus.PAID
            and not (completion_return or dual_refund or partial_waiver))):
        return []
    if (order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.service_deposit_percent is None or not 0 <= order.service_deposit_percent <= 100):
        raise SettlementError('订单结算时限或押金比例快照待核对')
    if not order.customer_account_id:
        raise SettlementError('订单缺少老板业务账号，请先核对')
    lock_order_money()
    if dual_refund:
        # The report audit keeps its own observation. Money and fee timing
        # must reflect when this transaction could actually settle the shares.
        clock = sample(fresh=True)
        if not aftersale_wait_elapsed(order, clock=clock):
            return []
    from .precise_discount_funding import uses_precise_allocations, verified_capacity_locked
    from .points_funding_plan import PointsFundingPlanError
    from rest_framework.exceptions import ValidationError
    from django.core.exceptions import ObjectDoesNotExist, MultipleObjectsReturned
    waiver = None
    if partial_waiver:
        if has_pending_waiver(order):
            return []
        try:
            waiver = verify_partial_waivers(order)
        except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
            raise SettlementError('主单部分免单资金待核对') from exc
    store_funding = None
    if uses_precise_allocations(order):
        try:
            store_funding = verified_capacity_locked(order, cutoff=clock.at)
        except (PointsFundingPlanError, ValidationError) as exc:
            raise SettlementError('百分位订单的补资手续待核对') from exc
    card_order = is_card_principal_order(order)
    if card_order:
        from .addon_settlement import has_paid_addons
        from .models import OrderOriginalShareTransfer
        if (order.source_order_id or order.is_gift_snapshot or order.funding_terms is not None
                or order.consumption_confirmed_at or order.refund_records.exists() or has_paid_addons(order)
                or order.funding_allocations.exists()
                or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
            raise SettlementError('店存卡订单的收益与原扣款须另行核对')
        try:
            card_payment, _ = lock_existing_order_card(order)
        except ValueError as exc:
            raise SettlementError(str(exc)) from exc
        units = LEGACY_COIN_UNITS
    else:
        customer_wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id, for_update=True)
        payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
                                                   reversal_of__isnull=True).order_by('pk'))
        if (len(payments) != 1 or payments[0].wallet_id != customer_wallet.pk
                or payments[0].amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, payments[0].coin_units_per_coin)
                or payments[0].balance_after != payments[0].balance_before + payments[0].amount
                or payments[0].reversals.exists()):
            raise SettlementError('订单付款流水不完整，请先核对')
        units = payments[0].coin_units_per_coin
    if not (completion_return or dual_refund or waiver) and order.refund_records.exists():
        raise SettlementError('退款后的服务收益须先核对，暂不能自动结算')
    dual_evidence = verify_dual_hourly_refund(order, dual_refund) if dual_refund else None
    retained_income = {}
    if dual_evidence:
        split = dual_evidence.settlement
        retained_income = {split.affected_provider_account_id: split.affected_provider_income,
                           split.other_provider_account_id: split.other_provider_income}

    funds = OrderFunds(order, lock_providers=True)
    rows = funds.providers
    if card_order:
        from .store_card_handoff import verified_card_service_assignment

        rows = [verified_card_service_assignment(order, card_payment, rows)]
        split = compute_split(order.original_amount, order.commission_rate)
        if (order.commission_type != 'PERCENT'
                or rows[0].commission_type != 'PERCENT' or rows[0].commission_rate != order.commission_rate
                or (rows[0].provider_id, rows[0].provider_account_id) != (order.provider_id, order.provider_account_id)
                or (order.provider_income, order.shop_income) != (split.provider_income, order.amount - split.provider_income)
                or order.inviter_commission):
            raise SettlementError('店存卡原价和单陪分账快照待核对')
    if rows:
        relevant = [row for row in rows if row.settlement_base > 0 or not row.released_at]
        if not relevant or any(not row.provider_id for row in relevant):
            raise SettlementError('订单陪玩份额或身份待核对')
        participants = [(row, row.provider_id, row.provider_account_id, row.provider_income) for row in relevant]
    elif order.provider_id and order.required_provider_count == 1:
        participants = [(None, order.provider_id, order.provider_account_id, order.provider_income)]
    else:
        raise SettlementError('订单陪玩份额待核对')
    if dual_evidence:
        participants.sort(key=lambda participant: participant[2])

    from .precise_settlement_models import OrderPreciseSettlement
    precision = OrderPreciseSettlement.objects.select_for_update().filter(order=order).first()
    if card_order and precision:
        raise SettlementError('店存卡原付款与百分位钱包分账冲突，请先核对')
    precise_shares = {}
    addon = None
    legacy_wallet_conversion = False
    if precision or units != LEGACY_COIN_UNITS:
        if not precision or precision.payment_id != payments[0].pk or precision.coin_units_per_coin != units:
            raise SettlementError('订单缺少原百分位分账凭证，请先核对')
        # The funding check can cache the plan before it is locked and finalized.
        order.precise_settlement = precision
        from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
        from .precise_settlement import shop_amount, verify_plan
        from engagement.selected_funding_precision import uses_precise_funding, verify_sources as verify_selected_sources
        try:
            if uses_precise_funding(order):
                verify_selected_sources(order, payments[0], lock=True)
            else:
                snapshot = verify_default_principal_posting(order, customer_wallet)
                sources = verified_sources(order, snapshot)
                if any(row.kind != 'PREPAID' or (row.refunded_amount and not completion_return and not waiver)
                       for row in sources):
                    raise ValidationError('百分位分账缺少完整原本金来源')
        except ValidationError as exc:
            raise SettlementError('百分位分账的原付款资金来源待核对') from exc
        precise_shares = verify_plan(order, precision, rows, clock=clock)
        if store_funding and not store_funding.fully_funded:
            return []
        from .precise_addon import amounts_for_order
        addon = amounts_for_order(order, precision)
    elif not dual_evidence and not card_order:
        from .precise_settlement import legacy_wallet_conversion_supported
        legacy_wallet_conversion = legacy_wallet_conversion_supported(order, rows)

    waiver_pending = waiver.deducted_pending if waiver else 0
    if waiver and not precision and (-payments[0].amount + waiver.recovered != waiver.refunded + sum(
            convert_coin_units(item[3], LEGACY_COIN_UNITS, units) for item in participants)
            - waiver_pending + convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, units)):
        raise SettlementError('主单部分免单后的收益和原资金金额不一致')

    main_deduction = addon.main_deduction if addon else 0
    planned = [item[3] for item in participants]
    if sum(planned) != order.provider_income or (rows and sum(item[0].settlement_base for item in participants) != order.amount):
        raise SettlementError('订单陪玩份额与订单快照不一致，请先核对')
    total = assert_order_conserved(order.amount, planned,
        order.inviter_commission if order.inviter_id or order.inviter_account_id else 0, order.shop_income)
    if total != order.amount:
        raise SettlementError('订单分账与实付不一致，请先核对')
    round_return_split = None
    points_hourly_early = False
    if completion_return and not precision and not dual_refund:
        if card_order or waiver or units != LEGACY_COIN_UNITS:
            raise SettlementError('原单提前完成退差仅支持十分位旧单，店卡或免单混合请先核对')
        if order.price_unit_snapshot == '局':
            from .precise_round_completion import posted_return
            posted = posted_return(order)
            if not posted:
                raise SettlementError('原局单提前完成退差记录待核对，暂不能自动结算')
            original, return_state = posted
            net_amount = order.amount - return_state['refund_amount']
            if not (0 <= net_amount < order.amount):
                raise SettlementError('按局提前完成退差后净额无效，请先核对')
            if (not payments or original.payment.pk != payments[0].pk
                    or original.payment.coin_units_per_coin != units or len(rows) != 1
                    or rows[0].pk != original.assignment.pk):
                raise SettlementError('按局提前完成退差与原资金批次或席位不一致，请先核对')
        elif order.price_unit_snapshot in HOURLY_UNITS:
            from .early_completion_hours import posted_return
            posted = posted_return(order)
            if not posted or posted[0].mode not in ('LEGACY', 'LEGACY_POINTS'):
                raise SettlementError('原小时单提前完成退差记录待核对，暂不能自动结算')
            original, return_state = posted
            points_hourly_early = posted[0].mode == 'LEGACY_POINTS'
            net_amount = return_state['retained_amount']
            if posted[0].mode == 'LEGACY_POINTS':
                deal = (order.original_amount - order.boss_discount - order.promo_discount
                        - order.coupon_discount)
                if not (0 <= net_amount < deal):
                    raise SettlementError('按小时提前完成退差后净额无效，请先核对')
            elif not (0 <= net_amount < order.amount):
                raise SettlementError('按小时提前完成退差后净额无效，请先核对')
            if (not payments or original.payment.pk != payments[0].pk
                    or original.payment.coin_units_per_coin != units or len(rows) != 1
                    or rows[0].pk != original.assignment.pk):
                raise SettlementError('按小时提前完成退差与原资金批次或席位不一致，请先核对')
        else:
            raise SettlementError('原单提前完成退差的计价单位待核对')
        round_return_split = compute_split(net_amount, order.commission_rate)
        if order.addon_intents.filter(payment__isnull=False).exists():
            from .addon_main_deduction import deductions_at
            addon_deductions = deductions_at(order)
            if any(account != original.assignment.provider_account_id for account in addon_deductions):
                raise SettlementError('按小时提前完成退差后的加购扣减归属待核对')
            addon_deduction = addon_deductions.get(original.assignment.provider_account_id, 0)
            if addon_deduction > round_return_split.provider_income:
                raise SettlementError('按小时提前完成退差后的加购扣减超额')
            if addon_deduction:
                from .settlement import OrderSplit
                round_return_split = OrderSplit(
                    round_return_split.commission_rate,
                    round_return_split.provider_income - addon_deduction,
                    round_return_split.inviter_commission,
                    round_return_split.shop_income + addon_deduction,
                    round_return_split.funding_required)
        retained_income[original.assignment.provider_account_id] = round_return_split.provider_income
    reports = {report.provider_id: report for report in funds.reports}
    if precision is None:
        verify_legacy_service_reports(order, clock, require_approved=False, require_chain=bool(dual_evidence), funds=funds)
    open_cases = list(order.aftersales.filter(status='OPEN'))
    now = clock.at
    eligible = []
    incomes = list(order.transactions.filter(tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
        remark=f'订单收入：{order.order_no}').select_related('wallet'))
    for row, user_id, account_id, amount in participants:
        report = reports.get(user_id)
        share = precise_shares.get(row.pk) if row else None
        posted_amount = (share.current_income - main_deduction if share
                         else retained_income.get(account_id, amount) - waiver_pending)
        if row and row.settled_at:
            # Existing partial credits must remain attributable before another
            # share can be paid or the order can be finalized.
            credits = [tx for tx in incomes if tx.wallet.user_id == user_id and tx.reversal_of_id is None]
            if account_id:
                mapped = LegacyAccountMap.objects.filter(legacy_user_id=user_id).values_list('account_id', flat=True).first()
                if mapped != account_id:
                    raise SettlementError('已结算陪玩账号归属待核对')
                credits = [tx for tx in credits if tx.wallet.account_id == account_id]
            if len(credits) != (1 if posted_amount else 0):
                raise SettlementError('已结算陪玩收益流水待核对')
            for credit in credits:
                credit_units = credit.coin_units_per_coin
                if ((credit_units != units and not legacy_wallet_conversion)
                        or credit.amount != convert_coin_units(posted_amount, units, credit_units)
                        or (dual_evidence and credit.created_at != row.settled_at)
                        or credit.balance_after != credit.balance_before + credit.amount or credit.reversals.exists()):
                    raise SettlementError('已结算陪玩收益流水待核对')
            continue
        if settlement_wait_reason(order, report, account_id=account_id, open_cases=open_cases, now=now):
            continue
        expected_report_amount = posted_amount if points_hourly_early else amount
        if (report.payout_amount != expected_report_amount
                or (report.provider_account_id and account_id != report.provider_account_id)
                or missing_report_evidence(report)):
            raise SettlementError('陪玩报单金额或履约凭证待核对')
        if any(tx.wallet.user_id == user_id for tx in incomes):
            raise SettlementError('该陪玩已有收入流水但结算状态不一致，请先核对')
        eligible.append((row, user_id, account_id, posted_amount))

    trace_id = trace_id or new_trace_id()
    ids = sorted({item[1] for item in (participants if precision and eligible else eligible)})
    profiles = {profile.user_id: profile for profile in EscortProfile.objects.select_for_update().filter(user_id__in=ids).order_by('user_id')}
    recovery_accounts = set()
    team_addons = bool(addon and len(precise_shares) == 2)
    if precision and (eligible or all(share.posted_at for share in precise_shares.values()) and not open_cases):
        from .precise_settlement import lock_recipients
        if completion_return and eligible:
            from .early_completion_hours import require_cash_deposit
            require_cash_deposit(rows[0], lock=True)
        recovery_accounts = lock_recipients(
            precision, precise_shares, profiles, clock=clock,
            allow_cash_recovery=not addon and not completion_return, addon=addon, waiver=waiver)
        if recovery_accounts is None:
            return []
        if addon:
            addon_accounts = {line.payment.intent.provider_id for line in addon.lines}
            for share in precise_shares.values():
                if share.provider_account_id not in addon_accounts or (team_addons and share.posted_at):
                    continue
                profile = profiles.get(share.provider_id)
                if (not profile or profile.deposit_mode != 'CASH' or (share.provider_account_id not in recovery_accounts
                        and profile.deposit_paid < profile.effective_deposit_required)):
                    raise SettlementError('百分位加购收益的现金押金待核对')
    settled_users, settled_accounts = [], []
    if round_return_split and eligible:
        from .early_completion_hours import require_cash_deposit
        require_cash_deposit(rows[0], lock=True)
    funded_addon = addon and addon.store_funding_required is not None
    posting_clock = clock if dual_evidence or round_return_split is not None or (
        precision and (precision.discount_terms is not None or funded_addon or store_funding or waiver)) else None
    completion_refund = dual_refund or (order.refund_records.get() if completion_return else None)
    zero_completion = completion_refund and order.payment_status == order.PaymentStatus.REFUNDED
    wallet_split = None
    from .referral import original as original_commission
    if (not card_order and not order.has_wallet_split and (order.inviter_id or order.inviter_account_id)
            and order.inviter_commission != original_commission(order, payment=payments[0])):
        raise SettlementError('推荐佣金与原分账不一致')
    if order.has_wallet_split:
        if precision or waiver or completion_return or len(payments) != 1 or len(participants) != 1:
            raise SettlementError('原分账后出现其他资金调整，须另行核对')
        wallet_split, _ = verify_wallet_split(funds, payments[0], writing=True)
    candidate = None
    if precision and eligible and not (addon or waiver or completion_return or open_cases or dual_evidence):
        candidate = isolated_split(order, precision, precise_shares)
    for row, user_id, account_id, posted_amount in eligible:
        if candidate:
            posted_amount = candidate['gross_by_account'][account_id]
        share = precise_shares.get(row.pk) if row else None
        profile = profiles.get(user_id)
        allow_conversion = bool(legacy_wallet_conversion and profile and profile.account_id == account_id
                                and profile.deposit_mode == 'CASH' and profile.deposit_paid >= profile.effective_deposit_required)
        income = _credit_wallet(order=order, amount=posted_amount, tx_type=Transaction.TxType.INCOME,
            remark=f'订单收入：{order.order_no}', event='order.settle.provider', trace_id=trace_id,
            user_id=user_id, account_id=account_id, coin_units_per_coin=units,
            allow_legacy_wallet_conversion=allow_conversion, posting_clock=posting_clock)
        if share and share.commission_type == 'FIXED':
            if income:
                transaction.on_commit(lambda wallet=income.wallet: notify_wallet_update(wallet), robust=True)
        else:
            hold_provider_income(income, profile=profile, hold_hours=0,
                deposit_percent=order.service_deposit_percent, apply_without_hold=True, now=posting_clock,
                allow_precise_earnings_deposit=share is not None and not completion_return,
                allow_precise_refund_deposit=account_id in recovery_accounts)
        if share:
            record_clock(order, 'PRECISE_SHARE', share.pk, 'PERSON', clock)
            share.income_transaction = income
            share.posted_at = now
            if zero_completion:
                share.zero_completion_refund = completion_refund
            if addon:
                share.zero_addon_refund_id = addon.zero_main_refund_id
            if waiver and share.provider_income and posted_amount == 0:
                share.zero_waiver_refund = waiver.zero_income_refund
            share.save(update_fields=['income_transaction', 'posted_at', 'zero_completion_refund',
                                      'zero_addon_refund', 'zero_waiver_refund'])
            if team_addons:
                from .platform_service_fee import record_team_addon_fee
                from .precise_addon import post_addon

                for line in addon.lines:
                    if line.payment.intent.provider_id == share.provider_account_id:
                        receipt = post_addon(order, precision, line, reports[user_id], trace_id, share=share,
                                             settled_at=now, multiple=len(addon.lines) > 1, posting_clock=clock)
                        record_team_addon_fee(order, receipt)
        if row:
            row.settled_at = now
            row.save(update_fields=['settled_at'])
            if not posted_amount and not zero_completion and not waiver:
                from wallet.refund_recovery_order import close_for_zero_service
                close_for_zero_service(profiles.get(user_id), row, now=clock)
        settled_users.append(user_id)
        if account_id:
            settled_accounts.append(account_id)
    if settled_users:
        finish_provider_settlement(order, settled_users, settled_accounts)

    # A single-provider legacy-shaped new order finalizes with its one credit;
    # otherwise all relevant participant rows must be settled before shop and
    # referral are posted. Each operation is protected by this same order lock.
    all_settled = not open_cases and (bool(eligible) if not rows else all(row.settled_at for row, _, _, _ in participants))
    if all_settled:
        from django.db.models import Q
        store_or_referral = order.transactions.filter(status=Transaction.Status.SUCCESS, reversal_of__isnull=True).filter(
                Q(tx_type=Transaction.TxType.SHOP_INCOME) |
                Q(tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}'))
        if team_addons:
            receipts = precision.addon_settlements.filter(shop_income_transaction__isnull=False)
            store_or_referral = store_or_referral.exclude(pk__in=receipts.values('shop_income_transaction_id'))
        if store_or_referral.exists():
            raise SettlementError('订单已有门店或推荐收益流水，请先核对')
        if order.inviter_id or order.inviter_account_id:
            inviter = _credit_wallet(order=order, amount=order.inviter_commission, tx_type=Transaction.TxType.INCOME,
                remark=f'推荐分佣：{order.order_no}', event='order.settle.inviter', trace_id=trace_id,
                verify_fee_at_close=True,
                user_id=order.inviter_id, account_id=order.inviter_account_id)
            if inviter:
                from .referral_evidence import record_referral_principal
                record_referral_principal(inviter)
                transaction.on_commit(lambda: notify_wallet_update(inviter.wallet))
        current_shop = shop_amount(precision, precise_shares) if precision else order.shop_income
        if round_return_split:
            current_shop = round_return_split.shop_income
        if dual_evidence:
            current_shop = dual_evidence.settlement.shop_income
        if candidate:
            current_shop = candidate['shop_posting']
        final_shop = current_shop + (addon.main_shop_credit if addon else 0)
        shop = _credit_wallet(order=order, amount=final_shop,
            tx_type=Transaction.TxType.SHOP_INCOME, remark=f'平台收入：{order.order_no}',
            event='order.settle.platform', trace_id=trace_id, platform=True, coin_units_per_coin=units,
            allow_legacy_wallet_conversion=legacy_wallet_conversion,
            posting_clock=posting_clock)
        if precision:
            record_clock(order, 'PRECISE_ORDER', precision.pk, 'FINALIZE', clock)
            precision.shop_transaction = shop
            precision.finalized_at = now
            precision.finalized_handoff_id = next((share.handoff_id for share in precise_shares.values() if share.handoff_id), None)
            from .early_completion_hours import is_hourly_refund
            if completion_refund and rows[0].commission_rate and is_hourly_refund(completion_refund):
                precision.finalized_hourly_shop_income = current_shop
            if store_funding and addon:
                precision.finalized_addon_shop_income = final_shop
            if zero_completion:
                precision.zero_completion_refund = completion_refund
            precision.save(update_fields=['shop_transaction', 'finalized_at', 'finalized_handoff',
                                          'finalized_hourly_shop_income', 'finalized_addon_shop_income', 'zero_completion_refund'])
        addon_settlements = []
        if addon and not team_addons:
            from .precise_addon import post_addon
            share = next(iter(precise_shares.values()))
            for line in addon.lines:
                addon_settlements.append(post_addon(order, precision, line, reports[share.provider_id], trace_id,
                    share=share, settled_at=now, multiple=len(addon.lines) > 1, posting_clock=clock if funded_addon else None))
        order.settled_at = now
        order.save(update_fields=['settled_at'])
        if precision and (posting_clock or any(share.commission_type == 'FIXED' for share in precise_shares.values())):
            verify_plan(order, precision, rows, clock=clock)
        if card_order:
            from .platform_service_fee_card import record_card_fee
            record_card_fee(order)
        else:
            from .platform_service_fee import record_at_settlement
            with clock_scope(clock) if dual_evidence else nullcontext():
                if dual_evidence:
                    dual_hourly_fee_basis(payments[0], now, dual_evidence.original_coin_hundredths, dual_refund)
                record_at_settlement(order, payments[0], clock.at, addon_settlements=addon_settlements,
                                     prior_refunds=waiver.refunds if waiver else ((completion_refund,) if completion_refund else ()))
        if order.inviter_commission and not (candidate or wallet_split or card_order):
            from .referral import verify_fee
            verify_fee(order, order.amount - (order.refunded_amount() if completion_refund or waiver else 0))
        if candidate or wallet_split:
            fee = order.platform_service_fees.filter(payment_id=payments[0].pk).first()
            expected_fee = wallet_split['fee'] if wallet_split else candidate['fees'][0]['amount']
            original = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            if (not fee or fee.status != 'ACCRUED' or fee.original_coin_hundredths != original
                    or fee.fee_coin_hundredths != expected_fee):
                raise SettlementError('实际平台费与冻结试算不符，隔离切换回滚')
        if candidate:
            precision.calculation_applied = True
            precision.save(update_fields=['calculation_applied'])
        log_values = dict(account_id=getattr(operator_account, 'pk', None),
            user_id=getattr(operator, 'pk', None), order_no=order.order_no, order_id=order.pk,
            amount=precision.paid_amount if precision else order.amount, coin_units_per_coin=units,
            trace_id=trace_id, operator_id=getattr(operator, 'pk', None),
            reason=f'providers={settled_users}')
        if precision or dual_evidence:
            transaction.on_commit(lambda: log_money_event('order.settle', **log_values), robust=True)
        else:
            log_money_event('order.settle', **log_values)
    return settled_users
