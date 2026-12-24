"""Refund deposit deficits and idempotent allocation of released income.

Callers must hold the order, money mutex and provider profile/wallet locks in
the existing global order. A refund deficit may be registered only from both
real deposit recovery ledger lines of the same refund; current legacy refund
flows are not automatically opted in until their source priority is updated.
"""
from django.conf import settings
from django.db.models import Q
from stores.db import transaction

from .settlement_clocks import require_clock
from .money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units

from .models import (RefundDepositCashRepayment, RefundDepositDeficit, RefundDepositIncomeApplication, RefundDepositRepayment,
                     Transaction, Wallet, get_platform_wallet)

MAX_LEDGER_AMOUNT = 2147483647


def enabled():
    return bool(getattr(settings, 'REFUND_DEPOSIT_DEFICIT_ENABLED', False))


def protection_enabled():
    return (enabled() or bool(getattr(settings, 'REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED', False))
            or bool(getattr(settings, 'REFUND_DEPOSIT_RECOVERY_ENFORCE_ENABLED', False)))


def _atomic():
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('退款押金缺口操作必须在门店事务内执行')


def _valid(tx, *, kind, amount, wallet_id, order_id, units=LEGACY_COIN_UNITS):
    return bool(tx and tx.wallet_id == wallet_id and tx.order_id == order_id and tx.tx_type == kind
        and tx.status == Transaction.Status.SUCCESS and tx.amount == amount and tx.coin_units_per_coin == units
        and tx.balance_after == tx.balance_before + tx.amount)


def cash_repayment_hundredths(row):
    return convert_coin_units(row.amount, row.coin_units_per_coin, COIN_HUNDREDTHS)


def income_repayment_hundredths(row):
    return convert_coin_units(row.amount, row.application.source_transaction.coin_units_per_coin, COIN_HUNDREDTHS)


def _set_remaining(deficit, amount_hundredths, units, clock):
    deficit.remaining = convert_coin_units(amount_hundredths, COIN_HUNDREDTHS, units)
    deficit.remaining_coin_units_per_coin = units
    if not deficit.remaining:
        clock = require_clock(clock)
        deficit.closed_at = clock.at
    deficit.save(update_fields=['remaining', 'remaining_coin_units_per_coin', 'closed_at'])
    return clock


def _valid_gap_cash_topup(topup, platform):
    from .cash_deposits import valid_cash_topup
    return bool(topup.kind == 'SUPPLEMENT' and not topup.source_registration_id and (topup.reference_key or topup.proof_key)
                and topup.paid_after * COIN_HUNDREDTHS_PER_LEGACY_UNIT + topup.paid_tail_hundredths
                    <= topup.target_snapshot * COIN_HUNDREDTHS_PER_LEGACY_UNIT
                and topup.platform_transaction.wallet_id == platform.pk and valid_cash_topup(topup))


def _cash_repaid(deficit, platform, *, lock=True):
    """Reconcile real offline receipts and return the allocations in hundredths."""
    rows = deficit.cash_repayments.select_related('topup__platform_transaction')
    if lock:
        rows = rows.select_for_update()
    total_repaid = 0
    for row in rows:
        topup = row.topup
        allocations = topup.refund_gap_repayments.select_related('deficit')
        allocations = list(allocations.select_for_update() if lock else allocations)
        total = sum(cash_repayment_hundredths(item) for item in allocations)
        if (topup.profile_id != deficit.profile_id or topup.account_id != deficit.account_id
                or not deficit.account_business_cycle
                or topup.account_business_cycle != deficit.account_business_cycle
                or not _valid_gap_cash_topup(topup, platform) or not 0 < total <= topup.amount * COIN_HUNDREDTHS_PER_LEGACY_UNIT
                or (topup.platform_transaction.coin_units_per_coin == LEGACY_COIN_UNITS
                    and any(item.coin_units_per_coin != LEGACY_COIN_UNITS for item in allocations))
                or any(item.deficit.profile_id != topup.profile_id or item.deficit.account_id != topup.account_id
                       or item.deficit.account_business_cycle != topup.account_business_cycle
                       for item in allocations)):
            raise ValueError('线下补差与退款押金缺口凭证不一致')
        total_repaid += cash_repayment_hundredths(row)
    return total_repaid


def verify_precise_cash_topup_replay(topup, *, lock=True):
    _atomic()
    platform = topup.platform_transaction.wallet
    if lock:
        platform = Wallet.objects.select_for_update().filter(pk=platform.pk).first()
    invalid = topup.refund_gap_repayments.exclude(deficit__source_kind='DIRECT', deficit__profile_id=topup.profile_id,
        deficit__account_id=topup.account_id, deficit__account_business_cycle=topup.account_business_cycle)
    if not platform or not _valid_gap_cash_topup(topup, platform) or invalid.exists():
        raise ValueError('原线下补差凭证待核对')
    deficits = RefundDepositDeficit.objects.filter(
        profile_id=topup.profile_id, account_id=topup.account_id, account_business_cycle=topup.account_business_cycle,
        source_kind='DIRECT').order_by('pk')
    if lock:
        deficits = deficits.select_for_update()
    for deficit in deficits:
        _verify_direct_deficit(deficit, platform, lock=lock)


def apply_cash_topup_locked(*, topup, profile, platform):
    """Allocate this real offline receipt to the oldest verified deficits.

    The caller holds the profile and platform wallet and writes the receipt in
    the same transaction. No provider wallet or second cash ledger is created.
    """
    _atomic()
    deficits = list(RefundDepositDeficit.objects.select_for_update().filter(
        profile=profile, remaining__gt=0).order_by('created_at', 'pk'))
    if not deficits:
        return 0
    from .deposit_cycle import deposit_cycle
    cycle = deposit_cycle(profile)
    if topup.account_business_cycle != cycle or any(row.account_business_cycle != cycle for row in deficits):
        raise ValueError('退款押金补差账号周期待核对')
    if any(row.profile_id != profile.pk or row.account_id != profile.account_id for row in deficits):
        raise ValueError('退款押金缺口账号归属待核对')
    if not enabled():
        raise ValueError('退款押金缺口尚未接通线下补差，请先核对')
    if (topup.profile_id != profile.pk or topup.account_id != profile.account_id
            or topup.paid_after != profile.deposit_paid or topup.paid_tail_hundredths != profile.deposit_paid_tail_hundredths
            or not _valid_gap_cash_topup(topup, platform)
            or topup.refund_gap_repayments.exists()):
        raise ValueError('线下押金补差凭证异常')
    for deficit in deficits:
        if deficit.source_kind == 'DIRECT':
            _verify_direct_deficit(deficit, platform)
        else:
            verified = register_refund_deficit(refund=deficit.refund, profile=profile,
                provider_transaction=deficit.source_provider_transaction, store_transaction=deficit.source_store_transaction)
            if verified.pk != deficit.pk:
                raise ValueError('退款押金缺口原始凭证异常')
            paid = _repaid_hundredths(deficit, platform)
            if paid + deficit.remaining_hundredths != deficit.amount_hundredths or deficit.closed_at:
                raise ValueError('退款押金缺口历史记录不一致')
    available = topup.amount * COIN_HUNDREDTHS_PER_LEGACY_UNIT
    clock = None
    for deficit in deficits:
        if not available:
            break
        remaining = deficit.remaining_hundredths
        amount = min(available, remaining)
        units = deficit.remaining_coin_units_per_coin
        if amount % COIN_HUNDREDTHS_PER_LEGACY_UNIT:
            units = COIN_HUNDREDTHS
        RefundDepositCashRepayment.objects.create(topup=topup, deficit=deficit, coin_units_per_coin=units,
            amount=convert_coin_units(amount, COIN_HUNDREDTHS, units))
        clock = _set_remaining(deficit, remaining - amount, units, clock)
        available -= amount
    if not RefundDepositDeficit.objects.filter(profile=profile, account_id=profile.account_id, remaining__gt=0).exists():
        from .models import RefundDepositRecoveryPermit
        permits = list(RefundDepositRecoveryPermit.objects.select_for_update().filter(
            profile=profile, closed_at__isnull=True))
        if len(permits) > 1 or any(row.profile_id != profile.pk or row.account_id != profile.account_id for row in permits):
            raise ValueError('陪玩存在多个未关闭的补差机会')
        if permits:
            permit = permits[0]
            clock = require_clock(clock)
            permit.closed_at, permit.close_reason, permit.cash_topup = clock.at, 'CASH_GAP_PAID', topup
            permit.save(update_fields=['closed_at', 'close_reason', 'cash_topup'])
    return topup.amount * COIN_HUNDREDTHS_PER_LEGACY_UNIT - available


