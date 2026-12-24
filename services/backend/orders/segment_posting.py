"""在订单、资金互斥和陪玩资料锁内，按原顺序计算本次到期的收益与押金。"""
from collections import defaultdict

from django.db.models import Q

from club_accounts.provider_lifecycle import lock_provider_accounts_for_read, provider_read_sql
from identifiers.services import EntityNumber, insert_numbered
from stores.db import transaction
from users.models import EscortProfile
from wallet import refund_deposit, refund_recovery_order
from wallet.deposit_cycle import checked_cycle
from wallet.income import deposit_rate, earnings_deduction, plan_deposit
from wallet.models import (RefundDepositDeficit, RefundDepositIncomeApplication, SettlementClockEvidence,
                           Transaction, Wallet, get_platform_wallet)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.notifier import notify_wallet_update
from wallet.settlement_clocks import require_clock
from .models import OrderSegmentAddonSettlement, OrderSegmentPersonSettlement, OrderSegmentReport
from .segment_addon_settlement import _parts
from .services import _log_credit, _plan_credit
from .settlement import SettlementError


def posting_income(order, batch_fields):
    """只沿用结算前已闭合的本店收支。新收益、余额、平台回执及结算清单均须回查。"""
    from contextlib import nullcontext
    from users.receipt_usage_guard import preserve_sources, transfer_proofs
    from .points_addon_receipt_usage import locked_history
    scope = locked_history(order.pk)
    if (not scope or not transfer_proofs() or order._state.db != scope.connection.alias
            or scope.capability[5] != 'settlement'):
        return nullcontext()
    from django.conf import settings
    from users.models import CustomUser
    from .models import OrderFundEntry, OrderSegmentSettlementManifest

    def posting(row):
        if type(row) is CustomUser:
            updates[CustomUser] = (row, {'password'})
            return row.username == settings.PLATFORM_SYSTEM_USERNAME and not row.is_active
        if type(row) is OrderSegmentSettlementManifest:
            updates[type(row)] = (row, {'inviter_transaction', 'store_transaction', 'rounding_transaction', 'finalized_at'})
            return row.order_id == order.pk
        if type(row) is SettlementClockEvidence:
            return row.order_id == order.pk
        if type(row) in (OrderSegmentPersonSettlement, OrderSegmentAddonSettlement):
            manifest = row._state.fields_cache.get('manifest')
            return manifest is not None and manifest.order_id == order.pk
        if type(row) is RefundDepositIncomeApplication:
            tx = row._state.fields_cache.get('source_transaction')
            return tx is not None and tx.order_id == order.pk
        if type(row) is Transaction:
            return (row.order_id == order.pk and not row.reversal_of_id
                    and row.tx_type in ('INCOME', 'SHOP_INCOME', 'DEPOSIT', 'DEPOSIT_INCOME'))
        if type(row) is OrderFundEntry:
            return row.order_id == order.pk and row.kind.startswith('tx/') and row.wallet_tx_id is not None
        return type(row) in (Wallet, EntityNumber)

    updates = {type(order): (order.pk, {'provider_income', 'inviter_commission', 'shop_income',
        'settlement_store_funding', 'settlement_addon_contribution', 'report_ready_at', 'consumption_ready_at', 'settled_at'})}
    return preserve_sources(insert=posting, updates=updates, batch_fields=batch_fields, read_sql=provider_read_sql)


