import json
import os
from dataclasses import asdict
from datetime import timedelta
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient, APITransactionTestCase

from orders.models import Order
from orders.payment_policy import freeze
from orders.reconciliation import reconcile_order
from orders.settlement import SettlementError
from orders.tests import test_platform_service_fee as scenario
from orders.tests import test_store_card_order_payment as cards
from orders.tests.test_payment_calculation import BASE
from stores.context import store_context
from stores.models import Store
from wallet.models import IdempotencyKey


def read(store, **target):
    out = StringIO()
    call_command('reconcile_order', store=store.slug, stdout=out, **target)
    return json.loads(out.getvalue())


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, PLATFORM_IDENTITY_ENABLED=True,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
class ReconciliationTests(APITransactionTestCase):
    fixtures_class = scenario.PlatformServiceFeeTests
    login = fixtures_class.login
    ok = fixtures_class.ok
    prepare = fixtures_class.prepare
    settle = fixtures_class.settle
    authorize_store = fixtures_class.authorize_store
    setUp = fixtures_class.setUp
    exercise_precise_activity_and_coupon = fixtures_class.exercise_precise_activity_and_coupon
    prepare_late_legacy_refund = fixtures_class.prepare_late_legacy_refund
    exercise_late_legacy_refund = fixtures_class.exercise_late_legacy_refund

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True)
    @skipUnless(os.environ.get('DJANGO_SETTINGS_MODULE') == 'config.test_settings', '仅授权内存 SQLite 试切')
    @override_settings(ORDER_PAYMENT_POLICIES={'shenglang': asdict(BASE)},
                       ORDER_PAYMENT_WRITERS={'shenglang': BASE.version})
    def test_isolated_writer(self):
        original = self.settle

        def verify_rollout(pk, **kwargs):
            plan = Order.objects.get(pk=pk).precise_settlement
            self.assertTrue(plan.calculation_snapshot)
            with store_context(self.store), transaction.atomic(), override_settings(SETTINGS_MODULE='config.settings'):
                with self.assertRaises(SettlementError):
                    freeze(plan.order, plan.payment)
            with transaction.atomic():
                type(plan).objects.filter(pk=plan.pk).update(calculation_snapshot='corrupt')
                with self.assertRaises(SettlementError):
                    original(pk, **kwargs)
                transaction.set_rollback(True)
            with transaction.atomic(), override_settings(ORDER_PAYMENT_WRITERS={}):
                original(pk, **kwargs)
                plan.refresh_from_db()
                self.assertFalse(plan.calculation_applied)
                self.assertEqual(plan.order.transactions.count(), 3)
                transaction.set_rollback(True)
            with override_settings(ORDER_PAYMENT_POLICIES={'shenglang': {'version': 'later'}}):
                with transaction.atomic():
                    original(pk, **kwargs)
                    plan.refresh_from_db()
                    self.assertTrue(plan.calculation_applied)
                    transaction.set_rollback(True)
                plan.refresh_from_db()
                self.assertFalse(plan.calculation_applied)
                self.assertFalse(plan.order.platform_service_fees.exists())
                self.assertEqual(list(plan.order.transactions.values_list('tx_type', flat=True)), ['PAY'])
                original(pk, **kwargs)

        self.settle = verify_rollout
        self.exercise_precise_activity_and_coupon(selected=True)
        order = Order.objects.get()
        with patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1)):
            with store_context(self.store):
                scenario.process_order(order.pk)
            evidence = read(self.store, order_id=order.pk)
            self.assertEqual(len(evidence['postings']), 3)
            self.assertEqual(len(evidence['fees']), 1)
        self.assertTrue(evidence['calculation_applied'])
        self.assertEqual(evidence['frozen']['status'], 'MATCH', evidence['frozen'])
        self.assertEqual(evidence['frozen']['candidate']['version'], BASE.version)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_precise(self):
        self.exercise_precise_activity_and_coupon(selected=True)
        order = Order.objects.get()
        with (patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1)),
              CaptureQueriesContext(connections[self.store.database_alias]) as queries):
            result = read(self.store, order_id=order.pk)
            self.assertEqual(result, read(self.store, account_id=order.customer_account_id,
                                          request_id='precise-activity-coupon'))
        for query in queries:
            # MySQL 会把复合语句包进括号，如 (SELECT ...) UNION ...，先剥掉前导括号再比对语句类型。
            first = query['sql'].lstrip()
            while first.startswith('('):
                first = first[1:].lstrip()
            self.assertIn(first.split()[0], ('BEGIN', 'COMMIT', 'SAVEPOINT', 'SELECT', 'RELEASE'))
        self.assertEqual(result['ledger']['status'], 'MATCH', result['ledger'])
        self.assertEqual(result['rules']['status'], 'MATCH', result['rules'])
        self.assertEqual([d['delta'] for d in result['summary']['differences']], [-275, 275])
        self.assertEqual(result['settlement']['people'][0]['actual'], 5115)
        self.assertEqual(result['sources'][0]['amount'], 5200)
        self.assertEqual(result['fees'][0]['retained'], 55)
        with patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1)):
            draft = asdict(BASE) | {'referral_bps': 1000}
            compared = read(self.store, order_id=order.pk, compare_policy=json.dumps(draft))['draft']
            self.assertEqual(compared['candidate']['referral'], 0)
        self.assertEqual(compared['status'], 'MATCH', compared)
        self.assertEqual(compared['candidate']['store_profit'], 30)
        self.assertTrue(result['history'])
        order.funding_allocations.update(kind='GIFT')
        damaged = read(self.store, order_id=order.pk)
        self.assertIn('payment.source_evidence', [d['key'] for d in damaged['ledger']['differences']])
        with self.assertRaises(CommandError):
            read(self.store, account_id=order.provider_account_id, request_id='precise-activity-coupon')

    def test_partial(self):
        fee, _, _ = self.exercise_late_legacy_refund(partial_only=True)
        after = fee.reversals.latest('refunded_at').refunded_at + timedelta(minutes=1)
        with patch('django.utils.timezone.now', return_value=after):
            result = read(self.store, order_id=fee.order_id)
        self.assertEqual(result['returned'], 40000)
        self.assertEqual(result['fees'][0]['retained'], 610)
        self.assertEqual(result['ledger']['differences'], [])
        self.assertEqual(result['rules']['differences'][0]['delta'], -8000)

        from console.payroll_refund_performance import verify_refund_wallet_event
        from rest_framework.exceptions import ValidationError
        from wallet.models import Transaction

        with store_context(self.store):
            refund = fee.order.refund_records.get()
            self.assertEqual(verify_refund_wallet_event(refund).pk, refund.customer_transaction_id)
            from orders.models import OrderFundEntry
            from orders.order_funds import OrderFunds
            entry = OrderFundEntry.objects.get(wallet_tx_id=refund.customer_transaction_id)
            self.assertEqual((entry.kind, entry.event_id, entry.amount), ('tx/REFUND', refund.customer_transaction_id, 4000))
            with transaction.atomic():
                entry.delete()
                with self.assertRaisesMessage(SettlementError, '分类账与退款流水不一致'):
                    _ = OrderFunds(fee.order).transactions
                self.assertTrue(read(self.store, order_id=fee.order_id)['ledger']['differences'])
                transaction.set_rollback(True)
            for tx_id in (fee.payment_id, refund.customer_transaction_id):
                with self.subTest(tx_id=tx_id), transaction.atomic():
                    self.assertEqual(Transaction.objects.filter(pk=tx_id, coin_units_per_coin=10).update(
                        coin_units_per_coin=100), 1)
                    with self.assertRaises(ValidationError):
                        verify_refund_wallet_event(fee.order.refund_records.get())
                    damaged = read(self.store, order_id=fee.order_id)
                    self.assertIsNone(damaged['fees'][0]['retained'])
                    self.assertTrue(damaged['ledger']['differences'])
                    transaction.set_rollback(True)

    def test_full(self):
        fee, _, _ = self.exercise_late_legacy_refund()
        after = fee.reversals.latest('refunded_at').refunded_at + timedelta(minutes=1)
        receipt = IdempotencyKey.objects.get(scope='order.create', account_id=fee.order.customer_account_id)
        with patch('django.utils.timezone.now', return_value=after):
            result = read(self.store, account_id=receipt.account_id, request_id=receipt.request_id,
                          compare_policy=json.dumps(asdict(BASE)))
        self.assertEqual({d['key']: d['delta'] for d in result['draft']['differences']},
                         {'provider.gross': -8080, 'shop.gross': 8080, 'provider.recovered': -18180})
        self.assertEqual(result['order'], fee.order_id)
        self.assertEqual(result['draft']['uncollected'], 18180)
        self.assertEqual(result['ledger']['differences'], [])
        self.assertIn('service.evidence', result['ledger']['unknown'])
        self.assertEqual(result['paid'], result['returned'])
        self.assertEqual(result['sources'][0]['returned'], 90900)
        self.assertEqual(result['fees'][0]['retained'], 0)
        self.assertEqual([x['delta'] for x in result['rules']['differences']], [-8000, -10180, -8080])
        self.assertEqual(len(result['postings']), 9)
        self.assertEqual(result['net_paid'], 0)
        self.assertEqual(result['settlement']['people'][0]['recorded_base'], 90900)
        # 两轮之间原凭证变化，不能把前一轮的缓存当作复核结果。
        from orders import reconciliation
        original_read = reconciliation._read

        def change_between_reads(*args):
            report = original_read(*args)
            fee.order.default_points_snapshot.sources.update(refunded_amount=0)
            return report

        with store_context(self.store), patch.object(reconciliation, '_read', side_effect=change_between_reads):
            with self.assertRaisesRegex(ValueError, '核对期间凭证发生变化'):
                reconcile_order(self.store.slug, order_id=fee.order_id)
        fee.order.default_points_snapshot.sources.update(refunded_amount=0)
        with patch('django.utils.timezone.now', return_value=after):
            result = read(self.store, order_id=fee.order_id)
        self.assertIn('payment.restored', [d['key'] for d in result['ledger']['differences']])

    @override_settings(ISOLATED_CONTROL_PLANE=True)
    def test_stores(self):
        settled_pks = {}
        for slug, alias, host, price in [('shenglang', 'store_a', 'sl.esports.club', 2560),
                                         ('xinan', 'store_b', 'xa.esports.club', 5120)]:
            self.store, _ = Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE})
            self.client = APIClient(HTTP_HOST=host)
            with store_context(self.store):
                scenario.fixture.ProviderAfterSaleStatusTest.setUp(self)
                self.authorize_store()
                self.service.price = price
                self.service.save(update_fields=['price'])
                # fixture setUp 与更早用例都会向门店库写入订单；在 prepare 前清空，
                # 排除泄漏行干扰。prepare 内部会创建多张订单，绝对 pk==1 不可靠，
                # 改用实际返回的 pk 贯穿后续核对断言。
                Order.objects.all().delete()
                pk, _ = self.prepare(client_request_id='same')
                self.settle(pk)
                self.assertIsInstance(pk, int)
                settled_pks[slug] = pk
                if alias == 'store_a':
                    first = Order.objects.get(pk=pk)
                else:
                    from orders.order_funds import OrderFunds
                    with self.assertRaisesMessage(ValueError, '禁止跨门店'):
                        _ = OrderFunds(first).transactions
                with self.assertRaises(ValueError):
                    reconcile_order('xinan' if slug == 'shenglang' else 'shenglang', order_id=pk)
        for slug, paid in [('shenglang', 25600), ('xinan', 51200)]:
            store = Store.objects.get(slug=slug)
            result = read(store, order_id=settled_pks[slug])
            self.assertEqual(result['paid'], paid)
            self.assertEqual(result['paid'], read(store, account_id=result['postings'][0]['account'],
                                                 request_id='same')['paid'])
            self.assertEqual(result['ledger']['differences'], [])

    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    reset_sequences = True