def register_refund_deficit(*, refund, profile, provider_transaction, store_transaction):
    """Attach a deficit to paired, already-posted deposit recovery facts."""
    _atomic()
    if not enabled():
        raise ValueError('退款押金缺口功能未启用')
    if not profile.account_id or not refund.pk or not provider_transaction or not store_transaction:
        raise ValueError('退款、陪玩或押金凭证不完整')
    amount = provider_transaction.amount
    if type(amount) is not int or amount <= 0:
        raise ValueError('退款扣押金金额无效')
    wallet = provider_transaction.wallet
    platform = get_platform_wallet(for_update=True)
    if (wallet.account_id != profile.account_id or wallet.user_id != profile.user_id
            or provider_transaction.deposit_owner_id != profile.account_id
            or store_transaction.deposit_owner_id != profile.account_id
            or not provider_transaction.deposit_business_cycle
            or store_transaction.deposit_business_cycle != provider_transaction.deposit_business_cycle
            or store_transaction.deposit_pair_id != provider_transaction.pk
            or not _valid(provider_transaction, kind='DEPOSIT', amount=amount, wallet_id=wallet.pk, order_id=refund.order_id)
            or not _valid(store_transaction, kind='DEPOSIT_INCOME', amount=-amount, wallet_id=platform.pk, order_id=refund.order_id)):
        raise ValueError('退款押金两侧流水不匹配')
    provider_recovery = refund.recovery_lines.filter(source='DEPOSIT', amount=amount,
        reversal_transaction=provider_transaction, wallet=wallet).first()
    store_recovery = refund.recovery_lines.filter(source='DEPOSIT', amount=-amount,
        reversal_transaction=store_transaction, wallet=platform).first()
    if (not provider_recovery or not store_recovery
            or provider_recovery.original_transaction_id != provider_transaction.reversal_of_id
            or store_recovery.original_transaction_id != store_transaction.reversal_of_id):
        raise ValueError('退款缺少可核验的押金追回记录')
    existing = RefundDepositDeficit.objects.filter(source_provider_transaction=provider_transaction).first()
    if existing:
        if (existing.refund_id != refund.pk or existing.profile_id != profile.pk or existing.account_id != profile.account_id
                or existing.amount != amount or existing.source_store_transaction_id != store_transaction.pk
                or existing.account_business_cycle != provider_transaction.deposit_business_cycle):
            raise ValueError('押金缺口登记与原退款不一致')
        return existing
    if RefundDepositDeficit.objects.filter(source_store_transaction=store_transaction).exists():
        raise ValueError('退款押金流水已关联其他缺口')
    from .deposit_cycle import deposit_cycle
    cycle = deposit_cycle(profile)
    if profile.deposit_business_cycle != cycle or provider_transaction.deposit_business_cycle != cycle:
        raise ValueError('退款押金来源周期待核对')
    return RefundDepositDeficit.objects.create(refund=refund, profile=profile, account_id=profile.account_id,
        account_business_cycle=cycle,
        amount=amount, remaining=amount, source_provider_transaction=provider_transaction,
        source_store_transaction=store_transaction)


def direct_deficit_debit(deficit, platform, *, lock=False):
    tx = (Transaction.objects.select_for_update().get(pk=deficit.source_store_transaction_id)
          if lock else deficit.source_store_transaction)
    source = deficit.addon_refund if deficit.addon_refund_id else deficit.refund
    key = (f'addon:{deficit.addon_refund_id}:{deficit.profile_id}' if deficit.addon_refund_id
           else f'{deficit.refund_id}:{deficit.profile_id}')
    if (not source or deficit.source_kind != 'DIRECT' or deficit.source_provider_transaction_id is not None
            or deficit.direct_key != key
            or deficit.account_id != deficit.profile.account_id
            or not deficit.account_business_cycle or tx.deposit_owner_id != deficit.account_id
            or tx.deposit_business_cycle != deficit.account_business_cycle
            or not _valid(tx, kind='DEPOSIT_INCOME', amount=-deficit.amount,
                          wallet_id=platform.pk, order_id=source.order_id, units=deficit.coin_units_per_coin)
            or tx.reversal_of_id or (tx.reversals.select_for_update() if lock else tx.reversals).exists()):
        raise ValueError('退款押金直接扣款凭证异常')
    if platform.coin_units_per_coin == COIN_HUNDREDTHS:
        operators = ((source.legacy_operator_id, source.operator_id) if deficit.addon_refund_id
                     else (source.operator_id, source.operator_account_id))
        from orders.gift_refund_deposit import applies

        if (tx.deposit_pair_id or not operators[1] or (not operators[0] and not applies(deficit))
                or (tx.operator_id, tx.operator_account_id) != operators):
            raise ValueError('原退款押金扣款经办或配对来源待核对')
    return tx


