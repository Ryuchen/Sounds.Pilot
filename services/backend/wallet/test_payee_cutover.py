from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import Wallet, WalletBookWriteGate, WithdrawalAccount
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class PayeeCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    list_url = '/api/wallet/withdraw-accounts/'
    detail_url = list_url + 'WECHAT/'

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))

    def owner(self, store, host):
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            owner = ClubAccount.objects.create_account(username='cutover-payee-owner', password='test-only', account_type='PROVIDER')
            token, _ = issue_account_tokens(owner)
            return owner, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def assert_paused(self, response):
        self.assertEqual((response.status_code, response.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'))

    def test_destination_writes_do_not_create_or_change_wallets_during_the_pause(self):
        owner, client = self.owner(self.left, 'sl.esports.club')
        other, right_client = self.owner(self.right, 'xa.esports.club')
        body = {'payee_account': 'ISOLATED-ACCOUNT', 'payee_name': '隔离陪玩', 'expected_id': 0, 'expected_version': 0}
        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('payee-cutover-pause'))
            self.assert_paused(client.put(self.detail_url, body, format='json'))
            self.assertFalse(Wallet.objects.filter(account=owner).exists())
            self.assertFalse(WithdrawalAccount.objects.filter(account=owner).exists())
            self.assertEqual(client.get(self.list_url).data['data'], [])
            self.assertTrue(convert_live_wallets(pause_request_id='payee-cutover-pause')['changed'])
            self.assert_paused(client.put(self.detail_url, body, format='json'))

        with store_context(self.right):
            self.assertEqual(right_client.put(self.detail_url, body, format='json').data['code'], 0)
            self.assertEqual(Wallet.objects.get(account=other).coin_units_per_coin, 10)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('payee-cutover-pause', expected_coin_units=100))
            stale = client.put(self.detail_url, {**body, 'expected_version': 2}, format='json')
            self.assertEqual(stale.data['errorCode'], 'PAYEE_CHANGED')
            self.assertEqual(client.delete(self.detail_url, {'expected_id': 0, 'expected_version': 0},
                                           format='json').data['code'], 0)
            self.assertFalse(Wallet.objects.filter(account=owner).exists())
            first = client.put(self.detail_url, body, format='json')
            self.assertEqual(first.data['code'], 0)
            row = WithdrawalAccount.objects.get(account=owner)
            self.assertEqual(Wallet.objects.get(account=owner).coin_units_per_coin, 100)
            self.assertEqual(client.put(self.detail_url, body, format='json').data['errorCode'], 'PAYEE_CHANGED')
            target = {'expected_id': row.pk, 'expected_version': row.version}
            change = {**body, **target, 'payee_account': 'ISOLATED-REPLACEMENT'}
            self.assertTrue(pause_wallet_writes('payee-existing-pause'))
            self.assert_paused(client.put(self.detail_url, change, format='json'))
            self.assert_paused(client.delete(self.detail_url, target, format='json'))
            self.assertEqual(client.get(self.list_url).data['data'], [first.data['data']])
            self.assertTrue(resume_wallet_writes('payee-existing-pause', expected_coin_units=100))
            updated = client.put(self.detail_url, change, format='json')
            self.assertEqual(updated.data['data']['id'], row.pk)
            self.assertEqual(updated.data['data']['version'], row.version + 1)
            self.assertEqual(client.delete(self.detail_url, target, format='json').data['errorCode'], 'PAYEE_CHANGED')
            delete = client.delete(self.detail_url, {**target, 'expected_version': row.version + 1}, format='json')
            self.assertEqual(delete.data['code'], 0)
            self.assertFalse(WithdrawalAccount.objects.filter(account=owner).exists())
