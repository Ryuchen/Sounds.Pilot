"""Real grab receipts distinguish retries, competitors and new operations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.db import close_old_connections, connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from common import integration_gates
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderApplication
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider
from site_messages.models import Message
from wallet.models import IdempotencyKey


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class GrabReceiptTest(APITransactionTestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def prepare(self, team=False):
        other = make_provider(display_name='另一位陪玩', deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        for user in (self.provider, other):
            self.accounts[user.pk] = get_or_create_account_for_legacy_user(user)
            account = self.accounts[user.pk]
            account.openid = f'grab-receipt-{account.pk}'
            account.is_openid_bound = True
            account.save(update_fields=['openid', 'is_openid_bound'])
            profile = user.escort_profile
            profile.account = self.accounts[user.pk]
            profile.pass_tier = 'BLACK'
            profile.pass_expires_at = timezone.now() + timedelta(days=1)
            profile.save(update_fields=['account', 'pass_tier', 'pass_expires_at'])
        if team:
            self.service.billing_provider_count = 2
            self.service.save(update_fields=['billing_provider_count'])
        from console.grab_config import save_grab_window
        from console.capacity_config import save_capacity
        from orders.capacity import current_capacity_rules
        save_grab_window(30, 0, lambda *args: None)
        save_capacity(3, current_capacity_rules()['version'], lambda *args: None)
        self.ok(self.recharge())
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'dispatch_mode': 'BOSS_SELECT' if team else 'AUTO_GRAB', 'client_request_id': 'grab-receipt-order'}, format='json'))
        Order.objects.filter(pk=data['id']).update(pool_entered_at=timezone.now()-timedelta(hours=1))
        return Order.objects.get(pk=data['id']), other

    @integration_gates.ordinary_settlement
    def test_grab_replay_competitor_and_later_order_state(self):
        from stores.models import Store
        self.assertEqual(Store.objects.filter(slug='shenglang').update(provider_name_prefix='SL'), 1)
        original_name = self.provider.escort_profile.display_name
        order, other = self.prepare()
        url = f'/api/orders/orders/{order.pk}/grab/'
        self.login(self.provider)
        payload = {'team_size': 1, 'client_request_id': 'grab-original'}
        self.ok(self.client.post(url, payload, format='json'))
        replay = self.ok(self.client.post(url, payload, format='json'))
        self.assertTrue(replay['request_replayed'])
        self.assertEqual(order.status_logs.filter(action='GRAB').count(), 1)
        notices = Message.objects.filter(recipient_account=self.accounts[self.boss.pk], related_order_id=order.pk, title='大神已接单')
        self.assertEqual(notices.count(), 1)
        self.assertTrue(notices.get().preview.startswith('SL-' + original_name))
        self.provider.escort_profile.refresh_from_db()
        self.assertEqual(self.provider.escort_profile.display_name, original_name)
        changed = self.client.post(url, {'team_size': 2, 'partner_id': self.accounts[other.pk].pk,
                                        'client_request_id': 'grab-original'}, format='json')
        self.assertEqual(changed.status_code, 409)
        self.assertNotEqual(self.client.post(url, {'team_size': 1, 'client_request_id': 'grab-new'}, format='json').data['code'], 0)
        self.assertNotEqual(self.client.post(url, {'team_size': 1}, format='json').data['code'], 0)
        self.login(other)
        self.assertNotEqual(self.client.post(url, {'team_size': 1, 'client_request_id': 'grab-other'}, format='json').data['code'], 0)
        self.assertFalse(IdempotencyKey.objects.filter(account=self.accounts[other.pk], request_id='grab-other').exists())
        self.login(self.provider)
        rejected = self.client.post(f'/api/orders/orders/{order.pk}/reject/', {'reason': '隔离测试时间冲突'}, format='json')
        self.assertEqual(rejected.data['errorCode'], 'ORDER_SELF_REJECTION_DISABLED')
        replay = self.ok(self.client.post(url, payload, format='json'))
        self.assertEqual((replay['status'], replay['request_replayed']), ('GRABBED', True))
        self.login(other)
        self.assertNotEqual(self.client.post(url, {'team_size': 1, 'client_request_id': 'grab-other'}, format='json').data['code'], 0)
        self.login(self.provider)
        replay = self.ok(self.client.post(url, payload, format='json'))
        self.assertEqual(replay['status'], 'GRABBED')
        self.assertTrue(replay['can_operate'])

    @integration_gates.ordinary_settlement
    def test_team_application_retry_does_not_duplicate_invitation(self):
        order, partner = self.prepare(team=True)
        self.login(self.provider)
        url = f'/api/orders/orders/{order.pk}/grab/'
        payload = {'team_size': 2, 'partner_id': self.accounts[partner.pk].pk, 'client_request_id': 'team-application'}
        self.ok(self.client.post(url, payload, format='json'))
        self.assertTrue(self.ok(self.client.post(url, payload, format='json'))['request_replayed'])
        self.assertEqual(OrderApplication.objects.filter(order=order).count(), 1)
        self.assertEqual(Message.objects.filter(recipient_account=self.accounts[partner.pk], related_order_id=order.pk, title='收到组队邀请').count(), 1)
        changed = self.client.post(url, {'team_size': 1, 'client_request_id': 'team-application'}, format='json')
        self.assertEqual(changed.status_code, 409)

    def test_concurrent_retry_and_competitor(self):
        if connection.vendor != 'mysql':
            self.skipTest('requires isolated MySQL row locks')
        order, other = self.prepare()
        tokens = [issue_account_tokens(self.accounts[user.pk])[0] for user in (self.provider, other)]
        barrier = Barrier(3)

        def send(item):
            barrier.wait(timeout=30)
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens[0 if item < 2 else 1])
                request_key = 'same-grab' if item < 2 else 'competitor-grab'
                response = client.post(f'/api/orders/orders/{order.pk}/grab/',
                    {'team_size': 1, 'client_request_id': request_key}, format='json')
                return response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(send, range(3)))
        same = results[:2]
        competitor = results[2]
        # A concurrent request sharing the same key may observe the other
        # request's post-commit timing evidence as still pending. Any non-409
        # retry must resolve to the same durable receipt.
        for row in same:
            if row['code'] != 0:
                self.assertEqual(row['code'], 409, row)
                self.assertIn('抢单登记时间待核对', row['msg'])
        self.assertTrue(any(row['code'] == 0 for row in same), results)
        same_receipts = {row['data']['receipt_id'] for row in same if row['code'] == 0}
        self.assertEqual(len(same_receipts), 1, results)
        receipt_id = same_receipts.pop()
        self.assertEqual(competitor['code'], 0, competitor)
        self.assertEqual(competitor['data']['status'], 'PENDING')
        self.assertNotEqual(competitor['data']['receipt_id'], receipt_id)

        from orders.models import (OrderGrabPoolSnapshot, OrderGrabReceiptProbe, OrderGrabRound,
                                   OrderGrabSingleAdmission, OrderGrabSingleRoundState)
        from orders.grab_single_flow import resolve
        from django.db.models import F
        round_row = OrderGrabRound.objects.filter(pool__order_id=order.pk).first()
        self.assertEqual(OrderGrabReceiptProbe.objects.filter(
            round_id=round_row.pk, request_key__in=('same-grab', 'competitor-grab')).count(), 2)
        provider_account = self.accounts[self.provider.pk]
        admissions = OrderGrabSingleAdmission.objects.filter(
            round_id=round_row.pk, account=provider_account, phase='OPEN', status='ACTIVE')
        self.assertEqual(admissions.count(), 1)
        self.assertEqual(admissions.get().receipt.request_key, 'same-grab')

        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens[0])
        replay = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
            {'team_size': 1, 'client_request_id': 'same-grab'}, format='json')
        self.assertEqual(replay.data['code'], 0, replay.data)
        self.assertEqual(replay.data['data']['receipt_id'], receipt_id)

        shift = round_row.deadline - timezone.now() + timedelta(seconds=5)
        OrderGrabPoolSnapshot.objects.filter(pk=round_row.pool_id).update(
            opened_at=F('opened_at') - shift, original_total_deadline=F('original_total_deadline') - shift,
            first_deadline=F('first_deadline') - shift, total_deadline=F('total_deadline') - shift)
        OrderGrabRound.objects.filter(pk=round_row.pk).update(
            opened_at=F('opened_at') - shift, deadline=F('deadline') - shift,
            total_deadline=F('total_deadline') - shift)
        OrderGrabReceiptProbe.objects.filter(round_id=round_row.pk).update(
            lower_at=F('lower_at') - shift, upper_observed_at=F('upper_observed_at') - shift,
            cutoff_at=F('cutoff_at') - shift)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.GRABBED)
        self.assertIn(order.provider_account_id, (provider_account.pk, self.accounts[other.pk].pk))
        state = OrderGrabSingleRoundState.objects.get(round_id=round_row.pk)
        self.assertEqual(state.status, 'ASSIGNED')
        self.assertEqual(state.winner.single_admission.account_id, order.provider_account_id)
        self.assertEqual(order.status_logs.filter(action='GRAB').count(), 1)
        self.assertEqual(Message.objects.filter(
            recipient_account=self.accounts[self.boss.pk], related_order_id=order.pk,
            title='陪玩已接单').count(), 1)