def _verify_direct_deficit(deficit, platform, *, lock=True, mixed_origin_already_verified=False):
    direct_deficit_debit(deficit, platform, lock=lock)
    from orders.gift_refund_deposit import applies
    from orders.main_order_waiver import verify_waiver_deposit_origin, waiver_evidence

    waiver = deficit.refund_id and waiver_evidence(deficit.refund)
    if waiver:
        verify_waiver_deposit_origin(deficit)

    if applies(deficit):
        from orders.precise_gift_refunds import posted_gift_refund

        proof = posted_gift_refund(deficit.refund.order, deficit.refund)
        if not proof or not proof.deposit or proof.deposit.deficit.pk != deficit.pk:
            raise ValueError('礼物退款的押金补足凭证待核对')
    if deficit.addon_refund_id and deficit.coin_units_per_coin == COIN_HUNDREDTHS:
        from orders.addon_refund import _execution_receipt

        if not _execution_receipt(deficit.addon_refund.proposal, deficit.addon_refund):
            raise ValueError('加购退款的原押金缺口凭证待核对')
    if deficit.refund_id and not waiver and deficit.coin_units_per_coin == COIN_HUNDREDTHS and not mixed_origin_already_verified:
        from rest_framework.exceptions import ValidationError
        from orders.points_native_transfer_refund import signed
        from orders.points_native_transfer_recovery import verify as verify_points_recovery
        from orders.precise_negotiation import verify_mixed_full_deposit_origin

        try:
            refund = deficit.refund
            posting = getattr(getattr(refund, 'points_refund', None), 'negotiation_posting', None)
            if posting and signed(posting.proposal):
                verify_points_recovery(refund.order, posting, refund)
            else:
                verify_mixed_full_deposit_origin(deficit)
        except ValidationError as exc:
            raise ValueError('混合退款的原押金扣款凭证待核对') from exc
    repayments = deficit.repayments.select_related('application__source_transaction',
        'provider_transaction__wallet', 'store_transaction')
    repayments = list(repayments.select_for_update() if lock else repayments)
    paid = sum(income_repayment_hundredths(row) for row in repayments) + _cash_repaid(deficit, platform, lock=lock)
    if (paid + deficit.remaining_hundredths != deficit.amount_hundredths
            or bool(deficit.closed_at) != (deficit.remaining == 0)):
        raise ValueError('退款押金缺口余额与还款流水不一致')
    for row in repayments:
        verify_income_repayment(row, platform, lock=lock)
    return paid


def _repaid_hundredths(deficit, platform, *, lock=True):
    repayments = deficit.repayments.select_related('application__source_transaction')
    if lock:
        repayments = repayments.select_for_update()
    return sum(income_repayment_hundredths(row) for row in repayments) + _cash_repaid(deficit, platform, lock=lock)


def verify_income_repayment(row, platform, *, lock=False):
    """Verify the original income and both real movements in the source's unit."""
    deficit, application = row.deficit, row.application
    source, provider, store = application.source_transaction, row.provider_transaction, row.store_transaction
    units = source.coin_units_per_coin

    def reversed_entry(entry):
        reversals = entry.reversals.select_for_update() if lock else entry.reversals
        return bool(entry.reversal_of_id or reversals.exists())

    allocation_total = sum(application.repayments.values_list('amount', flat=True))
    if (application.account_id != deficit.account_id or application.profile_id != deficit.profile_id
            or not deficit.account_business_cycle or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or (units == COIN_HUNDREDTHS and not _verify_exact_repayment_source(source, deficit, platform, lock=lock))
            or provider.deposit_owner_id != deficit.account_id or store.deposit_owner_id != deficit.account_id
            or provider.deposit_business_cycle != deficit.account_business_cycle
            or store.deposit_business_cycle != deficit.account_business_cycle
            or store.deposit_pair_id != provider.pk
            or platform.account_id or not platform.user or platform.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or provider.wallet.account_id != deficit.account_id or provider.wallet.user_id != deficit.profile.user_id
            or source.wallet_id != provider.wallet_id or source.status != Transaction.Status.SUCCESS
            or source.tx_type not in ('INCOME', 'GIFT', 'EARNINGS_RELEASE')
            or not 0 < row.amount <= application.applied_amount <= source.amount
            or allocation_total != application.applied_amount
            or source.balance_after != source.balance_before + source.amount
            or application.available_amount != source.amount or not source.pk < provider.pk < store.pk
            or not _valid(provider, kind='DEPOSIT', amount=-row.amount, wallet_id=source.wallet_id,
                          order_id=source.order_id, units=units)
            or not _valid(store, kind='DEPOSIT_INCOME', amount=row.amount, wallet_id=platform.pk,
                          order_id=source.order_id, units=units)
            or any(reversed_entry(entry) for entry in (source, provider, store))):
        raise ValueError('退款押金还款配对凭证异常')
    return income_repayment_hundredths(row)


def _verify_exact_repayment_source(source, deficit, platform, *, lock):
    from .income import valid_release_transaction, verify_converted_release
    from .models import IncomeHold

    direct = deficit.source_kind == 'DIRECT'
    hold = IncomeHold.objects.filter(release_transaction=source).select_related('income_transaction', 'release_transaction').first()
    if source.tx_type != Transaction.TxType.EARNINGS_RELEASE:
        return direct and hold is None
    if not hold or not hold.released_at or hold.cancelled_at or not valid_release_transaction(hold):
        return False
    if hold.income_transaction.coin_units_per_coin == COIN_HUNDREDTHS:
        return direct
    if not direct:
        if deficit.source_store_transaction_id >= source.pk:
            return False
        _verify_legacy_paired_deficit(deficit, source.wallet, platform, lock=lock)
    if not direct or hold.deferred_deposit_percent is not None or deficit.profile.deposit_mode == 'EARNINGS':
        if hold.wallet_id != source.wallet_id or hold.account_business_cycle != deficit.account_business_cycle:
            return False
        verify_converted_release(hold)
    return True


def _verify_legacy_paired_deficit(deficit, wallet, platform, *, lock=True):
    debit, credit = deficit.source_provider_transaction, deficit.source_store_transaction
    if (deficit.source_kind != 'PAIRED' or deficit.coin_units_per_coin != LEGACY_COIN_UNITS
            or not debit or not credit or (wallet.account_id, wallet.user_id) != (deficit.account_id, deficit.profile.user_id)
            or not deficit.account_business_cycle or not deficit.refund_id or debit.amount != deficit.amount
            or credit.amount != -deficit.amount or credit.deposit_pair_id != debit.pk
            or debit.order_id != deficit.refund.order_id or credit.order_id != debit.order_id
            or any(tx.deposit_business_cycle != deficit.account_business_cycle or tx.deposit_owner_id != deficit.account_id
                   or tx.reversals.exists() for tx in (debit, credit))):
        raise ValueError('旧退款押金的配对来源待核对')
    _verify_deposit_sources(deficit.profile, wallet, [debit], platform, lock=lock)


def verify_legacy_paired_gap(deficit, wallet, platform, *, lock=True):
    _verify_legacy_paired_deficit(deficit, wallet, platform, lock=lock)
    repayments = deficit.repayments.select_related('application__source_transaction', 'provider_transaction', 'store_transaction')
    if lock:
        repayments = repayments.select_for_update()
    paid = sum(verify_income_repayment(row, platform, lock=lock) for row in repayments)
    paid += _cash_repaid(deficit, platform, lock=lock)
    if (paid + deficit.remaining_hundredths != deficit.amount_hundredths
            or bool(deficit.closed_at) != (deficit.remaining == 0)):
        raise ValueError('旧退款押金缺口余额与还款流水不一致')
    return paid


