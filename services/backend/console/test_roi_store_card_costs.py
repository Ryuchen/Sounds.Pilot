from datetime import datetime, time, timedelta
from unittest import skipUnless

from django.conf import settings
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import fingerprint
from console.payroll_models import OperatingCost, PayrollRun
from engagement.confirmation import aftersale_deadline, process_order
from orders.models import NegotiationExecution, Order
from orders.tests import test_store_card_order_payment as card_fixture
from orders.tests.test_release_flow import settlement_time
from stores.context import store_context
from stores.db import transaction
from stores.license_features import change_feature
from wallet.test_store_card_issuance import store_card_test_settings


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires independent control and store databases')
@store_card_test_settings
@override_settings(KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, BROADCAST_ENABLED=False,
                   PROVIDER_WECHAT_GATE_ENABLED=False, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False,
                   NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                   PAYROLL_REFUND_ACCOUNTING_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True)
class StoreCardOperatingCostTest(TransactionTestCase):
    databases = card_fixture.StoreCardOrderPaymentTest.databases

    def setUp(self):
        self.card = card_fixture.StoreCardOrderPaymentTest(methodName='test_completed_service_first_negotiated_partial_return')
        self.addCleanup(self.card.doCleanups)
        self.card.setUp()
        change_feature(self.card.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        change_feature(self.card.token, tier='BASIC', feature='OPERATING_COST_ROI', mode='FULL')
        self.finance = self.card.staff_http(['roi:view'])

    def test_only_posted_original_provider_credit_is_a_cost(self):
        order = self.card.card_paid_order()
        self.card.complete_and_approve(order)
        with store_context(self.card.store):
            order.refresh_from_db()
            paid_day = timezone.localdate(order.store_card_payment.created_at)
            due = max(aftersale_deadline(order), order.consumption_ready_at)
            self.assertFalse(order.transactions.exists())
            pending = self.report(paid_day, timezone.localdate(due))
            self.assertEqual(pending['paid_consumption_fen'], 1000)
            self.assertIsNone(pending['provider_cost_fen'])
            self.assertIn(order.pk, pending['unknown_cost_order_ids'])

            with settlement_time(due):
                process_order(order.pk)
            provider = order.transactions.get(tx_type='INCOME')
            self.assertEqual((provider.amount, provider.coin_units_per_coin), (800, 10))
            posted = self.report(paid_day, timezone.localdate(provider.created_at))
            self.assertEqual(posted['provider_cost_fen'], 800)
            self.assertEqual(posted['known_provider_cost_fen'], 800)
            self.assertIsNone(posted['salary_cost_fen'])
            self.assertIsNone(posted['profit_fen'])

    def test_signed_discount_keeps_the_original_provider_credit_as_cost(self):
        self.card.assert_discounted_card_settlement()
        with store_context(self.card.store):
            order = Order.objects.get()
            provider = order.transactions.get(tx_type='INCOME')
            self.assertEqual((provider.amount, provider.coin_units_per_coin), (880, 10))
            report = self.report(timezone.localdate(order.store_card_payment.created_at),
                                 timezone.localdate(provider.created_at))
            self.assertEqual((report['paid_consumption_fen'], report['provider_cost_fen']), (1050, 880))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_returned_principal_reduces_the_fee_once_in_profit(self):
        pk, _, _, _ = self.card.assert_card_partial_return()
        with store_context(self.card.store):
            order = Order.objects.get(pk=pk)
            first = timezone.localdate(order.store_card_payment.created_at)
            last = timezone.localdate(order.settled_at)
            self.seed_confirmed_costs(first, last)
            restricted = self.report(first, last)
            self.assertNotIn('platform_service_fee', restricted)
            self.assertIsNone(restricted['profit_fen'])
            self.finance = self.card.staff_http(['roi:view', 'order:view', 'order:platform_fee_view'])
            report = self.report(first, last)
            self.assertEqual(report['platform_service_fee']['cost_fen'], 8)
            self.assertEqual((report['total_cost_fen'], report['profit_fen']), (1558, -758))

    def test_income_before_the_original_freeze_deadline_is_unverified(self):
        order_id, _, _, _ = self.card.assert_card_partial_return()
        with store_context(self.card.store):
            order = Order.objects.get(pk=order_id)
            report = order.provider_reports.get()
            provider = order.transactions.get(tx_type='INCOME')
            mature_at = report.submitted_at + timedelta(hours=order.service_freeze_hours)
            premature = mature_at - timedelta(seconds=1)
            self.assertLess(report.audited_at, premature)
            self.assertLess(order.refunded_at, premature)
            self.assertGreaterEqual(provider.created_at, mature_at)
            first = timezone.localdate(order.store_card_payment.created_at)
            last = timezone.localdate(provider.created_at)
            self.assertEqual(self.report(first, last)['provider_cost_fen'], 600)
            order.transactions.filter(pk=provider.pk).update(created_at=premature)
            disputed = self.report(first, last)
            self.assertEqual((disputed['paid_consumption_fen'], disputed['refunded_consumption_fen'],
                              disputed['net_consumption_fen']), (1000, 200, 800))
            self.assertIsNone(disputed['provider_cost_fen'])
            self.assertIsNone(disputed['profit_fen'])
            self.assertEqual(disputed['unknown_cost_order_ids'], [order_id])

    def test_changed_confirmed_payroll_snapshot_cannot_report_zero_cost(self):
        day = timezone.localdate()
        with store_context(self.card.store):
            self.seed_confirmed_costs(day, day)
            original = self.report(day, day)
            self.assertEqual((original['salary_cost_fen'], original['profit_fen']), (50, -950))
            run = PayrollRun.objects.get(month=day.replace(day=1))
            PayrollRun.objects.filter(pk=run.pk).update(snapshot={
                **run.snapshot, 'daily_costs': [{'day': day.isoformat(), 'amount_fen': 0}],
            })
            disputed = self.report(day, day)
            self.assertIsNone(disputed['salary_cost_fen'])
            self.assertIsNone(disputed['profit_fen'])
            self.assertFalse(disputed['complete'])

    def test_agreed_return_and_posted_net_cost_reconcile_profit(self):
        pk, _, _, _ = self.card.assert_card_partial_return()
        with store_context(self.card.store):
            order = Order.objects.get(pk=pk)
            execution = NegotiationExecution.objects.get(refund__order=order)
            share = execution.shares.get()
            provider = share.income_transaction
            self.assertEqual((provider.amount, provider.coin_units_per_coin), (600, 10))
            self.assertEqual(execution.shop_transaction.amount, 200)
            first = timezone.localdate(order.store_card_payment.created_at)
            last = timezone.localdate(provider.created_at)
            self.assertEqual(self.report(first, last)['provider_cost_fen'], 600)
            self.seed_confirmed_costs(first, last)
            report = self.report(first, last)
            self.assertEqual((report['paid_consumption_fen'], report['refunded_consumption_fen'],
                              report['net_consumption_fen'], report['provider_cost_fen']), (1000, 200, 800, 600))
            self.assertEqual((report['total_cost_fen'], report['profit_fen']), (1550, -750))
            self.assertEqual(report['unknown_cost_order_ids'], [])
            print(f'{order.order_no} net={report["net_consumption_fen"]} '
                  f'provider={report["provider_cost_fen"]} total={report["total_cost_fen"]} '
                  f'profit={report["profit_fen"]} fen')
            with self.settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True):
                guarded = self.report(first, last)
                self.assertEqual(guarded['provider_cost_fen'], 600)
                self.assertIsNone(guarded['profit_fen'])

            with transaction.atomic():
                # Break the posted credit while leaving its arithmetic balanced.
                order.transactions.filter(pk=provider.pk).update(amount=599, balance_after=provider.balance_before + 599)
                damaged = self.report(first, last)
                self.assertEqual(damaged['net_consumption_fen'], 800)
                self.assertIsNone(damaged['provider_cost_fen'])
                self.assertIsNone(damaged['profit_fen'])
                self.assertEqual(damaged['unknown_cost_order_ids'], [pk])
                transaction.set_rollback(True)

            later = (last.replace(day=28) + timedelta(days=4)).replace(day=1)
            deposited_at = timezone.make_aware(datetime.combine(later, time(hour=10)))
            with transaction.atomic():
                Order.objects.filter(pk=pk).update(settled_at=deposited_at)
                order.providers.update(settled_at=deposited_at)
                order.transactions.update(created_at=deposited_at)
                execution.shares.update(settled_at=deposited_at)
                NegotiationExecution.objects.filter(pk=execution.pk).update(finalized_at=deposited_at)
                early = self.report(first, last)
                arrival = self.report(later, later)
                self.assertEqual((early['net_consumption_fen'], early['provider_cost_fen']), (800, 0))
                self.assertEqual((arrival['net_consumption_fen'], arrival['provider_cost_fen']), (0, 600))
                transaction.set_rollback(True)

    def report(self, first, last):
        response = self.finance.get('/api/admin/operating-roi/', {'start_date': first, 'end_date': last})
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        return response.data['data']['operating']

    def seed_confirmed_costs(self, first, last):
        staff = self.card.sale.clerk
        category, _ = BusinessDictionaryItem.objects.get_or_create(
            type='COST_CATEGORY', code='AD_SPEND', defaults={'name': '投流'})
        recent = first
        while recent <= last:
            OperatingCost.objects.create(day=recent, category=category, created_by=staff,
                                         amount_fen=900 if recent == first else 0)
            recent += timedelta(days=1)
        for month in {first.replace(day=1), last.replace(day=1)}:
            days = [{'day': first.isoformat(), 'amount_fen': 50}] if month == first.replace(day=1) else []
            total = sum(day['amount_fen'] for day in days)
            snapshot = {'month': month.strftime('%Y-%m'), 'can_confirm': True, 'daily_costs': days,
                        'lines': [{'account': staff.pk, 'total_fen': total}], 'totals': {'total_fen': total}}
            snapshot['fingerprint'] = fingerprint(snapshot)
            PayrollRun.objects.create(month=month, fingerprint=snapshot['fingerprint'], confirmed_by=staff,
                                      snapshot=snapshot)
