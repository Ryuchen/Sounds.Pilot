from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from time import monotonic, sleep
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.db.models import F
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from common.compliance import BUILTIN_RULES_V1, PROVIDER_FEED_EVALUATION_TEXT, PROVIDER_FEED_TEXT, rules_sha256
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.ban_utils import apply_ban
from orders.models import (
    AfterSale, Evaluation, Order, OrderOriginalAttribution, OrderParticipationSegment,
    OrderProvider, OrderWorkStint, ServiceCategory, ServiceItem,
)
from orders.state_machine import transition
from stores.context import store_context
from stores.db import transaction
from stores.models import ComplianceRuleState, ComplianceRuleVersion, PlatformAccount, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from wallet.models import Transaction, Wallet

from .models import ProviderFeedDraft, ProviderFeedEvaluation, ProviderFeedFavorite
from .provider_feed_moderation import _take_down
from .test_provider_feed_favorites import (
    AUTHOR, BOSS, OTHER_BOSS, PUBLICATION, REVIEWER, _client, _publication, _store,
)


HOST_A = 'evaluation-a.test'
HOST_B = 'evaluation-b.test'
RULES_URL = '/api/admin/platform/compliance-rules'
POSTS_URL = '/api/club/provider-feed/publications/'
ORDER = 8401


def make_order(store, pk, *, buyer_id=BOSS, provider_id=AUTHOR, finish=True, gift=False):
    with store_context(store):
        buyer = ClubAccount.objects.get(pk=buyer_id)
        provider = ClubAccount.objects.get(pk=provider_id)
        category, _ = ServiceCategory.objects.get_or_create(
            name='动态评价礼物夹具' if gift else '动态评价服务夹具', defaults={'is_gift': gift},
        )
        service = ServiceItem.objects.create(name=category.name, price=100, service_category=category)
        order = Order.objects.create(
            pk=pk, service=service, customer_account=buyer, provider_account=provider,
            amount=100, original_amount=100, status=Order.Status.IN_SERVICE,
            in_service_at=timezone.now(), payment_status=Order.PaymentStatus.PAID,
        )
        OrderProvider.objects.create(
            order=order, provider_account=provider, provider_business_cycle=provider.business_cycle,
        )
        if finish:
            # Exercise the normal completion log; this synthetic source needs no settlement.
            transition(order.pk, Order.Status.COMPLETED, operator_account=provider)


def submit(client, request_id='original', *, order_id=ORDER, publication_id=PUBLICATION, content='配合很顺利'):
    return client.post(f'{POSTS_URL}{publication_id}/evaluations/', {
        'order_id': order_id, 'content': content, 'client_request_id': request_id,
    }, format='json')


