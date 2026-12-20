import os
from unittest import skipUnless
import time
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from console.grab_config import save_grab_window
from console.capacity_config import save_capacity
from orders.grab_single_flow import resolve
from orders.models import (Order, OrderGrabPoolSnapshot, OrderGrabRound, OrderGrabSingleAdmission,
                           OrderGrabSingleRoundState)
from orders.tests import test_game_commission_payment as fixture
from site_messages.models import Message
from wallet.models import SystemConfig


@override_settings(GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, GAME_COMMISSION_PAYMENT_ENABLED=False,
                   LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
class GrabSingleFlowTest(APITransactionTestCase):
    setUp = fixture.GameCommissionPaymentTest.setUp
    link = fixture.GameCommissionPaymentTest.link
    auth = fixture.GameCommissionPaymentTest.auth
    create = fixture.GameCommissionPaymentTest.create

    def test_disabled_clock_keeps_existing_round_from_legacy_assignment_or_refund(self):
        from orders.tasks import auto_cancel_pending_order
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/?status=pending')
        self.assertEqual({row['id']: row['allowed_actions'] for row in pool.data['data']}, {order.pk: ['GRAB']})
        with self.settings(GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False):
            pool = self.client.get('/api/orders/orders/?status=pending')
            self.assertNotIn(order.pk, {row['id'] for row in pool.data['data']})
            grab = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
            self.assertEqual(grab.status_code, 503, grab.data)
            self.auth(self.boss_account)
            cancel = self.client.post(f'/api/orders/orders/{order.pk}/cancel/', {}, format='json')
            self.assertEqual(cancel.status_code, 503, cancel.data)
            self.assertEqual(auto_cancel_pending_order.run(order.pk), 'disabled')
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id, order.payment_status), ('PENDING', None, 'PAID'))

    def test_latest_round_requires_admitting_state_even_if_older_state_is_open(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(response.data['code'], 0, response.data)
        order_id = response.data['data']['id']
        first = OrderGrabRound.objects.get(pool__order_id=order_id)
        self.assertEqual(first.single_state.status, 'OPEN')
        self.auth(self.accounts[0])
        self.assertEqual(self.client.get(f'/api/orders/orders/{order_id}/').status_code, 200)

        review = OrderGrabRound.objects.create(pool=first.pool, number=first.number + 1,
            opened_at=first.opened_at, deadline=first.deadline, total_deadline=first.total_deadline)
        for state in (None, 'REVIEW', 'PARKED'):
            with self.subTest(state=state):
                if state:
                    OrderGrabSingleRoundState.objects.update_or_create(round=review, defaults={'status': state})
                pool = self.client.get('/api/orders/orders/?status=pending')
                self.assertEqual(order_id in {row['id'] for row in pool.data['data']}, state == 'PARKED')
                self.assertEqual(self.client.get(f'/api/orders/orders/{order_id}/').status_code,
                                 200 if state == 'PARKED' else 404)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    def test_unavailable_window_does_not_assign_unsnapshotted_order_and_boss_can_cancel(self):
        self.prepare()
        self.auth(self.boss_account)
        with patch('orders.grab_pool_snapshot.initialize_entry', return_value=None):
            response = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        from orders.tests.factories import make_console_user
        staff = make_console_user(['order:view', 'order:dispatch'])
        staff_account = self.link(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        with self.settings(GRAB_SINGLE_WINDOW_ENABLED=False, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=False):
            self.assertFalse(OrderGrabPoolSnapshot.objects.filter(order=order).exists())
            self.auth(self.accounts[0])
            grab = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
            self.assertEqual(grab.status_code, 503, grab.data)
            order.refresh_from_db()
            self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))
            self.auth(staff_account)
            assigned = self.client.post(f'/api/admin/orders/{order.pk}/assign/',
                                        {'provider_id': self.accounts[0].pk}, format='json')
            self.assertNotEqual(assigned.data['code'], 0, assigned.data)
            self.assertIn('抢单池自动分发', assigned.data['msg'])
            order.refresh_from_db()
            self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))
            self.auth(self.boss_account)
            result = self.client.post(f'/api/orders/orders/{order.pk}/cancel/', {'reason': '无需服务'}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            order.refresh_from_db(); self.wallet.refresh_from_db()
            self.assertEqual((order.status, self.wallet.balance), ('CANCELLED', 100000))

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    def test_unavailable_window_rejects_public_and_staff_orders_before_charging(self):
        self.prepare()
        self.auth(self.boss_account)
        with self.settings(GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False):
            for arguments in ({'dispatch_mode': 'AUTO_GRAB'}, {'dispatch_route': 'STAFF'}):
                response = self.create(**arguments)
                self.assertEqual(response.status_code, 503, response.data)
                self.assertEqual(response.data['errorCode'], 'GRAB_WINDOW_UNAVAILABLE')
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 100000)
        self.assertFalse(Order.objects.exists())

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    def test_unavailable_window_does_not_block_selected_provider_or_audition(self):
        self.prepare()
        self.auth(self.boss_account)
        with self.settings(GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False):
            selected = self.create(provider_id=self.accounts[0].pk, client_request_id='selected-unavailable-window')
            self.assertEqual(selected.data['code'], 0, selected.data)
            audition = self.create(dispatch_mode='BOSS_SELECT', client_request_id='audition-unavailable-window')
            self.assertEqual(audition.data['code'], 0, audition.data)
        order = Order.objects.get(pk=audition.data['data']['id'])
        self.assertTrue(order.requires_boss_selection)

    def test_staff_created_order_is_rejected_before_charging_when_window_unavailable(self):
        from orders.tests.factories import make_console_user
        self.prepare()
        staff = make_console_user(['order:view', 'order:dispatch'])
        account = self.link(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        self.auth(account)
        with self.settings(GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False):
            result = self.client.post('/api/admin/orders/dispatch/', {
                'customer_id': self.boss_account.pk, 'service_id': self.service.pk,
                'client_request_id': 'staff-disabled-window'}, format='json')
        self.assertEqual(result.status_code, 503, result.data)
        self.assertEqual(result.data['errorCode'], 'GRAB_WINDOW_UNAVAILABLE')
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 100000)
        self.assertFalse(Order.objects.exists())

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    def test_double_automatic_orders_do_not_charge_when_window_unavailable(self):
        from orders.tests.factories import make_console_user
        self.prepare()
        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        staff = make_console_user(['order:view', 'order:dispatch'])
        staff_account = self.link(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        with self.settings(GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False):
            self.auth(self.boss_account)
            boss = self.create(dispatch_mode='AUTO_GRAB')
            self.assertEqual((boss.status_code, boss.data.get('errorCode')),
                             (503, 'GRAB_WINDOW_UNAVAILABLE'), boss.data)
            self.auth(staff_account)
            staff_result = self.client.post('/api/admin/orders/dispatch/', {
                'customer_id': self.boss_account.pk, 'service_id': self.service.pk,
                'escort_mode': 'DOUBLE', 'client_request_id': 'staff-double-disabled'}, format='json')
            self.assertEqual((staff_result.status_code, staff_result.data.get('errorCode')),
                             (503, 'GRAB_WINDOW_UNAVAILABLE'), staff_result.data)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 100000)
        self.assertFalse(Order.objects.exists())

    def prepare(self, *, window_seconds=1):
        self.enterContext(patch('orders.grab_single_flow.enqueue'))
        self.service.game_category = None
        self.service.save(update_fields=['game_category'])
        save_grab_window(window_seconds, 0, lambda *args: None)
        save_capacity(3, 0, lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier,
                                                  defaults={'value': '0'})
        for index, account in enumerate(self.accounts):
            account.is_openid_bound = True
            account.openid = f'single-window-wechat-{index}'
            account.save(update_fields=['is_openid_bound', 'openid'])
            profile = self.providers[index].escort_profile
            profile.wechat_avatar_verified_at = timezone.now()
            profile.pass_tier = 'SILVER' if index == 0 else 'BLACK'
            profile.pass_expires_at = timezone.now() + timedelta(hours=1)
            profile.save(update_fields=['wechat_avatar_verified_at', 'pass_tier', 'pass_expires_at'])

    def configure_precise_single_wallets(self):
        from wallet.models import Wallet, get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        self.service.price, self.service.commission_policy, self.service.commission_rate = 150, 'LEGACY', 7
        self.service.commission_override = True
        self.service.save(update_fields=['price', 'commission_policy', 'commission_rate', 'commission_override'])
        SystemConfig.objects.create(key=CONFIG_KEY, value='{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}')
        payout_ids = []
        for account, provider in zip(self.accounts, self.providers):
            profile = provider.escort_profile
            profile.deposit_mode = 'CASH'
            profile.deposit_paid = profile.effective_deposit_required
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            payout_ids.append(get_wallet(account=account, user=provider).pk)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=[*payout_ids, shop.pk]).update(coin_units_per_coin=100)
        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=1000000)

    def prepare_precise_public_single(self):
        self.prepare()
        self.configure_precise_single_wallets()
        self.auth(self.boss_account)
        created = self.create(dispatch_mode='AUTO_GRAB', client_request_id='precise-public-order')
        self.assertEqual(created.data['code'], 0, created.data)
        return Order.objects.get(pk=created.data['data']['id'])

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_paid_public_single_uses_its_winning_assignment_for_settlement(self):
        from engagement.tasks import confirm_due_consumption
        from orders.precise_settlement_models import OrderPreciseSettlement
        from orders.tests.factories import make_console_user
        from orders.tests.test_release_flow import screenshot
        from wallet.models import ProviderReport

        order = self.prepare_precise_public_single()
        self.assertEqual((order.commission_override, order.commission_source, order.commission_rate),
                         (True, 'service', 7))
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((payment.amount, payment.coin_units_per_coin), (-1500, 100))
        self.assertFalse(OrderPreciseSettlement.objects.filter(order=order).exists())

        self.auth(self.accounts[0])
        grab = {'team_size': 1, 'client_request_id': 'precise-public-grab'}
        url = f'/api/orders/orders/{order.pk}/'
        admitted = self.client.post(url + 'grab/', grab, format='json')
        self.assertEqual((admitted.data['code'], admitted.data['data']['status']), (0, 'PENDING'), admitted.data)
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db()
        plan = OrderPreciseSettlement.objects.get(order=order)
        share = plan.shares.get()
        self.assertEqual((order.provider_account_id, plan.payment_id, share.provider_income, plan.shop_income),
                         (self.accounts[0].pk, payment.pk, 1395, 105))
        self.assertEqual(self.client.post(url + 'grab/', grab, format='json').data['data']['status'], 'WON')
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        self.assertEqual(OrderPreciseSettlement.objects.filter(order=order).count(), 1)

        staff = make_console_user(['order:view', 'order:dispatch', 'report:view', 'report:audit'])
        staff_account = self.link(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        transfer = {'transfers': [{'old_provider_id': self.accounts[0].pk, 'new_provider_id': self.accounts[1].pk}],
                    'reason': '更换陪玩'}
        self.auth(staff_account)
        with self.settings(PRESTART_HANDOFF_ENABLED=True):
            denied = self.client.post(f'/api/admin/orders/{order.pk}/transfer/', transfer, format='json')
        self.assertIn('百分位分账', denied.data['msg'], denied.data)
        self.assertEqual(list(order.providers.values_list('provider_account_id', flat=True)), [self.accounts[0].pk])

        self.auth(self.accounts[0])
        self.service.commission_rate = 19
        self.service.save(update_fields=['commission_rate'])
        for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
            response = self.client.post(url + f'{action}/', {field: screenshot()}, format='multipart')
            self.assertEqual(response.data['code'], 0, response.data)
        report = ProviderReport.objects.get(order=order, provider=self.providers[0])
        uploaded = self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                    {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
        self.assertEqual(uploaded.data['code'], 0, uploaded.data)
        submitted = self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
        self.assertEqual(submitted.data['code'], 0, submitted.data)
        self.auth(staff_account)
        approved = self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
        self.assertEqual(approved.data['code'], 0, approved.data)
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -1500, 100), ('INCOME', 1395, 100), ('SHOP_INCOME', 105, 100)])

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_paid_public_single_with_wrong_payment_unit_enters_review_without_assigning(self):
        from engagement.models import DefaultPaymentPointsSnapshot
        from orders.precise_settlement_models import OrderPreciseSettlement
        from wallet.models import Transaction

        order = self.prepare_precise_public_single()
        self.auth(self.accounts[0])
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
            {'team_size': 1, 'client_request_id': 'precise-grab-review'}, format='json')
        self.assertEqual((result.data['code'], result.data['data']['status']), (0, 'PENDING'), result.data)
        Transaction.objects.filter(order=order, tx_type='PAY').update(coin_units_per_coin=10)
        DefaultPaymentPointsSnapshot.objects.filter(order=order).update(coin_units_per_coin=10)
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'REVIEW')
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.provider_account_id), ('PENDING', 'PAID', None))
        state = OrderGrabSingleRoundState.objects.get(round__pool__order=order)
        self.assertEqual((state.status, state.winner_id), ('REVIEW', None))
        self.assertFalse(order.providers.exists())
        self.assertFalse(OrderPreciseSettlement.objects.filter(order=order).exists())
        self.assertEqual(list(order.transactions.values_list('tx_type', flat=True)), ['PAY'])

    @skipUnlessDBFeature('has_select_for_update')
    def test_staff_precise_default_payment_uses_the_quoted_unit_and_staff_pool_winner(self):
        from orders.precise_settlement_models import OrderPreciseSettlement
        from orders.tests.factories import make_console_user
        from wallet.models import IdempotencyKey

        self.prepare()
        self.configure_precise_single_wallets()
        staff = make_console_user(['order:view', 'order:dispatch'])
        staff_account = self.link(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        self.auth(staff_account)
        params = {'customer_id': self.boss_account.pk, 'service_id': self.service.pk}
        quote = self.client.get('/api/admin/orders/dispatch-quote/', params)
        self.assertEqual(quote.data['code'], 0, quote.data)
        data = quote.data['data']
        self.assertEqual((data['amount'], data['original_amount'], data['coin_units_per_coin'],
                          data['balance_sufficient']), (1500, 1500, 100, True))
        path = '/api/admin/orders/dispatch/'
        payload = {**params, 'expected_amount': data['amount'], 'coin_units_per_coin': data['coin_units_per_coin'],
                   'client_request_id': 'staff-precise-default'}
        denied = self.client.post(path, {**payload, 'expected_amount': 150, 'coin_units_per_coin': 10}, format='json')
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'), denied.data)
        self.assertFalse(IdempotencyKey.objects.filter(account=staff_account, request_id=payload['client_request_id']).exists())
        created = self.client.post(path, payload, format='json')
        self.assertEqual(created.data['code'], 0, created.data)
        order = Order.objects.get(pk=created.data['data']['id'])
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((order.status, order.dispatch_route, order.original_amount), ('PENDING', 'STAFF', 150))
        self.assertEqual((payment.amount, payment.coin_units_per_coin, payment.operator_account_id),
                         (-1500, 100, staff_account.pk))
        self.assertEqual((created.data['data']['customer'], created.data['data']['service_item']),
                         (self.boss_account.pk, self.service.pk))
        self.assertFalse(order.providers.exists())
        self.assertFalse(OrderPreciseSettlement.objects.filter(order=order).exists())
        self.assertEqual((order.grab_opening_intent.payment_id, order.grab_opening_intent.paid_amount,
                          order.grab_opening_intent.state), (payment.pk, 150, 'OBSERVED'))
        self.assertEqual(created.data['data']['payment'],
                         {'amount': 1500, 'coin_units_per_coin': 100, 'transaction_id': payment.pk})
        repeated = self.client.post(path, payload, format='json')
        self.assertEqual((repeated.data['errorCode'], repeated.data['fundResult']),
                         ('FUND_ALREADY_PROCESSED', created.data), repeated.data)

        self.auth(self.accounts[0])
        admitted = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
            {'client_request_id': 'staff-precise-grab'}, format='json')
        self.assertEqual((admitted.data['code'], admitted.data['data']['status']), (0, 'PENDING'), admitted.data)
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        plan = OrderPreciseSettlement.objects.get(order=order)
        share = plan.shares.get()
        self.assertEqual((plan.payment_id, share.provider_account_id, share.provider_income, plan.shop_income),
                         (payment.pk, self.accounts[0].pk, 1395, 105))
        self.assertEqual(order.transactions.count(), 1)

    def test_staff_precise_payment_refuses_the_unconverted_formal_source_ledger(self):
        from orders.tests.factories import make_console_user
        from wallet.models import IdempotencyKey, Transaction

        self.prepare()
        self.configure_precise_single_wallets()
        staff = make_console_user(['order:view', 'order:dispatch'])
        account = self.link(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        self.auth(account)
        params = {'customer_id': self.boss_account.pk, 'service_id': self.service.pk}
        payload = {**params, 'expected_amount': 1500, 'coin_units_per_coin': 100, 'client_request_id': 'staff-wrong-funding'}
        with patch('orders.points_checkout_test.ordinary_settlement_enabled', return_value=True):
            quote = self.client.get('/api/admin/orders/dispatch-quote/', params)
            checkout = self.client.post('/api/admin/orders/dispatch/', payload, format='json')
        for result in (quote, checkout):
            self.assertEqual((result.status_code, result.data['errorCode']), (409, 'WALLET_PAYMENT_UNAVAILABLE'), result.data)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 1000000)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())

    @skipUnlessDBFeature('has_select_for_update')
    def test_precise_paid_public_single_reopened_round_uses_the_original_payment(self):
        from orders.precise_settlement_models import OrderPreciseSettlement

        order = self.prepare_precise_public_single()
        payment = order.transactions.get(tx_type='PAY')
        first_round = OrderGrabRound.objects.get(pool__order=order)
        self.wallet.refresh_from_db()
        paid_balance = self.wallet.balance
        self.assertEqual((order.payment_status, payment.amount, payment.coin_units_per_coin),
                         ('PAID', -1500, 100))

        profile = self.providers[0].escort_profile
        profile.pass_tier = 'BLACK'
        profile.save(update_fields=['pass_tier'])
        url = f'/api/orders/orders/{order.pk}/grab/'
        self.auth(self.accounts[0])
        first = self.client.post(url, {'team_size': 1, 'client_request_id': 'precise-first-grab'}, format='json')
        self.assertEqual((first.data['code'], first.data['data']['status']), (0, 'PENDING'), first.data)
        time.sleep(0.02)
        self.auth(self.accounts[1])
        other_request = {'team_size': 1, 'client_request_id': 'precise-other-first-round-grab'}
        other = self.client.post(url, other_request, format='json')
        self.assertEqual((other.data['code'], other.data['data']['status']), (0, 'PENDING'), other.data)
        first_id, other_id = first.data['data']['receipt_id'], other.data['data']['receipt_id']

        # The equal-metrics leader has a proved earlier receipt and then loses eligibility.
        profile.status = 'OFFLINE'
        profile.save(update_fields=['status'])
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk, expected_round_id=first_round.pk), 'REOPENED')
        first_state = first_round.single_state
        snapshot = first_state.ranking_snapshot
        self.assertEqual((first_state.status, snapshot['winner_id']), ('REOPENED', first_id))
        self.assertEqual([row['id'] for row in snapshot['candidates']], [first_id, other_id])
        self.assertEqual([(
            member['submitted_pass_tier'], member['net_original_amount'],
            member['good_evaluations'], member['valid_evaluations'],
        ) for row in snapshot['candidates'] for member in row['members']], [('BLACK', 0, 0, 0)] * 2)
        reopened = first_round.pool.rounds.get(number=first_round.number + 1)
        self.assertTrue(reopened.simultaneous_visibility)
        self.assertEqual(reopened.deadline - reopened.opened_at, timedelta(seconds=first_round.pool.window_seconds))
        self.assertEqual(resolve(order.pk, expected_round_id=first_round.pk), 'STALE_ROUND')
        order.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, self.wallet.balance), ('PENDING', 'PAID', paid_balance))
        self.assertFalse(order.providers.exists())

        replay = self.client.post(url, other_request, format='json')
        self.assertEqual((replay.data['data']['receipt_id'], replay.data['data']['status']), (other_id, 'NOT_WON'))
        self.assertFalse(reopened.receipt_probes.exists())
        second = self.client.post(url, {'team_size': 1, 'client_request_id': 'precise-second-grab'}, format='json')
        self.assertEqual((second.data['code'], second.data['data']['status']), (0, 'PENDING'), second.data)
        new_receipt = reopened.receipt_probes.get(pk=second.data['data']['receipt_id'])
        self.assertEqual(new_receipt.request_key, 'precise-second-grab')
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk, expected_round_id=reopened.pk), 'ASSIGNED')
        share = OrderPreciseSettlement.objects.get(order=order).shares.get()
        self.assertEqual((share.settlement.payment_id, share.provider_account_id, share.provider_income),
                         (payment.pk, self.accounts[1].pk, 1395))
        self.assertEqual(list(order.transactions.values_list('pk', 'tx_type', 'amount', 'coin_units_per_coin')),
                         [(payment.pk, 'PAY', payment.amount, payment.coin_units_per_coin)])

    def test_paid_order_rank_preview_is_stable_when_candidate_metrics_match(self):
        from orders.grab_receipt_probe import record_intent
        from orders.models import OrderGrabReceiptProbe
        from orders.tests.test_grab_bound_ranking import rank

        self.prepare(window_seconds=30)
        self.providers[0].escort_profile.pass_tier = 'BLACK'
        self.providers[0].escort_profile.save(update_fields=['pass_tier'])
        purchase = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(purchase.data['code'], 0, purchase.data)
        order = Order.objects.get(pk=purchase.data['data']['id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(order.transactions.get(tx_type='PAY').amount, -order.amount)
        round_ = OrderGrabRound.objects.get(pool__order=order)

        time.sleep(0.02)
        first = record_intent(round_.pk, self.accounts[1].pk, 'SINGLE', 'rank-first', {}).receipt_id
        time.sleep(0.02)
        second = record_intent(round_.pk, self.accounts[0].pk, 'SINGLE', 'rank-second', {}).receipt_id
        result = rank(round_, [second, first])
        self.assertEqual(result, rank(round_, [first, second]))
        self.assertEqual([row.priority for row in result.candidates], [(4, 0, 0), (4, 0, 0)])
        self.assertEqual((result.status, result.winner_id), ('POTENTIAL_WINNER', first))

        earlier_receipt = OrderGrabReceiptProbe.objects.get(pk=first)
        OrderGrabReceiptProbe.objects.filter(pk=second).update(
            lower_at=earlier_receipt.lower_at, upper_observed_at=earlier_receipt.upper_observed_at)
        result = rank(round_, [second, first])
        self.assertEqual(result, rank(round_, [first, second]))
        self.assertEqual((result.status, result.winner_id, result.review_candidate_ids),
                         ('REVIEW', None, (first, second)))
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_first_window_ranks_committed_candidates_and_leaves_unawarded_pending(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(0.01)  # SQLite clock precision must pass the pool-entry timestamp.
        for index, account in enumerate(self.accounts):
            self.auth(account)
            result = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                {'team_size': 1, 'client_request_id': f'single-candidate-{index}'}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            self.assertEqual(result.data['data']['status'], 'PENDING')
            order.refresh_from_db()
            self.assertEqual(order.status, 'PENDING')
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[1].pk))
        self.assertEqual(order.providers.get().provider_account_id, self.accounts[1].pk)
        self.assertEqual(OrderGrabSingleRoundState.objects.get(round__pool__order=order).status, 'ASSIGNED')
        self.assertTrue(Message.objects.filter(recipient_account=self.accounts[1], related_order_id=order.pk,
                                               title='抢单成功').exists())
        self.assertTrue(Message.objects.filter(recipient_account=self.accounts[0], related_order_id=order.pk,
                                               title='本次未抢到订单').exists())
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        for index, expected in ((0, 'NOT_WON'), (1, 'WON')):
            self.auth(self.accounts[index])
            replay = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                {'team_size': 1, 'client_request_id': f'single-candidate-{index}'}, format='json')
            self.assertEqual((replay.status_code, replay.data['data']['status']), (200, expected), replay.data)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_empty_first_window_parks_then_first_eligible_grab_assigns(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'PARKED')
        self.auth(self.accounts[0])
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                                  {'client_request_id': 'parked-first'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db()
        self.assertEqual(order.provider_account_id, self.accounts[0].pk)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_due_window_is_advanced_on_late_grab_and_replay_returns_result(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(1.05)  # Deliberately do not run the scheduled resolver.
        self.auth(self.accounts[0])
        body = {'client_request_id': 'late-first-candidate'}
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', body, format='json')
        self.assertEqual((result.status_code, result.data['data']['status']), (200, 'WON'), result.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[0].pk))
        replay = self.client.post(f'/api/orders/orders/{order.pk}/grab/', body, format='json')
        self.assertEqual((replay.status_code, replay.data['data']['status']), (200, 'WON'), replay.data)
        self.assertEqual(order.providers.count(), 1)

    def test_boss_cancel_after_first_window_uses_total_deadline(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(1.05)
        self.auth(self.accounts[0])
        denied = self.client.post(f'/api/orders/orders/{order.pk}/cancel/', {'reason': '无权操作'}, format='json')
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(OrderGrabSingleRoundState.objects.get(round__pool__order=order).status, 'OPEN')
        self.auth(self.boss_account)
        result = self.client.post(f'/api/orders/orders/{order.pk}/cancel/',
                                  {'reason': '不再需要'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        order.refresh_from_db(); self.wallet.refresh_from_db()
        self.assertEqual((order.status, self.wallet.balance), ('CANCELLED', 100000))
        receipt = order.grab_pool_snapshot.rounds.get().receipt_probes.get(kind='BOSS_CANCEL')
        self.assertEqual((receipt.round_phase, receipt.state), ('PARKED', 'BEFORE'))

    @skipUnless(connection.vendor == 'mysql', 'Requires the real single-provider grab admission clock and locks')
    @override_settings(ORDER_COMMISSION_OVERRIDE_ENABLED=True)
    def test_authorized_order_commission_is_applied_on_single_grab(self):
        from orders.tests.factories import make_console_user
        from wallet.models import Transaction

        self.prepare()
        self.service.price = 1000
        self.service.save(update_fields=['price'])
        self.auth(self.boss_account)
        created = self.create(dispatch_mode='AUTO_GRAB')
        self.assertEqual(created.data['code'], 0, created.data)
        order = Order.objects.get(pk=created.data['data']['id'])
        self.assertEqual((order.amount, order.original_amount), (1000, 1000))
        rule_url = f'/api/admin/orders/{order.pk}/commission-rule/'
        body = {'commission_type': 'FIXED', 'value': 150, 'expected_version': 0,
                'client_request_id': 'approved-single-commission'}

        def authenticate_staff(perms):
            user = make_console_user(perms)
            account = self.link(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            self.auth(account)
            return account

        authenticate_staff(['order:view', 'order:dispatch'])
        denied = self.client.put(rule_url, body, format='json')
        self.assertEqual(denied.status_code, 403, denied.content)
        approver = authenticate_staff(['order:view', 'order:commission_config'])
        with self.settings(ORDER_COMMISSION_OVERRIDE_ENABLED=False):
            self.assertEqual(self.client.put(rule_url, body, format='json').status_code, 409)
        configured = self.client.put(rule_url, body, format='json')
        self.assertEqual(configured.status_code, 200, configured.content)
        self.assertEqual(configured.data['data']['version'], 1)
        self.auth(self.accounts[0])
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'PARKED')
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
            {'team_size': 1, 'client_request_id': 'single-approved-rule-candidate'}, format='json')
        self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
        self.assertEqual(result.data['data']['status'], 'WON', result.data)
        order.refresh_from_db()
        person = order.providers.get()
        self.assertEqual((person.settlement_base, person.commission_fixed, person.provider_income), (1000, 150, 850))
        self.assertEqual((order.shop_income, order.provider_income), (150, 850))
        self.auth(approver)
        readback = self.client.get(rule_url)
        saved = readback.data['data']['applications']
        self.assertEqual(len(saved), 1)
        self.assertEqual((saved[0]['version'], saved[0]['original_share_units'], saved[0]['provider_income_units']),
                         (1, 1000, 850))
        with self.settings(ORDER_COMMISSION_OVERRIDE_ENABLED=False):
            replay = self.client.put(rule_url, body, format='json')
        self.assertTrue(replay.data['data']['replayed'], replay.data)
        conflict = self.client.put(rule_url, {**body, 'value': 300}, format='json')
        self.assertEqual(conflict.status_code, 409)
        after_assignment = self.client.put(rule_url, {**body, 'client_request_id': 'late-rule', 'expected_version': 1},
                                           format='json')
        self.assertEqual(after_assignment.status_code, 409)
        self.assertEqual(list(Transaction.objects.filter(order=order).values_list('tx_type', 'amount')),
                         [('PAY', -1000)])

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_due_window_resolves_earlier_candidate_before_late_grab(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(0.01)
        self.auth(self.accounts[0])
        first = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                                 {'client_request_id': 'window-candidate'}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        time.sleep(1.05)
        self.auth(self.accounts[1])
        late = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                                {'client_request_id': 'late-candidate'}, format='json')
        self.assertNotEqual(late.data['code'], 0, late.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[0].pk))

    def test_boss_cancel_before_deadline_refunds_and_cannot_allocate(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(0.01)
        result = self.client.post(f'/api/orders/orders/{order.pk}/cancel/', {'reason': '不再需要'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        order.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((order.status, self.wallet.balance), ('CANCELLED', 100000))
        self.assertEqual(resolve(order.pk), 'CANCELLED')

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_highest_candidate_loses_eligibility_reopens_to_everyone(self):
        self.prepare()
        self.auth(self.boss_account)
        response = self.create(dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=response.data['data']['id'])
        time.sleep(0.01)
        for index, account in enumerate(self.accounts):
            self.auth(account)
            result = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                {'client_request_id': f'reopen-candidate-{index}'}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
        profile = self.providers[1].escort_profile
        profile.status = 'OFFLINE'
        profile.save(update_fields=['status'])
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'REOPENED')
        states = OrderGrabSingleRoundState.objects.filter(round__pool__order=order).order_by('round__number')
        self.assertEqual(list(states.values_list('status', flat=True)), ['REOPENED', 'OPEN'])
        self.assertTrue(states.last().round.simultaneous_visibility)
        order.refresh_from_db()
        self.assertEqual(order.status, 'PENDING')

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_equal_deadlines_prioritize_cancel_then_assignment_then_timeout_refund(self):
        from orders.tasks import auto_cancel_pending_order
        self.prepare()

        def create_order(key):
            self.auth(self.boss_account)
            response = self.create(dispatch_mode='AUTO_GRAB', client_request_id=key)
            self.assertEqual(response.data['code'], 0, response.data)
            order = Order.objects.get(pk=response.data['data']['id'])
            pool = OrderGrabPoolSnapshot.objects.get(order=order)
            OrderGrabPoolSnapshot.objects.filter(pk=pool.pk).update(
                original_total_deadline=pool.first_deadline, total_deadline=pool.first_deadline)
            OrderGrabRound.objects.filter(pool=pool, number=1).update(total_deadline=pool.first_deadline)
            Order.objects.filter(pk=order.pk).update(auto_cancel_at=pool.first_deadline)
            time.sleep(0.01)
            return order

        cancelled = create_order('same-deadline-cancel')
        self.auth(self.accounts[1])
        result = self.client.post(f'/api/orders/orders/{cancelled.pk}/grab/',
                                  {'client_request_id': 'candidate-before-cancel'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.auth(self.boss_account)
        result = self.client.post(f'/api/orders/orders/{cancelled.pk}/cancel/', {'reason': '改变计划'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        cancelled.refresh_from_db()
        self.assertEqual((cancelled.status, cancelled.provider_account_id), ('CANCELLED', None))

        selected = create_order('same-deadline-assign')
        self.auth(self.accounts[1])
        result = self.client.post(f'/api/orders/orders/{selected.pk}/grab/',
                                  {'client_request_id': 'candidate-before-cutoff'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        time.sleep(1.05)
        self.auth(self.boss_account)
        late = self.client.post(f'/api/orders/orders/{selected.pk}/cancel/', {'reason': '已经超时'}, format='json')
        self.assertEqual(late.status_code, 409)
        self.assertEqual(auto_cancel_pending_order.run(selected.pk), 'assigned')
        selected.refresh_from_db()
        self.assertEqual((selected.status, selected.provider_account_id), ('GRABBED', self.accounts[1].pk))

        empty = create_order('same-deadline-empty')
        self.wallet.refresh_from_db()
        before_refund = self.wallet.balance
        time.sleep(1.05)
        self.assertEqual(auto_cancel_pending_order.run(empty.pk), 'cancelled')
        empty.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((empty.status, self.wallet.balance), ('CANCELLED', before_refund + empty.amount))
        self.assertEqual(auto_cancel_pending_order.run(empty.pk), 'cancelled')

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                '抢单单流程陪玩生命周期核验/窗口决议/双陪自动派单/玩法报价/双小时CONSULT定价属正式契约深水区（18-盘点 抢单池/陪玩生命周期/CONSULT待联调）；最终联调启用')
    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_parked_ineligible_candidate_allows_later_grab_and_preserves_timeout(self):
        from orders.tasks import auto_cancel_pending_order
        self.prepare()
        first_profile = self.providers[0].escort_profile

        def parked(key, *, short_deadline=False):
            self.auth(self.boss_account)
            result = self.create(dispatch_mode='AUTO_GRAB', client_request_id=key)
            self.assertEqual(result.data['code'], 0, result.data)
            order = Order.objects.get(pk=result.data['data']['id'])
            if short_deadline:
                pool = OrderGrabPoolSnapshot.objects.get(order=order)
                deadline = pool.first_deadline + timedelta(seconds=1)
                OrderGrabPoolSnapshot.objects.filter(pk=pool.pk).update(
                    original_total_deadline=deadline, total_deadline=deadline)
                OrderGrabRound.objects.filter(pool=pool, number=1).update(total_deadline=deadline)
                Order.objects.filter(pk=order.pk).update(auto_cancel_at=deadline)
            time.sleep(1.05)
            self.assertEqual(resolve(order.pk), 'PARKED')
            return order

        def submit(order, index, request_id=None):
            self.auth(self.accounts[index])
            body = {'client_request_id': request_id} if request_id else {}
            # Simulate the narrow race where qualification changes before resolution.
            with patch('orders.grab_single_flow.resolve', return_value='PARKED'):
                result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', body, format='json')
            self.assertEqual(result.data['code'], 0, result.data)

        order = parked('parked-invalid-then-next')
        submit(order, 0, 'parked-invalid-a')
        first_profile.status = 'OFFLINE'
        first_profile.save(update_fields=['status'])
        self.assertEqual(resolve(order.pk), 'PARKED')
        rejected = OrderGrabSingleAdmission.objects.get(round__pool__order=order, account=self.accounts[0])
        self.assertEqual(rejected.status, 'DISQUALIFIED')
        submit(order, 1, 'parked-valid-b')
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db()
        self.assertEqual(order.provider_account_id, self.accounts[1].pk)

        first_profile.status = 'AVAILABLE'
        first_profile.save(update_fields=['status'])
        again = parked('parked-retry-after-invalid')
        submit(again, 0)
        first_profile.status = 'OFFLINE'
        first_profile.save(update_fields=['status'])
        self.assertEqual(resolve(again.pk), 'PARKED')
        first_profile.status = 'AVAILABLE'
        first_profile.save(update_fields=['status'])
        submit(again, 0)
        self.assertEqual(resolve(again.pk), 'ASSIGNED')
        self.assertEqual(list(OrderGrabSingleAdmission.objects.filter(round__pool__order=again)
                              .order_by('attempt').values_list('attempt', 'status')),
                         [(1, 'DISQUALIFIED'), (2, 'ACTIVE')])

        first_profile.status = 'AVAILABLE'
        first_profile.save(update_fields=['status'])
        expired = parked('parked-invalid-timeout', short_deadline=True)
        submit(expired, 0, 'parked-timeout-a')
        first_profile.status = 'OFFLINE'
        first_profile.save(update_fields=['status'])
        self.assertEqual(resolve(expired.pk), 'PARKED')
        self.wallet.refresh_from_db()
        before_refund = self.wallet.balance
        time.sleep(1.05)
        self.assertEqual(auto_cancel_pending_order.run(expired.pk), 'cancelled')
        expired.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((expired.status, self.wallet.balance), ('CANCELLED', before_refund + expired.amount))

        first_profile.status = 'AVAILABLE'
        first_profile.save(update_fields=['status'])
        cancelled = parked('parked-invalid-boss-cancel')
        submit(cancelled, 0, 'parked-cancel-a')
        first_profile.status = 'OFFLINE'
        first_profile.save(update_fields=['status'])
        self.assertEqual(resolve(cancelled.pk), 'PARKED')
        self.wallet.refresh_from_db()
        before_cancel = self.wallet.balance
        self.auth(self.boss_account)
        result = self.client.post(f'/api/orders/orders/{cancelled.pk}/cancel/', {'reason': '不再需要'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        cancelled.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((cancelled.status, self.wallet.balance), ('CANCELLED', before_cancel + cancelled.amount))
