"""普通发钱在真实隔离 MySQL 上按本店库时钟到期，应用时钟不能代替到期判断。

锚点：docs/development/29-首版功能盘点与交付排期.md 首批 A 线（验收05/验收12 的计时准备）。
三条验收逐项留证：没到期不发、到期后实际账上钱对、重复执行不多发；两店各自跑同一份样本，
互相不受影响。这里只补计时，不改到期规则，也不碰他人未提交的 test_fractional_single_payout.py。
"""
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from common.mysql_test_support import require_disposable_mysql
from engagement import test_confirmation_realtime as fixture
from engagement.confirmation import process_order
from engagement.models import ConsumptionConfirmation, LicenseRefundVipDecision, PointLedger
from orders.models import Order
from orders.service_settlement import legacy_report_next_subject_id
from orders.tests.test_release_flow import settlement_time
from stores.context import store_context
from stores.db import transaction as store_transaction
from stores.models import Store
from wallet.models import Transaction, get_platform_wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys()
            and all(connections[alias].vendor == 'mysql' for alias in ('default', 'store_a', 'store_b')),
            'Requires a disposable MySQL control schema and two MySQL stores')
@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=False,
                   LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False)
class OrdinaryPayoutStoreClockMySQLTest(APITransactionTestCase):
    """同一份普通订单在两家店分别按库时钟到期入账。"""
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    reset_sequences = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for alias in cls.databases:
            require_disposable_mysql(connections[alias])

    def stores(self):
        return [
            Store.objects.update_or_create(slug=slug, defaults={
                'name': name, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })[0]
            for slug, name, alias in (('shenglang', '声浪电竞', 'store_a'), ('xinan', '兴安电竞', 'store_b'))
        ]

    def attest(self, order, report):
        """报单和审核时钟证据按本店库时钟采样，与真实提交时点一致。"""
        report.commission_rate = order.commission_rate
        report.audited_at = report.submitted_at
        report.auditor = report.provider
        report.save(update_fields=['commission_rate', 'audited_at', 'auditor'])
        subject_id = legacy_report_next_subject_id(order, report.pk)
        with settlement_time(report.submitted_at):
            clock = self.sample()
            self.record(order, 'SUBMISSION', subject_id, 'SUBMIT', clock)
            self.record(order, 'SUBMISSION', subject_id, 'REVIEW', clock)
        return subject_id

    @staticmethod
    def sample():
        from wallet.settlement_clocks import sample
        return sample()

    @staticmethod
    def record(order, kind, subject_id, action, clock):
        from wallet.settlement_clocks import record
        return record(order, kind, subject_id, action, clock)

    def payout_sample(self, store):
        """一家店的到期发钱样本：未到不发 → 到期一次到账 → 重放不多发。"""
        with store_context(store):
            fixture.ConfirmationRealtimeTest.setUp(self)
            self.now = timezone.now()
            # 夹具默认用 SQLite 测试时钟记初次报单；本文件按本店库时钟重记。
            with patch.object(fixture, 'attest_legacy_report',
                              lambda order, report, **kwargs: self.attest(order, report)):
                with store_transaction.atomic():
                    order = fixture.ConfirmationRealtimeTest.order(self, report_age=10)
            Order.objects.filter(pk=order.pk).update(
                service_clock_version=1, service_aftersale_hours=72,
                service_freeze_hours=72, service_deposit_percent=0,
            )
            order.refresh_from_db()
            report = order.provider_reports.get()
            self.attest(order, report)
            submitted = report.submitted_at
            report_deadline = submitted + timedelta(hours=72)
            aftersale_deadline = order.completed_at + timedelta(hours=72)
            platform = get_platform_wallet()
            platform.refresh_from_db()
            platform_before = platform.balance
            provider_before = self.wallet.balance
            boss_before = self.customer_wallet.balance

            # 只拨快应用时钟、店库时钟仍为真实时间：不得发钱。
            with patch('django.utils.timezone.now', return_value=report_deadline):
                self.assertFalse(process_order(order.pk))
            self.assertNothingPaid(order, provider_before, boss_before, platform_before)

            # 店库时钟停在到期前 1 微秒：仍不发，账上钱不变。
            with settlement_time(aftersale_deadline):
                with settlement_time(report_deadline - timedelta(microseconds=1)):
                    self.assertFalse(process_order(order.pk))
            self.assertNothingPaid(order, provider_before, boss_before, platform_before)

            # 店库时钟到达到期点：一次到账，金额与流水逐笔核对。
            with settlement_time(report_deadline):
                self.assertTrue(process_order(order.pk))
            order.refresh_from_db()
            self.wallet.refresh_from_db()
            platform.refresh_from_db()
            self.assertEqual(order.settled_at, report_deadline)
            self.assertEqual(order.consumption_confirmed_at, report_deadline)
            self.assertEqual((self.wallet.balance, provider_before), (800, 0))
            self.assertEqual(platform.balance, platform_before + 200)
            # 发钱只影响陪玩钱包和门店平台钱包，老板实付不变。
            self.assertEqual(self.customer_wallet.balance, boss_before)
            income = Transaction.objects.get(order=order, tx_type='INCOME')
            shop = Transaction.objects.get(order=order, tx_type='SHOP_INCOME')
            self.assertEqual((income.amount, income.balance_before, income.balance_after), (800, 0, 800))
            self.assertEqual((shop.amount, shop.balance_before, shop.balance_after),
                             (200, platform_before, platform_before + 200))
            self.assertEqual(sum(order.transactions.values_list('amount', flat=True)), 0)
            confirmation = ConsumptionConfirmation.objects.get(order=order)
            self.assertEqual((confirmation.account_id, confirmation.amount, confirmation.refunded_amount),
                             (self.boss_account.pk, 1000, 0))

            # 之后再次用可信库时钟处理：只读原结果，不增加收益、平台收入或实销。
            with settlement_time(report_deadline + timedelta(seconds=1)):
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            self.wallet.refresh_from_db()
            platform.refresh_from_db()
            self.assertEqual((self.wallet.balance, platform.balance), (800, platform_before + 200))
            self.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME').count(), 1)
            self.assertEqual(Transaction.objects.filter(order=order, tx_type='SHOP_INCOME').count(), 1)
            self.assertEqual(ConsumptionConfirmation.objects.filter(order=order).count(), 1)
            self.assertEqual(order.settled_at, report_deadline)
            return (order.pk, income.pk, shop.pk, self.wallet.balance, platform.balance, order.settled_at)

    def assertNothingPaid(self, order, provider_before, boss_before, platform_before):
        order.refresh_from_db()
        self.wallet.refresh_from_db()
        platform = get_platform_wallet()
        platform.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertIsNone(order.consumption_confirmed_at)
        self.assertEqual(self.wallet.balance, provider_before)
        self.assertEqual(self.customer_wallet.balance, boss_before)
        self.assertEqual(platform.balance, platform_before)
        self.assertFalse(Transaction.objects.filter(order=order, tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
        self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())

    def test_concurrent_confirmation_pays_and_grants_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        store, _ = self.stores()
        with store_context(store):
            fixture.ConfirmationRealtimeTest.setUp(self)
            with patch.object(fixture, 'attest_legacy_report', self.attest), store_transaction.atomic():
                order = fixture.ConfirmationRealtimeTest.order(self)

        start = Barrier(2)

        def confirm():
            try:
                with store_context(store):
                    start.wait(timeout=10)
                    return process_order(order.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(confirm) for _ in range(2)]
            self.assertEqual(sorted(job.result(timeout=30) for job in jobs), [False, True])
        with store_context(store):
            self.assertEqual(order.transactions.get(tx_type='INCOME').amount, 800)
            self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 200)
            self.assertEqual(ConsumptionConfirmation.objects.get(order=order).amount, 1000)
            self.assertEqual(LicenseRefundVipDecision.objects.get(order=order).outcome, 'ALLOW')
            self.assertEqual(PointLedger.objects.get(order=order, kind='CONSUMPTION').amount, 1000)
            self.provider.escort_profile.refresh_from_db()
            self.assertEqual(self.provider.escort_profile.completed_order_count, 1)

    def test_two_stores_each_pay_once_on_their_own_database_clock(self):
        first, second = self.stores()
        first_result = self.payout_sample(first)
        second_result = self.payout_sample(second)
        # 两家店各自独立得到同样的金额；到期时刻按各店自己的样本时间，不要求相同。
        self.assertEqual(first_result[3:5], second_result[3:5])
        # 同一数字主键在两家店各存一份：同一个 pk 在两家店分别读到本店自己的订单号。
        self.assertEqual(first_result[0], second_result[0])
        with store_context(first):
            first_no = Order.objects.get(pk=first_result[0]).order_no
            self.assertEqual(Transaction.objects.filter(tx_type='INCOME').count(), 1)
            self.assertEqual(Order.objects.count(), 1)
        with store_context(second):
            second_no = Order.objects.get(pk=second_result[0]).order_no
            self.assertEqual(Transaction.objects.filter(tx_type='INCOME').count(), 1)
            self.assertEqual(Order.objects.count(), 1)
        self.assertNotEqual(first_no, second_no)
