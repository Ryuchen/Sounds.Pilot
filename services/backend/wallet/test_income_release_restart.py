import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from celery.contrib.testing.app import TestApp, setup_default_app
from celery.contrib.testing.worker import start_worker
from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.models import ClubAccount
from stores.context import resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from wallet.income import hold_provider_income
from wallet.models import IncomeHold, SettlementClockEvidence, Transaction, Wallet
from wallet.tasks import release_due_provider_income


WORKER_BOOTSTRAP = '''
import json
import sys
import django
from django.conf import settings

files, task_id, instant = sys.argv[1:]
settings.DATABASES = {alias: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': path}
                      for alias, path in json.loads(files).items()}
settings.STORE_DATABASE_ALIASES = ('store_a', 'store_b')
settings.ISOLATED_CONTROL_PLANE = True
django.setup()

from wallet.test_income_release_restart import run_release
print(json.dumps(run_release(task_id, instant), default=str), flush=True)
'''


def book_state(slug):
    with store_context(resolve_store(slug)):
        hold = IncomeHold.objects.select_related('wallet').get()
        wallet = hold.wallet
        return {
            'wallet': [wallet.pk, wallet.balance, wallet.frozen_amount, wallet.coin_units_per_coin],
            'hold': [hold.pk, hold.amount, hold.release_at, hold.released_at, hold.release_transaction_id],
            'ledger': list(wallet.transactions.order_by('pk').values_list(
                'pk', 'tx_type', 'amount', 'coin_units_per_coin', 'balance_before', 'balance_after',
            )),
            'receipts': list(SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk)
                             .order_by('pk').values('id', 'operation', 'observed_at', 'deadline_at', 'clock_evidence')),
        }


def run_release(task_id, instant):
    queue = f'pilot-income-restart-{os.getpid()}'
    app = TestApp(
        name=queue, task_cls='stores.tasks:StoreTask', include=['wallet.tasks'],
        broker='memory://', backend='cache+memory://',
        config={'task_default_queue': queue, 'task_always_eager': False, 'worker_enable_remote_control': False},
    )
    with setup_default_app(app), patch('django.utils.timezone.now', return_value=datetime.fromisoformat(instant)):
        with start_worker(app, pool='solo', queues=[queue], perform_ping_check=False):
            task = app.tasks[release_due_provider_income.name]
            result = task.apply_async(task_id=task_id, headers={'store_slug': 'shenglang'})
            released = result.get(timeout=10, disable_sync_subtasks=False)
    return {'pid': os.getpid(), 'task_id': result.id, 'released': released,
            'stores': {slug: book_state(slug) for slug in ('shenglang', 'xinan')}}


@skipUnless(settings.SETTINGS_MODULE == 'config.test_settings', 'Requires isolated SQLite test databases')
@override_settings(ISOLATED_CONTROL_PLANE=True, STORE_DATABASE_ALIASES=('store_a', 'store_b'))
class IncomeReleaseRestartTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}
    reset_sequences = True

    def run_worker(self, files, task_id, when):
        env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR') if key in os.environ}
        env.update(DJANGO_SETTINGS_MODULE='config.test_settings', PYTHONDONTWRITEBYTECODE='1')
        process = subprocess.run(
            [sys.executable, '-c', WORKER_BOOTSTRAP, json.dumps(files), task_id, when.isoformat()],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return json.loads(process.stdout.splitlines()[-1])

    def test_worker_restart_replays_original_store_release_once(self):
        deadline = timezone.now()
        frozen_at = deadline - timedelta(hours=72)
        for slug, alias, amount, available in (
            ('shenglang', 'store_a', 127, 25), ('xinan', 'store_b', 89, 0),
        ):
            store, _ = Store.objects.using('default').update_or_create(
                slug=slug, defaults={'name': slug, 'status': Store.Status.ACTIVE, 'database_alias': alias},
            )
            with store_context(store), patch('django.utils.timezone.now', return_value=frozen_at), transaction.atomic():
                account = ClubAccount.objects.create_account(
                    username='restart-test-provider', password='synthetic', account_type='PROVIDER',
                )
                wallet = Wallet.objects.create(pk=62001, account=account, balance=available + amount)
                income = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME,
                    amount=amount, balance_before=available, balance_after=wallet.balance)
                hold_provider_income(income, profile=None, hold_hours=72, deposit_percent=0)
                if alias == 'store_a':
                    # Preserve the old hold and ledger; seed the wallet after a unit change.
                    Wallet.objects.filter(pk=wallet.pk).update(
                        coin_units_per_coin=100, balance=available * 10, frozen_amount=amount * 10,
                    )

        before = json.loads(json.dumps({slug: book_state(slug) for slug in ('shenglang', 'xinan')}, default=str))
        with TemporaryDirectory(prefix='pilot-income-release-restart-') as directory:
            files = {}
            for alias in sorted(self.databases):
                path = Path(directory) / f'{alias}.sqlite3'
                with closing(sqlite3.connect(path)) as destination:
                    connections[alias].connection.backup(destination)
                files[alias] = str(path)
            task_id = str(uuid4())
            first = self.run_worker(files, task_id, deadline + timedelta(seconds=1))
            second = self.run_worker(files, task_id, deadline + timedelta(seconds=2))

        self.assertNotEqual(first['pid'], second['pid'])
        self.assertEqual((first['task_id'], second['task_id']), (task_id, task_id))
        self.assertEqual((first['released'], second['released']), (1, 0))
        self.assertEqual(second['stores'], first['stores'])
        left, right = (first['stores'][slug] for slug in ('shenglang', 'xinan'))
        self.assertEqual(right, before['xinan'])
        self.assertEqual(left['ledger'][:-1], before['shenglang']['ledger'])
        self.assertEqual(left['receipts'][:-1], before['shenglang']['receipts'])
        self.assertEqual(left['hold'][0], right['hold'][0])
        self.assertEqual(left['wallet'], [62001, 1520, 0, 100])
        self.assertEqual(right['wallet'], [62001, 0, 89, 10])
        self.assertEqual([row[1:] for row in left['ledger']], [
            ['INCOME', 127, 10, 25, 152],
            ['EARNINGS_FREEZE', -127, 10, 152, 25],
            ['EARNINGS_RELEASE', 1270, 100, 250, 1520],
        ])
        self.assertEqual(left['hold'][1:],
                         [127, str(deadline), str(deadline + timedelta(seconds=1)), left['ledger'][-1][0]])
        self.assertEqual(right['hold'][1:], [89, str(deadline), None, None])
        self.assertEqual([row['operation'] for row in left['receipts']], ['FREEZE', 'RELEASE'])
        self.assertEqual([row['operation'] for row in right['receipts']], ['FREEZE'])
        receipt = left['receipts'][-1]
        self.assertEqual((receipt['observed_at'], receipt['deadline_at']), (left['hold'][3], left['hold'][2]))
        self.assertEqual(receipt['clock_evidence']['process_id'], first['pid'])
        print(f'income restart task={task_id} pids={first["pid"]}/{second["pid"]} '
              f'releases={first["released"]}/{second["released"]} '
              f'shenglang wallet={left["wallet"]} hold={left["hold"]} '
              f'release_tx={left["ledger"][-1]} receipt={receipt["id"]} '
              f'xinan wallet={right["wallet"]} hold={right["hold"]}', flush=True)
