"""Cross-entry regressions for the boss → dispatch → fulfillment → report flow."""
from datetime import timedelta
import tempfile
from uuid import uuid4
from unittest.mock import patch, AsyncMock

from django.test import override_settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderProvider
from orders.services import count_active_orders
from orders.notifier import notify_order_update
from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet
from orders.tests import test_prestart_handoff, test_release_flow
from orders.tests.test_release_flow import screenshot
from wallet.services import get_wallet
from wallet.models import ProviderReport, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, PRESTART_HANDOFF_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class OrderClosureAuditTest(APITransactionTestCase):
    # 保留验收编号。已接单由客服改派，旧拒单请求只能被拒绝。
    transfer = test_prestart_handoff.PrestartHandoffTest.transfer

    def setUp(self):
        from orders.tests.test_points_redemption_preview import seed_recharge
        from engagement.services import config as membership_config
        membership_config()
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        for target in ('orders.views._schedule_auto_cancel', 'orders.views.enqueue_kook_dispatch', 'orders.views.enqueue_wecom_dispatch', 'orders.views.notify_order_update'):
            self.enterContext(patch(target))
        self.boss = make_user()
        self.first, self.second = [make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
                                   for _ in range(2)]
        self.admin = make_console_user(['order:view', 'order:dispatch', 'order:refund', 'order:settle', 'report:audit'])
        self.accounts = {}
        for user in (self.boss, self.first, self.second, self.admin):
            self.register(user)
        self.service = make_service(price=10000, commission_override=True, commission_rate=20)
        for player in (self.first, self.second):
            get_wallet(account=self.accounts[player.pk], user=player)
        wallet = make_wallet(self.boss, balance=100000)
        wallet.account = self.accounts[self.boss.pk]
        wallet.save(update_fields=['account'])
        seed_recharge(wallet)

    def register(self, user):
        account = get_or_create_account_for_legacy_user(user)
        for relation in ('escort_profile', 'admin_membership'):
            record = getattr(user, relation, None)
            if record:
                record.account = account
                record.save(update_fields=['account'])
        if getattr(user, 'escort_profile', None):
            account.openid = f'closure-{account.pk}'
            account.is_openid_bound = True
            account.save(update_fields=['openid', 'is_openid_bound'])
        self.accounts[user.pk] = account
        return account

    def login(self, user):
        token, _ = issue_account_tokens(self.accounts[user.pk])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data.get('data')

    def apply_for_order(self, order):
        from orders.tests.test_points_checkout_integration import upload_recording
        data = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                                        {'recording_id': upload_recording(self.client)}, format='json'))
        return data['my_applications'][0]['id']

    def grab_and_choose(self, order):
        credentials = dict(self.client._credentials)
        application = self.apply_for_order(order)
        self.login(self.boss)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/applications/{application}/select/'))
        self.client.credentials(**credentials)

    def new_order(self):
        self.login(self.boss)
        row = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'client_request_id': str(uuid4()),
            'dispatch_route': 'PUBLIC', 'dispatch_mode': 'BOSS_SELECT'}, format='json'))
        Order.objects.filter(pk=row['id']).update(created_at=timezone.now() - timedelta(hours=1))
        return Order.objects.get(pk=row['id'])

    def test_assigned_then_rejected_then_grabbed_order_only_pays_the_final_provider(self):
        order = self.new_order()
        self.login(self.first)
        self.grab_and_choose(order)
        denied = self.client.post(f'/api/orders/orders/{order.pk}/reject/', {'reason': '档期变更'})
        self.assertEqual(denied.data['errorCode'], 'ORDER_SELF_REJECTION_DISABLED')
        # 已有报单须先核对，不能靠改派撤销凭证。
        with transaction.atomic():
            self.ok(self.client.post('/api/wallet/reports/', {'order_id': order.pk}))
            refused = self.transfer(order.pk, self.first, self.second)
            self.assertEqual(refused.status_code, 400)
            self.assertIn('已有履约报单', refused.data['msg'])
            self.assertFalse(order.prestart_handoffs.exists())
            transaction.set_rollback(True)
        self.ok(self.transfer(order.pk, self.first, self.second))
        old = OrderProvider.objects.get(order=order, provider=self.first)
        self.assertEqual(old.provider_income, 0)
        self.assertIsNotNone(old.released_at)
        self.assertEqual(count_active_orders(self.accounts[self.first.pk]), 0)
        self.login(self.second)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        report = ProviderReport.objects.get(order=order, provider=self.second)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.first)
        denied = self.client.post('/api/wallet/reports/', {'order_id': order.pk})
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertFalse(order.provider_reports.filter(provider=self.first).exists())
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        test_release_flow.ReleaseFlowTest.settle_after_window(self)
        self.assertEqual(Wallet.objects.get(user=self.first).balance, 0)
        self.assertEqual(Wallet.objects.get(user=self.second).balance, 8000)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)
        self.first.escort_profile.refresh_from_db()
        self.assertEqual(self.first.escort_profile.completed_order_count, 0)

    def test_same_provider_can_rejoin_after_rejection_without_duplicate_shares(self):
        order = self.new_order()
        self.login(self.first)
        self.grab_and_choose(order)
        share = order.providers.get()
        denied = self.client.post(f'/api/orders/orders/{order.pk}/reject/')
        self.assertEqual(denied.data['errorCode'], 'ORDER_SELF_REJECTION_DISABLED')
        self.ok(self.transfer(order.pk, self.first, self.second))
        self.ok(self.transfer(order.pk, self.second, self.first))
        self.assertEqual(order.providers.get(released_at__isnull=True).pk, share.pk)
        share.refresh_from_db()
        self.assertIsNone(share.released_at)
        self.assertEqual(share.provider_income, 8000)

    def test_reassigning_legacy_pending_order_releases_stale_provider_share(self):
        order = self.new_order()
        stale = OrderProvider.objects.create(
            order=order, provider=self.first, provider_account=self.accounts[self.first.pk],
            settlement_base=10000, provider_income=8000, commission_rate=20,
        )
        self.login(self.second)
        self.grab_and_choose(order)
        stale.refresh_from_db()
        self.assertIsNotNone(stale.released_at)
        self.assertEqual(stale.provider_income, 0)
        self.assertEqual(sum(order.providers.values_list('provider_income', flat=True)), 8000)

    def test_busy_provider_with_capacity_sees_grab_action_and_can_take_second_order(self):
        first, second = self.new_order(), self.new_order()
        self.login(self.first)
        self.grab_and_choose(first)
        rows = self.ok(self.client.get('/api/orders/orders/?status=pending'))
        self.assertIn('GRAB', next(r for r in rows if r['id'] == second.pk)['allowed_actions'])
        self.grab_and_choose(second)
        self.assertEqual(count_active_orders(self.accounts[self.first.pk]), 2)

    def test_unverified_or_unpaid_deposit_is_blocked_at_every_assignment_entry(self):
        order = self.new_order()
        for fields in ({'is_verified': False, 'deposit_required': 0}, {'is_verified': True, 'deposit_required': 100, 'deposit_paid': 0}):
            with self.subTest(fields=fields):
                type(self.first.escort_profile).objects.filter(user=self.first).update(**fields)
                self.login(self.first)
                self.assertEqual(self.ok(self.client.get('/api/orders/orders/?status=pending')), [])
                self.assertEqual(self.client.post(f'/api/orders/orders/{order.pk}/grab/').data['code'], 400)
                self.login(self.boss)
                self.assertEqual(self.client.post('/api/orders/create/', {'service_id': self.service.pk, 'provider_id': self.accounts[self.first.pk].pk}).data['code'], 400)
                self.login(self.admin)
                self.assert_direct_assignment_closed(order)
                self.assertEqual(self.client.post('/api/admin/orders/dispatch/', {'customer_id': self.accounts[self.boss.pk].pk, 'service_id': self.service.pk, 'provider_id': self.accounts[self.first.pk].pk}).data['code'], 400)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 90000)

    def test_read_only_staff_cannot_bypass_admin_permissions_using_legacy_order_routes(self):
        reader = make_console_user(['order:view'])
        self.register(reader)
        order = self.new_order()
        self.login(reader)
        self.assertEqual(self.client.post(f'/api/orders/orders/{order.pk}/assign/', {'provider_id': self.accounts[self.first.pk].pk}).status_code, 403)
        self.assertEqual(self.client.post(f'/api/orders/orders/{order.pk}/refund/', {'reason': '越权退款'}).status_code, 403)

    def test_refunded_order_cannot_edit_existing_report_evidence(self):
        order = self.new_order()
        self.login(self.first)
        self.grab_and_choose(order)
        report = self.ok(self.client.post('/api/wallet/reports/', {'order_id': order.pk}))
        uploaded = self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/", {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order.pk}/refund/', {'reason': '售后终止'}))
        self.login(self.first)
        self.assertFalse(self.ok(self.client.get('/api/wallet/reports/'))[0]['can_edit'])
        self.assertEqual(self.client.post(f"/api/wallet/reports/{report['id']}/images/", {'kind': 'ENTRY', 'image': screenshot()}, format='multipart').data['code'], 400)
        self.assertEqual(self.client.delete(f"/api/wallet/reports/{report['id']}/images/{uploaded['result_images'][0]['id']}/").data['code'], 400)

    def test_expired_order_cannot_be_assigned_before_timeout_worker_runs(self):
        order = self.new_order()
        self.login(self.first)
        application = self.apply_for_order(order)
        Order.objects.filter(pk=order.pk).update(auto_cancel_at=timezone.now() - timedelta(seconds=1))
        self.login(self.boss)
        refused = self.client.post(f'/api/orders/orders/{order.pk}/applications/{application}/select/')
        self.assertEqual(refused.status_code, 400, refused.data)
        self.login(self.admin)
        self.assert_direct_assignment_closed(order)

    def assert_direct_assignment_closed(self, order):
        for path in (f'/api/admin/orders/{order.pk}/assign/', f'/api/orders/orders/{order.pk}/assign/'):
            response = self.client.post(path, {'provider_id': self.accounts[self.first.pk].pk})
            self.assertEqual(response.status_code, 409, response.data)
            self.assertIn('不能直接指定陪玩', response.data['msg'])
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING)
        self.assertFalse(order.providers.exists())

    def test_admin_cannot_start_or_complete_an_unpaid_order(self):
        order = self.new_order()
        self.login(self.admin)
        for state, action in ((Order.Status.GRABBED, 'start'), (Order.Status.IN_SERVICE, 'complete')):
            Order.objects.filter(pk=order.pk).update(status=state, payment_status=Order.PaymentStatus.UNPAID, provider=self.first)
            self.assertEqual(self.client.post(f'/api/admin/orders/{order.pk}/{action}/').data['code'], 400)
            order.refresh_from_db()
            self.assertEqual(order.status, state)
        self.assertEqual(Wallet.objects.get(user=self.first).balance, 0)

    def test_legacy_refund_cannot_refund_already_paid_provider_shares(self):
        order = self.new_order()
        self.login(self.first)
        self.grab_and_choose(order)
        order.providers.update(settled_at=timezone.now())
        self.login(self.admin)
        response = self.client.post(f'/api/orders/orders/{order.pk}/refund/', {'reason': '测试已结算防护'})
        self.assertEqual(response.data['code'], 400)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 90000)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.GRABBED)

    def dispatch_payload(self):
        from console.grab_config import save_grab_window

        self.enterContext(override_settings(GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                                            GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True))
        save_grab_window(30, 0, lambda *_: None)
        self.login(self.admin)
        return {'customer_id': self.accounts[self.boss.pk].pk, 'service_id': self.service.pk, 'client_request_id': str(uuid4())}

    def test_admin_dispatch_rejects_stale_quote_before_debit_then_accepts_reconfirmed_price(self):
        payload = {**self.dispatch_payload(), 'expected_amount': 10000}
        self.service.price = 15000
        self.service.save(update_fields=['price'])
        response = self.client.post('/api/admin/orders/dispatch/', payload, format='json')
        self.assertEqual(response.data['errorCode'], 'PRICE_CHANGED')
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 100000)
        self.assertFalse(Order.objects.exists())
        payload['expected_amount'] = 15000
        self.ok(self.client.post('/api/admin/orders/dispatch/', payload, format='json'))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 85000)

    def test_admin_dispatch_sends_order_updates_and_timeout_only_after_commit(self):
        payload = self.dispatch_payload()
        with patch('console.views_orders.notify_order_update') as notify, \
             patch('console.views_orders._schedule_auto_cancel') as schedule, \
             patch('console.views_orders.enqueue_kook_dispatch'), patch('console.views_orders.enqueue_wecom_dispatch'):
            with transaction.atomic():
                order = self.ok(self.client.post('/api/admin/orders/dispatch/', payload, format='json'))
                notify.assert_not_called()
                schedule.assert_not_called()
            self.assertEqual(notify.call_args.args[0].pk, order['id'])
            self.assertEqual(schedule.call_args.args[0].pk, order['id'])

    def test_admin_dispatch_rollback_does_not_send_order_update_or_timeout(self):
        payload = self.dispatch_payload()
        with patch('console.views_orders.notify_order_update') as notify, \
             patch('console.views_orders._schedule_auto_cancel') as schedule, \
             patch('console.views_orders.enqueue_kook_dispatch'), patch('console.views_orders.enqueue_wecom_dispatch'):
            with transaction.atomic():
                self.ok(self.client.post('/api/admin/orders/dispatch/', payload, format='json'))
                transaction.set_rollback(True)
            notify.assert_not_called()
            schedule.assert_not_called()
        self.assertFalse(Order.objects.exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 100000)

    def test_admin_dispatch_assignment_failure_rolls_back_and_same_request_can_retry(self):
        payload = self.dispatch_payload()
        refused = self.client.post('/api/admin/orders/dispatch/',
            {**payload, 'provider_id': self.accounts[self.first.pk].pk}, format='json')
        self.assertEqual(refused.status_code, 400)
        self.assertIn('请勿指定陪玩', refused.data['msg'])

        def reject_opening(order, payment, pool):
            self.assertIsNotNone(pool)
            self.assertEqual(order.transactions.get(tx_type='PAY').pk, payment.pk)
            raise ValidationError('开池失败')

        with patch('orders.grab_opening_intent.capture_isolated_payment', side_effect=reject_opening) as opening, \
             patch('console.views_orders.notify_order_update') as notify, \
             patch('console.views_orders._push_message_safe') as push:
            with transaction.atomic():
                response = self.client.post('/api/admin/orders/dispatch/', payload, format='json')
            self.assertEqual(response.data['code'], 400)
            opening.assert_called_once()
            notify.assert_not_called()
            push.assert_not_called()
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 100000)
        with patch('console.views_orders.notify_order_update') as notify:
            with transaction.atomic():
                order = self.ok(self.client.post('/api/admin/orders/dispatch/', payload, format='json'))
                notify.assert_not_called()
            notify.assert_called_once()
        self.assertEqual(order['status'], Order.Status.PENDING)
        self.assertFalse(OrderProvider.objects.filter(order_id=order['id']).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 90000)
        self.assertEqual(Transaction.objects.filter(order_id=order['id'], tx_type='PAY').count(), 1)

    def test_public_broadcast_contains_no_private_order_data(self):
        order = self.new_order()
        with patch('orders.notifier.get_channel_layer') as get_layer:
            layer = get_layer.return_value
            layer.group_send = AsyncMock()
            notify_order_update(order)
            public_events = [call.args[1]['data'] for call in layer.group_send.call_args_list if call.args[0] == 'providers']
        self.assertEqual(public_events, [{}])

    def test_broken_notification_channel_does_not_fail_committed_order(self):
        order = self.new_order()
        with patch('orders.notifier.get_channel_layer', side_effect=RuntimeError('channel unavailable')):
            with self.assertLogs('orders.notifier', level='WARNING'):
                notify_order_update(order)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 90000)
