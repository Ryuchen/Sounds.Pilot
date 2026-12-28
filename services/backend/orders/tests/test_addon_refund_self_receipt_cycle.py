from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from orders import addon_refund
from orders.tests import test_addon_refund_receipt_access
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from common.test_pk_alignment import align_store_pks_case


@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated store databases')
@override_settings(ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
@align_store_pks_case
class AddonRefundSelfReceiptCycleTests(TransactionTestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}
    if settings.ISOLATED_CONTROL_PLANE:
        databases.add('store_a')
    reset_sequences = True

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def create_readers(self, fixture, store, host, amount):
        staff_path, case, _ = fixture.executed_receipt(store, host, amount)
        path = '/api/orders/' + staff_path.removeprefix('/api/admin/').removesuffix('execution-receipt/')
        with store_context(store):
            readers = {}
            for role, account_id in (('BOSS', case.account_id), ('PROVIDER', case.affected_provider_account_ids[0])):
                account = ClubAccount.objects.get(pk=account_id)
                self.assertEqual(account.account_type, role)
                token, _ = issue_account_tokens(account)
                readers[role] = (account, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token))
        return path, case, readers

    def read_only(self, store, client, path):
        with CaptureQueriesContext(connections[store.database_alias]) as queries:
            response = client.get(path)
        self.assertFalse([row['sql'] for row in queries if row['sql'].split()[0].upper() in
                          {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}])
        return response

    def read_during_change(self, store, client, path, original, account_id, changes):
        ready = Queue()
        resume = Event()
        receipt_data = addon_refund._data

        def verify_then_wait(*args, **kwargs):
            data = receipt_data(*args, **kwargs)
            ready.put(data)
            if not resume.wait(10):
                raise AssertionError('The account change did not commit before resuming the read')
            return data

        def read():
            try:
                return self.read_only(store, client, path)
            finally:
                connections.close_all()

        with patch.object(addon_refund, '_data', side_effect=verify_then_wait), \
                ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(read)
            try:
                self.assertEqual(ready.get(timeout=10), original)
                with store_context(store):
                    # The other connection commits each identity transition before the GET can return.
                    self.assertTrue(connections[store.database_alias].get_autocommit())
                    account = ClubAccount.objects.filter(pk=account_id)
                    for state in changes:
                        self.assertEqual(account.update(**state), 1)
                        self.assertEqual(account.values(*state).get(), state)
            finally:
                resume.set()
            return pending.result(timeout=10)

    def test_exact_self_receipt_denies_an_inflight_read_after_account_changes(self):
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'database_alias': 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default',
            'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        other_store = xinan_store()
        fixture = test_addon_refund_receipt_access.AddonRefundReceiptAccessTests()
        path, case, readers = self.create_readers(fixture, store, 'sl.esports.club', 500)
        other_path, other_case, other_readers = self.create_readers(fixture, other_store, 'xa.esports.club', 600)
        self.assertEqual((path, case.pk, case.addon_payment_id), (other_path, other_case.pk, other_case.addon_payment_id))
        before = (fixture.ledger(store), fixture.ledger(other_store))

        for role, (account, reader) in readers.items():
            response = self.read_only(store, reader, path)
            self.assertEqual((response.status_code, response['X-Store-Slug']), (200, store.slug))
            original = response.data['data']
            self.assertEqual((original['case_id'], original['payment_id'], original['amount_raw'],
                              original['status'], original['refund_executed']),
                             (case.pk, case.addon_payment_id, 500, 'ACCEPTED', True))
            own = [row['accepted'] for row in original['decisions'] if (row['account_id'], row['role']) == (account.pk, role)]
            self.assertEqual(own, [True])
            other_account, other_reader = other_readers[role]
            self.assertEqual(other_account.pk, account.pk)
            cycle = account.business_cycle
            same_identity = {'account_type': role, 'business_cycle': cycle, 'license_membership_active': True,
                             'can_login': True}
            retired = {'license_membership_active': False, 'business_cycle': cycle + 1}
            rejoined = {'license_membership_active': True, 'business_cycle': cycle + (1 if role == 'BOSS' else 2)}
            for label, changes in (
                ('retired', [retired]),
                ('rejoined', [retired, rejoined]),
                ('role_changed', [{'account_type': 'PROVIDER' if role == 'BOSS' else 'BOSS'}]),
                ('login_disabled', [{'can_login': False}]),
            ):
                with self.subTest(role=role, change=label):
                    try:
                        denied = self.read_during_change(store, reader, path, original, account.pk, changes)
                        self.assertEqual(denied.status_code, 403, denied.data)
                        self.assertEqual(denied.json(), {'code': 403, 'errorCode': 'FORBIDDEN', 'msg': '账号状态已变化，请重新登录'})
                        next_read = self.read_only(store, reader, path)
                        self.assertEqual(next_read.status_code, 401, next_read.data)
                        self.assertNotIn('data', next_read.json())
                        other = self.read_only(other_store, other_reader, path)
                        self.assertEqual((other.status_code, other['X-Store-Slug']), (200, other_store.slug))
                        same_number = other.data['data']
                        self.assertEqual((same_number['id'], same_number['case_id'], same_number['payment_id'],
                                          same_number['amount_raw']), (original['id'], other_case.pk,
                                                                      other_case.addon_payment_id, 600))
                        self.assertEqual((fixture.ledger(store), fixture.ledger(other_store)), before)
                    finally:
                        with store_context(store):
                            ClubAccount.objects.filter(pk=account.pk).update(**same_identity)
