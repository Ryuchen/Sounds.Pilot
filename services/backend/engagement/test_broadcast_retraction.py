from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store

from .models import Broadcast
from .tasks import drain_broadcast_outbox, publish_broadcast


@override_settings(
    ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
    LEGACY_FORCE_AUTH_COMPAT=False,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True,
    CHANNEL_LAYERS={'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}},
    STORE_CHANNEL_LAYER={'BACKEND': 'channels.layers.InMemoryChannelLayer'},
)
class BroadcastRetractionTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True
    refresh = {'type': 'club_feed_update', 'data': {}}

    def setUp(self):
        self.first, self.second = resolve_store(), xinan_store()
        self.now = timezone.now()
        self.enterContext(patch('django.utils.timezone.now', side_effect=lambda: self.now))
        from django.db.models import Max
        max_pks = []
        for alias in self.databases:
            if alias in ('default', 'store_b'):
                max_pks.append(Broadcast.objects.using(alias).aggregate(m=Max('pk'))['m'] or 0)
        self._feed_pk_base = max(max_pks) + 100

    def seed_feed(self, store, count, *, expires_in=timedelta(hours=1)):
        with store_context(store):
            account = ClubAccount.objects.create_account(username='retraction-boss', account_type='BOSS')
            token = issue_account_tokens(account)[0]
            keys = [f'retraction-review:{i}' for i in range(count)]
            Broadcast.objects.bulk_create([
                Broadcast(pk=self._feed_pk_base + i, kind='REVIEW', event_key=key, content=f'{store.slug} 合成喜报 {i}',
                          starts_at=self.now - timedelta(minutes=10), published_at=self.now - timedelta(minutes=5),
                          expires_at=self.now + expires_in, notified_at=self.now if i else None)
                for i, key in enumerate(keys)
            ])
            records = list(Broadcast.objects.filter(event_key__in=keys).order_by('pk'))
        return token, records[0]

    def staff(self, permissions):
        with store_context(self.first):
            user = make_console_user(permissions)
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
        return self.client_for(token, 'admin.esports.club')

    @staticmethod
    def client_for(token, host):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    @asynccontextmanager
    async def socket(self, token, store, host):
        from config.asgi import application
        client = WebsocketCommunicator(application, f'/ws/orders/?store={store.slug}&token={token}',
                                       headers=[(b'host', host.encode('ascii'))])
        self.assertTrue((await client.connect())[0])
        try:
            yield client
        finally:
            await client.disconnect()

    @database_sync_to_async
    def read_feed(self, client, **params):
        response = client.get('/api/club/feed/', {'page': 1, 'kind': 'REVIEW', **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    @staticmethod
    @database_sync_to_async
    def submit(task, store, *args):
        return task.apply(args=args, headers={'store_slug': store.slug}, throw=True).get()

    @staticmethod
    async def deliver_queued_refresh(store, record_id):
        with store_context(store):
            await get_channel_layer().group_send('club_bosses', {
                'type': 'club_feed_update', 'data': {'id': record_id},
            })

    def test_staff_hides_published_feed_entry_for_open_and_reconnected_boss(self):
        left_token, left = self.seed_feed(self.first, 32)
        right_token, right = self.seed_feed(self.second, 32)
        self.assertEqual((left.pk, left.event_key), (right.pk, right.event_key))
        left_boss = self.client_for(left_token, 'sl.esports.club')
        right_boss = self.client_for(right_token, 'xa.esports.club')
        editor = self.staff(['engagement:view', 'engagement:edit'])
        reader = self.staff(['engagement:view'])
        url = f'/api/admin/broadcasts/{left.pk}/'

        @database_sync_to_async
        def hide(client, expected_status):
            response = client.patch(url, {'is_visible': False}, format='json')
            self.assertEqual(response.status_code, expected_status, response.data)
            if expected_status == 200:
                self.assertEqual(response['X-Store-Slug'], self.first.slug)
                self.assertFalse(response.data['data']['is_visible'])

        async def verify():
            async with self.socket(right_token, self.second, 'xa.esports.club') as neighbour:
                async with self.socket(left_token, self.first, 'sl.esports.club') as original:
                    self.assertTrue(await self.submit(publish_broadcast, self.first, left.pk))
                    self.assertEqual(await original.receive_json_from(), self.refresh)
                    left_first = await self.read_feed(left_boss)
                    right_first = await self.read_feed(right_boss)
                    left_second = await self.read_feed(left_boss, before=left_first['next'])
                    right_second = await self.read_feed(right_boss, before=right_first['next'])
                    self.assertEqual(await self.read_feed(left_boss, page=2), left_second)
                    self.assertIn(left.content, [item['content'] for item in left_second['items']])

                    await hide(reader, 403)
                    self.assertTrue(await original.receive_nothing(timeout=0.1))
                    await hide(editor, 200)
                    expected = {**left_second, 'items': [item for item in left_second['items'] if item['id'] != left.pk]}
                    self.assertEqual(await self.read_feed(left_boss, before=left_first['next']), expected)
                    self.assertEqual(await self.read_feed(left_boss, page=2), expected)
                    self.assertEqual(await self.read_feed(left_boss), left_first)
                    self.assertFalse(await original.receive_nothing(timeout=0.3),
                                     'The authorized hide committed without refreshing the open boss connection')
                    self.assertEqual(await original.receive_json_from(), self.refresh)

                    await hide(editor, 200)
                    self.assertFalse(await self.submit(publish_broadcast, self.first, left.pk))
                    self.assertEqual(await self.submit(drain_broadcast_outbox, self.first), 0)
                    await self.deliver_queued_refresh(self.first, left.pk)
                    self.assertTrue(await original.receive_nothing(timeout=0.2))

                async with self.socket(left_token, self.first, 'sl.esports.club') as reconnected:
                    await self.deliver_queued_refresh(self.first, left.pk)
                    self.assertTrue(await reconnected.receive_nothing(timeout=0.2))
                    self.assertEqual(await self.read_feed(left_boss, before=left_first['next']), expected)
                    self.assertEqual(await self.read_feed(left_boss, page=2), expected)
                self.assertTrue(await neighbour.receive_nothing(timeout=0.2))
                self.assertEqual(await self.read_feed(right_boss), right_first)
                self.assertEqual(await self.read_feed(right_boss, before=right_first['next']), right_second)

        async_to_sync(verify)()
        with store_context(self.first):
            saved = Broadcast.objects.get(pk=left.pk)
            self.assertEqual(Broadcast.objects.count(), 32)
            self.assertEqual((saved.content, saved.published_at, saved.notified_at),
                             (left.content, left.published_at, self.now))
        with store_context(self.second):
            untouched = Broadcast.objects.get(pk=right.pk)
            self.assertEqual((untouched.is_visible, untouched.published_at, untouched.notified_at),
                             (right.is_visible, right.published_at, right.notified_at))

    def test_expired_published_record_drops_delayed_refresh_in_its_own_store(self):
        left_token, left = self.seed_feed(self.first, 1, expires_in=timedelta(seconds=30))
        right_token, right = self.seed_feed(self.second, 1)
        self.assertEqual(left.pk, right.pk)
        left_boss = self.client_for(left_token, 'sl.esports.club')
        right_boss = self.client_for(right_token, 'xa.esports.club')

        async def verify():
            async with (self.socket(left_token, self.first, 'sl.esports.club') as original,
                        self.socket(right_token, self.second, 'xa.esports.club') as neighbour):
                before = await self.read_feed(left_boss)
                self.assertEqual([item['id'] for item in before['items']], [left.pk])
                self.now += timedelta(minutes=1)
                self.assertTrue(await self.submit(publish_broadcast, self.first, left.pk))
                self.assertFalse(await self.submit(publish_broadcast, self.first, left.pk))
                self.assertTrue(await original.receive_nothing(timeout=0.1))
                await self.deliver_queued_refresh(self.first, left.pk)
                self.assertTrue(await original.receive_nothing(timeout=0.2),
                                'A delayed publication refreshed the socket after expiry')
                self.assertEqual((await self.read_feed(left_boss))['items'], [])
                self.assertTrue(await self.submit(publish_broadcast, self.second, right.pk))
                self.assertEqual(await neighbour.receive_json_from(), self.refresh)
                self.assertEqual([item['id'] for item in (await self.read_feed(right_boss))['items']], [right.pk])

        async_to_sync(verify)()

    @override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False)
    def test_staff_hides_pending_review_before_first_publication(self):
        token, pending = self.seed_feed(self.first, 1)
        with store_context(self.first):
            Broadcast.objects.filter(pk=pending.pk).update(published_at=None)
        boss = self.client_for(token, 'sl.esports.club')
        editor = self.staff(['engagement:view', 'engagement:edit'])
        url = f'/api/admin/broadcasts/{pending.pk}/'
        headers = {'store_slug': self.first.slug}

        with patch.object(get_channel_layer(), 'group_send') as send:
            response = editor.patch(url, {'is_visible': False}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(drain_broadcast_outbox.apply(headers=headers, throw=True).get(), 0)
            self.assertFalse(publish_broadcast.apply(args=[pending.pk], headers=headers, throw=True).get())
            self.assertFalse(publish_broadcast.apply(args=[pending.pk], headers=headers, throw=True).get())
            self.assertEqual(drain_broadcast_outbox.apply(headers=headers, throw=True).get(), 0)
            send.assert_not_awaited()

        record = editor.get(url).data['data']
        self.assertFalse(record['is_visible'])
        self.assertIsNone(record['published_at'])
        self.assertEqual(boss.get('/api/club/feed/', {'page': 1}).data['data']['items'], [])
        with store_context(self.first):
            saved = Broadcast.objects.get(pk=pending.pk)
            self.assertEqual((saved.event_key, saved.content, saved.expires_at),
                             (pending.event_key, pending.content, pending.expires_at))
            self.assertIsNone(saved.notified_at)

        with patch('engagement.tasks.enqueue_broadcast') as enqueue:
            restored = editor.patch(url, {'is_visible': True}, format='json')
            self.assertEqual(restored.status_code, 200, restored.data)
            self.assertIsNone(restored.data['data']['published_at'])
            repeated = editor.patch(url, {'is_visible': True}, format='json')
            self.assertEqual(repeated.status_code, 200, repeated.data)
            enqueue.assert_called_once_with(pending.pk)
        self.assertTrue(publish_broadcast.apply(args=[pending.pk], headers=headers, throw=True).get())
        self.assertFalse(publish_broadcast.apply(args=[pending.pk], headers=headers, throw=True).get())
        items = boss.get('/api/club/feed/', {'page': 1}).data['data']['items']
        self.assertEqual([(item['id'], item['content']) for item in items], [(pending.pk, pending.content)])
