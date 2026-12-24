"""Ledger primitive for explicitly funded VIP safety-box provider shares.

This module is enabled only for the staged VIP safety-box settlement path.
"""
from django.conf import settings
from stores.db import transaction
from django.db.models import BigIntegerField, Case, CharField, Exists, F, OuterRef, Q, Value, When

from .financial_lock import lock_order_money
from .models import Order, OrderPlatformSubsidyShare
from .subsidy_wallet import (
    requires_native_subsidy, subsidy_amount_hundredths, subsidy_postings, verified_subsidy_wallet_pair,
)
from wallet.deposit_amounts import precise_cash_deposit_ready
from wallet.income import hold_provider_income
from wallet.models import Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit
from wallet.services import get_wallet
from wallet.settlement_clocks import (
    ClockConflict, clock_scope, receipt as clock_receipt, record as record_clock,
    require_clock, validate_receipt, verify as verify_clock,
)


def released_before_service(order, assignment):
    """Only skip a report when recorded timestamps prove no service occurred."""
    if (not order.created_at or not order.in_service_at or not assignment.created_at
            or not assignment.released_at or not order.completed_at
            or not (order.created_at <= assignment.created_at <= assignment.released_at
                    < order.in_service_at <= order.completed_at)):
        return False
    from .models import OrderParticipationSegment
    return not OrderParticipationSegment.objects.filter(
        attribution__order=order, provider_account_id=assignment.provider_account_id,
        started_at__isnull=False).exists()


def _aftersale_ready(order, assignment, *, now):
    if (order.status != Order.Status.COMPLETED or order.payment_status != Order.PaymentStatus.PAID
            or not order.completed_at or order.completed_at > now or order.service_clock_version is None
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.service_deposit_percent is None or not 0 <= order.service_deposit_percent <= 100):
        return False
    from datetime import timedelta
    if now < order.completed_at + timedelta(hours=order.service_aftersale_hours):
        return False
    from .aftersale_scope import applies_to
    if any(applies_to(case, assignment.provider_account_id) for case in order.aftersales.filter(status='OPEN')):
        return False
    return True


def _share_ready(order, assignment, *, now):
    """A subsidy is service income: honor the order and this person's clocks."""
    if not _aftersale_ready(order, assignment, now=now):
        return False
    from datetime import timedelta
    from wallet.models import ProviderReport
    report = ProviderReport.objects.filter(order=order, provider_id=assignment.provider_id,
        provider_account_id=assignment.provider_account_id).first()
    if (not report or report.status != ProviderReport.Status.APPROVED or not report.submitted_at
            or not report.audited_at or not (report.auditor_id or report.auditor_account_id)
            or report.audited_at < report.submitted_at or report.audited_at > now
            or report.amount != assignment.settlement_base or report.payout_amount != assignment.provider_income
            or report.commission_rate != assignment.commission_rate
            or now < report.submitted_at + timedelta(hours=order.service_freeze_hours)):
        return False
    from .services import missing_report_evidence
    return not missing_report_evidence(report)


def _verify_share_payments(order, shares):
    from .settlement import SettlementError
    for row in shares:
        income, expense = row.income_transaction, row.expense_transaction
        if not row.paid_at:
            if income or expense or row.assignment.settled_at:
                raise SettlementError('安全箱未结算份额与流水不一致')
            continue
        if not row.assignment.settled_at:
            raise SettlementError('安全箱已支付份额的结算时间待核对')
        if not row.amount:
            if income or expense:
                raise SettlementError('安全箱零收益份额的流水待核对')
            continue
        if not verified_subsidy_wallet_pair(row, order=order):
            raise SettlementError('安全箱已支付补贴流水待核对')


def safety_box_settled(order, voucher_id):
    """发券时只读核对原券、整单回执和所有席位的收支，不重新执行结算。"""
    from .settlement import SettlementError
    shares = list(OrderPlatformSubsidyShare.objects.filter(
        subsidy__order=order, subsidy__coupon_id_snapshot=voucher_id,
    ).select_related('assignment', 'subsidy', 'income_transaction__wallet', 'expense_transaction__wallet__user'))
    if (not shares or {row.assignment_id for row in shares} != set(order.providers.values_list('pk', flat=True))
            or any(not row.paid_at or row.paid_at > order.settled_at for row in shares)):
        return False
    manifest = getattr(order, 'segment_settlement_manifest', None)
    try:
        _verify_share_payments(order, shares)
        if manifest:
            if (manifest.finalized_at != order.settled_at or not isinstance(manifest.plan, dict)
                    or manifest.plan.get('kind') != 'PLATFORM_SUBSIDY'):
                return False
            subject = manifest.pk
        else:
            subject = _direct_subject_id(shares[0].subsidy_id)
        verify_clock(order, 'MANIFEST', subject, 'FINALIZE', order.settled_at, require_clock())
    except SettlementError:
        return False
    return True


