import asyncio
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.models import Broadcast, BroadcastRule, MemberProfile
from engagement.tasks import drain_broadcast_outbox, publish_birthdays, publish_broadcast
from stores.channels import StoreChannelLayer
from stores.context import current_store, resolve_store, store_context
from stores.tests_hosts import xinan_store
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'])
@align_store_pks_case
class BirthdayBroadcastStoreTests(TestCase):
    databases = {'default', 'store_b'}

    def seed_birthday(self, store, host, nickname, *, enabled):
        with store_context(store):
            account = ClubAccount.objects.create_account(
                username='birthday-broadcast-test', account_type='BOSS', nickname=nickname,
            )
            MemberProfile.objects.create(account=account, birthday=timezone.localdate().replace(year=2000),
                                         birthday_public=True)
            rule = BroadcastRule.objects.create(kind='BIRTHDAY', template=f'{store.name}祝 {{nickname}} 生日快乐',
                                                enabled=enabled, mask_nickname=True)
            client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            return rule, client

    def scan_birthdays(self, store):
        with self.captureOnCommitCallbacks(using=store.database_alias, execute=True):
            publish_birthdays.apply(headers={'store_slug': store.slug}, throw=True).get()

    def test_scheduled_birthday_recovers_missing_wakeup_only_in_its_store(self):
        first, second = resolve_store(), xinan_store()
        first_rule, first_boss = self.seed_birthday(first, 'sl.esports.club', '松鼠测试号', enabled=False)
        second_rule, second_boss = self.seed_birthday(second, 'xa.esports.club', '山雀测试号', enabled=True)
        self.assertEqual(first_rule.pk, second_rule.pk)

        queued = []

        def capture_enqueue(pk):
            queued.append((current_store().slug, pk))

        with patch('engagement.tasks.enqueue_broadcast', side_effect=capture_enqueue):
            self.scan_birthdays(first)
            self.assertEqual(queued, [])
            with store_context(first):
                self.assertFalse(Broadcast.objects.exists())
                first_rule.enabled = True
                first_rule.save(update_fields=['enabled'])
            self.scan_birthdays(first)
            self.scan_birthdays(first)
            self.scan_birthdays(second)

        layer = StoreChannelLayer(backend='channels.layers.InMemoryChannelLayer')
        with store_context(first):
            first_row = Broadcast.objects.get(kind='BIRTHDAY')
            self.assertEqual(first_row.content, f'{first.name}祝 松** 生日快乐')
            async_to_sync(layer.group_add)('club_bosses', 'birthday.first')
        with store_context(second):
            second_row = Broadcast.objects.get(kind='BIRTHDAY')
            self.assertEqual(second_row.content, f'{second.name}祝 山** 生日快乐')
            async_to_sync(layer.group_add)('club_bosses', 'birthday.second')
        self.assertEqual((first_row.pk, first_row.event_key), (second_row.pk, second_row.event_key))
        self.assertEqual(queued, [(first.slug, first_row.pk), (second.slug, second_row.pk)])

        with store_context(first), patch('channels.layers.get_channel_layer', return_value=None):
            with self.assertRaisesMessage(RuntimeError, '站内喜报通知服务暂不可用'):
                publish_broadcast.run(first_row.pk)
            first_row.refresh_from_db()
            self.assertIsNotNone(first_row.published_at)
            self.assertIsNone(first_row.notified_at)
        published_at = first_row.published_at
        feed = '/api/club/feed/?page=1&kind=BIRTHDAY'
        visible = first_boss.get(feed).data['data']['items']
        self.assertEqual(len(visible), 1)
        self.assertEqual(set(visible[0]), {'id', 'kind', 'content', 'created_at'})
        self.assertEqual(visible[0]['content'], first_row.content)
        self.assertEqual(second_boss.get(feed).data['data']['items'], [])

        headers = {'store_slug': first.slug}
        queued.clear()
        with patch('engagement.tasks.enqueue_broadcast', side_effect=capture_enqueue):
            self.assertEqual(drain_broadcast_outbox.apply(headers=headers, throw=True).get(), 1)
            self.assertEqual(queued, [(first.slug, first_row.pk)])
            with patch('channels.layers.get_channel_layer', return_value=layer):
                self.assertTrue(publish_broadcast.apply(args=[first_row.pk], headers=headers, throw=True).get())
                self.assertFalse(publish_broadcast.apply(args=[first_row.pk], headers=headers, throw=True).get())
            self.assertEqual(drain_broadcast_outbox.apply(headers=headers, throw=True).get(), 0)

        async def message(channel):
            return await asyncio.wait_for(layer.receive(channel), timeout=0.1)

        self.assertEqual(async_to_sync(message)('birthday.first'),
                         {'type': 'club_feed_update', 'data': {'id': first_row.pk}})
        for channel in ('birthday.first', 'birthday.second'):
            with self.assertRaises(TimeoutError):
                async_to_sync(message)(channel)
        with store_context(first):
            first_row.refresh_from_db()
            self.assertEqual(first_row.published_at, published_at)
            self.assertIsNotNone(first_row.notified_at)
        with store_context(second):
            second_row.refresh_from_db()
            self.assertIsNone(second_row.published_at)
            self.assertIsNone(second_row.notified_at)
        self.assertEqual(first_boss.get(feed).data['data']['items'], visible)
