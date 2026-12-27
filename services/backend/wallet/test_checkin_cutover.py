from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from orders.tests.factories import make_console_user, make_provider, make_service, make_service_category, make_user
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from stores.models import StoreDomain
from users.models import CheckinGift, CheckinMonthProgress, CheckinRecord, CheckinRuleConfig
from wallet.models import Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, REQUIRE_RECHARGE_PROOF=True)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class CheckinCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    url = '/api/users/checkin/'

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            MEDIA_ROOT=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))

    def checkin_client(self, store, host):
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            buyer, worker, staff = make_user(), make_provider(), make_console_user(['wallet:recharge', 'checkin:view', 'checkin:edit'])
            buyer_account, worker_account, staff_account = [get_or_create_account_for_legacy_user(user)
                                                             for user in (buyer, worker, staff)]
            for user, account in ((buyer, buyer_account), (worker, worker_account), (staff, staff_account)):
                link_legacy_relations(user, account)
            worker.escort_profile.account = worker_account
            worker.escort_profile.save(update_fields=['account'])
            staff.admin_membership.account = staff_account
            staff.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff_account)[0])
            client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(buyer_account)[0])
            funded = admin.post('/api/admin/wallets/recharge/', {
                'account_id': buyer_account.pk, 'amount': 40000, 'gift_amount': 0,
                'trade_no': 'checkin-cutover-receipt', 'client_request_id': 'checkin-cutover-recharge',
                'proof_image': screenshot(),
            }, format='multipart')
            self.assertEqual(funded.data['code'], 0, funded.data)
            gift = make_service(name='隔离签到消费', price=38800, commission_rate=20, service_category=make_service_category(is_gift=True))
            sent = client.post('/api/orders/gifts/send/', {
                'gift_service_id': gift.pk, 'quantity': 1, 'provider_id': worker_account.pk,
                'expected_amount': 38800, 'client_request_id': 'checkin-cutover-gift',
            }, format='json')
            self.assertEqual(sent.data['code'], 0, sent.data)
            return buyer_account, client, admin

    def test_signed_checkin_recovers_original_award_during_and_after_conversion(self):
        account, client, _ = self.checkin_client(self.left, 'sl.esports.club')
        other_account, other, _ = self.checkin_client(self.right, 'xa.esports.club')
        today = timezone.localdate()
        payload = {'expected_date': today.isoformat(), 'account_business_cycle': account.business_cycle,
                   'client_request_id': 'original-checkin-before-cutover'}
        wrong_cycle = client.post(self.url, {**payload, 'account_business_cycle': account.business_cycle + 1}, format='json')
        self.assertEqual((wrong_cycle.status_code, wrong_cycle.data.get('errorCode')), (409, 'CHECKIN_ACCOUNT_CHANGED'))
        first = client.post(self.url, payload, format='json')
        self.assertEqual(first.data['code'], 0, first.data)
        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('checkin-signed-cutover'))
        recovered = client.post(self.url, payload, format='json')
        self.assertEqual(recovered.status_code, 200, recovered.data)
        self.assertTrue(recovered.data['replayed'])
        self.assertEqual(recovered.data['data'], first.data['data'])
        with store_context(self.left):
            self.assertTrue(convert_live_wallets(pause_request_id='checkin-signed-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('checkin-signed-cutover', expected_coin_units=100))
        with patch('users.views_checkin.timezone.localdate', return_value=today + timedelta(days=1)):
            self.assertEqual(client.post(self.url, payload, format='json').data['data'], first.data['data'])
            stale = client.post(self.url, {**payload, 'client_request_id': 'stale-checkin-date'}, format='json')
            self.assertEqual(stale.status_code, 409, stale.data)
        next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        with patch('users.views_checkin.timezone.localdate', return_value=next_month):
            stale_makeup = client.post(self.url, {'day': 20, 'expected_date': today.replace(day=20).isoformat(),
                'client_request_id': 'stale-month-makeup', 'account_business_cycle': account.business_cycle}, format='json')
            self.assertEqual((stale_makeup.status_code, stale_makeup.data.get('errorCode')),
                             (409, 'CHECKIN_DATE_CHANGED'), stale_makeup.data)
        modified = client.post(self.url, {**payload, 'expected_date': (today + timedelta(days=1)).isoformat()}, format='json')
        self.assertEqual(modified.status_code, 409, modified.data)
        self.assertEqual(other.post(self.url, payload, format='json').data['code'], 0)
        for store, owner, expected_unit in ((self.left, account, 100), (self.right, other_account, 10)):
            with store_context(store):
                row = CheckinRecord.objects.get(account=owner)
                self.assertEqual((row.reward_transaction.amount, row.reward_transaction.coin_units_per_coin), (10, 10))
                self.assertEqual(Wallet.objects.get(account=owner).coin_units_per_coin, expected_unit)
                self.assertEqual(Transaction.objects.filter(wallet__account=owner, tx_type='REWARD').count(), 1)
        with store_context(self.left):
            record = CheckinRecord.objects.get(account=account)
            Transaction.objects.filter(pk=record.reward_transaction_id).update(coin_units_per_coin=100)
            disputed = client.post(self.url, payload, format='json')
            self.assertEqual(disputed.status_code, 409, disputed.data)
            Transaction.objects.filter(pk=record.reward_transaction_id).update(coin_units_per_coin=10)
            self.assertEqual(client.post(self.url, payload, format='json').data['data'], first.data['data'])

    def test_pause_defers_card_and_reward_writes_while_both_calendars_show_their_own_book(self):
        left, client, _ = self.checkin_client(self.left, 'sl.esports.club')
        right, other, _ = self.checkin_client(self.right, 'xa.esports.club')
        with store_context(self.left):
            empty = ClubAccount.objects.create_account(username='checkin-empty', password='test-only', account_type='BOSS')
            empty_client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(empty)[0])
            self.assertTrue(pause_wallet_writes('checkin-book-pause'))
            blocked = client.post(self.url, {}, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            calendar = client.get(self.url).data['data']
            self.assertEqual((calendar['coin_units_per_coin'], calendar['today_spend'], calendar['makeup_cards']), (10, 38800, 0))
            wallet = Wallet.objects.get(account=left)
            Wallet.objects.filter(pk=wallet.pk).update(account=None)
            self.assertEqual(client.get(self.url).data['data']['today_spend'], 38800)
            wallet.refresh_from_db()
            self.assertIsNone(wallet.account_id)
            Wallet.objects.filter(pk=wallet.pk).update(account=left)
            missing = empty_client.get(self.url)
            self.assertEqual((missing.status_code, missing.data.get('errorCode')), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
            self.assertFalse(Wallet.objects.filter(account=empty).exists())
            self.assertFalse(CheckinRuleConfig.objects.exists())
            self.assertFalse(CheckinMonthProgress.objects.exists())
            self.assertFalse(CheckinRecord.objects.exists())
            self.assertTrue(convert_live_wallets(pause_request_id='checkin-book-pause')['changed'])
            converted = client.get(self.url).data['data']
            self.assertEqual((converted['coin_units_per_coin'], converted['today_spend'], converted['makeup_cards']), (100, 388000, 0))

        with store_context(self.right):
            calendar = other.get(self.url).data['data']
            self.assertEqual((calendar['coin_units_per_coin'], calendar['makeup_cards']), (10, 1))
            result = other.post(self.url, {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            credit = CheckinRecord.objects.get(account=right).reward_transaction
            self.assertEqual((credit.coin_units_per_coin, credit.amount), (10, 10))

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('checkin-book-pause', expected_coin_units=100))
            for _ in range(2):
                calendar = client.get(self.url).data['data']
                self.assertEqual((calendar['coin_units_per_coin'], calendar['makeup_cards']), (100, 1))
            result = client.post(self.url, {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            record = CheckinRecord.objects.get(account=left)
            credit = record.reward_transaction
            self.assertEqual((record.reward_amount, credit.coin_units_per_coin, credit.amount), (10, 100, 100))
            makeup_today = record.checkin_date
            if makeup_today.day == 1:
                makeup_today += timedelta(days=2)
            with patch('users.views_checkin.timezone.localdate', return_value=makeup_today):
                body = {'day': makeup_today.day - 1, 'expected_date': (makeup_today - timedelta(days=1)).isoformat(),
                        'client_request_id': 'checkin-makeup-original', 'account_business_cycle': left.business_cycle}
                self.assertTrue(pause_wallet_writes('checkin-makeup-pause'))
                blocked = client.post(self.url, body, format='json')
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
                self.assertEqual(CheckinMonthProgress.objects.get(account=left).makeup_cards, 1)
                self.assertTrue(resume_wallet_writes('checkin-makeup-pause', expected_coin_units=100))
                makeup = client.post(self.url, body, format='json')
                self.assertEqual(makeup.data['code'], 0, makeup.data)
                credit = CheckinRecord.objects.get(account=left, is_makeup=True).reward_transaction
                self.assertEqual((credit.coin_units_per_coin, credit.amount), (100, 200))
                self.assertEqual(CheckinMonthProgress.objects.get(account=left).makeup_cards, 0)
            for tx in Transaction.objects.filter(wallet__account=left, tx_type='REWARD'):
                lot = PointFundingLot.objects.get(source_key=f'wallet-adjust:{tx.pk}')
                self.assertEqual((lot.kind, lot.coin_units_per_coin, lot.remaining), ('GIFT', 100, tx.amount))
            self.assertTrue(pause_wallet_writes('checkin-calendar-replay'))
            original_makeup = client.post(self.url, body, format='json')
            self.assertTrue(original_makeup.data['replayed'], original_makeup.data)
            self.assertEqual(original_makeup.data['data'], makeup.data['data'])
            changed_day = client.post(self.url, {**body, 'day': makeup_today.day}, format='json')
            self.assertEqual(changed_day.status_code, 409, changed_day.data)
            self.assertEqual(CheckinMonthProgress.objects.get(account=left).makeup_cards, 0)
            calendar = client.get(self.url).data['data']
            self.assertTrue(calendar['today_checked'])
            self.assertEqual(CheckinMonthProgress.objects.get(account=left).card_grant_days, [timezone.localdate().isoformat()])

    def test_checkin_configuration_pause_and_credit_follow_each_store_book(self):
        account, client, admin = self.checkin_client(self.left, 'sl.esports.club')
        other_account, other, other_admin = self.checkin_client(self.right, 'xa.esports.club')
        rule_path, gifts_path = '/api/admin/config/checkin', '/api/admin/checkin-gifts/'
        original_rules = {'daily_spend_required': 30000, 'makeup_card_spend_required': 38800}
        original_gift = {'checkin_day': 1, 'name': '隔离首签奖励', 'reward_amount': 23}
        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('checkin-staff-config-cutover'))
        self.assertEqual(admin.get(rule_path).data['data']['daily_spend_required'], 18800)
        for blocked in (admin.put(rule_path, original_rules, format='json'), admin.post(gifts_path, original_gift, format='json')):
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'))
        with store_context(self.left):
            self.assertFalse(CheckinRuleConfig.objects.exists())
            self.assertFalse(CheckinGift.objects.filter(name=original_gift['name']).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='checkin-staff-config-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('checkin-staff-config-cutover', expected_coin_units=100))
        self.assertEqual(admin.get(gifts_path).data['data']['coin_units_per_coin'], 100)
        stale = admin.put(rule_path, original_rules, format='json')
        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'))
        rules = {'coin_units_per_coin': 100, 'daily_spend_required': 300000, 'makeup_card_spend_required': 388000}
        self.assertEqual(admin.put(rule_path, rules, format='json').status_code, 200)
        self.assertEqual(admin.post(gifts_path, {**original_gift, 'reward_amount': 230,
            'coin_units_per_coin': 100}, format='json').status_code, 201)
        self.assertEqual(other_admin.put(rule_path, {**original_rules, 'daily_spend_required': 24000}, format='json').status_code, 200)
        self.assertEqual(other_admin.post(gifts_path, {**original_gift, 'reward_amount': 43}, format='json').status_code, 201)
        for store, buyer, api, staff_api, amount, units, daily in (
                (self.left, account, client, admin, 230, 100, 300000),
                (self.right, other_account, other, other_admin, 43, 10, 24000)):
            with self.subTest(store=store.slug):
                calendar = api.get(self.url).data['data']
                self.assertEqual((calendar['next_reward'], calendar['daily_spend_required'], calendar['coin_units_per_coin']),
                                 (amount, daily, units))
                payload = {'expected_date': timezone.localdate().isoformat(), 'account_business_cycle': buyer.business_cycle,
                           'client_request_id': 'checkin-staff-config-applied'}
                result = api.post(self.url, payload, format='json')
                self.assertEqual((result.status_code, result.data['data']['reward_amount']), (200, amount))
                with store_context(store):
                    gift_id = CheckinGift.objects.get(checkin_day=1).pk
                edited = staff_api.patch(f'{gifts_path}{gift_id}/', {
                    'reward_amount': amount + units, 'coin_units_per_coin': units,
                }, format='json')
                self.assertEqual(edited.status_code, 200, edited.data)
                replay = api.post(self.url, payload, format='json')
                self.assertTrue(replay.data['replayed'])
                self.assertEqual(replay.data['data'], result.data['data'])
                with store_context(store):
                    record = CheckinRecord.objects.get(account=buyer)
                    credit = record.reward_transaction
                    self.assertEqual((record.reward_amount, credit.amount, credit.coin_units_per_coin),
                                     (amount * 10 // units, amount, units))
                    lot = PointFundingLot.objects.get(source_key=f'wallet-adjust:{credit.pk}')
                    self.assertEqual((lot.kind, lot.coin_units_per_coin, lot.remaining), ('GIFT', units, amount))
