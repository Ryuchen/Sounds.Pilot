"""Verify that widening and identifying wallet units preserve existing evidence."""

from unittest import skipIf

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from orders.tests.migration_isolation import IsolatedMigrationDatabaseMixin


@skipIf(bool(settings.MIGRATION_MODULES), 'Requires real migrations')
class WalletAmountColumnMigrationTests(IsolatedMigrationDatabaseMixin, TransactionTestCase):
    def test_widening_preserves_balances_and_signed_reversal(self):
        old = [('wallet', '0068_rechargerecord_receipt_fingerprint')]
        new = [('wallet', '0069_widen_wallet_amount_columns')]
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        before = executor.loader.project_state(old).apps
        account = before.get_model('club_accounts', 'ClubAccount').objects.create(
            username='widen-legacy-boss', account_no='PILOT-WIDEN', account_type='BOSS',
        )
        ceiling = 2_147_483_647
        wallet_values = {'balance': ceiling - 9, 'total_recharge': ceiling, 'total_gift': 0, 'frozen_amount': 0}
        wallet = before.get_model('wallet', 'Wallet').objects.create(account_id=account.pk, **wallet_values)
        transactions = before.get_model('wallet', 'Transaction').objects
        original = transactions.create(wallet=wallet, tx_type='TOPUP', tx_no='LEGACY-RECHARGE',
            amount=ceiling, balance_before=0, balance_after=ceiling)
        reversal = transactions.create(wallet=wallet, tx_type='TOPUP', tx_no='LEGACY-REVERSAL',
            amount=-9, balance_before=ceiling, balance_after=ceiling - 9, reversal_of=original)

        executor = MigrationExecutor(connection)
        executor.migrate(new)
        after = executor.loader.project_state(new).apps
        wallets = after.get_model('wallet', 'Wallet')
        ledger = after.get_model('wallet', 'Transaction')
        self.assertEqual(wallets.objects.values(*wallet_values).get(pk=wallet.pk), wallet_values)
        self.assertEqual(ledger.objects.values_list('tx_no', 'amount', 'balance_before', 'balance_after', 'reversal_of_id')
            .get(pk=reversal.pk), ('LEGACY-REVERSAL', -9, ceiling, ceiling - 9, original.pk))
        self.assertEqual(ledger.objects.values_list('tx_no', 'amount').get(pk=original.pk), ('LEGACY-RECHARGE', ceiling))
        for model, fields in ((wallets, wallet_values), (ledger, ('amount', 'balance_before', 'balance_after'))):
            for field in fields:
                with self.subTest(model=model.__name__, field=field):
                    self.assertIn(model._meta.get_field(field).get_internal_type(), {'BigIntegerField', 'PositiveBigIntegerField'})

        debit = ledger.objects.create(wallet_id=wallet.pk, tx_type='WITHDRAW', tx_no='LEGACY-WITHDRAW',
            amount=-1_001, balance_before=ceiling - 9, balance_after=ceiling - 1_010, status='PENDING')
        withdrawals = after.get_model('wallet', 'WithdrawRequest')
        withdrawal = withdrawals.objects.create(
            account_id=account.pk, amount=1_001, tax_rate=1, tax_amount=10, actual_amount=991,
            transaction_id=debit.pk, workflow_version=2, payee_method='WECHAT',
            payee_account='migration-fixture', payee_name='隔离测试',
        )
        receipt_body = {'code': 0, 'data': {'request': {'id': withdrawal.pk, 'actual_amount': 991, 'amount': 1_001}}}
        saved = after.get_model('wallet', 'IdempotencyKey').objects.create(account_id=account.pk,
            request_id='original-tenths', scope='withdraw', request_fingerprint='a' * 64, response=receipt_body)
        wallets.objects.filter(pk=wallet.pk).update(balance=ceiling - 1_010, frozen_amount=1_001)

        versioned = [('wallet', '0070_withdrawal_coin_units_and_tail')]
        executor = MigrationExecutor(connection)
        executor.migrate(versioned)
        apps = executor.loader.project_state(versioned).apps
        self.assertEqual(apps.get_model('wallet', 'Wallet').objects.values_list(
            'balance', 'frozen_amount', 'coin_units_per_coin').get(pk=wallet.pk), (ceiling - 1_010, 1_001, 10))
        self.assertEqual(apps.get_model('wallet', 'Transaction').objects.values_list(
            'amount', 'coin_units_per_coin', 'status').get(pk=debit.pk), (-1_001, 10, 'PENDING'))
        self.assertEqual(apps.get_model('wallet', 'WithdrawRequest').objects.values_list(
            'actual_amount', 'coin_units_per_coin', 'tail_return_transaction_id'
        ).get(pk=withdrawal.pk), (991, 10, None))
        self.assertEqual(apps.get_model('wallet', 'IdempotencyKey').objects.values_list(
            'request_fingerprint', 'response').get(pk=saved.pk), ('a' * 64, receipt_body))
