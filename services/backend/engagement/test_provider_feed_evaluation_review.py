from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, connections
from django.db.models import F
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from common.compliance import BUILTIN_RULES_V1, PROVIDER_FEED_EVALUATION_TEXT, PROVIDER_FEED_TEXT
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.ban_utils import apply_ban, lift_ban
from console.models import AdminAuditLog, AdminMembership, AdminRole
from orders.models import AfterSale, Evaluation, Order, OrderStatusLog
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAccount, PlatformRoleGrant, StoreProvisioningClaim
from stores.platform_auth import issue_tokens
from wallet.models import Transaction, Wallet

from .models import ProviderFeedDraft, ProviderFeedEvaluation, ProviderFeedEvaluationAction
from .test_provider_feed_evaluations import ORDER, POSTS_URL, RULES_URL, make_order, submit
from .test_provider_feed_favorites import (
    AUTHOR, BOSS, OTHER_BOSS, PUBLICATION, REVIEWER, _client, _publication, _store,
)


ADMIN = '/api/admin/provider-feed/'
ADMIN_HOST = 'admin.esports.club'
GRANTS = f'{ADMIN}evaluation-grants/{REVIEWER}/'
QUEUE = f'{ADMIN}evaluations/'
HOST_A = 'evaluation-review-a.test'
HOST_B = 'evaluation-review-b.test'
FIRST = 8205
OTHER_ADMIN = 8206
EVALUATION_ID = 8501


def setup_store(name, alias, host, fingerprint):
    store = _store(name, alias, host)
    store.initialized_at = timezone.now()
    store.save(update_fields=['initialized_at'])
    with store_context(store):
        roles = {
            'super_admin': AdminRole.objects.get_or_create(code='super_admin', defaults={'name': '门店超管', 'permissions': ['admin:edit']})[0],
            'editor': AdminRole.objects.create(code='editor', name='内容编辑', permissions=['engagement:edit', 'content:view']),
        }
        for pk, role in ((FIRST, 'super_admin'), (OTHER_ADMIN, 'super_admin'), (REVIEWER, 'editor')):
            if pk == REVIEWER:
                account = ClubAccount.objects.get(pk=pk)
            else:
                account = ClubAccount.objects.create_account(
                    pk=pk, username=f'{name}-{pk}', account_no=f'PILOT{pk:06d}', account_type='STAFF',
                )
            user = get_user_model().objects.create_user(username=account.username, role='ADMIN')
            AdminMembership.objects.create(account=account, user=user).roles.add(roles[role])
    StoreProvisioningClaim.objects.create(
        store=store, admin_username=f'{name}-{FIRST}', database_fingerprint=fingerprint * 64,
    )
    _publication(store, PUBLICATION, f'{name} 动态原帖')
    make_order(store, ORDER)
    return store


def platform_admin():
    account = PlatformAccount.objects.create(
        username='eval-review-rules-admin', phone='13800001742', is_phone_verified=True,
    )
    PlatformRoleGrant.objects.create(account=account, role='SUPER_ADMIN', scope_slug='*')
    token, _ = issue_tokens(account, 'SMS', account.phone)
    return APIClient(HTTP_HOST=ADMIN_HOST, HTTP_AUTHORIZATION='Bearer ' + token)


def change_grant(client, action='grant', *, request_id='evaluation-grant', version=0, endpoint=GRANTS):
    return client.post(f'{endpoint}{action}/', {
        'expected_version': version, 'client_request_id': request_id,
    }, format='json')


def decide(client, evaluation_id, action='approve', *, request_id='review', version=1, **fields):
    return client.post(f'{QUEUE}{evaluation_id}/{action}/', {
        'published_version': version, 'client_request_id': request_id, **fields,
    }, format='json')


