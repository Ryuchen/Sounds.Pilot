from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from orders.tests.factories import make_console_user, make_provider
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import DisposeRecord, IdempotencyKey, Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class DisposeCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))

    def provider(self, store, host):
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            user = make_provider(pk=62005)
            owner = get_or_create_account_for_legacy_user(user)
            profile = user.escort_profile
            profile.account = owner
            profile.save(update_fields=['account'])
            wallet = get_wallet(user=user, account=owner)
            staff = make_console_user(['escort:dispose'])
            actor = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = actor
            staff.admin_membership.save(update_fields=['account'])
            token, _ = issue_account_tokens(actor)
            return profile, wallet, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_rewards_and_penalties_wait_for_book_resume_and_preserve_original_receipts(self):
        left, wallet, staff = self.provider(self.left, 'sl.esports.club')
        right, other_wallet, other_staff = self.provider(self.right, 'xa.esports.club')
        path = f'/api/admin/escorts/{left.pk}/dispose/'
        other_path = f'/api/admin/escorts/{right.pk}/dispose/'
        original = {'dispose_type': 'REWARD', 'amount': 10, 'reason': '隔离服务奖励', 'client_request_id': 'dispose-cutover-original'}
        reward = {**original, 'amount': 9, 'coin_units_per_coin': 100, 'client_request_id': 'dispose-cutover-reward'}
        penalty = {'dispose_type': 'PENALTY', 'amount': 4, 'coin_units_per_coin': 100,
                   'reason': '隔离服务罚款', 'client_request_id': 'dispose-cutover-penalty'}

        with store_context(self.left):
            first = staff.post(path, original, format='json')
            self.assertEqual(first.data['code'], 0, first.data)
            old = DisposeRecord.objects.get(account=left.account)
            self.assertTrue(pause_wallet_writes('dispose-pause'))
            blocked = staff.post(path, {**reward, 'coin_units_per_coin': 10}, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertTrue(convert_live_wallets(pause_request_id='dispose-pause')['changed'])
            self.assertEqual(staff.get(path).data['data']['coin_units_per_coin'], 100)
            for payload in (reward, penalty):
                blocked = staff.post(path, payload, format='json')
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertEqual(DisposeRecord.objects.filter(account=left.account).count(), 1)
            keys = (reward['client_request_id'], penalty['client_request_id'])
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=keys).exists())
            self.assertEqual(staff.post(path, original, format='json').data.get('fundResult'), first.data)

        with store_context(self.right):
            posted = other_staff.post(other_path, {**reward, 'coin_units_per_coin': 10, 'amount': 1}, format='json')
            self.assertEqual(posted.data['code'], 0, posted.data)
            other_wallet.refresh_from_db()
            self.assertEqual((other_wallet.coin_units_per_coin, other_wallet.balance), (10, 1))

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('dispose-pause', expected_coin_units=100))
            Wallet.objects.filter(pk=wallet.pk).update(account=None)
            stale = staff.post(path, {**reward, 'coin_units_per_coin': 10}, format='json')
            self.assertEqual(stale.data.get('errorCode'), 'WALLET_UNIT_CHANGED')
            wallet.refresh_from_db()
            self.assertIsNone(wallet.account_id)
            self.assertFalse(IdempotencyKey.objects.filter(request_id=reward['client_request_id']).exists())
            new_reward = staff.post(path, reward, format='json')
            new_penalty = staff.post(path, penalty, format='json')
            for response in (new_reward, new_penalty):
                self.assertEqual(response.data['code'], 0, response.data)
            left.refresh_from_db()
            wallet.refresh_from_db()
            self.assertEqual((wallet.balance, left.total_reward, left.total_reward_tail_hundredths,
                              left.total_penalty, left.total_penalty_tail_hundredths), (105, 10, 9, 0, 4))
            self.assertEqual(list(Transaction.objects.filter(wallet=wallet).order_by('pk').values_list(
                'tx_type', 'amount', 'coin_units_per_coin')), [('REWARD', 10, 10), ('REWARD', 9, 100), ('PENALTY', -4, 100)])
            self.assertTrue(pause_wallet_writes('dispose-replay'))
            self.assertEqual(staff.post(path, original, format='json').data.get('fundResult'), first.data)
            self.assertEqual(staff.post(path, penalty, format='json').data.get('fundResult'), new_penalty.data)
            conflict = staff.post(path, {**penalty, 'amount': 5}, format='json')
            self.assertEqual(conflict.data.get('errorCode'), 'REQUEST_ID_CONFLICT')
            row = DisposeRecord.objects.get(pk=new_penalty.data['data']['record']['id'])
            DisposeRecord.objects.filter(pk=row.pk).update(coin_units_per_coin=10)
            Transaction.objects.filter(pk=row.transaction_id).update(coin_units_per_coin=10)
            invalid = staff.post(path, penalty, format='json')
            self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                             (409, 'DISPOSE_RECEIPT_REVIEW'), invalid.data)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False):
                invalid = staff.post(path, penalty, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DISPOSE_RECEIPT_REVIEW'), invalid.data)
            Transaction.objects.filter(pk=old.transaction_id).update(status='FAILED')
            invalid = staff.post(path, original, format='json')
            self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                             (409, 'DISPOSE_RECEIPT_REVIEW'), invalid.data)
            Transaction.objects.filter(pk=old.transaction_id).update(status='SUCCESS')
            DisposeRecord.objects.filter(pk=old.pk).update(created_at=old.created_at + timedelta(seconds=1))
            invalid = staff.post(path, original, format='json')
            self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                             (409, 'DISPOSE_RECEIPT_REVIEW'), invalid.data)
            self.assertEqual(DisposeRecord.objects.filter(account=left.account).count(), 3)
