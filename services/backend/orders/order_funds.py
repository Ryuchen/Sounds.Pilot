"""一次本店核验内的主单凭证。加锁、写入、复读或换店后重新取证。"""
from functools import cached_property

from engagement.default_funding_refunds import verified_sources

from .models import AfterSaleIncomeAdjustment, Order
from .settlement import SettlementError


class RefundLedgerError(SettlementError):
    """退款流水异常，不能误报为原付款异常。"""


def has_reversal(tx, funds=None):
    if funds is None:
        return tx.reversals.exists()
    if tx.order_id != funds.order.pk or tx._state.db != funds.order._state.db:
        raise ValueError('冲正凭证与本单不符')
    return tx.pk in funds.first_reversals


class OrderFunds:
    def __init__(self, order: Order, *, lock_providers=False, checks=None):
        self.checks = checks
        self.order = order
        self.lock_providers = lock_providers

    @cached_property
    def transactions(self):
        from .fund_ledger import wallet_transactions
        return wallet_transactions(self.order, self.checks)

    @cached_property
    def successful(self):
        return [tx for tx in self.transactions if tx.status == 'SUCCESS']

    @cached_property
    def payment_units(self):
        return {tx.coin_units_per_coin for tx in self.transactions if tx.tx_type == 'PAY'}

    @cached_property
    def charge_ids(self):
        return {tx.pk for tx in self.successful if tx.tx_type == 'PAY' and tx.amount < 0 and tx.reversal_of_id is None}

    @cached_property
    def refund_credits(self):
        return [tx for tx in self.successful if tx.tx_type == 'REFUND' and tx.amount > 0]

    @cached_property
    def first_reversals(self):
        return {tx.pk: tx.first_reversal for tx in self.transactions if tx.first_reversal is not None}

    @cached_property
    def refunds(self):
        return list(self.order.refund_records.select_related(
            'customer_transaction__wallet', 'points_refund__redemption', 'points_refund__points_ledger',
            'operator_account', 'store_card_return', 'negotiation_execution', 'hourly_completion',
        ).prefetch_related('recovery_lines').order_by('pk'))

    @cached_property
    def adjustments(self):
        rows = AfterSaleIncomeAdjustment.objects.filter(case__order=self.order).select_related(
            'case', 'original_income', 'adjustment', 'shop_reversal__reversal_of'
        ).prefetch_related('adjustment__reversals', 'shop_reversal__reversals').order_by('pk')
        for row in rows:
            row.case.order = self.order
        return {row.pk: row for row in rows}

    @cached_property
    def providers(self):
        rows = self.order.providers.order_by('pk')
        if self.lock_providers:
            rows = rows.select_for_update()
        return list(rows)

    @cached_property
    def reports(self):
        return list(self.order.provider_reports.order_by('pk'))

    @cached_property
    def sources(self):
        return verified_sources(self.order, self.order.default_points_snapshot, lock=False)

    @cached_property
    def payment(self):
        payments = [tx for tx in self.successful if tx.tx_type == 'PAY']
        if len(payments) != 1:
            raise SettlementError('原付款不唯一或已有额外冲正')
        return payments[0]

    @cached_property
    def wallet_split(self):
        from .wallet_split import verify_wallet_split
        return verify_wallet_split(self, self.payment)