def verify_gift_release_repayment(hold):
    """Return the deposit movements proved by this gift's release application."""
    source = hold.release_transaction
    application = RefundDepositIncomeApplication.objects.filter(source_transaction=source).select_related('profile').first()
    if not application:
        return set()
    if (application.account_id != source.wallet.account_id or application.profile.user_id != source.wallet.user_id
            or application.available_amount != source.amount):
        raise ValueError('礼物解冻补差归属或原金额待核对')
    repayments = list(application.repayments.select_related(
        'deficit__source_store_transaction', 'provider_transaction', 'store_transaction__wallet__user'))
    if application.applied_amount != sum(row.amount for row in repayments):
        raise ValueError('礼物解冻补差与押金流水合计不符')
    movements = set()
    for row in repayments:
        deficit = row.deficit
        if (deficit.account_business_cycle != hold.account_business_cycle
                or deficit.source_store_transaction_id >= source.pk or income_repayment_hundredths(row) > deficit.amount_hundredths):
            raise ValueError('礼物解冻补差的原缺口或账号周期待核对')
        platform = row.store_transaction.wallet
        if deficit.source_kind == 'DIRECT':
            direct_deficit_debit(deficit, platform)
        verify_income_repayment(row, platform)
        movements.update((row.provider_transaction_id, row.store_transaction_id))
    return movements


def _verify_deposit_sources(profile, wallet, rows, platform, *, lock=True):
    """Match each provider-side deposit to an identifiable store-side fact."""
    for tx in rows:
        if tx.amount < 0 and not tx.reversal_of_id:
            repayments = RefundDepositRepayment.objects.filter(provider_transaction=tx).select_related('store_transaction', 'deficit')
            repayment = (repayments.select_for_update() if lock else repayments).first()
            if repayment:
                counterpart = repayment.store_transaction
                valid = (repayment.deficit.profile_id == profile.pk and repayment.deficit.account_id == profile.account_id
                    and repayment.amount == -tx.amount
                    and _valid(counterpart, kind='DEPOSIT_INCOME', amount=-tx.amount,
                               wallet_id=platform.pk, order_id=tx.order_id)
                    and not counterpart.reversal_of_id)
            else:
                counterparts = Transaction.objects.filter(deposit_pair=tx)
                counterpart = (counterparts.select_for_update() if lock else counterparts).first()
                valid = bool(counterpart and _valid(counterpart, kind='DEPOSIT_INCOME', amount=-tx.amount,
                    wallet_id=platform.pk, order_id=tx.order_id) and not counterpart.reversal_of_id)
        elif tx.amount > 0 and tx.reversal_of_id:
            deficits = RefundDepositDeficit.objects.filter(source_kind='PAIRED', profile=profile,
                source_provider_transaction=tx).select_related('source_store_transaction', 'refund')
            deficit = (deficits.select_for_update() if lock else deficits).first()
            counterpart = deficit.source_store_transaction if deficit else None
            provider_line = deficit.refund.recovery_lines.filter(source='DEPOSIT', reversal_transaction=tx,
                original_transaction_id=tx.reversal_of_id, wallet=wallet, amount=tx.amount).exists() if deficit else False
            store_line = deficit.refund.recovery_lines.filter(source='DEPOSIT', reversal_transaction=counterpart,
                original_transaction_id=getattr(counterpart, 'reversal_of_id', None), wallet=platform, amount=-tx.amount).exists() if deficit else False
            originals = Transaction.objects.select_for_update() if lock else Transaction.objects
            original_provider = originals.filter(pk=tx.reversal_of_id).first()
            original_store = originals.filter(pk=getattr(counterpart, 'reversal_of_id', None)).first()
            valid = bool(deficit and deficit.account_id == profile.account_id and deficit.amount == tx.amount
                and provider_line and store_line and counterpart.reversal_of_id
                and _valid(counterpart, kind='DEPOSIT_INCOME', amount=-tx.amount,
                           wallet_id=platform.pk, order_id=tx.order_id)
                and original_provider and original_store and original_provider.amount == -original_store.amount
                and _valid(original_provider, kind='DEPOSIT', amount=original_provider.amount,
                           wallet_id=wallet.pk, order_id=tx.order_id)
                and _valid(original_store, kind='DEPOSIT_INCOME', amount=original_store.amount,
                           wallet_id=platform.pk, order_id=tx.order_id)
                and original_provider.amount < 0 and tx.amount <= -original_provider.amount)
        elif tx.amount > 0 and not tx.order_id and not tx.reversal_of_id:
            counterparts = Transaction.objects.filter(deposit_pair=tx)
            counterpart = (counterparts.select_for_update() if lock else counterparts).first()
            valid = bool(counterpart and _valid(counterpart, kind='DEPOSIT_INCOME', amount=-tx.amount,
                wallet_id=platform.pk, order_id=None) and not counterpart.reversal_of_id
                and tx.remark.startswith('退还押金：') and counterpart.remark.startswith('退还押金：'))
        else:
            valid = False
        if (not valid or tx.wallet_id != wallet.pk or tx.coin_units_per_coin != LEGACY_COIN_UNITS
                or tx.balance_after != tx.balance_before + tx.amount
                or ((tx.amount < 0 or not tx.order_id) and (tx.deposit_owner_id != profile.account_id
                    or tx.deposit_business_cycle != profile.deposit_business_cycle
                    or not counterpart or counterpart.deposit_owner_id != profile.account_id
                    or counterpart.deposit_business_cycle != profile.deposit_business_cycle
                    or counterpart.deposit_pair_id != tx.pk))):
            raise ValueError('陪玩押金流水缺少可核对的门店配对凭证')


def charge_refund_deposit(*, refund, profile, amount, operator, operator_account, units=LEGACY_COIN_UNITS):
    """Post a refund-funded deposit deficit without crediting the provider wallet.

    The caller must hold the order/money locks, have locked the provider
    profile and execute the customer refund in this same outer transaction.
    It must also verify the accepted proposal and this provider's exact
    burden; the refund amount alone does not establish either. This internal
    primitive is not an authorization or payout endpoint.
    """
    _atomic()
    # A caller may catch a failed debit while remaining in its outer workflow;
    # the savepoint still rolls back every change made by this primitive.
    with transaction.atomic():
        return _charge_refund_deposit(refund=refund, profile=profile, amount=amount,
                                      operator=operator, operator_account=operator_account, units=units)


def charge_waiver_deposit(*, refund, profile, wallet, platform, amount, operator, operator_account, units):
    """Debit paid deposit for a separately approved SA07 refund in its posting transaction."""
    from orders.main_order_waiver import current_waiver_staff, verify_waiver_deposit_charge
    from .deposit_cycle import deposit_cycle

    _atomic()
    if not enabled():
        raise ValueError('退款押金补差尚未开放')
    actor = current_waiver_staff(operator_account, operator)
    verify_waiver_deposit_charge(refund, profile, wallet, amount, actor, units)
    cycle = deposit_cycle(profile)
    if platform.coin_units_per_coin != units or not platform.is_active:
        raise ValueError('免单门店押金账户待核对')
    return _post_precise_cash_deposit(refund, profile, wallet, platform, amount, operator, actor,
                                      cycle, f'{refund.pk}:{profile.pk}', units=units)