def _locked_subsidy_shares(order):
    """Verify identities and any already-paid subsidy before another credit."""
    from club_accounts.models import LegacyAccountMap
    from users.models import EscortProfile
    from .settlement import SettlementError
    shares = list(OrderPlatformSubsidyShare.objects.select_for_update().filter(
        subsidy__order=order).select_related('assignment', 'subsidy').order_by('pk'))
    assignments = list(order.providers.select_for_update().order_by('pk'))
    current = [row.assignment for row in shares if not row.assignment.released_at]
    if (not shares or {row.assignment_id for row in shares} != {row.pk for row in assignments}
            or len(current) != 1
            or current[0].provider_id != order.provider_id or current[0].provider_account_id != order.provider_account_id
            or order.amount or order.provider_income or order.shop_income or order.inviter_commission
            or sum(row.amount for row in shares) > shares[0].subsidy.basis
            or not order.customer_id or not order.customer_account_id
            or order.business_cycle != order.customer_account.business_cycle
            or not LegacyAccountMap.objects.filter(legacy_user_id=order.customer_id,
                                                    account_id=order.customer_account_id).exists()
            or any(row.assignment.order_id != order.pk or not row.assignment.provider_id
                   or not row.assignment.provider_account_id for row in shares)):
        raise SettlementError('安全箱补贴或参与人份额待核对')
    pairs={(row.assignment.provider_id, row.assignment.provider_account_id) for row in shares}
    profiles=set(EscortProfile.objects.select_for_update().filter(
        user_id__in=[user for user, _ in pairs]).values_list('user_id', 'account_id'))
    mappings=set(LegacyAccountMap.objects.filter(
        legacy_user_id__in=[user for user, _ in pairs]).values_list('legacy_user_id', 'account_id'))
    if len(pairs) != len(shares) or mappings != pairs or profiles != pairs:
        raise SettlementError('安全箱陪玩身份待核对')
    _verify_share_payments(order, shares)
    from .subsidy_execution import table_available, verify_execution
    execution = None
    if table_available():
        from .models import SubsidyAgreementExecution
        execution = SubsidyAgreementExecution.objects.filter(order=order).select_related(
            'order', 'proposal__case').first()
        if execution:
            from rest_framework.exceptions import ValidationError
            try:
                verify_execution(execution, locked_shares=shares)
            except ValidationError as error:
                raise SettlementError('安全箱协商凭证待核对') from error
    elif getattr(settings, 'VIP_SAFE_BOX_NEGOTIATION_ENABLED', False):
        raise SettlementError('安全箱协商凭证表尚未就绪')
    from .subsidy_segment_capture import verify_entry_capture
    verify_entry_capture(order, shares, execution)
    if any(row.paid_at for row in shares):
        from .models import OrderOriginalShareTransfer, OrderSegmentFinancialCoverage
        if (OrderSegmentFinancialCoverage.objects.filter(attribution__order=order, source='PLATFORM_SUBSIDY').exists()
                and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
            from .subsidy_segment_settlement import verify_paid_shares_locked
            verify_paid_shares_locked(order, shares)
    return shares


def _verify_direct_original_payment(order, subsidy):
    """A zero-paid subsidized order still needs its original payment fact."""
    from .settlement import SettlementError
    payments = list(Transaction.objects.filter(
        order=order, tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True,
    ).select_related('wallet'))
    if (subsidy.order_id != order.pk or type(subsidy.basis) is not int or subsidy.basis < 1
            or type(subsidy.coupon_id_snapshot) is not int or subsidy.coupon_id_snapshot < 1
            or len(payments) != 1):
        raise SettlementError('安全箱原付款或补贴事实待核对')
    payment = payments[0]
    if (payment.amount != 0 or payment.balance_after != payment.balance_before
            or payment.wallet.user_id != order.customer_id
            or payment.wallet.account_id != order.customer_account_id
            or payment.reversal_of_id or payment.reversals.exists()):
        raise SettlementError('安全箱原付款流水待核对')


_DIRECT_SUBJECT_NAMESPACE = 1 << 60


def _direct_subject_id(pk):
    # Receipt uniqueness is global to subject_type/id/operation, not per order.
    # Keep direct subsidy/share IDs apart from raw segment manifest/person IDs.
    if type(pk) is not int or not 0 < pk < _DIRECT_SUBJECT_NAMESPACE:
        raise ClockConflict('安全箱直接份额时钟主体编号待核对')
    return _DIRECT_SUBJECT_NAMESPACE + pk


def _verify_direct_clock_history(order, subsidy, shares, clock):
    """Recheck original facts and every paid person before another direct credit."""
    _verify_direct_original_payment(order, subsidy)
    plan_id = _direct_subject_id(subsidy.pk)
    plan = clock_receipt(order, 'MANIFEST', plan_id, 'PLAN')
    paid = [row for row in shares if row.paid_at]
    if plan is None:
        if paid:
            raise ClockConflict('安全箱直接份额缺少原清单时钟回执')
    else:
        validate_receipt(plan.clock_evidence, plan.observed_at, clock)
        for row in paid:
            if row.paid_at < plan.observed_at:
                raise ClockConflict('安全箱直接份额支付早于原清单，需人工核对')
            verify_clock(order, 'PERSON', _direct_subject_id(row.pk), 'PERSON', row.paid_at, clock)
    if any(clock_receipt(order, 'PERSON', _direct_subject_id(row.pk), 'PERSON') is not None
           for row in shares if not row.paid_at):
        raise ClockConflict('安全箱未支付份额已存在时钟回执，需人工核对')
    final = clock_receipt(order, 'MANIFEST', plan_id, 'FINALIZE')
    if (order.settled_at is None) != (final is None):
        raise ClockConflict('安全箱直接份额整单完成凭证状态不一致')
    if final is not None:
        if any(row.paid_at > order.settled_at for row in paid):
            raise ClockConflict('安全箱整单完成早于个人入账，需人工核对')
        verify_clock(order, 'MANIFEST', plan_id, 'FINALIZE', order.settled_at, clock)
    return plan


def subsidy_funds(platform):
    """Exclude refundable provider deposits from platform-owned funds."""
    from wallet.deposit_amounts import deposit_pool_balance
    reserved = max(0, deposit_pool_balance(platform))
    return {'balance': platform.balance, 'deposits': reserved, 'available': max(0, platform.balance - reserved)}


def pending_subsidy_shares():
    """Unpaid completed, terminated, and completion-mode transferred shares."""
    from .models import OrderRefund
    terminated = OrderRefund.objects.filter(order_id=OuterRef('subsidy__order_id'),
                                             benefit_effects__subsidy_negotiated=True)
    return (OrderPlatformSubsidyShare.objects.filter(paid_at__isnull=True, amount__gt=0,
            subsidy__order__direct_payment__isnull=True).annotate(_negotiated=Exists(terminated)).filter(
        Q(subsidy__order__status='COMPLETED', subsidy__order__payment_status='PAID', subsidy__order__settled_at__isnull=True)
        | Q(subsidy__order__status='IN_SERVICE', subsidy__order__payment_status='PAID',
            subsidy__order__settlement_mode='COMPLETION', assignment__released_at__isnull=False)
        | Q(subsidy__order__status='CANCELLED', subsidy__order__payment_status='REFUNDED',
            subsidy__order__settled_at__isnull=True, _negotiated=True)))


def with_subsidy_obligation(shares):
    """Group pending obligations while rejecting mismatched precise receipts."""
    from coupons.models import UserCoupon
    from django.db.models.functions import Cast, Concat, Greatest
    from django.db.models.lookups import LessThan, LessThanOrEqual

    scale = COIN_HUNDREDTHS // LEGACY_COIN_UNITS
    order_entries = Transaction.objects.filter(order_id=OuterRef('subsidy__order_id'))
    native_payment = order_entries.filter(tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS)
    extra_entries = order_entries.exclude(pk=OuterRef('precise_entitlement__payment_id'))
    reversals = Transaction.objects.filter(reversal_of_id=OuterRef('precise_entitlement__payment_id'))
    voucher = UserCoupon.objects.filter(
        pk=OuterRef('subsidy__coupon_id_snapshot'), order_id=OuterRef('subsidy__order_id'),
        account_id=OuterRef('subsidy__order__customer_account_id'),
        business_cycle=OuterRef('subsidy__order__business_cycle'),
        status=UserCoupon.Status.USED, used_at__isnull=False,
        coupon__scope='SAFE_BOX', coupon__discount_type='RATE', coupon__discount_rate=0,
        coupon__grant_key__startswith=Concat(
            Value('vip-safe:'), Cast(OuterRef('subsidy__order__customer_account_id'), CharField()), Value(':'),
            Cast(OuterRef('subsidy__order__business_cycle'), CharField()), Value(':')),
    )
    basis = Cast('subsidy__basis', BigIntegerField()) * scale
    amount = F('precise_entitlement__amount_hundredths')
    cut = basis - Cast(amount, BigIntegerField())
    percent_numerator = basis * F('precise_entitlement__entry__commission_rate')
    # Compare the exact integer quotient bounds without SQL floating point.
    percent = (Q(precise_entitlement__entry__commission_type='PERCENT')
               & Q(LessThanOrEqual(cut * 100, percent_numerator), LessThan(percent_numerator, (cut + 1) * 100)))
    fixed = Q(precise_entitlement__entry__commission_type='FIXED',
              precise_entitlement__amount_hundredths=Greatest(
                  Value(0), basis - Cast('precise_entitlement__entry__commission_fixed', BigIntegerField()) * scale,
                  output_field=BigIntegerField()))
    matched = Q(Exists(voucher), ~Exists(extra_entries), ~Exists(reversals),
        precise_entitlement__payment__order_id=F('subsidy__order_id'),
        precise_entitlement__payment__tx_type=Transaction.TxType.PAY,
        precise_entitlement__payment__status=Transaction.Status.SUCCESS,
        precise_entitlement__payment__coin_units_per_coin=COIN_HUNDREDTHS,
        precise_entitlement__payment__amount=0,
        precise_entitlement__payment__reversal_of__isnull=True,
        precise_entitlement__payment__balance_before=F('precise_entitlement__payment__balance_after'),
        precise_entitlement__payment__wallet__user_id=F('subsidy__order__customer_id'),
        precise_entitlement__payment__wallet__account_id=F('subsidy__order__customer_account_id'),
        precise_entitlement__entry__segment__attribution__order_id=F('subsidy__order_id'),
        precise_entitlement__entry__segment__attribution__status='ACTIVE',
        precise_entitlement__entry__segment__attribution__financial_coverage__status='ACTIVE',
        precise_entitlement__entry__segment__attribution__financial_coverage__source='PLATFORM_SUBSIDY',
        precise_entitlement__entry__segment__attribution__financial_coverage__deal_amount=F('subsidy__basis'),
        precise_entitlement__entry__segment__provider_account_id=F('assignment__provider_account_id'),
        precise_entitlement__entry__segment__released_at__isnull=True,
        precise_entitlement__entry__incoming_basis=F('subsidy__basis'),
        precise_entitlement__entry__income_at_entry=F('amount'),
        assignment__order_id=F('subsidy__order_id'),
        assignment__released_at__isnull=True,
        assignment__provider_account_id=F('subsidy__order__provider_account_id'),
        assignment__provider_id=F('subsidy__order__provider_id'),
        subsidy__order__required_provider_count=1,
        subsidy__order__original_amount=F('subsidy__basis'),
        retained_amount=0,
    )
    return shares.annotate(obligation_hundredths=Case(
        When(matched & (percent | fixed), then=amount),
        When(Q(precise_entitlement__isnull=False) | Q(Exists(native_payment)), then=Value(None)),
        default=F('amount') * scale, output_field=BigIntegerField(),
    ))


def schedule_safety_box_replenishment(order):
    """Re-evaluate the buyer's current VIP benefit only after commit."""
    account_id = order.customer_account_id
    if not account_id:
        return
    def replenish():
        import logging
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        try:
            from club_accounts.models import ClubAccount
            from coupons.benefits import grant_periodic
            with transaction.atomic():
                admit_wallet_write()
                account = ClubAccount.objects.filter(pk=account_id, business_cycle=order.business_cycle).first()
                if account:
                    grant_periodic(account)
        except WalletBookWritePaused:
            # The periodic member-coupon scan will recheck this account.
            return
        except Exception:
            logging.getLogger(__name__).exception('Safety-box voucher replenishment failed for order %s', order.pk)
    transaction.on_commit(replenish)


def _post_direct_share(order, share, shares, clock, *, has_plan):
    """整单已锁定并验过原付款、份额与时钟。押金扣抵可能改变平台余额，按当前余额入账。"""
    assignment = share.assignment
    now = clock.at
    from users.models import EscortProfile
    profile = EscortProfile.objects.select_for_update().filter(user_id=assignment.provider_id).first()
    provider = None
    if share.amount:
        provider = get_wallet(user_id=assignment.provider_id, account_id=assignment.provider_account_id,
                              for_update=True, create=False, bind_missing=False)
    platform = get_platform_wallet(for_update=True)
    units = platform.coin_units_per_coin
    if units == COIN_HUNDREDTHS:
        amount = subsidy_amount_hundredths(order, share)
    else:
        amount = None if requires_native_subsidy(order, share) else share.amount
    if amount is None:
        raise ClockConflict('安全箱补贴的原份额和门店钱包单位待核对')
    if units == COIN_HUNDREDTHS and not precise_cash_deposit_ready(profile):
        raise ClockConflict('安全箱补贴的陪玩押金或退款补差待核对')
    if units == COIN_HUNDREDTHS and subsidy_postings(order).exists():
        raise ClockConflict('安全箱未支付份额已有补贴流水，需人工核对')
    if not amount:
        if not has_plan:
            record_clock(order, 'MANIFEST', _direct_subject_id(share.subsidy.pk), 'PLAN', clock)
        share.paid_at = now
        share.save(update_fields=['paid_at'])
        assignment.settled_at = now
        assignment.save(update_fields=['settled_at'])
        record_clock(order, 'PERSON', _direct_subject_id(share.pk), 'PERSON', clock)
        return True
    unpaid = amount if units == COIN_HUNDREDTHS else sum(row.amount for row in shares if not row.paid_at)
    if subsidy_funds(platform)['available'] < unpaid:
        return False
    if units == LEGACY_COIN_UNITS:
        provider = get_wallet(user_id=assignment.provider_id, account_id=assignment.provider_account_id, for_update=True)
    if not provider or provider.coin_units_per_coin != units:
        raise ClockConflict('安全箱补贴的陪玩钱包单位待核对')
    if units == COIN_HUNDREDTHS and (
            not platform.is_active or platform.account_id or not provider.is_active
            or (provider.user_id, provider.account_id) != (assignment.provider_id, assignment.provider_account_id)
            or assignment.provider_business_cycle != assignment.provider_account.business_cycle
            or provider.balance + amount > coin_amount_limit(units)):
        raise ClockConflict('安全箱补贴的陪玩押金或钱包余额待核对')
    if not has_plan:
        record_clock(order, 'MANIFEST', _direct_subject_id(share.subsidy.pk), 'PLAN', clock)
    platform_before = platform.balance
    platform.balance -= amount
    platform.save(update_fields=['balance'])
    expense = Transaction.objects.create(wallet=platform, order=order, amount=-amount, coin_units_per_coin=units,
        tx_type=Transaction.TxType.SUBSIDY_EXPENSE, balance_before=platform_before,
        balance_after=platform.balance, remark=f'六级会员安全箱补贴：{order.order_no}')
    provider_before = provider.balance
    provider.balance += amount
    provider.save(update_fields=['balance'])
    income = Transaction.objects.create(wallet=provider, order=order, amount=amount, coin_units_per_coin=units,
        tx_type=Transaction.TxType.INCOME, balance_before=provider_before,
        balance_after=provider.balance, remark=f'订单收入：{order.order_no}（会员安全箱补贴）')
    from wallet.notifier import notify_wallet_update
    # Precise cash recipients passed the locked check before either wallet
    # changed. Their matured income has no deposit deduction or permit to close.
    if units == COIN_HUNDREDTHS:
        transaction.on_commit(lambda: notify_wallet_update(provider))
    else:
        hold_provider_income(income, profile=profile, hold_hours=0,
                             deposit_percent=order.service_deposit_percent, apply_without_hold=True)
    share.expense_transaction = expense
    share.income_transaction = income
    share.paid_at = now
    if units == COIN_HUNDREDTHS:
        share.payout_coin_units_per_coin = units
    share.save(update_fields=['expense_transaction', 'income_transaction', 'paid_at', 'payout_coin_units_per_coin'])
    assignment.settled_at = now
    assignment.save(update_fields=['settled_at'])
    record_clock(order, 'PERSON', _direct_subject_id(share.pk), 'PERSON', clock)
    if not verified_subsidy_wallet_pair(share, order=order):
        raise ClockConflict('安全箱已支付补贴流水待核对')
    transaction.on_commit(lambda: notify_wallet_update(platform))
    return True


def settle_due_subsidy_order(order):
    """Settle each ready share once after proving the whole remaining funding."""
    from .addon_payment import guard_main_settlement
    guard_main_settlement(order)
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('安全箱补贴结算须在订单事务内进行')
    if order.status != Order.Status.COMPLETED or order.payment_status != Order.PaymentStatus.PAID:
        return []
    from .segment_financial_capture import transfer_settlement_pending
    segmented = transfer_settlement_pending(order)
    if order.settled_at:
        lock_order_money()
        shares = _locked_subsidy_shares(order)
        if not segmented:
            _verify_direct_clock_history(order, shares[0].subsidy, shares, require_clock())
        return []
    if segmented:
        from .subsidy_segment_settlement import enabled, settle_locked
        paid = settle_locked(order) if enabled() else []
    else:
        paid = _settle_direct_locked(order)
    if order.settled_at:
        schedule_safety_box_replenishment(order)
    return paid


def _settle_direct_locked(order):
    from .direct_payment_models import DirectPaymentIntent
    # 完单状态可能仅在内存里，补贴要等订单落库后才能支付。
    if not Order.objects.select_for_update().filter(
            pk=order.pk, status=Order.Status.COMPLETED, payment_status=Order.PaymentStatus.PAID,
            settled_at__isnull=True).exists():
        return []
    if DirectPaymentIntent.objects.filter(order=order).exists():
        return []
    lock_order_money()
    shares = _locked_subsidy_shares(order)
    if order.refund_records.exists():
        return []
    clock = require_clock()
    subsidy = shares[0].subsidy
    with clock_scope(clock):
        has_plan = _verify_direct_clock_history(order, subsidy, shares, clock) is not None
        unpaid = [row for row in shares if not row.paid_at]
        if unpaid:
            # Deposit refunds use the same wallet order. Hold every recipient
            # wallet before the platform balance used to fund this batch.
            for row in sorted(unpaid, key=lambda row: row.assignment.provider_account_id):
                if row.amount:
                    get_wallet(user_id=row.assignment.provider_id, account_id=row.assignment.provider_account_id,
                               for_update=True, create=False, bind_missing=False)
            platform = get_platform_wallet(for_update=True)
            units = platform.coin_units_per_coin
            if units == COIN_HUNDREDTHS:
                outstanding = subsidy_amount_hundredths(order, shares[0]) if len(shares) == 1 else None
            else:
                outstanding = (None if requires_native_subsidy(order, shares[0])
                               else sum(row.amount for row in unpaid))
            if outstanding is None or subsidy_funds(platform)['available'] < outstanding:
                return []
        paid = []
        for share in unpaid:
            unstarted = not share.amount and released_before_service(order, share.assignment)
            if not _share_ready(order, share.assignment, now=clock.at) and not (
                    unstarted and _aftersale_ready(order, share.assignment, now=clock.at)):
                continue
            if _post_direct_share(order, share, shares, clock, has_plan=has_plan):
                has_plan = True
                if not unstarted:
                    paid.append(share.assignment.provider_id)
        if paid:
            from django.db.models import F
            from users.models import EscortProfile
            from .services import refresh_escort_status
            EscortProfile.objects.filter(user_id__in=paid).update(completed_order_count=F('completed_order_count')+1)
            refresh_escort_status(provider_ids=paid, exclude_order_ids=[order.pk])
        if all(row.paid_at for row in shares) and not order.aftersales.filter(status='OPEN').exists():
            _verify_direct_clock_history(order, subsidy, shares, clock)
            order.settled_at=clock.at
            order.save(update_fields=['settled_at'])
            record_clock(order, 'MANIFEST', _direct_subject_id(subsidy.pk), 'FINALIZE', clock)
        return paid
