from unittest.mock import AsyncMock, patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership, AdminRole
from orders.models import Evaluation
from orders.tests.factories import make_completed_order, make_provider, make_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store

from .models import Broadcast, BroadcastRule
from .tasks import drain_broadcast_outbox, publish_broadcast
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
                   LEGACY_FORCE_AUTH_COMPAT=False)
@align_store_pks_case
class BroadcastReviewStoreTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def client_for(user, host):
        account = get_or_create_account_for_legacy_user(user)
        return account, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def completed_orders(self, store, host, nickname, provider_name, count):
        with store_context(store):
            customer = make_user(nickname=nickname)
            account, client = self.client_for(customer, host)
            provider = make_provider()
            provider_account = get_or_create_account_for_legacy_user(provider)
            orders = [make_completed_order(customer, provider, customer_account=account,
                        provider_account=provider_account, provider_name_snapshot=provider_name) for _ in range(count)]
            rule = BroadcastRule.objects.create(kind='REVIEW', template='{nickname} 好评 {provider}', mask_nickname=True)
        return client, orders, rule

    def evaluate(self, store, client, order):
        response = client.post('/api/orders/evaluate/', {
            'order_id': order.pk, 'score': 4, 'skill_score': 4, 'attitude_score': 4, 'communication_score': 4,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        with store_context(store):
            evaluation = Evaluation.objects.get(order=order)
            return f'evaluation:{evaluation.pk}'

    def test_disabling_review_rule_stops_new_events_and_keeps_accepted_delivery(self):
        first, second = resolve_store(), xinan_store()
        first_boss, (accepted_order, later_order), first_rule = self.completed_orders(
            first, 'sl.esports.club', '松鼠顾客', '松鼠陪玩', 2)
        second_boss, (second_order,), second_rule = self.completed_orders(
            second, 'xa.esports.club', '山雀顾客', '山雀陪玩', 1)
        self.assertEqual(first_rule.pk, second_rule.pk)

        accepted = self.evaluate(first, first_boss, accepted_order)
        with store_context(first):
            row = Broadcast.objects.get(event_key=accepted, kind='REVIEW')
            self.assertEqual(row.content, '松** 好评 SL-松鼠陪玩')
            self.assertIsNone(row.published_at)
            self.assertIsNone(row.notified_at)
            user = make_user(role='ADMIN')
            account, admin = self.client_for(user, 'admin.esports.club')
            role, _ = AdminRole.objects.get_or_create(code='super_admin', defaults={'name': '门店超级管理员',
                                            'permissions': ['engagement:view', 'engagement:edit']})
            AdminMembership.objects.create(user=user, account=account).roles.add(role)

        path = f'/api/admin/broadcast-rules/{first_rule.pk}/'
        response = admin.patch(path, {'enabled': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response['X-Store-Slug'], first.slug)
        self.assertFalse(response.data['data']['enabled'])
        suppressed = self.evaluate(first, first_boss, later_order)
        other_event = self.evaluate(second, second_boss, second_order)

        with store_context(first), patch('engagement.tasks.enqueue_broadcast') as enqueue:
            first_rule.refresh_from_db()
            self.assertFalse(first_rule.enabled)
            self.assertFalse(Broadcast.objects.filter(event_key=suppressed).exists())
            self.assertEqual(drain_broadcast_outbox.run(), 1)
            enqueue.assert_called_once_with(row.pk)
            with patch('channels.layers.get_channel_layer') as layer:
                notify = AsyncMock()
                layer.return_value.group_send = notify
                self.assertTrue(publish_broadcast.run(row.pk))
                self.assertFalse(publish_broadcast.run(row.pk))
                notify.assert_awaited_once_with('club_bosses', {'type': 'club_feed_update', 'data': {'id': row.pk}})
            row.refresh_from_db()
            self.assertIsNotNone(row.notified_at)
            self.assertEqual(drain_broadcast_outbox.run(), 0)
        feed = first_boss.get('/api/club/feed/', {'page': 1, 'kind': 'REVIEW'})
        self.assertEqual(feed.status_code, 200, feed.data)
        self.assertEqual([item['content'] for item in feed.data['data']['items']], [row.content])
        with store_context(second):
            second_rule.refresh_from_db()
            self.assertTrue(second_rule.enabled)
            other_row = Broadcast.objects.get(event_key=other_event, kind='REVIEW')
            self.assertEqual((row.pk, accepted), (other_row.pk, other_event))
            self.assertEqual(other_row.content, '山** 好评 山雀陪玩')
            self.assertIsNone(other_row.published_at)
            self.assertIsNone(other_row.notified_at)