def _charge_refund_deposit(*, refund, profile, amount, operator, operator_account, units):
    if not enabled():
        raise ValueError('退款押金缺口功能未启用')
    from orders.refunds import authorized_refund
    from orders.models import Order, OrderRefund, OrderAddonRefund
    from users.models import EscortProfile
    from .models import CashDepositTopup
    if (not authorized_refund(operator_account) or not operator_account.is_active or not operator_account.can_login
            or not refund.pk
            or not profile.pk or not profile.account_id or type(amount) is not int or amount <= 0
            or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)):
        raise ValueError('退款押金操作人或金额无效')
    # Keep the same order -> refund -> profile lock order as the refund
    # coordinator, including when a points refund has no coin transaction.
    order = Order.objects.select_for_update().get(pk=refund.order_id)
    from orders.financial_lock import lock_order_money
    lock_order_money()
    addon = isinstance(refund, OrderAddonRefund)
    precise_addon = False
    if addon:
        from orders.ordinary_addon_production import eligible as ordinary_addon_eligible
        production_addon = ordinary_addon_eligible(order, allow_open=True)
        from orders.ordinary_refunded_team_handover import is_posting_refund
        production_addon = production_addon or is_posting_refund(refund)
        from orders.addon_payment import requires_mixed_precise_receipt
        from orders.precise_addon import uses_cash_deposit
        from orders.precise_addon_store_funding import funded_principal_payment
        from orders.points_business_access import permits
        from orders.points_service_payment import uses_native_payment
        points_addon = permits(order, phase='refund', kind='addon')
        refund = OrderAddonRefund.objects.select_for_update().select_related('payment__intent', 'proposal').get(pk=refund.pk, order=order)
        plan = refund.proposal.precise_pending_plan
        precise_addon = units == COIN_HUNDREDTHS and (uses_native_payment(order) or (
            production_addon and uses_cash_deposit(plan)
            and (requires_mixed_precise_receipt(refund.payment) or funded_principal_payment(refund.payment))))
        if not (getattr(settings, 'ADDON_REFUND_EXECUTION_INTERNAL_TESTING', False)
                or production_addon or points_addon or precise_addon):
            raise ValueError('加购退款押金扣款尚未开放')
        participant = refund.proposal.participants.filter(account_id=profile.account_id).first()
        if (refund.proposal.status != 'ACCEPTED' or refund.proposal.payment_id != refund.payment_id
                or not participant or (not precise_addon and participant.deposit_deduction != amount)):
            raise ValueError('加购退款协议或押金承担不一致')
    else:
        refund = OrderRefund.objects.select_for_update().get(pk=refund.pk, order=order)
    # An add-on participant's independently rounded burden can exceed the
    # buyer's refund. Its accepted participant record is the actual limit.
    allowed_amount = participant.burden if addon else refund.amount
    from orders.points_service_payment import needs_integrated_processing
    points_refund = not addon and needs_integrated_processing(order)
    native_posting = None
    if points_refund and units == COIN_HUNDREDTHS:
        from orders.points_business_access import permits
        from orders.points_native_transfer_refund import signed

        candidate = getattr(getattr(refund, 'points_refund', None), 'negotiation_posting', None)
        if candidate and signed(candidate.proposal) and permits(order, phase='refund', kind='transfer'):
            native_posting = candidate
    if units == COIN_HUNDREDTHS:
        if (addon and not precise_addon) or (points_refund and not native_posting):
            raise ValueError('当前退款资金尚未接通百分位直接扣押金')
        allowed_amount = convert_coin_units(allowed_amount, LEGACY_COIN_UNITS, units)
    if points_refund and not native_posting:
        from rest_framework.exceptions import ValidationError as RestValidationError
        from orders.models import PointsNegotiationPosting
        from orders.points_checkout import require_isolated_checkout
        from orders.points_negotiation_preview import provider_burden_base, verified_asset_terms
        from orders.points_service_refund import verify_refund_history_locked
        from orders.points_business_access import permits
        formal = (permits(order, phase='refund', kind='service') or permits(order, phase='refund', kind='addon')
                  or permits(order, phase='refund', kind='transfer'))
        if not formal and not getattr(settings, 'SERVICE_POINTS_REFUND_DEPOSIT_TESTING', False):
            raise ValueError('积分退款的押金扣款尚未开放')
        try:
            if not formal:
                require_isolated_checkout()
            proof = verify_refund_history_locked(refund.pk)
            allowed_amount = proof.equivalent_units
            posting = PointsNegotiationPosting.objects.select_for_update().select_related(
                'proposal__case').filter(points_refund=proof).first()
            points_terms = getattr(posting.proposal, 'points_terms', None) if posting else None
            uses_paid_coins = points_terms is not None and points_terms.provider_burden_basis is not None
            if formal or uses_paid_coins:
                from orders.negotiation_proposals import _verified, _decisions
                if not posting or posting.proposal.status != 'ACCEPTED':
                    raise ValueError('积分退款协商凭证缺失')
                _verified(posting.proposal.case, posting.proposal)
                _decisions(posting.proposal.case, posting.proposal, lock=True)
                terms = [row for row in posting.proposal.provider_terms if row.get('account_id') == profile.account_id]
                if len(terms) != 1 or amount > terms[0].get('additional_units', 0):
                    raise ValueError('积分退款协商押金承担不一致')
                if uses_paid_coins:
                    assets = verified_asset_terms(posting.proposal)
                    if assets['coin_units'] != proof.coin_units:
                        raise ValueError('积分退款店币凭证与协商方案不一致')
                    allowed_amount = provider_burden_base(proof.equivalent_units, assets)
        except RestValidationError as exc:
            raise ValueError('积分退款凭证不完整，请先核对') from exc
    refund_account_id = refund.operator_id if addon else refund.operator_account_id
    refund_legacy_id = refund.legacy_operator_id if addon else refund.operator_id
    if (refund_account_id != operator_account.pk or refund_legacy_id != getattr(operator, 'pk', None)
            or amount > allowed_amount):
        raise ValueError('退款押金金额或经办人不一致')
    profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
    if points_refund and not order.providers.filter(provider_id=profile.user_id,
                                                    provider_account_id=profile.account_id).exists():
        raise ValueError('积分退款陪玩不属于该订单')
    key = f'addon:{refund.pk}:{profile.pk}' if addon else f'{refund.pk}:{profile.pk}'
    existing = RefundDepositDeficit.objects.select_for_update().filter(direct_key=key).first()
    if existing:
        platform = get_platform_wallet(for_update=True)
        _verify_direct_deficit(existing, platform)
        if ((existing.addon_refund_id if addon else existing.refund_id) != refund.pk or existing.profile_id != profile.pk
                or existing.account_id != profile.account_id or existing.amount != amount
                or existing.coin_units_per_coin != units):
            raise ValueError('退款押金操作凭证与原记录不一致')
        return existing
    from .deposit_cycle import deposit_cycle
    cycle = deposit_cycle(profile)
    if profile.deposit_business_cycle != cycle:
        raise ValueError('退款押金来源周期待核对')
    # A newly registered provider may have a user-addressed empty wallet
    # before its club account is linked. Resolve both identities even when no
    # available balance is deducted, so deposit-only refunds work as well.
    from .services import get_wallet, WalletAddressingError
    try:
        wallet = get_wallet(account_id=profile.account_id, user_id=profile.user_id,
                            for_update=True, create=False)
    except WalletAddressingError as exc:
        raise ValueError('陪玩押金钱包归属不一致') from exc
    wallets = [wallet] if wallet else []
    platform = get_platform_wallet(for_update=True)
    if units == COIN_HUNDREDTHS:
        if native_posting:
            from rest_framework.exceptions import ValidationError
            from orders.points_native_transfer_recovery import require_cash_charge
            from orders.points_transfer_wallet_refund import MARKER, basis
            from orders.refunds import current_refund_staff

            current_refund_staff(operator_account)
            proof = native_posting.points_refund
            credit = proof.coin_transaction
            if (not wallet or not platform or not wallet.is_active or not platform.is_active
                    or wallet.coin_units_per_coin != units or platform.coin_units_per_coin != units
                    or not credit or refund.customer_transaction_id != credit.pk
                    or not _valid(credit, kind='REFUND', amount=allowed_amount, wallet_id=proof.redemption.payment.wallet_id,
                                  order_id=order.pk, units=units)
                    or (credit.operator_id, credit.operator_account_id) != (refund.operator_id, refund.operator_account_id)
                    or credit.reversal_of_id or credit.reversals.exists()):
                raise ValueError('积分转单的原店币退款或现金押金待核对')
            try:
                expected = basis(order, proof.redemption, credit.wallet, native_posting.proposal, refund, posted=True)
                if expected != (refund.benefit_effects or {}).get(MARKER):
                    raise ValidationError('原积分转单退款签名待核对')
                require_cash_charge(order, native_posting, refund, wallet, profile, amount)
            except ValidationError as exc:
                raise ValueError('原积分转单的现金押金扣款待核对') from exc
            return _post_precise_cash_deposit(refund, profile, wallet, platform, amount, operator, operator_account, cycle, key)
        if precise_addon:
            return _charge_precise_addon_deposit(refund, participant, profile, wallet, platform, amount,
                                                operator, operator_account, cycle, key)
        return _charge_precise_cash_deposit(refund, order, profile, wallet, platform, amount,
                                            operator, operator_account, cycle, key)
    if (platform.coin_units_per_coin != LEGACY_COIN_UNITS or profile.deposit_paid_tail_hundredths
            or (wallet and wallet.coin_units_per_coin != LEGACY_COIN_UNITS)):
        raise ValueError('退款直接扣押金的记账单位待核对')
    topups = list(CashDepositTopup.objects.select_for_update().filter(profile=profile).order_by('pk'))
    for topup in topups:
        source = Transaction.objects.select_for_update().get(pk=topup.platform_transaction_id)
        if (topup.account_id != profile.account_id or topup.account_business_cycle != cycle
                or topup.paid_after != topup.paid_before + topup.amount
                or not _valid(source, kind='DEPOSIT_INCOME', amount=topup.amount, wallet_id=platform.pk, order_id=None)
                or source.reversal_of_id or source.reversals.select_for_update().exists()):
            raise ValueError('线下现金押金凭证异常')
    deposit_txs = list(Transaction.objects.select_for_update().filter(
        wallet_id__in=[wallet.pk for wallet in wallets], tx_type='DEPOSIT', status='SUCCESS').order_by('pk'))
    if deposit_txs:
        _verify_deposit_sources(profile, wallets[0], deposit_txs, platform)
    previous = list(RefundDepositDeficit.objects.select_for_update().filter(
        profile=profile, source_kind='DIRECT').order_by('pk'))
    for deficit in previous:
        _verify_direct_deficit(deficit, platform)
    evidenced = sum(row.amount for row in topups) - sum(tx.amount for tx in deposit_txs) - sum(row.amount for row in previous)
    if evidenced != profile.deposit_paid:
        raise ValueError('陪玩已缴押金与历史凭证不一致，请先核对')
    pool = sum(Transaction.objects.select_for_update().filter(
        wallet=platform, tx_type='DEPOSIT_INCOME', status='SUCCESS').values_list('amount', flat=True))
    if (amount > profile.deposit_paid or amount > pool or platform.balance < pool):
        raise ValueError('陪玩押金或门店押金资金不足')
    before = platform.balance
    platform.balance -= amount
    platform.save(update_fields=['balance'])
    profile.deposit_paid -= amount
    profile.save(update_fields=['deposit_paid'])
    store_tx = Transaction.objects.create(wallet=platform, order_id=refund.order_id, amount=-amount,
        deposit_owner_id=profile.account_id, deposit_business_cycle=cycle,
        tx_type='DEPOSIT_INCOME', balance_before=before, balance_after=platform.balance,
        operator=operator, operator_account=operator_account, remark=f'退款 {refund.pk} 直接扣陪玩押金')
    return RefundDepositDeficit.objects.create(**({'addon_refund': refund} if addon else {'refund': refund}),
        profile=profile, account_id=profile.account_id, account_business_cycle=cycle,
        amount=amount, remaining=amount, source_store_transaction=store_tx, source_kind='DIRECT', direct_key=key)


