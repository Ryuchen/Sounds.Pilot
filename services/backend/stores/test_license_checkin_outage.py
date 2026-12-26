"""Expired signed License and check-in recovery in two operating stores."""
from contextlib import contextmanager
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointFundingLot
from orders.models import Order
from orders.tests.factories import make_provider, make_service, make_user
from stores.context import resolve_store, store_context
from stores.license_codes import issue
from stores.models import PlatformAccount, PlatformLicenseSettings, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from users.models import CheckinRecord, CheckinRuleConfig
from wallet.models import Transaction, Wallet
from wallet.services import get_wallet


DATABASES = {'default', 'store_a', 'store_b'}
LICENSE_PATH = '/api/admin/license/activate'
CHECKIN_PATH = '/api/users/checkin/'
BOSS_ID = 804191


@skipUnless(settings.ISOLATED_CONTROL_PLANE and DATABASES.issubset(settings.DATABASES),
            'requires independent control and two tenant test databases')
@override_settings(LICENSE_SNAPSHOT_CACHE_ENABLED=True, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True,
                   PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   PLATFORM_PASS_REPAYMENT_ENABLED=True)
class LicenseCheckinOutageTests(TransactionTestCase):
    databases = DATABASES & settings.DATABASES.keys()

    @contextmanager
    def control_disconnect(self):
        control = connections['default']
        if control.vendor == 'mysql':
            if not getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None):
                self.skipTest('requires registered independent control MySQL')
            from stores.test_certificate_admission_mysql import _stop_registered_control
            with _stop_registered_control() as server:
                server.set()
                yield
            return

        def fail_sql(_execute, _sql, _params, _many, _context):
            raise DatabaseError('simulated control SQL failure')

        with control.execute_wrapper(fail_sql):
            yield

    def prepare_store(self, slug, alias, host, balance, issuer, expires_at):
        store, _ = Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        with store_context(store):
            from engagement.services import config as membership_config
            membership_config()
            owner = admin(f'checkin-owner-{slug}', super_admin=True)
            owner.is_phone_verified = True
            owner.save(update_fields=['is_phone_verified'])
            owner_token, _ = issue_account_tokens(owner, auth_method='password_sms')
            user = make_user()
            ClubAccount.objects.create_account(id=BOSS_ID, username=user.username, account_type='BOSS')
            boss = get_or_create_account_for_legacy_user(user)
            wallet = get_wallet(account=boss, user=user)
            wallet.balance = balance
            wallet.save(update_fields=['balance'])
            boss_token, _ = issue_account_tokens(boss)

        staff = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + owner_token)
        client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + boss_token)
        _, code = issue(issuer, store_slug=slug, tier='PRO', kind='INITIAL', ends_at=expires_at, amount_due_fen=0)
        response = staff.post(LICENSE_PATH, {'license_code': code}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_license(staff, 'ACTIVE', 'ONLINE')
        return staff, client

    def assert_license(self, staff, status, source):
        response = staff.get(LICENSE_PATH)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual((data['status'], data['license_source']), (status, source))
        return data

    def test_expired_checkin_resumes_only_in_renewed_store_after_control_recovers(self):
        PlatformLicenseSettings.objects.update_or_create(pk=1, defaults={'default_grace_days': 0})
        issuer = PlatformAccount.objects.create(username='checkin-issuer', phone='13800001881', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=issuer, role='SUPER_ADMIN', scope_slug='*')
        issuer_token = AccessToken(issue_tokens(issuer, 'SMS', issuer.phone)[0])
        finance = PlatformAccount.objects.create(username='checkin-finance', phone='13800001882', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug='xinan')
        finance_client = APIClient(HTTP_HOST='admin.esports.club',
                                   HTTP_AUTHORIZATION='Bearer ' + issue_tokens(finance, 'SMS', finance.phone)[0])
        finance_path = '/api/admin/platform/withdrawals/xinan'

        expires_at = (timezone.now() + timedelta(minutes=5)).replace(second=1, microsecond=0)
        neighbor_staff, neighbor = self.prepare_store('shenglang', 'store_a', 'sl.esports.club', 300, issuer_token, expires_at)
        staff, boss = self.prepare_store('xinan', 'store_b', 'xa.esports.club', 1700, issuer_token, expires_at)
        with store_context(resolve_store('xinan')):
            CheckinRuleConfig.objects.update_or_create(pk=1, defaults={'daily_spend_required': 1000})
            PointFundingLot.objects.create(account_id=BOSS_ID, source_key='checkin-outage-prepaid',
                                           kind=PointFundingLot.Kind.PREPAID, remaining=1700)
            provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider_account = get_or_create_account_for_legacy_user(provider)
            profile = provider.escort_profile
            profile.account = provider_account
            profile.save(update_fields=['account'])
            service = make_service(price=1000)
            provider_token, _ = issue_account_tokens(provider_account)
        player = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + provider_token)
        self.assertEqual(finance_client.get(finance_path).status_code, 200)

        with patch('django.utils.timezone.now', return_value=expires_at - timedelta(seconds=1)):
            paid = boss.post('/api/orders/create/', {'service_id': service.pk, 'provider_id': provider_account.pk,
                             'client_request_id': 'checkin-outage-core-order'}, format='json')
        self.assertEqual(paid.data['code'], 0, paid.data)
        order_id = paid.data['data']['id']
        payment = Transaction.objects.using('store_b').get(order_id=order_id, tx_type=Transaction.TxType.PAY)
        self.assertEqual((payment.amount, payment.balance_before, payment.balance_after), (-1000, 1700, 700))

        with patch('django.utils.timezone.now', return_value=expires_at):
            request = {'client_request_id': 'checkin-after-license-recovery',
                       'expected_date': timezone.localdate().isoformat(), 'account_business_cycle': 1}
            with self.control_disconnect():
                started = player.post(f'/api/orders/orders/{order_id}/start/', {}, format='json')
                self.assertEqual(started.data['code'], 0, started.data)
                self.assertEqual(Order.objects.using('store_b').get(pk=order_id).status, Order.Status.IN_SERVICE)
                for owner, client, alias, balance in (
                    (staff, boss, 'store_b', 700), (neighbor_staff, neighbor, 'store_a', 300),
                ):
                    with self.subTest(alias=alias):
                        status = self.assert_license(owner, 'EXPIRED', 'CACHE')
                        self.assertFalse(status['allow_new_accounts'])
                        wallet = client.get('/api/wallet/info/')
                        self.assertEqual(wallet.status_code, 200, wallet.data)
                        self.assertEqual(wallet.data['data']['balance'], balance)
                        denied = client.post(CHECKIN_PATH, request, format='json')
                        self.assertEqual(denied.status_code, 403, denied.data)
                        self.assertFalse(CheckinRecord.objects.using(alias).filter(account_id=BOSS_ID).exists())
                        self.assertEqual(Wallet.objects.using(alias).get(account_id=BOSS_ID).balance, balance)
                self.assertEqual(boss.post(CHECKIN_PATH, request, format='json', HTTP_HOST='sl.esports.club').status_code, 401)
                finance_offline = finance_client.get(finance_path)
                self.assertEqual(finance_offline.status_code, 503, finance_offline.data)
                self.assertIn('平台身份服务暂不可用', str(finance_offline.data))

            renewal, code = issue(issuer_token, store_slug='xinan', tier='PRO', kind='RENEW', amount_due_fen=0)
            activated = staff.post(LICENSE_PATH, {'license_code': code}, format='json')
            self.assertEqual(activated.status_code, 200, activated.data)
            self.assertEqual(self.assert_license(staff, 'ACTIVE', 'ONLINE')['current']['id'], str(renewal.pk))
            self.assert_license(neighbor_staff, 'EXPIRED', 'ONLINE')
            self.assertEqual(finance_client.get(finance_path).status_code, 200)
            self.assertEqual(finance_client.get('/api/admin/platform/withdrawals/shenglang').status_code, 404)

            accepted = boss.post(CHECKIN_PATH, request, format='json')
            self.assertEqual(accepted.status_code, 200, accepted.data)
            self.assertEqual(accepted.data['code'], 0, accepted.data)
            replay = boss.post(CHECKIN_PATH, request, format='json')
            self.assertTrue(replay.data['replayed'], replay.data)
            self.assertEqual(replay.data['data'], accepted.data['data'])
            self.assertEqual(neighbor.post(CHECKIN_PATH, request, format='json').status_code, 403)

        record = CheckinRecord.objects.using('store_b').select_related('reward_transaction').get(account_id=BOSS_ID)
        reward = record.reward_transaction
        self.assertEqual(record.pk, accepted.data['data']['record_id'])
        self.assertEqual((reward.tx_type, reward.amount, reward.balance_before, reward.balance_after),
                         (Transaction.TxType.REWARD, 10, 700, 710))
        self.assertEqual(Wallet.objects.using('store_b').get(account_id=BOSS_ID).balance, 710)
        self.assertFalse(CheckinRecord.objects.using('store_a').filter(account_id=BOSS_ID).exists())
        self.assertEqual(Wallet.objects.using('store_a').get(account_id=BOSS_ID).balance, 300)
