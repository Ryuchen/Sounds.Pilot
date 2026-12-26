"""A signed percentage-price service waits for an independently verified store receipt."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import copy
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, close_old_connections, connections
from django.db import transaction as control_transaction
from django.db.models import F
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_sessions, mysql_settlement_time, require_disposable_mysql
from console.grab_config import save_grab_window
from coupons.models import Coupon, UserCoupon
from engagement.confirmation import process_order
from engagement.models import ConsumptionConfirmation, PointLedger
from orders.financial_lock import lock_existing_order_money
from orders.models import Evaluation, Order, OrderPointsFundingAction, OrderPointsFundingAllocation, OrderPreciseFundingRelease, OrderRefund
from orders.precise_discount_aftersale import OPENING_KEY
from orders.settlement import SettlementError
from orders.tests.factories import make_console_user, make_promotion, make_provider
from orders.tests import test_platform_service_fee, test_service_funding_api
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformPointsFundingOperation, PlatformRoleGrant, StoreDomain
from stores.platform_auth import issue_tokens
from stores import platform_points_funding, test_platform_pass_refunds, test_platform_pass_repayment
from users.models import PassRefundRepaymentReceipt
from users import receipt_usage_ledger
from wallet.models import ProviderReport, SystemConfig, Transaction, Wallet, WalletBookWriteGate, get_platform_wallet
from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet
from wallet.settlement_clocks import CONFIG_KEY
from wallet import test_wallet_precision_audit


TEAM_NEGOTIATION_SETTINGS = dict(
    GRAB_TEAM_WINDOW_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True,
    NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
    NEGOTIATION_FOLLOWUP_ENABLED=True,
)

TEAM_DEPOSIT_RECOVERY_SETTINGS = dict(
    **TEAM_NEGOTIATION_SETTINGS,
    REFUND_DEPOSIT_DEFICIT_ENABLED=True,
)


@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                   RECEIPT_USAGE_LEDGER_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
                   ORDINARY_SERVICE_FUNDING_ENABLED=True, PRECISE_DISCOUNT_STORE_FUNDING_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True,
                   SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, DISCOUNT_OPTIONS_PREVIEW_ENABLED=True,
                   DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, CELERY_TASK_ALWAYS_EAGER=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_b' in settings.DATABASES
            and connections['store_b'].vendor == 'mysql',
            'Requires isolated control plane and two disposable MySQL stores')
class PreciseDiscountStoreFundingTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    post = test_platform_pass_repayment.PlatformPassRepaymentTests.post
    action = test_platform_pass_repayment.PlatformPassRepaymentTests.action
    authorize_store = test_platform_service_fee.PlatformServiceFeeTests.authorize_store

    def setUp(self):
        for alias in self.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        self.first, self.second = test_wallet_precision_audit.WalletPrecisionAuditTests.make_stores(self)
        for store, host in ((self.first, 'sl.esports.club'), (self.second, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                save_grab_window(30, 0, lambda *args: None)
        finance = PlatformAccount.objects.create(username='precise-funding-finance', phone='13800001111',
                                                 is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug='*')
        self.client = APIClient(HTTP_HOST='admin.esports.club')
        self.token = issue_tokens(finance, 'SMS', finance.phone)[0]
        self.data = {'request_id': str(uuid4()), 'external_reference': 'PRECISE-FUNDING-1',
                     'received_at': timezone.now().isoformat(), 'evidence': '隔离测试到账凭据'}

    def ok(self, response):
        self.assertEqual((response.status_code, response.data.get('code')), (200, 0), response.data)
        return response.data['data']

    def prepare_wallets(self):
        test_service_funding_api.ServiceFundingApiTest.setUp(self)
        provider_wallet = get_wallet(account=self.provider, user=self.provider_user)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=[self.wallet.pk, provider_wallet.pk, shop.pk]).update(
            coin_units_per_coin=100, balance=F('balance') * 10)
        self.boss = APIClient(HTTP_HOST='xa.esports.club',
                              HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
        self.admin = APIClient(HTTP_HOST='admin.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff)[0])
        return provider_wallet, shop

    def prepare_discount(self):
        provider_wallet, shop = self.prepare_wallets()
        self.service.price, self.service.commission_rate = 550, 17
        self.service.commission_override = True
        self.service.save(update_fields=['price', 'commission_rate', 'commission_override'])
        template = Coupon.objects.create(name='隔离满53减1', discount_type='THRESHOLD', threshold=530, amount=10)
        self.coupon = UserCoupon.objects.create(account=self.account, coupon=template)
        self.promo = make_promotion(discount_rate=95)
        return provider_wallet, shop

    def create_discount_order(self, *, provider=None, funding_required=65, gift=400):
        options = self.ok(self.boss.post('/api/orders/discount-options-preview/', {'service_id': self.service.pk},
                                         format='json'))['options']
        choice = next(item for item in options if (item['promotion_id'], item['coupon_id']) == (self.promo.pk, self.coupon.pk))
        payload = test_service_funding_api.ServiceFundingApiTest.payload(self, client_request_id=str(uuid4()),
            discount_selection_token=choice['selection_token'], expected_amount=5200, coin_units_per_coin=100,
            gift_balance_amount=gift, compensation_balance_amount=300)
        if provider:
            payload['provider_id'] = provider.pk
        quote = self.ok(self.boss.post('/api/orders/quote/', payload, format='json'))
        self.assertEqual((quote['balance_sufficient'], quote['store_funding_required']), (True, funding_required))
        return self.ok(self.boss.post('/api/orders/create/', payload, format='json'))['id']

    def complete_and_approve(self, order_url, order_id, player, *, started=False):
        if not started:
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
        self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
        report = ProviderReport.objects.get(order_id=order_id)
        report_url = f'/api/wallet/reports/{report.pk}/'
        self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(player.post(report_url + 'submit/', {}, format='json'))
        self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        report.refresh_from_db()
        return report

    def test_mixed_addon_refund_releases_funded_main_and_uses_original_cash_deposit(self):
        self._exercise_funded_mixed_addon_refund(partial=False)

    def test_mixed_addon_partial_refund_preserves_needed_main_funding(self):
        self._exercise_funded_mixed_addon_refund(partial=True)

    def test_mixed_addon_two_refund_rounds_release_main_funding_once_each(self):
        self._exercise_funded_mixed_addon_refund(partial=True, two_rounds=True)

    def test_funded_discount_order_can_reserve_the_extra_addon_gap(self):
        self._exercise_funded_mixed_addon_refund(partial=False, additional_funding=True, skip_refund=True)

    def test_funded_discount_order_releases_combined_gap_after_partial_addon_refund(self):
        self._exercise_funded_mixed_addon_refund(partial=True, additional_funding=True, two_rounds=True)

    def test_funded_discount_order_releases_combined_gap_after_cash_deposit_tail(self):
        self._exercise_funded_mixed_addon_refund(partial=False, additional_funding=True)

    def test_funded_discount_order_reports_a_refund_fully_covered_by_addon_pending(self):
        self._exercise_funded_mixed_addon_refund(partial=True, additional_funding=True, small_refund=True)

    def test_discount_order_can_buy_a_second_addon_before_the_first_gap_is_funded(self):
        self._exercise_discount_order_with_two_funded_addons(extra_before_second=0)

    def test_discount_order_releases_funding_and_prices_each_addon_after_two_refunds(self):
        self._exercise_discount_order_with_two_funded_addons(extra_before_second=100)

    def test_discount_order_can_buy_a_funded_addon_after_closing_the_original_refund(self):
        self._exercise_discount_order_with_two_funded_addons(extra_before_second=0, repurchase=True)

    def _exercise_discount_order_with_two_funded_addons(self, *, extra_before_second, repurchase=False):
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.platform_service_fee_period import fee_period
        from orders.precise_addon_store_funding import TERMS
        from orders.points_funding_release import receipt_points_used_locked
        from orders.tests.factories import make_service

        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 40}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, _ = self.prepare_discount()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['support:edit', 'wallet:adjust', 'order:settle', 'report:view', 'report:audit']
            role.save(update_fields=['permissions'])
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
            })
            game = GameCategory.objects.create(name='隔离优惠主单两笔补资加购')
            self.service.game_category = game
            self.service.save(update_fields=['game_category'])
            self.provider.escort_profile.service_items.add(self.service)
            addon = make_service(name='隔离混合资金加购', game_category=game, is_addon=True)
            config = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
                enabled=True, condition_mode='NONE', version=1)
            ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=3000)
            order_id = self.create_discount_order()
            order = Order.objects.get(pk=order_id)
            order_url = f'/api/orders/orders/{order_id}/'
            addon_url = order_url + 'addons/'
            player = APIClient(HTTP_HOST='xa.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])

            def allocation(amount):
                return {'request_id': str(uuid4()), 'order_id': order_id, 'amount': amount, 'coin_units_per_coin': 100}

            def allocate(payload):
                result = self.ok(self.client.post(allocation_url, payload, format='json', **auth))
                self.assertEqual(self.ok(self.client.post(allocation_url, payload, format='json', **auth)), result)

            def prepare_purchase():
                for kind, amount in (('PREPAID', 24800), ('GIFT', 5100), ('COMPENSATION', 100)):
                    self.ok(self.admin.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
                        'amount': amount, 'coin_units_per_coin': 100, 'balance_kind': kind,
                        'remark': '隔离两笔原付款资金', 'client_request_id': str(uuid4()),
                    }, format='json'))
                return self.ok(self.boss.post(addon_url + 'intents/', {
                    'addon_id': addon.pk, 'provider_account_id': self.provider.pk, 'unit': 'HOUR', 'quantity': 1,
                    'configuration_version': 1, 'request_id': str(uuid4()), 'expected_amount': 30000,
                    'coin_units_per_coin': 100, 'gift_balance_amount': 5100, 'compensation_balance_amount': 100,
                }, format='json'))

            def buy(intent):
                self.assertTrue(intent['payment_available'], intent)
                path = f'{addon_url}intents/{intent["id"]}/pay/'
                paid = self.ok(self.boss.post(path, {}, format='json'))
                self.assertEqual(self.ok(self.boss.post(path, {}, format='json')), paid)
                return OrderAddonPayment.objects.get(pk=paid['payment_id']), path

            def refund_addon(payment, returned, *, before_resolve=None):
                key = str(uuid4())
                case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '隔离原加购退款',
                    'client_request_id': key, 'affected_provider_account_ids': [self.provider.pk],
                    'affected_segment_ids': [payment.intent.segment_id],
                }, format='json'))
                path = f'/api/admin/orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
                proposal = self.ok(self.admin.post(path, {'case_id': case['id'], 'case_request_id': key,
                    'request_id': str(uuid4()), 'create_only': True, 'amount_raw': returned, 'coin_units_per_coin': 100,
                    'explanation': '按本笔原批次退款',
                }, format='json'))
                decision = f'{addon_url}payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                for party in (self.boss, player):
                    self.ok(party.post(decision, {'accepted': True}, format='json'))
                execute = f'{path}{proposal["id"]}/execute/'
                result = self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt']
                self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], result)
                if before_resolve is not None:
                    before_resolve()
                self.ok(self.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                        {'resolution': '按原批次退回'}, format='json'))
                return execute, result

            allocate(allocation(65))
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            first, _ = buy(prepare_purchase())
            funding_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            if repurchase:
                allocate(allocation(100))
                draft = prepare_purchase()
                payment_path = f'{addon_url}intents/{draft["id"]}/pay/'

                def assert_no_purchase():
                    balance = Wallet.objects.get(pk=self.wallet.pk).balance
                    self.assertNotEqual(self.boss.post(payment_path, {}, format='json').data['code'], 0)
                    self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, balance)
                    self.assertFalse(OrderAddonPayment.objects.filter(intent_id=draft['id']).exists())

                first_path, first_receipt = refund_addon(first, 25000, before_resolve=assert_no_purchase)
                first_refund = first.refund_records.get()
                old_run = first_refund.funding_release_run
                self.assertEqual(first_refund.buyer_transaction.amount, 25000)
                self.assertEqual((old_run.required_amount, old_run.released_amount), (0, 165))
                with transaction.atomic():
                    type(old_run).objects.filter(pk=old_run.pk).update(ordinary_refund_snapshot={'kind': 'unverified'})
                    assert_no_purchase()
                    transaction.set_rollback(True)
                with transaction.atomic():
                    case = first_refund.proposal.case
                    future_close = timezone.now() + timedelta(minutes=1)
                    case.history[-1]['resolved_at'] = future_close.isoformat()
                    type(case).objects.filter(pk=case.pk).update(resolved_at=future_close, history=case.history)
                    assert_no_purchase()
                    transaction.set_rollback(True)
                before_purchase = timezone.now()
                items = self.ok(self.boss.get(addon_url + 'intents/'))['items']
                later, later_path = buy(next(item for item in items if item['id'] == draft['id']))
                self.assertGreater(later.paid_at, first_refund.proposal.case.resolved_at)
                self.assertEqual(later.buyer_transaction.amount, -30000)
                facts = self.ok(self.client.get(funding_url, **auth))
                self.assertEqual((facts['required_units'], facts['allocated_units'], facts['remaining_units']), (65, 0, 65))
                self.assertEqual(self.ok(self.admin.post(first_path, {}, format='json'))['execution_receipt'], first_receipt)
                old_signature = old_run.ordinary_refund_snapshot
                paid_at = order.precise_settlement.payment.created_at
                allocate(allocation(65))
                last_path, last_receipt = refund_addon(later, 10000)
                last_refund = later.refund_records.get()
                self.assertEqual((last_refund.buyer_transaction.amount,
                                  last_refund.funding_release_run.released_amount), (10000, 0))
                with transaction.atomic():
                    self.assertEqual(receipt_points_used_locked(order.service_funding_allocations.first().receipt), 65)
                self.complete_and_approve(order_url, order_id, player, started=True)
                self.assertTrue(process_order(order_id))
                self.assertFalse(process_order(order_id))
                for path, receipt in ((first_path, first_receipt), (last_path, last_receipt)):
                    self.assertEqual(self.ok(self.admin.post(path, {}, format='json'))['execution_receipt'], receipt)
                self.assertEqual(self.ok(self.boss.post(later_path, {}, format='json'))['payment_id'], later.pk)
                old_run.refresh_from_db()
                self.assertEqual(old_run.ordinary_refund_snapshot, old_signature)
                order.refresh_from_db()
                self.assertEqual(Wallet.objects.get(pk=provider_wallet.pk).balance, 19365)
                self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')),
                                 {order.precise_settlement.payment_id: 55, first.buyer_transaction_id: 50,
                                  later.buyer_transaction_id: 200})
                month = timezone.localdate(order.settled_at).replace(day=1)
                fees = fee_period(month)
                self.assertEqual((fees['net_coin_hundredths'], fees['net_coins']), (305, 3))
                end = timezone.now() + timedelta(seconds=1)
                self.assertEqual(period_revenue(paid_at, before_purchase)['net_units'], 1020)
                self.assertEqual(period_revenue(paid_at, end)['net_units'], 3020)
                self.assertEqual(service_payment_cost(order, paid_at, end)['provider'], 19365)
                return
            second_intent = None
            if extra_before_second:
                extra = allocation(extra_before_second)
                create_audit = PlatformAuditEvent.objects.create

                def lose_completion(**fields):
                    if fields['action'] == 'points_funding.allocate_completed':
                        raise DatabaseError('隔离用例补资完成未提交')
                    return create_audit(**fields)

                with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=lose_completion):
                    interrupted = self.client.post(allocation_url, extra, format='json', **auth)
                self.assertEqual(interrupted.data['errorCode'], 'POINTS_FUNDING_UNCERTAIN')
                draft = prepare_purchase()
                self.assertFalse(draft['payment_available'], draft)
                before = Wallet.objects.get(pk=self.wallet.pk).balance
                refused = self.boss.post(f'{addon_url}intents/{draft["id"]}/pay/', {}, format='json')
                self.assertNotEqual(refused.data['code'], 0)
                self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, before)
                self.assertFalse(OrderAddonPayment.objects.filter(intent_id=draft['id']).exists())
                allocate(extra)
                items = self.ok(self.boss.get(addon_url + 'intents/'))['items']
                second_intent = next(item for item in items if item['id'] == draft['id'])
            second, second_path = buy(second_intent or prepare_purchase())
            self.assertEqual((first.buyer_transaction.amount, second.buyer_transaction.amount), (-30000, -30000))
            facts = self.ok(self.client.get(funding_url, **auth))
            self.assertEqual((facts['required_units'], facts['allocated_units'], facts['remaining_units']),
                             (265, 65 + extra_before_second, 200 - extra_before_second))
            with transaction.atomic():
                OrderAddonPayment.objects.filter(pk=first.pk).update(benefit_terms={**first.benefit_terms, TERMS: 'bad'})
                self.assertNotEqual(self.boss.post(second_path, {}, format='json').data['code'], 0)
                transaction.set_rollback(True)
            if not extra_before_second:
                operation_id = order.service_funding_allocations.first().request_key.removeprefix('points:')
                with transaction.atomic(using='default'):
                    late_confirmation = first.paid_at + timedelta(microseconds=1)
                    self.assertLess(late_confirmation, second.paid_at)
                    PlatformPointsFundingOperation.objects.using('default').filter(pk=operation_id).update(
                        completed_at=late_confirmation)
                    self.assertNotEqual(self.boss.post(second_path, {}, format='json').data['code'], 0)
                    transaction.set_rollback(True, using='default')
                return
            paid_at = order.precise_settlement.payment.created_at
            self.assertEqual(period_revenue(paid_at, second.paid_at)['net_units'], 3520)
            self.assertEqual(service_payment_cost(order, paid_at, second.paid_at)['provider'], 29465)
            with transaction.atomic():
                OrderAddonPayment.objects.filter(pk=second.pk).update(benefit_terms={**second.benefit_terms, TERMS: 'bad'})
                self.assertEqual(period_revenue(paid_at, second.paid_at)['net_units'], 3520)
                self.assertEqual(service_payment_cost(order, paid_at, second.paid_at)['provider'], 29465)
                self.assertIn(order_id, period_revenue(paid_at, timezone.now())['invalid_order_ids'])
                transaction.set_rollback(True)
            allocate(allocation(200 - extra_before_second))

            refund_replays = []
            for payment, returned, released in ((first, 30000, 265), (second, 10000, 0)):
                refund_replays.append(refund_addon(payment, returned))
                refund = payment.refund_records.get()
                self.assertEqual((refund.buyer_transaction.amount, refund.funding_release_run.released_amount),
                                 (returned, released))
                self.assertIsNone(refund.provider_transaction_id)
                self.assertFalse(refund.deposit_deficits.exists())
                if payment == first:
                    terms = refund.proposal.precise_pending_plan
                    self.assertEqual(terms['main_pending_deduction'], 4565)
                    self.assertEqual(terms['addon_deductions'],
                                     [[first.pk, first.intent.segment_id, 24900], [second.pk, second.intent.segment_id, 535]])

            with transaction.atomic():
                self.assertEqual(receipt_points_used_locked(order.service_funding_allocations.first().receipt), 0)
            self.complete_and_approve(order_url, order_id, player, started=True)
            self.assertTrue(process_order(order_id))
            self.assertFalse(process_order(order_id))
            for execute, result in refund_replays:
                self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], result)
            order.refresh_from_db()
            self.assertEqual(Wallet.objects.get(pk=provider_wallet.pk).balance, 14365)
            self.assertEqual(order.precise_settlement.finalized_addon_shop_income, 4500)
            self.assertEqual(second.settlements.get().shop_income_transaction.amount, 435)
            self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')),
                             {order.precise_settlement.payment_id: 55, first.buyer_transaction_id: 0,
                              second.buyer_transaction_id: 200})
            month = timezone.localdate(order.settled_at).replace(day=1)
            fees = fee_period(month)
            self.assertEqual((fees['net_coin_hundredths'], fees['net_coins']), (255, 2))
            end = timezone.now() + timedelta(seconds=1)
            self.assertEqual(period_revenue(paid_at, end)['net_units'], 2520)
            self.assertEqual(service_payment_cost(order, paid_at, end)['provider'], 14365)

    def test_mixed_addon_uses_main_cash_margin_before_exact_order_funding(self):
        self._exercise_mixed_addon_order_funding()

    def test_mixed_addon_partial_refund_releases_its_own_excess_funding(self):
        self._exercise_mixed_addon_order_funding(refund='partial')

    def test_mixed_addon_refund_before_allocation_only_accepts_retained_gap(self):
        self._exercise_mixed_addon_order_funding(refund='partial', allocate_before_refund=False)

    def test_mixed_addon_full_refund_preserves_hundredths_in_both_pending_earnings(self):
        self._exercise_mixed_addon_order_funding(refund='full')

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_mixed_addon_full_refund_can_use_wallet_and_verified_cash_deposit(self):
        self._exercise_mixed_addon_order_funding(refund='full', cash_tail=True)

    def test_two_mixed_addons_use_one_funding_gap_and_rebalance_each_refund(self):
        self._exercise_two_mixed_addons(full=False)

    def test_two_mixed_addon_full_refunds_use_only_remaining_main_pending(self):
        self._exercise_two_mixed_addons(full=True)

    def test_mixed_addon_uses_sibling_pending_before_wallet_and_preserves_later_refund(self):
        self._exercise_two_mixed_addons(full=True, cross_pending='pending')

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_mixed_addon_exhausts_sibling_pending_before_using_wallet_and_cash_deposit(self):
        self._exercise_two_mixed_addons(full=True, cross_pending='cash')

    def test_mixed_addon_funding_rejects_early_credit_for_the_payment_that_only_contributed_earnings(self):
        self._exercise_cross_order_funding_reuse()

    def test_recovered_cross_order_funding_settles_once(self):
        self._exercise_cross_order_funding_reuse(settle=True)

    def _exercise_cross_order_funding_reuse(self, *, settle=False):
        from orders.precise_addon_store_funding import group_share
        from orders.tests.factories import make_order, make_service, make_user
        from users.models import PassReceiptUsageEvent

        neighbor_request = {**self.data, 'request_id': str(uuid4()), 'amount': 60,
                            'external_reference': 'PRECISE-CROSS-ADDON-NEIGHBOR'}
        neighbor_claim = self.ok(self.post(self.first.slug, neighbor_request))['claim_id']
        self.ok(self.action(neighbor_claim, 'verify', {'request_id': str(uuid4())}, slug=self.first.slug))
        with store_context(self.first):
            neighbor_receipt = PassRefundRepaymentReceipt.objects.values().get()
            neighbor_events = list(PassReceiptUsageEvent.objects.order_by('pk').values())

        order, payment_replays, [(execute, execution_receipt)] = self._exercise_two_mixed_addons(
            full=True, cross_pending='inbound')
        with store_context(self.second):
            refund = order.addon_refunds.get()
            target = refund.payment
            supporting = order.addon_intents.exclude(payment=target).get().payment
            self.assertEqual(refund.operator_id, self.staff.pk)
            self.assertEqual(refund.proposal.created_by_id, self.staff.pk)
            self.assertEqual((supporting.intent.provider_id, supporting.intent.segment_id),
                             (target.intent.provider_id, target.intent.segment_id))
            for payment, price, income, sources in (
                (target, 1500, 1395, {'PREPAID': (1200, 1200), 'GIFT': (200, 200), 'COMPENSATION': (100, 100)}),
                (supporting, 1000, 930, {'PREPAID': (600, 0), 'GIFT': (300, 0), 'COMPENSATION': (100, 0)}),
            ):
                original = group_share(payment)
                self.assertEqual((payment.intent.config_version, original['price'], original['income']), (1, price, income))
                self.assertEqual((payment.buyer_transaction.amount, payment.buyer_transaction.wallet_id),
                                 (-price, refund.buyer_transaction.wallet_id))
                self.assertEqual({row.kind: (row.amount, row.refunded_amount) for row in payment.allocations.all()}, sources)
            self.assertEqual(refund.proposal.precise_pending_plan['version'], 6)
            release = refund.funding_release_run
            allocation = order.service_funding_allocations.get()
            self.assertEqual((release.allocated_before, release.required_amount, release.released_amount), (518, 218, 300))
            self.assertEqual((release.releases.get().allocation_id, release.releases.get().amount), (allocation.pk, 300))
            events = PassReceiptUsageEvent.objects.filter(state_id=allocation.receipt_id).order_by('version')
            original_uses = [('ORDER_100', f'order:{allocation.pk}', 518), ('RELEASE_100', f'order:{allocation.pk}', 300)]
            self.assertEqual(list(events.values_list('kind', 'allocation_key', 'amount')), original_uses)
            income = supporting.settlements.get().income_transaction
            self.assertEqual((income.tx_type, income.status, income.amount, income.wallet.account_id),
                             ('INCOME', 'SUCCESS', 918, supporting.intent.provider_id))
            self.assertGreater(income.pk, refund.buyer_transaction_id)
            self.assertGreaterEqual(income.created_at, refund.buyer_transaction.created_at)

            operation = PlatformPointsFundingOperation.objects.get(pk=allocation.request_key.removeprefix('points:'))
            auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
            allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{operation.claim_id}/service-allocation'
            reconciliation_url = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'

            def receipt_usage():
                result = self.ok(self.client.get(reconciliation_url, **auth))
                self.assertEqual(result['status'], 'OK', result)
                receipt = next(row['receipt'] for row in result['claims'] if row['claim_id'] == str(operation.claim_id))
                return receipt['allocated_coin_hundredths'], receipt['unallocated_coin_hundredths']

            self.assertEqual(receipt_usage(), (218, 382))
            # At 60.00 and 25% commission, 42.00 of principal needs exactly 3.00 of funding.
            price, commission, coupon_amount = (600, 25, 50) if settle else (550, 17, 10)
            self.service = make_service(name='另单补资', price=price, commission_rate=commission, commission_override=True)
            self.coupon = UserCoupon.objects.create(account=self.account, coupon=Coupon.objects.create(
                name=f'另单满53减{coupon_amount // 10}', discount_type='THRESHOLD', threshold=530, amount=coupon_amount))
            self.promo = make_promotion(discount_rate=95)
            next_order_id = self.create_discount_order(gift=700, funding_required=300 if settle else 365)
            self.assertNotEqual(next_order_id, order.pk)
            with store_context(self.first):
                neighbor_order = make_order(make_user(), pk=next_order_id)
                neighbor_order_before = Order.objects.values().get(pk=neighbor_order.pk)

            request = {'request_id': str(uuid4()), 'order_id': next_order_id, 'amount': 300, 'coin_units_per_coin': 100}
            wrong_store = self.client.post(allocation_url.replace('/xinan/', '/shenglang/'), request, format='json', **auth)
            self.assertEqual((wrong_store.status_code, wrong_store.data.get('errorCode')), (404, 'REPAYMENT_NOT_FOUND'))
            if settle:
                reused = self._recover_cross_order_funding_and_settle(allocation_url, request, auth)
            else:
                reused = self.allocate_same_request_concurrently(allocation_url, request, auth)
            reused_operation = PlatformPointsFundingOperation.objects.get(request_id=request['request_id'])
            with control_transaction.atomic(using='default'):
                self.assertEqual(PlatformRoleGrant.objects.filter(account_id=reused_operation.actor_id, role='FINANCE')
                                 .update(scope_slug=self.first.slug), 1)
                denied = self.client.post(allocation_url, request, format='json', **auth)
                self.assertEqual((denied.status_code, denied.data.get('errorCode')), (404, 'STORE_NOT_FOUND'))
                control_transaction.set_rollback(True, using='default')
            self.assertEqual(self.ok(self.client.post(allocation_url, request, format='json', **auth)), reused)
            repeated = self.client.post(allocation_url, {**request, 'request_id': str(uuid4())}, format='json', **auth)
            self.assertGreaterEqual(repeated.status_code, 400, repeated.data)
            assigned = OrderPointsFundingAllocation.objects.get(service_order_id=next_order_id)
            self.assertEqual((assigned.pk, assigned.receipt_id, assigned.amount, assigned.coin_units_per_coin),
                             (reused['allocation_id'], allocation.receipt_id, 300, 100))
            self.assertEqual((str(reused_operation.pk), reused_operation.tenant_action_id),
                             (reused['operation_id'], assigned.platform_action.pk))
            self.assertIsNotNone(reused_operation.completed_at)
            self.assertEqual(receipt_usage(), (518, 82))
            self.assertEqual(list(events.values_list('kind', 'allocation_key', 'amount')),
                             original_uses + [('ORDER_100', f'order:{assigned.pk}', 300)])
            for url, receipt in payment_replays:
                self.assertEqual(self.ok(self.boss.post(url, {}, format='json')), receipt)
            self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], execution_receipt)
            self.assertEqual(order.addon_intents.filter(payment__isnull=False).count(), 2)
            self.assertEqual(order.addon_refunds.count(), 1)
            self.assertEqual(PassReceiptUsageEvent.objects.filter(state_id=allocation.receipt_id, kind='RELEASE_100').count(), 1)
        with store_context(self.first):
            self.assertEqual(Order.objects.values().get(pk=next_order_id), neighbor_order_before)
            self.assertFalse(OrderPointsFundingAllocation.objects.filter(service_order_id=next_order_id).exists())
            self.assertEqual(PassRefundRepaymentReceipt.objects.values().get(), neighbor_receipt)
            self.assertEqual(list(PassReceiptUsageEvent.objects.order_by('pk').values()), neighbor_events)

    def _recover_cross_order_funding_and_settle(self, url, payload, auth):
        from engagement.tasks import confirm_due_consumption, process_funded_order

        order = Order.objects.get(pk=payload['order_id'])
        player = APIClient(HTTP_HOST='xa.esports.club',
                           HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.complete_and_approve(f'/api/orders/orders/{order.pk}/', order.pk, player)
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        payment = order.transactions.filter(pk=order.precise_settlement.payment_id)
        original_payment = payment.values().get()
        self.assertEqual(original_payment['amount'], -5200)
        provider_wallet = Wallet.objects.get(account=self.provider)
        balance_before = provider_wallet.balance
        create_audit = PlatformAuditEvent.objects.create

        def fail_completion(**fields):
            audit = create_audit(**fields)
            if fields['action'] == 'points_funding.allocate_completed':
                raise DatabaseError('控制库完成审计写入后、提交前失败')
            return audit

        with patch.object(process_funded_order, 'apply_async') as publish:
            with patch.object(PlatformAuditEvent.objects, 'create', side_effect=fail_completion):
                failed = self.client.post(url, payload, format='json', **auth)
            self.assertEqual((failed.status_code, failed.data.get('errorCode')),
                             (503, 'POINTS_FUNDING_UNCERTAIN'), failed.data)
            publish.assert_not_called()
            operation = PlatformPointsFundingOperation.objects.get(request_id=payload['request_id'])
            self.assertIsNone(operation.completed_at)
            self.assertIsNone(operation.tenant_action_id)
            action = OrderPointsFundingAction.objects.select_related('allocation').get(
                request_key=f'points:{operation.pk.hex}')
            self.assertEqual((action.allocation.service_order_id, action.allocation.amount), (order.pk, 300))
            result = self.ok(self.client.post(url, payload, format='json', **auth))
            self.assertEqual(self.ok(self.client.post(url, payload, format='json', **auth)), result)
            self.assertEqual((result['operation_id'], result['allocation_id']), (str(operation.pk), action.allocation_id))
            operation.refresh_from_db()
            self.assertEqual(operation.tenant_action_id, action.pk)
            self.assertIsNotNone(operation.completed_at)
            queued = [call.kwargs for call in publish.call_args_list]
        headers = {'store_slug': self.second.slug}
        self.assertEqual(queued, [dict(args=[order.pk], headers=headers, retry=False, ignore_result=True)] * 2)
        self.assertFalse(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).exists())

        # Let the periodic scan settle before the delayed targeted jobs arrive.
        with store_context(None):
            confirm_due_consumption.apply(headers=headers, throw=True)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        income = order.transactions.get(tx_type='INCOME')
        self.assertEqual((income.wallet_id, income.amount, income.coin_units_per_coin, income.status),
                         (provider_wallet.pk, 4500, 100, 'SUCCESS'))
        self.assertEqual(order.precise_settlement.shares.get().income_transaction_id, income.pk)
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.assertEqual(payment.values().get(), original_payment)
        provider_wallet.refresh_from_db()
        self.assertEqual(provider_wallet.balance, balance_before + 4500)
        settled_at = order.settled_at
        original_ledger = list(order.transactions.order_by('pk').values())

        with store_context(None):
            for job in queued:
                processed = process_funded_order.apply(args=job['args'], headers=job['headers'], throw=True)
                self.assertFalse(processed.result)
            confirm_due_consumption.apply(headers=headers, throw=True)
        order.refresh_from_db()
        provider_wallet.refresh_from_db()
        self.assertEqual(order.settled_at, settled_at)
        self.assertEqual(provider_wallet.balance, balance_before + 4500)
        self.assertEqual(list(order.transactions.order_by('pk').values()), original_ledger)
        return result

    def allocate_same_request_concurrently(self, url, payload, auth):
        from stores.models import Store, StoreRegistryLock

        completion_pending, allow_commit = Event(), Event()
        sessions = []
        create_audit = PlatformAuditEvent.objects.create

        def pause_control_commit(**fields):
            audit = create_audit(**fields)
            if fields['action'] == 'points_funding.allocate_completed':
                # The tenant allocation has committed and the directory lock is still held.
                completion_pending.set()
                if not allow_commit.wait(15):
                    raise AssertionError('同号分配未到达控制库锁')
            return audit

        def allocate():
            conn = connections['default']
            try:
                with conn.cursor() as cursor:
                    cursor.execute('SET SESSION innodb_lock_wait_timeout = 10')
                    cursor.execute('SELECT CONNECTION_ID()')
                    sessions.append(cursor.fetchone()[0])
                return APIClient(HTTP_HOST='admin.esports.club').post(url, payload, format='json', **auth)
            finally:
                connections.close_all()

        directory_lock = StoreRegistryLock if settings.ISOLATED_CONTROL_PLANE else Store
        with patch.object(PlatformAuditEvent.objects, 'create', side_effect=pause_control_commit):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(allocate)
                try:
                    self.assertTrue(completion_pending.wait(15), '首次分配未写完店库并到达控制库最终提交')
                    second = pool.submit(allocate)
                    deadline = monotonic() + 5
                    while monotonic() < deadline and not second.done():
                        if len(sessions) == 2 and mysql_locking_sessions(
                            connections['default'], directory_lock._meta.db_table, session_id=sessions[1],
                        ):
                            break
                        sleep(0.02)
                    else:
                        self.fail('第二个同号请求未在独立连接等待目录行锁')
                    self.assertNotEqual(sessions[0], sessions[1])
                finally:
                    allow_commit.set()
                result = self.ok(first.result(timeout=15))
                self.assertEqual(self.ok(second.result(timeout=15)), result)
        return result

    def test_mixed_addon_after_contributing_earnings_can_complete_its_own_refund_from_wallet(self):
        self._exercise_two_mixed_addons(full=True, cross_pending='wallet')

    def test_mixed_addon_roi_keeps_earlier_verified_refunds_when_later_evidence_fails(self):
        self._exercise_two_mixed_addons(full=True, cross_pending='period')

    def test_principal_addon_then_mixed_addon_share_the_funding_gap(self):
        self._exercise_principal_and_mixed_addons(mixed_first=False)

    def test_mixed_addon_then_principal_addon_releases_funding_on_actual_refund(self):
        self._exercise_principal_and_mixed_addons(mixed_first=True, returned=1800)

    def test_mixed_addon_full_refund_preserves_principal_backing_when_borrowing_its_pending(self):
        self._exercise_principal_and_mixed_addons(mixed_first=True, returned=2000)

    def test_principal_addon_partial_refund_keeps_group_funding_and_only_reduces_its_fee(self):
        self._exercise_principal_and_mixed_addons(mixed_first=False, pure_return=400)

    def test_principal_addon_full_refund_uses_main_pending_and_preserves_required_funding(self):
        self._exercise_principal_and_mixed_addons(mixed_first=False, pure_return=1000)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_principal_addon_refunds_its_own_payment_after_contributing_to_mixed_refund(self):
        self._exercise_principal_and_mixed_addons(mixed_first=True, returned=2000, pure_return=1000)

    def test_roi_keeps_main_and_principal_periods_when_later_mixed_purchase_is_unverified(self):
        self._exercise_principal_and_mixed_addons(mixed_first=False, check_purchase_periods=True)

    def test_roi_keeps_mixed_purchase_period_when_later_principal_purchase_is_unverified(self):
        self._exercise_principal_and_mixed_addons(mixed_first=True, check_purchase_periods=True)

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False)
    def _exercise_principal_and_mixed_addons(self, *, mixed_first, returned=0, pure_return=0, check_purchase_periods=False):
        from rest_framework.exceptions import ValidationError as RestValidationError
        from console.deposit_addon_clearance import addon_clearance
        from console.payroll_refund_performance import addon_payment_time, verify_addon_refund_wallet_event
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import GameCategory, OrderAddonFundingReleaseRun, OrderAddonPayment
        from orders.platform_service_fee_period import fee_period
        from orders.tests.factories import make_service
        from users.receipt_usage_sources import verify_allocations_for_read

        cross_pending = returned == 2000
        cash_tail = cross_pending and pure_return == 1000
        main_pending_used = 70 if pure_return == 1000 and not returned else 0
        main_price, main_income, funding_gap = (100, 93, 283) if cross_pending else (1000, 930, 220)
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 40}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, _ = self.prepare_wallets()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['service:edit', 'support:edit', 'order:settle', 'report:view', 'report:audit']
            if cash_tail:
                role.permissions += ['wallet:adjust', 'escort:view', 'escort:deposit_topup']
            role.save(update_fields=['permissions'])
            if cash_tail:
                profile = self.provider.escort_profile
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_paid'])
                self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': profile.effective_deposit_required, 'reason': '隔离实缴押金',
                    'reference': 'PRINCIPAL-ADDON-REFUND-TAIL', 'client_request_id': str(uuid4()),
                }, format='json'))
                self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                    'amount': 116, 'coin_units_per_coin': 100, 'remark': '隔离本人可用余额',
                    'client_request_id': str(uuid4()),
                }, format='json'))
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
            })
            game = GameCategory.objects.create(name='隔离同段混合买入')
            self.service.game_category, self.service.price = game, main_price // 10
            self.service.commission_rate, self.service.commission_override = 7, True
            self.service.save(update_fields=['game_category', 'price', 'commission_rate', 'commission_override'])
            self.provider.escort_profile.service_items.add(self.service)
            main = test_service_funding_api.ServiceFundingApiTest.payload(self, client_request_id=str(uuid4()),
                expected_amount=main_price, coin_units_per_coin=100, gift_balance_amount=0, compensation_balance_amount=0)
            if check_purchase_periods and not mixed_first:
                main.pop('gift_balance_amount')
                main.pop('compensation_balance_amount')
            order_id = self.ok(self.boss.post('/api/orders/create/', main, format='json'))['id']
            order = Order.objects.get(pk=order_id)
            player = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            order_url = f'/api/orders/orders/{order_id}/'
            addon_url = order_url + 'addons/'
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            offers = {}
            for price in (1000, 2000):
                addon = make_service(name=f'隔离同段加购{price}', game_category=game, is_addon=True)
                path = f'/api/admin/config/service-addons/{self.service.pk}/{addon.pk}/'
                config = self.ok(self.admin.put(path, {'version': 0, 'enabled': True,
                    'conditions': '', 'condition_mode': 'NONE'}, format='json'))
                prices = self.ok(self.admin.put(path + 'price-options/', {'version': config['configuration']['version'],
                    'options': [{'unit': 'HOUR', 'price': price // 10, 'enabled': True}]}, format='json'))
                offers[price] = {'addon_id': addon.pk, 'provider_account_id': self.provider.pk, 'unit': 'HOUR',
                    'quantity': 1, 'configuration_version': prices['version'], 'expected_amount': price,
                    'coin_units_per_coin': 100, 'gift_balance_amount': 400 if price == 2000 else 0,
                    'compensation_balance_amount': 100 if price == 2000 else 0}
            payments = {}
            replays = []
            main_period_end = timezone.now()
            first_purchase_end = None
            for price in ((2000, 1000) if mixed_first else (1000, 2000)):
                intent = self.ok(self.boss.post(addon_url + 'intents/', {**offers[price], 'request_id': str(uuid4())}, format='json'))
                self.assertTrue(intent['payment_available'], intent)
                pay_url = f'{addon_url}intents/{intent["id"]}/pay/'
                paid = self.ok(self.boss.post(pay_url, {}, format='json'))
                replays.append((pay_url, paid))
                payment = payments[price] = OrderAddonPayment.objects.get(pk=paid['payment_id'])
                self.assertEqual((payment.buyer_transaction.amount, payment.coin_units_per_coin), (-price, 100))
                if first_purchase_end is None:
                    first_purchase_end = timezone.now()
            pure, mixed = payments[1000], payments[2000]
            for pay_url, paid in replays:
                self.assertEqual(self.ok(self.boss.post(pay_url, {}, format='json')), paid)
            if check_purchase_periods and not mixed_first:
                self._check_missing_mixed_addon(order, pure, mixed, main_period_end, first_purchase_end, replays[-1][0])
            funding_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            funding = self.ok(self.client.get(funding_url, **auth))
            self.assertEqual((funding['required_units'], funding['remaining_units']), (funding_gap, funding_gap))
            allocation = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': funding_gap, 'coin_units_per_coin': 100}
            allocation_receipt = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
            if not returned and not pure_return:
                intent = self.ok(self.boss.post(addon_url + 'intents/', {**offers[1000], 'request_id': str(uuid4())}, format='json'))
                self.assertFalse(intent['payment_available'])
                balance = Wallet.objects.get(pk=self.wallet.pk).balance
                refused = self.boss.post(f'{addon_url}intents/{intent["id"]}/pay/', {}, format='json')
                self.assertNotEqual(refused.data['code'], 0)
                self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, balance)
            executions = []
            for payment, amount in ((mixed, returned), (pure, pure_return)):
                if not amount:
                    continue
                key = str(uuid4())
                case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '按原加购实退', 'client_request_id': key,
                    'affected_provider_account_ids': [self.provider.pk], 'affected_segment_ids': [payment.intent.segment_id],
                }, format='json'))
                proposals = f'/api/admin/orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
                proposal = self.ok(self.admin.post(proposals, {'case_id': case['id'], 'case_request_id': key,
                    'request_id': str(uuid4()), 'create_only': True, 'amount_raw': amount,
                    'coin_units_per_coin': 100, 'explanation': '原批次返还'}, format='json'))
                decision = f'{addon_url}payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                self.ok(self.boss.post(decision, {'accepted': True}, format='json'))
                consent = {'accepted': True}
                if cash_tail and payment == pure:
                    provider_view = self.ok(player.get(decision))
                    self.assertEqual((provider_view['provider_income_raw'], provider_view['provider_income_retained_raw']), (883, 0))
                    consent['cash_deposit_consent_token'] = provider_view['cash_deposit_consent_token']
                    self.assertEqual(player.post(decision, {'accepted': True}, format='json').status_code, 409)
                self.ok(player.post(decision, consent, format='json'))
                execute = f'{proposals}{proposal["id"]}/execute/'
                result = self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt']
                refund = payment.refund_records.get(pk=result['refund_id'])
                self.assertEqual(refund.buyer_transaction.amount, amount)
                release = refund.funding_release_run
                expected_release = ((funding_gap, 0, funding_gap) if payment == mixed else
                                    (0, 0, 0) if returned else (funding_gap, funding_gap, 0))
                self.assertEqual((release.allocated_before, release.required_amount, release.released_amount),
                                 expected_release)
                if cross_pending and payment == mixed:
                    self.assertEqual(refund.proposal.precise_pending_plan['addon_deductions'],
                                     [[mixed.pk, mixed.intent.segment_id, 1860], [pure.pk, pure.intent.segment_id, 47]])
                    self.assertFalse(refund.provider_transaction_id)
                if payment == pure:
                    own_pending = 883 if cash_tail else min(amount, 930)
                    self.assertEqual(refund.proposal.precise_pending_plan['addon_deductions'],
                                     [[pure.pk, pure.intent.segment_id, own_pending]])
                    self.assertEqual(refund.proposal.precise_pending_plan['main_pending_deduction'], main_pending_used)
                    self.assertEqual({part['kind'] for part in refund.proposal.source_plan}, {'PREPAID'})
                    if cash_tail:
                        self.assertEqual(refund.provider_transaction.amount, -116)
                        self.assertEqual(refund.deposit_deficits.get().amount_hundredths, 1)
                self.ok(self.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '已按原单退款'}, format='json'))
                executions.append((execute, result))
                if cash_tail and payment == mixed:
                    first_refund_end = timezone.now()
            for execute, result in executions:
                self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], result)

            self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            report = ProviderReport.objects.get(order_id=order_id)
            report_url = f'/api/wallet/reports/{report.pk}/'
            self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(player.post(report_url + 'submit/', {}, format='json'))
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            self.assertTrue(process_order(order_id))
            order.refresh_from_db()
            pure_settlement = pure.settlements.get()
            mixed_settlement = mixed.settlements.get()
            pure_income = 0 if cash_tail else 883 if cross_pending else max(930 - pure_return, 0)
            self.assertEqual(pure_settlement.amount, pure_income)
            self.assertEqual(pure_settlement.income_transaction.amount if pure_income else None, pure_income or None)
            self.assertEqual(mixed_settlement.amount, max(1860 - returned, 0))
            main_credit = order.precise_settlement.shares.get().income_transaction
            self.assertEqual(main_credit.amount if main_credit else 0, 0 if cross_pending else main_income - main_pending_used)
            self.assertEqual(sum(order.transactions.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True)),
                             217 if cross_pending else 80 if returned else 0)
            self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')),
                             {order.precise_settlement.payment_id: main_price // 100, pure.buyer_transaction_id: (1000 - pure_return) // 100,
                              mixed.buyer_transaction_id: (2000 - returned) // 100})
            self.assertEqual(self.ok(self.client.post(allocation_url, allocation, format='json', **auth)), allocation_receipt)
            receipt = order.service_funding_allocations.get().receipt
            state = verify_allocations_for_read(receipt)
            self.assertEqual(receipt_usage_ledger.available_coin_hundredths(receipt, state), 400 - (0 if returned else funding_gap))
            start, end = order.created_at - timedelta(seconds=1), order.settled_at + timedelta(seconds=1)
            self.assertEqual(period_revenue(start, end)['net_units'], (main_price + 3000 - returned - pure_return) // 10)
            self.assertEqual(service_payment_cost(order, start, end)['provider'], main_income + 2790 - returned - pure_return)
            if check_purchase_periods:
                self._check_addon_purchase_periods(order, pure, mixed, start, main_period_end, first_purchase_end, end,
                                                  mixed_first=mixed_first)
            month = timezone.localdate(order.settled_at).replace(day=1)
            self.assertEqual(fee_period(month)['status'], 'VERIFIED')
            if cash_tail:
                profile.refresh_from_db()
                provider_wallet.refresh_from_db()
                clearance = addon_clearance(profile, provider_wallet)
                self.assertEqual((clearance['pending'], clearance['needs_review']), (0, False))
                self.assertIn(refund.deposit_deficits.get().source_store_transaction.created_at, clearance['timestamps'])
            if pure_return:
                self.assertEqual(verify_addon_refund_wallet_event(refund).pk, refund.buyer_transaction_id)
                with transaction.atomic():
                    OrderAddonFundingReleaseRun.objects.filter(pk=release.pk).update(ordinary_refund_snapshot={})
                    execute, _ = executions[-1]
                    self.assertNotEqual(self.admin.post(execute, {}, format='json').data['code'], 0)
                    self.assertIn(order_id, period_revenue(start, end)['invalid_order_ids'])
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    with self.assertRaises(RestValidationError):
                        verify_addon_refund_wallet_event(refund)
                    if cash_tail:
                        self.assertEqual(period_revenue(start, first_refund_end)['net_units'], 110)
                        self.assertEqual(service_payment_cost(order, start, first_refund_end)['provider'], 883)
                    transaction.set_rollback(True)
            if cross_pending and pure_income:
                with transaction.atomic():
                    Transaction.objects.filter(pk=pure_settlement.income_transaction_id).update(
                        created_at=pure.paid_at + timedelta(microseconds=1))
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    transaction.set_rollback(True)
            with transaction.atomic():
                OrderAddonPayment.objects.filter(pk=pure.pk).update(benefit_terms={
                    **pure.benefit_terms, 'precise_principal_sources': {'allocations': []}})
                with self.assertRaises(RestValidationError):
                    addon_payment_time(OrderAddonPayment.objects.get(pk=pure.pk))
                self.assertEqual(fee_period(month)['status'], 'REVIEW')
                self.assertIn(order_id, period_revenue(start, end)['invalid_order_ids'])
                transaction.set_rollback(True)
            with transaction.atomic():
                original_terms = {key: value for key, value in pure.benefit_terms.items() if key != 'precise_principal_sources'}
                OrderAddonPayment.objects.filter(pk=pure.pk).update(benefit_terms=original_terms)
                with self.assertRaises(RestValidationError):
                    addon_payment_time(OrderAddonPayment.objects.get(pk=pure.pk))
                transaction.set_rollback(True)

    def _check_missing_mixed_addon(self, order, pure, mixed, main_end, pure_end, pay_url):
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import OrderAddonPayment
        from orders.precise_addon_store_funding import PRINCIPAL_SOURCES
        from site_messages.models import AddonPaymentNotice

        start = order.created_at - timedelta(seconds=1)
        end = timezone.now()
        with transaction.atomic():
            AddonPaymentNotice.objects.filter(payment=mixed).delete()
            mixed.allocations.all().delete()
            OrderAddonPayment.objects.filter(pk=mixed.pk).delete()
            self.assertEqual(Transaction.objects.get(pk=mixed.buyer_transaction_id).amount, -2000)
            self.assertIn(order.pk, period_revenue(pure_end, end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, pure_end, end))
            with store_context(self.first):
                other = period_revenue(pure_end, end)
                self.assertEqual((other['net_units'], other['invalid_order_ids']), (0, []))
            wallet = mixed.buyer_transaction.wallet
            before = wallet.balance
            self.assertNotEqual(self.boss.post(pay_url, {}, format='json').data['code'], 0)
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, before)
            self.assertEqual(period_revenue(start, main_end)['net_units'], 100)
            self.assertEqual(period_revenue(start, pure_end)['net_units'], 200)
            for cutoff, income in ((main_end, 930), (pure_end, 1860)):
                self.assertEqual(service_payment_cost(order, start, cutoff), {
                    'provider': income, 'referral': 0, 'gift_compensation': 0, 'coin_units_per_coin': 100,
                })
            with transaction.atomic():
                Transaction.objects.filter(pk=mixed.buyer_transaction_id).update(created_at=pure_end - timedelta(microseconds=1))
                self.assertIn(order.pk, period_revenue(start, pure_end)['invalid_order_ids'])
                self.assertIsNone(service_payment_cost(order, start, pure_end))
                transaction.set_rollback(True)
            broken = {key: value for key, value in pure.benefit_terms.items() if key != PRINCIPAL_SOURCES}
            OrderAddonPayment.objects.filter(pk=pure.pk).update(benefit_terms=broken)
            self.assertIn(order.pk, period_revenue(start, pure_end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, start, pure_end))
            transaction.set_rollback(True)

    def _check_addon_purchase_periods(self, order, pure, mixed, start, main_end, first_end, end, *, mixed_first):
        from console.roi_period import period_revenue, service_payment_cost
        from engagement.models import DefaultPaymentSource
        from engagement.selected_funding_precision import uses_precise_funding
        from orders.models import OrderAddonPayment
        from orders.platform_service_fee_period import fee_period
        from orders.precise_addon_store_funding import PRINCIPAL_SOURCES, TERMS

        early_income, early_cost = (300, 2790) if mixed_first else (200, 1860)
        later_income, later_cost = (100, 930) if mixed_first else (200, 1860)
        self.assertEqual(period_revenue(first_end, end)['net_units'], later_income)
        self.assertEqual(service_payment_cost(order, first_end, end)['provider'], later_cost)
        with transaction.atomic():
            sources = (order.funding_allocations if uses_precise_funding(order)
                       else DefaultPaymentSource.objects.filter(snapshot__order=order))
            self.assertGreater(sources.update(amount=F('amount') - 1), 0)
            self.assertIn(order.pk, period_revenue(start, main_end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, start, main_end))
            transaction.set_rollback(True)
        future = pure if mixed_first else mixed
        with transaction.atomic():
            broken = dict(future.benefit_terms)
            if mixed_first:
                broken.pop(PRINCIPAL_SOURCES)
            else:
                broken[TERMS] = '失效原凭证'
            OrderAddonPayment.objects.filter(pk=future.pk).update(benefit_terms=broken)
            self.assertEqual(period_revenue(start, main_end)['net_units'], 100)
            self.assertEqual(service_payment_cost(order, start, main_end)['provider'], 930)
            self.assertEqual(period_revenue(start, first_end)['net_units'], early_income)
            self.assertEqual(service_payment_cost(order, start, first_end)['provider'], early_cost)
            self.assertIn(order.pk, period_revenue(first_end, end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, first_end, end))
            transaction.set_rollback(True)
        boundary_start = first_end - timedelta(microseconds=1)
        with transaction.atomic():
            OrderAddonPayment.objects.filter(pk=future.pk).update(paid_at=boundary_start)
            self.assertIn(order.pk, period_revenue(boundary_start, first_end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, start, first_end))
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=future.buyer_transaction_id).update(created_at=boundary_start)
            self.assertIn(order.pk, period_revenue(boundary_start, first_end)['invalid_order_ids'])
            self.assertIsNone(service_payment_cost(order, start, first_end))
            transaction.set_rollback(True)
        with transaction.atomic():
            orphan_period = timezone.now()
            debit = future.buyer_transaction
            Transaction.objects.create(wallet=debit.wallet, amount=-100, coin_units_per_coin=100, tx_type='PAY',
                                       balance_before=100, balance_after=0, remark=debit.remark)
            alien_period = period_revenue(orphan_period, timezone.now())
            self.assertIn(order.pk, alien_period['invalid_order_ids'])
            self.assertIsNone(alien_period['net_units'])
            self.assertEqual(period_revenue(start, first_end)['net_units'], early_income)
            self.assertEqual(service_payment_cost(order, start, first_end)['provider'], early_cost)
            month = timezone.localdate(order.settled_at).replace(day=1)
            self.assertEqual(fee_period(month)['status'], 'REVIEW')
            transaction.set_rollback(True)

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False)
    def _exercise_two_mixed_addons(self, *, full, cross_pending=None):
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import (GameCategory, OrderAddonPayment, OrderAddonRefund, OrderAddonRefundEarningDeduction,
                                   OrderAddonRefundProposal, ServiceAddonConfiguration, ServiceAddonPriceOption)
        from orders.platform_service_fee_period import fee_period
        from orders.tests.factories import make_service
        from users.models import PassReceiptUsageEvent
        from users.receipt_usage_sources import verify_allocations_for_read

        cash_tail = cross_pending == 'cash'
        inbound_only = cross_pending == 'inbound'
        follow_wallet = cross_pending == 'wallet'
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 60 if cross_pending else 50}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, _ = self.prepare_wallets()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['report:view', 'report:audit', 'support:edit', 'order:settle', 'wallet:adjust', 'service:edit']
            if cash_tail:
                role.permissions += ['escort:view', 'escort:deposit_topup']
            role.save(update_fields=['permissions'])
            if cash_tail:
                profile = self.provider.escort_profile
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_paid'])
                self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': profile.effective_deposit_required, 'reason': '隔离实缴押金',
                    'reference': 'ADDON-CROSS-FUNDING-TAIL', 'client_request_id': str(uuid4()),
                }, format='json'))
                self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                    'amount': 11, 'coin_units_per_coin': 100, 'remark': '隔离本人可用余额',
                    'client_request_id': str(uuid4()),
                }, format='json'))
            self.ok(self.admin.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
                'amount': 100 if full else 200, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                'remark': '隔离加购赠送余额', 'client_request_id': str(uuid4()),
            }, format='json'))
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
            })
            game = GameCategory.objects.create(name='隔离多笔加购')
            main_price = 10 if cross_pending else 150 if full else 200
            self.service.game_category, self.service.price = game, main_price
            self.service.commission_rate = 12 if cash_tail else 7
            self.service.commission_override = True
            self.service.save(update_fields=['game_category', 'price', 'commission_rate', 'commission_override'])
            self.provider.escort_profile.service_items.add(self.service)
            main = test_service_funding_api.ServiceFundingApiTest.payload(self, client_request_id=str(uuid4()),
                expected_amount=self.service.price * 10, coin_units_per_coin=100, gift_balance_amount=0,
                compensation_balance_amount=0)
            order_id = self.ok(self.boss.post('/api/orders/create/', main, format='json'))['id']
            order = Order.objects.get(pk=order_id)
            player = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            order_url = f'/api/orders/orders/{order_id}/'
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            addon_url = order_url + 'addons/'
            payments = []
            payment_replays = []
            options = ((1000, 300), (1500, 200)) if full else ((1000, 300), (2000, 300))
            for price, gift in options:
                addon = make_service(name=f'隔离加购{price}', game_category=game, is_addon=True)
                if full:
                    configuration = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
                        enabled=True, condition_mode='NONE', version=1)
                    ServiceAddonPriceOption.objects.create(configuration=configuration, unit='HOUR', price=price // 10)
                    version = configuration.version
                else:
                    path = f'/api/admin/config/service-addons/{self.service.pk}/{addon.pk}/'
                    configured = self.ok(self.admin.put(path, {'version': 0, 'enabled': True,
                        'conditions': '', 'condition_mode': 'NONE'}, format='json'))
                    saved = self.ok(self.admin.put(path + 'price-options/', {'version': configured['configuration']['version'],
                        'options': [{'unit': 'HOUR', 'price': price // 10, 'enabled': True}]}, format='json'))
                    version = saved['version']
                intent = self.ok(self.boss.post(addon_url + 'intents/', {
                    'addon_id': addon.pk, 'provider_account_id': self.provider.pk, 'unit': 'HOUR', 'quantity': 1,
                    'configuration_version': version, 'request_id': str(uuid4()), 'expected_amount': price,
                    'coin_units_per_coin': 100, 'gift_balance_amount': gift, 'compensation_balance_amount': 100,
                }, format='json'))
                self.assertTrue(intent['payment_available'], intent)
                url = f'{addon_url}intents/{intent["id"]}/pay/'
                paid = self.ok(self.boss.post(url, {}, format='json'))
                self.assertEqual(self.ok(self.boss.post(url, {}, format='json')), paid)
                payments.append(OrderAddonPayment.objects.get(pk=paid['payment_id']))
                payment_replays.append((url, paid))
                if full and not cross_pending and len(payments) == 1:
                    self.ok(self.client.post(allocation_url, {'request_id': str(uuid4()), 'order_id': order_id,
                        'amount': 225, 'coin_units_per_coin': 100}, format='json', **auth))

            first, second = payments
            replays = []
            rounds = ((first, 1000, 420, 20), (second, 1500, 20, 0)) if full else (
                (first, 700, 450, 350), (second, 1700, 350, 250), (first, 200, 250, 50))
            if cross_pending:
                rounds = (((first, 800, 388, 188), (second, 1500, 188, 0)) if cash_tail else
                          ((second, 1500, 518, 218), (first, 1000 if follow_wallet else 900, 218, 0)))
            if inbound_only:
                rounds = rounds[:1]
            self.ok(self.client.post(allocation_url, {'request_id': str(uuid4()), 'order_id': order_id,
                'amount': rounds[0][2] if cross_pending else 195 if full else 450, 'coin_units_per_coin': 100}, format='json', **auth))
            if cross_pending == 'period':
                early_start = order.created_at - timedelta(seconds=1)
                allocation = order.service_funding_allocations.get()
                usage = PassReceiptUsageEvent.objects.filter(state_id=allocation.receipt_id,
                    allocation_key=f'order:{allocation.pk}', kind='ORDER_100')
                with transaction.atomic():
                    self.assertEqual(usage.update(source_digest='0' * 64), 1)
                    before_first_refund = timezone.now()
                    self.assertIn(order_id, period_revenue(early_start, before_first_refund)['invalid_order_ids'])
                    self.assertIsNone(service_payment_cost(order, early_start, before_first_refund))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    unrelated = Order.objects.create(service=self.service, amount=0, customer_id=order.customer_id,
                                                     customer_account_id=order.customer_account_id)
                    OrderPointsFundingAllocation.objects.filter(pk=allocation.pk).update(service_order=unrelated)
                    self.assertIn(order_id, period_revenue(early_start, before_first_refund)['invalid_order_ids'])
                    self.assertIsNone(service_payment_cost(order, early_start, before_first_refund))
                    transaction.set_rollback(True)
            for payment, amount, before, retained in rounds:
                if follow_wallet and payment == first:
                    self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                        'amount': 82, 'coin_units_per_coin': 100, 'remark': '隔离下一轮本人钱包余额',
                        'client_request_id': str(uuid4()),
                    }, format='json'))
                key = str(uuid4())
                case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '隔离加购退款', 'client_request_id': key,
                    'affected_provider_account_ids': [self.provider.pk], 'affected_segment_ids': [payment.intent.segment_id],
                }, format='json'))
                proposals = f'/api/admin/orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
                response = self.admin.post(proposals, {'case_id': case['id'], 'case_request_id': key,
                    'request_id': str(uuid4()), 'create_only': True, 'amount_raw': amount,
                    'coin_units_per_coin': 100, 'explanation': '按本笔原批次退款'}, format='json')
                proposal = self.ok(response)
                decision = f'{addon_url}payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                if cross_pending and not cash_tail and payment == first:
                    for snapshot in (proposal, self.ok(self.boss.get(decision)), self.ok(player.get(decision))):
                        self.assertEqual((snapshot['coin_units_per_coin'], snapshot['provider_income_raw'],
                                          snapshot['provider_income_retained_raw']), (100, 918, 0 if follow_wallet else 18))
                self.ok(self.boss.post(decision, {'accepted': True}, format='json'))
                consent = {'accepted': True}
                if cash_tail and payment == second:
                    consent['cash_deposit_consent_token'] = self.ok(player.get(decision))['cash_deposit_consent_token']
                    denied = player.post(decision, {'accepted': True, 'cash_deposit_consent_token': 'invalid'}, format='json')
                    self.assertNotEqual(denied.data['code'], 0)
                self.ok(player.post(decision, consent, format='json'))
                execute = f'{proposals}{proposal["id"]}/execute/'
                result = self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt']
                refund = payment.refund_records.get(pk=result['refund_id'])
                release = refund.funding_release_run
                self.assertEqual(refund.buyer_transaction.amount, amount)
                self.assertEqual((release.allocated_before, release.required_amount, release.released_amount),
                                 (before, retained, before - retained))
                if cash_tail and payment == second:
                    terms = refund.proposal.precise_pending_plan
                    self.assertEqual((terms['provider_income_before'], terms['main_pending_deduction'],
                                      [[pid, value] for pid, _, value in terms['addon_deductions']],
                                      terms['wallet_or_deposit_deduction']), (1320, 88, [[second.pk, 1320], [first.pk, 80]], 12))
                    self.assertEqual(refund.provider_transaction.amount, -11)
                    self.assertEqual(refund.deposit_deficits.get().amount_hundredths, 1)
                elif cross_pending and not cash_tail:
                    terms = refund.proposal.precise_pending_plan
                    expected = (1395, 93, [[second.pk, 1395], [first.pk, 12]]) if payment == second else (
                        918, 0, [[first.pk, 918 if follow_wallet else 900]])
                    self.assertEqual((terms['provider_income_before'], terms['main_pending_deduction'],
                                      [[pid, value] for pid, _, value in terms['addon_deductions']]), expected)
                    if follow_wallet and payment == first:
                        self.assertEqual(refund.provider_transaction.amount, -82)
                    else:
                        self.assertIsNone(refund.provider_transaction_id)
                    self.assertFalse(refund.deposit_deficits.exists())
                    if payment == second:
                        cross_refund_id = refund.pk
                elif full and not cash_tail:
                    terms = refund.proposal.precise_pending_plan
                    expected = (1395, 70) if payment == first else (1325, 105)
                    self.assertEqual(terms['version'], 4)
                    self.assertEqual((terms['main_income_before'], terms['main_pending_deduction']), expected)
                    self.assertIsNone(refund.provider_transaction_id)
                    released = list(release.releases.order_by('-allocation_id').values_list('amount', flat=True))
                    self.assertEqual(released, [195, 205] if payment == first else [20])
                self.ok(self.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '已按原单退款'}, format='json'))
                replays.append((execute, result))
                if cross_pending == 'period' and payment == second:
                    early_end = timezone.now()
                    self.assertEqual(period_revenue(early_start, early_end)['net_units'], 110)
                    self.assertEqual(service_payment_cost(order, early_start, early_end)['provider'], 918)
            for execute, result in replays:
                self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], result)
            receipt = order.service_funding_allocations.first().receipt
            state = verify_allocations_for_read(receipt)
            self.assertEqual(receipt_usage_ledger.available_coin_hundredths(receipt, state), receipt.amount * 10 - retained)

            self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            report = ProviderReport.objects.get(order_id=order_id)
            report_url = f'/api/wallet/reports/{report.pk}/'
            self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(player.post(report_url + 'submit/', {}, format='json'))
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            self.assertTrue(process_order(order_id))
            order.refresh_from_db()
            self.assertEqual(list(order.transactions.filter(tx_type='INCOME').order_by('pk').values_list('amount', flat=True)),
                             [] if cash_tail or follow_wallet else [918] if inbound_only else [18] if cross_pending
                             else [1220] if full else [1860, 30, 160])
            self.assertEqual(list(order.transactions.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True)),
                             [100, 12] if cash_tail else [100, 82] if follow_wallet else [] if inbound_only else [82] if cross_pending
                             else [280] if full else [])
            self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')),
                             {order.precise_settlement.payment_id: 1 if cross_pending else 15 if full else 20,
                              first.buyer_transaction_id: 2 if cash_tail else 10 if inbound_only else 0 if follow_wallet
                              else 1 if cross_pending or not full else 0,
                              second.buyer_transaction_id: 0 if full else 3})
            month = timezone.localdate(order.settled_at).replace(day=1)
            self.assertEqual(fee_period(month)['status'], 'VERIFIED')
            if cross_pending:
                costs = service_payment_cost(order, order.created_at - timedelta(seconds=1), order.settled_at + timedelta(seconds=1))
                self.assertEqual((costs['provider'], costs['coin_units_per_coin']),
                                 (-12 if cash_tail else -82 if follow_wallet else 918 if inbound_only else 18, 100))
            if cross_pending == 'period':
                late_end = order.settled_at + timedelta(seconds=1)
                self.assertEqual(period_revenue(early_start, early_end)['net_units'], 110)
                self.assertEqual(service_payment_cost(order, early_start, early_end)['provider'], 918)
                self.assertEqual(period_revenue(early_end, late_end)['net_units'], -90)
                self.assertEqual(service_payment_cost(order, early_end, late_end)['provider'], -900)
                with transaction.atomic():
                    intent = copy(second.intent)
                    intent.pk, intent.request_id = None, str(uuid4())
                    intent.save(force_insert=True)
                    original = second.buyer_transaction
                    debit = Transaction.objects.create(wallet=original.wallet, amount=original.amount,
                        coin_units_per_coin=100, tx_type='PAY', balance_before=-original.amount, balance_after=0,
                        remark=original.remark)
                    later = copy(second)
                    later.pk, later.intent, later.buyer_transaction = None, intent, debit
                    later.paid_at = debit.created_at
                    later.save(force_insert=True)
                    self.assertEqual(period_revenue(early_start, early_end)['net_units'], 110)
                    self.assertEqual(service_payment_cost(order, early_start, early_end)['provider'], 918)
                    self.assertIn(order_id, period_revenue(early_end, timezone.now())['invalid_order_ids'])
                    transaction.set_rollback(True)
                with transaction.atomic():
                    OrderAddonRefundProposal.objects.filter(pk=refund.proposal_id).update(source_plan=[])
                    self.assertEqual(period_revenue(early_start, early_end)['net_units'], 110)
                    self.assertEqual(service_payment_cost(order, early_start, early_end)['provider'], 918)
                    self.assertIn(order_id, period_revenue(early_end, late_end)['invalid_order_ids'])
                    self.assertIsNone(service_payment_cost(order, early_end, late_end))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    late_release = refund.funding_release_run.releases.get()
                    usage = PassReceiptUsageEvent.objects.filter(state_id=late_release.allocation.receipt_id,
                        request_key=f'precise-mixed-addon-release:{late_release.pk}')
                    self.assertEqual(usage.update(source_digest='0' * 64), 1)
                    self.assertEqual(period_revenue(early_start, early_end)['net_units'], 110)
                    self.assertEqual(service_payment_cost(order, early_start, early_end)['provider'], 918)
                    self.assertIn(order_id, period_revenue(early_end, late_end)['invalid_order_ids'])
                    transaction.set_rollback(True)
                with transaction.atomic():
                    Transaction.objects.filter(pk=refund.buyer_transaction_id).update(
                        created_at=early_end - timedelta(microseconds=1))
                    self.assertIn(order_id, period_revenue(early_start, early_end)['invalid_order_ids'])
                    self.assertIsNone(service_payment_cost(order, early_start, early_end))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    seat = order.providers.get()
                    order.providers.update(provider_business_cycle=seat.provider_business_cycle + 1)
                    self.assertIsNone(service_payment_cost(order, early_start, early_end))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    Transaction.objects.filter(pk=first.settlements.get().income_transaction_id).update(
                        created_at=early_end - timedelta(microseconds=1))
                    self.assertIsNone(service_payment_cost(order, early_start, early_end))
                    transaction.set_rollback(True)
            if cash_tail:
                gap = refund.deposit_deficits.get()
                movement_start = min(refund.provider_transaction.created_at, gap.source_store_transaction.created_at)
                movement_end = refund.funding_release_run.created_at + timedelta(microseconds=1)
                with transaction.atomic():
                    shifted = order.settled_at + timedelta(seconds=1)
                    OrderAddonRefund.objects.filter(pk=refund.pk).update(created_at=shifted)
                    Transaction.objects.filter(pk=refund.buyer_transaction_id).update(created_at=shifted)
                    self.assertIn(order_id, period_revenue(movement_start, movement_end)['invalid_order_ids'])
                    self.assertIsNone(service_payment_cost(order, movement_start, movement_end))
                    Transaction.objects.filter(pk=refund.provider_transaction_id).update(created_at=shifted)
                    from orders.precise_addon_store_funding import TERMS

                    OrderAddonPayment.objects.filter(pk=payment.pk).update(
                        benefit_terms={key: value for key, value in payment.benefit_terms.items() if key != TERMS})
                    self.assertIn(order_id, period_revenue(movement_start, movement_end)['invalid_order_ids'])
                    transaction.set_rollback(True)
            if inbound_only:
                with transaction.atomic():
                    Transaction.objects.filter(pk=first.settlements.get().income_transaction_id).update(
                        created_at=first.paid_at + timedelta(microseconds=1))
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    transaction.set_rollback(True)
            if cross_pending and not cash_tail:
                with transaction.atomic():
                    OrderAddonRefundEarningDeduction.objects.filter(refund_id=cross_refund_id, payment=first).update(amount=13)
                    self.assertNotEqual(self.admin.post(replays[0][0], {}, format='json').data['code'], 0)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    transaction.set_rollback(True)
            if follow_wallet:
                original = OrderAddonRefundProposal.objects.filter(refund__pk=cross_refund_id)
                original_terms = original.get().precise_pending_plan
                for bad_terms in ([1], {**original_terms, 'main_pending_deduction': [1]}):
                    with self.subTest(bad_terms=bad_terms), transaction.atomic():
                        original.update(precise_pending_plan=bad_terms)
                        self.assertNotEqual(self.admin.post(replays[1][0], {}, format='json').data['code'], 0)
                        self.assertEqual(fee_period(month)['status'], 'REVIEW')
                        transaction.set_rollback(True)
            if not full:
                from orders.precise_addon_store_funding import TERMS

                with transaction.atomic():
                    OrderAddonPayment.objects.filter(pk=second.pk).update(benefit_terms={**second.benefit_terms, TERMS: 'invalid'})
                    self.assertNotEqual(self.admin.post(replays[0][0], {}, format='json').data['code'], 0)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    transaction.set_rollback(True)
            return order, payment_replays, replays

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False)
    def _exercise_mixed_addon_order_funding(self, *, refund=None, allocate_before_refund=True, cash_tail=False):
        from console.serializers import AdminOrderSerializer
        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.platform_service_fee_period import fee_period
        from orders.tests.factories import make_service
        from users.receipt_usage_sources import verify_allocations_for_read

        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 30 if refund else 10}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, _ = self.prepare_wallets()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['report:view', 'report:audit', 'support:edit', 'order:settle']
            if cash_tail:
                role.permissions += ['wallet:adjust', 'escort:view', 'escort:deposit_topup']
            role.save(update_fields=['permissions'])
            if cash_tail:
                profile = self.provider.escort_profile
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_paid'])
                self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': profile.effective_deposit_required, 'reason': '隔离实缴押金',
                    'reference': 'ADDON-OWN-FUNDING-CASH-TAIL', 'client_request_id': str(uuid4()),
                }, format='json'))
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
            })
            game = GameCategory.objects.create(name='隔离加购本金缺口')
            self.service.game_category = game
            self.service.price = 10 if cash_tail else 150
            self.service.commission_rate = 7
            self.service.commission_override = True
            self.service.save(update_fields=['game_category', 'price', 'commission_rate', 'commission_override'])
            self.provider.escort_profile.service_items.add(self.service)
            addon = make_service(name='隔离加购补资项目', game_category=game, is_addon=True)
            configuration = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
                enabled=True, condition_mode='NONE', version=1)
            addon_price = 1500 if refund == 'full' else 1000
            ServiceAddonPriceOption.objects.create(configuration=configuration, unit='HOUR', price=addon_price // 10)
            main = test_service_funding_api.ServiceFundingApiTest.payload(self, client_request_id=str(uuid4()),
                expected_amount=self.service.price * 10, coin_units_per_coin=100, gift_balance_amount=0,
                compensation_balance_amount=0)
            order_id = self.ok(self.boss.post('/api/orders/create/', main, format='json'))['id']
            order = Order.objects.get(pk=order_id)
            self.assertEqual(order.precise_settlement.shares.get().provider_income, 93 if cash_tail else 1395)
            player = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            order_url = f'/api/orders/orders/{order_id}/'
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            addon_url = order_url + 'addons/'
            intent = self.ok(self.boss.post(addon_url + 'intents/', {
                'addon_id': addon.pk, 'provider_account_id': self.provider.pk,
                'unit': 'HOUR', 'quantity': 1, 'configuration_version': 1, 'request_id': str(uuid4()),
                'expected_amount': addon_price, 'coin_units_per_coin': 100,
                'gift_balance_amount': {None: 100, 'partial': 300, 'full': 200}[refund],
                'compensation_balance_amount': 100,
            }, format='json'))
            self.assertTrue(intent['payment_available'], intent)
            payment_url = f'{addon_url}intents/{intent["id"]}/pay/'
            paid = self.ok(self.boss.post(payment_url, {}, format='json'))
            payment = OrderAddonPayment.objects.get(pk=paid['payment_id'])
            self.assertEqual((payment.buyer_transaction.amount, payment.buyer_transaction.coin_units_per_coin), (-addon_price, 100))
            self.assertEqual(self.ok(self.boss.post(payment_url, {}, format='json')), paid)

            original_gap = 188 if cash_tail else {None: 25, 'partial': 225, 'full': 90}[refund]
            funding_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            if not refund:
                before = self.ok(self.client.get(funding_url, **auth))
                self.assertEqual((before['required_units'], before['allocated_units'], before['coin_units_per_coin']), (25, 0, 100))
                queue = self.ok(self.client.get(f'/api/admin/platform/points-funding/xinan/orders?after_id={order_id - 1}&limit=1', **auth))
                self.assertEqual([(row['order_id'], row['remaining_units'], row['coin_units_per_coin'])
                                  for row in queue['list']], [(order_id, 25, 100)])
            allocation = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': original_gap if refund else 24,
                          'coin_units_per_coin': 100}
            retained = {None: 25, 'partial': 125, 'full': 0}[refund]
            if refund:
                allocated_before = original_gap if allocate_before_refund else 0
                if allocated_before:
                    funded = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
                key = str(uuid4())
                case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '部分加购尚未履行', 'client_request_id': key,
                    'affected_provider_account_ids': [self.provider.pk], 'affected_segment_ids': [payment.intent.segment_id],
                }, format='json'))
                proposals = f'/api/admin/orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
                returned = addon_price if refund == 'full' else 700
                proposal = self.ok(self.admin.post(proposals, {'case_id': case['id'], 'case_request_id': key,
                    'request_id': str(uuid4()), 'create_only': True, 'amount_raw': returned, 'coin_units_per_coin': 100,
                    'explanation': '按原加购资金退回',
                }, format='json'))
                decision_url = f'{addon_url}payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                self.ok(self.boss.post(decision_url, {'accepted': True}, format='json'))
                consent = {'accepted': True}
                if cash_tail:
                    consent['cash_deposit_consent_token'] = self.ok(player.get(decision_url))['cash_deposit_consent_token']
                    self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                        'amount': 11, 'coin_units_per_coin': 100, 'remark': '隔离本人可用余额',
                        'client_request_id': str(uuid4()),
                    }, format='json'))
                self.ok(player.post(decision_url, consent, format='json'))
                execute = f'{proposals}{proposal["id"]}/execute/'
                if refund == 'partial' and allocate_before_refund:
                    buyer_balance = Wallet.objects.get(pk=self.wallet.pk).balance
                    with patch('users.receipt_usage_ledger.append_locked', side_effect=ValidationError('隔离到账释放失败')):
                        self.assertNotEqual(self.admin.post(execute, {}, format='json').data['code'], 0)
                    self.assertFalse(payment.refund_records.exists())
                    self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, buyer_balance)
                executed = self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt']
                record = payment.refund_records.get(pk=executed['refund_id'])
                release = record.funding_release_run
                self.assertEqual(record.buyer_transaction.amount, returned)
                self.assertEqual((release.allocated_before, release.required_amount, release.released_amount),
                                 (allocated_before, retained, max(allocated_before - retained, 0)))
                self.assertEqual(list(payment.allocations.order_by('kind').values_list('kind', 'refunded_amount')),
                                 [('COMPENSATION', 100), ('GIFT', 200), ('PREPAID', 1200)] if refund == 'full'
                                 else [('COMPENSATION', 0), ('GIFT', 100), ('PREPAID', 600)])
                if refund == 'full':
                    terms = record.proposal.precise_pending_plan
                    self.assertEqual((terms['addon_pending_deduction'], terms['main_pending_deduction']),
                                     (1395, 93 if cash_tail else 105))
                if cash_tail:
                    self.assertEqual(record.provider_transaction.amount, -11)
                    self.assertEqual(record.deposit_deficits.get().amount_hundredths, 1)
                self.ok(self.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '已按原支付退款'}, format='json'))
                self.assertEqual(self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt'], executed)

            self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            report = ProviderReport.objects.get(order_id=order_id)
            report_url = f'/api/wallet/reports/{report.pk}/'
            self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(player.post(report_url + 'submit/', {}, format='json'))
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))

            expected_allocations = [(original_gap, 100)]
            if not refund:
                self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                self.assertFalse(order.platform_service_fees.exists())
                allocation = {**allocation, 'request_id': str(uuid4()), 'amount': 1}
                funded = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
                expected_allocations = [(24, 100), (1, 100)]
            elif not allocate_before_refund:
                self.assertNotEqual(self.client.post(allocation_url, allocation, format='json', **auth).data['code'], 0)
                allocation = {**allocation, 'request_id': str(uuid4()), 'amount': retained}
                funded = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
                expected_allocations = [(retained, 100)]
            self.assertTrue(process_order(order_id))
            self.assertEqual(self.ok(self.client.post(allocation_url, allocation, format='json', **auth)), funded)
            self.assertFalse(process_order(order_id))
            self.assertEqual(list(order.service_funding_allocations.order_by('pk').values_list('amount', 'coin_units_per_coin')),
                             expected_allocations)
            self.assertEqual(list(order.transactions.filter(tx_type='INCOME').order_by('pk').values_list('amount', flat=True)),
                             [] if cash_tail else {None: [1395, 930], 'partial': [1395, 230], 'full': [1290]}[refund])
            self.assertEqual(list(order.transactions.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True)),
                             [100, 12] if cash_tail else [210] if refund == 'full' else [])
            self.assertEqual(dict(order.platform_service_fees.values_list('payment_id', 'fee_coin_hundredths')),
                             {order.precise_settlement.payment_id: 1 if cash_tail else 15,
                              payment.buyer_transaction_id: {None: 10, 'partial': 3, 'full': 0}[refund]})
            order.refresh_from_db()
            month = timezone.localdate(order.settled_at).replace(day=1)
            self.assertEqual(fee_period(month)['status'], 'VERIFIED')
            self.assertEqual(AdminOrderSerializer(order).data['precise_income']['settlement_store_funding'], retained)
            balance = self.ok(self.client.get(funding_url, **auth))
            self.assertEqual((balance['required_units'], balance['allocated_units'], balance['remaining_units']), (retained, retained, 0))
            receipt = order.service_funding_allocations.first().receipt
            state = verify_allocations_for_read(receipt)
            self.assertEqual(receipt_usage_ledger.available_coin_hundredths(receipt, state), receipt.amount * 10 - retained)
            if refund and allocate_before_refund:
                with transaction.atomic():
                    Transaction.objects.filter(pk=order.precise_settlement.payment_id).update(status='FAILED')
                    self.assertNotEqual(self.client.post(allocation_url, allocation, format='json', **auth).data['code'], 0)
                    self.assertNotEqual(self.admin.post(execute, {}, format='json').data['code'], 0)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    self.assertEqual(fee_period(month)['status'], 'REVIEW')
                    transaction.set_rollback(True)

    @override_settings(ADDON_PAYMENT_INTERNAL_TESTING=False, ADDON_SETTLEMENT_INTERNAL_TESTING=False,
                       ADDON_REFUND_EXECUTION_INTERNAL_TESTING=False, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
                       REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def _exercise_funded_mixed_addon_refund(self, *, partial, two_rounds=False, additional_funding=False,
                                          skip_refund=False, small_refund=False):
        from console.roi_period import period_revenue, service_payment_cost
        from orders.models import GameCategory, OrderAddonPayment, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.tests.factories import make_service
        from orders.points_funding_release import receipt_points_used_locked
        from orders.platform_service_fee_period import fee_period
        from wallet.settlement_display import order_settlement_status

        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 30 if additional_funding else 20 if partial else 7}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, shop = self.prepare_discount()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['support:edit', 'wallet:adjust', 'escort:view', 'escort:deposit_topup',
                                 'order:settle', 'report:view', 'report:audit']
            role.save(update_fields=['permissions'])
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
            })
            profile = self.provider.escort_profile
            profile.deposit_paid = 0
            profile.save(update_fields=['deposit_paid'])
            self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': profile.effective_deposit_required, 'reason': '隔离实缴押金',
                'reference': 'FUNDED-ADDON-DEP', 'client_request_id': str(uuid4()),
            }, format='json'))
            game = GameCategory.objects.create(name='隔离补资加购')
            self.service.game_category = game
            self.service.save(update_fields=['game_category'])
            profile.service_items.add(self.service)
            addon = make_service(name='隔离补资加购项目', game_category=game, is_addon=True)
            configuration = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
                enabled=True, condition_mode='NONE', version=1)
            ServiceAddonPriceOption.objects.create(configuration=configuration, unit='HOUR', price=3000)
            required = 165 if partial else 65
            if partial:
                self.ok(self.admin.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
                    'amount': 100, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                    'remark': '隔离原主单赠送资金', 'client_request_id': str(uuid4()),
                }, format='json'))
            order_id = self.create_discount_order(funding_required=required, gift=500 if partial else 400)
            allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
            auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
            allocation = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': required, 'coin_units_per_coin': 100}
            main_allocation = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
            gift = 5100 if additional_funding else 100
            for kind, amount in (('PREPAID', 29900 - gift), ('GIFT', gift), ('COMPENSATION', 100)):
                self.ok(self.admin.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
                    'amount': amount, 'coin_units_per_coin': 100, 'balance_kind': kind,
                    'remark': '隔离加购资金', 'client_request_id': str(uuid4()),
                }, format='json'))
            player = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            order_url = f'/api/orders/orders/{order_id}/'
            self.ok(player.post(order_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            addon_url = order_url + 'addons/'
            selection = {'addon_id': addon.pk, 'provider_account_id': self.provider.pk,
                         'unit': 'HOUR', 'quantity': 1, 'configuration_version': 1}
            intent = self.ok(self.boss.post(addon_url + 'intents/', {**selection,
                'request_id': str(uuid4()), 'expected_amount': 30000, 'coin_units_per_coin': 100,
                'gift_balance_amount': gift, 'compensation_balance_amount': 100,
            }, format='json'))
            self.assertTrue(intent['payment_available'], intent)
            if not partial:
                with transaction.atomic():
                    OrderPointsFundingAction.objects.filter(allocation__service_order_id=order_id).update(result={})
                    pending = self.ok(self.boss.get(addon_url + 'intents/'))['items'][0]
                    self.assertFalse(pending['payment_available'])
                    self.assertNotEqual(self.boss.post(f'{addon_url}intents/{intent["id"]}/pay/', {}, format='json').data['code'], 0)
                    self.assertFalse(OrderAddonPayment.objects.filter(intent_id=intent['id']).exists())
                    transaction.set_rollback(True)
            purchased = self.ok(self.boss.post(f'{addon_url}intents/{intent["id"]}/pay/', {}, format='json'))
            payment = OrderAddonPayment.objects.get(pk=purchased['payment_id'])
            if additional_funding:
                purchase_url = f'{addon_url}intents/{intent["id"]}/pay/'
                self.assertEqual(self.ok(self.boss.post(purchase_url, {}, format='json')), purchased)
                with self.subTest(evidence='original discount signature'), transaction.atomic():
                    plan = payment.intent.order.precise_settlement
                    type(plan).objects.filter(pk=plan.pk).update(discount_terms={**plan.discount_terms, 'signature': 'invalid'})
                    self.assertNotEqual(self.boss.post(purchase_url, {}, format='json').data['code'], 0)
                    transaction.set_rollback(True)
                self.assertEqual(payment.buyer_transaction.amount, -30000)
                service_order = payment.intent.order
                main_paid_at = service_order.precise_settlement.payment.created_at
                with self.subTest(evidence='operating cost through original funding only'):
                    costs = service_payment_cost(service_order, main_paid_at, payment.paid_at)
                    self.assertEqual(costs, {'provider': 4565, 'referral': 0, 'coin_units_per_coin': 100,
                                             'gift_compensation': 80 if partial else 70})
                    revenue = period_revenue(main_paid_at, payment.paid_at)
                    self.assertEqual((revenue['net_units'], revenue['invalid_order_ids']), (520, []))
                with self.subTest(evidence='operating cost through add-on payment'):
                    costs = service_payment_cost(service_order, main_paid_at, payment.paid_at + timedelta(microseconds=1))
                    self.assertEqual(costs, {'provider': 29465, 'referral': 0, 'coin_units_per_coin': 100,
                                             'gift_compensation': 600 if partial else 590})
                funding_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
                facts = self.ok(self.client.get(funding_url, **auth))
                self.assertEqual((facts['required_units'], facts['allocated_units'], facts['remaining_units']),
                                 (required + 100, required, 100))
                self.assertEqual(self.ok(self.client.post(allocation_url, allocation, format='json', **auth)), main_allocation)
                extra = {**allocation, 'request_id': str(uuid4()), 'amount': 101}
                self.assertNotEqual(self.client.post(allocation_url, extra, format='json', **auth).data['code'], 0)
                extra = {**allocation, 'request_id': str(uuid4()), 'amount': 99}
                posted = self.ok(self.client.post(allocation_url, extra, format='json', **auth))
                self.assertEqual(self.ok(self.client.post(allocation_url, extra, format='json', **auth)), posted)
                order = Order.objects.get(pk=order_id)
                if skip_refund:
                    self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
                    report = ProviderReport.objects.get(order_id=order_id)
                    report_url = f'/api/wallet/reports/{report.pk}/'
                    self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
                    self.ok(player.post(report_url + 'submit/', {}, format='json'))
                    self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
                    self.assertFalse(process_order(order_id))
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    self.assertFalse(order.platform_service_fees.exists())
                extra = {**allocation, 'request_id': str(uuid4()), 'amount': 1}
                last = self.ok(self.client.post(allocation_url, extra, format='json', **auth))
                if skip_refund:
                    self.assertTrue(process_order(order_id))
                    self.assertFalse(process_order(order_id))
                    self.assertEqual(self.ok(self.client.post(allocation_url, extra, format='json', **auth)), last)
                    order.refresh_from_db()
                    self.assertIsNotNone(order.settled_at)
                    self.assertEqual(payment.settlements.get().income_transaction.amount, 24900)
                    self.assertEqual(order.precise_settlement.shares.get().income_transaction.amount, 4565)
                    self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                    self.assertEqual(list(order.platform_service_fees.order_by('payment_id').values_list('fee_coin_hundredths', flat=True)),
                                     [55, 300])
                    with transaction.atomic():
                        self.assertEqual(receipt_points_used_locked(order.service_funding_allocations.first().receipt), 165)
                    month = timezone.localdate(order.settled_at).replace(day=1)
                    self.assertEqual(fee_period(month)['net_coin_hundredths'], 355)
                    with transaction.atomic():
                        original = order.service_funding_allocations.first()
                        order.service_funding_allocations.filter(pk=original.pk).update(
                            created_at=payment.paid_at + timedelta(microseconds=1))
                        self.assertEqual(fee_period(month)['status'], 'REVIEW')
                        transaction.set_rollback(True)
                    operation_id = order.service_funding_allocations.first().request_key.removeprefix('points:')
                    with transaction.atomic(using='default'):
                        PlatformPointsFundingOperation.objects.using('default').filter(pk=operation_id).update(
                            completed_at=payment.paid_at + timedelta(microseconds=1))
                        self.assertEqual(fee_period(month)['status'], 'REVIEW')
                        transaction.set_rollback(True, using='default')
                    return
            proposals = f'/api/admin/orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
            before = required + (100 if additional_funding else 0)
            rounds = [(25000, 65)] if partial else [(30000, 0)]
            if small_refund:
                rounds = [(100, before)]
            elif two_rounds:
                rounds.append((100, 0))
            replays = []
            for returned, remaining in rounds:
                key = str(uuid4())
                case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '加购未履行', 'client_request_id': key,
                    'affected_provider_account_ids': [self.provider.pk], 'affected_segment_ids': [payment.intent.segment_id],
                }, format='json'))
                proposal = self.ok(self.admin.post(proposals, {'case_id': case['id'], 'case_request_id': key,
                    'request_id': str(uuid4()), 'create_only': True, 'amount_raw': returned, 'coin_units_per_coin': 100,
                    'explanation': '按原加购资金退款',
                }, format='json'))
                decision_url = f'{addon_url}payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                self.ok(self.boss.post(decision_url, {'accepted': True}, format='json'))
                seller_accept = {'accepted': True}
                if not partial:
                    seller_accept['cash_deposit_consent_token'] = self.ok(player.get(decision_url))['cash_deposit_consent_token']
                    self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                        'amount': 534, 'coin_units_per_coin': 100, 'remark': '隔离本人可用余额', 'client_request_id': str(uuid4()),
                    }, format='json'))
                self.ok(player.post(decision_url, seller_accept, format='json'))
                execute = f'{proposals}{proposal["id"]}/execute/'
                result = self.ok(self.admin.post(execute, {}, format='json'))['execution_receipt']
                refund = payment.refund_records.get(pk=result['refund_id'])
                self.assertEqual(refund.buyer_transaction.amount, returned)
                if partial:
                    self.assertIsNone(refund.provider_transaction_id)
                    self.assertFalse(refund.deposit_deficits.exists())
                else:
                    self.assertEqual((refund.provider_transaction.amount, refund.deposit_deficits.get().amount_hundredths), (-534, 1))
                release = refund.funding_release_run
                self.assertEqual((release.allocated_before, release.required_amount, release.released_amount),
                                 (before, remaining, before - remaining))
                with transaction.atomic():
                    receipt = payment.intent.order.service_funding_allocations.first().receipt
                    self.assertEqual(receipt_points_used_locked(receipt), remaining)
                before = remaining
                replays.append((execute, result))
                self.ok(self.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '按原号退清'}, format='json'))
            for path, result in replays:
                self.assertEqual(self.ok(self.admin.post(path, {}, format='json'))['execution_receipt'], result)
            if small_refund:
                self.assertIsNone(refund.proposal.precise_pending_plan)
                costs = service_payment_cost(service_order, main_paid_at, timezone.now() + timedelta(seconds=1))
                self.assertEqual(costs, {'provider': 29365, 'referral': 0, 'coin_units_per_coin': 100,
                                         'gift_compensation': 600})
                return
            if additional_funding:
                with self.subTest(evidence='operating cost after actual refunds'):
                    end = timezone.now() + timedelta(seconds=1)
                    costs = service_payment_cost(service_order, main_paid_at, end)
                    self.assertEqual(costs, {'provider': 4365 if partial else -535, 'referral': 0,
                                             'coin_units_per_coin': 100, 'gift_compensation': 570 if partial else 70})
                    revenue = period_revenue(main_paid_at, end)
                    self.assertEqual((revenue['net_units'], revenue['invalid_order_ids']), (1010 if partial else 520, []))
            self.ok(player.post(order_url + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            report = ProviderReport.objects.get(order_id=order_id)
            report_url = f'/api/wallet/reports/{report.pk}/'
            self.ok(player.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(player.post(report_url + 'submit/', {}, format='json'))
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            self.assertTrue(process_order(order_id))
            order = Order.objects.get(pk=order_id)
            seller_income, main_shop, addon_shop, addon_fee = 0, 4500, 535, 0
            if two_rounds:
                seller_income, main_shop, addon_shop, addon_fee = 4365, 35, 4700, 49
            elif partial:
                seller_income, main_shop, addon_shop, addon_fee = 4465, 0, 4800, 50
            if partial and additional_funding:
                addon_shop = 0
            self.assertEqual(order.precise_settlement.finalized_addon_shop_income, main_shop)
            shop_credit = payment.settlements.get().shop_income_transaction
            self.assertEqual(shop_credit.amount if shop_credit else 0, addon_shop)
            self.assertEqual(list(order.transactions.filter(tx_type='INCOME').values_list('amount', flat=True)),
                             [seller_income] if seller_income else [])
            self.assertEqual(list(order.platform_service_fees.order_by('payment_id').values_list('fee_coin_hundredths', 'review_reason')),
                             [(55, ''), (addon_fee, '')])
            month = timezone.localdate(order.settled_at).replace(day=1)
            self.assertEqual(fee_period(month)['status'], 'VERIFIED')
            with transaction.atomic():
                release.releases.filter(amount__gt=1).update(amount=F('amount') - 1)
                self.assertNotEqual(self.admin.post(execute, {}, format='json').data['code'], 0)
                for party in (self.boss, player):
                    self.assertNotEqual(party.get(decision_url).data['code'], 0)
                receipt_url = f'{proposals}{proposal["id"]}/execution-receipt/'
                self.assertIsNone(self.ok(self.admin.get(receipt_url))['execution_receipt'])
                self.assertEqual(order_settlement_status(Order.objects.get(pk=order_id)), 'REVIEW')
                self.assertEqual(fee_period(month)['status'], 'REVIEW')
                transaction.set_rollback(True)
        with store_context(self.first):
            self.assertFalse(type(release).objects.filter(refund_id=refund.pk).exists())

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_completed_order_keeps_timely_original_case_after_the_deadline(self):
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 7}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, shop = self.prepare_discount()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['support:edit', 'order:settle', 'report:view', 'report:audit', 'order:platform_fee_view']
            role.save(update_fields=['permissions'])
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 1, "income_freeze_hours": 0, "version": 1}',
            })
            order_id = self.create_discount_order()
            allocation = {'request_id': str(uuid4()), 'order_id': order_id,
                          'amount': 65, 'coin_units_per_coin': 100}
            self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
            order_url = f'/api/orders/orders/{order_id}/'
            staff_detail = f'/api/admin/orders/{order_id}/'
            staff_open = '/api/admin/aftersales/open-negotiation/'
            opening = {'reason': '原服务尚需核对', 'client_request_id': str(uuid4())}
            staff_scope = {'order_id': order_id, 'affected_provider_account_ids': [self.provider.pk]}
            player = APIClient(HTTP_HOST='xa.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            report = self.complete_and_approve(order_url, order_id, player)
            order = Order.objects.get(pk=order_id)
            approved_at = report.audited_at
            deadline = order.completed_at + timedelta(hours=1)
            self.assertTrue(self.ok(self.boss.get(order_url))['can_aftersale'])
            self.assertTrue(self.ok(self.admin.get(staff_detail))['can_open_completed_negotiation'])
            role.permissions.remove('support:edit')
            role.save(update_fields=['permissions'])
            self.assertFalse(self.ok(self.admin.get(staff_detail))['can_open_completed_negotiation'])
            role.permissions.append('support:edit')
            role.save(update_fields=['permissions'])
            with mysql_settlement_time(deadline), patch('django.utils.timezone.now',
                                                       return_value=deadline - timedelta(seconds=1)):
                self.assertFalse(self.ok(self.boss.get(order_url))['can_aftersale'])
                self.assertFalse(self.ok(self.admin.get(staff_detail))['can_open_completed_negotiation'])
                rejected = self.boss.post(order_url + 'aftersale/', opening, format='json')
                self.assertEqual(rejected.status_code, 400, rejected.data)
                rejected = self.admin.post(staff_open, {**opening, **staff_scope}, format='json')
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.ok(self.boss.post('/api/orders/evaluate/', {
                    'order_id': order_id, 'provider_account_id': self.provider.pk,
                    'score': 2, 'skill_score': 5, 'attitude_score': 5, 'communication_score': 5,
                }, format='json'))
                evaluation = Evaluation.objects.get(order=order)
                self.assertEqual((evaluation.low_rating_aftersale_state, evaluation.low_rating_aftersale_id),
                                 ('EXPIRED', None))
            self.assertFalse(order.aftersales.exists())
            own = self.ok(self.boss.post(order_url + 'aftersale/', opening, format='json'))
            self.assertFalse(self.ok(self.admin.get(staff_detail))['can_open_completed_negotiation'])
            self.assertEqual(own['affected_provider_account_ids'], [self.provider.pk])
            self.assertTrue(own['completed_followup_supported'])
            self.assertNotIn(OPENING_KEY, own['history'][-1])
            with transaction.atomic():
                saved = order.aftersales.get()
                order.aftersales.update(history=[*saved.history[:-1], {**saved.history[-1], OPENING_KEY: 'invalid'}])
                rejected = self.boss.post(order_url + 'aftersale/', opening, format='json')
                self.assertEqual(rejected.status_code, 409, rejected.data)
                transaction.set_rollback(True)
            self.ok(self.admin.post(f'/api/admin/aftersales/{own["id"]}/resolve/',
                                    {'resolution': '客服已沟通，原轮次未退款'}, format='json'))
            original = {**opening, **staff_scope, 'client_request_id': str(uuid4())}
            case = self.ok(self.admin.post(staff_open, original, format='json'))
            saved = order.aftersales.get()
            self.assertLess(order.completed_at, saved.created_at)
            self.assertLess(saved.created_at, deadline)
            path = f'/api/admin/aftersales/{case["id"]}/'
            terms = {'refund_units': 500, 'coin_units_per_coin': 100}
            late = deadline + timedelta(seconds=20)
            refund_time = OrderRefund._meta.get_field('created_at')
            # This model captures timezone.now when declared, unlike auto_now_add fields.
            with mysql_settlement_time(late), patch.object(refund_time, '_get_default', return_value=late):
                self.assertEqual(self.ok(self.admin.post(staff_open, original, format='json')), case)
                self.assertFalse(process_order(order_id))
                damaged_history = [*saved.history[:-1], {**saved.history[-1], OPENING_KEY: 'invalid'}]
                order.aftersales.update(history=damaged_history)
                rejected = self.admin.post(staff_open, original, format='json')
                self.assertEqual(rejected.status_code, 409, rejected.data)
                rejected = self.admin.get(path + 'negotiation-preview/', terms)
                self.assertEqual(rejected.status_code, 400, rejected.data)
                order.aftersales.update(history=saved.history)
                quote = self.ok(self.admin.get(path + 'negotiation-preview/', terms))
                self.assertEqual(quote['provider_terms'][0]['retained_units'], 4065)
                proposal = self.ok(self.admin.post(path + 'negotiation-proposal/', {
                    **terms, 'request_id': str(uuid4()), 'expected_version': 0, 'explanation': '双方确认退本金',
                    'provider_terms': [{'account_id': self.provider.pk, 'retained_units': 4065}],
                }, format='json'))
                for participant in (self.boss, player):
                    self.ok(participant.post(order_url + 'negotiation-proposal/',
                        {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
                execution = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
                receipt = self.ok(self.admin.post(path + 'negotiation-execution/', execution, format='json'))
                self.assertEqual(self.ok(self.admin.get(path + 'negotiation-execution/', execution)), receipt)
                self.assertGreater(OrderRefund.objects.get(order=order).created_at, deadline)
            with mysql_settlement_time(late + timedelta(seconds=1)):
                self.assertTrue(process_order(order_id))
                fee_url = f'/api/admin/orders/{order_id}/platform-service-fee/'
                self.assertEqual(self.ok(self.admin.get(fee_url))['status'], 'ACCRUED')
                self.assertEqual(self.ok(self.admin.get(path + 'negotiation-execution/', execution)), receipt)
                saved.refresh_from_db()
                order.aftersales.update(history=[entry if OPENING_KEY not in entry else {**entry, OPENING_KEY: 'invalid'}
                                                 for entry in saved.history])
                self.assertEqual(self.ok(self.admin.get(fee_url))['status'], 'REVIEW')
            order.refresh_from_db()
            provider_wallet.refresh_from_db()
            shop.refresh_from_db()
            self.wallet.refresh_from_db()
            report.refresh_from_db()
            self.assertEqual((order.completed_at + timedelta(hours=1), report.audited_at), (deadline, approved_at))
            self.assertEqual((self.wallet.balance, provider_wallet.balance, shop.balance), (12300, 4065, 0))
            self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'refunded_amount')),
                             [('PREPAID', 500), ('GIFT', 0), ('COMPENSATION', 0)])
            self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 50)
            self.assertFalse(OrderPreciseFundingRelease.objects.exists())

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_timely_principal_refund_retains_only_the_original_shortfall(self):
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 7}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            provider_wallet, shop = self.prepare_discount()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['support:edit', 'report:view', 'report:audit', 'order:platform_fee_view']
            role.save(update_fields=['permissions'])
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
            })
            order_id = self.create_discount_order()
            order = Order.objects.get(pk=order_id)
            buyer_url = f'/api/orders/orders/{order_id}/'
            player = APIClient(HTTP_HOST='xa.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            first = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': 24, 'coin_units_per_coin': 100}
            create_audit = PlatformAuditEvent.objects.create

            def lose_completion(**fields):
                if fields['action'] == 'points_funding.allocate_completed':
                    raise DatabaseError('隔离用例补资完成未提交')
                return create_audit(**fields)

            with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=lose_completion):
                reserved = self.client.post(allocation_url, first, format='json', **auth)
            self.assertEqual(reserved.data['errorCode'], 'POINTS_FUNDING_UNCERTAIN')
            self.ok(player.post(buyer_url + 'start/', {'entry_image': screenshot()}, format='multipart'))
            case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order_id, 'affected_provider_account_ids': [self.provider.pk],
                'reason': '隔离用例开工后协商退款', 'client_request_id': str(uuid4()),
            }, format='json'))
            aftersale = f'/api/admin/aftersales/{case["id"]}/'
            terms = {'refund_units': 500, 'coin_units_per_coin': 100}
            preview = self.ok(self.admin.get(aftersale + 'negotiation-preview/', terms))
            provider = preview['provider_terms'][0]
            self.assertEqual((provider['original_income_units'], provider['retained_units']), (4565, 4065))
            proposal = self.ok(self.admin.post(aftersale + 'negotiation-proposal/', {
                **terms, 'request_id': str(uuid4()), 'expected_version': 0, 'explanation': '已确认原本金返还',
                'provider_terms': [{'account_id': self.provider.pk, 'retained_units': 4065}],
            }, format='json'))
            for participant in (self.boss, player):
                self.ok(participant.post(buyer_url + 'negotiation-proposal/',
                    {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
            request = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
            original_op = PlatformPointsFundingOperation.objects.get(request_id=first['request_id'])
            original_query = PlatformPointsFundingOperation.objects.filter(pk=original_op.pk)
            original_query.update(payload_digest='0' * 64)
            try:
                damaged_source = self.admin.post(aftersale + 'negotiation-execution/', request, format='json')
                self.assertNotEqual(damaged_source.data['code'], 0, damaged_source.data)
                self.assertFalse(order.refund_records.exists())
                self.wallet.refresh_from_db()
                self.assertEqual(self.wallet.balance, 11800)
            finally:
                original_query.update(payload_digest=original_op.payload_digest)
            execution = self.ok(self.admin.post(aftersale + 'negotiation-execution/', request, format='json'))
            self.assertEqual(self.ok(self.admin.post(aftersale + 'negotiation-execution/', request, format='json')), execution)
            status_path = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            self.assertEqual(self.client.get(status_path, **auth).data['errorCode'], 'POINTS_FUNDING_REVIEW')
            original = self.ok(self.client.post(allocation_url, first, format='json', **auth))
            self.wallet.refresh_from_db()
            self.coupon.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.coupon.order_id, self.coupon.status), (12300, order_id, 'USED'))
            self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'refunded_amount')),
                             [('PREPAID', 500), ('GIFT', 0), ('COMPENSATION', 0)])
            report = ProviderReport.objects.get(order=order)
            report_url = f'/api/wallet/reports/{report.pk}/'
            for kind in ('COMPLETION', 'RESULT'):
                self.ok(player.post(report_url + 'images/', {'kind': kind, 'image': screenshot()}, format='multipart'))
            self.ok(player.post(report_url + 'submit/', {}, format='json'))
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            self.assertFalse(process_order(order_id))
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            self.assertFalse(OrderPreciseFundingRelease.objects.exists())
            self.assertFalse(order.platform_service_fees.exists())
            self.assertFalse(PointLedger.objects.filter(order=order, kind='CONSUMPTION').exists())
            self.assertTrue(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
            before = self.ok(self.client.get(status_path, **auth))
            self.assertEqual((before['required_units'], before['allocated_units'], before['remaining_units']), (65, 24, 41))
            final = {**first, 'request_id': str(uuid4()), 'amount': 41}
            with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=lose_completion):
                pending = self.client.post(allocation_url, final, format='json', **auth)
            self.assertEqual(pending.data['errorCode'], 'POINTS_FUNDING_UNCERTAIN')
            with self.assertRaises(SettlementError):
                process_order(order_id)
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            self.assertFalse(order.platform_service_fees.exists())
            self.assertFalse(PointLedger.objects.filter(order=order, kind='CONSUMPTION').exists())
            funded = self.ok(self.client.post(allocation_url, final, format='json', **auth))
            self.assertTrue(process_order(order_id))
            self.assertEqual(self.ok(self.client.post(allocation_url, first, format='json', **auth)), original)
            self.assertEqual(self.ok(self.admin.get(aftersale + 'negotiation-execution/', request)), execution)
            provider_wallet.refresh_from_db()
            shop.refresh_from_db()
            self.assertEqual((provider_wallet.balance, shop.balance), (4065, 0))
            self.assertEqual(PointLedger.objects.get(order=order, kind='CONSUMPTION').amount, 600)
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                              fee.fee_coin_hundredths), (5500, 5000, 50))
            self.assertEqual(order.refund_records.count(), 1)
            self.assertFalse(OrderPreciseFundingRelease.objects.exists())
            PlatformPointsFundingOperation.objects.filter(pk=funded['operation_id']).update(payload_digest='0' * 64)
            changed = self.admin.get(f'/api/admin/orders/{order_id}/platform-service-fee/')
            self.assertEqual(self.ok(changed)['status'], 'REVIEW')

    def test_prestart_full_refund_releases_exact_funding_for_another_order(self):
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 7}))['claim_id']
        other_claim = self.ok(self.post('xinan', {**self.data, 'amount': 3, 'request_id': str(uuid4()),
                                                 'external_reference': 'PRECISE-FUNDING-2'}))['claim_id']
        for registered in (claim, other_claim):
            self.ok(self.action(registered, 'verify', {'request_id': str(uuid4())}))
        url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        other_url = url.replace(claim, other_claim)
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with store_context(self.second):
            self.prepare_discount()
            order_id = self.create_discount_order()
        payload = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': 24, 'coin_units_per_coin': 100}
        last = {**payload, 'request_id': str(uuid4()), 'amount': 41}
        first = self.ok(self.client.post(other_url, payload, format='json', **auth))
        final = self.ok(self.client.post(url, last, format='json', **auth))
        reconciliation_url = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'

        def receipt_for(reconciliation, claim_id):
            return next(row['receipt'] for row in reconciliation['claims'] if row['claim_id'] == claim_id)

        allocate_outside_store = self.client.post(url.replace('xinan', 'shenglang'), payload, format='json', **auth)
        self.assertEqual(allocate_outside_store.data['errorCode'], 'REPAYMENT_NOT_FOUND')
        with store_context(self.second):
            path = f'/api/admin/orders/{order_id}'
            plan = self.ok(self.admin.get(path + '/refund-preview/', {'coin_units_per_coin': 100, 'refund_amount': 5200}))
            self.assertTrue(plan['eligible'], plan)
            refund = {'coin_units_per_coin': 100, 'plan_token': plan['plan_token'],
                      'reason': '开工前原构成全退', 'client_request_id': str(uuid4())}
            append = receipt_usage_ledger.append_locked

            def fail_second_release(*args, **kwargs):
                if kwargs['kind'] == 'RELEASE_100' and kwargs['amount'] == 41:
                    raise ValidationError('隔离用例第二笔释放异常')
                return append(*args, **kwargs)

            with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_second_release):
                failed = self.admin.post(path + '/refund/', refund, format='json')
            self.assertNotEqual(failed.data['code'], 0)
            order = Order.objects.get(pk=order_id)
            self.wallet.refresh_from_db()
            self.coupon.refresh_from_db()
            self.assertEqual((order.status, self.wallet.balance, self.coupon.status), ('GRABBED', 11800, 'USED'))
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(OrderPreciseFundingRelease.objects.exists())
            self.ok(self.admin.post(path + '/refund/', refund, format='json'))
            self.ok(self.admin.post(path + '/refund/', refund, format='json'))
            order = Order.objects.get(pk=order_id)
            self.coupon.refresh_from_db()
            self.wallet.refresh_from_db()
            self.assertEqual((order.status, order.payment_status, self.wallet.balance, self.coupon.status),
                             ('CANCELLED', 'REFUNDED', 17000, 'UNUSED'))
            self.assertEqual(list(order.funding_allocations.values_list('kind', 'refunded_amount')),
                             [('PREPAID', 4500), ('GIFT', 400), ('COMPENSATION', 300)])
            self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                             [('PAY', -5200), ('REFUND', 5200)])
            self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 0)
            self.assertEqual(list(OrderPreciseFundingRelease.objects.order_by('pk').values_list('amount', flat=True)),
                             [24, 41])
        free = self.ok(self.client.get(reconciliation_url, **auth))
        self.assertEqual(receipt_for(free, other_claim)['unallocated_coin_hundredths'], 30)
        free = receipt_for(free, claim)
        self.assertEqual((free['allocated_coin_hundredths'], free['unallocated_coin_hundredths'],
                          free['unallocated_amount']), (0, 70, 7))
        with self.settings(PRECISE_DISCOUNT_STORE_FUNDING_ENABLED=False):
            self.assertEqual(self.ok(self.client.post(other_url, payload, format='json', **auth)), first)
            recovered = f'/api/admin/platform/points-funding/xinan/{final["operation_id"]}/recover'
            self.assertEqual(self.ok(self.client.post(recovered, {}, format='json', **auth)), final)
        status_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
        status = self.ok(self.client.get(status_url, **auth))
        self.assertEqual((status['required_units'], status['allocated_units'], status['remaining_units']), (0, 0, 0))
        with store_context(self.second):
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 1, "income_freeze_hours": 0, "version": 1}',
            })
            next_order = self.create_discount_order()
        replacement = {**payload, 'order_id': next_order, 'request_id': str(uuid4()), 'amount': 65}
        self.ok(self.client.post(url, replacement, format='json', **auth))
        reconciliation = self.ok(self.client.get(reconciliation_url, **auth))
        self.assertEqual(reconciliation['status'], 'OK')
        self.assertEqual(receipt_for(reconciliation, claim)['unallocated_coin_hundredths'], 5)
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second):
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['report:view', 'report:audit']
            role.save(update_fields=['permissions'])
            order_url = f'/api/orders/orders/{next_order}/'
            player = APIClient(HTTP_HOST='xa.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            self.complete_and_approve(order_url, next_order, player)
            paid = Order.objects.get(pk=next_order)
            deadline = paid.completed_at + timedelta(hours=1)
            with mysql_settlement_time(deadline):
                self.assertTrue(process_order(next_order))
                paid.refresh_from_db()
                self.assertEqual(paid.payment_status, 'PAID')
                self.assertIsNotNone(paid.settled_at)
                with patch('django.utils.timezone.now', return_value=deadline - timedelta(seconds=1)):
                    self.assertFalse(self.ok(self.boss.get(order_url))['can_aftersale'])
                    with transaction.atomic():
                        self.ok(self.boss.post('/api/orders/evaluate/', {
                            'order_id': next_order, 'provider_account_id': self.provider.pk,
                            'score': 2, 'skill_score': 5, 'attitude_score': 5, 'communication_score': 5,
                        }, format='json'))
                        evaluation = Evaluation.objects.get(order=paid)
                        transaction.set_rollback(True)
                    late = self.boss.post(order_url + 'aftersale/', {
                        'reason': '已经自然完工', 'client_request_id': str(uuid4()),
                    }, format='json')
                    self.assertEqual((late.status_code, evaluation.low_rating_aftersale_state,
                                      evaluation.low_rating_aftersale_id), (400, 'EXPIRED', None))
            self.assertFalse(paid.aftersales.exists())
        with store_context(self.second):
            OrderPreciseFundingRelease.objects.filter(amount=41).update(amount=40)
            replayed = self.admin.post(path + '/refund/', refund, format='json')
            self.assertNotEqual(replayed.data['code'], 0)
            self.assertEqual(Order.objects.get(pk=order_id).refund_records.count(), 1)
        broken = self.ok(self.client.get(reconciliation_url, **auth))
        self.assertEqual(broken['status'], 'REVIEW')
        self.assertIsNone(receipt_for(broken, claim)['unallocated_coin_hundredths'])
        with store_context(self.second):
            OrderPreciseFundingRelease.objects.filter(amount=40).update(amount=41)
            missing_id = first['allocation_id']
            OrderPreciseFundingRelease.objects.filter(allocation_id=missing_id).delete()
            OrderPointsFundingAction.objects.filter(allocation_id=missing_id).delete()
            OrderPointsFundingAllocation.objects.filter(pk=missing_id).delete()
            missing = self.admin.post(path + '/refund/', refund, format='json')
            self.assertEqual(missing.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
            self.assertEqual(Order.objects.get(pk=order_id).refund_records.count(), 1)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_funded_discount_full_negotiation_refund_releases_unused_receipt(self):
        self.exercise_funded_negotiation()

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_funded_discount_full_refund_preserves_natural_completion_after_deadline(self):
        self.exercise_funded_negotiation(completed=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_funded_discount_full_refund_uses_cash_deposit_and_releases_original_funding(self):
        self.exercise_funded_negotiation(cash=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_funded_discount_partial_refund_releases_the_eliminated_shortfall(self):
        self.exercise_funded_negotiation(partial=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_funded_discount_partial_refund_releases_only_the_excess_allocation(self):
        self.exercise_funded_negotiation(partial=True, retains_funding=True)

    def exercise_funded_negotiation(self, *, completed=False, cash=False, partial=False, retains_funding=False):
        from users.models import PassReceiptUsageEvent

        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 70 if retains_funding else 7}))['claim_id']
        other_claim = self.ok(self.post('xinan', {**self.data, 'amount': 3, 'request_id': str(uuid4()),
                                                 'external_reference': 'FUNDED-NEGOTIATION-SECOND'}))['claim_id']
        for registered in (claim, other_claim):
            self.ok(self.action(registered, 'verify', {'request_id': str(uuid4())}))
        url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        other_url = url.replace(claim, other_claim)
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), store_context(self.second), ExitStack() as clock:
            provider_wallet, shop = self.prepare_discount()
            role = self.staff.admin_membership.roles.get()
            role.permissions += ['support:edit', 'wallet:adjust', 'order:settle', 'report:view', 'report:audit']
            if cash:
                role.permissions += ['escort:view', 'escort:deposit_topup']
            role.save(update_fields=['permissions'])
            from json import dumps

            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={'value': dumps({
                'aftersale_hours': int(completed), 'income_freeze_hours': 0, 'version': 1,
            })})
            if retains_funding:
                self.service.commission_rate = 7
                self.service.save(update_fields=['commission_rate'])
            order_id = self.create_discount_order(funding_required=615 if retains_funding else 65)
            allocation = {'request_id': str(uuid4()), 'order_id': order_id,
                          'amount': 591 if retains_funding else 41, 'coin_units_per_coin': 100}
            other_allocation = {**allocation, 'request_id': str(uuid4()), 'amount': 24}
            other_allocated = self.ok(self.client.post(other_url, other_allocation, format='json', **auth))
            allocated = self.ok(self.client.post(url, allocation, format='json', **auth))
            path = f'/api/orders/orders/{order_id}/'
            player = APIClient(HTTP_HOST='xa.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            if completed:
                report = self.complete_and_approve(path, order_id, player)
                completed_at = Order.objects.get(pk=order_id).completed_at
                deadline = completed_at + timedelta(hours=1)
            else:
                self.ok(player.post(path + 'start/', {'entry_image': screenshot()}, format='multipart'))
            case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order_id, 'affected_provider_account_ids': [self.provider.pk],
                'reason': '补资型优惠服务按原构成全退', 'client_request_id': str(uuid4()),
            }, format='json'))
            case_path = f'/api/admin/aftersales/{case["id"]}/'
            returned = 4600 if partial else 5200
            original_income = 5115 if retains_funding else 4565
            recovered, retained_income = max(0, returned - original_income), max(0, original_income - returned)
            terms = {'refund_units': returned, 'coin_units_per_coin': 100}
            preview = self.ok(self.admin.get(case_path + 'negotiation-preview/', terms))
            self.assertEqual(preview['provider_terms'][0]['additional_units'], recovered)
            proposal = self.ok(self.admin.post(case_path + 'negotiation-proposal/', {
                **terms, 'request_id': str(uuid4()), 'expected_version': 0, 'explanation': '按原实付全退',
                'provider_terms': [{'account_id': self.provider.pk, 'retained_units': retained_income}],
            }, format='json'))
            for participant in (self.boss, player):
                self.ok(participant.post(path + 'negotiation-proposal/',
                    {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
            execute = case_path + 'negotiation-execution/'
            body = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
            if completed:
                late = deadline + timedelta(seconds=1)
                clock.enter_context(mysql_settlement_time(late))
                clock.enter_context(patch.object(OrderRefund._meta.get_field('created_at'), '_get_default', return_value=late))
            if recovered:
                declined = self.admin.post(execute, body, format='json')
                self.assertEqual(declined.status_code, 400, declined.data)
                self.assertFalse(OrderRefund.objects.filter(order_id=order_id).exists())
            available = 34 if cash else recovered
            if cash:
                profile = self.provider.escort_profile
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_paid'])
                topup_url = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
                self.ok(self.admin.post(topup_url, {
                    'amount': profile.effective_deposit_required, 'reason': '隔离原缴现押金',
                    'reference': 'FUNDED-FULL-PRECISION-DEPOSIT', 'client_request_id': str(uuid4()),
                }, format='json'))
                deposit_before = profile.effective_deposit_required * 10
            if available:
                self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                    'amount': available, 'coin_units_per_coin': 100, 'remark': '隔离验证陪玩原可用承担',
                    'client_request_id': str(uuid4()),
                }, format='json'))
            append = receipt_usage_ledger.append_locked
            released_amounts = [100] if retains_funding else [24, 41]

            def fail_second_release(*args, **kwargs):
                if kwargs['kind'] == 'RELEASE_100' and kwargs['amount'] == released_amounts[-1]:
                    raise ValidationError('隔离补资释放失败')
                return append(*args, **kwargs)

            with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_second_release):
                failed = self.admin.post(execute, body, format='json')
            self.assertNotEqual(failed.data['code'], 0, failed.data)
            self.assertFalse(OrderRefund.objects.filter(order_id=order_id).exists())
            release_ids = [other_allocated['allocation_id'], allocated['allocation_id']]
            releases = OrderPreciseFundingRelease.objects.filter(allocation_id__in=release_ids).order_by('pk')
            self.assertFalse(releases.exists())
            self.assertEqual(Wallet.objects.get(pk=provider_wallet.pk).balance, available)
            if cash:
                profile.refresh_from_db()
                self.assertEqual(profile.deposit_paid_hundredths, deposit_before)
                self.assertEqual(Wallet.objects.get(pk=shop.pk).balance, deposit_before)
            result = self.ok(self.admin.post(execute, body, format='json'))
            self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
            self.assertEqual(self.ok(self.client.post(other_url, other_allocation, format='json', **auth)), other_allocated)
            self.assertEqual(self.ok(self.client.post(url, allocation, format='json', **auth)), allocated)
            self.assertEqual(list(releases.values_list('amount', flat=True)), released_amounts)
            order = Order.objects.get(pk=order_id)
            if completed:
                self.assertEqual((order.completed_at, ProviderReport.objects.get(pk=report.pk).audited_at),
                                 (completed_at, report.audited_at))
                self.assertGreater(order.refund_records.get().created_at, deadline)
            else:
                report = ProviderReport.objects.get(order=order)
                for kind in ('COMPLETION', 'RESULT'):
                    self.ok(player.post(f'/api/wallet/reports/{report.pk}/images/',
                                        {'kind': kind, 'image': screenshot()}, format='multipart'))
                self.ok(player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            self.assertTrue(process_order(order_id))
            provider_entries = [('REFUND', -available)] if available else []
            if cash:
                provider_entries.append(('DEPOSIT_INCOME', -601))
            settlement = [('INCOME', retained_income)] if retained_income else [('SHOP_INCOME', recovered)]
            self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                             [('PAY', -5200), ('REFUND', returned), *provider_entries, *settlement])
            self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'refunded_amount')),
                             [('PREPAID', 4500), ('GIFT', 100 if partial else 400), ('COMPENSATION', 0 if partial else 300)])
            self.assertEqual((order.platform_service_fees.get().fee_coin_hundredths,
                              Wallet.objects.get(pk=self.wallet.pk).balance, Wallet.objects.get(pk=shop.pk).balance),
                             (9 if partial else 0, 11800 + returned, deposit_before + available if cash else recovered))
            if partial:
                from console.roi_period import ordinary_negotiation_cost

                self.coupon.refresh_from_db()
                self.assertEqual((self.coupon.status, order.payment_status), ('USED', Order.PaymentStatus.PARTIALLY_REFUNDED))
                self.assertFalse(PointLedger.objects.filter(event_key=f'order:{order.pk}:points').exists())
                credit = order.refund_records.get().customer_transaction
                costs = ordinary_negotiation_cost(order, credit.created_at, credit.created_at + timedelta(seconds=1))
                self.assertEqual(costs['gift_compensation'], -10)
            if cash:
                deficit = order.refund_records.get().deposit_deficits.get()
                profile.refresh_from_db()
                self.assertEqual((deficit.amount_hundredths, deficit.remaining_hundredths, profile.deposit_paid_hundredths),
                                 (601, 601, deposit_before - 601))

                def read_refund():
                    try:
                        return self.admin.get(execute, body)
                    finally:
                        connections.close_all()

                with ThreadPoolExecutor(max_workers=1) as worker:
                    with transaction.atomic():
                        Wallet.objects.select_for_update().get(pk=shop.pk)
                        self.assertEqual(self.ok(worker.submit(read_refund).result(timeout=12)), result)
                topup = {'amount': 60, 'reason': '隔离补回已扣押金', 'reference': 'FUNDED-FULL-REPAYMENT',
                         'client_request_id': str(uuid4())}
                with transaction.atomic():
                    releases.filter(amount=41).update(amount=40)
                    rejected = self.admin.post(topup_url, topup, format='json')
                    self.assertEqual(rejected.status_code, 409, rejected.data)
                    self.assertFalse(deficit.cash_repayments.exists())
                    transaction.set_rollback(True)
                with transaction.atomic():
                    release = releases.get(amount=41)
                    changed = PassReceiptUsageEvent.objects.filter(
                        request_key=f'precise-order-release:{release.pk}').update(source_digest='0' * 64)
                    self.assertEqual(changed, 1)
                    rejected = self.admin.post(topup_url, topup, format='json')
                    self.assertEqual(rejected.status_code, 409, rejected.data)
                    self.assertFalse(deficit.cash_repayments.exists())
                    transaction.set_rollback(True)
                with transaction.atomic():
                    refund = deficit.refund
                    execution = refund.negotiation_execution
                    type(execution.proposal).objects.filter(pk=execution.proposal_id).update(precise_basis=None)
                    effects = refund.benefit_effects.copy()
                    effects.pop('precise_selected_principal_refund_version')
                    OrderRefund.objects.filter(pk=refund.pk).update(benefit_effects=effects)
                    rejected = self.admin.post(topup_url, topup, format='json')
                    self.assertEqual(rejected.status_code, 409, rejected.data)
                    self.assertFalse(deficit.cash_repayments.exists())
                    transaction.set_rollback(True)
                def replenish():
                    try:
                        return self.admin.post(topup_url, topup, format='json')
                    finally:
                        connections.close_all()

                with ThreadPoolExecutor(max_workers=1) as worker:
                    with transaction.atomic():
                        receipt_ids = [allocated['receipt_id'], other_allocated['receipt_id']]
                        locked = list(PassRefundRepaymentReceipt.objects.select_for_update()
                                      .filter(pk__in=receipt_ids).order_by('pk'))
                        self.assertEqual(len(locked), 2)
                        saved = self.ok(worker.submit(replenish).result(timeout=12))
                self.assertEqual(self.ok(self.admin.post(topup_url, topup, format='json')), saved)
                deficit.refresh_from_db()
                profile.refresh_from_db()
                self.assertEqual((deficit.remaining_hundredths, profile.deposit_paid_hundredths, deficit.cash_repayments.count()),
                                 (1, deposit_before - 1, 1))
            funding_status = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            status = self.ok(self.client.get(funding_status, **auth))
            self.assertEqual((status['required_units'], status['allocated_units'], status['remaining_units']),
                             (retained_income, retained_income, 0))
            reconciliation_url = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'

            def releasing_receipt():
                reconciliation = self.ok(self.client.get(reconciliation_url, **auth))
                return next(row['receipt'] for row in reconciliation['claims'] if row['claim_id'] == claim)

            if retains_funding:
                from users.receipt_usage_ledger import append_locked
                from users.receipt_usage_sources import verify_allocations_for_read

                receipt = PassRefundRepaymentReceipt.objects.get(pk=allocated['receipt_id'])
                with transaction.atomic():
                    verify_allocations_for_read(receipt)
                self.assertEqual(releasing_receipt()['unallocated_coin_hundredths'], 209)
                with transaction.atomic():
                    changed = PassReceiptUsageEvent.objects.filter(state__receipt_id=other_allocated['receipt_id'],
                        kind='ORDER_100').update(source_digest='0' * 64)
                    self.assertEqual(changed, 1)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    self.assertIsNone(releasing_receipt()['unallocated_coin_hundredths'])
                    transaction.set_rollback(True)
                with transaction.atomic():
                    append_locked(other_allocated['receipt_id'], request_key=f'test-orphan-{uuid4()}',
                                  kind='RELEASE_100', allocation_key=f'order:{other_allocated["allocation_id"]}',
                                  amount=1, source_digest='0' * 64)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    transaction.set_rollback(True)
                self.assertEqual(releasing_receipt()['unallocated_coin_hundredths'], 209)
                detail_url = f'/api/admin/orders/{order_id}/'
                with patch('orders.amount_contract._store_order_amount_units', return_value=100):
                    detail = self.ok(self.admin.get(detail_url))
                    self.assertEqual((detail['settlement_store_funding'], detail['coin_units_per_coin']), (515, 100))
                with patch('orders.amount_contract._store_order_amount_units', return_value=10):
                    detail = self.ok(self.admin.get(detail_url))
                    self.assertIsNone(detail['settlement_store_funding'])
                    self.assertEqual(detail['precise_income']['settlement_store_funding'], 515)
            another = None
            if cash:
                another_user = make_provider(deposit_mode='CASH', deposit_paid=40000)
                another = get_or_create_account_for_legacy_user(another_user)
                another_profile = another_user.escort_profile
                another_profile.account = another
                another_profile.save(update_fields=['account'])
                another_wallet = get_wallet(account=another, user=another_user)
                Wallet.objects.filter(pk=another_wallet.pk).update(coin_units_per_coin=100)
            if not partial:
                next_order = self.create_discount_order(provider=another)
                self.ok(self.client.post(url, {**allocation, 'order_id': next_order, 'request_id': str(uuid4()), 'amount': 65},
                                         format='json', **auth))
            with transaction.atomic():
                releases.filter(amount=released_amounts[-1]).update(amount=released_amounts[-1] - 1)
                self.assertNotEqual(self.admin.post(execute, body, format='json').data['code'], 0)
                self.assertNotEqual(self.client.get(funding_status, **auth).data['code'], 0)
                self.assertEqual(order.refund_records.count(), 1)
                transaction.set_rollback(True)
            with transaction.atomic():
                order.refund_records.update(request_fingerprint='0' * 64)
                self.assertIsNone(releasing_receipt()['unallocated_coin_hundredths'])
                transaction.set_rollback(True)

    def allocate_while_processing(self, url, payload, auth, receipt_id):
        ready, compete = Event(), Event()
        writer_tenant = []
        locked_finance = platform_points_funding._locked_finance
        calls = 0

        def pause_before_business_commit(*args):
            nonlocal calls
            result = locked_finance(*args)
            calls += 1
            if calls == 2:
                ready.set()
                if not compete.wait(10):
                    raise AssertionError('settlement did not take the order lock')
            return result

        def finance_allocation():
            close_old_connections()
            try:
                conn = connections[self.second.database_alias]
                with conn.cursor() as cursor:
                    cursor.execute('SET SESSION innodb_lock_wait_timeout = 8')
                    cursor.execute('SELECT CONNECTION_ID()')
                    writer_tenant.append(cursor.fetchone()[0])
                return APIClient(HTTP_HOST='admin.esports.club').post(url, payload, format='json', **auth)
            finally:
                conn.close()
                connections['default'].close()

        order_id = payload['order_id']
        with patch.object(platform_points_funding, '_locked_finance', side_effect=pause_before_business_commit):
            with ThreadPoolExecutor(max_workers=1) as pool:
                writer = pool.submit(finance_allocation)
                try:
                    self.assertTrue(ready.wait(10), 'finance did not reach the tenant commit phase')
                    with store_context(self.second), transaction.atomic():
                        Order.objects.select_for_update().get(pk=order_id)
                        lock_existing_order_money()
                        compete.set()
                        conn = connections[self.second.database_alias]
                        deadline = monotonic() + 4
                        while monotonic() < deadline and not writer.done():
                            if mysql_locking_sessions(conn, Order._meta.db_table, session_id=writer_tenant[0], row_id=order_id):
                                break
                            sleep(0.02)
                        else:
                            self.fail('finance did not wait for the actual order row')
                        PassRefundRepaymentReceipt.objects.select_for_update().get(pk=receipt_id)
                        self.assertFalse(process_order(order_id))
                finally:
                    compete.set()
                return writer.result(timeout=15)

    def test_staff_grab_waits_for_verified_exact_funding_after_a_winner(self):
        self._exercise_staff_grab_funding(seats=1)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_grab_waits_for_exact_funding_for_both_winners(self):
        self._exercise_staff_grab_funding(seats=2)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_staff_grab_uses_the_winners_frozen_delta_grade(self):
        self._exercise_staff_grab_funding(seats=1, personal=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_uses_individual_delta_grades_and_actual_shortfall(self):
        self._exercise_staff_grab_funding(seats=2, personal=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_staff_grab_records_zero_gap_when_the_winner_needs_no_funding(self):
        self._exercise_staff_grab_funding(seats=1, personal=True, sufficient=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_staff_grab_with_mismatched_pending_rules_requires_review(self):
        self._exercise_staff_grab_funding(seats=1, personal=True, damaged_pending=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_ordinary_staff_team_uses_level_before_the_store_default(self):
        self._exercise_staff_grab_funding(seats=2, graded=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_ordinary_staff_single_grab_uses_the_level_at_assignment(self):
        self._exercise_staff_grab_funding(seats=1, graded=True)

    def test_staff_single_winner_can_be_refunded_before_work_with_zero_fee(self):
        self._exercise_staff_grab_funding(seats=1, refund_before_work=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, GAME_COMMISSION_PAYMENT_ENABLED=True)
    def test_staff_team_winners_can_be_refunded_before_work_with_zero_fee(self):
        self._exercise_staff_grab_funding(seats=2, graded=True, refund_before_work=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_first_entry_blocks_prestart_refund_even_before_the_second_seat(self):
        self._exercise_staff_grab_funding(seats=2, refund_before_work=True, first_seat_started=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_partial_refund_preserves_original_funding_gap(self):
        self._exercise_staff_grab_funding(seats=1, refund_after_start=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_partial_refund_preserves_original_shop_income(self):
        self._exercise_staff_grab_funding(seats=1, graded=True, sufficient=True, refund_after_start=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_full_refund_restores_original_sources_and_uses_real_cash_deposit(self):
        self._exercise_staff_grab_funding(seats=1, refund_after_start=True, full_refund=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_full_refund_releases_verified_funding_and_charges_cash_deposit(self):
        self._exercise_staff_grab_funding(seats=1, refund_after_start=True, full_refund=True, reserve_funding=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_partial_refund_releases_only_excess_verified_funding(self):
        self._exercise_staff_grab_funding(seats=1, refund_after_start=True, reserve_funding=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_partial_refund_keeps_existing_reservation_and_allows_later_topup(self):
        self._exercise_staff_grab_funding(seats=1, refund_after_start=True, reserve_funding=True, reserved_amount=75)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_completed_funded_grab_keeps_timely_case_after_deadline(self):
        self._exercise_staff_grab_funding(seats=1, completed_case=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_completed_grab_without_original_gap_keeps_timely_buyer_case(self):
        self._exercise_staff_grab_funding(seats=1, sufficient=True, completed_case=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_refunds_only_the_affected_seat(self):
        self._exercise_staff_grab_funding(seats=2, sufficient=True, team_refund='one')

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_mixed_team_refund_uses_own_wallet_then_paid_cash_deposit(self):
        self._exercise_staff_grab_funding(seats=2, sufficient=True, team_refund='one', team_recovery=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_mixed_team_joint_refund_keeps_external_burdens_on_each_original_seat(self):
        self._exercise_staff_grab_funding(seats=2, sufficient=True, team_refund='both', team_recovery=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_mixed_team_full_refund_restores_sources_and_releases_reserved_funding(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='full', team_prefund=True,
                                          team_promo=True, team_recovery=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_staff_mixed_team_partial_refund_can_release_all_reserved_funding(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='partial-overage', team_prefund=True,
                                          team_promo=True, team_recovery=True)

    @override_settings(**TEAM_DEPOSIT_RECOVERY_SETTINGS)
    def test_staff_mixed_team_second_partial_refund_can_release_rest_of_funding(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds-overage', team_prefund=True,
                                          team_promo=True, team_recovery=True)

    @override_settings(**TEAM_DEPOSIT_RECOVERY_SETTINGS)
    def test_staff_mixed_team_second_refund_after_remaining_seat_completes(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds-overage', team_prefund=True,
                                          team_promo=True, team_recovery=True, team_complete_in_case=True)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_second_refund_preserves_the_first_round_payout(self):
        with store_context(self.first):
            before = (Order.objects.count(), OrderRefund.objects.count(), Transaction.objects.count())
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_prefund=True,
            team_promo='principal-first', team_complete_in_case=True, team_pay_before_followup=True)
        with store_context(self.first):
            self.assertEqual((Order.objects.count(), OrderRefund.objects.count(), Transaction.objects.count()), before)

    @override_settings(**TEAM_DEPOSIT_RECOVERY_SETTINGS)
    def test_staff_mixed_team_can_use_second_seat_cash_deposit_after_first_seat_is_paid(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds-overage', team_prefund=True,
            team_promo='principal-first', team_recovery=True, team_complete_in_case=True, team_pay_before_followup=True)

    @override_settings(**TEAM_DEPOSIT_RECOVERY_SETTINGS)
    def test_staff_mixed_team_can_refund_the_full_remainder_in_the_second_round(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds-full', team_prefund=True,
                                          team_promo=True, team_recovery=True)

    @override_settings(**TEAM_DEPOSIT_RECOVERY_SETTINGS)
    def test_staff_mixed_team_two_rounds_keep_cash_deposit_and_confirmed_store_funding_separate(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_recovery=True, team_prefund=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_refund_records_each_burden_and_rounding(self):
        self._exercise_staff_grab_funding(seats=2, sufficient=True, team_refund='both')

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_refund_reconciles_two_original_seats_in_separate_rounds(self):
        self._exercise_staff_grab_funding(seats=2, sufficient=True, team_refund='rounds')

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_refund_requires_confirmed_funding_before_any_income(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds')

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_retains_confirmed_reservation_through_two_rounds(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_prefund=True)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_releases_reservation_when_two_refunds_return_promo_sources(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_prefund=True, team_promo=True)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_team_paid_addon_releases_each_main_refund_for_another_order(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='paid-addon', team_promo=True)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_team_two_paid_addons_release_each_main_refund_for_another_order(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='two-paid-addons', team_promo=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_partial_addon_refund_preserves_original_net_funding(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='partial-addon-refund', team_promo=True,
                                          refund_addon_index=0)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_partial_addon_refund_can_target_second_original_version(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='partial-addon-refund', team_promo=True,
                                          refund_addon_index=1)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_team_paid_addon_settles_without_main_refunds(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='paid-addon-settlement', team_promo=True)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_can_fund_remaining_gap_after_two_promo_refunds(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_prefund=True,
                                          team_promo=True, reserved_amount=150)

    @override_settings(**TEAM_NEGOTIATION_SETTINGS)
    def test_staff_mixed_team_promo_release_verifies_prior_principal_only_refund(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='rounds', team_prefund=True,
                                          team_promo='principal-first')

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_joint_promo_refund_keeps_rounding_and_release_separate(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='both', team_prefund=True, team_promo=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True)
    def test_staff_mixed_team_reservation_pays_only_the_mature_seat(self):
        self._exercise_staff_grab_funding(seats=2, team_prefund=True)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_retains_funding_when_other_seat_completes_naturally(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='one')

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_releases_funding_after_the_unaffected_seat_is_paid(self):
        with store_context(self.first):
            before = (Order.objects.count(), OrderRefund.objects.count(), Transaction.objects.count())
        self._exercise_staff_grab_funding(seats=2, team_refund='one', team_prefund=True, team_promo=True,
                                          team_pay_before_refund=True)
        with store_context(self.first):
            self.assertEqual((Order.objects.count(), OrderRefund.objects.count(), Transaction.objects.count()), before)

    @override_settings(GRAB_TEAM_WINDOW_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_staff_mixed_team_keeps_confirmed_funding_and_rounding_separate(self):
        self._exercise_staff_grab_funding(seats=2, team_refund='both')

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, GRAB_COMMITTED_OPENING_ENABLED=True,
        GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
        PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, LICENSE_ACCOUNT_ADMISSION_ENABLED=False)
    def _exercise_staff_grab_funding(self, *, seats, personal=False, graded=False, sufficient=False,
                                     damaged_pending=False, refund_before_work=False, first_seat_started=False,
                                     refund_after_start=False, full_refund=False, reserve_funding=False, reserved_amount=None,
                                     completed_case=False, team_refund=None, team_prefund=False, team_promo=False,
                                     team_complete_in_case=False, team_pay_before_refund=False, team_pay_before_followup=False,
                                     team_recovery=False, refund_addon_index=None):
        from console.capacity_config import save_capacity
        from console.serializers import AdminOrderSerializer
        from orders import grab_single_flow, grab_team_flow
        from orders.staff_grab_funding import SHORTFALL_KEY
        from orders.tasks import open_committed_grab_order

        self.store = self.second
        license_ = self.authorize_store()
        paid_amount, expected_income, shortfall, gift = (5500, 5115, 15, 300) if seats == 1 else (2900, 1349, 98, 200)
        compensation = 100
        incomes = [expected_income] * seats
        if (personal or graded) and seats == 2:
            incomes, shortfall, gift = [1349, 1407], 56, 100
        if sufficient:
            shortfall, gift = 0, 100
        if reserve_funding and not full_refund:
            shortfall, gift = 215, 500
        if team_promo:
            shortfall, gift, compensation = 1498, 800, 900
        reserve_target = reserved_amount if reserved_amount is not None else shortfall
        partial_allocation = reserve_target if team_promo else reserve_target // 2
        receipt_amount = 200 if team_promo else 30 if reserve_funding else 12
        if team_refund in ('paid-addon', 'paid-addon-settlement', 'two-paid-addons', 'partial-addon-refund'):
            receipt_amount = 150
        claim = self.ok(self.post('xinan', {**self.data, 'amount': receipt_amount}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        allocation_url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        with store_context(self.second):
            provider_wallet, shop = self.prepare_wallets()
            if team_promo:
                from engagement.models import PointFundingLot

                for kind, extra in (('GIFT', 400), ('COMPENSATION', 600)):
                    PointFundingLot.objects.filter(account=self.account, kind=kind).update(remaining=F('remaining') + extra)
                Wallet.objects.filter(pk=self.wallet.pk).update(balance=F('balance') + 10000)
            self.service.price, self.service.commission_rate = paid_amount // 10, 7
            self.service.commission_override = True
            self.service.fulfillment_provider_count = seats
            self.service.billing_provider_count = 1
            self.service.save(update_fields=['price', 'commission_rate', 'commission_override',
                                             'fulfillment_provider_count', 'billing_provider_count'])
            if team_refund in ('paid-addon', 'paid-addon-settlement', 'two-paid-addons', 'partial-addon-refund'):
                from orders.models import GameCategory

                self.service.game_category = GameCategory.objects.create(name='原双陪加购')
                self.service.save(update_fields=['game_category'])
            if graded:
                from orders.commission import TYPE_KEY
                from users.models import EscortLevel
                from wallet.models import COMMISSION_RATE_KEY

                self.service.commission_override = False
                self.service.commission_policy = 'REGULAR'
                self.service.save(update_fields=['commission_override', 'commission_policy'])
                SystemConfig.objects.update_or_create(key=TYPE_KEY, defaults={'value': 'PERCENT'})
                store_rate, _ = SystemConfig.objects.update_or_create(key=COMMISSION_RATE_KEY, defaults={'value': '3'})
                level = EscortLevel.objects.create(name='隔离百分之七档位', commission_rate=7)
                inactive_level = EscortLevel.objects.create(name='隔离即将停用档位', commission_rate=2)
            if personal:
                from orders.models import GameCategory, GameCommissionProfile

                category = GameCategory.objects.create(name='隔离三角洲客服单')
                scope = {'provider_kind': 'GUARD', 'platform': 'PC', 'security_level': 'TOP_SECRET'}
                self.service.game_category = category
                self.service.provider_kind = scope['provider_kind']
                self.service.platform = scope['platform']
                self.service.security_level = scope['security_level']
                self.service.provider_grade = 'MASTER'
                self.service.commission_override = False
                self.service.save(update_fields=['game_category', 'provider_kind', 'platform', 'security_level',
                                                 'provider_grade', 'commission_override'])
                rules = {'scopes': [{**scope, 'grade': grade, 'gameplay_id': None, 'rate': rate}
                                    for grade, rate in (('MASTER', 7), ('LEGEND', 3))]}
                game_rule = GameCommissionProfile.objects.create(game_category=category, game='DELTA', rules=rules, version=1)
            from json import dumps
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={'value': dumps({
                'aftersale_hours': int(completed_case), 'income_freeze_hours': 0, 'version': 1,
            })})
            for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
                SystemConfig.objects.update_or_create(key=f'provider_pass_delay_seconds_{tier}', defaults={'value': '0'})
            save_grab_window(1, 1, lambda *args: None)
            save_capacity(3, 0, lambda *args: None)
            providers = [(self.provider_user, self.provider)]
            provider_wallets = [provider_wallet]
            if seats == 2:
                partner = make_provider(deposit_mode='CASH', deposit_paid=40000)
                partner_account = get_or_create_account_for_legacy_user(partner)
                providers.append((partner, partner_account))
                partner_wallet = get_wallet(account=partner_account, user=partner)
                partner_wallet.coin_units_per_coin = 100
                partner_wallet.save(update_fields=['coin_units_per_coin'])
                provider_wallets.append(partner_wallet)
            players = []
            for index, (user, account) in enumerate(providers):
                profile = user.escort_profile
                profile.account = account
                profile.wechat_avatar_verified_at = timezone.now()
                profile.save(update_fields=['account', 'wechat_avatar_verified_at'])
                profile.service_items.add(self.service)
                if personal:
                    profile.qualifications.create(game_category=category, **scope,
                                                  grade=('MASTER', 'LEGEND')[index])
                if graded and index == 1:
                    profile.level = inactive_level
                    profile.save(update_fields=['level'])
                account.is_openid_bound = True
                account.openid = f'staff-grab-funding-{account.pk}'
                account.save(update_fields=['is_openid_bound', 'openid'])
                players.append(APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0]))
            player = players[0]
            review_user = make_console_user(['report:view', 'report:audit'])
            reviewer_account = get_or_create_account_for_legacy_user(review_user)
            review_user.admin_membership.account = reviewer_account
            review_user.admin_membership.save(update_fields=['account'])
            reviewer = APIClient(HTTP_HOST='admin.esports.club',
                                 HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(reviewer_account)[0])

            selection = {'customer_id': self.account.pk, 'service_id': self.service.pk, 'coin_units_per_coin': 100,
                         'gift_balance_amount': gift, 'compensation_balance_amount': compensation}
            if seats == 2:
                selection['escort_mode'] = 'DOUBLE'
            if graded:
                initial = self.ok(self.admin.get('/api/admin/orders/dispatch-quote/', {
                    'customer_id': self.account.pk, 'service_id': self.service.pk}))
                self.assertEqual((initial['coin_units_per_coin'], initial['commission_rate'],
                                  initial['commission_allocation_pending']), (100, None, True))
            quote = self.ok(self.admin.get('/api/admin/orders/dispatch-quote/', selection))
            self.assertTrue(quote['balance_sufficient'], quote)
            self.assertEqual(quote.get('store_funding_required'), None if personal or graded or not shortfall else shortfall)
            if personal or graded:
                self.assertTrue(quote['commission_allocation_pending'])
                self.assertIsNone(quote['commission_rate'])
            body = {**selection, 'expected_amount': paid_amount, 'client_request_id': 'staff-grab-with-funding',
                    'boss_confirmation_method': '站内咨询',
                    'boss_confirmation': f'老板确认赠送 {gift // 100} 店币、赔付 {compensation // 100} 店币'}
            if (personal or graded) and seats == 2:
                from engagement.models import PointFundingLot

                with self.settings(PRECISE_DISCOUNT_STORE_FUNDING_ENABLED=False):
                    unavailable = self.ok(self.admin.get('/api/admin/orders/dispatch-quote/', selection))
                    self.assertFalse(unavailable['balance_sufficient'])
                    denied = self.admin.post('/api/admin/orders/dispatch/', body, format='json')
                    self.assertEqual(denied.data['code'], 400, denied.data)
                    self.assertFalse(Order.objects.filter(customer_account=self.account).exists())
                self.wallet.refresh_from_db()
                before = self.wallet.balance
                lots = PointFundingLot.objects.filter(account=self.account).order_by('pk')
                original_lots = list(lots.values_list('kind', 'remaining', 'coin_units_per_coin'))
                with patch.object(open_committed_grab_order, 'delay'):
                    pending = self.ok(self.admin.post('/api/admin/orders/dispatch/', {
                        **body, 'client_request_id': 'staff-personal-before-open-cancel'}, format='json'))
                cancel_url = f'/api/orders/orders/{pending["id"]}/cancel/'
                cancel_body = {'client_request_id': 'staff-personal-buyer-cancel', 'reason': '开池前取消'}
                cancel = self.ok(self.boss.post(cancel_url, cancel_body, format='json'))
                self.assertEqual(self.ok(self.boss.post(cancel_url, cancel_body, format='json')), cancel)
                self.assertEqual(cancel['wallet_credit']['amount'], paid_amount)
                self.wallet.refresh_from_db()
                self.assertEqual(self.wallet.balance, before)
                self.assertEqual(list(lots.values_list('kind', 'remaining', 'coin_units_per_coin')),
                    [(kind, amount * (10 if units == 10 else 1), 100) for kind, amount, units in original_lots])
                cancelled = Order.objects.get(pk=pending['id'])
                self.assertEqual(cancelled.platform_service_fees.get().fee_coin_hundredths, 0)
                self.assertFalse(cancelled.service_funding_allocations.exists())
            with patch.object(open_committed_grab_order, 'delay'):
                order_id = self.ok(self.admin.post('/api/admin/orders/dispatch/', body, format='json'))['id']
            order = Order.objects.get(pk=order_id)
            if graded:
                self.assertTrue(order.commission_allocation_pending)
                self.assertIsNone(order.provider_income)
                self.assertNotIn(SHORTFALL_KEY, order.funding_terms)
                store_rate.value = '52'
                store_rate.save(update_fields=['value', 'updated_at'])
                inactive_level.is_active = False
                inactive_level.save(update_fields=['is_active', 'updated_at'])
                profile = self.provider_user.escort_profile
                profile.level = level
                profile.save(update_fields=['level'])
            if personal:
                self.assertTrue(order.commission_allocation_pending)
                self.assertIsNone(order.provider_income)
                self.assertNotIn(SHORTFALL_KEY, order.funding_terms)
                game_rule.rules = {'scopes': [{**row, 'rate': 44} for row in rules['scopes']]}
                game_rule.version = 2
                game_rule.save(update_fields=['rules', 'version'])
                if not damaged_pending:
                    self.service.commission_override = True
                    self.service.save(update_fields=['commission_override'])
            self.assertFalse(order.providers.exists())
            self.assertFalse(order.service_funding_allocations.exists())
            allocation = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': partial_allocation,
                          'coin_units_per_coin': 100}
            early = self.client.post(allocation_url, allocation, format='json', **auth)
            self.assertGreaterEqual(early.status_code, 400, early.data)
            self.assertFalse(order.service_funding_allocations.exists())
            self.assertEqual(open_committed_grab_order.run(order_id), 'OPENED')
            sleep(.075)
            path = f'/api/orders/orders/{order_id}/'
            if seats == 1:
                self.ok(player.post(path + 'grab/', {'client_request_id': 'staff-funded-grab-candidate'}, format='json'))
            else:
                invite = self.ok(player.post(path + 'grab-team/',
                    {'partner_id': providers[1][1].pk, 'client_request_id': 'staff-funded-grab-team'}, format='json'))
                self.ok(players[1].post(f'/api/orders/grab-team/invitations/{invite["team_id"]}/confirm/',
                    {'client_request_id': 'staff-funded-grab-team-confirm'}, format='json'))
            sleep(1.075)
            resolve = grab_single_flow.resolve if seats == 1 else grab_team_flow.resolve
            if damaged_pending:
                from orders.delta_personal_commission import pending_payment_snapshot
                from orders.grab_round_facts import latest_round_state

                Order.objects.filter(pk=order_id).update(
                    game_commission_snapshot=pending_payment_snapshot(self.service, game_rule))
                self.assertEqual(resolve(order_id), 'REVIEW')
                self.assertEqual(latest_round_state(order_id, seats=1).status, 'REVIEW')
                self.assertFalse(order.providers.exists())
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                retry = self.admin.post('/api/admin/orders/dispatch/', body, format='json')
                self.assertEqual(retry.data['fundResult']['data']['id'], order_id)
                self.assertEqual(order.transactions.filter(tx_type='PAY').count(), 1)
                return
            self.assertEqual(resolve(order_id), 'ASSIGNED')
            self.assertEqual(dict(order.precise_settlement.shares.values_list('provider_account_id', 'provider_income')),
                             {account.pk: income for (_, account), income in zip(providers, incomes, strict=True)})
            if graded:
                level.commission_rate = 66
                level.save(update_fields=['commission_rate', 'updated_at'])
                found = self.ok(self.admin.get(f'/api/admin/orders/{order_id}/'))['original_attribution']['financial_capture']
                self.assertEqual(found['commission_rule_status'], 'VERIFIED')
                expected_rules = {providers[0][1].pk: ('level', level.pk, 7)}
                if seats == 2:
                    expected_rules[providers[1][1].pk] = ('global', store_rate.pk, 3)
                self.assertEqual({segment['provider']: tuple(segment['commission_rule'][key] for key in ('source', 'id', 'rate'))
                                  for segment in found['segments']}, expected_rules)
                recovered = self.admin.post('/api/admin/orders/dispatch/', body, format='json')
                self.assertEqual(recovered.data['fundResult']['data']['id'], order_id)
            if personal:
                self.assertEqual(set(order.providers.values_list('game_commission_snapshot__version', flat=True)), {1})
                order.refresh_from_db()
                self.assertEqual(order.funding_terms[SHORTFALL_KEY]['amount'], shortfall)
                retry = self.admin.post('/api/admin/orders/dispatch/', body, format='json')
                self.assertEqual(retry.data['fundResult']['data']['id'], order_id)
            if refund_before_work:
                self._refund_staff_winners_before_work(order_id, paid_amount, gift, providers,
                    starting_player=player if first_seat_started else None)
                return
            if team_refund in ('paid-addon', 'paid-addon-settlement', 'two-paid-addons', 'partial-addon-refund'):
                from .staff_team_addon_funding import exercise

                exercise(self, order, players, reviewer, allocation_url, allocation, auth,
                         settle_without_refund=team_refund == 'paid-addon-settlement',
                         two_addons=team_refund in ('two-paid-addons', 'partial-addon-refund'),
                         refund_addon_index=refund_addon_index)
                return
            if team_refund:
                self._refund_staff_team(order_id, path, players, [account.pk for _, account in providers], reviewer,
                    both=team_refund in ('both', 'full', 'partial-overage'),
                    rounds=team_refund in ('rounds', 'rounds-overage', 'rounds-full'),
                    full=team_refund == 'full', partial_overage=team_refund in ('partial-overage', 'rounds-overage', 'rounds-full'),
                    full_remainder=team_refund == 'rounds-full',
                    funding=(allocation_url, allocation, auth) if shortfall else None, prefund=team_prefund, promo=team_promo,
                    recover=team_recovery, complete_in_case=team_complete_in_case,
                    pay_before_refund=team_pay_before_refund, pay_before_followup=team_pay_before_followup)
                return
            if refund_after_start or completed_case:
                self.ok(player.post(path + 'start/', {'entry_image': screenshot()}, format='multipart'))
                if reserve_funding or (completed_case and shortfall):
                    allocation = {**allocation, 'request_id': str(uuid4())}
                    allocated = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
                    second = {**allocation, 'request_id': str(uuid4()), 'amount': reserve_target - partial_allocation}
                    allocated_last = self.ok(self.client.post(allocation_url, second, format='json', **auth))
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                if completed_case:
                    self._assert_completed_staff_case(order_id, path, player, shortfall)
                    return
                if full_refund:
                    self._assert_staff_full_refund(order_id, path, player, reviewer, provider_wallet, shop,
                                                  reserve_funding=reserve_funding)
                    if reserve_funding:
                        self.assertEqual(self.ok(self.client.post(allocation_url, allocation, format='json', **auth)), allocated)
                    return
                if reserve_funding:
                    execute, body = self._staff_winner_refund_terms(order_id, path, player, amount=5000,
                                                                   additional=0, retained=115)
                    result = self.ok(self.admin.post(execute, body, format='json'))
                    self._approve_staff_negotiated_refund(order, player, reviewer)
                    self.assertEqual(self.ok(self.client.post(allocation_url, second, format='json', **auth)), allocated_last)
                    status_path = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
                    status = self.ok(self.client.get(status_path, **auth))
                    self.assertEqual((status['required_units'], status['allocated_units']), (115, min(115, reserve_target)))
                    if reserve_target < 115:
                        self.assertFalse(process_order(order_id))
                        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                        self.ok(self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4()),
                            'amount': 115 - reserve_target}, format='json', **auth))
                    process_order(order_id)
                    self._assert_staff_partial_funding_release(order, max(0, reserve_target - 115))
                    self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
                    return
                execute, refund_request, refund_response = self._refund_staff_winner_during_service(order_id, path, player)
            else:
                for client in players:
                    self.ok(client.post(path + 'start/', {'entry_image': screenshot()}, format='multipart'))
                if team_prefund:
                    for amount in (partial_allocation, shortfall - partial_allocation):
                        self.ok(self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4()),
                            'amount': amount}, format='json', **auth))
                    self.assertFalse(process_order(order_id))
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    self.assertFalse(order.platform_service_fees.exists())
                for client in players:
                    self.ok(client.post(path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            for index, (client, (_, account)) in enumerate(zip(players, providers, strict=True)):
                report = ProviderReport.objects.get(order_id=order_id, provider_account=account)
                report_url = f'/api/wallet/reports/{report.pk}/'
                if refund_after_start:
                    self.ok(client.post(report_url + 'images/', {'kind': 'COMPLETION', 'image': screenshot()}, format='multipart'))
                self.ok(client.post(report_url + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
                self.ok(client.post(report_url + 'submit/', {}, format='json'))
                self.ok(reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
                if shortfall and not team_prefund:
                    self.assertFalse(process_order(order_id))
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                if team_prefund and index == 0:
                    process_order(order_id)
                    self.assertEqual(list(order.transactions.filter(tx_type='INCOME').values_list(
                        'wallet__account_id', 'amount')), [(account.pk, incomes[0])])
                    self.assertFalse(order.platform_service_fees.exists())
            self.assertEqual(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'],
                             bool(shortfall and not team_prefund))

        status_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
        with store_context(self.second):
            order.refresh_from_db()
            funding_terms = order.funding_terms
            if not refund_after_start and not team_prefund:
                self._assert_staff_funding_evidence(order, order_id, player, status_url, auth,
                    funding_terms, shortfall, graded, personal, providers, body)
        status = self.ok(self.client.get(status_url, **auth))
        self.assertEqual((status['required_units'], status['allocated_units'], status['remaining_units'],
                          status['coin_units_per_coin']), (shortfall, shortfall if team_prefund else 0,
                                                           0 if team_prefund else shortfall, 100))
        if shortfall and not team_prefund:
            allocation = {**allocation, 'request_id': str(uuid4())}
            for invalid in ({'coin_units_per_coin': 10}, {'amount': shortfall + 1}):
                response = self.client.post(allocation_url, {
                    **allocation, **invalid, 'request_id': str(uuid4())}, format='json', **auth)
                self.assertGreaterEqual(response.status_code, 400, response.data)
            unauthorized = self.admin.post(allocation_url, allocation, format='json')
            self.assertGreaterEqual(unauthorized.status_code, 400, unauthorized.data)
            self.assertEqual(self.ok(self.client.get(status_url, **auth))['allocated_units'], 0)
            result = self.ok(self.client.post(allocation_url, allocation, format='json', **auth))
            self.assertEqual(self.ok(self.client.post(allocation_url, allocation, format='json', **auth)), result)
            with store_context(self.second):
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            second = {**allocation, 'request_id': str(uuid4()), 'amount': shortfall - partial_allocation}
            self.ok(self.client.post(allocation_url, second, format='json', **auth))
        self.assertTrue(self.ok(self.client.get(status_url, **auth))['fully_funded'])
        with store_context(self.second):
            if shortfall and not team_prefund:
                self.assertTrue(process_order(order_id))
                self.assertFalse(process_order(order_id))
            else:
                process_order(order_id)
                process_order(order_id)
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            shop_income = 185 if sufficient else 0
            movements = [('PAY', -paid_amount, 100)]
            if refund_after_start:
                incomes = [incomes[0] - 200]
                movements.append(('REFUND', 200, 100))
            movements += [('INCOME', income, 100) for income in incomes]
            if shop_income:
                movements.append(('SHOP_INCOME', shop_income, 100))
            self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')), movements)
            for wallet, income in zip(provider_wallets, incomes, strict=True):
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, income)
            shop.refresh_from_db()
            self.assertEqual(shop.balance, shop_income)
            self.assertEqual(AdminOrderSerializer(order).data['precise_income']['settlement_store_funding'], shortfall)
            fee = order.platform_service_fees.get()
            fee_basis = paid_amount - (200 if refund_after_start else 0)
            self.assertEqual((fee.status, fee.fee_coin_hundredths, fee.license_reference),
                             ('ACCRUED', fee_basis // 100, str(license_.pk)))
            if refund_after_start:
                from orders.platform_service_fee_period import fee_period

                self.assertEqual(self.ok(self.admin.post(execute, refund_request, format='json')), refund_response)
                month = timezone.localdate(fee.settled_at).replace(day=1)
                period = fee_period(month)
                self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', 53))
                if shortfall:
                    original = order.service_funding_allocations.order_by('pk').first()
                    with transaction.atomic():
                        OrderPointsFundingAllocation.objects.filter(pk=original.pk).update(amount=original.amount + 1)
                        self.assertEqual(fee_period(month)['status'], 'REVIEW')
                        replay = self.admin.post(execute, refund_request, format='json')
                        self.assertNotEqual(replay.data['code'], 0, replay.data)
                        self.assertEqual(order.refund_records.count(), 1)
                        damaged = Order.objects.get(pk=order_id)
                        detail = AdminOrderSerializer(damaged).data
                        self.assertIsNone(detail['settlement_store_funding'])
                        self.assertIsNone((detail['precise_income'] or {}).get('settlement_store_funding'))
                        transaction.set_rollback(True)
            self.assertFalse(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
        with store_context(self.first):
            self.assertFalse(OrderPointsFundingAllocation.objects.exists())

    def _assert_staff_funding_evidence(self, order, order_id, player, status_url, auth,
                                       funding_terms, shortfall, graded, personal, providers, dispatch_body):
        from orders.staff_grab_funding import SHORTFALL_KEY

        with store_context(self.second):
            Order.objects.filter(pk=order_id).update(funding_terms={
                key: value for key, value in funding_terms.items() if key != SHORTFALL_KEY})
            self.assertIsNone(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
            self.assertEqual(self.client.get(status_url, **auth).data.get('errorCode'), 'POINTS_FUNDING_REVIEW')
            if shortfall:
                with self.assertRaisesMessage(SettlementError, '百分位订单的补资手续待核对'):
                    process_order(order_id)
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            Order.objects.filter(pk=order_id).update(funding_terms=funding_terms)
            if graded:
                from orders.staff_grab_level_commission import PAYMENT_KEY, SEATS_KEY

                damaged_seats = {**funding_terms, SEATS_KEY: funding_terms[SEATS_KEY] + '-不一致'}
                without_payment = {key: value for key, value in funding_terms.items() if key != PAYMENT_KEY}
                for damaged in (damaged_seats, without_payment):
                    Order.objects.filter(pk=order_id).update(funding_terms=damaged)
                    evidence = self.ok(self.admin.get(f'/api/admin/orders/{order_id}/'))['original_attribution']['financial_capture']
                    self.assertEqual(evidence['commission_rule_status'], 'REVIEW')
                    self.assertTrue(all(segment['commission_rule'] is None for segment in evidence['segments']))
                    self.assertEqual(self.client.get(status_url, **auth).data.get('errorCode'), 'POINTS_FUNDING_REVIEW')
                Order.objects.filter(pk=order_id).update(funding_terms=damaged_seats)
                with self.assertRaisesMessage(SettlementError, '原档位或门店默认分账待核对'):
                    process_order(order_id)
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                Order.objects.filter(pk=order_id).update(funding_terms=funding_terms)
            if personal and shortfall:
                assignment = order.providers.get(provider_account=providers[-1][1])
                snapshot = assignment.game_commission_snapshot
                identity = snapshot['qualification']
                other = order.providers.exclude(pk=assignment.pk).first()
                other_identity = other.game_commission_snapshot['qualification'] if other else {
                    'id': identity['id'] + 1, 'provider_id': identity['provider_id'] + 1}
                order.providers.filter(pk=assignment.pk).update(game_commission_snapshot={
                    **snapshot, 'qualification': {**identity, 'id': other_identity['id'], 'provider_id': other_identity['provider_id']}})
                retry = self.admin.post('/api/admin/orders/dispatch/', dispatch_body, format='json')
                self.assertEqual(retry.data['fundResult']['data']['id'], order_id)
                self.assertEqual(self.client.get(status_url, **auth).data.get('errorCode'), 'POINTS_FUNDING_REVIEW')
                with self.assertRaisesMessage(SettlementError, '原履约档位凭证待核对'):
                    process_order(order_id)
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                order.providers.filter(pk=assignment.pk).update(game_commission_snapshot=snapshot)

    def _staff_winner_refund_terms(self, order_id, order_path, player, *, amount, additional, retained, case_id=None):
        role = self.staff.admin_membership.roles.get()
        role.permissions += ['support:edit', 'order:settle']
        role.save(update_fields=['permissions'])
        if case_id is None:
            case_id = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order_id, 'affected_provider_account_ids': [self.provider.pk],
                'reason': '按原付款协商部分退款', 'client_request_id': str(uuid4()),
            }, format='json'))['id']
        path = f'/api/admin/aftersales/{case_id}/'
        terms = {'refund_units': amount, 'coin_units_per_coin': 100}
        preview = self.ok(self.admin.get(path + 'negotiation-preview/', terms))
        self.assertEqual(preview['provider_terms'][0]['additional_units'], additional)
        proposal = self.ok(self.admin.post(path + 'negotiation-proposal/', {
            **terms, 'request_id': str(uuid4()), 'expected_version': 0, 'explanation': '按原付款退回',
            'provider_terms': [{'account_id': self.provider.pk, 'retained_units': retained}],
        }, format='json'))
        for participant in (self.boss, player):
            self.ok(participant.post(order_path + 'negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        body = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
        execute = path + 'negotiation-execution/'
        return execute, body

    def _refund_staff_team(self, order_id, order_path, players, accounts, reviewer, *, both, rounds, full=False,
                           partial_overage=False, full_remainder=False, funding=None, prefund=False, promo=False, recover=False,
                           complete_in_case=False, pay_before_refund=False, pay_before_followup=False):
        from console.deposit_clearance import _verified_ordinary_negotiated_person
        from console.serializers import AdminOrderSerializer
        from orders.grab_original_facts import original_amount_facts
        from orders.grab_round_facts import latest_round_state
        from orders.platform_service_fee_period import fee_period

        role = self.staff.admin_membership.roles.get()
        role.permissions += ['support:edit', 'order:settle']
        if recover:
            role.permissions += ['escort:view', 'escort:deposit_topup', 'wallet:adjust']
        role.save(update_fields=['permissions'])
        order = Order.objects.get(pk=order_id)
        if funding:
            allocation_url, allocation, auth = funding
            status_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
        self.ok(players[0].post(order_path + 'start/', {'entry_image': screenshot()}, format='multipart'))
        if prefund:
            before_team = self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4())}, format='json', **auth)
            self.assertNotEqual(before_team.data['code'], 0, before_team.data)
            self.assertFalse(order.service_funding_allocations.exists())
        self.ok(players[1].post(order_path + 'start/', {'entry_image': screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.assertEqual(order.status, order.Status.IN_SERVICE)
        recovery_profiles = {}
        if recover:
            recovery_accounts = accounts[1:] if pay_before_followup else accounts if both or partial_overage else accounts[:1]
            for account in recovery_accounts:
                from users.models import EscortProfile
                profile = EscortProfile.objects.get(account_id=account)
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_paid'])
                self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': profile.effective_deposit_required, 'reason': '登记隔离本店实缴押金',
                    'reference': f'STAFF-TEAM-CASH-{account}', 'client_request_id': str(uuid4()),
                }, format='json'))
                wallet = Wallet.objects.get(account_id=account)
                self.ok(self.admin.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
                    'amount': 20, 'coin_units_per_coin': 100, 'remark': '隔离退款可用余额',
                    'client_request_id': str(uuid4()),
                }, format='json'))
                profile.refresh_from_db()
                recovery_profiles[account] = (profile, wallet, profile.deposit_paid_hundredths)
        prefund_total = 0
        reservation_count = 0
        if prefund:
            first_allocation = {**allocation, 'request_id': str(uuid4())}
            for records, fields in (
                (order.work_stints.filter(account_id=accounts[0]), {'entry_image': ''}),
                (order.status_logs.filter(action='START'), {'operator_account': None}),
                (order.status_logs.filter(action='START'), {'created_at': timezone.now() + timedelta(hours=1)}),
            ):
                with transaction.atomic():
                    self.assertEqual(records.update(**fields), 1)
                    rejected = self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4())},
                                                format='json', **auth)
                    self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                    self.assertFalse(order.service_funding_allocations.exists())
                    transaction.set_rollback(True)
            if promo == 'principal-first':
                earlier_claim = self.ok(self.post('xinan', {**self.data, 'request_id': str(uuid4()),
                    'external_reference': 'STAFF-TEAM-EARLIER-RECEIPT', 'amount': 20}))['claim_id']
                self.ok(self.action(earlier_claim, 'verify', {'request_id': str(uuid4())}))
                earlier_url = f'/api/admin/platform/pass-refund-repayments/xinan/{earlier_claim}/service-allocation'
                self.ok(self.client.post(earlier_url, {**allocation, 'amount': 200,
                    'request_id': str(uuid4())}, format='json', **auth))
                first_allocation['amount'] -= 200
            receipt = self.ok(self.client.post(allocation_url, first_allocation, format='json', **auth))
            self.assertEqual(receipt['amount'], first_allocation['amount'])
            prefund_total = allocation['amount']
            reservation_count = 2 if promo == 'principal-first' else 1
            self.assertFalse(process_order(order_id))
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        affected = accounts if both else accounts[:1]
        case = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order_id, 'affected_provider_account_ids': affected,
            'reason': '双陪按原席位确认退款', 'client_request_id': str(uuid4()),
        }, format='json'))
        if prefund:
            blocked = self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4())}, format='json', **auth)
            self.assertNotEqual(blocked.data['code'], 0, blocked.data)
            self.assertEqual(order.service_funding_allocations.count(), reservation_count)
        if pay_before_refund:
            for player in players:
                self.ok(player.post(order_path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            report = order.provider_reports.get(provider_account_id=accounts[1])
            report_path = f'/api/wallet/reports/{report.pk}/'
            self.ok(players[1].post(report_path + 'images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(players[1].post(report_path + 'submit/', {}, format='json'))
            self.ok(reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            process_order(order_id)
            first_credit = order.transactions.get(tx_type='INCOME')
            self.assertEqual((first_credit.wallet.account_id, first_credit.amount, first_credit.coin_units_per_coin),
                             (accounts[1], 1349, 100))
            self.assertFalse(order.platform_service_fees.exists())
            self.assertFalse(order.refund_records.exists())
        path = f'/api/admin/aftersales/{case["id"]}/'
        if full:
            first_refund = order.precise_settlement.paid_amount
        elif partial_overage and both:
            first_refund = 2800
        elif recover and not pay_before_followup:
            first_refund = 2700 if both else 1400
        else:
            first_refund = 1200 if promo == 'principal-first' else 1300 if promo else 200 if funding and not both else 500
        terms = {'refund_units': first_refund, 'coin_units_per_coin': 100}
        preview = self.ok(self.admin.get(path + 'negotiation-preview/', terms))
        burden = ((first_refund + 199) // 200) * 100 if both else first_refund
        rounding = 2 * burden - first_refund if both else 0
        self.assertEqual({row['account_id']: (row['original_income_units'], row['burden_units'], row['additional_units'])
                          for row in preview['provider_terms']},
                         {account: (1349, burden, max(0, burden - 1349)) for account in affected})
        proposal = self.ok(self.admin.post(path + 'negotiation-proposal/', {
            **terms, 'request_id': str(uuid4()), 'expected_version': 0, 'explanation': '逐席按本单待结承担',
            'provider_terms': [{'account_id': account, 'retained_units': max(0, 1349 - burden)} for account in affected],
        }, format='json'))
        decision = {'proposal_id': proposal['id'], 'accepted': True}
        if not both:
            rejected = players[1].post(order_path + 'negotiation-proposal/', decision, format='json')
            self.assertNotEqual(rejected.data['code'], 0, rejected.data)
        for participant in (self.boss, *(players if both else players[:1])):
            self.ok(participant.post(order_path + 'negotiation-proposal/', decision, format='json'))
        execute = path + 'negotiation-execution/'
        body = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
        winner = latest_round_state(order_id, seats=2)
        if pay_before_refund:
            from wallet.models import SettlementClockEvidence

            first_share = order.precise_settlement.shares.get(provider_account_id=accounts[1])
            paid_clock = SettlementClockEvidence.objects.get(order=order, subject_type='PRECISE_SHARE',
                                                            subject_id=first_share.pk, operation='PERSON')
            action = OrderPointsFundingAction.objects.get(allocation_id=receipt['allocation_id'])
            original_operations = PlatformPointsFundingOperation.objects.using('default').filter(tenant_action_id=action.pk)
            with control_transaction.atomic(using='default'):
                self.assertEqual(original_operations.update(completed_at=paid_clock.observed_at + timedelta(seconds=1)), 1)
                rejected = self.admin.post(execute, body, format='json')
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertFalse(order.refund_records.exists())
                self.assertEqual(order.transactions.get(tx_type='INCOME').pk, first_credit.pk)
                control_transaction.set_rollback(True, using='default')
            with transaction.atomic():
                Transaction.objects.filter(pk=first_credit.pk).update(coin_units_per_coin=10)
                rejected = self.admin.post(execute, body, format='json')
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertFalse(order.refund_records.exists())
                transaction.set_rollback(True)
        if not both and not rounds and not funding:
            with transaction.atomic():
                type(winner).objects.filter(pk=winner.pk).update(status='REVIEW')
                rejected = self.admin.post(execute, body, format='json')
                self.assertNotEqual(rejected.data['code'], 0)
                self.assertFalse(order.refund_records.exists())
                transaction.set_rollback(True)
            with transaction.atomic():
                PointLedger.objects.create(account=self.account, order=order, event_key=f'order:{order.pk}:points',
                    kind='EARN', amount=100, balance_after=100, remark='隔离异常消费积分凭证')
                rejected = self.admin.post(execute, body, format='json')
                self.assertNotEqual(rejected.data['code'], 0)
                self.assertFalse(order.refund_records.exists())
                transaction.set_rollback(True)
        if recover and not pay_before_followup:
            profile, _, _ = recovery_profiles[affected[-1]]
            records = type(profile).objects.filter(pk=profile.pk)
            records.update(deposit_paid=profile.deposit_paid + 1)
            try:
                rejected = self.admin.post(execute, body, format='json')
                self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertIn('押金', rejected.data['msg'])
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(order.funding_allocations.exclude(refunded_amount=0).exists())
                for _, wallet, _ in recovery_profiles.values():
                    self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 20)
            finally:
                records.update(deposit_paid=profile.deposit_paid)
        if full or (partial_overage and both) or pay_before_refund:
            append = receipt_usage_ledger.append_locked
            before = Wallet.objects.get(pk=self.wallet.pk).balance

            def fail_release(*args, **kwargs):
                if kwargs.get('kind') == 'RELEASE_100':
                    raise ValidationError('隔离整单退款释放失败')
                return append(*args, **kwargs)

            with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_release):
                rejected = self.admin.post(execute, body, format='json')
            self.assertNotEqual(rejected.data['code'], 0, rejected.data)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(OrderPreciseFundingRelease.objects.filter(allocation__service_order=order).exists())
            self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, before)
            if pay_before_refund:
                self.assertEqual(order.transactions.get(tx_type='INCOME').pk, first_credit.pk)
                self.assertFalse(order.funding_allocations.exclude(refunded_amount=0).exists())
            for profile, wallet, deposit_before in recovery_profiles.values():
                profile.refresh_from_db()
                wallet.refresh_from_db()
                self.assertEqual((profile.deposit_paid_hundredths, wallet.balance), (deposit_before, 20))
        result = self.ok(self.admin.post(execute, body, format='json'))
        if recover and not pay_before_followup:
            refund = order.refund_records.get()
            external = burden - 1349
            deposit = external - 20
            self.assertEqual(refund.recovered_amount, external * len(affected))
            for account in affected:
                profile, wallet, deposit_before = recovery_profiles[account]
                deficit = refund.deposit_deficits.get(account_id=account)
                row = refund.negotiation_execution.shares.get(account_id=account)
                self.assertEqual((row.pending_deduction, row.wallet_deduction, row.deposit_deduction), (1349, 20, deposit))
                profile.refresh_from_db()
                wallet.refresh_from_db()
                self.assertEqual((wallet.balance, profile.deposit_paid_hundredths, deficit.amount_hundredths),
                                 (0, deposit_before - deposit, deposit))
        self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
        order.refresh_from_db()
        if pay_before_refund:
            self.assertEqual(order.status, order.Status.COMPLETED)
            refund = order.refund_records.get()
            self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin), (1300, 100))
            self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                             {'PREPAID': 1200, 'GIFT': 100, 'COMPENSATION': 0})
            self.assertEqual(list(OrderPreciseFundingRelease.objects.filter(refund=refund)
                                  .values_list('allocation_id', 'amount')), [(receipt['allocation_id'], 100)])
            self.assertEqual(order.transactions.get(tx_type='INCOME').pk, first_credit.pk)
            self._approve_staff_negotiated_refund(order, players[0], reviewer, account=accounts[0])
            process_order(order_id)
            self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                             {accounts[0]: 49, accounts[1]: 1349})
            self.assertTrue(order.transactions.filter(pk=first_credit.pk, amount=1349).exists())
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.status, fee.fee_coin_hundredths), ('ACCRUED', 16))
            period = fee_period(timezone.localdate(fee.settled_at).replace(day=1))
            self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', 16))
            status = self.ok(self.client.get(status_url, **auth))
            self.assertEqual((status['required_units'], status['allocated_units'], status['remaining_units']), (1398, 1398, 0))
            reconciliation_url = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'
            allocation_receipt = OrderPointsFundingAllocation.objects.get(pk=receipt['allocation_id']).receipt

            def available_funding():
                reconciliation = self.ok(self.client.get(reconciliation_url, **auth))
                row = next(item['receipt'] for item in reconciliation['claims']
                           if item['receipt'] and item['receipt']['id'] == allocation_receipt.pk)
                return reconciliation['status'], row['unallocated_coin_hundredths']

            self.assertEqual(available_funding(), ('OK', 602))
            late_confirmation = paid_clock.observed_at + timedelta(microseconds=1)
            self.assertLess(late_confirmation, refund.created_at)
            with control_transaction.atomic(using='default'):
                self.assertEqual(original_operations.update(completed_at=late_confirmation), 1)
                self.assertEqual(available_funding(), ('REVIEW', None))
                control_transaction.set_rollback(True, using='default')
            case_record = refund.negotiation_execution.proposal.case
            with transaction.atomic():
                type(case_record).objects.filter(pk=case_record.pk).update(
                    history=[entry for entry in case_record.history if entry.get('status') != 'OPEN'])
                self.assertEqual(self.admin.get(execute, body).status_code, 400)
                transaction.set_rollback(True)
            self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
            self.assertEqual(order.refund_records.count(), 1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('staff-team-first-paid-refund-replay'))
                self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
                self.assertTrue(resume_wallet_writes('staff-team-first-paid-refund-replay', expected_coin_units=10))
            print(f'{order.pk=} {refund.pk=} {first_credit.pk=} {fee.pk=} {receipt["allocation_id"]=}', flush=True)
            return
        self.assertEqual(order.status, order.Status.COMPLETED if both else order.Status.IN_SERVICE)
        if full or (partial_overage and both):
            self.assertEqual(order.payment_status, order.PaymentStatus.REFUNDED if full else order.PaymentStatus.PARTIALLY_REFUNDED)
            self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin), (first_refund, 100))
            self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                             {'PREPAID': 1200, 'GIFT': 800, 'COMPENSATION': 900 if full else 800})
            self.assertEqual(list(OrderPreciseFundingRelease.objects.filter(refund=refund)
                                  .values_list('allocation_id', 'amount')), [(receipt['allocation_id'], 1498)])
            self.assertEqual(self.ok(self.client.post(allocation_url, first_allocation, format='json', **auth)), receipt)
            status = self.ok(self.client.get(status_url, **auth))
            self.assertEqual((status['required_units'], status['allocated_units'], status['remaining_units']), (0, 0, 0))
            self.assertEqual(refund.negotiation_execution.rounding_to_store_units, 10 if full else 0)
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            for player, account in zip(players, accounts, strict=True):
                self._approve_staff_negotiated_refund(order, player, reviewer, account=account)
            process_order(order_id)
            self.assertFalse(process_order(order_id))
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            execution = refund.negotiation_execution
            execution.refresh_from_db()
            self.assertEqual(execution.shop_transaction.amount, 202 if full else 102)
            if full:
                self.assertEqual(execution.rounding_transaction.amount, 100)
            else:
                self.assertIsNone(execution.rounding_transaction_id)
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.status, fee.fee_coin_hundredths), ('NOT_DUE', 0) if full else ('ACCRUED', 1))
            period = fee_period(timezone.localdate(fee.settled_at).replace(day=1))
            self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', 0 if full else 1))
            self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
            another = self.client.post(allocation_url, {**allocation, 'request_id': str(uuid4()), 'amount': 1},
                                       format='json', **auth)
            self.assertNotEqual(another.data['code'], 0, another.data)
            self.assertEqual(order.service_funding_allocations.count(), 1)
            print(f'{order.pk=} {refund.pk=} {execution.pk=} {fee.pk=} {receipt["allocation_id"]=}', flush=True)
            return
        if prefund:
            self.assertEqual(self.ok(self.client.post(allocation_url, first_allocation, format='json', **auth)), receipt)
            status = self.ok(self.client.get(status_url, **auth))
            first_release = first_refund - 1200 if promo else 0
            self.assertEqual((status['required_units'], status['allocated_units']),
                             (1498 - first_release, min(1498 - first_release, prefund_total)) if promo else (98, 49))
            if promo:
                self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                                 {'PREPAID': 1200, 'GIFT': first_release, 'COMPENSATION': 0})
                self.assertEqual(list(OrderPreciseFundingRelease.objects.filter(refund__order=order)
                    .values_list('allocation_id', 'amount')),
                    [(receipt['allocation_id'], first_release)] if first_release and prefund_total == 1498 else [])
        if not both:
            self.assertEqual(order.provider_account_id, accounts[1])
            if not rounds:
                self.ok(players[1].post(order_path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
        gross_refund = first_refund
        burdens = {account: burden if account in affected else 0 for account in accounts}
        if rounds:
            second_refund = 1500 if full_remainder else 1400 if partial_overage else 1200 if promo or recover else 300 if funding else 400
            second = self.ok(self.admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order_id, 'affected_provider_account_ids': accounts[1:],
                'reason': '第二席按原付款追加退款', 'client_request_id': str(uuid4()),
            }, format='json'))
            self.assertEqual(second['id'], case['id'])
            if complete_in_case:
                self.ok(players[1].post(order_path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
                order.refresh_from_db()
                natural_completed_at = order.completed_at
                self.assertEqual(order.status, order.Status.COMPLETED)
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            if pay_before_followup:
                self._approve_staff_negotiated_refund(order, players[0], reviewer, account=accounts[0])
                process_order(order_id)
                prior_credit = order.transactions.get(tx_type='INCOME')
                self.assertEqual((prior_credit.wallet.account_id, prior_credit.amount, prior_credit.coin_units_per_coin),
                                 (accounts[0], 149, 100))
                self.assertFalse(order.platform_service_fees.exists())
            if full_remainder:
                too_much = self.admin.get(path + 'negotiation-preview/', {**terms, 'refund_units': second_refund + 100})
                self.assertEqual(too_much.status_code, 400, too_much.data)
                self.assertEqual(order.refund_records.count(), 1)
            amendment = self.ok(self.admin.post(path + 'negotiation-proposal/', {
                **terms, 'refund_units': second_refund, 'request_id': str(uuid4()), 'expected_version': 1,
                'explanation': '第二轮由另一原席承担',
                'provider_terms': [{'account_id': accounts[1], 'retained_units': max(0, 1349 - second_refund)}],
            }, format='json'))
            for participant in (self.boss, players[1]):
                self.ok(participant.post(order_path + 'negotiation-proposal/',
                    {'proposal_id': amendment['id'], 'accepted': True}, format='json'))
            second_body = {'proposal_id': amendment['id'], 'client_request_id': str(uuid4())}
            if pay_before_followup:
                from wallet.models import SettlementClockEvidence

                first_share = order.precise_settlement.shares.get(provider_account_id=accounts[0])
                paid_clock = SettlementClockEvidence.objects.get(order=order, subject_type='PRECISE_SHARE',
                                                                subject_id=first_share.pk, operation='PERSON')
                for records, values in (
                    (order.transactions.filter(pk=prior_credit.pk), {'coin_units_per_coin': 10}),
                    (SettlementClockEvidence.objects.filter(pk=paid_clock.pk),
                     {'observed_at': paid_clock.observed_at + timedelta(microseconds=1)}),
                ):
                    with transaction.atomic():
                        self.assertEqual(records.update(**values), 1)
                        rejected = self.admin.post(execute, second_body, format='json')
                        self.assertEqual(rejected.status_code, 400, rejected.data)
                        self.assertEqual(order.refund_records.count(), 1)
                        self.assertFalse(OrderPreciseFundingRelease.objects.filter(refund__order=order).exists())
                        transaction.set_rollback(True)
            if promo and prefund_total == 1498:
                append = receipt_usage_ledger.append_locked
                before = Wallet.objects.get(pk=self.wallet.pk).balance

                def fail_release(*args, **kwargs):
                    if kwargs.get('kind') == 'RELEASE_100':
                        raise ValidationError('隔离用例第二轮释放失败')
                    return append(*args, **kwargs)

                with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_release):
                    rejected = self.admin.post(execute, second_body, format='json')
                self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertEqual(order.refund_records.count(), 1)
                self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, before)
                if pay_before_followup and partial_overage:
                    profile, wallet, deposit_before = recovery_profiles[accounts[1]]
                    profile.refresh_from_db()
                    wallet.refresh_from_db()
                    self.assertEqual((wallet.balance, profile.deposit_paid_hundredths), (20, deposit_before))
                    self.assertEqual(order.transactions.get(tx_type='INCOME').pk, prior_credit.pk)
                self.assertEqual(self.ok(self.admin.get(execute, body)), result)
            second_result = self.ok(self.admin.post(execute, second_body, format='json'))
            if complete_in_case:
                order.refresh_from_db()
                self.assertEqual(order.completed_at, natural_completed_at)
                self.assertFalse(order.refund_records.latest('id').negotiation_execution.completed_by_negotiation)
            if pay_before_followup:
                later = order.refund_records.get(client_request_id=second_body['client_request_id'])
                early_seat = next(row for row in later.negotiated_allocation if row['account_id'] == accounts[0])
                self.assertEqual((early_seat['amount'], early_seat['retained'], early_seat['settled']), (0, 149, True))
                action = OrderPointsFundingAction.objects.get(allocation_id=receipt['allocation_id'])
                finance_operation = PlatformPointsFundingOperation.objects.using('default').filter(tenant_action_id=action.pk)
                late_confirmation = paid_clock.observed_at + timedelta(microseconds=1)
                self.assertLess(late_confirmation, later.created_at)
                with control_transaction.atomic(using='default'):
                    self.assertEqual(finance_operation.update(completed_at=late_confirmation), 1)
                    for request in (body, second_body):
                        self.assertEqual(self.admin.get(execute, request).status_code, 400)
                    reconciled = self.ok(self.client.get(
                        '/api/admin/platform/pass-refund-repayments/xinan/reconciliation', **auth))
                    self.assertEqual(reconciled['status'], 'REVIEW')
                    self.assertTrue(all(row['receipt']['unallocated_amount'] is None
                                        for row in reconciled['claims'] if row['receipt']))
                    control_transaction.set_rollback(True, using='default')
            if partial_overage:
                later = order.refund_records.get(client_request_id=second_body['client_request_id'])
                row = later.negotiation_execution.shares.get(account_id=accounts[1])
                self.assertEqual((row.pending_deduction, row.wallet_deduction, row.deposit_deduction),
                                 (1349, 20, second_refund - 1349 - 20))
                if pay_before_followup:
                    refund = later
                    profile, wallet, deposit_before = recovery_profiles[accounts[1]]
                    deficit = refund.deposit_deficits.get(account_id=accounts[1])
                    profile.refresh_from_db()
                    wallet.refresh_from_db()
                    self.assertEqual((refund.recovered_amount, wallet.balance,
                                      profile.deposit_paid_hundredths, deficit.amount_hundredths),
                                     (51, 0, deposit_before - 31, 31))
                    self.assertEqual(order.transactions.get(tx_type='INCOME').pk, prior_credit.pk)
            self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
            self.assertEqual(self.ok(self.admin.post(execute, second_body, format='json')), second_result)
            if complete_in_case:
                from orders.models import OrderStatusLog

                completed_log = order.status_logs.get(action=OrderStatusLog.Action.COMPLETE,
                    operator_account_id=accounts[1], to_status=order.Status.COMPLETED)
                with transaction.atomic():
                    OrderStatusLog.objects.filter(pk=completed_log.pk).update(operator_account_id=None)
                    disputed = self.admin.post(execute, second_body, format='json')
                    self.assertNotEqual(disputed.data.get('code'), 0, disputed.data)
                    self.assertEqual(order.refund_records.count(), 2)
                    transaction.set_rollback(True)
                with transaction.atomic():
                    aftersale = order.aftersales.get()
                    aftersale.history = [{**entry, 'affected_provider_account_ids': accounts[:1]}
                        if entry.get('status') == 'OPEN' and entry.get('client_request_id') == aftersale.client_request_id
                        else entry for entry in aftersale.history]
                    aftersale.save(update_fields=['history'])
                    disputed = self.admin.post(execute, second_body, format='json')
                    self.assertNotEqual(disputed.data.get('code'), 0, disputed.data)
                    self.assertEqual(order.refund_records.count(), 2)
                    transaction.set_rollback(True)
                self.assertEqual(self.ok(self.admin.post(execute, second_body, format='json')), second_result)
            order.refresh_from_db()
            self.assertEqual(order.status, order.Status.COMPLETED)
            if full_remainder:
                self.assertEqual(order.payment_status, order.PaymentStatus.REFUNDED)
                case_after = order.aftersales.get()
                self.assertEqual(case_after.status, 'REFUNDED')
                self.assertEqual([event['status'] for event in case_after.history
                                  if event['status'] in ('PARTIALLY_REFUNDED', 'REFUNDED')],
                                 ['PARTIALLY_REFUNDED', 'REFUNDED'])
            self.assertEqual(list(order.refund_records.order_by('pk').values_list('amount', flat=True)),
                             [first_refund // 10, second_refund // 10])
            gross_refund += second_refund
            affected = accounts
            burdens[accounts[1]] = second_refund
        if funding:
            status = self.ok(self.client.get(status_url, **auth))
            promo_required = max(0, 1498 - (gross_refund - 1200)) if promo else 0
            self.assertEqual((status['required_units'], status['allocated_units']),
                             (promo_required, min(promo_required, prefund_total)) if promo else (98, prefund_total))
            early = self.client.post(allocation_url, allocation, format='json', **auth)
            self.assertNotEqual(early.data['code'], 0, early.data)
            self.assertEqual(order.service_funding_allocations.count(), reservation_count)
        with ExitStack() as settlement:
            if rounds and not funding:
                from engagement.license_refund_vip_review import record_locked

                def record_during_outage(*args, **kwargs):
                    with patch('stores.license_snapshot.business_status', side_effect=DatabaseError('isolated VIP outage')):
                        return record_locked(*args, **kwargs)

                settlement.enter_context(self.settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True))
                settlement.enter_context(patch('engagement.license_refund_vip_review.record_locked',
                                              side_effect=record_during_outage))
            for player, account in zip(players, accounts, strict=True):
                if pay_before_followup and account == accounts[0]:
                    continue
                report = order.provider_reports.get(provider_account_id=account)
                report_url = f'/api/wallet/reports/{report.pk}/'
                for kind in (('COMPLETION', 'RESULT') if account in affected else ('RESULT',)):
                    self.ok(player.post(report_url + 'images/', {'kind': kind, 'image': screenshot()}, format='multipart'))
                self.ok(player.post(report_url + 'submit/', {}, format='json'))
                self.ok(reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            if promo and prefund_total < promo_required:
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                self.ok(self.client.post(allocation_url, {**first_allocation, 'request_id': str(uuid4()),
                    'amount': promo_required - prefund_total}, format='json', **auth))
                self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
                self.assertTrue(self.ok(self.client.get(status_url, **auth))['fully_funded'])
            if funding and not promo:
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                self.assertTrue(self.ok(players[0].get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
                if not prefund:
                    first_allocation = {**allocation, 'request_id': str(uuid4())}
                    receipt = self.ok(self.client.post(allocation_url, first_allocation, format='json', **auth))
                self.assertEqual(self.ok(self.client.post(allocation_url, first_allocation, format='json', **auth)), receipt)
                pending = self.ok(self.client.get(status_url, **auth))
                self.assertEqual((pending['allocated_units'], pending['remaining_units']), (49, 49))
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                final_allocation = {**first_allocation, 'request_id': str(uuid4())}
                if rounds:
                    operation = PlatformPointsFundingOperation.objects.using('default').filter(
                        request_id=final_allocation['request_id'])
                    create_audit = PlatformAuditEvent.objects.create

                    def lose_completion(**fields):
                        if fields['action'] == 'points_funding.allocate_completed':
                            raise DatabaseError('隔离双陪用例补资完成未提交')
                        return create_audit(**fields)

                    with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=lose_completion):
                        interrupted = self.client.post(allocation_url, final_allocation, format='json', **auth)
                    self.assertEqual(interrupted.data.get('errorCode'), 'POINTS_FUNDING_UNCERTAIN')
                    self.assertIsNone(operation.get().completed_at)
                    self.assertEqual(order.service_funding_allocations.count(), 2)
                    self.assertEqual(self.client.get(status_url, **auth).data.get('errorCode'), 'POINTS_FUNDING_REVIEW')
                    self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
                    with self.assertRaisesMessage(SettlementError, '门店补资待核对'):
                        process_order(order_id)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                self.ok(self.client.post(allocation_url, final_allocation, format='json', **auth))
                self.assertTrue(self.ok(self.client.get(status_url, **auth))['fully_funded'])
                self.assertEqual(order.service_funding_allocations.count(), 2)
            process_order(order_id)
        self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                         {'PREPAID': 1200, 'GIFT': min(gross_refund - 1200, 800),
                          'COMPENSATION': max(0, gross_refund - 2000)} if promo
                         else {'PREPAID': gross_refund, 'GIFT': 0, 'COMPENSATION': 0})
        if promo:
            second_release = min(second_refund, 1498 - first_release) if rounds else 0
            release_amounts = [amount for amount in (first_release, second_release)
                               if amount and prefund_total == 1498]
            release_expected = [(receipt['allocation_id'], amount) for amount in release_amounts]
            if pay_before_followup and partial_overage:
                earliest = order.service_funding_allocations.order_by('pk').first()
                release_expected = [(receipt['allocation_id'], 1298), (earliest.pk, 102)]
            self.assertEqual(list(OrderPreciseFundingRelease.objects.filter(refund__order=order).order_by('pk')
                .values_list('allocation_id', 'amount')), release_expected)
            order.refresh_from_db()
            self.assertEqual(order.funding_award_refunded_principal, 1200)
            self.assertFalse(PointLedger.objects.filter(order=order, event_key=f'order:{order.pk}:points').exists())
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {account: 1349 - burdens[account] for account in accounts if burdens[account] < 1349})
        if pay_before_followup:
            self.assertEqual(order.transactions.get(tx_type='INCOME', wallet__account_id=accounts[0]).pk, prior_credit.pk)
        self.assertEqual(list(order.transactions.filter(tx_type='SHOP_INCOME').order_by('pk').values_list('amount', flat=True)),
                         ([202] if full_remainder else [102] if partial_overage and not pay_before_followup
                          else [] if funding else [2])
                         + ([rounding] if rounding else []))
        if funding:
            order.refresh_from_db()
            precise_income = AdminOrderSerializer(order).data['precise_income']
            self.assertEqual((precise_income['coin_units_per_coin'], precise_income['settlement_store_funding']),
                             (100, promo_required if promo else 98))
            self.assertFalse(self.ok(players[0].get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
        fee = order.platform_service_fees.get()
        net = 2900 - gross_refund
        self.assertEqual((fee.net_original_coin_hundredths, fee.fee_coin_hundredths), (net, net // 100))
        if full_remainder:
            self.assertEqual(fee.status, 'NOT_DUE')
        period = fee_period(timezone.localdate(fee.settled_at).replace(day=1))
        self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', net // 100))
        self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
        if full_remainder:
            with transaction.atomic():
                order.aftersales.filter(pk=case_after.pk).update(status='PARTIALLY_REFUNDED')
                for request in (body, second_body):
                    damaged = self.admin.get(execute, request)
                    self.assertNotEqual(damaged.data['code'], 0, damaged.data)
                self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['status'], 'REVIEW')
                transaction.set_rollback(True)
        facts = original_amount_facts(accounts, as_of=timezone.now())
        self.assertEqual({account: facts[account].amount for account in accounts},
                         {account: 0 if full_remainder else 150 - burdens[account] // 10 for account in accounts})
        for assignment in order.providers.all():
            verified, person = _verified_ordinary_negotiated_person(order, assignment)
            self.assertTrue(verified)
            amount = max(0, 1349 - burdens[assignment.provider_account_id])
            self.assertEqual(person.income_transaction.amount if person and person.income_transaction else 0, amount)
        if recover:
            from orders.precise_team_recovery import WALLET_EVIDENCE
            from wallet.cash_deposits import verify_cash_deposit_balance

            for profile, wallet, _ in recovery_profiles.values():
                profile.refresh_from_db()
                wallet.refresh_from_db()
                verify_cash_deposit_balance(profile, wallet, get_platform_wallet())
            invalid_recovery = [
                (order.refund_records.filter(pk=refund.pk),
                 {'benefit_effects': {**refund.benefit_effects, WALLET_EVIDENCE: 'invalid'}}),
                (refund.deposit_deficits.filter(account_id=next(iter(recovery_profiles))),
                 {'created_at': timezone.now() + timedelta(days=1)}),
            ]
            if pay_before_followup:
                invalid_recovery.append((order.refund_records.filter(pk=refund.pk),
                                         {'recovered_coin_units_per_coin': 10}))
            for records, fields in invalid_recovery:
                with transaction.atomic():
                    self.assertEqual(records.update(**fields), 1)
                    for profile, wallet, _ in recovery_profiles.values():
                        with self.assertRaisesMessage(ValueError, '原押金扣款凭证待核对'):
                            verify_cash_deposit_balance(profile, wallet, get_platform_wallet())
                    self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['status'], 'REVIEW')
                    if pay_before_followup:
                        reconciliation = self.ok(self.client.get(
                            '/api/admin/platform/pass-refund-repayments/xinan/reconciliation', **auth))
                        self.assertEqual(reconciliation['status'], 'REVIEW')
                        original_receipts = set(order.service_funding_allocations.values_list('receipt_id', flat=True))
                        self.assertEqual(len(original_receipts), 2)
                        remaining = {row['receipt']['id']: row['receipt']['unallocated_coin_hundredths']
                                     for row in reconciliation['claims']
                                     if row['receipt'] and row['receipt']['id'] in original_receipts}
                        self.assertEqual(remaining, dict.fromkeys(original_receipts))
                    transaction.set_rollback(True)
            if not both and not rounds:
                profile, wallet, original_deposit = recovery_profiles[affected[0]]
                self.ok(self.admin.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': 3, 'reason': '核实退款押金补缴',
                    'reference': f'STAFF-TEAM-CASH-REPAY-{profile.pk}', 'client_request_id': str(uuid4()),
                }, format='json'))
                deficit = refund.deposit_deficits.get()
                profile.refresh_from_db()
                self.assertEqual((deficit.remaining_hundredths, profile.deposit_paid_hundredths),
                                 (1, original_deposit - 1))
                self.assertIsNone(deficit.closed_at)
                verify_cash_deposit_balance(profile, wallet, get_platform_wallet())
        if rounds:
            self.assertEqual(self.ok(self.admin.post(execute, second_body, format='json')), second_result)
            if promo:
                self._assert_staff_team_promo_history(order, execute, [(body, result), (second_body, second_result)],
                                                    fee, first_refund, second_refund, promo_required)
            if partial_overage:
                print(f'{order.pk=} {fee.pk=} refunds={list(order.refund_records.values_list("pk", flat=True))}', flush=True)
            if pay_before_followup:
                reconciliation_url = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'
                self.assertEqual(self.ok(self.client.get(reconciliation_url, **auth))['status'], 'OK')
                latest_refund = order.refund_records.get(client_request_id=second_body['client_request_id'])
                latest_execution = latest_refund.negotiation_execution
                with transaction.atomic():
                    latest_execution.shares.update(settled_at=latest_execution.termination_processed_at - timedelta(microseconds=1))
                    self.assertEqual(self.admin.get(execute, second_body).status_code, 400)
                    reconciled = self.ok(self.client.get(reconciliation_url, **auth))
                    self.assertEqual(reconciled['status'], 'REVIEW')
                    self.assertTrue(all(row['receipt']['unallocated_amount'] is None
                                        for row in reconciled['claims'] if row['receipt']))
                    transaction.set_rollback(True)
                with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                    WalletBookWriteGate.objects.get_or_create(pk=1)
                    self.assertTrue(pause_wallet_writes('staff-team-round-two-paid-replay'))
                    for request, response in ((body, result), (second_body, second_result)):
                        self.assertEqual(self.ok(self.admin.post(execute, request, format='json')), response)
                    self.assertTrue(resume_wallet_writes('staff-team-round-two-paid-replay', expected_coin_units=10))
                self.assertEqual(order.refund_records.count(), 2)
                self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1 if partial_overage else 2)
                print(f'{order.pk=} {prior_credit.pk=} {fee.pk=} '
                      f'refunds={list(order.refund_records.order_by("pk").values_list("pk", flat=True))}', flush=True)
            with transaction.atomic():
                order.funding_allocations.filter(kind='PREPAID').update(refunded_amount=(1200 if promo else gross_refund) - 1)
                for request in (body, second_body):
                    rejected = self.admin.get(execute, request)
                    self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['status'], 'REVIEW')
                self.assertEqual(order.refund_records.count(), 2)
                self.assertEqual(_verified_ordinary_negotiated_person(order, order.providers.get(
                    provider_account_id=accounts[0])), (True, None))
                transaction.set_rollback(True)
            if not funding and not recover:
                self._review_staff_team_benefits(order)
            elif funding and not promo:
                with control_transaction.atomic(using='default'):
                    self.assertEqual(operation.update(completed_at=timezone.now() + timedelta(days=1)), 1)
                    for request in (body, second_body):
                        rejected = self.admin.get(execute, request)
                        self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                    self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['status'], 'REVIEW')
                    control_transaction.set_rollback(True, using='default')

    def _assert_staff_team_promo_history(self, order, execute, requests, fee, first_refund, second_refund, retained):
        from console.ordinary_followup_roi import costs
        from console.payroll_refund_performance import verify_refund_wallet_event
        from orders.platform_service_fee_period import fee_period
        from orders.precise_team_funding_release import SNAPSHOT_KEY
        from users.receipt_usage_sources import verify_allocations_for_read

        payable = order.precise_settlement.payment.created_at
        refunds = list(order.refund_records.order_by('pk'))
        first, second = [verify_refund_wallet_event(row) for row in refunds]
        self.assertEqual((first.amount, second.amount), (first_refund, second_refund))
        end = timezone.now() + timedelta(seconds=1)
        first_promo = (first_refund - 1200) // 10
        for start, stop, provider, promo in ((payable, first.created_at, 2698, 170),
                                             (first.created_at, second.created_at, -first_refund, -first_promo),
                                             (second.created_at, end, -second_refund, -second_refund // 10),
                                             (payable, end, 2698 - first_refund - second_refund,
                                              170 - first_promo - second_refund // 10)):
            self.assertEqual(costs(order.pk, start, stop),
                {'provider': provider, 'referral': 0, 'coin_units_per_coin': 100, 'gift_compensation': promo})
        allocations = list(order.service_funding_allocations.select_related('receipt').order_by('pk'))
        receipts = {allocation.receipt_id: allocation.receipt for allocation in allocations}
        used = sum(row.amount * 10 - receipt_usage_ledger.available_coin_hundredths(
            row, verify_allocations_for_read(row)) for row in receipts.values())
        self.assertEqual(used, retained)
        receipt = allocations[-1].receipt
        if len(receipts) == 2:
            from uuid import UUID

            op_id = UUID(allocations[0].request_key.removeprefix('points:'))
            with control_transaction.atomic(using='default'):
                self.assertEqual(PlatformPointsFundingOperation.objects.filter(pk=op_id)
                                 .update(tenant_action_id=None, completed_at=None), 1)
                with self.assertRaises(ValidationError):
                    verify_allocations_for_read(receipt)
                control_transaction.set_rollback(True, using='default')
        WalletBookWriteGate.objects.get_or_create(pk=1)
        with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertTrue(pause_wallet_writes('staff-team-release-replay'))
            for request, result in requests:
                self.assertEqual(self.ok(self.admin.post(execute, request, format='json')), result)
            self.assertTrue(resume_wallet_writes('staff-team-release-replay', expected_coin_units=10))
        if OrderPreciseFundingRelease.objects.filter(refund__order=order).exists():
            from console.models import AdminAuditLog

            first_proposal = refunds[0].negotiation_execution.proposal
            for records, fields in (
                (first_proposal.decisions.filter(role='PROVIDER'), {'accepted': False}),
                (AdminAuditLog.objects.filter(request_body__refund_id=refunds[0].pk), {'status_code': 400}),
                (order.funding_allocations.filter(kind='PREPAID'), {'refunded_amount': 1199}),
            ):
                with transaction.atomic():
                    self.assertEqual(records.update(**fields), 1)
                    with self.assertRaises(ValidationError):
                        verify_allocations_for_read(receipt)
                    self.assertIsNone(costs(order.pk, payable, end))
                    transaction.set_rollback(True)
        with transaction.atomic():
            changed = next(refund for refund in refunds if SNAPSHOT_KEY in refund.benefit_effects)
            damaged = {key: value for key, value in changed.benefit_effects.items() if key != SNAPSHOT_KEY}
            order.refund_records.filter(pk=changed.pk).update(benefit_effects=damaged)
            if OrderPreciseFundingRelease.objects.filter(refund=changed).exists():
                with self.assertRaises(ValidationError):
                    verify_allocations_for_read(receipt)
            self.assertIsNone(costs(order.pk, payable, end))
            self.assertEqual(fee_period(timezone.localdate(fee.settled_at).replace(day=1))['status'], 'REVIEW')
            transaction.set_rollback(True)

    def _review_staff_team_benefits(self, order):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from engagement.license_points_review import resolve_locked as resolve_points
        from engagement.license_refund_vip_review import resolve_locked as resolve_vip
        from engagement.models import LicenseConsumptionPointsDecision, LicenseRefundVipDecision

        order.refresh_from_db()
        refunds = list(order.refund_records.order_by('pk'))
        self.assertEqual([verify_refund_wallet_event(refund).amount for refund in refunds], [500, 400])
        vip = LicenseRefundVipDecision.objects.get(order=order)
        points = LicenseConsumptionPointsDecision.objects.get(order=order)
        self.assertEqual((vip.outcome, vip.refunded_units, order.funding_award_refunded_principal), ('UNKNOWN', 90, 900))
        self.assertEqual((points.outcome, points.points_amount), ('UNKNOWN', 270))
        actor = PlatformAccount.objects.get(username=f'service-fee-owner-{self.second.slug}')
        reason = '按两个原退款凭证复核授权'
        with transaction.atomic():
            reviewed = resolve_vip(vip.pk, request_id=uuid4(), actor_id=actor.pk, outcome='ALLOW', reason=reason)
            self.assertTrue(reviewed.vip_applied)
            request_id = uuid4()
            receipt = resolve_points(points.pk, request_id=request_id, actor_id=actor.pk, outcome='ALLOW', reason=reason)
            self.assertEqual(resolve_points(points.pk, request_id=request_id, actor_id=actor.pk,
                                            outcome='ALLOW', reason=reason).pk, receipt.pk)
        ledger = PointLedger.objects.get(order=order, kind='LICENSE_REVIEW_AWARD')
        self.assertEqual((receipt.points_ledger_id, ledger.amount, ledger.event_key),
                         (ledger.pk, 270, f'license-review:{points.pk}:award'))
        self.assertFalse(PointLedger.objects.filter(order=order, event_key=points.event_key).exists())

    def _assert_completed_staff_case(self, order_id, order_path, player, shortfall):
        from orders.platform_service_fee_period import fee_period

        role = self.staff.admin_membership.roles.get()
        role.permissions += ['support:edit', 'order:settle', 'report:view', 'report:audit']
        role.save(update_fields=['permissions'])
        report = self.complete_and_approve(order_path, order_id, player, started=True)
        order = Order.objects.get(pk=order_id)
        completed_at = order.completed_at
        started_at = order.in_service_at
        deadline = completed_at + timedelta(hours=1)
        self.assertTrue(self.ok(self.admin.get(f'/api/admin/orders/{order_id}/'))['can_open_completed_negotiation'])
        self.assertTrue(self.ok(self.boss.get(order_path))['can_aftersale'])
        client = self.admin if shortfall else self.boss
        url = '/api/admin/aftersales/open-negotiation/' if shortfall else order_path + 'aftersale/'
        opening = {'reason': '请按自然完工后的原售后申请核对', 'client_request_id': str(uuid4())}
        if shortfall:
            opening.update(order_id=order_id, affected_provider_account_ids=[self.provider.pk])
        with mysql_settlement_time(deadline), patch('django.utils.timezone.now', return_value=deadline - timedelta(seconds=1)):
            rejected = client.post(url, opening, format='json')
            self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertFalse(order.aftersales.exists())
        opened = self.ok(client.post(url, opening, format='json'))
        self.assertTrue(opened['completed_followup_supported'])
        case = order.aftersales.get()
        self.assertLessEqual(completed_at, case.created_at)
        self.assertLess(case.created_at, deadline)
        self.assertIn(OPENING_KEY, case.history[-1])
        self.assertNotIn(OPENING_KEY, opened['history'][-1])
        late = deadline + timedelta(seconds=1)
        refund_time = OrderRefund._meta.get_field('created_at')
        with mysql_settlement_time(late), patch.object(refund_time, '_get_default', return_value=late):
            self.assertEqual(self.ok(client.post(url, opening, format='json')), opened)
            self.assertFalse(process_order(order_id))
            self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
            self.assertFalse(order.platform_service_fees.exists())
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            with transaction.atomic():
                order.aftersales.update(history=[*case.history[:-1], {**case.history[-1], OPENING_KEY: 'invalid'}])
                rejected = client.post(url, opening, format='json')
                self.assertEqual(rejected.status_code, 409, rejected.data)
                transaction.set_rollback(True)
            order.aftersales.update(affected_provider_account_ids=[self.account.pk],
                history=[*case.history[:-1], {**case.history[-1], 'affected_provider_account_ids': [self.account.pk]}])
            try:
                rejected = client.post(url, opening, format='json')
                self.assertEqual(rejected.status_code, 409, rejected.data)
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
            finally:
                order.aftersales.update(affected_provider_account_ids=case.affected_provider_account_ids,
                                        history=case.history)
            execute, body = self._staff_winner_refund_terms(order_id, order_path, player, amount=200,
                                                           additional=0, retained=4915, case_id=case.pk)
            result = self.ok(self.admin.post(execute, body, format='json'))
            self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
        with mysql_settlement_time(late + timedelta(seconds=1)):
            self.assertTrue(process_order(order_id))
            self.assertEqual(self.ok(self.admin.get(execute, body)), result)
            fee = order.platform_service_fees.get()
            self.assertEqual(fee.fee_coin_hundredths, 53)
            month = timezone.localdate(fee.settled_at).replace(day=1)
            period = fee_period(month)
            self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', 53))
            with transaction.atomic():
                case.refresh_from_db()
                order.aftersales.update(history=[{**entry, OPENING_KEY: 'invalid'} if OPENING_KEY in entry else entry
                                               for entry in case.history])
                self.assertEqual(fee_period(month)['status'], 'REVIEW')
                transaction.set_rollback(True)
        order.refresh_from_db()
        refund = order.refund_records.get()
        execution = refund.negotiation_execution
        self.assertEqual((order.in_service_at, order.completed_at), (started_at, completed_at))
        self.assertGreater(refund.created_at, deadline)
        self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin),
                         (200, 100))
        self.assertFalse(execution.completed_by_negotiation)
        self.assertIsNone(order.providers.get().released_at)
        current_report = ProviderReport.objects.get(pk=report.pk)
        self.assertEqual((current_report.submitted_at, current_report.audited_at),
                         (report.submitted_at, report.audited_at))
        self.assertEqual(order.transactions.get(tx_type='INCOME').amount, 4915)
        self.assertEqual(sum(order.service_funding_allocations.values_list('amount', flat=True)), shortfall)
        self.assertFalse(OrderPreciseFundingRelease.objects.filter(refund__order=order).exists())

    def _refund_staff_winner_during_service(self, order_id, order_path, player):
        from engagement.models import OrderFundingAllocation
        from orders.models import OrderParticipationSegment

        execute, body = self._staff_winner_refund_terms(order_id, order_path, player, amount=200, additional=0, retained=4915)
        with transaction.atomic():
            OrderParticipationSegment.objects.filter(attribution__order_id=order_id).update(started_at=None)
            response = self.admin.post(execute, body, format='json')
            self.assertNotEqual(response.data['code'], 0, response.data)
            self.assertFalse(OrderRefund.objects.filter(order_id=order_id).exists())
            transaction.set_rollback(True)
        first = self.ok(self.admin.post(execute, body, format='json'))
        self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), first)
        allocations = OrderFundingAllocation.objects.filter(order_id=order_id)
        self.assertEqual(sum(row.refunded_amount for row in allocations.filter(kind='PREPAID')), 200)
        self.assertFalse(allocations.exclude(kind='PREPAID').exclude(refunded_amount=0).exists())
        self.assertFalse(OrderPointsFundingAllocation.objects.filter(service_order_id=order_id).exists())
        return execute, body, first

    def _assert_staff_full_refund(self, order_id, order_path, player, reviewer, provider_wallet, shop, *, reserve_funding):
        from orders.platform_service_fee_period import fee_period

        profile = self.provider.escort_profile
        # The original entry used the eligibility fixture. Refund must rely on an actual receipt.
        profile.deposit_paid = 0
        profile.save(update_fields=['deposit_paid'])
        role = self.staff.admin_membership.roles.get()
        role.permissions += ['escort:view', 'escort:deposit_topup', 'wallet:adjust']
        role.save(update_fields=['permissions'])
        execute, body = self._staff_winner_refund_terms(order_id, order_path, player, amount=5500, additional=385, retained=0)
        failed = self.admin.post(execute, body, format='json')
        self.assertNotEqual(failed.data['code'], 0)
        order = Order.objects.get(pk=order_id)
        self.assertFalse(order.refund_records.exists())
        self.assertFalse(order.funding_allocations.exclude(refunded_amount=0).exists())
        topup_url = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
        self.ok(self.admin.post(topup_url, {
            'amount': profile.effective_deposit_required, 'reason': '登记本店实缴现金押金',
            'reference': 'STAFF-MIXED-FULL-CASH', 'client_request_id': str(uuid4()),
        }, format='json'))
        profile.refresh_from_db()
        deposit_before = profile.deposit_paid_hundredths
        self.ok(self.admin.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
            'amount': 34, 'coin_units_per_coin': 100, 'remark': '隔离测试可用余额',
            'client_request_id': str(uuid4()),
        }, format='json'))
        shop.refresh_from_db()
        shop_before = shop.balance
        if reserve_funding:
            append = receipt_usage_ledger.append_locked

            def fail_last_release(*args, **kwargs):
                if kwargs['kind'] == 'RELEASE_100' and kwargs['amount'] == 8:
                    raise ValidationError('隔离验证补资释放回滚')
                return append(*args, **kwargs)

            with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_last_release):
                failed = self.admin.post(execute, body, format='json')
            self.assertNotEqual(failed.data['code'], 0)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(OrderPreciseFundingRelease.objects.filter(allocation__service_order=order).exists())
            profile.refresh_from_db()
            provider_wallet.refresh_from_db()
            self.assertEqual((profile.deposit_paid_hundredths, provider_wallet.balance), (deposit_before, 34))
        result = self.ok(self.admin.post(execute, body, format='json'))
        self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
        self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                         {'PREPAID': 5100, 'GIFT': 300, 'COMPENSATION': 100})
        refund = order.refund_records.get()
        deficit = refund.deposit_deficits.get()
        self.assertEqual((refund.recovered_amount, deficit.amount_hundredths), (385, 351))
        profile.refresh_from_db()
        self.assertEqual(profile.deposit_paid_hundredths, deposit_before - 351)
        self.assertEqual(list(OrderPreciseFundingRelease.objects.filter(refund=refund).order_by('allocation_id')
                              .values_list('amount', flat=True)), [7, 8] if reserve_funding else [])
        self._approve_staff_negotiated_refund(order, player, reviewer)
        process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -5500), ('REFUND', 5500), ('REFUND', -34), ('DEPOSIT_INCOME', -351), ('SHOP_INCOME', 385)])
        shop.refresh_from_db()
        self.assertEqual(shop.balance, shop_before + 34)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.fee_coin_hundredths), ('NOT_DUE', 0))
        period = fee_period(timezone.localdate(fee.settled_at).replace(day=1))
        self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', 0))
        self.assertEqual(self.ok(self.admin.post(execute, body, format='json')), result)
        repayment = {'amount': 35, 'reason': '补回退款使用的现金押金',
                     'reference': 'STAFF-MIXED-FULL-CASH-REPAY', 'client_request_id': str(uuid4())}
        if reserve_funding:
            release = OrderPreciseFundingRelease.objects.filter(refund=refund).order_by('pk').first()
            with transaction.atomic():
                OrderPreciseFundingRelease.objects.filter(pk=release.pk).update(amount=release.amount + 1)
                blocked = self.admin.post(topup_url, repayment, format='json')
                self.assertEqual(blocked.status_code, 409, blocked.data)
                self.assertFalse(deficit.cash_repayments.exists())
                transaction.set_rollback(True)
        self.ok(self.admin.post(topup_url, repayment, format='json'))
        deficit.refresh_from_db()
        self.assertEqual((deficit.remaining_hundredths, deficit.cash_repayments.count()), (1, 1))
        with store_context(self.first):
            self.assertFalse(OrderPointsFundingAllocation.objects.exists())

    def _assert_staff_partial_funding_release(self, order, released):
        from console.deposit_clearance import _verified_ordinary_negotiated_person
        from orders.grab_original_facts import original_amount_facts
        from orders.grab_refunded_facts import negotiated_provider_burdens

        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        refund = order.refund_records.get()
        self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                         {'PREPAID': 4900, 'GIFT': 100, 'COMPENSATION': 0})
        releases = OrderPreciseFundingRelease.objects.filter(refund=refund).values_list('amount', flat=True)
        self.assertEqual(list(releases), [released] if released else [])
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -5500), ('REFUND', 5000), ('INCOME', 115)])
        self.assertEqual(order.platform_service_fees.get().fee_coin_hundredths, 5)
        assignment = order.providers.get()
        affected, share = _verified_ordinary_negotiated_person(order, assignment)
        self.assertTrue(affected)
        self.assertEqual(share.retained_income if share else None, 115)
        self.assertEqual(negotiated_provider_burdens(order, [refund.pk], [self.provider.pk], as_of=timezone.now())[0],
                         {self.provider.pk: 500})
        facts = original_amount_facts([self.provider.pk], as_of=timezone.now())
        self.assertEqual(facts[self.provider.pk].amount, 50)
        if released:
            with transaction.atomic():
                OrderPreciseFundingRelease.objects.filter(refund=refund).update(amount=released - 1)
                self.assertEqual(_verified_ordinary_negotiated_person(order, assignment), (True, None))
                self.assertIsNone(negotiated_provider_burdens(order, [refund.pk], [self.provider.pk], as_of=timezone.now()))
                facts = original_amount_facts([self.provider.pk], as_of=timezone.now())
                self.assertEqual((facts[self.provider.pk].amount, facts[self.provider.pk].review_order_ids),
                                 (None, (order.pk,)))
                transaction.set_rollback(True)

    def _approve_staff_negotiated_refund(self, order, player, reviewer, *, account=None):
        reports = order.provider_reports.all()
        report = reports.get(provider_account_id=account) if account is not None else reports.get()
        report_url = f'/api/wallet/reports/{report.pk}/'
        for kind in ('COMPLETION', 'RESULT'):
            self.ok(player.post(report_url + 'images/', {'kind': kind, 'image': screenshot()}, format='multipart'))
        self.ok(player.post(report_url + 'submit/', {}, format='json'))
        self.ok(reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))

    def _refund_staff_winners_before_work(self, order_id, paid_amount, gift, providers, *, starting_player=None):
        from orders.platform_service_fee_cancellation import accrued_cancellation_amount
        from orders.platform_service_fee_period import fee_period
        from orders.grab_round_facts import latest_round_state
        from orders.legacy_funding_refunds import PRECISE_EVIDENCE_KEY
        from orders.staff_assigned_refund import KEY as STAFF_WINNER

        order = Order.objects.get(pk=order_id)
        path = f'/api/admin/orders/{order_id}/'
        preview = self.ok(self.admin.get(path + 'refund-preview/', {
            'coin_units_per_coin': 100, 'refund_amount': paid_amount}))
        self.assertTrue(preview['eligible'], preview)
        self.assertEqual(preview['wallet_credit_amount'], paid_amount)
        request = {'coin_units_per_coin': 100, 'refund_amount': paid_amount, 'plan_token': preview['plan_token'],
                   'reason': '客服协调开工前取消', 'client_request_id': str(uuid4())}
        if starting_player:
            player_path = f'/api/orders/orders/{order_id}/start/'
            self.ok(starting_player.post(player_path, {'entry_image': screenshot()}, format='multipart'))
            order.refresh_from_db()
            self.assertEqual(order.status, 'GRABBED')
            self.assertTrue(order.work_stints.filter(started_at__isnull=False).exists())
            preview = self.admin.get(path + 'refund-preview/', {'coin_units_per_coin': 100, 'refund_amount': paid_amount})
            self.assertEqual(preview.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            denied = self.admin.post(path + 'refund/', request, format='json')
            self.assertEqual(denied.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            self.wallet.refresh_from_db()
            self.assertEqual(self.wallet.balance, 17000 - paid_amount)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(order.platform_service_fees.exists())
            return

        state = latest_round_state(order_id, seats=len(providers))
        self.assertEqual(state.status, 'ASSIGNED')
        first = order.providers.order_by('pk').first()
        order.providers.filter(pk=first.pk).update(provider_business_cycle=first.provider_business_cycle + 1)
        denied = self.admin.post(path + 'refund/', request, format='json')
        self.assertEqual(denied.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
        self.assertFalse(order.refund_records.exists())
        order.providers.filter(pk=first.pk).update(provider_business_cycle=first.provider_business_cycle)
        segment = order.original_attribution.segments.order_by('pk').first()
        order.original_attribution.segments.filter(pk=segment.pk).update(
            provider_business_cycle=segment.provider_business_cycle + 1)
        denied = self.admin.post(path + 'refund/', request, format='json')
        self.assertEqual(denied.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
        self.assertFalse(order.refund_records.exists())
        order.original_attribution.segments.filter(pk=segment.pk).update(
            provider_business_cycle=segment.provider_business_cycle)
        for damage in ({'original_share': segment.original_share + 1}, {'slot': len(providers) + 1},
                       {'released_at': timezone.now()}):
            order.original_attribution.segments.filter(pk=segment.pk).update(**damage)
            denied = self.admin.get(path + 'refund-preview/', {'coin_units_per_coin': 100, 'refund_amount': paid_amount})
            self.assertEqual(denied.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            order.original_attribution.segments.filter(pk=segment.pk).update(
                original_share=segment.original_share, slot=segment.slot, released_at=segment.released_at)
        if len(providers) == 2:
            retired_user, retired = providers[-1]
            type(retired).objects.filter(pk=retired.pk).update(
                license_membership_active=False, business_cycle=F('business_cycle') + 1)
            retired_user.escort_profile.refresh_from_db()
            retirement_status = retired_user.escort_profile.status
        self.ok(self.admin.post(path + 'refund/', request, format='json'))
        if len(providers) == 2:
            retired_user.escort_profile.refresh_from_db()
            self.assertEqual(retired_user.escort_profile.status, retirement_status)
        self.ok(self.admin.post(path + 'refund/', request, format='json'))
        WalletBookWriteGate.objects.get_or_create(pk=1)
        with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertTrue(pause_wallet_writes('staff-winner-refund-replay'))
            self.ok(self.admin.post(path + 'refund/', request, format='json'))
            self.assertTrue(resume_wallet_writes('staff-winner-refund-replay', expected_coin_units=10))
        order.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, self.wallet.balance), ('CANCELLED', 'REFUNDED', 17000))
        self.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                         {'PREPAID': paid_amount - gift - 100, 'GIFT': gift, 'COMPENSATION': 100})
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -paid_amount, 100), ('REFUND', paid_amount, 100)])
        refund = order.refund_records.get()
        fee = order.platform_service_fees.get(cancellation_refund=refund)
        self.assertEqual((fee.status, accrued_cancellation_amount(fee)), ('NOT_DUE', 0))
        month = timezone.localdate(refund.customer_transaction.created_at).replace(day=1)
        self.assertEqual(fee_period(month)['status'], 'VERIFIED')
        if len(providers) == 1:
            sources = refund.benefit_effects[PRECISE_EVIDENCE_KEY]
            historical = {**refund.benefit_effects, PRECISE_EVIDENCE_KEY: {
                key: value for key, value in sources.items() if key != STAFF_WINNER}}
            OrderRefund.objects.filter(pk=refund.pk).update(benefit_effects=historical)
            lost = self.admin.post(path + 'refund/', request, format='json')
            self.assertEqual(lost.data.get('errorCode'), 'REFUND_RECEIPT_REVIEW')
            OrderRefund.objects.filter(pk=refund.pk).update(plan_fingerprint='')
            self.ok(self.admin.post(path + 'refund/', request, format='json'))
            self.assertEqual(fee_period(month)['status'], 'REVIEW')
            OrderRefund.objects.filter(pk=refund.pk).update(
                benefit_effects=refund.benefit_effects, plan_fingerprint=refund.plan_fingerprint)
            self.assertEqual(fee_period(month)['status'], 'VERIFIED')
        self.assertEqual(latest_round_state(order_id, seats=len(providers)).winner_id, state.winner_id)
        self.assertFalse(order.service_funding_allocations.exists())

    def test_funding_requires_verified_shared_receipt_before_exact_settlement(self):
        self.store = self.second
        grant = self.authorize_store()
        registered = self.ok(self.post('xinan', {**self.data, 'amount': 8}))
        claim = registered['claim_id']
        url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            with store_context(self.second):
                provider_wallet, shop = self.prepare_discount()
                SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                    'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
                })
                order_id = self.create_discount_order()
                order = Order.objects.get(pk=order_id)
                share = order.precise_settlement.shares.get()
                self.assertEqual((order.precise_settlement.payment.amount, share.provider_income,
                                  order.precise_settlement.shop_income), (-5200, 4565, 0))
                self.assertEqual(list(order.funding_allocations.order_by('pk').values_list('kind', 'amount')),
                                 [('PREPAID', 4500), ('GIFT', 400), ('COMPENSATION', 300)])
                player = APIClient(HTTP_HOST='xa.esports.club',
                                   HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
                admin = make_console_user(['report:view', 'report:audit'])
                staff = get_or_create_account_for_legacy_user(admin)
                admin.admin_membership.account = staff
                admin.admin_membership.save(update_fields=['account'])
                reviewer = APIClient(HTTP_HOST='admin.esports.club',
                                     HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
                pass_refund = test_platform_pass_refunds.PlatformPassRefundTests.create_shortfall(self, 2)
            allocation = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': 24, 'coin_units_per_coin': 100}
            self.assertNotEqual(self.client.post(url, allocation, format='json').status_code, 200)
            self.assertEqual(self.client.post(url, allocation, format='json', **auth).data['errorCode'],
                             'POINTS_FUNDING_REVIEW')
            self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
            pass_allocation = {'request_id': str(uuid4()), 'refund_id': pass_refund.pk, 'amount': 1}
            pass_before = self.ok(self.action(claim, 'allocate', pass_allocation))
            excessive = self.client.post(url, {**allocation, 'request_id': str(uuid4()), 'amount': 66}, format='json', **auth)
            self.assertEqual(excessive.data['errorCode'], 'POINTS_FUNDING_REJECTED')
            with store_context(self.second):
                for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
                    self.ok(player.post(f'/api/orders/orders/{order_id}/{action}/', {field: screenshot()}, format='multipart'))
                report = ProviderReport.objects.get(order_id=order_id)
                self.ok(player.post(f'/api/wallet/reports/{report.pk}/images/',
                                    {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
                self.ok(player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.ok(reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
                self.assertFalse(process_order(order_id))
                self.assertTrue(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
            verified = self.ok(self.client.get('/api/admin/platform/pass-refund-repayments/xinan/reconciliation', **auth))
            receipt_id = verified['claims'][0]['receipt']['id']
            self.ok(self.allocate_while_processing(url, allocation, auth, receipt_id))
            status_url = f'/api/admin/platform/points-funding/xinan/orders/{order_id}'
            info = self.ok(self.client.get(status_url, **auth))
            self.assertEqual((info['required_units'], info['allocated_units'], info['remaining_units'],
                              info['coin_units_per_coin']), (65, 24, 41, 100))
            with store_context(self.second):
                self.assertFalse(process_order(order_id))
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            final = {**allocation, 'request_id': str(uuid4()), 'amount': 41}
            create_audit = PlatformAuditEvent.objects.create

            def lose_directory_confirmation(**fields):
                if fields['action'] == 'points_funding.allocate_completed':
                    raise DatabaseError('isolated test directory completion failure')
                return create_audit(**fields)

            with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=lose_directory_confirmation):
                uncertain = self.client.post(url, final, format='json', **auth)
            self.assertEqual(uncertain.data['errorCode'], 'POINTS_FUNDING_UNCERTAIN')
            with store_context(self.second):
                self.assertEqual(OrderPointsFundingAllocation.objects.filter(service_order_id=order_id).count(), 2)
                with self.assertRaises(SettlementError):
                    process_order(order_id)
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            with self.settings(PRECISE_DISCOUNT_STORE_FUNDING_ENABLED=False):
                result = self.ok(self.client.post(url, final, format='json', **auth))
                self.assertEqual(result['coin_units_per_coin'], 100)
                self.assertEqual(self.ok(self.client.post(url, final, format='json', **auth)), result)
                conflict = self.client.post(url, {**final, 'coin_units_per_coin': 10}, format='json', **auth)
                self.assertEqual(conflict.data['errorCode'], 'REQUEST_CONFLICT')
            self.assertEqual(self.ok(self.action(claim, 'allocate', pass_allocation)), pass_before)
            extra = self.action(claim, 'allocate', {**pass_allocation, 'request_id': str(uuid4())})
            self.assertEqual(extra.data['errorCode'], 'REPAYMENT_REJECTED')
            reconciliation = self.ok(self.client.get('/api/admin/platform/pass-refund-repayments/xinan/reconciliation',
                                                     **auth))
            self.assertEqual(reconciliation['status'], 'OK')
            receipt = reconciliation['claims'][0]['receipt']
            self.assertEqual((receipt['amount'], receipt['allocated_coin_hundredths'],
                              receipt['unallocated_coin_hundredths'], receipt['unallocated_amount']), (8, 75, 5, 0))
            self.assertEqual(receipt['allocated_amount'], 7)
            with store_context(self.second):
                self.assertTrue(process_order(order_id))
                self.assertFalse(process_order(order_id))
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', -5200, 100), ('INCOME', 4565, 100)])
                provider_wallet.refresh_from_db()
                shop.refresh_from_db()
                self.assertEqual((provider_wallet.balance, shop.balance), (4565, 0))
                self.assertEqual(PointLedger.objects.get(order=order, kind='CONSUMPTION').amount, 675)
                fee = order.platform_service_fees.get()
                self.assertEqual((fee.status, fee.fee_coin_hundredths, fee.license_reference), ('ACCRUED', 55, str(grant.pk)))
                self.assertFalse(self.ok(player.get('/api/wallet/reports/'))[0]['platform_funding_insufficient'])
            posted = self.ok(self.client.get(status_url, **auth))
            self.assertTrue(posted['fully_funded'])
            op = PlatformPointsFundingOperation.objects.get(pk=result['operation_id'])
            operation_query = PlatformPointsFundingOperation.objects.filter(pk=op.pk)
            operation_query.update(completed_at=op.created_at - timedelta(seconds=1))
            recovery_url = f'/api/admin/platform/points-funding/xinan/{op.pk}/recover'
            self.assertEqual(self.client.post(url, final, format='json', **auth).data['errorCode'], 'POINTS_FUNDING_REVIEW')
            recovered = self.client.post(recovery_url, {}, format='json', **auth)
            self.assertEqual(recovered.data['errorCode'], 'POINTS_FUNDING_REVIEW')
            review = self.ok(self.client.get('/api/admin/platform/pass-refund-repayments/xinan/reconciliation', **auth))
            self.assertEqual(review['status'], 'REVIEW')
            self.assertIsNone(review['claims'][0]['receipt']['unallocated_coin_hundredths'])
            review_operation = next(row for row in review['points_operations'] if row['operation_id'] == str(op.pk))
            self.assertEqual((review_operation['status'], review_operation['result']), ('REVIEW', None))
            operation_query.update(completed_at=op.completed_at, payload_digest='0' * 64)
            broken = self.client.get(status_url, **auth)
            self.assertEqual(broken.data['errorCode'], 'POINTS_FUNDING_REVIEW')
            with store_context(self.second):
                self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 1)
            with store_context(self.first):
                self.assertFalse(OrderPointsFundingAllocation.objects.exists())

    def test_platform_funding_waits_for_wallet_book_and_preserves_both_commit_boundaries(self):
        self.store = self.second
        self.authorize_store()
        claim = self.ok(self.post('xinan', {**self.data, 'amount': 7}))['claim_id']
        self.ok(self.action(claim, 'verify', {'request_id': str(uuid4())}))
        url = f'/api/admin/platform/pass-refund-repayments/xinan/{claim}/service-allocation'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        with store_context(self.second):
            self.prepare_discount()
            order_id = self.create_discount_order()
            WalletBookWriteGate.objects.get_or_create(pk=1)
        data = {'request_id': str(uuid4()), 'order_id': order_id, 'amount': 65, 'coin_units_per_coin': 100}
        operations = PlatformPointsFundingOperation.objects.filter(request_id=data['request_id'])

        with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            with store_context(self.second):
                self.assertTrue(pause_wallet_writes('funding-before-intent'))
            blocked = self.client.post(url, data, format='json', **auth)
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertFalse(operations.exists())
            with store_context(self.second):
                self.assertFalse(OrderPointsFundingAllocation.objects.exists())
                self.assertTrue(resume_wallet_writes('funding-before-intent', expected_coin_units=10))

            finance = platform_points_funding._locked_finance
            checks = 0

            def pause_between_commits(*args):
                nonlocal checks
                authorized = finance(*args)
                checks += 1
                if checks == 2:
                    with store_context(self.second):
                        self.assertTrue(pause_wallet_writes('funding-between-commits'))
                return authorized

            with patch.object(platform_points_funding, '_locked_finance', side_effect=pause_between_commits):
                blocked = self.client.post(url, data, format='json', **auth)
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            operation = operations.get()
            self.assertIsNone(operation.rejected_at)
            self.assertIsNone(operation.tenant_action_id)
            with store_context(self.second):
                self.assertFalse(OrderPointsFundingAllocation.objects.exists())
                self.assertTrue(resume_wallet_writes('funding-between-commits', expected_coin_units=10))

            create_audit = PlatformAuditEvent.objects.create

            def fail_completion(**fields):
                if fields['action'] == 'points_funding.allocate_completed':
                    raise DatabaseError('隔离控制库回执未提交')
                return create_audit(**fields)

            with patch('stores.platform_points_funding.PlatformAuditEvent.objects.create', side_effect=fail_completion):
                uncertain = self.client.post(url, data, format='json', **auth)
            self.assertEqual(uncertain.data['errorCode'], 'POINTS_FUNDING_UNCERTAIN')
            with store_context(self.second):
                self.assertTrue(pause_wallet_writes('funding-after-posting'))
                action = OrderPointsFundingAction.objects.get()
                action_row = OrderPointsFundingAction.objects.filter(pk=action.pk)
                action_row.delete()
            try:
                missing = self.client.post(url, data, format='json', **auth)
                self.assertEqual((missing.status_code, missing.data.get('errorCode')),
                                 (409, 'POINTS_FUNDING_REVIEW'), missing.data)
                operation.refresh_from_db()
                self.assertIsNone(operation.tenant_action_id)
            finally:
                with store_context(self.second):
                    OrderPointsFundingAction.objects.create(pk=action.pk, allocation_id=action.allocation_id,
                        request_key=action.request_key, actor=action.actor, result=action.result)
                    action_row.update(created_at=action.created_at)
            result = self.ok(self.client.post(url, data, format='json', **auth))
            self.assertEqual((result['operation_id'], result['amount'], result['coin_units_per_coin']),
                             (str(operation.pk), 65, 100))
            self.assertEqual(self.ok(self.client.post(url, data, format='json', **auth)), result)
            with store_context(self.second):
                self.assertEqual(OrderPointsFundingAllocation.objects.count(), 1)
                self.assertEqual(OrderPointsFundingAction.objects.count(), 1)