def _charge_precise_cash_deposit(refund, order, profile, wallet, platform, amount, operator, operator_account, cycle, key):
    from orders.models import NegotiationExecution
    from orders.precise_negotiation import cash_deposit_recovery_allowed, full_refund_wallet_key
    from orders.precise_team_recovery import needs_team_recovery
    from orders.refunds import current_refund_staff
    from .deposit_amounts import precise_cash_deposit_ready

    execution = NegotiationExecution.objects.select_related('proposal', 'customer_transaction').filter(refund=refund).first()
    if (not execution or execution.proposal.status != 'ACCEPTED' or execution.operator_id != operator_account.pk
            or not cash_deposit_recovery_allowed(order, execution.proposal.precise_basis)
            or not wallet or not wallet.is_active or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or (wallet.user_id, wallet.account_id) != (profile.user_id, profile.account_id) or wallet.balance
            or not platform.is_active or platform.coin_units_per_coin != COIN_HUNDREDTHS
            or not precise_cash_deposit_ready(profile)):
        raise ValueError('百分位退款的原协商或现金押金待核对')
    if full_refund_wallet_key(execution.proposal.precise_basis) or needs_team_recovery(execution.proposal.precise_basis):
        current_refund_staff(operator_account)
    term = next((row for row in execution.proposal.provider_terms if row['account_id'] == profile.account_id), None)
    deductions = list(wallet.transactions.filter(order=order, tx_type='REFUND', status='SUCCESS'))
    if (not term or len(deductions) > 1 or any(
            debit.coin_units_per_coin != COIN_HUNDREDTHS or debit.amount >= 0
            or debit.operator_account_id != operator_account.pk or debit.operator_id != operator.pk
            or debit.balance_after != 0 or debit.balance_after != debit.balance_before + debit.amount
            or debit.reversal_of_id or debit.reversals.exists() for debit in deductions)
            or amount - sum(debit.amount for debit in deductions) != term['burden_units'] - term['original_income_units']):
        raise ValueError('百分位退款的现金押金承担与原确认金额不一致')
    return _post_precise_cash_deposit(refund, profile, wallet, platform, amount, operator, operator_account, cycle, key)


