"""陪玩净收益入账、押金抵扣及到期解冻，调用方必须持有业务事务。"""

from datetime import timedelta
import logging

from django.conf import settings
from stores.db import transaction
from django.db.models import Exists, F, OuterRef, Q

from .book_write_gate import WalletBookWritePaused, admit_wallet_write
from .models import IncomeHold, SettlementClockEvidence, Transaction, Wallet, get_platform_wallet
from .money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .settlement_clocks import (ClockConflict, ClockUnavailable, clock_scope, receipt, record,
                                require_clock, sample, validate_receipt)

PRIORITY_GIFT_FREEZE_REMARK = '礼物收益等待先到期的退款押金补差'


def valid_freeze_transaction(hold, *, reversals=None):
    freeze = hold.freeze_transaction
    source = hold.income_transaction
    valid = bool(freeze and source and source.wallet_id == hold.wallet_id
        and freeze.wallet_id == hold.wallet_id and freeze.order_id == source.order_id
        and source.status == Transaction.Status.SUCCESS and source.tx_type in (Transaction.TxType.INCOME, Transaction.TxType.GIFT)
        and source.amount >= hold.amount > 0 and 0 <= hold.recovered_amount <= hold.amount and not source.reversal_of_id
        and source.balance_after == source.balance_before + source.amount
        and freeze.tx_type == Transaction.TxType.EARNINGS_FREEZE
        and freeze.status == Transaction.Status.SUCCESS and freeze.coin_units_per_coin == source.coin_units_per_coin
        and freeze.amount == -hold.amount
        and freeze.pk > source.pk and not freeze.reversal_of_id
        and freeze.balance_after == freeze.balance_before + freeze.amount)
    if not valid:
        return False
    if reversals is None:
        reversals = freeze.reversals.filter(status=Transaction.Status.SUCCESS)
    returned = 0
    for item in reversals:
        if (item.wallet_id != hold.wallet_id or item.order_id != source.order_id
                or item.tx_type != Transaction.TxType.EARNINGS_FREEZE or item.amount <= 0
                or item.balance_after != item.balance_before + item.amount):
            return False
        try:
            returned += convert_coin_units(item.amount, item.coin_units_per_coin, source.coin_units_per_coin)
        except ValueError:
            return False
    return returned == hold.recovered_amount


def valid_release_transaction(hold):
    release = hold.release_transaction
    source = hold.income_transaction
    if (not release or release.wallet_id != hold.wallet_id or release.order_id != source.order_id
            or release.tx_type != Transaction.TxType.EARNINGS_RELEASE or release.status != Transaction.Status.SUCCESS
            or release.coin_units_per_coin < source.coin_units_per_coin
            or not 0 <= hold.recovered_amount <= hold.amount or release.reversal_of_id or release.reversals.exists()
            or release.balance_after != release.balance_before + release.amount):
        return False
    return release.amount == convert_coin_units(hold.amount - hold.recovered_amount,
                                                source.coin_units_per_coin, release.coin_units_per_coin)


def verify_converted_release(hold):
    """Recheck both original clock receipts for a U10 hold released in U100."""
    source = hold.income_transaction
    if (source.coin_units_per_coin != LEGACY_COIN_UNITS or not hold.released_at or hold.cancelled_at
            or not valid_freeze_transaction(hold) or not valid_release_transaction(hold)
            or hold.release_transaction.coin_units_per_coin != COIN_HUNDREDTHS
            or not hold.release_at <= hold.release_transaction.created_at == hold.released_at):
        raise ValueError('旧收益的冻结与解冻流水待核对')
    try:
        clock = require_clock()
        _require_freeze_clock(hold, clock)
        from .settlement_clocks import verify

        verify(source.order, 'HOLD', hold.pk, 'RELEASE', hold.released_at, clock, deadline_at=hold.release_at)
    except (ClockConflict, ClockUnavailable) as exc:
        raise ValueError('旧收益的冻结或解冻时钟待核对') from exc


def _provider_business_cycle(wallet):
    if not wallet.account_id:
        return None
    from club_accounts.models import ClubAccount
    return ClubAccount.objects.filter(pk=wallet.account_id, account_type=ClubAccount.AccountType.PROVIDER
        ).values_list('business_cycle', flat=True).first()


def _freeze_clock_valid(row, *, order_id, release_at, clock):
    """Bind the original hold, its deadline and the current store DB identity."""
    if row is None or row.order_id != order_id or row.deadline_at != release_at:
        return False
    try:
        validate_receipt(row.clock_evidence, row.observed_at, clock)
    except ClockConflict:
        return False
    return True


def _require_freeze_clock(hold, clock):
    row = receipt(hold.income_transaction.order, 'HOLD', hold.pk, 'FREEZE')
    if not _freeze_clock_valid(row, order_id=hold.income_transaction.order_id,
                               release_at=hold.release_at, clock=clock):
        raise ClockConflict('冻结收益缺少原数据库时钟或截止证据，需人工核对')
    return row


def _record_freeze_clock(hold, clock):
    return record(hold.income_transaction.order, 'HOLD', hold.pk, 'FREEZE', clock,
                  deadline_at=hold.release_at)