class ReviewAssertions:
    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        return response.data['data']

    def publish_rules(self, *, evaluations=True, extra_term=None):
        rules = list(deepcopy(BUILTIN_RULES_V1))
        common_rule = next(rule for rule in rules if rule['code'] == 'EXTREME_WORD_COMMON')
        common_rule['applies_to'].append(PROVIDER_FEED_TEXT)
        if evaluations:
            common_rule['applies_to'].append(PROVIDER_FEED_EVALUATION_TEXT)
        if extra_term:
            common_rule['terms'].append(extra_term)
        version = self.data(self.platform.post(RULES_URL, {'rules': rules}, format='json'), 201)['version']
        self.data(self.platform.post(f'{RULES_URL}/{version}/publish', {}, format='json'))
        return version

    def displayed(self, store, host, *, role=OTHER_BOSS, publication=PUBLICATION):
        response = _client(store, host, role).get(f'{POSTS_URL}{publication}/evaluations/')
        data = self.data(response)
        self.assertIn('no-store', response['Cache-Control'])
        return data['list']


@override_settings(ISOLATED_CONTROL_PLANE=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ALLOWED_HOSTS=[HOST_A, HOST_B, ADMIN_HOST])
class ProviderFeedEvaluationReviewTests(ReviewAssertions, TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.a = setup_store('evaluation-review-a', 'store_a', HOST_A, 'a')
        cls.b = setup_store('evaluation-review-b', 'store_b', HOST_B, 'b')

    def setUp(self):
        self.first = _client(self.a, ADMIN_HOST, FIRST)
        self.reviewer = _client(self.a, ADMIN_HOST, REVIEWER)
        self.platform = platform_admin()
        self.buyer = _client(self.a, HOST_A)

    def test_only_the_registered_admin_delegates_and_revocation_blocks_the_existing_session(self):
        self.publish_rules()
        evaluation_id = self.data(submit(self.buyer))['id']
        others = _client(self.a, ADMIN_HOST, OTHER_ADMIN)
        self.assertEqual(change_grant(others).status_code, 403)
        self.assertEqual(others.get(GRANTS).status_code, 403)
        self.assertEqual(self.first.get(QUEUE).status_code, 403)
        self.assertEqual(self.reviewer.get(QUEUE).status_code, 403)
        self.assertEqual(decide(self.reviewer, evaluation_id).status_code, 403)

        post_grants = f'{ADMIN}grants/{REVIEWER}/'
        self.data(change_grant(self.first, endpoint=post_grants, request_id='post-grant'))
        self.assertEqual(self.reviewer.get(QUEUE).status_code, 403)
        original = self.data(change_grant(self.first))
        self.assertEqual(self.data(change_grant(self.first)), original)
        self.assertEqual(original['version'], 1)
        self.assertEqual(change_grant(self.first, request_id='stale-grant').status_code, 409)
        self.assertEqual(self.displayed(self.a, HOST_A), [])
        pending = self.data(self.reviewer.get(f'{QUEUE}{evaluation_id}/'))
        self.assertEqual(pending['status'], 'PENDING_REVIEW')
        self.assertEqual(pending['content'], '配合很顺利')
        self.assertEqual(decide(self.reviewer, evaluation_id, version=2).status_code, 409)
        approved = self.data(decide(self.reviewer, evaluation_id))
        self.assertEqual(self.data(decide(self.reviewer, evaluation_id)), approved)

        self.assertEqual(change_grant(others, 'revoke', version=1).status_code, 403)
        revoked = self.data(change_grant(self.first, 'revoke', request_id='revoke', version=1))
        self.assertFalse(revoked['is_active'])
        self.assertEqual(self.reviewer.get(QUEUE).status_code, 403)
        self.assertEqual(decide(self.reviewer, evaluation_id).status_code, 403)
        self.assertTrue(self.data(self.first.get(post_grants))['is_active'])
        self.assertEqual(self.displayed(self.a, HOST_A)[0]['id'], evaluation_id)

    def test_two_stores_colliding_numbers_show_only_approved_local_text(self):
        self.publish_rules()
        for store, host, text in ((self.a, HOST_A, '甲店评价'), (self.b, HOST_B, '乙店评价')):
            source = self.data(submit(_client(store, host), 'same-original', content=text))
            with store_context(store):
                ProviderFeedEvaluation.objects.filter(pk=source['id']).update(id=EVALUATION_ID)
        self.data(change_grant(self.first, request_id='same-grant'))
        self.data(change_grant(_client(self.b, ADMIN_HOST, FIRST), request_id='same-grant'))
        staff_b = _client(self.b, ADMIN_HOST, REVIEWER)
        self.assertEqual(self.data(self.reviewer.get(f'{QUEUE}{EVALUATION_ID}/'))['content'], '甲店评价')
        self.assertEqual(self.data(staff_b.get(f'{QUEUE}{EVALUATION_ID}/'))['content'], '乙店评价')
        self.data(decide(self.reviewer, EVALUATION_ID, request_id='same-review'))
        a_rows = self.displayed(self.a, HOST_A)
        self.assertEqual([row['content'] for row in a_rows], ['甲店评价'])
        self.assertEqual(set(a_rows[0]), {'id', 'content', 'submitted_at'})
        self.assertEqual(self.displayed(self.b, HOST_B), [])
        self.data(decide(staff_b, EVALUATION_ID, request_id='same-review'))
        self.assertEqual([row['content'] for row in self.displayed(self.b, HOST_B)], ['乙店评价'])
        self.assertIn(_client(self.a, HOST_B).get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, (401, 403))
        self.assertEqual(_client(self.a, HOST_A, AUTHOR).get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, 403)
        self.assertIn(APIClient(HTTP_HOST=HOST_A).get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, (401, 403))

        self.data(change_grant(_client(self.b, ADMIN_HOST, FIRST), endpoint=f'{ADMIN}grants/{REVIEWER}/'))
        self.data(staff_b.post(f'{ADMIN}publications/{PUBLICATION}/withdraw/', {
            'published_version': 1, 'reason': '原帖下架', 'client_request_id': 'post-withdraw',
        }, format='json'))
        self.assertEqual(_client(self.b, HOST_B).get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, 404)
        self.assertEqual(staff_b.get(f'{QUEUE}{EVALUATION_ID}/').status_code, 404)
        self.assertEqual([row['content'] for row in self.displayed(self.a, HOST_A)], ['甲店评价'])

    def test_rejection_withdrawal_and_original_receipts_do_not_write_orders(self):
        version = self.publish_rules()
        original = self.data(submit(self.buyer, 'approve-submission'))
        rejected = self.data(submit(self.buyer, 'reject-submission', content='另一条评价'))
        self.data(change_grant(self.first))
        with CaptureQueriesContext(connections['store_a']) as captured:
            approved = self.data(decide(self.reviewer, original['id']))
            self.assertEqual(approved['rule_version'], version)
            self.data(decide(self.reviewer, rejected['id'], 'reject', request_id='reject', reason='评价驳回'))
            self.assertEqual([row['id'] for row in self.displayed(self.a, HOST_A)], [original['id']])
            self.assertEqual(decide(self.reviewer, rejected['id'], request_id='approve-rejected').status_code, 409)
            self.assertEqual(decide(self.reviewer, original['id'], 'withdraw', request_id='wrong-approval',
                                    approval_id=approved['approval_id'] + 1, reason='凭证不符').status_code, 409)
            result = self.data(decide(self.reviewer, original['id'], 'withdraw', request_id='withdraw',
                                      approval_id=approved['approval_id'], reason='评价下架'))
            self.assertEqual(result['status'], 'TAKEN_DOWN')
            self.assertEqual(self.data(decide(self.reviewer, original['id'], 'withdraw', request_id='withdraw',
                                              approval_id=approved['approval_id'], reason='评价下架')), result)
            self.assertEqual(self.data(decide(self.reviewer, original['id'])), approved)
            self.assertEqual(decide(self.reviewer, original['id'], request_id='approve-again').status_code, 409)
            self.assertEqual(self.displayed(self.a, HOST_A), [])
            self.assertEqual(self.reviewer.get(f'{QUEUE}{original["id"]}/').status_code, 404)
            self.assertEqual(self.reviewer.get(f'{QUEUE}{rejected["id"]}/').status_code, 404)
            self.assertEqual(self.data(submit(self.buyer, 'approve-submission')), original)
        guarded = tuple(model._meta.db_table for model in (Order, OrderStatusLog, Evaluation, AfterSale, Wallet, Transaction))
        writes = [
            item['sql'] for item in captured
            if item['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
        ]
        self.assertFalse([sql for sql in writes if any(table in sql for table in guarded)])
        with store_context(self.a):
            audit = AdminAuditLog.objects.get(resource='provider-feed-evaluation-approve')
            self.assertEqual(audit.request_body['grant_version'], 1)
            self.assertEqual(audit.request_body['after']['rule_version'], version)
            self.assertNotIn(original['content'], str(audit.request_body))

    def test_missing_and_changed_rules_are_checked_at_approval(self):
        self.publish_rules(evaluations=False)
        allowed = self.data(submit(self.buyer, 'first-text', content='接受的样本文字'))
        blocked = self.data(submit(self.buyer, 'second-text', content='新版拦截样本'))
        self.assertIsNone(allowed['rule_version'])
        self.data(change_grant(self.first))
        response = decide(self.reviewer, allowed['id'])
        self.assertEqual(response.status_code, 503)
        self.assertIn('动态评价', response.data['msg'])
        self.assertEqual(self.displayed(self.a, HOST_A), [])
        self.assertEqual(self.data(self.reviewer.get(f'{QUEUE}{allowed["id"]}/'))['status'], 'PENDING_REVIEW')

        version = self.publish_rules(extra_term='新版拦截样本')
        approved = self.data(decide(self.reviewer, allowed['id']))
        self.assertEqual(approved['rule_version'], version)
        self.assertEqual(decide(self.reviewer, blocked['id'], request_id='blocked-new-version').status_code, 400)
        self.assertEqual(self.data(self.reviewer.get(f'{QUEUE}{blocked["id"]}/'))['status'], 'PENDING_REVIEW')
        self.publish_rules(extra_term='接受的样本文字')
        self.assertEqual(self.data(decide(self.reviewer, allowed['id'])), approved)
        self.assertEqual([row['id'] for row in self.displayed(self.a, HOST_A)], [allowed['id']])
        with store_context(self.a):
            ProviderFeedEvaluation.objects.filter(pk=allowed['id']).update(content='凭证不对应的文字')
        self.assertEqual(self.displayed(self.a, HOST_A), [])

    def test_blacklist_and_buyer_cycle_close_the_existing_projection(self):
        self.publish_rules()
        evaluation_id = self.data(submit(self.buyer))['id']
        self.data(change_grant(self.first))
        self.data(decide(self.reviewer, evaluation_id))
        with store_context(self.a):
            reviewer = ClubAccount.objects.get(pk=REVIEWER)
            ban = apply_ban(ClubAccount.objects.get(pk=BOSS), '提交人封禁', operator_account=reviewer)
        self.assertEqual(self.displayed(self.a, HOST_A), [])
        with store_context(self.a):
            lift_ban(ban, lifted_by_account=reviewer)
        self.assertEqual([row['id'] for row in self.displayed(self.a, HOST_A)], [evaluation_id])

        with store_context(self.a):
            author_ban = apply_ban(ClubAccount.objects.get(pk=AUTHOR), '作者封禁', operator_account=reviewer)
        reader = _client(self.a, HOST_A, OTHER_BOSS)
        self.assertEqual(reader.get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, 404)
        with store_context(self.a):
            lift_ban(author_ban, lifted_by_account=reviewer)
            ClubAccount.objects.filter(pk=BOSS).update(business_cycle=F('business_cycle') + 1)
        self.assertEqual(self.displayed(self.a, HOST_A), [])
        with store_context(self.a):
            apply_ban(ClubAccount.objects.get(pk=OTHER_BOSS), '读者封禁', operator_account=reviewer)
        self.assertIn(reader.get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, (401, 403))

    def test_republishing_the_same_draft_does_not_move_its_evaluations(self):
        self.publish_rules()
        self.data(change_grant(self.first))
        self.data(change_grant(self.first, endpoint=f'{ADMIN}grants/{REVIEWER}/', request_id='post-grant'))
        approved_id = self.data(submit(self.buyer))['id']
        pending_id = self.data(submit(self.buyer, 'another-evaluation'))['id']
        self.data(decide(self.reviewer, approved_id))
        with store_context(self.a):
            draft = ProviderFeedDraft.objects.get(current_publication_id=PUBLICATION)
            ProviderFeedDraft.objects.filter(pk=draft.pk).update(text='甲店原帖的新版', version=2)
        author = _client(self.a, HOST_A, AUTHOR)
        review = self.data(author.post(f'/api/club/provider-feed/drafts/{draft.pk}/review-requests/', {
            'draft_version': 2, 'client_request_id': 'post-version-two',
        }, format='json'))
        url = f'{ADMIN}review-requests/{review["id"]}/'
        approval = self.data(self.reviewer.post(url + 'approve/', {
            'draft_version': 2, 'client_request_id': 'approve-post-version-two',
        }, format='json'))
        publication = self.data(self.reviewer.post(url + 'publish/', {
            'draft_version': 2, 'approval_id': approval['decision_id'], 'client_request_id': 'publish-version-two',
        }, format='json'))
        reader = _client(self.a, HOST_A, OTHER_BOSS)
        self.assertEqual(reader.get(f'{POSTS_URL}{PUBLICATION}/evaluations/').status_code, 404)
        self.assertEqual(self.displayed(self.a, HOST_A, publication=publication['publication_id']), [])
        self.assertEqual(decide(self.reviewer, pending_id, request_id='approve-old-version').status_code, 404)
        with store_context(self.a):
            self.assertEqual(set(ProviderFeedEvaluation.objects.values_list('publication_id', flat=True)), {PUBLICATION})
        self.assertEqual(author.delete(f'/api/club/provider-feed/drafts/{draft.pk}/').status_code, 200)
        self.assertEqual(reader.get(f'{POSTS_URL}{publication["publication_id"]}/evaluations/').status_code, 404)

    def test_audit_failure_rolls_back_approval_and_allows_original_retry(self):
        self.publish_rules()
        self.data(change_grant(self.first))
        evaluation_id = self.data(submit(self.buyer))['id']
        with patch.object(AdminAuditLog.objects, 'create', side_effect=DatabaseError('test audit failure')):
            self.assertEqual(decide(self.reviewer, evaluation_id).status_code, 503)
        with store_context(self.a):
            self.assertFalse(ProviderFeedEvaluationAction.objects.filter(client_request_id='review').exists())
            self.assertIsNone(ProviderFeedEvaluation.objects.get(pk=evaluation_id).decision_id)
        self.assertEqual(self.displayed(self.a, HOST_A), [])
        self.data(decide(self.reviewer, evaluation_id))


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections
            and connections['store_a'].vendor == 'mysql', 'Requires an isolated TestMulti MySQL store')
@override_settings(PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ALLOWED_HOSTS=[HOST_A, ADMIN_HOST])
class ProviderFeedEvaluationReviewMySQLTests(ReviewAssertions, TransactionTestCase):
    databases = {'default', 'store_a'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.store = setup_store('evaluation-review-a', 'store_a', HOST_A, 'a')
        self.platform = platform_admin()
        self.publish_rules()
        self.first = _client(self.store, ADMIN_HOST, FIRST)
        self.reviewer = _client(self.store, ADMIN_HOST, REVIEWER)
        self.data(change_grant(self.first))
        self.evaluation_id = self.data(submit(_client(self.store, HOST_A)))['id']

    def test_waiting_approval_rechecks_the_revoked_grant(self):
        def approve():
            try:
                return decide(self.reviewer, self.evaluation_id)
            finally:
                connections.close_all()

        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.data(change_grant(self.first, 'revoke', request_id='revoke-first', version=1))
                pending = pool.submit(approve)
                deadline = monotonic() + 5
                observer = connections[self.store.database_alias]
                while monotonic() < deadline and not pending.done():
                    if mysql_locking_sessions(observer, ClubAccount._meta.db_table):
                        break
                    sleep(0.025)
                else:
                    self.fail('评价审核没有等待员工账号锁')
            result = pending.result(timeout=10)
            self.assertEqual(result.status_code, 403, result.content)
            self.assertIsNone(ProviderFeedEvaluation.objects.get(pk=self.evaluation_id).decision_id)
            self.assertFalse(ProviderFeedEvaluationAction.objects.filter(evaluation_id=self.evaluation_id).exists())
        self.assertEqual(self.displayed(self.store, HOST_A), [])
