from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from coupons.benefits import issue
from coupons.models import UserCoupon, VipMonthlyCouponGrant
from engagement.models import MemberProfile, PointFundingLot, VipTier
from engagement.services import config
from orders.models import Order
from orders.tests.factories import make_boss_type, make_console_user, make_service, make_user
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes
from wallet.services import get_wallet
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
                   DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, BOSS_FUNDING_SELECTION_ENABLED=False,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_COMMITTED_OPENING_ENABLED=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class SafetyBoxQuoteCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, _ = WalletPrecisionAuditTests.make_stores(self)
        self.host = 'sl.esports.club'
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=[self.host]))
        StoreDomain.objects.update_or_create(hostname=self.host, defaults={'store': self.left, 'active': True})

    def client_for(self, account):
        token, _ = issue_account_tokens(account)
        return APIClient(HTTP_HOST=self.host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_open_safety_box_quotes_read_current_terms_while_preserving_original_coupon(self):
        with store_context(self.left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            config()
            original = make_service(name='原安全箱', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
            replacement = make_service(name='当前安全箱', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
            tier = VipTier.objects.create(level=6, boss_type=make_boss_type(discount_rate=100), recharge_threshold=1,
                monthly_coupon_count=2, monthly_discount=80, season_discount=50, safe_box_service_ids=[replacement.pk])
            legacy = make_user()
            owner = get_or_create_account_for_legacy_user(legacy)
            owner.boss_type = tier.boss_type
            owner.save(update_fields=['boss_type'])
            wallet = get_wallet(account=owner, user=legacy)
            wallet.balance = 20000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=owner, source_key='safe-box-quote-principal', kind='PREPAID', remaining=20000)
            deadline = timezone.now() + timedelta(days=2)
            owned, = issue(owner, f'vip-safe:{owner.pk}:{owner.business_cycle}:0', name='已发安全箱券',
                rate=80, scope='SAFE_BOX', limit_units=1, service_ids=[original.pk], expires_at=deadline)
            user = make_console_user(['order:dispatch'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            boss_client, staff_client = self.client_for(owner), self.client_for(staff)
            params = {'service_id': replacement.pk, 'user_coupon_id': owned.pk}

            def boss_quote():
                return boss_client.post('/api/orders/quote/', params, format='json')

            def staff_quote():
                return staff_client.get('/api/admin/orders/dispatch-quote/', {**params, 'customer_id': owner.pk})

            def assert_quote(response, expected):
                self.assertEqual(response.data['code'], 0, response.data)
                quote = response.data['data']
                self.assertEqual((quote['amount'], quote['coupon_discount'], quote.get('coin_units_per_coin', 10)), expected)

            self.assertTrue(pause_wallet_writes('safety-box-quote-cutover'))
            assert_quote(boss_quote(), (5000, 5000, 10))
            assert_quote(staff_quote(), (5000, 5000, 10))
            owned.coupon.refresh_from_db()
            self.assertEqual((owned.coupon.discount_rate, owned.coupon.service_ids), (80, [original.pk]))
            self.assertTrue(convert_live_wallets(pause_request_id='safety-box-quote-cutover')['changed'])
            Wallet.objects.filter(pk=wallet.pk).update(account=None)
            assert_quote(boss_quote(), (50000, 50000, 100))
            staff_result = staff_quote()
            self.assertEqual((staff_result.status_code, staff_result.data.get('errorCode')),
                             (409, 'WALLET_PAYMENT_UNAVAILABLE'))
            owned.refresh_from_db()
            owned.coupon.refresh_from_db()
            self.assertEqual((owned.status, owned.coupon.discount_rate, owned.coupon.service_ids, owned.valid_to),
                             ('UNUSED', 80, [original.pk], deadline))
            wallet.refresh_from_db()
            self.assertEqual((wallet.account_id, wallet.balance), (None, 200000))
            self.assertEqual(UserCoupon.objects.filter(account=owner).count(), 1)
            self.assertFalse(MemberProfile.objects.filter(account=owner).exists())
            self.assertFalse(VipMonthlyCouponGrant.objects.filter(account=owner).exists())
            self.assertFalse(Order.objects.filter(customer_account=owner).exists())
