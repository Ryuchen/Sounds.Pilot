from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.db.models import F
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.compliance import BUILTIN_RULES_V1, PROVIDER_FEED_TEXT, check_content_against_rules, record_content_receipt
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.ban_utils import apply_ban, lift_ban
from stores.context import store_context
from stores.db import transaction
from stores.models import Store, StoreDomain
from wallet.models import IdempotencyKey

from .models import (
    ProviderFeedDraft, ProviderFeedFavorite, ProviderFeedModerationAction, ProviderFeedPublication,
    ProviderFeedReviewRequest,
)
from .provider_feed_favorites import FAVORITE_SCOPE
from .provider_feed_moderation import CONTENT_TYPE, _take_down


URL = '/api/club/provider-feed/favorites/'
BOSS = 8201
OTHER_BOSS = 8202
AUTHOR = 8203
REVIEWER = 8204
PUBLICATION = 8301
HOST_A = 'favorite-feed-a.test'
HOST_B = 'favorite-feed-b.test'


def _store(name, alias, host):
    store = Store.objects.create(slug=name, name=name, database_alias=alias, status=Store.Status.ACTIVE)
    StoreDomain.objects.create(store=store, hostname=host)
    with store_context(store):
        for pk, role in ((BOSS, 'BOSS'), (OTHER_BOSS, 'BOSS'), (AUTHOR, 'PROVIDER'), (REVIEWER, 'STAFF')):
            ClubAccount.objects.create_account(
                pk=pk, username=f'{name}-{pk}', account_no=f'PILOT{pk:06d}', account_type=role,
            )
    return store


def _publication(store, publication_id, text):
    with store_context(store):
        author = ClubAccount.objects.get(pk=AUTHOR)
        reviewer = ClubAccount.objects.get(pk=REVIEWER)
        draft = ProviderFeedDraft.objects.create(
            author=author, business_cycle=author.business_cycle, text=text,
            client_request_id=f'draft-{publication_id}',
        )
        review = ProviderFeedReviewRequest.objects.create(
            author=author, draft=draft, draft_version=draft.version, submitted_text=text,
            client_request_id=f'review-{publication_id}',
        )
        rules = list(deepcopy(BUILTIN_RULES_V1))
        next(rule for rule in rules if rule['code'] == 'EXTREME_WORD_COMMON')['applies_to'].append(PROVIDER_FEED_TEXT)
        check = check_content_against_rules(PROVIDER_FEED_TEXT, text, rules, version=2)
        receipt = record_content_receipt(CONTENT_TYPE, review.pk, PROVIDER_FEED_TEXT, check, actor_account=reviewer)
        approval = ProviderFeedModerationAction.objects.create(
            actor=reviewer, review=review, kind=ProviderFeedModerationAction.Kind.APPROVE,
            client_request_id=f'approval-{publication_id}', compliance_receipt=receipt,
            result={'compliance_receipt_id': receipt.pk, 'content_sha256': check.content_sha256,
                    'rule_version': check.version, 'rule_set_sha256': check.digest},
        )
        draft.current_publication = ProviderFeedPublication.objects.create(pk=publication_id, approval=approval)
        draft.save(update_fields=['current_publication'])
        return draft.pk


def _client(store, host, buyer_id=BOSS):
    with store_context(store):
        token, _ = issue_account_tokens(ClubAccount.objects.get(pk=buyer_id))
    return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)


def _set(client, request_id, favorited=True, publication_id=PUBLICATION):
    return client.put(f'{URL}{publication_id}/', {
        'favorited': favorited, 'client_request_id': request_id,
    }, format='json')


