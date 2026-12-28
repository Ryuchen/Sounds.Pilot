from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from orders.models import GameCategory, ServiceItem
from orders.tests.factories import make_console_user, make_provider, make_service
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from users.models import ProviderQualification
from users.views import ProviderStatsView
from wallet.models import Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class ProviderStatsCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    path = '/api/users/provider-stats/'
    wallet_id = 63031

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.hosts = {self.left.slug: 'sl.esports.club', self.right.slug: 'xa.esports.club'}
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=list(self.hosts.values())))
        for store in (self.left, self.right):
            StoreDomain.objects.update_or_create(hostname=self.hosts[store.slug], defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)

    def client_for(self, store, account):
        token, _ = issue_account_tokens(account)
        return APIClient(HTTP_HOST=self.hosts[store.slug], HTTP_AUTHORIZATION=f'Bearer {token}')

    def stats(self, client):
        response = client.get(self.path)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def post_income(self, amount):
        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(pk=self.wallet_id)
            before = wallet.balance
            wallet.balance += amount
            wallet.save(update_fields=['balance'])
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME,
                amount=amount, balance_before=before, balance_after=wallet.balance,
                coin_units_per_coin=wallet.coin_units_per_coin)

    def account_with_income(self, store, amount):
        with store_context(store):
            account = ClubAccount.objects.create_account(pk=63033, username='provider-statistics', account_type='PROVIDER')
            Wallet.objects.create(pk=self.wallet_id, account=account)
            self.post_income(amount)
            return self.client_for(store, account)

    def test_in_flight_stats_keep_old_unit_and_trend_when_cutover_posts_new_income(self):
        left_client = self.account_with_income(self.left, 19)
        right_client = self.account_with_income(self.right, 12)
        started, continue_read = Event(), Event()
        original_trend = ProviderStatsView._income_trend

        def wait_before_trend(view, *args, **kwargs):
            started.set()
            if not continue_read.wait(10):
                raise TimeoutError('收益趋势读取等待超时')
            return original_trend(view, *args, **kwargs)

        def read_stats():
            try:
                return self.stats(left_client)
            finally:
                connections.close_all()

        with (patch.object(ProviderStatsView, '_income_trend', autospec=True, side_effect=wait_before_trend),
              ThreadPoolExecutor(max_workers=1) as worker):
            original = worker.submit(read_stats)
            try:
                self.assertTrue(started.wait(10))
                with store_context(self.left):
                    self.assertTrue(pause_wallet_writes('stats-cutover'))
                    self.assertTrue(convert_live_wallets(pause_request_id='stats-cutover')['changed'])
                    self.assertTrue(resume_wallet_writes('stats-cutover', expected_coin_units=100))
                    self.post_income(19)
            finally:
                continue_read.set()
            old = original.result(timeout=10)

        self.assertEqual((old.get('coin_units_per_coin', 10), old['total_income'], old['income_trend'][-1]['income']),
                         (10, 19, 19))
        current = self.stats(left_client)
        self.assertEqual((current['coin_units_per_coin'], current['total_income'], current['income_trend'][-1]['income']),
                         (100, 209, 209))
        with store_context(self.left):
            rows = Transaction.objects.filter(wallet_id=self.wallet_id).order_by('pk').values_list('amount', 'coin_units_per_coin')
            self.assertEqual(list(rows), [(19, 10), (19, 100)])
            self.assertEqual(Wallet.objects.get(pk=self.wallet_id).balance, 209)
        right = self.stats(right_client)
        self.assertEqual((right.get('coin_units_per_coin', 10), right['total_income']), (10, 12))

    def test_paused_stats_never_bind_wallet_and_missing_income_does_not_hide_order_stats(self):
        with store_context(self.left):
            legacy = make_provider()
            provider = get_or_create_account_for_legacy_user(legacy)
            wallet = get_wallet(user=legacy, bind_missing=False)
            Wallet.objects.filter(pk=wallet.pk).update(account=None)
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME, amount=4,
                balance_before=0, balance_after=4, coin_units_per_coin=10)
            Wallet.objects.filter(pk=wallet.pk).update(balance=4)
            legacy_client = self.client_for(self.left, provider)
            unknown = ClubAccount.objects.create_account(username='stats-missing-wallet', account_type='PROVIDER')
            unknown_client = self.client_for(self.left, unknown)
            self.assertTrue(pause_wallet_writes('stats-read-only'))

            matched = self.stats(legacy_client)
            self.assertEqual((matched['total_income'], matched['income_trend'][-1]['income']), (4, 4))
            self.assertIsNone(Wallet.objects.get(pk=wallet.pk).account_id)
            missing = self.stats(unknown_client)
            self.assertIsNone(missing['total_income'])
            self.assertIsNone(missing['income_trend'])
            self.assertEqual(missing['active_orders'], 0)
            self.assertIn('escort_status', missing)
            self.assertFalse(Wallet.objects.filter(account=unknown).exists())

    def test_skill_and_directory_prices_follow_only_the_addressed_wallet_book(self):
        skill_path = '/api/users/escorts/skill-options/'
        clients = {}
        for store, price in ((self.left, 1000), (self.right, 1500)):
            with store_context(store):
                user = make_provider(price_per_hour=205, deposit_mode='EARNINGS')
                provider = get_or_create_account_for_legacy_user(user)
                profile = user.escort_profile
                profile.account = provider
                profile.save(update_fields=['account'])
                get_wallet(account=provider, user=user)
                game = GameCategory.objects.create(pk=63037, name='隔离技能时价')
                service = make_service(pk=63039, game_category=game, price=price)
                profile.service_items.add(service)
                clients[store.slug] = (self.client_for(store, provider),
                    APIClient(HTTP_HOST=self.hosts[store.slug]), f'/api/users/escorts/{provider.pk}/')

        def read_prices(store):
            provider_client, boss_client, detail_path = clients[store.slug]
            skills = provider_client.get(skill_path)
            detail = boss_client.get(detail_path)
            self.assertEqual(skills.status_code, 200, skills.data)
            self.assertEqual(detail.status_code, 200, detail.data)
            skill = next(item for group in skills.data['data'] for item in group['items'] if item['id'] == 63039)
            row = detail.data['data']
            return (skill['price'], skill.get('coin_units_per_coin', 10),
                    row['pricePerHour'], row.get('coin_units_per_coin', 10))

        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('profile-prices-cutover'))
            self.assertEqual(read_prices(self.left), (1000, 10, 205, 10))
            self.assertTrue(convert_live_wallets(pause_request_id='profile-prices-cutover')['changed'])
            self.assertEqual(read_prices(self.left), (10000, 100, 2050, 100))
            self.assertTrue(resume_wallet_writes('profile-prices-cutover', expected_coin_units=100))
            self.assertEqual(ServiceItem.objects.get(pk=63039).price, 1000)
        self.assertEqual(read_prices(self.left), (10000, 100, 2050, 100))
        self.assertEqual(read_prices(self.right), (1500, 10, 205, 10))
        left_client = clients[self.left.slug][0]
        self.assertEqual(left_client.get(skill_path, HTTP_HOST=self.hosts[self.right.slug]).status_code, 401)

    def test_profile_prices_can_be_read_during_cutover_and_only_current_units_can_be_saved(self):
        fixtures = {}
        for store in (self.left, self.right):
            with store_context(store):
                user = make_provider(price_per_hour=205, deposit_mode='EARNINGS')
                owner = get_or_create_account_for_legacy_user(user)
                profile = user.escort_profile
                profile.account = owner
                profile.save(update_fields=['account'])
                get_wallet(user=user, account=owner)
                game = GameCategory.objects.create(pk=63037, name='隔离资格时价')
                ProviderQualification.objects.create(profile=profile, game_category=game, provider_kind='GUARD',
                    platform='PC', security_level='CONFIDENTIAL', grade='LEGEND', price_per_hour=215)
                staff = make_console_user(['escort:view', 'escort:edit'])
                actor = get_or_create_account_for_legacy_user(staff)
                staff.admin_membership.account = actor
                staff.admin_membership.save(update_fields=['account'])
                fixtures[store.slug] = (self.client_for(store, actor), self.client_for(store, owner), profile)

        staff, owner, profile = fixtures[self.left.slug]
        other_staff, _, other_profile = fixtures[self.right.slug]
        path = f'/api/admin/escorts/{profile.pk}/'
        other_path = f'/api/admin/escorts/{other_profile.pk}/'
        with store_context(self.left):
            tx_count = Transaction.objects.count()
            self.assertTrue(pause_wallet_writes('admin-profile-prices'))
            self.assertEqual(staff.get(path).data['data']['price_per_hour'], 205)
            paused = staff.patch(path, {'price_per_hour': 206, 'coin_units_per_coin': 10}, format='json')
            self.assertEqual((paused.status_code, paused.data['errorCode']), (503, 'WALLET_BOOK_WRITE_PAUSED'))
            unchanged = staff.patch(path, {'bio': '停写期间更新档案简介'}, format='json')
            self.assertEqual(unchanged.data['data']['bio'], '停写期间更新档案简介')
            self.assertTrue(convert_live_wallets(pause_request_id='admin-profile-prices')['changed'])
            row = staff.get(path).data['data']
            self.assertEqual((row['price_per_hour'], row['qualifications'][0]['price_per_hour']), (2050, 2150))
            self.assertEqual(owner.get('/api/users/escorts/me/').data['data']['price_per_hour'], 2050)
            paused = staff.patch(path, {'qualifications': [], 'coin_units_per_coin': 100}, format='json')
            self.assertEqual((paused.status_code, paused.data['errorCode']), (503, 'WALLET_BOOK_WRITE_PAUSED'))

        other = other_staff.patch(other_path, {'price_per_hour': 225, 'coin_units_per_coin': 10}, format='json')
        self.assertEqual(other.data['data']['price_per_hour'], 225)
        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('admin-profile-prices', expected_coin_units=100))
            stale = staff.patch(path, {'price_per_hour': 225, 'coin_units_per_coin': 10}, format='json')
            self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
            saved = staff.patch(path, {'price_per_hour': 2060, 'coin_units_per_coin': 100,
                'qualifications': [{**row['qualifications'][0], 'price_per_hour': 2160}]}, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            profile.refresh_from_db()
            self.assertEqual((profile.price_per_hour, profile.qualifications.get().price_per_hour), (206, 216))
            self.assertEqual(Transaction.objects.count(), tx_count)