def _charge_precise_addon_deposit(refund, participant, profile, wallet, platform, amount,
                                  operator, operator_account, cycle, key):
    from rest_framework.exceptions import ValidationError
    from orders.addon_refund import _wallet_execution_receipt
    from orders.points_native_addon import refund_scope_matches
    from orders.points_native_addon_refund import cash_deposit_wallet_evidence, legacy_supplement
    from orders.precise_addon import uses_cash_deposit, verify_pending_plan, verify_precise_refund_decisions
    from orders.precise_addon_store_funding import funded_principal_payment, verify as verify_own_funding
    from orders.precise_discount_addon_funding import funded_payment
    from orders.refunds import current_refund_staff
    from .deposit_amounts import precise_cash_deposit_ready
    from .refund_recovery_order import enabled as recovery_enabled

    order, payment, proposal = refund.order, refund.payment, refund.proposal
    intent = payment.intent
    current_refund_staff(operator_account)
    try:
        funded_addon = (funded_payment(order) == payment or bool(verify_own_funding(payment))
                        or funded_principal_payment(payment))
    except ValidationError as exc:
        raise ValueError('加购退款的原补资待核对') from exc
    if (not recovery_enabled() or not refund_scope_matches(order, payment, proposal.case,
                                                          funded_addon=funded_addon)
            or payment.coin_units_per_coin != COIN_HUNDREDTHS or refund.buyer_coin_units_per_coin != COIN_HUNDREDTHS
            or not wallet or not wallet.is_active or wallet.coin_units_per_coin != COIN_HUNDREDTHS or wallet.balance
            or (profile.user_id, profile.account_id, cycle) != (order.provider_id, intent.provider_id,
                                                                intent.segment.provider_business_cycle)
            or not platform.is_active or platform.coin_units_per_coin != COIN_HUNDREDTHS
            or not precise_cash_deposit_ready(profile)
            or not _wallet_execution_receipt(proposal, refund, verify_payment=False)):
        raise ValueError('积分加购退款的原确认或现金押金待核对')
    earlier = payment.refund_records.filter(buyer_transaction_id__lt=refund.buyer_transaction_id)
    try:
        plan = verify_pending_plan(proposal, refunded_before=sum(earlier.values_list('amount', flat=True)))
        if not uses_cash_deposit(plan):
            raise ValidationError('原确认未包含押金承担')
        decisions = list(proposal.decisions.values_list('account_id', 'role', 'accepted', 'decided_at'))
        verify_precise_refund_decisions(proposal, decisions, before=refund.buyer_transaction.created_at)
        wallet_amount, deposit_amount, debit, zero = cash_deposit_wallet_evidence(
            refund, participant, plan['wallet_or_deposit_deduction'])
    except ValidationError as exc:
        raise ValueError('积分加购退款的原签名承担待核对') from exc
    if (amount != deposit_amount or (debit or zero).wallet_id != wallet.pk
            or refund.rounding_surplus or participant.burden != refund.amount
            or (refund.wallet_deduction, refund.deposit_deduction) != legacy_supplement(refund.amount,
                (refund.addon_pending_deduction, refund.main_pending_deduction), wallet_amount, deposit_amount)):
        raise ValueError('积分加购退款的现金押金承担与原确认金额不一致')
    return _post_precise_cash_deposit(refund, profile, wallet, platform, amount, operator, operator_account, cycle, key)


