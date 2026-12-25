"""Role-scoped feedback after actual staff and public order rejection."""
from uuid import uuid4

from django.test import override_settings, skipUnlessDBFeature
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet
from users.models import EscortLevel, EscortProfile
from wallet.models import SystemConfig, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False,
                   WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_TEAM_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True)
class RejectRouteFeedbackTest(APITransactionTestCase):
    def setUp(self):
        from console.grab_config import save_grab_window
        from engagement.models import PointFundingLot
        from engagement.services import config as membership_config
        from tempfile import TemporaryDirectory
        membership_config()
        save_grab_window(30, 0, lambda *args: None)
        media = TemporaryDirectory(prefix='pilot-reject-route-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        self.boss = make_user()
        self.staff = make_console_user(['order:view', 'order:dispatch'])
        self.provider = make_provider(deposit_mode='EARNINGS')
        self.observer = make_provider(deposit_mode='EARNINGS')
        self.accounts = {user.pk: get_or_create_account_for_legacy_user(user)
                         for user in (self.boss, self.staff, self.provider, self.observer)}
        self.staff.admin_membership.account = self.accounts[self.staff.pk]
        self.staff.admin_membership.save(update_fields=['account'])
        for user in (self.provider, self.observer):
            EscortProfile.objects.filter(user=user).update(account=self.accounts[user.pk])
        self.service = make_service(price=10000, billing_provider_count=1, commission_rate=20)
        wallet = make_wallet(self.boss, balance=50000)
        wallet.account = self.accounts[self.boss.pk]
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.create(account=self.accounts[self.boss.pk], source_key='reject-route-principal',
                                       kind=PointFundingLot.Kind.PREPAID, remaining=50000)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(
                key=f'provider_pass_delay_seconds_{tier}', defaults={'value': '0'},
            )

    def login(self, user):
        token, _ = issue_account_tokens(self.accounts[user.pk])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def record(self, user, title):
        from users.test_voice_recordings import audio_file
        self.login(user)
        return self.ok(self.client.post('/api/users/recordings/', {
            'audio': audio_file(), 'title': title, 'client_request_id': str(uuid4()),
        }, format='multipart'))['data']['id']

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data

    def create(self, route, **fields):
        self.login(self.boss)
        return self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'dispatch_route': route,
            'client_request_id': str(uuid4()), **fields,
        }, format='json'))['data']['id']

    def pool(self, user):
        self.login(user)
        return self.ok(self.client.get('/api/orders/orders/', {'status': 'pending'}))['data']

    def boss_messages(self):
        self.login(self.boss)
        return self.ok(self.client.get('/api/messages/', {'type': 'ORDER'}))['data']['messages']

    def assert_direct_assignment_blocked(self, response):
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 409, response.data)
        self.assertEqual(response.data['errorCode'], 'CONFLICT', response.data)
        self.assertEqual(
            response.data['msg'],
            '客服安排的新单由抢单池自动分发，不能直接指定陪玩；已安排订单请使用改派或转单流程',
        )

    def assert_self_rejection_blocked(self, response):
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 400, response.data)
        self.assertEqual(response.data['errorCode'], 'ORDER_SELF_REJECTION_DISABLED', response.data)
        self.assertEqual(response.data['msg'], '订单已分配后不能自行拒单，请联系客服协调处理')

    def test_staff_rejection_returns_to_staff_and_tells_each_role(self):
        from orders.models import Order, OrderProvider, OrderStatusLog
        order_id = self.create('STAFF')
        before = (Order.objects.get(pk=order_id).status, Order.objects.get(pk=order_id).dispatch_route,
                  Order.objects.get(pk=order_id).provider_account_id,
                  Wallet.objects.get(user=self.boss).balance,
                  Transaction.objects.filter(order_id=order_id).count())
        self.login(self.staff)
        denied = self.client.post(f'/api/admin/orders/{order_id}/assign/', {
            'provider_id': self.accounts[self.provider.pk].pk,
        }, format='json')
        self.assert_direct_assignment_blocked(denied)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.dispatch_route, order.provider_id, order.provider_account_id),
                         ('PENDING', 'STAFF', None, None))
        self.assertFalse(OrderProvider.objects.filter(order_id=order_id).exists())
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.ASSIGN).exists())
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, before[3])
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), before[4])
        self.assertEqual((order.status, order.dispatch_route, order.provider_account_id, order.payment_status),
                         (before[0], before[1], before[2], 'PAID'))
        self.assertFalse(any(row['related_order_id'] == order_id and row['title'] == '陪玩已拒单'
                             for row in self.boss_messages()))

    def test_assigned_income_uses_provider_account_when_legacy_assignment_is_absent(self):
        from orders.models import Order, OrderProvider
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT',
                               provider_id=self.accounts[self.provider.pk].pk)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.provider_account_id),
                         ('GRABBED', self.accounts[self.provider.pk].pk))
        assignment = OrderProvider.objects.get(order_id=order_id, provider_account=self.accounts[self.provider.pk])
        expected = assignment.provider_income
        self.assertGreater(expected, 0)
        # Account-based assignments can remain after the optional legacy link is removed.
        assignment.provider = None
        assignment.save(update_fields=['provider'])
        self.login(self.provider)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['data']
        self.assertEqual((detail['status'], detail['expected_income']), ('GRABBED', expected))
        rows = self.ok(self.client.get('/api/orders/orders/', {'status': 'all'}))['data']
        if isinstance(rows, dict):
            rows = rows['list']
        self.assertEqual(next(row for row in rows if row['id'] == order_id)['expected_income'], expected)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 40000)

    def test_public_rejection_returns_to_public_pool(self):
        from orders.models import Order, OrderStatusLog
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT',
                               provider_id=self.accounts[self.provider.pk].pk)
        self.assertEqual(Order.objects.get(pk=order_id).status, 'GRABBED')
        self.assertNotIn(order_id, [row['id'] for row in self.pool(self.observer)])
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.dispatch_route, order.provider_account_id, order.payment_status),
                         ('GRABBED', 'PUBLIC', self.accounts[self.provider.pk].pk, 'PAID'))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertNotIn(order_id, [row['id'] for row in self.pool(self.observer)])
        self.assertFalse(any(row['related_order_id'] == order_id and row['title'] == '陪玩已拒单'
                             for row in self.boss_messages()))
        unassigned = self.create('PUBLIC', dispatch_mode='AUTO_GRAB')
        self.assertIn(unassigned, [row['id'] for row in self.pool(self.observer)])
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before - 10000)

    def test_returned_pool_income_uses_each_provider_and_matches_regrab(self):
        from orders.models import Order, OrderStatusLog
        low_cut = EscortLevel.objects.create(name='低抽成', commission_rate=10)
        high_cut = EscortLevel.objects.create(name='高抽成', commission_rate=30)
        EscortProfile.objects.filter(user=self.provider).update(level=low_cut)
        EscortProfile.objects.filter(user=self.observer).update(level=high_cut)
        self.service.commission_policy = 'REGULAR'
        self.service.save(update_fields=['commission_policy'])
        low_order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT',
                                   provider_id=self.accounts[self.provider.pk].pk)
        high_order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT',
                                    provider_id=self.accounts[self.observer.pk].pk)

        self.login(self.provider)
        low_detail = self.ok(self.client.get(f'/api/orders/orders/{low_order_id}/'))['data']
        self.assertEqual((low_detail['status'], low_detail['expected_income']), ('GRABBED', 9000))
        self.login(self.observer)
        high_detail = self.ok(self.client.get(f'/api/orders/orders/{high_order_id}/'))['data']
        self.assertEqual((high_detail['status'], high_detail['expected_income']), ('GRABBED', 7000))

        pool_order_id = self.create('PUBLIC', dispatch_mode='AUTO_GRAB')
        first = next(row for row in self.pool(self.provider) if row['id'] == pool_order_id)
        self.assertEqual(first['expected_income'], 9000)
        other = next(row for row in self.pool(self.observer) if row['id'] == pool_order_id)
        self.assertEqual(other['expected_income'], 7000)

        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=low_order_id).count()
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{low_order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order = Order.objects.get(pk=low_order_id)
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[self.provider.pk].pk))
        self.assertFalse(OrderStatusLog.objects.filter(order_id=low_order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=low_order_id).count(), tx_before)
        history = self.ok(self.client.get('/api/orders/orders/', {'status': 'all'}))['data']
        previous = next(row for row in history if row['id'] == low_order_id)
        self.assertEqual((previous['status'], previous['my_assignment_departure'], previous['expected_income']),
                         ('GRABBED', None, 9000))
        self.assertNotIn('GRAB', previous['allowed_actions'])
        self.assertIn('START', previous['allowed_actions'])

    def test_provider_history_paginates_and_searches_real_rejected_orders(self):
        from console.capacity_config import save_capacity
        from engagement.models import PointFundingLot
        from orders.models import Order, OrderStatusLog
        save_capacity(100, 0, lambda *args: None)
        wallet = Wallet.objects.get(user=self.boss)
        wallet.balance = 210000
        wallet.save(update_fields=['balance'])
        PointFundingLot.objects.filter(account=self.accounts[self.boss.pk]).update(remaining=210000)
        ids = []
        for _ in range(21):
            ids.append(self.create('PUBLIC', dispatch_mode='BOSS_SELECT',
                                   provider_id=self.accounts[self.provider.pk].pk))
        self.login(self.provider)
        first = self.ok(self.client.get('/api/orders/orders/', {'status': 'all', 'page': 1, 'page_size': 20}))['data']
        second = self.ok(self.client.get('/api/orders/orders/', {'status': 'all', 'page': 2, 'page_size': 20}))['data']
        self.assertEqual((first['total'], len(first['list']), second['total'], len(second['list'])), (21, 20, 21, 1))
        self.assertEqual([row['id'] for row in first['list']] + [row['id'] for row in second['list']], list(reversed(ids)))
        target = second['list'][0]
        found = self.ok(self.client.get('/api/orders/orders/', {'status': 'all', 'page': 1, 'q': target['order_no']}))['data']
        self.assertEqual((found['total'], found['list'][0]['id']), (1, target['id']))
        self.assertEqual((found['list'][0]['status'], found['list'][0]['my_assignment_departure'],
                          found['list'][0]['expected_income']), ('GRABBED', None, 8000))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 0)
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{target["id"]}/reject/', {'reason': '测试档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        self.assertEqual(Order.objects.get(pk=target['id']).status, 'GRABBED')
        self.assertFalse(OrderStatusLog.objects.filter(order_id=target['id'], action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(len(self.ok(self.client.get('/api/orders/orders/', {'status': 'all'}))['data']), 21)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 0)

    def test_provider_application_history_follows_boss_selection(self):
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT')
        recordings = {user.pk: self.record(user, '本人试音') for user in (self.provider, self.observer)}
        application_ids = []
        for user in (self.provider, self.observer):
            self.login(user)
            result = self.ok(self.client.post(f'/api/orders/orders/{order_id}/grab/', {
                'recording_id': recordings[user.pk],
            }, format='json'))['data']
            application_ids.append(result['my_applications'][0]['id'])
            history = self.ok(self.client.get('/api/orders/applications/mine/'))['data']
            self.assertEqual((history['total'], history['list'][0]['id'], history['list'][0]['status']),
                             (1, application_ids[-1], 'PENDING'))
        self.login(self.boss)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/applications/{application_ids[1]}/select/', {}, format='json'))
        for user, expected in ((self.provider, 'NOT_SELECTED'), (self.observer, 'SELECTED')):
            self.login(user)
            history = self.ok(self.client.get('/api/orders/applications/mine/'))['data']
            self.assertEqual((history['total'], history['list'][0]['status']), (1, expected))
            detail = self.ok(self.client.get(f"/api/orders/orders/{order_id}/applications/{history['list'][0]['id']}/mine/"))['data']
            self.assertEqual(detail['application']['status'], expected)
        self.login(self.boss)
        self.assertEqual(self.client.get('/api/orders/applications/mine/').status_code, 403)

    def test_invited_teammate_can_find_and_confirm_application_in_history(self):
        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.purchase_mode = 'CONSULT'
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count', 'purchase_mode'])
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT')
        first = self.record(self.provider, '队长试音')
        second = self.record(self.observer, '队友试音')
        self.login(self.provider)
        application = self.ok(self.client.post(f'/api/orders/orders/{order_id}/grab/', {
            'team_size': 2, 'partner_id': self.accounts[self.observer.pk].pk,
            'recording_id': first}, format='json'))['data']['my_applications'][0]
        self.login(self.observer)
        row = self.ok(self.client.get('/api/orders/applications/mine/'))['data']['list'][0]
        self.assertEqual((row['id'], row['is_partner'], row['partner_confirmed'], len(row['members'])),
                         (application['id'], True, False, 2))
        self.ok(self.client.post(f"/api/orders/orders/{order_id}/applications/{row['id']}/action/",
                                 {'action': 'CONFIRM_TEAM', 'recording_id': second}, format='json'))
        self.assertTrue(self.ok(self.client.get('/api/orders/applications/mine/'))['data']['list'][0]['partner_confirmed'])
        self.login(self.boss)
        self.ok(self.client.post(f"/api/orders/orders/{order_id}/applications/{row['id']}/select/", {}, format='json'))
        self.login(self.observer)
        self.assertEqual(self.ok(self.client.get('/api/orders/applications/mine/'))['data']['list'][0]['status'], 'SELECTED')

    @skipUnlessDBFeature('has_select_for_update')
    def test_boss_selection_and_partner_withdrawal_have_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import close_old_connections
        from rest_framework.test import APIClient
        from orders.models import Order, OrderApplication

        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.purchase_mode = 'CONSULT'
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count', 'purchase_mode'])
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT')
        first = self.record(self.provider, '队长试音')
        second = self.record(self.observer, '队友试音')
        self.login(self.provider)
        app = self.ok(self.client.post(f'/api/orders/orders/{order_id}/grab/', {
            'team_size': 2, 'partner_id': self.accounts[self.observer.pk].pk,
            'recording_id': first}, format='json'))['data']['my_applications'][0]
        self.login(self.observer)
        self.ok(self.client.post(f"/api/orders/orders/{order_id}/applications/{app['id']}/action/",
                                 {'action': 'CONFIRM_TEAM', 'recording_id': second}, format='json'))
        barrier = Barrier(2)
        tokens = {user.pk: issue_account_tokens(self.accounts[user.pk])[0] for user in (self.boss, self.observer)}
        def run(user, suffix, data):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens[user.pk])
                barrier.wait(timeout=10)
                response = client.post(f"/api/orders/orders/{order_id}/applications/{app['id']}/{suffix}/", data, format='json')
                return response.data['code']
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as executor:
            selection = executor.submit(run, self.boss, 'select', {})
            withdrawal = executor.submit(run, self.observer, 'action', {'action':'WITHDRAW'})
            selection_code, withdrawal_code = selection.result(timeout=30), withdrawal.result(timeout=30)
        self.assertEqual([selection_code, withdrawal_code].count(0), 1)
        order = Order.objects.get(pk=order_id)
        row = OrderApplication.objects.get(pk=app['id'])
        if selection_code == 0:
            self.assertEqual((order.status, row.status), ('GRABBED', 'SELECTED'))
            self.assertEqual(order.providers.filter(released_at__isnull=True).count(), 2)
        else:
            self.assertEqual((order.status, row.status), ('PENDING', 'WITHDRAWN'))
            self.assertEqual(order.providers.filter(released_at__isnull=True).count(), 0)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 30000)


    def test_boss_selection_mode_survives_rejection_and_next_application(self):
        from orders.models import Order, OrderApplication, OrderStatusLog
        order_id = self.create('PUBLIC', dispatch_mode='BOSS_SELECT')
        first = self.record(self.provider, '首次试音')
        second = self.record(self.observer, '再次试音')
        self.login(self.provider)
        application = self.ok(self.client.post(f'/api/orders/orders/{order_id}/grab/', {
            'recording_id': first}, format='json'))['data']
        app_id = application['my_applications'][0]['id']
        self.login(self.boss)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/applications/{app_id}/select/', {}, format='json'))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 40000)
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[self.provider.pk].pk))
        self.assertEqual(order.providers.filter(released_at__isnull=True).count(), 1)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['data']
        self.assertEqual((detail['status'], detail['my_assignment_departure']), ('GRABBED', None))
        self.assertIn('START', detail['allowed_actions'])
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertFalse(any(row['related_order_id'] == order_id and row['title'] == '陪玩已拒单'
                             for row in self.boss_messages()))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)

        self.login(self.observer)
        second_attempt = self.client.post(f'/api/orders/orders/{order_id}/grab/', {
            'recording_id': second}, format='json')
        self.assertNotEqual(second_attempt.status_code, 200, second_attempt.data)
        self.assertNotEqual(second_attempt.data['code'], 0, second_attempt.data)
        self.assertFalse(OrderApplication.objects.filter(
            order_id=order_id, applicant=self.accounts[self.observer.pk]).exists())
        self.assertNotIn(order_id, [row['id'] for row in self.pool(self.observer)])

    def test_boss_direct_assignment_returns_to_boss_selection(self):
        from orders.models import Order, OrderApplication, OrderStatusLog
        order_id = self.create('PUBLIC', provider_ids=[self.accounts[self.provider.pk].pk])
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.provider_account_id),
                         ('GRABBED', self.accounts[self.provider.pk].pk))
        requires_selection = order.requires_boss_selection
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id, order.dispatch_route,
                          order.requires_boss_selection),
                         ('GRABBED', self.accounts[self.provider.pk].pk, 'PUBLIC', requires_selection))
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)
        self.login(self.observer)
        applied = self.client.post(f'/api/orders/orders/{order_id}/grab/', {}, format='json')
        self.assertNotEqual(applied.status_code, 200, applied.data)
        self.assertNotEqual(applied.data['code'], 0, applied.data)
        self.assertFalse(OrderApplication.objects.filter(order_id=order_id).exists())

    def test_staff_assignment_of_public_direct_order_preserves_direct_mode(self):
        from orders.models import Order, OrderProvider
        order_id = self.create('PUBLIC', dispatch_mode='AUTO_GRAB')
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.dispatch_route, order.provider_account_id,
                          order.requires_boss_selection), ('PENDING', 'PUBLIC', None, False))
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.staff)
        denied = self.client.post(f'/api/admin/orders/{order_id}/assign/', {
            'provider_id': self.accounts[self.provider.pk].pk,
        }, format='json')
        self.assert_direct_assignment_blocked(denied)
        order.refresh_from_db()
        self.assertEqual((order.status, order.dispatch_route, order.provider_id, order.provider_account_id,
                          order.requires_boss_selection), ('PENDING', 'PUBLIC', None, None, False))
        self.assertFalse(OrderProvider.objects.filter(order_id=order_id).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)
        self.assertIn(order_id, [row['id'] for row in self.pool(self.observer)])

    def test_missing_historical_assignment_log_keeps_previous_fallback(self):
        from orders.models import Order, OrderStatusLog
        order_id = self.create('PUBLIC', provider_ids=[self.accounts[self.provider.pk].pk])
        OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.ASSIGN).delete()
        order = Order.objects.get(pk=order_id)
        requires_selection = order.requires_boss_selection
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id, order.requires_boss_selection),
                         ('GRABBED', self.accounts[self.provider.pk].pk, requires_selection))
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)
        self.assertNotIn(order_id, [row['id'] for row in self.pool(self.observer)])

    def test_staff_created_direct_assignment_retains_boss_selection_fallback(self):
        from orders.models import Order, OrderProvider
        before_orders = Order.objects.count()
        before_tx = Transaction.objects.count()
        self.login(self.staff)
        denied = self.client.post('/api/admin/orders/dispatch/', {
            'customer_id': self.accounts[self.boss.pk].pk, 'service_id': self.service.pk,
            'escort_mode': 'SINGLE', 'providers': [{'provider_id': self.accounts[self.provider.pk].pk}],
            'expected_amount': 10000, 'client_request_id': str(uuid4()),
        }, format='json')
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertEqual((denied.data['code'], denied.data['errorCode']), (400, 'BAD_REQUEST'), denied.data)
        self.assertEqual(denied.data['msg'], '客服代下新单统一进入抢单池，请勿指定陪玩')
        self.assertEqual(Order.objects.count(), before_orders)
        self.assertFalse(OrderProvider.objects.filter(provider_account=self.accounts[self.provider.pk]).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 50000)
        self.assertEqual(Transaction.objects.count(), before_tx)

        created = self.ok(self.client.post('/api/admin/orders/dispatch/', {
            'customer_id': self.accounts[self.boss.pk].pk, 'service_id': self.service.pk,
            'escort_mode': 'SINGLE', 'providers': [],
            'expected_amount': 10000, 'client_request_id': str(uuid4()),
        }, format='json'))['data']
        order = Order.objects.get(pk=created['id'])
        self.assertEqual((order.status, order.provider_id, order.provider_account_id, order.payment_status),
                         ('PENDING', None, None, 'PAID'))
        self.assertFalse(order.providers.exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 40000)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)

    def test_missing_historical_creator_identity_keeps_previous_fallback(self):
        from orders.models import Order, OrderProvider, OrderStatusLog
        order_id = self.create('PUBLIC', dispatch_mode='AUTO_GRAB')
        OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.CREATE).update(
            operator=None, operator_account=None,
        )
        balance_before = Wallet.objects.get(user=self.boss).balance
        tx_before = Transaction.objects.filter(order_id=order_id).count()
        self.login(self.staff)
        denied = self.client.post(f'/api/admin/orders/{order_id}/assign/', {
            'provider_id': self.accounts[self.provider.pk].pk,
        }, format='json')
        self.assert_direct_assignment_blocked(denied)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.dispatch_route, order.provider_id, order.provider_account_id),
                         ('PENDING', 'PUBLIC', None, None))
        self.assertFalse(OrderProvider.objects.filter(order_id=order_id).exists())
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assert_self_rejection_blocked(rejected)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))
        self.assertFalse(OrderStatusLog.objects.filter(order_id=order_id, action=OrderStatusLog.Action.REJECT).exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_before)
        self.assertEqual(Transaction.objects.filter(order_id=order_id).count(), tx_before)
