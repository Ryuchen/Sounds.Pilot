"""Verify an earnings deduction against the posted income and both deposit movements."""
from django.conf import settings
from django.db.models import Q

from .models import PreciseEarningsDeposit, Transaction, get_platform_wallet
from .money import (COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS,
                    coin_amount_limit, convert_coin_units)


_POSTING_RELATIONS = (
    'profile', 'income_transaction__wallet', 'income_transaction__order',
    'provider_transaction', 'store_transaction__wallet__user',
)


def _valid_transaction(tx, kind, units=COIN_HUNDREDTHS):
    return (tx.tx_type == kind and tx.status == Transaction.Status.SUCCESS
            and tx.coin_units_per_coin == units and not tx.reversal_of_id
            and tx.balance_before + tx.amount == tx.balance_after and not tx.reversals.exists())


def post_deferred_earnings_deposit(hold, source, profile, wallet, repaid):
    """Post the ordinary deduction after this release's refund repayment."""
    from .deposit_cycle import deposit_cycle

    percent = hold.deferred_deposit_percent
    target = convert_coin_units(profile.effective_deposit_required, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    paid_before = profile.deposit_paid_hundredths
    amount = min((source.amount - repaid) * percent // 100, max(target - paid_before, 0))
    if not amount:
        return
    platform = get_platform_wallet(for_update=True)
    if (not platform.is_active or platform.coin_units_per_coin != COIN_HUNDREDTHS
            or wallet.balance < amount or platform.balance + amount > coin_amount_limit(COIN_HUNDREDTHS)):
        raise ValueError('延后收益抵扣的押金余额待核对')
    cycle = deposit_cycle(profile, increase=True)
    paid_after = paid_before + amount
    same_facts = {'order_id': source.order_id, 'coin_units_per_coin': COIN_HUNDREDTHS,
                  'deposit_owner_id': profile.account_id, 'deposit_business_cycle': cycle}
    hold.deferred_deposit_debit = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.DEPOSIT,
        amount=-amount, balance_before=wallet.balance, balance_after=wallet.balance - amount,
        remark=f'订单净收益抵扣押金（{percent}%，延后处理）', **same_facts)
    hold.deferred_deposit_credit = Transaction.objects.create(wallet=platform, tx_type=Transaction.TxType.DEPOSIT_INCOME,
        deposit_pair=hold.deferred_deposit_debit, amount=amount,
        balance_before=platform.balance, balance_after=platform.balance + amount,
        remark='订单净收益抵扣押金', **same_facts)
    if hold.deferred_deposit_debit.created_at < source.created_at:
        Transaction.stamp_posting(max(source.created_at, hold.deferred_deposit_credit.created_at),
                                  hold.deferred_deposit_debit, hold.deferred_deposit_credit)
    wallet.balance -= amount
    wallet.save(update_fields=['balance'])
    platform.balance += amount
    platform.save(update_fields=['balance'])
    profile.deposit_paid, profile.deposit_paid_tail_hundredths = divmod(paid_after, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
    profile.save(update_fields=['deposit_paid', 'deposit_paid_tail_hundredths', 'deposit_business_cycle'])
    PreciseEarningsDeposit.objects.create(income_transaction=hold.income_transaction,
        provider_transaction=hold.deferred_deposit_debit, store_transaction=hold.deferred_deposit_credit,
        profile=profile, account_business_cycle=cycle, income_percent=percent,
        deposit_required=target, paid_before=paid_before, paid_after=paid_after)


def verify_earnings_deposit(posting):
    income, debit, credit = posting.income_transaction, posting.provider_transaction, posting.store_transaction
    amount = posting.paid_after - posting.paid_before
    cycle = posting.account_business_cycle
    order = income.order
    source, repaid = income, 0
    if income.coin_units_per_coin == LEGACY_COIN_UNITS:
        source, repaid = _deferred_income_source(posting)
    if (not order or not income.wallet.account_id or amount <= 0 or not cycle
            or income.wallet.account_id != posting.profile.account_id or income.wallet.user_id != posting.profile.user_id
            or order.service_deposit_percent != posting.income_percent
            or amount != min((source.amount - repaid) * posting.income_percent // 100,
                             posting.deposit_required - posting.paid_before)
            or any(row.order_id != order.pk or row.deposit_owner_id != income.wallet.account_id
                   or row.deposit_business_cycle != cycle for row in (debit, credit))
            or debit.wallet_id != income.wallet_id or debit.amount != -amount or credit.amount != amount
            or credit.wallet.account_id or not credit.wallet.user
            or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or not source.pk < debit.pk < credit.pk or credit.deposit_pair_id != debit.pk
            or debit.balance_before != source.balance_after - repaid
            or not _valid_transaction(income, Transaction.TxType.INCOME, income.coin_units_per_coin)
            or not _valid_transaction(debit, Transaction.TxType.DEPOSIT)
            or not _valid_transaction(credit, Transaction.TxType.DEPOSIT_INCOME)):
        raise ValueError('收益抵扣押金的原收益或配对流水待核对')
    return amount


def _deferred_income_source(posting):
    from .income import verify_converted_release
    from .models import IncomeHold, RefundDepositIncomeApplication
    from .refund_deposit import verify_income_repayment

    hold = IncomeHold.objects.filter(income_transaction=posting.income_transaction).select_related(
        'income_transaction', 'freeze_transaction', 'release_transaction').first()
    debit, credit = posting.provider_transaction, posting.store_transaction
    if (not hold or not hold.released_at or hold.cancelled_at
            or hold.account_business_cycle != posting.account_business_cycle
            or hold.deferred_deposit_percent != posting.income_percent
            or (hold.deferred_deposit_debit_id, hold.deferred_deposit_credit_id) != (debit.pk, credit.pk)):
        raise ValueError('单抵押金的原冻结、解冻与配对凭证待核对')
    verify_converted_release(hold)
    source = hold.release_transaction
    if not source.created_at <= debit.created_at <= credit.created_at:
        raise ValueError('单抵押金的解冻时钟待核对')
    application = RefundDepositIncomeApplication.objects.filter(source_transaction=source).first()
    if not application:
        return source, 0
    total = 0
    for row in application.repayments.order_by('provider_transaction_id'):
        if (row.deficit.account_business_cycle != hold.account_business_cycle
                or not source.pk < row.provider_transaction_id < row.store_transaction_id < debit.pk
                or row.provider_transaction.balance_before != source.balance_after - total):
            raise ValueError('单抵押金的先行退款补差待核对')
        total += verify_income_repayment(row, credit.wallet)
    if (application.profile_id != posting.profile_id or application.account_id != source.wallet.account_id
            or application.available_amount != source.amount or application.applied_amount != total):
        raise ValueError('单抵押金的先行退款补差待核对')
    return source, total


def verify_order_deposits(order, *, income_cycles, verified_addon_debits=(), later_addon_debits=(), before=None):
    from orders.precise_settlement import assignment_precedes_deposit_gap
    from .income import valid_release_transaction
    from .models import IncomeHold, RefundDepositRecoveryPermit, RefundDepositRepayment
    from .refund_deposit import _verify_direct_deficit

    postings = (PreciseEarningsDeposit.objects.filter(income_transaction__order=order)
                .select_related(*_POSTING_RELATIONS))
    if before is not None:
        postings = postings.filter(Q(income_transaction__coin_units_per_coin=COIN_HUNDREDTHS,
                                      income_transaction__created_at__lt=before)
            | Q(provider_transaction__created_at__lt=before) | Q(store_transaction__created_at__lt=before))
    movements = set(verified_addon_debits)
    for posting in postings:
        if income_cycles.get(posting.income_transaction_id) != posting.account_business_cycle:
            raise ValueError('押金抵扣没有可核对的原席位收益')
        verify_earnings_deposit(posting)
        movements.update((posting.provider_transaction_id, posting.store_transaction_id))
    repaid = RefundDepositRepayment.objects.filter(application__source_transaction__order=order).select_related(
        'deficit__profile', 'application__source_transaction', 'provider_transaction__wallet', 'store_transaction__wallet__user')
    if before is not None:
        repaid = repaid.filter(Q(application__source_transaction__created_at__lt=before)
            | Q(provider_transaction__created_at__lt=before) | Q(store_transaction__created_at__lt=before))
    for repayment in repaid:
        application, gap = repayment.application, repayment.deficit
        source = application.source_transaction
        cycle = income_cycles.get(source.pk)
        if source.tx_type == Transaction.TxType.EARNINGS_RELEASE:
            hold = IncomeHold.objects.filter(release_transaction=source).select_related(
                'income_transaction', 'release_transaction').first()
            if hold and valid_release_transaction(hold):
                cycle = income_cycles.get(hold.income_transaction_id)
        permits = list(RefundDepositRecoveryPermit.objects.filter(
                profile_id=gap.profile_id, account_id=gap.account_id, order=order, income_application=application,
                closed_at__isnull=False, close_reason__in=('GAP_PAID', 'INCOME_SETTLED')).values_list('created_at', 'closed_at')[:2])
        if not cycle or gap.account_business_cycle != cycle or application.created_at < source.created_at:
            raise ValueError('补押金缺少原席位收入及接单凭证')
        if permits:
            if len(permits) != 1 or permits[0][0] > source.created_at or permits[0][1] < permits[0][0]:
                raise ValueError('补押金缺少原席位收入及接单凭证')
        else:
            plan = order.precise_settlement
            share = plan.shares.filter(provider_account_id=gap.account_id).select_related('assignment').first()
            if not share or not assignment_precedes_deposit_gap(plan, share, gap):
                raise ValueError('补押金缺少原席位收入及接单凭证')
        _verify_direct_deficit(gap, repayment.store_transaction.wallet, lock=False)
        movements.update((repayment.provider_transaction_id, repayment.store_transaction_id))
    observed = order.transactions.filter(status=Transaction.Status.SUCCESS,
        tx_type__in=(Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME))
    if before is not None:
        observed = observed.filter(created_at__lt=before)
    if movements != set(observed.exclude(pk__in=later_addon_debits).values_list('pk', flat=True)):
        raise ValueError('订单存在未核对的押金流水')


def verify_deposit_refund_pair(refund, credit, *, account_id, cycle, units=COIN_HUNDREDTHS):
    if (refund.amount <= 0 or refund.order_id or not refund.operator_account_id
            or refund.wallet.account_id != account_id or refund.deposit_owner_id != account_id
            or refund.deposit_business_cycle != cycle
            or not _valid_transaction(refund, Transaction.TxType.DEPOSIT, units)
            or not credit or credit.deposit_pair_id != refund.pk or credit.amount != -refund.amount
            or credit.order_id or credit.deposit_owner_id != account_id or credit.deposit_business_cycle != cycle
            or credit.operator_account_id != refund.operator_account_id or credit.wallet.account_id
            or not credit.wallet.user or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or not _valid_transaction(credit, Transaction.TxType.DEPOSIT_INCOME, units)):
        raise ValueError('陪玩退押金缺少可核对的门店配对凭证')
    return refund.amount


def verify_earnings_deposit_balance(profile, wallet, store_wallet, *, lock=True):
    """Reconcile the current cycle while the profile and both wallets are locked."""
    from .models import RefundDepositDeficit, RefundDepositRepayment
    from .refund_deposit import (_verify_deposit_sources, _verify_direct_deficit, verify_income_repayment,
                                 verify_legacy_paired_gap)

    cycle = profile.deposit_business_cycle
    deposits = list(wallet.transactions.filter(tx_type=Transaction.TxType.DEPOSIT,
        status=Transaction.Status.SUCCESS, deposit_owner_id=profile.account_id,
        deposit_business_cycle=cycle).order_by('pk'))
    legacy = [row for row in deposits if row.coin_units_per_coin == LEGACY_COIN_UNITS]
    _verify_deposit_sources(profile, wallet, legacy, store_wallet, lock=lock)
    postings = {row.provider_transaction_id: row for row in PreciseEarningsDeposit.objects.filter(
        profile=profile, account_business_cycle=cycle).select_related(*_POSTING_RELATIONS)}
    repayments = {row.provider_transaction_id: row for row in RefundDepositRepayment.objects.filter(
        deficit__profile=profile, deficit__account_business_cycle=cycle,
        provider_transaction__coin_units_per_coin=COIN_HUNDREDTHS).select_related(
            'deficit', 'application__source_transaction', 'provider_transaction', 'store_transaction')}
    direct = {}
    for deficit in RefundDepositDeficit.objects.filter(profile=profile, account_business_cycle=cycle).select_related(
            'source_store_transaction', 'source_provider_transaction'):
        if deficit.source_kind == 'DIRECT':
            direct[deficit.source_store_transaction_id] = deficit
        else:
            verify_legacy_paired_gap(deficit, wallet, store_wallet, lock=lock)
    movements = {row.pk: row for row in deposits}
    remaining = 0
    for pk in sorted(set(movements) | set(direct)):
        if pk in direct:
            deficit = direct[pk]
            _verify_direct_deficit(deficit, store_wallet, lock=lock)
            remaining -= deficit.amount_hundredths
            if remaining < 0:
                raise ValueError('陪玩押金原退款扣款超过历史已缴')
            continue
        row = movements[pk]
        next_balance = remaining - convert_coin_units(row.amount, row.coin_units_per_coin, COIN_HUNDREDTHS)
        if row.coin_units_per_coin == COIN_HUNDREDTHS:
            if row.amount < 0:
                repayment = repayments.pop(row.pk, None)
                if repayment:
                    if verify_income_repayment(repayment, store_wallet, lock=lock) != next_balance - remaining:
                        raise ValueError('陪玩已缴押金与原收益补差凭证不一致')
                else:
                    posting = postings.pop(row.pk, None)
                    if not posting or (posting.paid_before, posting.paid_after) != (remaining, next_balance):
                        raise ValueError('陪玩已缴押金与原收益抵扣凭证不一致')
                    verify_earnings_deposit(posting)
            else:
                counterpart = store_wallet.transactions.filter(deposit_pair=row).first()
                verify_deposit_refund_pair(row, counterpart, account_id=profile.account_id, cycle=cycle)
        if next_balance < 0:
            raise ValueError('陪玩已缴押金发生未核对的超额退还')
        remaining = next_balance
    if postings or repayments or remaining != profile.deposit_paid_hundredths:
        raise ValueError('陪玩已缴押金与原资金凭证不一致')
    return remaining

