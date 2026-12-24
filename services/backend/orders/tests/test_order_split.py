"""订单拆账（推荐人分佣 + 老板折扣 + 完成入账）单元测试。"""

from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.tests import test_platform_service_fee as scenario

from orders.models import Order
from orders.settlement import compute_split
from orders.tests.factories import (
    Transaction,
    make_boss_type,
    make_service,
    make_user,
)
from wallet.models import SystemConfig, get_commission_rate
from wallet.models import COMMISSION_RATE_KEY


class ComputeSplitTest(APITestCase):
    def test_invariant_includes_required_store_funding(self):
        split = compute_split(10000, 20, 50)
        self.assertEqual(
            split.provider_income + split.inviter_commission + split.shop_income,
            10000 + split.funding_required,
        )

    def test_basic_split(self):
        # 平台抽成 = 10000*20% = 2000；陪玩实得 8000
        # 推荐人 = 10000*50% = 5000；门店补足 3000。
        split = compute_split(10000, 20, 50)
        self.assertEqual(split.commission_rate, 20)
        self.assertEqual(split.provider_income, 8000)
        self.assertEqual(split.inviter_commission, 5000)
        self.assertEqual((split.shop_income, split.funding_required), (0, 3000))

    def test_zero_commission(self):
        split = compute_split(10000, 0, 50)
        self.assertEqual(split.provider_income, 10000)
        self.assertEqual(split.inviter_commission, 5000)
        self.assertEqual(split.shop_income, 0)
        self.assertEqual(split.funding_required, 5000)

    def test_no_inviter_rate_all_to_shop(self):
        split = compute_split(10000, 30, 0)
        self.assertEqual(split.provider_income, 7000)
        self.assertEqual(split.inviter_commission, 0)
        self.assertEqual(split.shop_income, 3000)

    def test_rate_clamped(self):
        # 抽成率超界回落，分佣率超界裁剪
        split = compute_split(10000, 200, 200)
        self.assertEqual(split.commission_rate, 100)
        self.assertEqual(split.provider_income, 0)
        self.assertEqual(split.inviter_commission, 10000)
        self.assertEqual(split.shop_income, 0)

    def test_rounding_remainder_to_shop(self):
        # 333*? 取整余项归店铺，仍满足恒等式
        split = compute_split(333, 33, 33)
        total = split.provider_income + split.inviter_commission + split.shop_income
        self.assertEqual(total, 333 + split.funding_required)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ORDER_PAYMENT_WRITERS={})
class LegacySplitFixture(APITransactionTestCase):
    """原付款无新版本时仍按原口径结算，服务完成和实际到账分开验证。"""

    fixture = scenario.PlatformServiceFeeTests
    login = fixture.login
    ok = fixture.ok
    prepare = fixture.prepare
    settle = fixture.settle

    def setUp(self):
        self.fixture.setUp(self)
        self.customer = self.accounts[self.boss.pk]
        self.login(self.boss)

    def invite(self, rate):
        user = make_user()
        self.customer.inviter = get_or_create_account_for_legacy_user(user)
        self.customer.inviter_commission_rate = rate
        self.customer.save(update_fields=['inviter', 'inviter_commission_rate'])
        return user


class CreateOrderSplitTest(LegacySplitFixture):
    def _create(self, service):
        response = self.client.post('/api/orders/create/', {
            'service_id': service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'client_request_id': str(uuid4()),
        }, format='json')
        self.ok(response)
        return response

    def test_service_commission_rate_used(self):
        service = make_service(price=10000, commission_rate=30)
        res = self._create(service)
        self.assertEqual(res.data['code'], 0)
        order = Order.objects.get(id=res.data['data']['id'])
        self.assertEqual(order.commission_rate, 30)
        self.assertEqual(order.provider_income, 7000)
        self.assertEqual(order.shop_income, 3000)
        self.assertEqual(order.inviter_commission, 0)

    def test_fallback_to_global_commission(self):
        SystemConfig.objects.update_or_create(
            key=COMMISSION_RATE_KEY, defaults={'value': '25'}
        )
        service = make_service(price=10000)  # commission_rate=None
        res = self._create(service)
        order = Order.objects.get(id=res.data['data']['id'])
        self.assertEqual(order.commission_rate, get_commission_rate())
        self.assertEqual(order.commission_rate, 25)
        self.assertEqual(order.provider_income, 7500)

    def test_inviter_commission_recorded(self):
        inviter = self.invite(50)
        service = make_service(price=10000, commission_rate=20)
        res = self._create(service)
        order = Order.objects.get(id=res.data['data']['id'])
        self.assertEqual(order.inviter_id, inviter.id)
        self.assertEqual(order.inviter_commission, 5000)
        self.assertEqual(order.shop_income, 0)
        self.assertEqual(order.provider_income, 8000)
        # A projected shortfall is valid while pending, but cannot be marked
        # settled without verified funding recorded by the settlement flow.
        from django.db import IntegrityError, transaction
        from django.utils import timezone
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=order.pk).update(settled_at=timezone.now())

    def test_boss_type_discount_applied(self):
        boss_type = make_boss_type(discount_rate=90)  # 九折
        self.customer.boss_type = boss_type
        self.customer.save(update_fields=['boss_type'])
        service = make_service(price=10000, commission_rate=20)
        res = self._create(service)
        self.assertEqual(res.data['code'], 0)
        # 实付 = 10000*90% = 9000
        self.assertEqual(res.data['data']['amount'], 9000)
        order = Order.objects.get(id=res.data['data']['id'])
        self.assertEqual(order.amount, 9000)
        self.assertEqual(order.provider_income, 7200)  # 9000*80%
        self.assertEqual(order.shop_income, 1800)


class CompleteOrderSplitSettlementTest(LegacySplitFixture):
    def complete(self):
        pk, _ = self.prepare()
        order = Order.objects.get(pk=pk)
        self.assertEqual(order.status, Order.Status.COMPLETED)
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        self.settle(pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        return order

    def test_provider_credited_split_income(self):
        order = self.complete()
        tx = Transaction.objects.get(order=order, wallet__account=self.accounts[self.provider.pk])
        self.assertEqual((tx.wallet.balance, tx.amount, tx.tx_type), (8000, 8000, Transaction.TxType.INCOME))

    def test_inviter_credited_commission(self):
        self.invite(10)
        order = self.complete()
        provider = order.transactions.get(wallet__account=self.accounts[self.provider.pk])
        inviter = order.transactions.get(wallet__account=self.customer.inviter)
        self.assertEqual((provider.wallet.balance, inviter.wallet.balance), (8000, 1000))
        self.assertEqual((inviter.amount, inviter.tx_type), (1000, Transaction.TxType.INCOME))

    def test_single_provider_zero_income_credits_nothing(self):
        self.service.commission_rate = 100
        self.service.save(update_fields=['commission_rate'])
        order = self.complete()
        self.assertEqual((order.provider_income, order.shop_income), (0, 10000))
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 10000)
