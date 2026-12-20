from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from time import monotonic, sleep
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TestCase, TransactionTestCase
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from console.ban_utils import active_ban_for, apply_ban
from stores.context import store_context
from stores.db import transaction
from stores.models import Store

from .models import ProviderFeedDraft
from .provider_feed import DraftRequestConflict, get_draft, submit_draft, withdraw_draft
from .views import PointsView


class ProviderFeedDraftTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.stores = [
            Store.objects.create(slug=f'feed-{letter}', name=f'动态测试店 {letter}',
                                 database_alias=f'store_{letter}', status=Store.Status.ACTIVE)
            for letter in ('a', 'b')
        ]
        cls.authors = []
        for store in cls.stores:
            with store_context(store):
                cls.authors.append(ClubAccount.objects.create_account(
                    id=7100, account_no='PILOT007100', account_type=ClubAccount.AccountType.PROVIDER,
                    username='draft-author',
                ))

    def test_owner_submits_reads_and_withdraws_without_reopening_on_retry(self):
        with store_context(self.stores[0]):
            author = self.authors[0]
            draft_id = submit_draft(author, text=' 新一期动态\n晚间在线 🎮 ', client_request_id='draft-1')
            draft = get_draft(author, draft_id)
            self.assertEqual((draft.author_id, draft.business_cycle, draft.text),
                             (author.pk, author.business_cycle, '新一期动态\n晚间在线 🎮'))
            self.assertEqual(submit_draft(author, text=draft.text, client_request_id='draft-1 '), draft_id)
            with self.assertRaises(DraftRequestConflict) as conflict:
                submit_draft(author, text='不同的内容', client_request_id='draft-1')
            self.assertEqual(conflict.exception.status_code, 409)

            withdrawn_at = withdraw_draft(author, draft_id)
            self.assertIsNotNone(withdrawn_at)
            self.assertEqual(withdraw_draft(author, draft_id), withdrawn_at)
            self.assertEqual(submit_draft(author, text=draft.text, client_request_id='draft-1'), draft_id)
            with self.assertRaises(NotFound):
                get_draft(author, draft_id)
            saved = ProviderFeedDraft.objects.get()
            self.assertEqual((saved.pk, saved.withdrawn_at), (draft_id, withdrawn_at))

    def test_wrong_roles_missing_store_and_other_author_cannot_access(self):
        with store_context(self.stores[0]):
            author = self.authors[0]
            draft_id = submit_draft(author, text='作者草稿', client_request_id='draft-1')
            for role in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.STAFF):
                account = ClubAccount.objects.create_account(account_type=role, username=role.lower())
                with self.subTest(role=role):
                    self.assert_operations_denied(account, draft_id)
            other = ClubAccount.objects.create_account(account_type=ClubAccount.AccountType.PROVIDER,
                                                       username='other-author')
            with self.assertRaises(NotFound):
                get_draft(other, draft_id)
            with self.assertRaises(NotFound):
                withdraw_draft(other, draft_id)
            self.assertIsNone(get_draft(author, draft_id).withdrawn_at)
            self.assertEqual(ProviderFeedDraft.objects.count(), 1)

        with store_context(None):
            self.assert_operations_denied(self.authors[0], draft_id)

    def test_same_account_and_draft_numbers_are_store_local(self):
        draft_id = 7200
        texts = ('甲店草稿', '乙店草稿')
        for store, author, text in zip(self.stores, self.authors, texts, strict=True):
            with store_context(store):
                ProviderFeedDraft.objects.create(
                    id=draft_id, author=author, business_cycle=author.business_cycle,
                    text=text, client_request_id='same-request',
                )
                self.assertEqual(submit_draft(author, text=text, client_request_id='same-request'), draft_id)

        for index, (store, author, text) in enumerate(zip(self.stores, self.authors, texts, strict=True)):
            with store_context(store):
                self.assertEqual(get_draft(author, draft_id).text, text)
                self.assert_operations_denied(self.authors[1 - index], draft_id)

        with store_context(self.stores[0]):
            withdraw_draft(self.authors[0], draft_id)
            with self.assertRaises(NotFound):
                get_draft(self.authors[0], draft_id)
        with store_context(self.stores[1]):
            self.assertEqual(get_draft(self.authors[1], draft_id).text, texts[1])

    def test_ban_blocks_even_an_author_loaded_before_the_ban(self):
        with store_context(self.stores[0]):
            author = self.authors[0]
            draft_id = submit_draft(author, text='封禁前草稿', client_request_id='draft-1')
            self.assertEqual(get_draft(author, draft_id).text, '封禁前草稿')
            apply_ban(ClubAccount.objects.get(pk=author.pk), reason='隔离测试封禁')
            self.assertTrue(author.is_active and author.can_login)
            self.assert_operations_denied(author, draft_id)
            with self.assertRaises(PermissionDenied):
                submit_draft(author, text='封禁前草稿', client_request_id='draft-1')
            self.assertIsNone(ProviderFeedDraft.objects.get().withdrawn_at)

    def test_view_disabled_rejects_private_points_and_drafts_with_a_valid_login(self):
        with store_context(self.stores[0]):
            author = self.authors[0]
            token, _ = issue_account_tokens(author)
            factory = APIRequestFactory()
            headers = {'HTTP_AUTHORIZATION': f'Bearer {token}'}
            points_view = PointsView.as_view()
            self.assertEqual(points_view(factory.get('/api/club/points/', **headers)).status_code, 200)
            draft_id = submit_draft(author, text='停用查看前草稿', client_request_id='draft-1')

            author.can_view = False
            author.save(update_fields=['can_view'])
            request = factory.get('/api/club/points/', **headers)
            self.assertEqual(points_view(request).status_code, 403)
            self.assertEqual(request.account.pk, author.pk)
            self.assertTrue(request.account.is_active and request.account.can_login)
            self.assertFalse(request.account.can_view)
            self.assert_operations_denied(request.account, draft_id)
            self.assertIsNone(ProviderFeedDraft.objects.get(pk=draft_id).withdrawn_at)

    def test_membership_revoked_blocks_drafts_without_disabling_login_or_changing_cycle(self):
        with store_context(self.stores[0]):
            author = self.authors[0]
            token, _ = issue_account_tokens(author)
            factory = APIRequestFactory()
            headers = {'HTTP_AUTHORIZATION': f'Bearer {token}'}
            auth = ClubAccountAuthentication()
            before = factory.get('/api/club/points/', **headers)
            self.assertIsNotNone(auth.authenticate(before))
            draft_id = submit_draft(before.account, text='当前周期草稿', client_request_id='draft-1')

            # Revoke membership alone to exercise that guard independently of a cycle change.
            ClubAccount.objects.filter(pk=author.pk).update(license_membership_active=False)
            current = ClubAccount.objects.get(pk=author.pk)
            self.assertTrue(current.is_active and current.can_login and current.can_view)
            self.assertFalse(current.license_membership_active)
            self.assertEqual(current.business_cycle, before.account.business_cycle)
            with self.assertRaises(AuthenticationFailed):
                auth.authenticate(factory.get('/api/club/points/', **headers))
            self.assert_operations_denied(before.account, draft_id)
            with self.assertRaises(PermissionDenied):
                submit_draft(before.account, text='当前周期草稿', client_request_id='draft-1')
            self.assertIsNone(ProviderFeedDraft.objects.get().withdrawn_at)

    def test_new_account_cycle_cannot_reopen_or_read_an_old_draft(self):
        with store_context(self.stores[0]):
            stale = self.authors[0]
            draft_id = submit_draft(stale, text='旧周期草稿', client_request_id='draft-1')
            ClubAccount.objects.filter(pk=stale.pk).update(business_cycle=stale.business_cycle + 1)
            current = ClubAccount.objects.get(pk=stale.pk)
            self.assert_operations_denied(stale, draft_id)
            with self.assertRaises(NotFound):
                get_draft(current, draft_id)
            with self.assertRaises(NotFound):
                withdraw_draft(current, draft_id)
            with self.assertRaises(DraftRequestConflict):
                submit_draft(current, text='旧周期草稿', client_request_id='draft-1')
            new_id = submit_draft(current, text='新周期草稿', client_request_id='draft-2')
            self.assertEqual(get_draft(current, new_id).business_cycle, current.business_cycle)

    def test_invalid_text_leaves_no_draft(self):
        with store_context(self.stores[0]):
            for text in (None, {}, '   ', '带\0空字符', '\ud800', '字' * 2001):
                with self.subTest(text=repr(text)[:24]), self.assertRaises(ValidationError):
                    submit_draft(self.authors[0], text=text, client_request_id='draft-1')
            self.assertFalse(ProviderFeedDraft.objects.exists())

    def assert_operations_denied(self, account, draft_id):
        with self.assertRaises(PermissionDenied):
            get_draft(account, draft_id)
        with self.assertRaises(PermissionDenied):
            submit_draft(account, text='不可写入的内容', client_request_id='blocked-draft')
        with self.assertRaises(PermissionDenied):
            withdraw_draft(account, draft_id)


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections
            and connections['store_a'].vendor == 'mysql', 'Requires an isolated TestMulti MySQL store')
