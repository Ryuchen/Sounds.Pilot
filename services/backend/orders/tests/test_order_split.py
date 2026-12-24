"""订单拆账（推荐人分佣 + 老板折扣 + 完成入账）单元测试。"""

from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.tests import test_platform_service_fee as scenario

from orders.models import Order
from orders.settlement import build_provider_shares, compute_split
from orders.tests.factories import (
    Transaction,
    make_boss_type,
    make_service,
    make_user,
)
from wallet.models import SystemConfig, get_commission_rate
from wallet.models import COMMISSION_RATE_KEY


class ComputeSplitTest(APITestCase):
    def test_basic_split(self):
        for rate, referral, expected in (
            (20, 50, (20, 8000, 1000, 1000)),
            (0, 50, (0, 10000, 0, 0)),
            (30, 0, (30, 7000, 0, 3000)),
            (100, 0, (100, 0, 0, 10000)),
            (200, 200, (100, 0, 10000, 0)),
        ):
            with self.subTest(rate=rate, referral=referral):
                split = compute_split(10000, rate, referral)
                self.assertEqual((split.commission_rate, split.provider_income,
                                  split.inviter_commission, split.shop_income), expected)
                self.assertEqual(split.funding_required, 0)
                self.assertEqual(split.provider_income + split.inviter_commission + split.shop_income,
                                 10000 + split.funding_required)
        share, = build_provider_shares(1000, [{'commission_rate': 100}])
        self.assertEqual((share.settlement_base, share.provider_income), (1000, 0))

    def test_rounding_remainder_to_shop(self):
        split = compute_split(333, 33, 33)
        total = split.provider_income + split.inviter_commission + split.shop_income
        self.assertEqual(total, 333 + split.funding_required)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ORDER_PAYMENT_WRITERS={})
class SplitFixture(APITransactionTestCase):
    """服务完成和实际到账分开验证。"""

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


class CreateOrderSplitTest(SplitFixture):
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
        self.assertEqual(order.inviter_commission, 1000)
        self.assertEqual(order.shop_income, 1000)
        self.assertEqual(order.provider_income, 8000)
        # 不得把超过本金的分账写成已结清。
        from django.db import IntegrityError, transaction
        from django.utils import timezone
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=order.pk).update(inviter_commission=5000, settled_at=timezone.now())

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


class CompleteOrderSplitSettlementTest(SplitFixture):
    def complete(self):
        pk, _ = self.prepare()
        order = Order.objects.get(pk=pk)
        self.assertEqual(order.status, Order.Status.COMPLETED)
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        self.settle(pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        return order

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_platform_fee_before_referral_matches_accrual(self):
        self.invite(10)
        self.fixture.authorize_store(self)
        order = self.complete()
        self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 1000)
        self.assertEqual(order.transactions.get(wallet__account=self.customer.inviter).amount, 190)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
                       SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True)
    def test_funded_main_without_addon_verifies_actual_fee(self):
        from engagement.models import PointFundingLot
        self.invite(10)
        self.fixture.authorize_store(self)
        from orders.tests.factories import make_boss_type
        self.customer.boss_type = make_boss_type(discount_rate=90)
        self.customer.save(update_fields=['boss_type'])
        PointFundingLot.objects.filter(account=self.customer).update(remaining=49500)
        PointFundingLot.objects.create(account=self.customer, source_key='gift-fee', kind='GIFT', remaining=500)
        pk, _ = self.prepare(gift_balance_amount=500)
        self.settle(pk)
        order = Order.objects.get(pk=pk)
        self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 1000)
        self.assertEqual((order.original_amount, order.amount, order.points_settlement.provider_units), (10000, 9000, 8000))
        self.assertEqual(order.points_settlement.inviter_transaction.amount, 40)
        from orders.platform_service_fee_evidence import accrued_amount
        from stores.context import store_context
        from django.db import transaction
        with store_context(self.store):
            fee = order.platform_service_fees.get()
            self.assertEqual(accrued_amount(fee), 1000)
            for tx in (order.points_settlement.inviter_transaction, order.points_settlement.store_transaction):
                with self.subTest(tx=tx.pk), transaction.atomic():
                    Transaction.objects.filter(pk=tx.pk).update(balance_after=tx.balance_after + 1)
                    self.assertIsNone(accrued_amount(fee))
                    transaction.set_rollback(True)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_unverified_platform_fee_rolls_back_referral(self):
        from orders.settlement import SettlementError
        self.invite(10)
        pk, _ = self.prepare()
        with self.assertRaisesMessage(SettlementError, '实际平台费'):
            self.settle(pk)
        order = Order.objects.get(pk=pk)
        self.assertIsNone(order.settled_at)
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())

    def test_lost_referral_terms_cannot_change_the_settlement_basis(self):
        from orders.settlement import SettlementError
        self.invite(10)
        pk, _ = self.prepare()
        Order.objects.filter(pk=pk).update(wallet_split_snapshot=None)
        with self.assertRaisesMessage(SettlementError, '推荐佣金与原分账不一致'):
            self.settle(pk)
        self.assertFalse(Transaction.objects.filter(order_id=pk, tx_type='INCOME').exists())

    def test_provider_credited_split_income(self):
        order = self.complete()
        tx = Transaction.objects.get(order=order, wallet__account=self.accounts[self.provider.pk])
        self.assertEqual((tx.wallet.balance, tx.amount, tx.tx_type), (8000, 8000, Transaction.TxType.INCOME))

    def test_inviter_credited_commission(self):
        self.invite(10)
        order = self.complete()
        provider = order.transactions.get(wallet__account=self.accounts[self.provider.pk])
        inviter = order.transactions.get(wallet__account=self.customer.inviter)
        self.assertEqual((provider.wallet.balance, inviter.wallet.balance), (8000, 200))
        self.assertEqual((inviter.amount, inviter.tx_type), (200, Transaction.TxType.INCOME))

    def test_single_provider_zero_income_credits_nothing(self):
        from wallet.services import get_wallet
        wallet = get_wallet(user=self.provider, account=self.accounts[self.provider.pk])
        self.assertEqual(wallet.balance, 0)
        self.service.commission_rate = 100
        self.service.save(update_fields=['commission_rate'])
        order = self.complete()
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 0)
        self.assertEqual((order.provider_income, order.shop_income), (0, 10000))
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 10000)
