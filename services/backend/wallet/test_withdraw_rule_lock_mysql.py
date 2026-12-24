"""Two real store databases racing on the withdrawal rule lock row."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from stores.context import resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from wallet.models import SystemConfig
from wallet.withdraw_rules import LOCK_KEY, lock_withdraw_rules

ROUTES = (('shenglang', 'store_a'), ('xinan', 'store_b'))
COUNTER_REMARK = 'withdrawal rule lock concurrency test counter'
LOCK_GUARD_MESSAGE = '提现配置锁须在事务内使用'
WORKERS = 2
RACE_TIMEOUT = 60


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections and 'store_b' in connections
            and connections['default'].vendor == 'mysql', 'Requires isolated two-store MySQL')
class WithdrawRuleLockMySQLTest(TransactionTestCase):
    databases = {'default', *settings.STORE_DATABASE_ALIASES}

    def setUp(self):
        self.stores = {}
        for alias in sorted(self.databases):
            require_disposable_mysql(connections[alias])
        for slug, alias in ROUTES:
            Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })
            self.stores[slug] = resolve_store(slug)

    @staticmethod
    def session_id(alias):
        with connections[alias].cursor() as cursor:
            cursor.execute('SELECT CONNECTION_ID()')
            return cursor.fetchone()[0]

    def race_for_lock(self, store, alias, counter_key):
        """Start two independent transactions that contend on the lock row."""
        barrier = Barrier(WORKERS)
        outcomes = []

        def worker(position):
            try:
                with store_context(store):
                    with transaction.atomic():
                        barrier.wait(timeout=RACE_TIMEOUT)
                        row = lock_withdraw_rules()
                        session = self.session_id(alias)
                        config = SystemConfig.objects.select_for_update().get(key=counter_key)
                        value = int(config.value) + 1
                        config.value = str(value)
                        config.save(update_fields=['value', 'updated_at'])
                        outcomes.append((position, session, row.key, value))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = [pool.submit(worker, index) for index in range(WORKERS)]
            for future in futures:
                future.result(timeout=RACE_TIMEOUT)
        return outcomes

    def check_round(self, store, other_store, counter_key, outcomes):
        self.assertEqual(len(outcomes), WORKERS)
        self.assertEqual(len({session for _, session, _, _ in outcomes}), WORKERS,
                         'concurrent threads must use different MySQL connections')
        self.assertTrue(all(row_key == LOCK_KEY for _, _, row_key, _ in outcomes))
        self.assertEqual(sorted(item[3] for item in outcomes), list(range(1, WORKERS + 1)))
        with store_context(store):
            self.assertEqual(SystemConfig.objects.get(key=counter_key).value, str(WORKERS))
            self.assertEqual(SystemConfig.objects.filter(key=LOCK_KEY).count(), 1)
        with store_context(other_store):
            self.assertFalse(SystemConfig.objects.filter(key=counter_key).exists())

    def test_lock_row_serializes_races_in_each_store(self):
        for index, (slug, alias) in enumerate(ROUTES):
            store = self.stores[slug]
            other_store = self.stores[ROUTES[1 - index][0]]
            with self.subTest(store=slug), store_context(store):
                self.assertFalse(SystemConfig.objects.filter(key=LOCK_KEY).exists())
                fresh_key = f'withdraw_rule_lock_counter_{slug}_fresh'
                SystemConfig.objects.create(key=fresh_key, value='0', remark=COUNTER_REMARK)
                self.check_round(store, other_store, fresh_key,
                                 self.race_for_lock(store, alias, fresh_key))
                with transaction.atomic():
                    row = lock_withdraw_rules()
                self.assertEqual(row.key, LOCK_KEY)
                existing_key = f'withdraw_rule_lock_counter_{slug}_existing'
                SystemConfig.objects.create(key=existing_key, value='0', remark=COUNTER_REMARK)
                self.check_round(store, other_store, existing_key,
                                 self.race_for_lock(store, alias, existing_key))

    def test_rejects_call_outside_transaction(self):
        with store_context(self.stores['shenglang']):
            with self.assertRaises(RuntimeError) as raised:
                lock_withdraw_rules()
            self.assertEqual(str(raised.exception), LOCK_GUARD_MESSAGE)
            self.assertFalse(SystemConfig.objects.filter(key=LOCK_KEY).exists())
