"""Exercise the group campaign entry point through a private Redis and a real Celery consumer."""

import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

import redis
from celery import Celery, _state, current_app
from celery.beat import ScheduleEntry, Scheduler
from celery.signals import before_task_publish
from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from kombu import Exchange, Queue
from rest_framework.test import APIClient

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.retirement import preview_retirement, retire
from site_messages.models import Message
from stores.context import current_store, resolve_store, store_context
from stores.db import transaction
from stores.models import Store

from .group_models import StoreUserGroup
from .store_user_groups import add_group_member, remove_group_member, stage_activity_campaign
from .tasks import drain_group_campaign
from .test_group_campaign_delivery import make_activity
from .test_store_user_groups import PERMISSION, make_member, make_staff


@contextmanager
def private_redis():
    executable = shutil.which('redis-server')
    if not executable:
        raise RuntimeError('The worker test requires a local redis-server executable')
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        port = reservation.getsockname()[1]
    with TemporaryDirectory(prefix='pilot-group-worker-') as directory:
        process = subprocess.Popen([executable, '--bind', '127.0.0.1', '--port', str(port),
            '--save', '', '--appendonly', 'no', '--dir', directory, '--daemonize', 'no'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        try:
            with redis.Redis(host='127.0.0.1', port=port, socket_timeout=1, socket_connect_timeout=1) as client:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        server = client.info('server')
                    except redis.ConnectionError:
                        time.sleep(.05)
                        continue
                    if (server['process_id'], server['tcp_port']) != (process.pid, port):
                        raise RuntimeError('Redis does not match the test-owned instance')
                    yield port, client
                    return
                raise RuntimeError(f'Test Redis did not start on loopback port {port}')
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@skipUnless(settings.SETTINGS_MODULE == 'config.test_settings' and os.environ.get('PILOT_GROUP_CAMPAIGN_WORKER_TEST') == '1',
            'requires explicitly opted-in SQLite and a private loopback Redis')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}},
                   STORE_CHANNEL_LAYER={'BACKEND': 'channels.layers.InMemoryChannelLayer'})
class GroupCampaignWorkerTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True

    def setUp(self):
        for alias in self.databases:
            self.assertEqual(connections[alias].vendor, 'sqlite')
            self.assertTrue(connections[alias].creation.is_in_memory_db(connections[alias].settings_dict['NAME']))
        self.assertFalse(os.environ.get('TEST_BROKER'))
        self.port, self.redis = self.enterContext(private_redis())
        self.queue = 'pilot_group_campaign_worker_' + uuid4().hex
        self.prefix = self.queue + ':'
        broker_url = f'redis://127.0.0.1:{self.port}/0'
        backend_url = f'redis://127.0.0.1:{self.port}/1'
        self.addCleanup(current_app._get_current_object().set_current)
        self.addCleanup(_state.set_default_app, _state.default_app)
        self.app = Celery(self.queue, task_cls='stores.tasks:StoreTask', set_as_current=False)
        self.addCleanup(self.app.close)
        self.app.conf.update(broker_url=broker_url, result_backend=backend_url,
            task_default_queue=self.queue, task_default_exchange=self.queue, task_default_routing_key=self.queue,
            task_queues=(Queue(self.queue, Exchange(self.queue), routing_key=self.queue),),
            broker_transport_options={'global_keyprefix': self.prefix},
            result_backend_transport_options={'global_keyprefix': self.prefix},
            task_always_eager=False, task_ignore_result=False, worker_enable_remote_control=False,
            worker_hijack_root_logger=False, broker_connection_retry_on_startup=False)
        self.assertEqual((self.app.conf.broker_url, self.app.conf.broker_read_url, self.app.conf.broker_write_url,
                          self.app.conf.result_backend), (broker_url, broker_url, broker_url, backend_url))
        self.app.set_current()
        self.published = []
        before_task_publish.connect(self.capture_publish, sender=drain_group_campaign.name, weak=False)
        self.addCleanup(before_task_publish.disconnect, self.capture_publish, sender=drain_group_campaign.name)

    def capture_publish(self, headers, body, **kwargs):
        self.published.append((headers['id'], headers.get('store_slug'), body[0][0]))

    def worker(self):
        from celery.contrib.testing.worker import start_worker

        return start_worker(self.app, pool='solo', queues=[self.queue], perform_ping_check=False,
                            loglevel='INFO', shutdown_timeout=15)

    def result(self, task_id):
        return self.app.AsyncResult(task_id).get(timeout=15, disable_sync_subtasks=False)

    def make_target(self, title):
        actor = make_staff(permissions=(PERMISSION, 'engagement:edit', 'user:retire'))
        group = StoreUserGroup.objects.create(pk=7103, name='合成群', campaigns_enabled=True)
        activity = make_activity('worker-activity', title, pk=7203)
        account = make_member()
        member = add_group_member(actor, group, account, 'join-worker').member
        return actor, group, activity, account, member

    def test_worker_rechecks_queued_changes_and_same_ids_in_separate_stores(self):
        first = resolve_store('shenglang')
        second = Store.objects.create(slug='xinan', name='兴安合成店', database_alias='store_b', status=Store.Status.ACTIVE)
        with store_context(first):
            actor, group, activity, retiring, original = self.make_target('声浪合成活动')
            removing = ClubAccount.objects.create_account(pk=7112, username='worker-removing', account_type='BOSS')
            retained = ClubAccount.objects.create_account(pk=7113, username='worker-retained', account_type='BOSS')
            removed = add_group_member(actor, group, removing, 'join-removing').member
            add_group_member(actor, group, retained, 'join-retained')
            with transaction.atomic():
                first_batch = stage_activity_campaign(actor, group, activity, 'worker-send')
                self.assertEqual(self.published, [])
            first_receipt = first_batch.recipients.order_by('pk').values_list('pk', flat=True).first()
        with store_context(second):
            second_actor, second_group, second_activity, second_account, _ = self.make_target('兴安合成活动')
            second_batch = stage_activity_campaign(second_actor, second_group, second_activity, 'worker-send')
            self.assertEqual(second_batch.pk, first_batch.pk)
            self.assertEqual(second_batch.recipients.get().pk, first_receipt)
            self.assertFalse(Message.objects.exists())
        with store_context(first):
            withdrawn = make_activity('worker-withdrawn', '待下架合成活动')
            withdrawn_batch = stage_activity_campaign(actor, group, withdrawn, 'worker-withdrawn')
            disabled = StoreUserGroup.objects.create(name='待停用合成群', campaigns_enabled=True)
            add_group_member(actor, disabled, retained, 'join-disabled')
            disabled_batch = stage_activity_campaign(actor, disabled, activity, 'worker-disabled')
            self.assertEqual(self.redis.llen(self.prefix + self.queue), 4)

            remove_group_member(actor, group, removed, 'leave-worker-group')
            self.assertNotEqual(add_group_member(actor, group, removing, 'rejoin-worker-group').member_id, removed.pk)
            preview = preview_retirement(retiring, actor)
            retired = retire(retiring, actor, '合成账号退出店铺', preview['confirmation_token'])
            rejoined = rejoin_if_retired(retired)
            self.assertGreater(rejoined.business_cycle, original.business_cycle)
            add_group_member(actor, group, rejoined, 'rejoin-after-retirement')
            editor = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
            response = editor.patch(f'/api/admin/club-content/{withdrawn.pk}/', {'is_active': False}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            StoreUserGroup.objects.filter(pk=disabled.pk).update(campaigns_enabled=False)
            self.assertFalse(Message.objects.exists())

        self.assertEqual([(store, batch) for _, store, batch in self.published],
                         [(first.slug, first_batch.pk), (second.slug, second_batch.pk),
                          (first.slug, withdrawn_batch.pk), (first.slug, disabled_batch.pk)])
        with store_context(None):
            with self.assertRaises(ValueError):
                drain_group_campaign.delay(first_batch.pk)
        with self.worker():
            self.assertEqual([self.result(task_id) for task_id, _, _ in self.published], [3, 1, 3, 1])

        with store_context(first):
            self.assertEqual(dict(first_batch.recipients.values_list('account_id', 'skipped_reason')),
                             {retiring.pk: 'MEMBERSHIP_CHANGED', removing.pk: 'MEMBERSHIP_CHANGED', retained.pk: ''})
            self.assertEqual(set(withdrawn_batch.recipients.values_list('skipped_reason', 'message_id')),
                             {('ACTIVITY_NOT_AVAILABLE', None)})
            self.assertEqual(disabled_batch.recipients.get().skipped_reason, 'GROUP_DISABLED')
            first_message = Message.objects.get()
            self.assertEqual((first_message.recipient_account_id, first_message.title), (retained.pk, activity.title))
            self.assertEqual(first_batch.recipients.get(account_id=retained.pk).message_id, first_message.pk)
        with store_context(second):
            second_message = Message.objects.get()
            self.assertEqual((second_message.recipient_account_id, second_message.title),
                             (second_account.pk, second_activity.title))
            self.assertEqual(second_batch.recipients.get().message_id, second_message.pk)
        print(f'Pilot group worker redis={self.port} published={self.published} '
              f'same_receipt={first_receipt} messages={first.slug}:{first_message.pk},{second.slug}:{second_message.pk}',
              flush=True)

    def test_failed_worker_write_retries_through_existing_beat_and_keeps_original_receipt(self):
        store = resolve_store('shenglang')
        with store_context(store):
            actor, group, activity, account, member = self.make_target('合成补发活动')

        writes = []

        def fail_after_insert(*args, **kwargs):
            writes.append((current_store().slug, Message.objects.get().recipient_account_id))
            raise DatabaseError('test failure after inserting the message')

        with self.worker():
            with (patch('site_messages.notifier.notify_messages_after_commit', side_effect=fail_after_insert),
                  self.assertLogs('chat.group_campaign_delivery', level='ERROR')):
                with store_context(store):
                    batch = stage_activity_campaign(actor, group, activity, 'worker-retry')
                first_task = self.published[0][0]
                self.assertEqual(self.result(first_task), 1)
            self.assertEqual(writes, [(store.slug, account.pk)])
            with store_context(store):
                receipt = batch.recipients.get()
                self.assertEqual((receipt.member_id, receipt.message_id, receipt.completed_at), (member.pk, None, None))
                self.assertTrue(receipt.last_error)
                self.assertGreater(receipt.next_attempt_at, timezone.now())
                self.assertFalse(Message.objects.exists())
                batch.recipients.filter(pk=receipt.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))

            entry_name = 'drain-chat-notifications'
            entry = ScheduleEntry(name=entry_name, app=self.app, **settings.CELERY_BEAT_SCHEDULE[entry_name])
            with store_context(None):
                beat_task = Scheduler(app=self.app, lazy=True).apply_async(entry, advance=False).id
            fanout = self.result(beat_task)
            self.assertEqual(fanout['enqueue_unknown'], [])
            self.assertEqual([item['store'] for item in fanout['stores']], [store.slug])
            retry_task = fanout['stores'][0]['task_id']
            self.assertEqual(self.result(retry_task), 1)

            with store_context(store):
                original_reply = stage_activity_campaign(actor, group, activity, 'worker-retry')
                self.assertEqual(original_reply.pk, batch.pk)
                self.assertEqual(len(self.published), 1)
                replay_task = drain_group_campaign.delay(batch.pk).id
            self.assertEqual(self.result(replay_task), 0)
            with store_context(store):
                message = Message.objects.get()
                self.assertEqual((message.recipient_account_id, message.recipient_business_cycle, message.type),
                                 (account.pk, account.business_cycle, Message.Type.PROMOTION))
                completed = batch.recipients.get()
                self.assertEqual((completed.pk, completed.message_id, completed.last_error), (receipt.pk, message.pk, ''))
                self.assertIsNotNone(completed.completed_at)
        print(f'Pilot group worker redis={self.port} store={store.slug} batch={batch.pk} receipt={receipt.pk} '
              f'message={message.pk} first={first_task} beat={beat_task} retry={retry_task} replay={replay_task}', flush=True)
