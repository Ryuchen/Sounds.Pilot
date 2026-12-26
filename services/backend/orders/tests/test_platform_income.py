"""订单结算时 shop_income 入平台钱包的接口测试。

覆盖：
- 报单审核通过且结算时钟到期后，shop_income 归集到平台系统账户钱包，
  并落一条 SHOP_INCOME 流水。
- shop_income 为 0 时不产生平台流水。
- 平台入账不污染陪玩收益口径（陪玩仍按 provider_income 入账）。
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from engagement.confirmation import process_order
from orders.models import Order
from orders.tests import test_provider_aftersale_status as flow
from orders.tests.test_release_flow import settlement_time
from wallet.models import Transaction, get_platform_wallet

User = get_user_model()


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False,
                   WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class ShopIncomeSettlementTest(APITestCase):
    def setUp(self):
        flow.ProviderAfterSaleStatusTest.setUp(self)

    login = flow.ProviderAfterSaleStatusTest.login
    ok = flow.ProviderAfterSaleStatusTest.ok
    prepare = flow.ProviderAfterSaleStatusTest.prepare

    def _settle(self, order_id):
        with settlement_time(timezone.now() + timedelta(hours=73)):
            self.assertTrue(process_order(order_id))
        return Order.objects.get(pk=order_id)

    def test_platform_account_seeded(self):
        # 数据迁移应已创建禁登录的平台系统账户
        platform_user = User.objects.get(username=settings.PLATFORM_SYSTEM_USERNAME)
        self.assertFalse(platform_user.is_active)
        self.assertFalse(platform_user.has_usable_password())

    def test_complete_credits_shop_income_to_platform_wallet(self):
        platform_before = get_platform_wallet().balance
        order_id, _ = self.prepare()
        order = self._settle(order_id)

        platform_wallet = get_platform_wallet()
        self.assertEqual(platform_wallet.balance, platform_before + 2000)
        tx = Transaction.objects.get(
            wallet=platform_wallet,
            order=order,
            tx_type=Transaction.TxType.SHOP_INCOME,
        )
        self.assertEqual(tx.amount, 2000)
        self.assertEqual(tx.balance_after, platform_before + 2000)
        self.assertEqual(tx.remark, f'平台收入：{order.order_no}')

    def test_provider_income_unaffected_by_platform_credit(self):
        order_id, _ = self.prepare()
        order = self._settle(order_id)

        income_tx = Transaction.objects.get(
            wallet__user=self.provider,
            order=order,
            tx_type=Transaction.TxType.INCOME,
        )
        self.assertEqual(income_tx.amount, 8000)

    def test_zero_shop_income_creates_no_platform_tx(self):
        self.service.commission_rate = 0
        self.service.save(update_fields=['commission_rate'])
        order_id, _ = self.prepare()
        order = self._settle(order_id)

        platform_wallet = get_platform_wallet()
        self.assertFalse(
            Transaction.objects.filter(
                wallet=platform_wallet,
                order=order,
                tx_type=Transaction.TxType.SHOP_INCOME,
            ).exists()
        )