class ProviderFeedDraftMySQLTests(TransactionTestCase):
    databases = {'default', 'store_a'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.store = Store.objects.create(
            slug='feed-race', name='草稿并发测试店', database_alias='store_a', status=Store.Status.ACTIVE,
        )
        with store_context(self.store):
            self.author = ClubAccount.objects.create_account(
                username='feed-race-author', account_no='PILOT007300', account_type=ClubAccount.AccountType.PROVIDER,
            )

    def test_submit_waits_for_ban_to_commit_and_is_denied(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                ban = apply_ban(ClubAccount.objects.get(pk=self.author.pk), reason='草稿封禁并发测试')
                self.assertTrue(self.author.is_active and self.author.can_login)
                pending = self._submit_waiting_on_author(
                    pool, text='封禁期间提交的草稿', client_request_id='ban-race',
                )
            with self.assertRaises(PermissionDenied):
                pending.result(timeout=10)

            current = ClubAccount.objects.get(pk=self.author.pk)
            self.assertFalse(current.is_active)
            self.assertFalse(current.can_login)
            self.assertEqual(active_ban_for(current), ban)
            self.assertFalse(ProviderFeedDraft.objects.exists())

    def test_concurrent_same_request_reuses_committed_draft(self):
        payload = {'text': '同号重试草稿', 'client_request_id': 'same-request'}
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first_id = submit_draft(self.author, **payload)
                pending = self._submit_waiting_on_author(pool, **payload)
            self.assertEqual(pending.result(timeout=10), first_id)
            saved = ProviderFeedDraft.objects.get()
            self.assertEqual((saved.pk, saved.author_id, saved.business_cycle, saved.client_request_id, saved.text),
                             (first_id, self.author.pk, self.author.business_cycle,
                              payload['client_request_id'], payload['text']))

    def _submit_waiting_on_author(self, pool, **payload):
        connection_ids = Queue(maxsize=1)

        def submit_on_other_connection():
            conn = connections[self.store.database_alias]
            require_disposable_mysql(conn)
            try:
                with store_context(self.store):
                    with conn.cursor() as cursor:
                        cursor.execute('SET SESSION innodb_lock_wait_timeout = 15')
                        cursor.execute('SELECT CONNECTION_ID()')
                        connection_ids.put(cursor.fetchone()[0])
                    return submit_draft(self.author, **payload)
            finally:
                conn.close()

        pending = pool.submit(submit_on_other_connection)
        try:
            waiter_id = connection_ids.get(timeout=5)
        except Empty:
            if pending.done():
                pending.result()
            self.fail('The concurrent draft request did not open a MySQL session')

        # Observe the actual row lock before the calling transaction can commit.
        expires = monotonic() + 5
        with connections[self.store.database_alias].cursor() as cursor:
            while monotonic() < expires and not pending.done():
                cursor.execute("""
                    SELECT 1
                    FROM performance_schema.data_lock_waits AS waits
                    JOIN performance_schema.data_locks AS requested
                        ON requested.ENGINE = waits.ENGINE
                        AND requested.ENGINE_LOCK_ID = waits.REQUESTING_ENGINE_LOCK_ID
                    JOIN performance_schema.threads AS waiter
                        ON waiter.THREAD_ID = waits.REQUESTING_THREAD_ID
                    JOIN performance_schema.threads AS blocker
                        ON blocker.THREAD_ID = waits.BLOCKING_THREAD_ID
                    WHERE waiter.PROCESSLIST_ID = %s AND blocker.PROCESSLIST_ID = CONNECTION_ID()
                        AND requested.OBJECT_SCHEMA = DATABASE() AND requested.OBJECT_NAME = %s
                        AND requested.INDEX_NAME = 'PRIMARY' AND requested.LOCK_TYPE = 'RECORD'
                        AND requested.LOCK_DATA = %s
                    LIMIT 1
                """, (waiter_id, ClubAccount._meta.db_table, str(self.author.pk)))
                if cursor.fetchone() is not None:
                    return pending
                sleep(0.025)
        self.fail(f'Draft request did not wait for the primary row of account {self.author.pk}')
