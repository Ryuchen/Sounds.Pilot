import os
from dataclasses import asdict, replace
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.db import connections, transaction
from django.test.utils import CaptureQueriesContext
from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from orders.models import Order
from orders.settlement import SettlementError
from orders.tests import test_platform_service_fee as scenario
from orders.tests.test_payment_calculation import BASE
from orders.tests.test_order_reconciliation import read
from stores.context import store_context

RULE = replace(BASE, referral_bps=1000)


@skipUnless(os.environ.get('DJANGO_SETTINGS_MODULE') == 'config.test_settings', '仅授权内存 SQLite 试切')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=["*"],
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDER_PAYMENT_POLICIES={'shenglang': asdict(RULE)},
                   ORDER_PAYMENT_WRITERS={'shenglang': RULE.version})
class WalletSplitTests(APITransactionTestCase):
    fixture = scenario.PlatformServiceFeeTests
    login = fixture.login
    ok = fixture.ok
    prepare = fixture.prepare
    settle = fixture.settle
    setUp = fixture.setUp
    authorize_store = fixture.authorize_store

    def approve(self, order, amount, key, *, insufficient=False, refund_amount=None):
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.aftersale_income_adjustment import submit
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit', 'aftersale:income_adjustment']
        role.save(update_fields=['permissions'])
        if not hasattr(self, 'finance'):
            _, self.finance, _ = MaturedSettlementRealTest._aftersale_finance_client(self)
        with store_context(self.store):
            row = submit(order.aftersales.get(), actor=self.accounts[self.staff.pk],
                         provider_id=order.provider_account_id,
                         income_id=order.transactions.get(tx_type='INCOME', amount=order.provider_income).pk,
                         amount=amount, reference='offline-' + key, reason='核对原服务', key='apply-' + key,
                         refund_request_id=key, refund_amount_hundredths=refund_amount)
        path = f'/api/admin/platform/aftersale-adjustments/{self.store.slug}/{row.pk}/review'
        body = dict(decision='APPROVE', reason='核对原凭证', client_request_id='review-' + key)
        response = self.finance.post(path, body, format='json')
        if insufficient:
            self.assertEqual(response.data.get('errorCode'), 'AFTERSALE_ADJUSTMENT_APPROVAL_REFUSED', response.data)
            return
        approved = self.ok(response)
        self.assertEqual(self.ok(self.finance.post(path, body, format='json')), approved)
        self.assertEqual(approved['status'], 'APPROVED')
        row.refresh_from_db()
        self.assertEqual(row.adjustment.amount, -amount // 10)
        if row.shop_reversal_id:
            with transaction.atomic():
                type(row.shop_reversal).objects.filter(pk=row.shop_reversal_id).update(amount=-1)
                self.assertEqual(self.finance.post(path, body, format='json').status_code, 409)
                transaction.set_rollback(True)
        return row

    def prepare_late_legacy_refund(self):
        pk, _ = self.prepare()
        self.settle(pk)
        return self.fixture.prepare_late_legacy_refund(self)

    def test_published_rate_overrides_account_default_only_on_new_payment(self):
        from uuid import uuid4
        from rest_framework.exceptions import PermissionDenied
        from orders.payment_rules import publish
        self.authorize_store()
        actor = self.accounts[self.staff.pk]
        data = dict(request_id=str(uuid4()), expected_revision=0, refund_compensation_bps=1000,
                    referral_bps=500, fee_phase='BEFORE', referral_rounding='FLOOR')
        with store_context(self.store):
            with self.assertRaises(PermissionDenied):
                publish(actor, data)
            role = self.staff.admin_membership.roles.get()
            role.permissions = [*role.permissions, 'order:payment_rules']
            role.save(update_fields=['permissions'])
            with transaction.atomic():
                type(actor).objects.filter(pk=actor.pk).update(license_membership_active=False)
                with self.assertRaises(PermissionDenied):
                    publish(actor, data)
                transaction.set_rollback(True)
            revision = publish(actor, data)
        buyer = self.accounts[self.boss.pk]
        buyer.inviter = self.accounts[self.provider.pk]
        buyer.inviter_commission_rate = 10
        buyer.save(update_fields=['inviter', 'inviter_commission_rate'])
        pk, _ = self.prepare()
        order = Order.objects.get(pk=pk)
        self.assertEqual((order.amount, order.provider_income, order.inviter_commission, order.shop_income),
                         (10000, 8000, 95, 1905))
        with store_context(self.store):
            publish(actor, dict(data, request_id=str(uuid4()), expected_revision=revision.pk, referral_bps=0))
        self.settle(pk)
        order.refresh_from_db()
        self.assertEqual(order.inviter_commission, 95)

    def test_discount_and_same_provider_referral(self):
        self.authorize_store()
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = scenario.make_boss_type(discount_rate=90)
        buyer.inviter = self.accounts[self.provider.pk]
        buyer.inviter_commission_rate = 10
        buyer.save(update_fields=['boss_type', 'inviter', 'inviter_commission_rate'])
        pk, _ = self.prepare()
        order = Order.objects.get(pk=pk)
        self.assertTrue(order.wallet_split_snapshot)
        self.assertEqual((order.amount, order.provider_income, order.inviter_commission, order.shop_income),
                         (9000, 8000, 90, 910))
        with transaction.atomic():
            Order.objects.filter(pk=pk).update(wallet_split_snapshot='invalid')
            with self.assertRaises(SettlementError):
                self.settle(pk)
            self.assertEqual(order.transactions.count(), 1)
            transaction.set_rollback(True)
        with override_settings(ORDER_PAYMENT_POLICIES={}, ORDER_PAYMENT_WRITERS={}):
            self.settle(pk)
        order.refresh_from_db()
        with patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1)):
            with store_context(self.store):
                scenario.process_order(pk)
            self.assertEqual(list(order.transactions.order_by('pk').values_list('amount', flat=True)),
                             [-9000, 8000, 90, 910])
            self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 1000)
            report = read(self.store, order_id=pk)
            self.assertEqual(report['frozen']['differences'], [])
            self.assertEqual(report['checkout_split']['referral'], dict(previous=1700, current=900, delta=-800))

        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:refund']
        role.save(update_fields=['permissions'])
        self.login(self.boss)
        self.ok(self.client.post(f'/api/orders/orders/{pk}/aftersale/', {
            'reason': '原服务部分退款', 'client_request_id': 'same-account-case',
        }, format='json'))
        self.login(self.staff)
        base = f'/api/admin/orders/{pk}/'
        amount = {'refund_amount': 40000, 'coin_units_per_coin': 100}
        at = order.settled_at + timedelta(minutes=2)
        with (patch('django.utils.timezone.now', return_value=at),
              patch.object(scenario.OrderRefund._meta.get_field('created_at'), '_get_default', return_value=at)):
            self.assertNotEqual(self.client.get(base + 'refund-preview/', amount).data['code'], 0)
            self.approve(order, 40000, 'same-account-refund')
            preview = self.ok(self.client.get(base + 'refund-preview/', amount))
            self.assertEqual(preview['referral_store_funding'], 0)
            request = dict(**amount, reason='按原服务退款', client_request_id='same-account-refund',
                           plan_token=preview['plan_token'])
            self.ok(self.client.post(base + 'refund/', request, format='json'))
            self.ok(self.client.post(base + 'refund/', request, format='json'))
        self.assertFalse(order.transactions.get(amount=90).reversals.exists())
        self.assertFalse(order.transactions.get(amount=8000).reversals.exists())
        self.assertEqual(order.transactions.get(amount=8000).wallet.balance, 4090)
        self.assertEqual(read(self.store, order_id=pk)['frozen']['differences'], [])

    def test_partial_then_full(self):
        self.authorize_store()
        order, fee, at = self.prepare_late_legacy_refund()
        self.login(self.staff)
        base = f'/api/admin/orders/{order.pk}/'
        for offset, value in enumerate((40000, 50900)):
            moment = at + timedelta(minutes=offset)
            with (patch('django.utils.timezone.now', return_value=moment),
                  patch.object(scenario.OrderRefund._meta.get_field('created_at'), '_get_default', return_value=moment)):
                key = f'approved-refund-{offset}'
                approval = self.approve(order, value, key)
                balance = approval.adjustment.wallet.balance
                pending = read(self.store, order_id=order.pk)
                self.assertIn(f'adjustment.{approval.pk}.refund_pending', pending['ledger']['unknown'])
                closed = self.client.post(f'/api/admin/aftersales/{approval.case_id}/resolve/',
                                          {'resolution': '尚有未核销追缴'}, format='json')
                self.assertEqual(closed.status_code, 400, closed.data)
                amount = dict(refund_amount=value, coin_units_per_coin=100)
                preview = self.ok(self.client.get(base + 'refund-preview/', amount))
                payload = dict(**amount, reason='核对原服务', client_request_id=key, plan_token=preview['plan_token'])
                wrong = {**payload, 'client_request_id': 'wrong'}
                self.assertNotEqual(self.client.post(base + 'refund/', wrong, format='json').data['code'], 0)
                stale = self.client.post(base + 'refund/', {**payload, 'plan_token': 'expired'}, format='json')
                self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'REFUND_PLAN_CHANGED'), stale.data)
                self.assertFalse(order.refund_records.filter(client_request_id=key).exists())
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
                conflict = self.client.post(base + 'refund/', {**payload, 'reason': '变更原因'}, format='json')
                self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                                 (409, 'REFUND_REQUEST_CONFLICT'), conflict.data)
                approval.adjustment.wallet.refresh_from_db()
                self.assertEqual(approval.adjustment.wallet.balance, balance)
                refund = order.refund_records.get(client_request_id=key)
                self.assertEqual((refund.approved_recovery_id, refund.recovered_amount), (approval.pk, value // 10))
                with transaction.atomic():
                    type(approval).objects.filter(pk=approval.pk).update(offline_reference='changed')
                    self.assertNotEqual(self.client.post(base + 'refund/', payload, format='json').data['code'], 0)
                    transaction.set_rollback(True)
        self.assertEqual(list(fee.reversals.order_by('pk').values_list('reversed_fee_coin_hundredths', flat=True)),
                         [400, 610])
        result = read(self.store, order_id=order.pk)
        self.assertEqual(result['ledger']['differences'], [])
        self.assertEqual(result['frozen']['differences'], [])
        self.assertEqual(result['frozen']['uncollected'], 0)
        self.assertEqual(result['checkout_split']['provider'], dict(previous=72720, current=80800, delta=8080))

    def test_shortfall_does_not_charge_store(self):
        self.authorize_store()
        order, _, at = self.fixture.prepare_late_legacy_refund(self)
        self.login(self.staff)
        base = f'/api/admin/orders/{order.pk}/'
        with patch('django.utils.timezone.now', return_value=at):
            self.approve(order, 90900, 'short', insufficient=True)
            self.assertNotEqual(self.client.get(base + 'refund-preview/').data['code'], 0)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(order.transactions.filter(tx_type='REFUND').exists())

    def test_changed_cycle_blocks_refund_after_review(self):
        self.authorize_store()
        order, _, at = self.fixture.prepare_late_legacy_refund(self)
        self.login(self.staff)
        base = f'/api/admin/orders/{order.pk}/'
        with patch('django.utils.timezone.now', return_value=at):
            self.approve(order, 40000, 'cycle')
            amount = dict(refund_amount=40000, coin_units_per_coin=100)
            preview = self.ok(self.client.get(base + 'refund-preview/', amount))
            self.assertTrue(preview['eligible'])
            order.providers.update(provider_business_cycle=self.accounts[self.provider.pk].business_cycle + 1)
            payload = dict(**amount, reason='原周期已变', client_request_id='cycle', plan_token=preview['plan_token'])
            self.assertNotEqual(self.client.post(base + 'refund/', payload, format='json').data['code'], 0)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(order.transactions.filter(tx_type='REFUND').exists())

    @override_settings(ORDER_PAYMENT_POLICIES={'shenglang': asdict(replace(RULE, refund_compensation_bps=1000))})
    def test_linear_compensation_with_two_approved_refunds(self):
        from orders.aftersale_income_adjustment import AdjustmentConflict
        self.authorize_store()
        order, _, at = self.prepare_late_legacy_refund()
        self.login(self.staff)
        base = f'/api/admin/orders/{order.pk}/'
        with override_settings(ORDER_PAYMENT_POLICIES={}, ORDER_PAYMENT_WRITERS={}):
            for offset, (coins, due) in enumerate(((36000, 34000), (54900, 51850))):
                moment = at + timedelta(minutes=offset)
                with (patch('django.utils.timezone.now', return_value=moment),
                      patch.object(scenario.OrderRefund._meta.get_field('created_at'), '_get_default', return_value=moment)):
                    key = f'linear-{offset}'
                    with self.assertRaises(AdjustmentConflict):
                        self.approve(order, coins, key, refund_amount=coins)
                    approval = self.approve(order, due, key, refund_amount=coins)
                    pending = read(self.store, order_id=order.pk)
                    self.assertEqual(pending['ledger']['differences'], [])
                    self.assertIn(f'adjustment.{approval.pk}.refund_pending', pending['ledger']['unknown'])
                    amount = dict(refund_amount=coins, coin_units_per_coin=100)
                    preview = self.ok(self.client.get(base + 'refund-preview/', amount))
                    payload = dict(**amount, reason='按原赔偿比例', client_request_id=key, plan_token=preview['plan_token'])
                    self.ok(self.client.post(base + 'refund/', payload, format='json'))
                    self.ok(self.client.post(base + 'refund/', payload, format='json'))
                    record = order.refund_records.get(approved_recovery=approval)
                    self.assertEqual(record.recovery_lines.get().amount, (due - coins) // 10)
        with CaptureQueriesContext(connections[self.store.database_alias]) as queries:
            result = read(self.store, order_id=order.pk)
        # 前后两轮独立取证，各轮原付款、退单和冲正分别只查一次。
        for table in ('engagement_orderpointallocation', 'engagement_defaultpaymentsource',
                      'orders_aftersaleincomeadjustment', 'orders_orderprovider', 'orders_orderrefund',
                      'orders_refundrecoveryline'):
            self.assertEqual(sum(f' FROM "{table}"' in row['sql'].replace('`', '"') for row in queries), 2, table)
        self.assertFalse(any(' FROM "orders_orderpointsrefund"' in row['sql'].replace('`', '"') for row in queries))
        wallet_reads = [row['sql'] for row in queries if ' FROM "wallet_transaction"' in row['sql'].replace('`', '"')]
        # 普通明细的 SELECT 列也含 reversal_of_id，冲正取证查询以 first_reversal 子查询别名标明。
        reversal_reads = [sql for sql in wallet_reads if 'first_reversal' in sql]
        self.assertEqual(len(reversal_reads), 2)
        for sql in reversal_reads:
            # UNION ALL 两侧各带一个按时间升序、只取首笔冲正的关联子查询。
            self.assertEqual(sql.count('first_reversal'), 2)
            self.assertEqual(sql.count('UNION ALL'), 1)
            self.assertEqual(sql.count('LIMIT 1'), 2)
            self.assertIn('reversal_of_id', sql)
            self.assertRegex(sql, r'reversal_of_id.*created_at.*ASC.*LIMIT 1.*reversal_of_id.*created_at.*ASC.*LIMIT 1')
        self.assertEqual(result['ledger']['differences'], [])
        self.assertEqual(result['frozen']['differences'], [])
        self.assertEqual(result['frozen']['candidate']['liability'], {str(order.provider_account_id): 85850})
        self.assertEqual(result['fees'][0]['retained'], 0)
        self.assertEqual(len(result['fees'][0]['reversals']), 2)

    @override_settings(ORDER_PAYMENT_POLICIES={'shenglang': asdict(replace(RULE, refund_compensation_bps=1000))})
    def test_unrepresentable_amount_and_unavailable_shop_block_before_collection(self):
        from orders.aftersale_income_adjustment import AdjustmentConflict
        self.authorize_store()
        order, _, at = self.fixture.prepare_late_legacy_refund(self)
        shop = order.transactions.get(tx_type='SHOP_INCOME').wallet
        provider = order.transactions.get(tx_type='INCOME').wallet
        before = (shop.balance, provider.balance)
        with patch('django.utils.timezone.now', return_value=at):
            with self.assertRaises(AdjustmentConflict):
                self.approve(order, 37778, 'fractional', refund_amount=40000)
            self.assertFalse(order.aftersales.get().income_adjustments.exists())
            with transaction.atomic():
                shop.is_active = False
                shop.save(update_fields=['is_active'])
                self.approve(order, 34000, 'paused', insufficient=True, refund_amount=36000)
                shop.refresh_from_db()
                provider.refresh_from_db()
                self.assertEqual((shop.balance, provider.balance), before)
                self.assertFalse(order.transactions.filter(reversal_of__isnull=False).exists())
                transaction.set_rollback(True)

    @override_settings(ORDER_PAYMENT_POLICIES={'shenglang': asdict(replace(RULE, refund_compensation_bps=0))})
    def test_explicit_zero_only_recovers_service_credit(self):
        self.authorize_store()
        order, _, at = self.fixture.prepare_late_legacy_refund(self)
        self.login(self.staff)
        base = f'/api/admin/orders/{order.pk}/'
        with (patch('django.utils.timezone.now', return_value=at),
              patch.object(scenario.OrderRefund._meta.get_field('created_at'), '_get_default', return_value=at)):
            approval = self.approve(order, 80800, 'no-extra', refund_amount=90900)
            self.assertEqual(approval.shop_reversal.amount, -1010)
            amount = dict(refund_amount=90900, coin_units_per_coin=100)
            preview = self.ok(self.client.get(base + 'refund-preview/', amount))
            payload = dict(**amount, reason='退回原收益', client_request_id='no-extra', plan_token=preview['plan_token'])
            self.ok(self.client.post(base + 'refund/', payload, format='json'))
        result = read(self.store, order_id=order.pk)
        self.assertEqual(result['ledger']['differences'], [])
        self.assertEqual(result['frozen']['differences'], [])
        self.assertEqual(result['frozen']['candidate']['store_profit'], 0)