@override_settings(ISOLATED_CONTROL_PLANE=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ALLOWED_HOSTS=[HOST_A, HOST_B, 'admin.esports.club'])
class ProviderFeedEvaluationTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.a = _store('evaluation-a', 'store_a', HOST_A)
        cls.b = _store('evaluation-b', 'store_b', HOST_B)
        cls.draft = _publication(cls.a, PUBLICATION, '甲店已发布动态')
        _publication(cls.b, PUBLICATION, '乙店已发布动态')
        make_order(cls.a, ORDER)
        make_order(cls.b, ORDER)
        cls.platform = PlatformAccount.objects.create(
            username='evaluation-test-admin', phone='13800001721', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=cls.platform, role='SUPER_ADMIN', scope_slug='*')

    def publish_rules(self, *, evaluations=True, extra_term=None):
        token, _ = issue_tokens(self.platform, 'SMS', self.platform.phone)
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        rules = list(deepcopy(BUILTIN_RULES_V1))
        common_rule = next(rule for rule in rules if rule['code'] == 'EXTREME_WORD_COMMON')
        common_rule['applies_to'].append(PROVIDER_FEED_TEXT)
        if evaluations:
            common_rule['applies_to'].append(PROVIDER_FEED_EVALUATION_TEXT)
        if extra_term:
            common_rule['terms'].append(extra_term)
        draft = admin.post(RULES_URL, {'rules': rules}, format='json')
        self.assertEqual(draft.status_code, 201, draft.content)
        version = draft.data['data']['version']
        published = admin.post(f'{RULES_URL}/{version}/publish', {}, format='json')
        self.assertEqual(published.status_code, 200, published.content)
        return version

    def receipt(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        data = response.data['data']
        self.assertEqual(data['status'], 'PENDING_REVIEW')
        return data

    def test_same_identities_order_publication_and_original_request_are_store_scoped(self):
        version = self.publish_rules()
        a_client = _client(self.a, HOST_A)
        b_client = _client(self.b, HOST_B)
        make_order(self.a, ORDER + 1)
        with store_context(self.a):
            wallets_before = list(Wallet.objects.order_by('pk').values())
            order_before = Order.objects.values().get(pk=ORDER)
            logs_before = Order.objects.get(pk=ORDER).status_logs.count()
            side_effects_before = [model.objects.count() for model in
                                   (Transaction, Evaluation, AfterSale, ProviderFeedFavorite)]
        first = self.receipt(submit(a_client))
        self.assertEqual(first, self.receipt(submit(a_client)))
        self.assertEqual((first['publication_id'], first['published_version'], first['order_id'],
                          first['rule_version']), (PUBLICATION, 1, ORDER, version))
        second = self.receipt(submit(b_client, content='乙店的服务评价'))
        self.assertEqual(second['content'], '乙店的服务评价')
        self.assertIn(submit(_client(self.a, HOST_B)).status_code, (401, 403))
        self.assertEqual(submit(a_client, content='不同正文').status_code, 409)
        self.assertEqual(submit(a_client, order_id=ORDER + 1).status_code, 409)
        _publication(self.a, PUBLICATION + 1, '另一发布')
        self.assertEqual(submit(a_client, publication_id=PUBLICATION + 1).status_code, 409)

        with store_context(self.a):
            evaluation = ProviderFeedEvaluation.objects.get()
            self.assertEqual(evaluation.buyer_id, BOSS)
            self.assertEqual(evaluation.service_order_id, ORDER)
            self.assertEqual(evaluation.content_sha256, sha256(first['content'].encode()).hexdigest())
            self.assertEqual(len(evaluation.rule_set_sha256), 64)
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), wallets_before)
            self.assertEqual(Order.objects.values().get(pk=ORDER), order_before)
            self.assertEqual(Order.objects.get(pk=ORDER).status_logs.count(), logs_before)
            self.assertEqual([model.objects.count() for model in
                              (Transaction, Evaluation, AfterSale, ProviderFeedFavorite)], side_effects_before)
        with store_context(self.b):
            self.assertEqual(ProviderFeedEvaluation.objects.get().content, '乙店的服务评价')
        pending = a_client.get(f'{POSTS_URL}{PUBLICATION}/evaluations/')
        self.assertEqual(pending.status_code, 200, pending.content)
        self.assertEqual(pending.data['data']['list'], [])
        public = a_client.get(f'{POSTS_URL}{PUBLICATION}/')
        self.assertEqual(public.status_code, 200)
        self.assertNotContains(public, first['content'])

    def test_requires_the_buyers_real_completed_service_with_the_author(self):
        self.publish_rules()
        client = _client(self.a, HOST_A)
        self.assertEqual(submit(_client(self.a, HOST_A, OTHER_BOSS)).status_code, 404)
        for actor in (AUTHOR, REVIEWER):
            self.assertEqual(submit(_client(self.a, HOST_A, actor)).status_code, 403)
        self.assertIn(submit(APIClient(HTTP_HOST=HOST_A)).status_code, (401, 403))
        make_order(self.a, ORDER + 1, finish=False)
        self.assertEqual(submit(client, order_id=ORDER + 1).status_code, 404)
        with store_context(self.a):
            Order.objects.filter(pk=ORDER + 1).update(status=Order.Status.COMPLETED, completed_at=timezone.now())
        self.assertEqual(submit(client, order_id=ORDER + 1).status_code, 404)
        make_order(self.a, ORDER + 2, gift=True)
        self.assertEqual(submit(client, order_id=ORDER + 2).status_code, 404)

        with store_context(self.a):
            another = ClubAccount.objects.create_account(
                username='evaluation-other-provider', account_no='PILOT008407', account_type='PROVIDER',
            )
        make_order(self.a, ORDER + 3, provider_id=another.pk)
        self.assertEqual(submit(client, order_id=ORDER + 3).status_code, 404)
        with store_context(self.a):
            OrderProvider.objects.filter(order_id=ORDER).update(released_at=timezone.now())
        self.assertEqual(submit(client).status_code, 404)
        with store_context(self.a):
            seat = OrderProvider.objects.filter(order_id=ORDER)
            seat.update(released_at=None, provider_business_cycle=None)
        self.assertEqual(submit(client).status_code, 404)
        with store_context(self.a):
            self.assertFalse(ProviderFeedEvaluation.objects.exists())

    def test_recorded_participation_requires_the_authors_actual_entry_and_cycle(self):
        self.publish_rules()
        client = _client(self.a, HOST_A)
        with store_context(self.a):
            order = Order.objects.get(pk=ORDER)
            stint = OrderWorkStint.objects.create(order=order, account_id=AUTHOR)
        self.assertEqual(submit(client).status_code, 404)
        with store_context(self.a):
            OrderWorkStint.objects.filter(pk=stint.pk).update(started_at=order.in_service_at)
        self.receipt(submit(client))

        with store_context(self.a):
            attribution = OrderOriginalAttribution.objects.create(
                order=order, original_amount=100, status='ACTIVE',
            )
            segment = OrderParticipationSegment.objects.create(
                attribution=attribution, provider_account_id=AUTHOR, provider_business_cycle=2,
                slot=1, original_share=100, accepted_at=order.in_service_at, started_at=order.in_service_at,
            )
        self.assertEqual(submit(client, 'with-segment').status_code, 404)
        with store_context(self.a):
            OrderParticipationSegment.objects.filter(pk=segment.pk).update(provider_business_cycle=1)
        self.receipt(submit(client, 'with-segment'))

    def test_expired_buyer_session_reentry_and_old_author_service_cycle(self):
        self.publish_rules()
        old_buyer = _client(self.a, HOST_A)
        self.receipt(submit(old_buyer))
        with store_context(self.a):
            ClubAccount.objects.filter(pk=BOSS).update(business_cycle=F('business_cycle') + 1,
                                                       license_membership_active=False)
        self.assertIn(submit(old_buyer).status_code, (401, 403))
        with store_context(self.a):
            ClubAccount.objects.filter(pk=BOSS).update(license_membership_active=True)
        buyer = _client(self.a, HOST_A)
        self.assertEqual(submit(buyer).status_code, 404)
        make_order(self.a, ORDER + 1)
        self.assertEqual(submit(buyer, order_id=ORDER + 1).status_code, 409)
        self.receipt(submit(buyer, 'new-buyer-cycle', order_id=ORDER + 1))
        with store_context(self.a):
            ClubAccount.objects.filter(pk=AUTHOR).update(business_cycle=F('business_cycle') + 1,
                                                         license_membership_active=False)
        self.assertEqual(submit(buyer, 'new-buyer-cycle', order_id=ORDER + 1).status_code, 404)
        with store_context(self.a):
            ClubAccount.objects.filter(pk=AUTHOR).update(license_membership_active=True)
        self.assertEqual(submit(buyer, 'new-buyer-cycle', order_id=ORDER + 1).status_code, 404)
        _publication(self.a, PUBLICATION + 1, '作者新周期重发')
        self.assertEqual(submit(buyer, 'new-author-cycle', order_id=ORDER + 1,
                                publication_id=PUBLICATION + 1).status_code, 404)
        make_order(self.a, ORDER + 2)
        self.receipt(submit(buyer, 'new-author-cycle', order_id=ORDER + 2, publication_id=PUBLICATION + 1))

    def test_withdrawal_takedown_and_blacklist_hide_old_receipts(self):
        self.publish_rules()
        a_client = _client(self.a, HOST_A)
        b_client = _client(self.b, HOST_B)
        self.receipt(submit(a_client))
        self.receipt(submit(b_client))
        withdrawn = _client(self.a, HOST_A, AUTHOR).delete(f'/api/club/provider-feed/drafts/{self.draft}/')
        self.assertEqual(withdrawn.status_code, 200, withdrawn.content)
        self.assertEqual(submit(a_client).status_code, 404)
        self.assertEqual(submit(a_client, 'after-withdraw').status_code, 404)

        with store_context(self.b), transaction.atomic():
            _take_down(PUBLICATION, 1, '已下架')
        self.assertEqual(submit(b_client).status_code, 404)
        self.assertEqual(submit(b_client, 'after-takedown').status_code, 404)
        _publication(self.b, PUBLICATION + 1, '下架后发另一条')
        self.receipt(submit(b_client, 'second', publication_id=PUBLICATION + 1))
        with store_context(self.b):
            apply_ban(ClubAccount.objects.get(pk=AUTHOR), '作者封禁',
                      operator_account=ClubAccount.objects.get(pk=REVIEWER))
        self.assertEqual(submit(b_client, 'second', publication_id=PUBLICATION + 1).status_code, 404)
        with store_context(self.b):
            self.assertEqual(ProviderFeedEvaluation.objects.count(), 2)
        with store_context(self.a):
            self.assertEqual(ProviderFeedEvaluation.objects.count(), 1)

    def test_explicit_rules_check_the_evaluation_and_replay_retains_original_evidence(self):
        self.publish_rules(evaluations=False, extra_term='仅测试的禁用词')
        client = _client(self.a, HOST_A)
        unchecked = self.receipt(submit(client, content='仅测试的禁用词'))
        self.assertIsNone(unchecked['rule_version'])
        version = self.publish_rules(evaluations=True)
        checked = self.receipt(submit(client, 'checked', content='另一个样本文字'))
        self.assertEqual(checked['rule_version'], version)
        self.publish_rules(evaluations=True, extra_term='另一个样本文字')
        self.assertEqual(checked, self.receipt(submit(client, 'checked', content='另一个样本文字')))
        denied = submit(client, 'blocked', content='另一个样本文字')
        self.assertEqual(denied.status_code, 400, denied.content)
        with store_context(self.a):
            self.assertEqual(ProviderFeedEvaluation.objects.count(), 2)
            self.assertFalse(ProviderFeedEvaluation.objects.filter(client_request_id='blocked').exists())