def post_due(order, manifest, due, profiles, reports, clock, trace_id, target, batch_fields):
    """无待补差的到期收益可整批入账。需要解冻、追缴或补钱包时由原流程逐笔处理。"""
    if len(due) < 2 or order.status != order.Status.COMPLETED or any(not p.income for p in due):
        return False
    connection = transaction.get_connection()
    if not connection.in_atomic_block or order._state.db != connection.alias or manifest.order_id != order.pk:
        raise SettlementError('批量收益须在本单事务内处理')
    clock = require_clock(clock)
    parts = defaultdict(list)
    for part in _parts(manifest):
        if part['provider_account_id'] in profiles:
            if not part['provider_income_units']:
                return False
            parts[part['provider_account_id']].append(part)
    accounts = lock_provider_accounts_for_read(profiles)
    owners = Q(profile_id__in=[p.pk for p in profiles.values()]) | Q(account_id__in=profiles)
    if refund_deposit.enabled() and refund_recovery_order.tracking_enabled():
        from wallet.models import RefundDepositRecoveryPermit
        if RefundDepositRecoveryPermit.objects.select_for_update().filter(owners, closed_at__isnull=True).exists():
            return False
    wallets = {row.account_id: row for row in Wallet.objects.select_for_update().filter(
        account_id__in=profiles).order_by('account_id')}
    if any(pk not in wallets or wallets[pk].user_id != profile.user_id for pk, profile in profiles.items()):
        return False
    if refund_deposit.protection_enabled() and RefundDepositDeficit.objects.select_for_update().filter(
            owners, remaining__gt=0).exists():
        return False

    report_ids = dict(OrderSegmentReport.objects.filter(
        segment_id__in=[part['segment_id'] for rows in parts.values() for part in rows]
    ).values_list('segment_id', 'pk'))
    percent = deposit_rate(order.service_deposit_percent)
    platform = None
    entries, credits, applications, people, addons = [], [], [], [], []
    changed = {}
    for person in due:
        pk = person.account_id
        wallet, profile = wallets[pk], profiles[pk]
        for part in (None, *parts[pk]):
            if part and (part['segment_id'] not in person.segment_ids or part['segment_id'] not in report_ids):
                raise SettlementError('加购不属于陪玩的履约段')
            amount = part['provider_income_units'] if part else person.income
            remark = f'订单收入：{order.order_no}' + (f' 加购 {part["payment_id"]}' if part else '')
            event = 'order.addon_settle.segment' if part else 'order.settle.segment'
            income = _plan_credit(order, wallet, amount, LEGACY_COIN_UNITS, Transaction.TxType.INCOME, remark)
            entries.append(income)
            if refund_deposit.enabled():
                if wallet.balance < amount:
                    raise SettlementError('可释放收益未完整进入钱包')
                applications.append(RefundDepositIncomeApplication(source_transaction=income, profile=profile,
                    account_id=pk, available_amount=amount))
            debit = credit = None
            if profile.deposit_mode == 'EARNINGS':
                paid = convert_coin_units(profile.deposit_paid_hundredths, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                deposit = earnings_deduction(amount, percent, target, paid)
                if deposit:
                    if platform is None:
                        platform = get_platform_wallet(for_update=True)
                        if platform.pk in {row.pk for row in wallets.values()}:
                            raise SettlementError('门店钱包与陪玩钱包冲突')
                    cycle = checked_cycle(profile, accounts.get(pk), increase=True)
                    debit, credit = plan_deposit(income, profile, wallet, platform, cycle, percent, deposit, target, paid)
                    entries.append(debit)
                    credits.append(credit)
                    changed[pk] = profile
            if part:
                addons.append(OrderSegmentAddonSettlement(payment_id=part['payment_id'], segment_id=part['segment_id'],
                    report_id=report_ids[part['segment_id']], manifest=manifest, amount=amount,
                    income_transaction=income, settled_at=clock.at))
            else:
                people.append(OrderSegmentPersonSettlement(manifest=manifest, account_id=pk, amount=amount,
                    segment_ids=list(person.segment_ids), report_versions=reports[pk], income_transaction=income,
                    deposit_debit=debit, deposit_credit=credit, settled_at=clock.at))
            _log_credit(income, event, trace_id, pk, profile.user_id)
            transaction.on_commit(lambda wallet=wallet: notify_wallet_update(wallet))

    balances = list(wallets.values())
    if platform:
        balances.append(platform)
    batch_fields[Wallet, Wallet._meta.pk.attname] = ({row.pk for row in balances}, {'balance'})
    batch_fields[EscortProfile, EscortProfile._meta.pk.attname] = ({p.pk for p in changed.values()},
        {'deposit_paid', 'deposit_paid_tail_hundredths', 'deposit_business_cycle'})
    batch_fields[EscortProfile, 'user_id'] = ({p.user_id for p in profiles.values()}, {'completed_order_count'})
    if Wallet.objects.bulk_update(balances, ['balance']) != len(balances):
        raise SettlementError('收益钱包更新不完整')
    if changed and EscortProfile.objects.bulk_update(list(changed.values()),
            ['deposit_paid', 'deposit_paid_tail_hundredths', 'deposit_business_cycle']) != len(changed):
        raise SettlementError('收益押金更新不完整')
    # 同一钱包各笔余额首尾相接。先写收益与实扣，再用实扣主键写入门店收款。
    for row in entries + credits:
        row.prepare_posting()
    insert_numbered(entries, 'tx_no')
    insert_numbered(credits, 'tx_no')
    from .fund_ledger import record_wallet
    record_wallet(entries + credits, connection.alias)
    reversed_ids = set(Transaction.objects.filter(reversal_of__in=entries + credits)
                       .values_list('reversal_of_id', flat=True))
    for row in applications:
        income = row.source_transaction
        row.source_transaction = income
        refund_deposit.validate_income_source(income, row.profile, income.wallet,
            reversed_source=row.source_transaction_id in reversed_ids)
    if reversed_ids:
        raise SettlementError('新入账流水已被冲正')
    insert_numbered(applications, 'source_transaction_id')
    insert_numbered(people, 'account_id', manifest=manifest)
    for row in addons:
        row.income_transaction_id = row.income_transaction.pk
    insert_numbered(addons, 'income_transaction_id')
    for kind, rows in (('PERSON', people), ('ADDON', addons)):
        insert_numbered([SettlementClockEvidence(order=order, subject_type=kind, subject_id=row.pk,
            operation=kind, observed_at=clock.at, clock_evidence=dict(clock.evidence)) for row in rows],
            'subject_id', order=order, subject_type=kind, operation=kind)
    return True
