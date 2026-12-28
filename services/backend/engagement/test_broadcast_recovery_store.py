import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone

from engagement.models import Broadcast
from engagement.tasks import drain_broadcast_outbox, publish_broadcast
from stores.channels import StoreChannelLayer
from stores.context import current_store, resolve_store, store_context
from stores.tests_hosts import xinan_store
from common.test_pk_alignment import align_store_pks_case


@align_store_pks_case
class BroadcastRecoveryStoreTests(TestCase):
    databases = {'default', 'store_b'}

    def test_worker_recovers_failed_local_delivery_without_waking_other_store(self):
        first, second = resolve_store(), xinan_store()
        layer = StoreChannelLayer(backend='channels.layers.InMemoryChannelLayer')
        now = timezone.now()

        def seed(store, content, channel):
            with store_context(store):
                row = Broadcast.objects.create(
                    event_key='same-review-event', kind='REVIEW', content=content,
                    starts_at=now, expires_at=now + timedelta(days=1),
                )
                async_to_sync(layer.group_add)('club_bosses', channel)
                return row.pk

        first_id = seed(first, '声浪恢复测试', 'shenglang.test')
        second_id = seed(second, '兴安恢复测试', 'xinan.test')
        self.assertEqual(first_id, second_id)

        with store_context(first), patch('channels.layers.get_channel_layer', return_value=layer):
            with patch.object(layer, 'group_send', new=AsyncMock(side_effect=ConnectionError('internal layer offline'))):
                with self.assertRaises(ConnectionError):
                    publish_broadcast.run(first_id)
            failed = Broadcast.objects.get(pk=first_id)
            self.assertIsNotNone(failed.published_at)
            self.assertIsNone(failed.notified_at)

        queued = []
        with patch('engagement.tasks.enqueue_broadcast', side_effect=lambda pk: queued.append((current_store().slug, pk))):
            self.assertEqual(drain_broadcast_outbox.apply(headers={'store_slug': first.slug}, throw=True).get(), 1)
        self.assertEqual(queued, [(first.slug, first_id)])
        with patch('channels.layers.get_channel_layer', return_value=layer):
            header = {'store_slug': first.slug}
            self.assertTrue(publish_broadcast.apply(args=[first_id], headers=header, throw=True).get())
            self.assertFalse(publish_broadcast.apply(args=[first_id], headers=header, throw=True).get())

        async def message(channel):
            return await asyncio.wait_for(layer.receive(channel), timeout=0.1)

        self.assertEqual(async_to_sync(message)('shenglang.test'),
                         {'type': 'club_feed_update', 'data': {'id': first_id}})
        for channel in ('shenglang.test', 'xinan.test'):
            with self.assertRaises(TimeoutError):
                async_to_sync(message)(channel)
        with store_context(first):
            self.assertIsNotNone(Broadcast.objects.get(pk=first_id).notified_at)
        with store_context(second):
            untouched = Broadcast.objects.get(pk=second_id)
            self.assertIsNone(untouched.published_at)
            self.assertIsNone(untouched.notified_at)