@override_settings(ISOLATED_CONTROL_PLANE=True, ALLOWED_HOSTS=[HOST_A, HOST_B], LEGACY_FORCE_AUTH_COMPAT=False)
class ProviderFeedFavoriteTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.a = _store('favorite-feed-a', 'store_a', HOST_A)
        cls.b = _store('favorite-feed-b', 'store_b', HOST_B)
        cls.draft_a = _publication(cls.a, PUBLICATION, '甲店动态')
        _publication(cls.b, PUBLICATION, '乙店动态')

    def saved(self, client):
        response = client.get(URL)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        return response.data['data']['list']

    def assert_state(self, response, favorited):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response.data['data'], {'publication_id': PUBLICATION, 'favorited': favorited})

    def test_explicit_state_replays_original_receipt_without_restoring_a_removed_favorite(self):
        buyer = _client(self.a, HOST_A)
        other = _client(self.a, HOST_A, OTHER_BOSS)
        self.assert_state(_set(buyer, 'favorite'), True)
        self.assert_state(_set(buyer, 'favorite-again'), True)
        self.assertEqual([row['text'] for row in self.saved(buyer)], ['甲店动态'])
        self.assert_state(_set(other, 'favorite'), True)
        self.assertEqual(_set(buyer, 'favorite', False).status_code, 409)
        _publication(self.a, PUBLICATION + 1, '另一条动态')
        self.assertEqual(_set(buyer, 'favorite', publication_id=PUBLICATION + 1).status_code, 409)
        self.assert_state(_set(buyer, 'remove', False), False)
        self.assert_state(_set(buyer, 'remove', False), False)
        self.assert_state(_set(buyer, 'favorite'), True)
        self.assertEqual(self.saved(buyer), [])
        self.assertEqual(len(self.saved(other)), 1)
        with store_context(self.a):
            self.assertEqual(list(ProviderFeedFavorite.objects.values_list('account_id', flat=True)), [OTHER_BOSS])
            self.assertEqual(IdempotencyKey.objects.filter(account_id=BOSS, scope=FAVORITE_SCOPE).count(), 3)

    def test_same_account_publication_and_request_numbers_are_store_local(self):
        a = _client(self.a, HOST_A)
        b = _client(self.b, HOST_B)
        self.assert_state(_set(a, 'same-request'), True)
        self.assertEqual(self.saved(b), [])
        self.assert_state(_set(b, 'same-request'), True)
        self.assertEqual([row['text'] for row in self.saved(a)], ['甲店动态'])
        self.assertEqual([row['text'] for row in self.saved(b)], ['乙店动态'])
        wrong = _client(self.b, HOST_A)
        self.assertEqual(wrong.get(URL).status_code, 401)
        self.assertEqual(_set(wrong, 'same-request').status_code, 401)
        self.assert_state(_set(a, 'remove', False), False)
        self.assertEqual(self.saved(a), [])
        self.assertEqual([row['text'] for row in self.saved(b)], ['乙店动态'])

    def test_buyer_must_be_logged_in_and_in_the_current_membership_cycle(self):
        buyer = _client(self.a, HOST_A)
        self.assertEqual(APIClient(HTTP_HOST=HOST_A).get(URL).status_code, 401)
        self.assertEqual(_client(self.a, HOST_A, AUTHOR).get(URL).status_code, 403)
        self.assertEqual(_set(_client(self.a, HOST_A, REVIEWER), 'staff-try').status_code, 403)
        self.assert_state(_set(buyer, 'old-cycle'), True)
        with store_context(self.a):
            ClubAccount.objects.filter(pk=BOSS).update(license_membership_active=False, business_cycle=F('business_cycle') + 1)
        self.assertEqual(buyer.get(URL).status_code, 401)
        self.assertEqual(_set(buyer, 'old-cycle').status_code, 401)
        with store_context(self.a):
            ClubAccount.objects.filter(pk=BOSS).update(license_membership_active=True)
        returned = _client(self.a, HOST_A)
        self.assertEqual(self.saved(returned), [])
        self.assertEqual(_set(returned, 'old-cycle').status_code, 409)
        self.assert_state(_set(returned, 'new-cycle'), True)
        with store_context(self.a):
            self.assertEqual(sorted(ProviderFeedFavorite.objects.values_list('business_cycle', flat=True)), [1, 2])
            apply_ban(ClubAccount.objects.get(pk=BOSS), '老板收藏隔离封禁')
        self.assertEqual(returned.get(URL).status_code, 401)
        self.assertEqual(_set(returned, 'banned-buyer').status_code, 401)

    def test_target_visibility_is_rechecked_for_the_list_and_both_write_states(self):
        buyer = _client(self.a, HOST_A)
        self.assert_state(_set(buyer, 'favorite-before-ban'), True)
        with store_context(self.a):
            ban = apply_ban(ClubAccount.objects.get(pk=AUTHOR), '作者收藏隔离封禁')
        self.assertEqual(self.saved(buyer), [])
        self.assertEqual(_set(buyer, 'favorite-before-ban').status_code, 404)
        self.assertEqual(_set(buyer, 'remove-during-ban', False).status_code, 404)
        with store_context(self.a):
            lift_ban(ban)
        self.assertEqual(len(self.saved(buyer)), 1)
        with store_context(self.a), transaction.atomic():
            _take_down(PUBLICATION, 1, '收藏隔离下架')
        self.assertEqual(self.saved(buyer), [])
        self.assertEqual(_set(buyer, 'new-after-withdrawal').status_code, 404)
        self.assertEqual(_set(buyer, 'remove-after-withdrawal', False).status_code, 404)
        with store_context(self.a):
            self.assertEqual(ProviderFeedFavorite.objects.count(), 1)
            self.assertEqual(IdempotencyKey.objects.filter(scope=FAVORITE_SCOPE).count(), 1)

    def test_author_cycle_and_snapshot_evidence_are_required(self):
        buyer = _client(self.a, HOST_A)
        self.assert_state(_set(buyer, 'favorite'), True)
        with store_context(self.a):
            review = ProviderFeedReviewRequest.objects.get(draft_id=self.draft_a)
            ProviderFeedReviewRequest.objects.filter(pk=review.pk).update(submitted_text='待重新核对的正文')
        self.assertEqual(self.saved(buyer), [])
        self.assertEqual(_set(buyer, 'cancel-altered', False).status_code, 404)
        with store_context(self.a):
            ProviderFeedReviewRequest.objects.filter(pk=review.pk).update(submitted_text=review.submitted_text)
            ClubAccount.objects.filter(pk=AUTHOR).update(business_cycle=F('business_cycle') + 1)
        self.assertEqual(self.saved(buyer), [])
        self.assertEqual(_set(buyer, 'different-author-cycle').status_code, 404)

    def test_rollback_releases_the_key_and_unavailable_targets_cannot_claim_it(self):
        buyer = _client(self.a, HOST_A)
        self.assertEqual(_set(buyer, 'unavailable', publication_id=PUBLICATION + 1).status_code, 404)
        with patch.object(ProviderFeedFavorite.objects, 'get_or_create', side_effect=DatabaseError('fixture failure')):
            with self.assertRaises(DatabaseError):
                _set(buyer, 'retry-after-rollback')
        with store_context(self.a):
            self.assertFalse(IdempotencyKey.objects.filter(scope=FAVORITE_SCOPE).exists())
            self.assertFalse(ProviderFeedFavorite.objects.exists())
        self.assert_state(_set(buyer, 'retry-after-rollback'), True)


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections
            and connections['store_a'].vendor == 'mysql', 'Requires an isolated TestMulti MySQL store')