def hold_gift_income(income_tx, *, paid_at, aftersale_hours, freeze_hours, now=None):
    """Freeze gift income until both payment-based clocks have elapsed."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('礼物收益冻结须与付款处于同一事务')
    if income_tx.amount <= 0:
        return None
    priority_wait = False
    clock = None
    if max(aftersale_hours, freeze_hours) == 0:
        from .refund_deposit import enabled as deficit_enabled, protection_enabled
        if protection_enabled():
            from users.models import EscortProfile
            from .models import RefundDepositDeficit
            profile = EscortProfile.objects.select_for_update().filter(
                user_id=income_tx.wallet.user_id, account_id=income_tx.wallet.account_id).first()
            outstanding = (income_tx.wallet.account_id and RefundDepositDeficit.objects.filter(
                account_id=income_tx.wallet.account_id, remaining__gt=0).exists())
            if outstanding and (not deficit_enabled() or not profile):
                raise ValueError('礼物收益对应的退款押金缺口待处理')
            if deficit_enabled() and profile and profile.account_id:
                wallet = Wallet.objects.select_for_update().get(pk=income_tx.wallet_id)
                if outstanding:
                    from .refund_priority import cash_gap_service_precedes, require_current_priority_read
                    require_current_priority_read()
                    clock = require_clock(now)
                    priority_wait = bool(_due_income_candidates(clock, 1, wallet_id=wallet.pk)) or (
                        income_tx.coin_units_per_coin == COIN_HUNDREDTHS
                        and cash_gap_service_precedes(profile, paid_at, clock, recover=True))
                if not priority_wait:
                    from .refund_deposit import apply_released_income
                    apply_released_income(source=income_tx, profile=profile, wallet=wallet, now=clock or now)
        if not priority_wait:
            return None
    wallet = Wallet.objects.select_for_update().get(pk=income_tx.wallet_id)
    clock = require_clock(clock or now)
    units = wallet.coin_units_per_coin
    if (units != income_tx.coin_units_per_coin or wallet.balance < income_tx.amount
            or wallet.frozen_amount + income_tx.amount > coin_amount_limit(units)):
        raise ValueError('礼物收益冻结金额异常')
    before = wallet.balance
    wallet.balance -= income_tx.amount
    wallet.frozen_amount += income_tx.amount
    wallet.save(update_fields=['balance', 'frozen_amount'])
    hold = IncomeHold.objects.create(wallet=wallet, income_transaction=income_tx, amount=income_tx.amount,
        account_business_cycle=_provider_business_cycle(wallet),
        release_at=paid_at + timedelta(hours=max(aftersale_hours, freeze_hours)))
    freeze = Transaction.objects.create(wallet=wallet, order=income_tx.order, amount=-income_tx.amount,
        coin_units_per_coin=units,
        tx_type=Transaction.TxType.EARNINGS_FREEZE, balance_before=before, balance_after=wallet.balance,
        remark=PRIORITY_GIFT_FREEZE_REMARK if priority_wait else '礼物收益等待售后及冻结期')
    hold.freeze_transaction = freeze
    hold.save(update_fields=['freeze_transaction'])
    _record_freeze_clock(hold, clock)
    from .refund_deposit import enabled as deficit_enabled
    if deficit_enabled():
        from .income_priority_evidence import record_hold
        record_hold(hold)
    return hold


def deposit_rate(deposit_percent):
    from .club_rules import deposit_income_percent
    percent = deposit_income_percent() if deposit_percent is None else deposit_percent
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError('订单押金抵扣比例快照无效')
    return percent


def earnings_deduction(available, percent, target, paid_before):
    return min(available * percent // 100, max(target - paid_before, 0))


def plan_deposit(income_tx, profile, wallet, platform, cycle, percent, deposit, target, paid_before):
    units = income_tx.coin_units_per_coin
    if platform.coin_units_per_coin != units:
        raise ValueError('陪玩押金和门店钱包记账单位待核对')
    if wallet.balance < deposit or platform.balance + deposit > coin_amount_limit(units):
        raise ValueError('收益抵扣押金的余额待核对')
    before = wallet.balance
    wallet.balance -= deposit
    paid_after = paid_before + deposit
    profile.deposit_paid, profile.deposit_paid_tail_hundredths = divmod(
        convert_coin_units(paid_after, units, COIN_HUNDREDTHS), COIN_HUNDREDTHS_PER_LEGACY_UNIT)
    required_yuan, required_fen = divmod(convert_coin_units(target, units, LEGACY_COIN_UNITS), 100)
    initial_debit = Transaction(wallet=wallet, order=income_tx.order, amount=-deposit,
                               coin_units_per_coin=units, deposit_owner_id=profile.account_id, deposit_business_cycle=cycle,
                               tx_type=Transaction.TxType.DEPOSIT,
                               balance_before=before, balance_after=wallet.balance,
                               remark=f'订单净收益抵扣押金（{percent}%，应缴{required_yuan}.{required_fen:02d}元）')
    before_platform = platform.balance
    platform.balance += deposit
    initial_credit = Transaction(wallet=platform, order=income_tx.order, amount=deposit,
                               coin_units_per_coin=units, deposit_pair=initial_debit,
                               deposit_owner_id=profile.account_id, deposit_business_cycle=cycle,
                               tx_type=Transaction.TxType.DEPOSIT_INCOME,
                               balance_before=before_platform, balance_after=platform.balance,
                               remark='订单净收益抵扣押金')
    return initial_debit, initial_credit


def hold_provider_income(income_tx, *, profile, hold_hours, deposit_percent=None, apply_without_hold=False,
                         now=None, allow_precise_earnings_deposit=False, allow_precise_refund_deposit=False):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('收益冻结须与收益入账处于同一事务')
    if income_tx is None:
        return None
    from .notifier import notify_wallet_update
    wallet = income_tx.wallet
    # All provider settlement callers pass through here, including zero-hour
    # holds. Publish once after both the credit and any freeze have committed.
    transaction.on_commit(lambda: notify_wallet_update(wallet))
    deficit_repayment = 0
    priority_wait = False
    clock = None
    has_deficit = False
    supported = False
    from .refund_deposit import enabled as deficit_enabled, protection_enabled as deficit_protected
    if deficit_protected() and profile and profile.account_id:
        from .models import RefundDepositDeficit
        has_deficit = RefundDepositDeficit.objects.filter(profile=profile, remaining__gt=0).exists()
        supported = (income_tx.order_id and income_tx.tx_type == Transaction.TxType.INCOME
                     and income_tx.remark.startswith('订单收入：')
                     and income_tx.order.status in (income_tx.order.Status.IN_SERVICE,
                         income_tx.order.Status.COMPLETED, income_tx.order.Status.CANCELLED))
        if has_deficit and income_tx.coin_units_per_coin != LEGACY_COIN_UNITS and not allow_precise_refund_deposit:
            raise ValueError('收益补押金的记账单位待核对')
        if has_deficit and (not deficit_enabled() or not supported):
            raise ValueError('退款押金缺口须待该收益可直接释放后补足')
        if deficit_enabled() and hold_hours <= 0 and supported:
            from .refund_deposit import apply_released_income
            wallet = Wallet.objects.select_for_update().get(pk=income_tx.wallet_id)
            if has_deficit:
                from .refund_priority import require_current_priority_read
                require_current_priority_read()
                if income_tx.order.status != income_tx.order.Status.COMPLETED:
                    priority_wait = True
                else:
                    clock = require_clock(now)
                    if allow_precise_refund_deposit:
                        from rest_framework.exceptions import ValidationError
                        from .refund_priority import earliest_safe_hold, gift_waiting_behind_service

                        try:
                            with clock_scope(clock):
                                first, reason = earliest_safe_hold(clock.at, wallet.pk, recover=True)
                            if reason:
                                raise ClockConflict(reason)
                            priority_wait = bool(first and not gift_waiting_behind_service(
                                income_tx.order, income_tx, first[0], clock))
                        except ValidationError as exc:
                            raise ClockConflict(str(exc.detail[0])) from exc
                    else:
                        priority_wait = bool(_due_income_candidates(clock, 1, wallet_id=wallet.pk))
            if not priority_wait and income_tx.order.status == income_tx.order.Status.COMPLETED:
                deficit_repayment = apply_released_income(
                    source=income_tx, profile=profile, wallet=wallet, now=clock or now,
                )
    if hold_hours <= 0 and not apply_without_hold and not priority_wait:
        return None
    wallet = Wallet.objects.select_for_update().get(pk=income_tx.wallet_id)
    units = wallet.coin_units_per_coin
    if units != income_tx.coin_units_per_coin:
        raise ValueError('收益来源和钱包记账单位不一致')
    if hold_hours > 0 or priority_wait:
        clock = require_clock(clock or now)
    percent = deposit_rate(deposit_percent)
    deposit = 0
    initial_debit = initial_credit = None
    if profile and profile.deposit_mode == 'EARNINGS' and not (has_deficit and (priority_wait or hold_hours > 0)):
        target = convert_coin_units(profile.effective_deposit_required, LEGACY_COIN_UNITS, units)
        paid_before = convert_coin_units(profile.deposit_paid_hundredths, COIN_HUNDREDTHS, units)
        remaining = max(target - paid_before, 0)
        if remaining and percent and units == COIN_HUNDREDTHS and (
                not allow_precise_earnings_deposit or hold_hours or priority_wait or has_deficit or deficit_repayment):
            raise ValueError('收益抵扣押金的记账单位待核对')
        deposit = earnings_deduction(income_tx.amount - deficit_repayment, percent, target, paid_before)
    if deposit:
        platform = get_platform_wallet(for_update=True)
        if units == COIN_HUNDREDTHS:
            from .precise_earnings_deposit import verify_earnings_deposit_balance
            verify_earnings_deposit_balance(profile, wallet, platform)
        from .deposit_cycle import deposit_cycle
        cycle = deposit_cycle(profile, increase=True)
        initial_debit, initial_credit = plan_deposit(
            income_tx, profile, wallet, platform, cycle, percent, deposit, target, paid_before)
        paid_after = paid_before + deposit
        profile.save(update_fields=['deposit_paid', 'deposit_paid_tail_hundredths', 'deposit_business_cycle'])
        initial_debit.save(force_insert=True)
        platform.save(update_fields=['balance'])
        initial_credit.save(force_insert=True)
        if units == COIN_HUNDREDTHS:
            from .models import PreciseEarningsDeposit
            PreciseEarningsDeposit.objects.create(income_transaction=income_tx, provider_transaction=initial_debit,
                store_transaction=initial_credit, profile=profile, account_business_cycle=cycle,
                income_percent=percent, deposit_required=target, paid_before=paid_before, paid_after=paid_after)
    held = income_tx.amount - deficit_repayment - deposit
    if hold_hours <= 0 and not priority_wait:
        if deposit:
            wallet.save(update_fields=['balance'])
        return None
    if held <= 0:
        wallet.save(update_fields=['balance'])
        return None
    if units != LEGACY_COIN_UNITS and (wallet.balance < held or wallet.frozen_amount + held > coin_amount_limit(units)):
        raise ValueError('订单收益冻结金额异常')
    before = wallet.balance
    wallet.balance -= held
    wallet.frozen_amount += held
    wallet.save(update_fields=['balance', 'frozen_amount'])
    hold = IncomeHold.objects.create(wallet=wallet, income_transaction=income_tx,
                                    amount=held, deposit_amount=deposit,
                                    account_business_cycle=_provider_business_cycle(wallet),
                                    initial_deposit_debit=initial_debit, initial_deposit_credit=initial_credit,
                                    deferred_deposit_percent=(percent if has_deficit and (priority_wait or hold_hours > 0)
                                        and (units == LEGACY_COIN_UNITS or profile.deposit_mode == 'EARNINGS') else None),
                                    release_at=clock.at + timedelta(hours=hold_hours))
    freeze = Transaction.objects.create(wallet=wallet, order=income_tx.order, amount=-held,
                               coin_units_per_coin=units,
                               tx_type=Transaction.TxType.EARNINGS_FREEZE,
                               balance_before=before, balance_after=wallet.balance,
                               remark=f'订单收益冻结{hold_hours}小时')
    hold.freeze_transaction = freeze
    hold.save(update_fields=['freeze_transaction'])
    _record_freeze_clock(hold, clock)
    if deficit_enabled() and supported:
        from .income_priority_evidence import record_hold
        record_hold(hold)
    return hold


def _legacy_service_aftersale_waiting(order, now):
    # Legacy completion-based settlement could freeze income immediately.
    # Its recorded freeze end and its original after-sale end are separate.
    if (order.status != order.Status.COMPLETED or order.is_gift_snapshot
            or order.service_clock_version is not None):
        return False
    from engagement.confirmation import aftersale_deadline
    deadline = aftersale_deadline(order)
    return deadline is None or now < deadline


def _repayment_evidence_ready(wallet_id, now):
    """Skip an unverifiable exact repayment before counting the release limit."""
    from users.models import EscortProfile
    from .cash_deposits import verify_cash_deposit_balance
    from .precise_earnings_deposit import verify_earnings_deposit_balance

    wallet = Wallet.objects.filter(pk=wallet_id).first()
    if wallet is None:
        return False
    if wallet.coin_units_per_coin == LEGACY_COIN_UNITS:
        return True
    profile = EscortProfile.objects.filter(account_id=wallet.account_id, user_id=wallet.user_id).first()
    platform = Wallet.objects.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME,
        coin_units_per_coin=COIN_HUNDREDTHS, is_active=True).select_related('user').first()
    if not profile or not platform:
        return False
    try:
        if profile.deposit_mode == 'EARNINGS':
            verify_earnings_deposit_balance(profile, wallet, platform, lock=False)
        else:
            verify_cash_deposit_balance(profile, wallet, platform, now=now)
    except ValueError as exc:
        logging.getLogger(__name__).warning('收益补押金候选待核对 wallet_id=%s reason=%s', wallet_id, exc)
        return False
    return True


def _can_schedule_exact_gift_hold(hold_id, clock):
    from rest_framework.exceptions import ValidationError
    from users.models import EscortProfile
    from .refund_priority import cash_gap_service_precedes_gift_hold, gift_hold_has_priority_evidence

    hold = IncomeHold.objects.filter(pk=hold_id, wallet__coin_units_per_coin=COIN_HUNDREDTHS,
        income_transaction__order__is_gift_snapshot=True).select_related('wallet', 'income_transaction__order').first()
    if not hold:
        return True
    profile = EscortProfile.objects.filter(account_id=hold.wallet.account_id, user_id=hold.wallet.user_id,
                                           deposit_mode='CASH').first()
    try:
        if profile:
            return not cash_gap_service_precedes_gift_hold(hold, profile, clock)
        gift_hold_has_priority_evidence(hold, clock)
        return True
    except (ValidationError, ClockConflict, ClockUnavailable) as exc:
        logging.getLogger(__name__).warning('礼物补差候选顺序待核对 hold_id=%s reason=%s', hold_id, exc)
        return False


def _due_income_candidates(now, limit, *, wallet_id=None):
    clock = require_clock(now, scoped_datetime=True)
    now = clock.at
    # Direct-payment settlement and trustworthy channel-clearing evidence are
    # not implemented. Exclude all such holds before the limit so they cannot
    # starve ordinary balance-funded or orderless historical income.
    from orders.models import AfterSale, Order
    from orders.aftersale_scope import applies_to
    from .refund_deposit import enabled, protection_enabled
    ordering = ('release_at', 'pk') if protection_enabled() else ('wallet_id', 'pk')
    candidates = IncomeHold.objects.filter(
        Q(income_transaction__order__isnull=True)
        | Q(income_transaction__order__direct_payment__isnull=True),
        released_at__isnull=True, cancelled_at__isnull=True, release_at__lte=now,
    ).annotate(_open_case=Exists(AfterSale.objects.filter(
        order_id=OuterRef('income_transaction__order_id'), status='OPEN'))).exclude(
        income_transaction__order__gift_aftersale_hours__isnull=False, _open_case=True,
    )
    # An unprovable hold remains pending for reconciliation, but must not
    # monopolize the batch and prevent other wallets from being released.
    if wallet_id is None:
        candidates = candidates.exclude(freeze_transaction__isnull=True)
        if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            candidates = candidates.exclude(wallet__account__account_type='PROVIDER',
                wallet__account__license_membership_active=False).exclude(
                wallet__account__account_type='PROVIDER', account_business_cycle__isnull=True).exclude(
                Q(wallet__account__account_type='PROVIDER')
                & ~Q(account_business_cycle=F('wallet__account__business_cycle')))
    if wallet_id is not None:
        candidates = candidates.filter(wallet_id=wallet_id)
    if protection_enabled():
        from users.models import EscortProfile
        from .models import RefundDepositDeficit
        candidates = candidates.annotate(
            _refund_gap=Exists(RefundDepositDeficit.objects.filter(
                account_id=OuterRef('wallet__account_id'), remaining__gt=0)),
            _refund_profile=Exists(EscortProfile.objects.filter(
                account_id=OuterRef('wallet__account_id'), user_id=OuterRef('wallet__user_id'))))
        if enabled():
            supported_cash = Q(source_kind='DIRECT', profile__deposit_mode='CASH')
            supported_earnings = Q(source_kind__in=('DIRECT', 'PAIRED'), coin_units_per_coin=LEGACY_COIN_UNITS,
                                   profile__deposit_mode='EARNINGS')
            if wallet_id is None:
                gaps = RefundDepositDeficit.objects.filter(account_id=OuterRef('wallet__account_id'), remaining__gt=0)
                matches_wallet = Q(profile__account_id=OuterRef('wallet__account_id'), profile__user_id=OuterRef('wallet__user_id'))
                # Per-wallet priority must see an earlier hold even when that
                # hold cannot yet be released from a converted wallet.
                candidates = candidates.annotate(
                    _unsupported_cash_gap=Exists(gaps.exclude(matches_wallet & supported_cash)),
                    _unsupported_legacy_gap=Exists(gaps.exclude(matches_wallet & (supported_cash | supported_earnings))),
                ).exclude(Q(wallet__coin_units_per_coin=COIN_HUNDREDTHS) & (
                    Q(income_transaction__coin_units_per_coin=LEGACY_COIN_UNITS, _unsupported_legacy_gap=True)
                    | ~Q(income_transaction__coin_units_per_coin=LEGACY_COIN_UNITS) & Q(_unsupported_cash_gap=True)))
            candidates = candidates.exclude(
                _refund_gap=True, deposit_amount__gt=0,
                initial_deposit_debit__isnull=True).exclude(_refund_gap=True, deposit_amount__gt=0,
                initial_deposit_credit__isnull=True).exclude(
                _refund_gap=True, income_transaction__order__isnull=True).exclude(
                _refund_gap=True, _refund_profile=False).exclude(
                Q(_refund_gap=True, income_transaction__order__is_gift_snapshot=False)
                & ~Q(income_transaction__order__status='COMPLETED'))
        else:
            candidates = candidates.exclude(_refund_gap=True)
    # Scope is stored as a JSON list and can also contain legacy malformed
    # values, so use the same conservative interpretation as settlement.
    # Page before applying the requested limit: an unresolved case must not
    # prevent unrelated players' holds from being considered indefinitely.
    if limit <= 0:
        return []
    result = []
    cursor = None
    checked_wallets = {}
    while len(result) < limit:
        page_query = candidates
        if cursor is not None:
            field = 'release_at' if ordering[0] == 'release_at' else 'wallet_id'
            page_query = page_query.filter(
                Q(**{f'{field}__gt': cursor[0]}) | Q(**{field: cursor[0], 'pk__gt': cursor[1]}))
        page = list(page_query.order_by(*ordering).values_list(
            'pk', 'wallet_id', 'income_transaction__order_id', 'wallet__account_id', 'release_at',
            'amount', 'recovered_amount', 'wallet__coin_units_per_coin',
            'income_transaction__order__is_gift_snapshot')[:500])
        if not page:
            break
        cases_by_order = {}
        order_ids = {row[2] for row in page if row[2] is not None}
        clock_receipts = {}
        if wallet_id is None:
            clock_receipts = {row.subject_id: row for row in SettlementClockEvidence.objects.filter(
                subject_type='HOLD', operation='FREEZE', subject_id__in=[row[0] for row in page])}
        waiting_orders = {order.pk for order in Order.objects.filter(pk__in=order_ids).only(
            'status', 'is_gift_snapshot', 'service_clock_version', 'service_aftersale_hours', 'completed_at')
            if _legacy_service_aftersale_waiting(order, now)}
        for case in AfterSale.objects.filter(order_id__in=order_ids, status='OPEN').only(
                'order_id', 'affected_provider_account_ids'):
            cases_by_order.setdefault(case.order_id, []).append(case)
        for hold_id, candidate_wallet_id, order_id, account_id, release_at, amount, recovered, units, is_gift in page:
            if order_id in waiting_orders:
                continue
            if any(applies_to(case, account_id) for case in cases_by_order.get(order_id, ())):
                continue
            if wallet_id is None and not _freeze_clock_valid(
                    clock_receipts.get(hold_id), order_id=order_id, release_at=release_at, clock=clock):
                continue
            if wallet_id is not None:
                if recovered > amount:
                    from rest_framework.exceptions import ValidationError
                    raise ValidationError('待释放收益金额异常，请先核对')
                if recovered == amount:
                    continue
            elif enabled() and account_id and RefundDepositDeficit.objects.filter(
                    account_id=account_id, remaining__gt=0).exists():
                if candidate_wallet_id not in checked_wallets:
                    if not _repayment_evidence_ready(candidate_wallet_id, now):
                        checked_wallets[candidate_wallet_id] = None
                        continue
                    from .refund_priority import PendingHoldObservation, earliest_safe_hold
                    from rest_framework.exceptions import ValidationError
                    retry_observation = False
                    try:
                        first, reason = earliest_safe_hold(now, candidate_wallet_id)
                    except PendingHoldObservation as exc:
                        first, reason = None, str(exc.detail[0])
                        retry_observation = True
                    except (ValidationError, ClockConflict, ClockUnavailable):
                        first, reason = None, '多笔待释放收益凭证异常，请先核对'
                    checked_wallets[candidate_wallet_id] = (first, retry_observation)
                    if reason:
                        logging.getLogger(__name__).warning('%s wallet_id=%s', reason, candidate_wallet_id)
                if checked_wallets[candidate_wallet_id] is None:
                    continue
                first, retry_observation = checked_wallets[candidate_wallet_id]
                if not retry_observation and (not first or first[0] != hold_id):
                    continue
            if (wallet_id is None and units == COIN_HUNDREDTHS and is_gift
                    and not _can_schedule_exact_gift_hold(hold_id, clock)):
                continue
            result.append((hold_id, candidate_wallet_id, order_id))
            if len(result) == limit:
                break
        last = page[-1]
        cursor = (last[4] if ordering[0] == 'release_at' else last[1], last[0])
        if len(page) < 500:
            break
    return result


def _direct_income_blocked(order_id):
    # Caller has already locked the order. Intent is next in the lock order.
    from orders.direct_payment_models import DirectPaymentIntent
    return DirectPaymentIntent.objects.select_for_update().filter(order_id=order_id).exists()


def _converted_deferred_hold(hold, order, profile, wallet):
    """Prove that a deferred hold came from the old service ledger."""
    income = hold.income_transaction
    return (income.coin_units_per_coin == LEGACY_COIN_UNITS and order is not None
            and order.status == order.Status.COMPLETED and order.settled_at is not None
            and not order.is_gift_snapshot and income.tx_type == Transaction.TxType.INCOME
            and income.remark.startswith('订单收入：') and income.amount == hold.amount
            and not income.reversals.exists() and not hold.deposit_amount
            and not (hold.initial_deposit_debit_id or hold.initial_deposit_credit_id
                     or hold.deferred_deposit_debit_id or hold.deferred_deposit_credit_id)
            and 0 <= hold.deferred_deposit_percent <= 100
            and profile is not None and profile.deposit_mode in ('CASH', 'EARNINGS') and wallet.account_id is not None
            and (profile.deposit_mode == 'CASH' or hold.deferred_deposit_percent == order.service_deposit_percent)
            and hold.account_business_cycle is not None
            and hold.account_business_cycle == profile.deposit_business_cycle == wallet.account.business_cycle)


def release_due_income(*, now=None, limit=500):
    explicit_clock = now is not None
    initial_clock = require_clock(now)
    now = initial_clock.at
    with clock_scope(initial_clock):
        due = _due_income_candidates(initial_clock, limit)
    released = 0
    for hold_id, wallet_id, order_id in due:
        lifecycle_identity = None
        lifecycle_provider = None
        if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            lifecycle_identity = Wallet.objects.filter(pk=wallet_id).values('account_id', 'user_id',
                'account__account_type', 'user__role').first()
            if not lifecycle_identity:
                continue
            from club_accounts.models import ClubAccount
            is_provider = (lifecycle_identity['account__account_type'] == ClubAccount.AccountType.PROVIDER
                           or (lifecycle_identity['account_id'] is None and lifecycle_identity['user__role'] == 'PROVIDER'))
            if is_provider:
                lifecycle_provider = ClubAccount.objects.filter(pk=lifecycle_identity['account_id'],
                    account_type=ClubAccount.AccountType.PROVIDER).first()
                if not lifecycle_provider:
                    logging.getLogger(__name__).warning('收益钱包陪玩归属待核对 wallet_id=%s', wallet_id)
                    continue
                from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
                try:
                    ensure_provider_lifecycle(lifecycle_provider)
                except ProviderLifecycleError:
                    logging.getLogger(__name__).warning('收益钱包生命周期锁不可用 wallet_id=%s', wallet_id)
                    continue
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                break
            if lifecycle_provider:
                from club_accounts.provider_lifecycle import lock_provider_operation
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    logging.getLogger(__name__).warning('收益钱包生命周期锁不可用 wallet_id=%s', wallet_id)
                    continue
                if not ClubAccount.objects.filter(pk=lifecycle_provider.pk,
                        account_type=ClubAccount.AccountType.PROVIDER,
                        license_membership_active=True, business_cycle=lifecycle_provider.business_cycle).exists():
                    logging.getLogger(__name__).warning('收益钱包账号周期已变化 wallet_id=%s', wallet_id)
                    continue
            # The release ledger INSERT checks its order FK. Lock that order
            # before its wallet, matching refund/settlement and avoiding the
            # implicit wallet -> order shared-lock cycle on MySQL.
            order = None
            if order_id is not None:
                from orders.models import Order
                order = Order.objects.select_for_update().get(pk=order_id)
                # The candidate list is only a hint. Recheck under the order
                # lock before taking the wallet/hold locks. Until real channel
                # settlement exists, even a PAID test intent is not evidence
                # that income may be released.
                if _direct_income_blocked(order_id):
                    continue
                if _legacy_service_aftersale_waiting(order, now):
                    continue
                if order.gift_aftersale_hours is not None and order.aftersales.filter(status='OPEN').exists():
                    continue
            from .refund_deposit import enabled as deficit_enabled, protection_enabled as deficit_protected
            profile = None
            deferred_deposit = IncomeHold.objects.filter(pk=hold_id,
                deferred_deposit_percent__isnull=False).exists()
            if deficit_protected() or deferred_deposit:
                from orders.financial_lock import lock_order_money
                from users.models import EscortProfile
                from .models import RefundDepositDeficit
                lock_order_money()
                identity = Wallet.objects.filter(pk=wallet_id).values('user_id', 'account_id').first()
                if identity:
                    profile = EscortProfile.objects.select_for_update().filter(
                        user_id=identity['user_id'], account_id=identity['account_id']).first()
            wallet = Wallet.objects.select_for_update().get(pk=wallet_id)
            if lifecycle_identity is not None and (wallet.account_id != lifecycle_identity['account_id']
                                                   or wallet.user_id != lifecycle_identity['user_id']):
                logging.getLogger(__name__).warning('收益钱包归属已变化 wallet_id=%s', wallet_id)
                continue
            hold = IncomeHold.objects.select_for_update().get(pk=hold_id)
            if hold.released_at or hold.cancelled_at:
                continue
            if hold.wallet_id != wallet_id or hold.income_transaction.order_id != order_id:
                continue
            try:
                # Explicit attested clocks are used by outer locked workflows
                # and controlled tests. The standalone production scanner takes
                # a fresh observation after every order/wallet/hold lock wait.
                release_clock = initial_clock if explicit_clock else sample(fresh=True)
                now = release_clock.at
                if hold.release_at > now:
                    continue
                if order_id is not None and _legacy_service_aftersale_waiting(order, now):
                    continue
                _require_freeze_clock(hold, release_clock)
                if receipt(hold.income_transaction.order, 'HOLD', hold.pk, 'RELEASE') is not None:
                    raise ClockConflict('冻结收益释放回执与记录状态不一致')
            except ClockUnavailable as exc:
                logging.getLogger(__name__).warning('收益解冻时钟不可用 hold_id=%s: %s', hold.pk, exc)
                continue
            except ClockConflict as exc:
                logging.getLogger(__name__).warning('收益解冻时钟证据待核对 hold_id=%s: %s', hold.pk, exc)
                continue
            if not valid_freeze_transaction(hold):
                logging.getLogger(__name__).warning('冻结收益原流水待核对 hold_id=%s', hold.pk)
                continue
            if lifecycle_provider and hold.account_business_cycle != lifecycle_provider.business_cycle:
                logging.getLogger(__name__).warning('冻结收益所属账号周期待核对 hold_id=%s', hold.pk)
                continue
            if lifecycle_provider and order_id is not None:
                from orders.models import OrderParticipationSegment, OrderProvider
                if (order.is_gift_snapshot and order.provider_account_id == lifecycle_provider.pk
                        and order.gift_provider_business_cycle != hold.account_business_cycle):
                    logging.getLogger(__name__).warning('礼物冻结收益来源周期待核对 hold_id=%s', hold.pk)
                    continue
                seat_cycles = list(OrderProvider.objects.filter(order_id=order_id,
                    provider_account_id=lifecycle_provider.pk).values_list('provider_business_cycle', flat=True))
                segment_cycles = list(OrderParticipationSegment.objects.filter(attribution__order_id=order_id,
                    provider_account_id=lifecycle_provider.pk).values_list('provider_business_cycle', flat=True))
                if (not order.is_gift_snapshot and order.provider_account_id == lifecycle_provider.pk
                        and not seat_cycles and not segment_cycles) or any(
                        cycle != hold.account_business_cycle for cycle in seat_cycles + segment_cycles):
                    logging.getLogger(__name__).warning('冻结收益履约来源周期待核对 hold_id=%s', hold.pk)
                    continue
            if order_id is not None:
                from orders.aftersale_scope import applies_to
                if any(applies_to(case, wallet.account_id) for case in order.aftersales.filter(status='OPEN')):
                    continue
            units = wallet.coin_units_per_coin
            original_units = hold.income_transaction.coin_units_per_coin
            if original_units > units:
                logging.getLogger(__name__).warning('冻结收益原单位高于当前钱包 hold_id=%s', hold.pk)
                continue
            if units == COIN_HUNDREDTHS and order_id and order.is_gift_snapshot:
                from rest_framework.exceptions import ValidationError
                from .refund_priority import gift_hold_has_priority_evidence
                try:
                    gift_hold_has_priority_evidence(hold, release_clock)
                except (ValidationError, ClockConflict, ClockUnavailable) as exc:
                    logging.getLogger(__name__).warning('礼物收益凭证待核对 hold_id=%s reason=%s', hold.pk, exc)
                    continue
            remaining = convert_coin_units(hold.amount - hold.recovered_amount, original_units, units)
            if wallet.frozen_amount < remaining:
                raise ValueError(f'收益冻结余额不足：hold={hold.pk}')
            converted_deferred_hold = (units == COIN_HUNDREDTHS and deferred_deposit
                                       and _converted_deferred_hold(hold, order, profile, wallet))
            if units != LEGACY_COIN_UNITS and (wallet.balance + remaining > coin_amount_limit(units)
                    or (deferred_deposit and not converted_deferred_hold)):
                logging.getLogger(__name__).warning('冻结收益的钱包范围或押金记账待核对 hold_id=%s', hold.pk)
                continue
            if deficit_protected() or deferred_deposit:
                outstanding = RefundDepositDeficit.objects.filter(account_id=wallet.account_id, remaining__gt=0).exists() if wallet.account_id else False
                if converted_deferred_hold and not outstanding:
                    from .cash_deposits import verify_cash_deposit_balance
                    from .precise_earnings_deposit import verify_earnings_deposit_balance

                    platform = Wallet.objects.select_for_update().filter(account__isnull=True,
                        user__username=settings.PLATFORM_SYSTEM_USERNAME, coin_units_per_coin=units, is_active=True).first()
                    try:
                        if not platform:
                            raise ValueError('门店押金钱包待核对')
                        if profile.deposit_mode == 'EARNINGS':
                            verify_earnings_deposit_balance(profile, wallet, platform)
                        else:
                            verify_cash_deposit_balance(profile, wallet, platform, now=now)
                    except ValueError as exc:
                        logging.getLogger(__name__).warning('旧现金押金冻结收益待核对 hold_id=%s reason=%s', hold.pk, exc)
                        continue
                if outstanding and units == COIN_HUNDREDTHS:
                    supported = Q(source_kind='DIRECT', profile__deposit_mode='CASH')
                    if original_units == LEGACY_COIN_UNITS:
                        supported |= Q(source_kind__in=('DIRECT', 'PAIRED'), coin_units_per_coin=LEGACY_COIN_UNITS,
                                       profile__deposit_mode='EARNINGS')
                    if RefundDepositDeficit.objects.filter(account_id=wallet.account_id, remaining__gt=0).exclude(
                            supported, profile=profile).exists():
                        continue
                # The unlocked candidate list can race with order changes. A
                # service hold deferred during partial settlement is eligible
                # only after the whole order has completed; gifts use their
                # own payment-based clocks instead.
                if (outstanding and order_id and not order.is_gift_snapshot
                        and order.status != order.Status.COMPLETED):
                    continue
                from .income_priority_evidence import initial_deposit_verified
                if outstanding and (not deficit_enabled() or not profile or not order_id
                                    or not initial_deposit_verified(hold)):
                    # Historical holds with already-deducted ordinary deposit
                    # require reconciliation before applying the new priority.
                    continue
                if outstanding and deficit_enabled():
                    if units == COIN_HUNDREDTHS and order.is_gift_snapshot and profile.deposit_mode == 'CASH':
                        from .refund_priority import cash_gap_service_precedes_gift_hold, require_current_priority_read
                        from rest_framework.exceptions import ValidationError
                        try:
                            require_current_priority_read()
                            if cash_gap_service_precedes_gift_hold(hold, profile, release_clock, recover=True):
                                continue
                        except (ValidationError, ClockConflict, ClockUnavailable) as exc:
                            logging.getLogger(__name__).warning('礼物补差顺序待核对 hold_id=%s reason=%s', hold.pk, exc)
                            continue
                    # Other order rows are never locked here. The wallet is
                    # already locked before all hold writers, so these are
                    # current row locks and the following fact reads are RC.
                    due_holds = list(IncomeHold.objects.select_for_update().filter(
                        wallet=wallet, released_at__isnull=True, cancelled_at__isnull=True,
                        release_at__lte=now).order_by('pk').values_list('pk', flat=True)[:2])
                    if len(due_holds) > 1:
                        from .refund_priority import earliest_safe_hold, require_current_priority_read
                        from rest_framework.exceptions import ValidationError
                        try:
                            require_current_priority_read()
                            with clock_scope(release_clock):
                                first, reason = earliest_safe_hold(now, wallet.pk, recover=True)
                        except (ValidationError, ClockConflict, ClockUnavailable):
                            first, reason = None, '多笔待释放收益的当前顺序无法核对'
                        if reason or not first or first[0] != hold.pk:
                            if reason:
                                logging.getLogger(__name__).warning('%s wallet_id=%s', reason, wallet.pk)
                            continue
            before = wallet.balance
            wallet.balance += remaining
            wallet.frozen_amount -= remaining
            wallet.save(update_fields=['balance', 'frozen_amount'])
            released_tx = Transaction.objects.create(wallet=wallet, order=hold.income_transaction.order,
                                       amount=remaining, coin_units_per_coin=units, tx_type=Transaction.TxType.EARNINGS_RELEASE,
                                       balance_before=before, balance_after=wallet.balance,
                                       remark='订单收益冻结到期解冻')
            if converted_deferred_hold or (units == COIN_HUNDREDTHS and original_units == LEGACY_COIN_UNITS
                    and profile and profile.deposit_mode == 'EARNINGS') or (original_units == COIN_HUNDREDTHS and order_id
                    and order.is_gift_snapshot and order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED):
                # Save the trusted store observation before committing this new ledger row.
                Transaction.stamp_posting(now, released_tx)
            deficit_repayment = 0
            if deficit_enabled() and profile and profile.account_id and order_id and remaining:
                from .refund_deposit import apply_released_income
                try:
                    deficit_repayment = apply_released_income(
                        source=released_tx, profile=profile, wallet=wallet, hold=hold, now=release_clock,
                    )
                except (ValueError, ClockConflict, ClockUnavailable) as exc:
                    if units == LEGACY_COIN_UNITS:
                        raise
                    logging.getLogger(__name__).warning('收益补押金释放待核对 hold_id=%s reason=%s', hold.pk, exc)
                    transaction.set_rollback(True)
                    continue
            if converted_deferred_hold and profile.deposit_mode == 'EARNINGS':
                from .precise_earnings_deposit import post_deferred_earnings_deposit

                try:
                    post_deferred_earnings_deposit(hold, released_tx, profile, wallet, deficit_repayment)
                except ValueError as exc:
                    logging.getLogger(__name__).warning('延后单抵押金待核对 hold_id=%s reason=%s', hold.pk, exc)
                    transaction.set_rollback(True)
                    continue
            elif hold.deferred_deposit_percent is not None:
                percent = hold.deferred_deposit_percent
                if not profile or type(percent) is not int or not 0 <= percent <= 100:
                    raise ValueError('待处理收益押金比例或陪玩资料异常')
                ordinary = 0
                if profile.deposit_mode == 'EARNINGS':
                    ordinary = min((remaining - deficit_repayment) * percent // 100,
                                   max(profile.effective_deposit_required - profile.deposit_paid, 0))
                if ordinary:
                    from .deposit_cycle import deposit_cycle
                    deposit_cycle(profile, increase=True)
                    if wallet.balance < ordinary:
                        raise ValueError('待处理收益押金余额不足')
                    before = wallet.balance
                    wallet.balance -= ordinary
                    wallet.save(update_fields=['balance'])
                    profile.deposit_paid += ordinary
                    profile.save(update_fields=['deposit_paid', 'deposit_business_cycle'])
                    hold.deferred_deposit_debit = Transaction.objects.create(wallet=wallet, order=hold.income_transaction.order,
                        deposit_owner_id=profile.account_id, deposit_business_cycle=profile.deposit_business_cycle,
                        amount=-ordinary, tx_type=Transaction.TxType.DEPOSIT,
                        balance_before=before, balance_after=wallet.balance,
                        remark=f'订单净收益抵扣押金（{percent}%，延后处理）')
                    platform = get_platform_wallet(for_update=True)
                    if platform.coin_units_per_coin != LEGACY_COIN_UNITS or profile.deposit_paid_tail_hundredths:
                        raise ValueError('延后抵扣押金的记账单位待核对')
                    before_platform = platform.balance
                    platform.balance += ordinary
                    platform.save(update_fields=['balance'])
                    hold.deferred_deposit_credit = Transaction.objects.create(wallet=platform, order=hold.income_transaction.order,
                        deposit_pair=hold.deferred_deposit_debit,
                        deposit_owner_id=profile.account_id, deposit_business_cycle=profile.deposit_business_cycle,
                        amount=ordinary, tx_type=Transaction.TxType.DEPOSIT_INCOME,
                        balance_before=before_platform, balance_after=platform.balance,
                        remark='订单净收益抵扣押金')
            hold.released_at = now
            hold.release_transaction = released_tx
            hold.save(update_fields=['released_at', 'release_transaction', 'deferred_deposit_debit', 'deferred_deposit_credit'])
            record(hold.income_transaction.order, 'HOLD', hold.pk, 'RELEASE', release_clock,
                   deadline_at=hold.release_at)
            from .notifier import notify_wallet_update
            transaction.on_commit(lambda wallet=wallet: notify_wallet_update(wallet))
            released += 1
    return released
