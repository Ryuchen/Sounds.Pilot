"""Platform fee reports read real settlements from each authorized store."""
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.mysql_test_support import require_disposable_mysql
from orders.models import Order
from orders.tests import test_provider_aftersale_status as order_fixture
from .context import current_store, store_context
from .models import PlatformAccount, PlatformRoleGrant, Store, StoreDomain
from .platform_auth import issue_tokens


@skipUnless({'store_a', 'store_b'}.issubset(settings.DATABASES), 'Requires isolated control and two store databases')
@override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'], ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class PlatformServiceFeeLedgerTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    login = order_fixture.ProviderAfterSaleStatusTest.login
    ok = order_fixture.ProviderAfterSaleStatusTest.ok
    prepare = order_fixture.ProviderAfterSaleStatusTest.prepare

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        self.first, self.second = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        for store, host in ((self.first, 'sl.esports.club'), (self.second, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})

    def charge(self, store, host, price):
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests

        with store_context(store):
            self.store = store
            self.client = APIClient(HTTP_HOST=host)
            order_fixture.ProviderAfterSaleStatusTest.setUp(self)
            PlatformServiceFeeTests.authorize_store(self)
            self.service.price = price
            self.service.save(update_fields=['price'])
            order_id, _ = self.prepare()
            PlatformServiceFeeTests.settle(self, order_id)
            fee = Order.objects.get(pk=order_id).platform_service_fees.get()
            self.assertEqual(fee.fee_coin_hundredths, price // 10)
            return timezone.localtime(fee.settled_at).strftime('%Y-%m')

    def platform_client(self, username, role, scope='*'):
        actor = PlatformAccount.objects.create(username=username, phone='13800001206', is_phone_verified=True)
        grant = PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token), grant

    def test_fee_ledger_uses_its_own_store_permissions_and_original_amounts(self):
        month = self.charge(self.first, 'sl.esports.club', 2560)
        self.assertEqual(self.charge(self.second, 'xa.esports.club', 5120), month)
        finance, _ = self.platform_client('fee-finance', PlatformRoleGrant.Role.FINANCE)
        scoped, _ = self.platform_client('fee-scoped', PlatformRoleGrant.Role.FINANCE, self.second.slug)
        orders, _ = self.platform_client('fee-viewer', PlatformRoleGrant.Role.ORDER_VIEWER)
        path = '/api/admin/platform/service-fees'
        self.assertEqual(orders.get(path, {'month': month}).status_code, 403)
        report = self.ok(finance.get(path, {'month': month}))
        self.assertEqual((report['status'], report['net_coin_hundredths'], report['net_coins']), ('VERIFIED', 768, 7))
        self.assertEqual({row['slug']: row['fees']['net_coin_hundredths'] for row in report['stores']},
                         {self.first.slug: 256, self.second.slug: 512})
        local = self.ok(scoped.get(path, {'month': month}))
        self.assertEqual((local['net_coin_hundredths'], [row['slug'] for row in local['stores']]),
                         (512, [self.second.slug]))
        ledger = self.ok(finance.get('/api/admin/platform/ledger', {'month': month}))
        self.assertEqual(ledger['platform_service_fee'], report)

    def test_fee_ledger_keeps_unavailable_stores_unknown_and_rechecks_live_scope(self):
        from orders.platform_service_fee_period import fee_period

        month = self.charge(self.first, 'sl.esports.club', 2560)
        finance, grant = self.platform_client('fee-final-check', PlatformRoleGrant.Role.FINANCE)
        path = '/api/admin/platform/service-fees'

        def unavailable(when):
            if current_store().pk == self.second.pk:
                raise DatabaseError('isolated store unavailable')
            return fee_period(when)

        with patch('stores.platform_service_fee_ledger.fee_period', side_effect=unavailable):
            report = self.ok(finance.get(path, {'month': month}))
        self.assertEqual((report['status'], report['net_coin_hundredths']), ('REVIEW', None))
        self.assertEqual({row['slug']: row['status'] for row in report['stores']},
                         {self.first.slug: 'VERIFIED', self.second.slug: 'UNAVAILABLE'})

        def revoke(when):
            PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=False)
            return fee_period(when)

        with patch('stores.platform_service_fee_ledger.fee_period', side_effect=revoke):
            response = finance.get(path, {'month': month})
        self.assertEqual(response.status_code, 403, response.data)
        self.assertNotIn('data', response.data)

    def test_global_finance_can_read_platform_ledger_before_store_registration(self):
        finance, grant = self.platform_client('fee-empty-directory', PlatformRoleGrant.Role.FINANCE)
        with (patch('stores.platform_service_fee_ledger.platform_stores_for', return_value=Store.objects.none()),
              patch('stores.platform_salary.platform_stores_for', return_value=Store.objects.none())):
            ledger = self.ok(finance.get('/api/admin/platform/ledger', {'month': '2026-11'}))
        self.assertFalse(ledger['complete'])
        report = ledger['platform_service_fee']
        self.assertEqual((report['status'], report['net_coin_hundredths'], report['stores']), ('VERIFIED', 0, []))

        PlatformRoleGrant.objects.create(account=grant.account, role=PlatformRoleGrant.Role.ORDER_VIEWER)

        def empty_directory(actor, action):
            if find.call_count == 2:
                PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=False)
            return Store.objects.none()

        with patch('stores.platform_service_fee_ledger.platform_stores_for', side_effect=empty_directory) as find:
            response = finance.get('/api/admin/platform/service-fees', {'month': '2026-11'})
        self.assertEqual(response.status_code, 403, response.data)

    def test_global_ledger_requires_global_permission_after_fee_scan(self):
        from orders.platform_service_fee_period import fee_period

        finance, grant = self.platform_client('fee-global-revoked', PlatformRoleGrant.Role.FINANCE)
        for store in (self.first, self.second):
            PlatformRoleGrant.objects.create(account=grant.account, role=grant.role, scope_slug=store.slug)

        def narrow_access(when):
            PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=False)
            return fee_period(when)

        month = {'month': '2026-11'}
        with patch('stores.platform_service_fee_ledger.fee_period', side_effect=narrow_access):
            response = finance.get('/api/admin/platform/ledger', month)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertNotIn('data', response.data)
        fees = self.ok(finance.get('/api/admin/platform/service-fees', month))
        self.assertEqual({row['slug'] for row in fees['stores']}, {self.first.slug, self.second.slug})

    def test_fee_report_enters_store_context_before_checking_cold_alias(self):
        finance, _ = self.platform_client('fee-cold-alias', PlatformRoleGrant.Role.FINANCE, self.second.slug)
        aliases = {}

        def load_connection(store):
            aliases[store.database_alias] = settings.DATABASES[store.database_alias]
            return store_context(store)

        with (patch('stores.platform_service_fee_ledger.settings', SimpleNamespace(DATABASES=aliases)),
              patch('stores.platform_service_fee_ledger.store_context', side_effect=load_connection) as enter):
            report = self.ok(finance.get('/api/admin/platform/service-fees', {'month': '2026-11'}))
        self.assertEqual([call.args[0].pk for call in enter.call_args_list], [self.second.pk])
        self.assertEqual((report['status'], report['net_coin_hundredths']), ('VERIFIED', 0))