@override_settings(ALLOWED_HOSTS=[HOST_A], LEGACY_FORCE_AUTH_COMPAT=False)
class ProviderFeedFavoriteMySQLTests(TransactionTestCase):
    databases = {'default', 'store_a'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.store = _store('favorite-feed-a', 'store_a', HOST_A)
        self.draft_id = _publication(self.store, PUBLICATION, '并发收藏动态')
        self.buyer = _client(self.store, HOST_A)

    def _submit_concurrently(self, pool, request_id, model, pk):
        def submit():
            try:
                return _set(_client(self.store, HOST_A), request_id)
            finally:
                connections.close_all()

        pending = pool.submit(submit)
        observer = connections[self.store.database_alias]
        deadline = monotonic() + 5
        while monotonic() < deadline and not pending.done():
            if mysql_locking_sessions(observer, model._meta.db_table, row_id=pk):
                return pending
            sleep(0.025)
        if pending.done():
            self.fail(f'Expected the write to wait, got HTTP {pending.result().status_code}')
        self.fail(f'No write waited for the {model._meta.db_table} row {pk}')

    def test_same_request_waits_and_returns_the_committed_result(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first = _set(self.buyer, 'concurrent-request')
                self.assertEqual(first.status_code, 200, first.content)
                pending = self._submit_concurrently(pool, 'concurrent-request', ClubAccount, BOSS)
            replay = pending.result(timeout=10)
            self.assertEqual(replay.data, first.data)
            self.assertEqual(ProviderFeedFavorite.objects.count(), 1)
            self.assertEqual(IdempotencyKey.objects.filter(scope=FAVORITE_SCOPE).count(), 1)

    def test_favorite_waits_for_takedown_and_does_not_save_a_hidden_publication(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                _take_down(PUBLICATION, 1, '并发测试下架')
                pending = self._submit_concurrently(pool, 'takedown-first', ProviderFeedDraft, self.draft_id)
            self.assertEqual(pending.result(timeout=10).status_code, 404)
            self.assertFalse(ProviderFeedFavorite.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope=FAVORITE_SCOPE).exists())