def _post_precise_cash_deposit(refund, profile, wallet, platform, amount, operator, operator_account, cycle, key,
                               *, units=COIN_HUNDREDTHS):
    from orders.models import OrderAddonRefund
    from .cash_deposits import verify_cash_deposit_balance
    from .deposit_amounts import deposit_pool_balance

    verify_cash_deposit_balance(profile, wallet, platform)
    pool = deposit_pool_balance(platform)
    debit_hundredths = convert_coin_units(amount, units, COIN_HUNDREDTHS)
    if debit_hundredths > profile.deposit_paid_hundredths or amount > pool or platform.balance < pool:
        raise ValueError('陪玩押金或门店押金资金不足')
    before = platform.balance
    platform.balance -= amount
    platform.save(update_fields=['balance'])
    profile.deposit_paid, profile.deposit_paid_tail_hundredths = divmod(
        profile.deposit_paid_hundredths - debit_hundredths, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
    profile.save(update_fields=['deposit_paid', 'deposit_paid_tail_hundredths'])
    addon = isinstance(refund, OrderAddonRefund)
    debit = Transaction.objects.create(wallet=platform, order_id=refund.order_id, amount=-amount, coin_units_per_coin=units,
        deposit_owner_id=profile.account_id, deposit_business_cycle=cycle, tx_type='DEPOSIT_INCOME',
        balance_before=before, balance_after=platform.balance, operator=operator, operator_account=operator_account,
        remark=f'{"加购" if addon else ""}退款 {refund.pk} 直接扣陪玩押金')
    return RefundDepositDeficit.objects.create(**({'addon_refund': refund} if addon else {'refund': refund}),
        profile=profile, account_id=profile.account_id,
        account_business_cycle=cycle, amount=amount, coin_units_per_coin=units, remaining=amount,
        remaining_coin_units_per_coin=units, source_store_transaction=debit, source_kind='DIRECT', direct_key=key)


def repayment_rows():
    return RefundDepositRepayment.objects.select_related('provider_transaction', 'store_transaction__wallet__user', 'deficit')


def _verify_application(application, *, source, profile, lock=True, repayments=None):
    if (application.profile_id != profile.pk or application.account_id != profile.account_id
            or application.available_amount != source.amount):
        raise ValueError('收益补押金记录与原流水不一致')
    rows = list(repayment_rows().filter(application=application)) if repayments is None else repayments
    if sum(row.amount for row in rows) != application.applied_amount:
        raise ValueError('收益补押金汇总与明细不一致')
    platform = None
    if rows:
        platform = get_platform_wallet(for_update=True) if lock else rows[0].store_transaction.wallet
    for row in rows:
        if row.deficit.source_kind == 'DIRECT':
            _verify_direct_deficit(row.deficit, platform, lock=lock)
        else:
            verify_income_repayment(row, platform, lock=lock)
            paid = _repaid_hundredths(row.deficit, platform, lock=lock)
            if (paid + row.deficit.remaining_hundredths != row.deficit.amount_hundredths
                    or bool(row.deficit.closed_at) != (row.deficit.remaining == 0)):
                raise ValueError('退款押金缺口余额与还款流水不一致')
    return application.applied_amount


def validate_income_source(source, profile, wallet, *, reversed_source):
    units = source.coin_units_per_coin
    if (units != wallet.coin_units_per_coin or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or (units == LEGACY_COIN_UNITS and profile and profile.deposit_paid_tail_hundredths)):
        raise ValueError('释放收益补押金的记账单位待核对')
    if (not profile or not profile.account_id or wallet.pk != source.wallet_id
            or wallet.account_id != profile.account_id or wallet.user_id != profile.user_id
            or source.status != Transaction.Status.SUCCESS or source.amount <= 0
            or source.tx_type not in ('INCOME', 'GIFT', 'EARNINGS_RELEASE')
            or source.balance_after != source.balance_before + source.amount or source.reversal_of_id
            or reversed_source):
        raise ValueError('可释放收益与陪玩钱包不匹配')
    if source.tx_type == 'INCOME' and not source.remark.startswith('订单收入：'):
        raise ValueError('非服务订单收入不能自动补退款押金')
    if source.tx_type == 'INCOME' and (not source.order_id or source.order.is_gift_snapshot
            or source.order.status != source.order.Status.COMPLETED):
        raise ValueError('服务收益尚未满足整单完成条件')


def apply_released_income(*, source, profile, wallet, hold=None, now=None):
    """Apply this freshly released service/gift income to oldest deficits first."""
    _atomic()
    if not enabled():
        return 0
    units = source.coin_units_per_coin
    validate_income_source(source, profile, wallet, reversed_source=source.reversals.exists())
    if source.tx_type == 'GIFT':
        gift = source.order if source.order_id else None
        if (not gift or not gift.is_gift_snapshot or gift.gift_aftersale_hours is None or gift.gift_freeze_hours is None
                or max(gift.gift_aftersale_hours, gift.gift_freeze_hours) != 0
                or gift.aftersales.filter(status='OPEN').exists()):
            raise ValueError('礼物收益尚未满足释放条件')
    clock = None
    if source.tx_type == 'EARNINGS_RELEASE':
        clock = require_clock(now)
        if (not source.order_id or not hold or hold.wallet_id != wallet.pk or hold.income_transaction.order_id != source.order_id
                or hold.released_at or hold.cancelled_at or hold.release_at > clock.at
                or source.amount != convert_coin_units(hold.amount - hold.recovered_amount,
                                                       hold.income_transaction.coin_units_per_coin, units)):
            raise ValueError('解冻收益或释放时间不一致')
    prior = RefundDepositIncomeApplication.objects.select_for_update().filter(source_transaction=source).first()
    if prior:
        return _verify_application(prior, source=source, profile=profile)
    if wallet.balance < source.amount:
        raise ValueError('可释放收益未完整进入钱包')
    deficits = list(RefundDepositDeficit.objects.select_for_update().filter(
        Q(profile=profile) | Q(account_id=profile.account_id), remaining__gt=0).order_by('created_at', 'pk'))
    if any((row.profile_id, row.account_id) != (profile.pk, profile.account_id) for row in deficits):
        raise ValueError('退款押金缺口账号归属待核对')
    legacy_earnings_release = (profile.deposit_mode == 'EARNINGS' and hold is not None
        and source.tx_type == Transaction.TxType.EARNINGS_RELEASE
        and hold.income_transaction.coin_units_per_coin == LEGACY_COIN_UNITS)
    if deficits:
        supported_cash = profile.deposit_mode == 'CASH' and all(row.source_kind == 'DIRECT' for row in deficits)
        supported_earnings = legacy_earnings_release and all(row.coin_units_per_coin == LEGACY_COIN_UNITS
            and row.source_kind in ('DIRECT', 'PAIRED') for row in deficits)
        if units == COIN_HUNDREDTHS and not (supported_cash or supported_earnings):
            raise ValueError('释放收益补押金的记账单位待核对')
        from .deposit_cycle import deposit_cycle
        cycle = deposit_cycle(profile, increase=True)
        if any(row.account_business_cycle != cycle for row in deficits):
            raise ValueError('退款押金补差账号周期待核对')
    platform = get_platform_wallet(for_update=True) if deficits else None
    if platform and (platform.coin_units_per_coin != units or not platform.is_active):
        raise ValueError('门店补押金的记账单位待核对')
    if platform and units == COIN_HUNDREDTHS:
        if legacy_earnings_release:
            from .precise_earnings_deposit import verify_earnings_deposit_balance
            verify_earnings_deposit_balance(profile, wallet, platform)
        else:
            from .cash_deposits import verify_cash_deposit_balance
            verify_cash_deposit_balance(profile, wallet, platform)
    application = RefundDepositIncomeApplication.objects.create(source_transaction=source, profile=profile,
        account_id=profile.account_id, available_amount=source.amount)
    posting_at = None
    if (deficits and units == COIN_HUNDREDTHS and now is not None
            and application.created_at < source.created_at and require_clock(now).at == source.created_at):
        posting_at = source.created_at
        application.created_at = posting_at
        RefundDepositIncomeApplication.objects.filter(pk=application.pk).update(created_at=posting_at)
    remaining = source.amount
    for deficit in deficits:
        if not remaining:
            break
        if deficit.source_kind == 'DIRECT':
            paid = _verify_direct_deficit(deficit, platform)
        elif units == COIN_HUNDREDTHS:
            paid = verify_legacy_paired_gap(deficit, wallet, platform)
        else:
            paid = _repaid_hundredths(deficit, platform)
        remaining_hundredths = deficit.remaining_hundredths
        if paid + remaining_hundredths != deficit.amount_hundredths or deficit.closed_at:
            raise ValueError('退款押金缺口历史记录不一致')
        amount = min(remaining, convert_coin_units(remaining_hundredths, COIN_HUNDREDTHS, units))
        exact = convert_coin_units(amount, units, COIN_HUNDREDTHS)
        paid_after = profile.deposit_paid_hundredths + exact
        if platform.balance + amount > coin_amount_limit(units) or paid_after > coin_amount_limit(COIN_HUNDREDTHS):
            raise ValueError('押金余额超出支持范围')
        before = wallet.balance; wallet.balance -= amount; wallet.save(update_fields=['balance'])
        provider_tx = Transaction.objects.create(wallet=wallet, order_id=source.order_id, amount=-amount,
            coin_units_per_coin=units, deposit_owner_id=profile.account_id, deposit_business_cycle=cycle,
            tx_type=Transaction.TxType.DEPOSIT, balance_before=before, balance_after=wallet.balance,
            remark='可释放收益优先补退款押金缺口')
        store_before = platform.balance; platform.balance += amount; platform.save(update_fields=['balance'])
        store_tx = Transaction.objects.create(wallet=platform, order_id=source.order_id, amount=amount,
            coin_units_per_coin=units, deposit_pair=provider_tx,
            deposit_owner_id=profile.account_id, deposit_business_cycle=cycle,
            tx_type=Transaction.TxType.DEPOSIT_INCOME, balance_before=store_before, balance_after=platform.balance,
            remark='可释放收益补退款押金缺口')
        profile.deposit_paid, profile.deposit_paid_tail_hundredths = divmod(paid_after, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
        profile.save(update_fields=['deposit_paid', 'deposit_paid_tail_hundredths', 'deposit_business_cycle'])
        clock = _set_remaining(deficit, remaining_hundredths - exact, units, clock or now)
        repayment = RefundDepositRepayment.objects.create(application=application, deficit=deficit, amount=amount,
            provider_transaction=provider_tx, store_transaction=store_tx)
        if posting_at is not None:
            Transaction.stamp_posting(posting_at, provider_tx, store_tx)
            RefundDepositRepayment.objects.filter(pk=repayment.pk).update(created_at=posting_at)
        remaining -= amount
    if remaining != source.amount:
        application.applied_amount = source.amount - remaining
        application.save(update_fields=['applied_amount'])
    from .refund_recovery_order import close_for_income
    close_for_income(profile, application, now=clock or now)
    return application.applied_amount
