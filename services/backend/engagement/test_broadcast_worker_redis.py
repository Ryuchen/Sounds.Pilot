"""Run the birthday trigger and its recovery in separate Celery worker processes."""
import os
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.test import TransactionTestCase
from django.utils import timezone

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from config.asgi import application
from engagement.models import Broadcast, MemberProfile
from engagement.tasks import drain_broadcast_outbox, publish_birthdays, publish_broadcast
from stores.context import resolve_store, store_context
from stores.test_certificate_admission_mysql import _celery_process
from stores.tests_hosts import xinan_store


@skipUnless(settings.SETTINGS_MODULE == 'engagement.broadcast_worker_redis_test_settings',
            'Requires two disposable database files and a registered loopback Redis')
class BroadcastWorkerRedisTests(TransactionTestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def seed_birthday(store):
        with store_context(store):
            account = ClubAccount.objects.create_account(username='birthday-network-boss', account_type='BOSS',
                                                         nickname=f'{store.name}测试老板')
            MemberProfile.objects.create(account=account, birthday=timezone.localdate().replace(year=2000),
                                         birthday_public=True)
            return issue_account_tokens(account)[0]

    @staticmethod
    def submit(task, store, queue, *args):
        with store_context(store):
            return task.apply_async(args=args, queue=queue).get(timeout=15)

    @staticmethod
    def birthday(store):
        with store_context(store):
            return Broadcast.objects.get(kind='BIRTHDAY')

    def test_worker_recovers_birthday_wakeup_only_in_its_store(self):
        first, second = resolve_store(), xinan_store()
        tokens = [self.seed_birthday(store) for store in (first, second)]
        logs = Path(self.enterContext(TemporaryDirectory(prefix='pilot-birthday-worker-')))
        worker_args = ['worker', '-P', 'solo', '-l', 'INFO', '--without-mingle', '--without-gossip', '--without-heartbeat']
        failure_log = logs / 'failure.log'
        failure_env = {**os.environ, 'PILOT_BIRTHDAY_TEST_MISSING_CHANNEL_LAYER': '1'}
        with _celery_process(worker_args, env=failure_env, log=failure_log) as failing_worker:
            for store in (first, second):
                self.assertEqual(self.submit(publish_birthdays, store, 'birthday-failure'), 1)
            deadline = monotonic() + 10
            while failing_worker.poll() is None and monotonic() < deadline:
                if (all(self.birthday(store).published_at for store in (first, second))
                        and '站内喜报通知服务暂不可用' in failure_log.read_text(encoding='utf-8')):
                    break
                sleep(.1)
            else:
                self.fail('Birthday publication did not record the isolated notification failure')

        original, neighbour = (self.birthday(store) for store in (first, second))
        self.assertEqual((original.pk, original.event_key), (neighbour.pk, neighbour.event_key))
        for row in (original, neighbour):
            self.assertIsNotNone(row.published_at)
            self.assertIsNone(row.notified_at)
        print(f'failure worker={failing_worker.pid} event={original.event_key} '
              f'shenglang={original.pk} xinan={neighbour.pk} both awaiting notification', flush=True)

        # Leave automatic retries on the first queue, so this run proves that
        # the store-specific outbox scan itself can recover the pending row.
        recovered_env = {**os.environ, 'PILOT_BIRTHDAY_TEST_MISSING_CHANNEL_LAYER': '0'}
        with _celery_process(worker_args, env=recovered_env, log=logs / 'recovery.log') as recovery_worker:
            async def observe_recovery():
                async with AsyncExitStack() as sockets:
                    sockets.push_async_callback(get_channel_layer().backend.close_pools)
                    local, other = [WebsocketCommunicator(application, f'/ws/orders/?token={token}',
                                     headers=[(b'host', host)]) for token, host in
                                    zip(tokens, (b'sl.esports.club', b'xa.esports.club'))]
                    for socket in (local, other):
                        self.assertTrue((await socket.connect())[0])
                        sockets.push_async_callback(socket.disconnect)
                    submit = database_sync_to_async(self.submit)
                    queue = 'birthday-recovery'
                    self.assertEqual(await submit(drain_broadcast_outbox, first, queue), 1)
                    self.assertEqual(await local.receive_json_from(timeout=10), {'type': 'club_feed_update', 'data': {}})
                    self.assertFalse(await submit(publish_broadcast, first, queue, original.pk))
                    self.assertEqual(await submit(drain_broadcast_outbox, first, queue), 0)
                    self.assertTrue(await local.receive_nothing(timeout=.3))
                    self.assertTrue(await other.receive_nothing(timeout=.3))

            async_to_sync(observe_recovery)()

        recovered = self.birthday(first)
        other_store = self.birthday(second)
        self.assertEqual(recovered.published_at, original.published_at)
        self.assertIsNotNone(recovered.notified_at)
        self.assertEqual(other_store.published_at, neighbour.published_at)
        self.assertIsNone(other_store.notified_at)
        print(f'recovery worker={recovery_worker.pid} shenglang_wakeups=1 xinan_wakeups=0 '
              'scanned=1 repeat_scan=0', flush=True)