@cards.store_card_test_settings
@override_settings(ISOLATED_CONTROL_PLANE=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   BROADCAST_ENABLED=False, PROVIDER_WECHAT_GATE_ENABLED=False,
                   DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
class CardReconciliationTests(cards.StoreCardIssuanceFixtures, APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    reset_sequences = True
    payload = cards.StoreCardOrderPaymentTest.payload
    boss_http = cards.StoreCardOrderPaymentTest.boss_http
    pay = cards.StoreCardOrderPaymentTest.pay
    staff_http = cards.StoreCardOrderPaymentTest.staff_http

    def test_return_to_original_card(self):
        self.set_feature_mode('FULL')
        cards.StoreCardOrderPaymentTest.prepare_card_order_owner(self)
        order = cards.StoreCardOrderPaymentTest.card_paid_order(self)
        staff = self.staff_http(['order:view', 'order:refund'])
        path = f'/api/admin/orders/{order.pk}/'
        quote = staff.get(path + 'refund-preview/')
        self.assertEqual(quote.data['code'], 0, quote.data)
        response = staff.post(path + 'refund/', {
            'reason': '隔离验收开工前全退', 'client_request_id': 'return-card',
            'plan_token': quote.data['data']['plan_token'],
        }, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        report = read(self.store, order_id=order.pk, compare_policy=json.dumps(asdict(BASE)))
        self.assertEqual(report['draft']['candidate']['net_paid'], 0)
        self.assertEqual(report['draft']['candidate']['provider_retained'], 0)
        self.assertEqual(report['ledger']['differences'], [])
        self.assertEqual(report['sources'][0]['card'], self.card.pk)
        self.assertIsNotNone(report['refunds'][0]['card_return'])
        self.assertEqual((report['paid'], report['returned'], report['net_paid']), (10000, 10000, 0))
