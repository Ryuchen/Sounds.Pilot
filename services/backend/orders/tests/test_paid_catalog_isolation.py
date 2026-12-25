"""Paid catalogue terms follow the order and never the other store's service."""
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from orders.models import Gameplay, Order, ServiceItem
from orders.tests.factories import make_service, make_user
from stores.context import resolve_store, store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import Transaction, Wallet
from wallet.services import get_wallet


@skipUnless('store_b' in settings.DATABASES, 'requires two isolated stores')
@override_settings(STORE_DATABASE_ALIASES=('store_a', 'store_b') if settings.ISOLATED_CONTROL_PLANE else ('store_b',),
                   LEGACY_FORCE_AUTH_COMPAT=False, CELERY_TASK_ALWAYS_EAGER=False)
class PaidCatalogIsolationTest(TestCase):
    databases = {'default', *(alias for alias in settings.DATABASES
                               if alias == 'store_b' or alias == 'store_a' and settings.ISOLATED_CONTROL_PLANE)}

    def seed(self, store, host, price, rules):
        with store_context(store):
            from engagement.services import config as membership_config
            membership_config()
            user = make_user()
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            wallet = get_wallet(user=user, account=account)
            wallet.balance = 50000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=account, source_key='catalog-isolated-funds',
                kind=PointFundingLot.Kind.PREPAID, remaining=50000)
            play = Gameplay.objects.create(name='隔离测试沙保', code='catalog-qa')
            service = make_service(id=74001, name='隔离测试沙保同一档', catalog_key='catalog-qa-1',
                price=price, gameplay=play, platform='MOBILE', security_level='TOP_SECRET', rules=rules)
            return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0]), service.pk, wallet.pk

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def buy(self, client, service_id, request_id):
        return self.ok(client.post('/api/orders/create/', {'service_id': service_id,
            'dispatch_mode': 'BOSS_SELECT', 'client_request_id': request_id}, format='json'))['id']

    def check_paid(self, store, client, order_id, price, rules):
        detail = self.ok(client.get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual(detail['gameplay_snapshot']['rules'], rules)
        with store_context(store):
            order = Order.objects.get(pk=order_id)
            self.assertEqual((order.amount, order.original_amount, order.payment_status),
                             (price, price, Order.PaymentStatus.PAID))
            tx = Transaction.objects.get(order=order, tx_type=Transaction.TxType.PAY)
            self.assertEqual(tx.balance_before - tx.balance_after, price)

    def test_editing_one_store_does_not_change_paid_terms_or_other_store(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        if settings.ISOLATED_CONTROL_PLANE:
            Store.objects.update_or_create(slug='shenglang', defaults={
                'name': '声浪电竞', 'database_alias': 'store_a',
                'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
            })
        sl, xa = resolve_store(), xinan_store()
        sl_client, sl_service, sl_wallet = self.seed(sl, 'sl.esports.club', 28800, '声浪测试版：只记两次沙保')
        xinan_client, xinan_service, xinan_wallet = self.seed(xa, 'xa.esports.club', 10800, '兴安测试旧版：两次沙保和三次大保险')
        self.assertEqual(sl_service, xinan_service)
        sl_old = self.buy(sl_client, sl_service, 'test-paid-in-both-stores')
        xinan_old = self.buy(xinan_client, xinan_service, 'test-paid-in-both-stores')

        with store_context(xa):
            ServiceItem.objects.filter(pk=xinan_service).update(price=11800, rules='兴安测试新版：两次沙保和四次大保险')
        xinan_new = self.buy(xinan_client, xinan_service, 'test-paid-xinan-new')

        self.check_paid(sl, sl_client, sl_old, 28800, '声浪测试版：只记两次沙保')
        self.check_paid(xa, xinan_client, xinan_old, 10800, '兴安测试旧版：两次沙保和三次大保险')
        self.check_paid(xa, xinan_client, xinan_new, 11800, '兴安测试新版：两次沙保和四次大保险')
        with store_context(sl):
            item = ServiceItem.objects.get(pk=sl_service)
            self.assertEqual((item.price, item.rules), (28800, '声浪测试版：只记两次沙保'))
            self.assertEqual(Wallet.objects.get(pk=sl_wallet).balance, 21200)
            self.assertEqual(Order.objects.count(), 1)
        with store_context(xa):
            self.assertEqual(Wallet.objects.get(pk=xinan_wallet).balance, 27400)
            self.assertEqual(Order.objects.count(), 2)