@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections
            and connections['store_a'].vendor == 'mysql', 'Requires an isolated TestMulti MySQL store')
@override_settings(ALLOWED_HOSTS=[HOST_A], LEGACY_FORCE_AUTH_COMPAT=False)
class ProviderFeedEvaluationMySQLTests(TransactionTestCase):
    databases = {'default', 'store_a'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        rules, _ = ComplianceRuleVersion.objects.get_or_create(version=1, defaults={
            'status': ComplianceRuleVersion.Status.PUBLISHED, 'rules': list(BUILTIN_RULES_V1),
            'rules_sha256': rules_sha256(BUILTIN_RULES_V1), 'published_at': timezone.now(),
        })
        ComplianceRuleState.objects.get_or_create(pk=1, defaults={'current_version': rules})
        self.store = _store('evaluation-a', 'store_a', HOST_A)
        self.draft_id = _publication(self.store, PUBLICATION, '并发评价动态')
        make_order(self.store, ORDER)

    def wait_for_write(self, pool, model, pk):
        def attempt():
            try:
                return submit(_client(self.store, HOST_A))
            finally:
                connections.close_all()

        pending = pool.submit(attempt)
        observer = connections[self.store.database_alias]
        deadline = monotonic() + 5
        while monotonic() < deadline and not pending.done():
            if mysql_locking_sessions(observer, model._meta.db_table, row_id=pk):
                return pending
            sleep(0.025)
        if pending.done():
            self.fail(f'Expected the evaluation to wait, got HTTP {pending.result().status_code}')
        self.fail(f'No evaluation waited for the {model._meta.db_table} row {pk}')

    def test_waiting_on_the_order_returns_the_original_receipt(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first = submit(_client(self.store, HOST_A))
                self.assertEqual(first.status_code, 200, first.content)
                pending = self.wait_for_write(pool, Order, ORDER)
            result = pending.result(timeout=10)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.data, first.data)
            self.assertEqual(ProviderFeedEvaluation.objects.count(), 1)

    def test_takedown_holding_the_draft_blocks_a_waiting_submission(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                _take_down(PUBLICATION, 1, '并发测试下架')
                pending = self.wait_for_write(pool, ProviderFeedDraft, self.draft_id)
            self.assertEqual(pending.result(timeout=10).status_code, 404)
            self.assertFalse(ProviderFeedEvaluation.objects.exists())
