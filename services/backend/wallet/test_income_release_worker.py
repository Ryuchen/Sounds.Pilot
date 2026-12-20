import os
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from celery.beat import ScheduleEntry, Scheduler
from celery.contrib.testing.app import TestApp, setup_default_app
from celery.contrib.testing.worker import start_worker
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from orders.tests.factories import make_provider, make_wallet
from stores.context import current_store, store_context
from stores.db import transaction
from wallet.income import hold_provider_income
from wallet.models import SettlementClockEvidence, Transaction
from wallet.tasks import release_due_provider_income


@skipUnless(connection.vendor == 'sqlite', 'Requires the isolated SQLite settlement test clock')
class ProviderIncomeReleaseWorkerTest(TransactionTestCase):
    def test_beat_scan_releases_mature_hold_once(self):
        store_slug = current_store().slug
        provider = make_provider(deposit_mode='CASH')
        wallet = make_wallet(provider, balance=540)
        frozen_at = timezone.now()
        with patch('django.utils.timezone.now', return_value=frozen_at), transaction.atomic():
            income = Transaction.objects.create(
                wallet=wallet, tx_type=Transaction.TxType.INCOME, amount=350,
                balance_before=190, balance_after=540, remark='隔离收益',
            )
            hold = hold_provider_income(
                income, profile=provider.escort_profile, hold_hours=72, deposit_percent=0,
            )
        deadline = hold.release_at
        self.assertEqual(deadline, frozen_at + timedelta(hours=72))
        releases = wallet.transactions.filter(tx_type=Transaction.TxType.EARNINGS_RELEASE)
        receipts = SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk)
        freeze_receipt = receipts.get(operation='FREEZE')
        self.assertEqual((freeze_receipt.observed_at, freeze_receipt.deadline_at), (frozen_at, deadline))

        beat_name = 'release-provider-income'
        spec = settings.CELERY_BEAT_SCHEDULE[beat_name]
        self.assertEqual(spec['task'], release_due_provider_income.name)
        queue = f'pilot-income-release-{uuid4().hex}'
        app = TestApp(
            name=queue, task_cls='stores.tasks:StoreTask', include=['wallet.tasks'],
            config={'task_default_queue': queue, 'worker_enable_remote_control': False},
        )
        scans = []

        def scan(instant):
            task_id = str(uuid4())
            options = {**spec.get('options', {}), 'task_id': task_id}
            entry = ScheduleEntry(
                **{**spec, 'options': options},
                name=beat_name, last_run_at=app.now() - timedelta(seconds=spec['schedule'] + 1), app=app,
            )
            with store_context(None), patch('django.utils.timezone.now', return_value=instant):
                Scheduler(app=app, schedule={beat_name: entry}, lazy=True).tick()
                fanout = app.AsyncResult(task_id).get(timeout=10, disable_sync_subtasks=False)
                self.assertEqual((fanout['enqueue_unknown'], fanout['directory_fallback']), ([], False))
                job, = fanout['stores']
                self.assertEqual(job['store'], store_slug)
                released = app.AsyncResult(job['task_id']).get(timeout=10, disable_sync_subtasks=False)
            scans.append((instant.isoformat(), task_id, job['task_id'], released))
            return released

        with setup_default_app(app):
            self.assertNotIn('TEST_BROKER', os.environ)
            self.assertEqual((app.conf.broker_read_url, app.conf.broker_write_url, app.conf.result_backend),
                             ('memory://', 'memory://', 'cache+memory://'))
            self.assertFalse(app.conf.task_always_eager)
            with start_worker(app, pool='solo', queues=[queue], perform_ping_check=False):
                self.assertEqual(scan(deadline - timedelta(microseconds=1)), 0)
                wallet.refresh_from_db()
                hold.refresh_from_db()
                self.assertEqual((wallet.balance, wallet.frozen_amount), (190, 350))
                self.assertEqual((hold.released_at, hold.release_transaction_id), (None, None))
                self.assertFalse(releases.exists())
                self.assertFalse(receipts.filter(operation='RELEASE').exists())

                self.assertEqual(scan(deadline), 1)
                wallet.refresh_from_db()
                hold.refresh_from_db()
                release = releases.get()
                receipt = receipts.get(operation='RELEASE')
                self.assertEqual((wallet.balance, wallet.frozen_amount), (540, 0))
                self.assertEqual((hold.released_at, hold.release_transaction_id), (deadline, release.pk))
                self.assertEqual((release.amount, release.balance_before, release.balance_after), (350, 190, 540))
                self.assertEqual((receipt.observed_at, receipt.deadline_at), (deadline, deadline))
                ledger_ids = list(wallet.transactions.order_by('pk').values_list('pk', flat=True))

                self.assertEqual(scan(deadline + timedelta(seconds=spec['schedule'])), 0)
                wallet.refresh_from_db()
                hold.refresh_from_db()
                self.assertEqual((wallet.balance, wallet.frozen_amount), (540, 0))
                self.assertEqual((hold.released_at, hold.release_transaction_id), (deadline, release.pk))
                self.assertEqual(releases.get().pk, release.pk)
                self.assertEqual(receipts.get(operation='RELEASE').pk, receipt.pk)
                self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', flat=True)), ledger_ids)
        print(f'{beat_name} store={store_slug} wallet={wallet.pk} hold={hold.pk} '
              f'freeze_tx={hold.freeze_transaction_id} release_tx={release.pk} '
              f'receipts={freeze_receipt.pk}/{receipt.pk} units_per_coin={release.coin_units_per_coin} '
              f'released={release.amount} balance={release.balance_before}/{wallet.balance} frozen={wallet.frozen_amount} '
              f'scans={scans}', flush=True)
