"""Two real clients evaluate the same fulfilled order at the same time."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from uuid import uuid4
from io import StringIO

from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import override_settings
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Evaluation, Order
from wallet.models import ProviderReport, Transaction
from orders.tests import test_dispatch_real_workflow as workflow
from orders.tests.factories import make_provider
from users.models import EscortProfile


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ORDER_SETTLEMENT_MODE='COMPLETION',
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
@skipUnless(connection.vendor == 'mysql', 'Requires real MySQL row locking')
class EvaluationConcurrentWorkflowTest(APITransactionTestCase):
    setUp = workflow.DispatchRealWorkflowTest.setUp
    quote = workflow.DispatchRealWorkflowTest.quote
    payload = workflow.DispatchRealWorkflowTest.payload

    def fulfill_order(self, provider=None):
        provider = provider or make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        account = get_or_create_account_for_legacy_user(provider)
        EscortProfile.objects.filter(user=provider).update(account=account)
        boss_token, _ = issue_account_tokens(self.boss_account)
        boss_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + boss_token)
        created = boss_client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
            'provider_id': account.pk, 'client_request_id': str(uuid4()),
        }, format='json')
        self.assertEqual(created.data['code'], 0, created.data)
        order = Order.objects.get(pk=created.data['data']['id'])
        self.assertEqual(order.settlement_mode, 'COMPLETION')
        premature = self.client.post(f'/api/admin/orders/{order.pk}/complete/', {}, format='json')
        self.assertNotEqual(premature.data['code'], 0, premature.data)
        for action in ('start', 'complete'):
            response = self.client.post(f'/api/admin/orders/{order.pk}/{action}/', {}, format='json')
            self.assertEqual(response.data['code'], 0, response.data)
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        self.assertTrue(ProviderReport.objects.filter(order=order, provider=provider).exists())
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        return order

    def test_two_boss_clients_create_only_one_review_after_real_fulfillment(self):
        order = self.fulfill_order()
        token, _ = issue_account_tokens(self.boss_account)
        barrier = Barrier(2)

        def submit(content):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                barrier.wait(timeout=10)
                response = client.post('/api/orders/evaluate/', {
                    'order_id': order.pk, 'score': 4, 'skill_score': 4, 'attitude_score': 4,
                    'communication_score': 4, 'content': content,
                }, format='json')
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, content) for content in ('第一份评价', '第二份评价')]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(sorted(result['code'] for _, result in results), [0, 400], results)
        self.assertTrue(all(status < 500 for status, _ in results), results)
        self.assertEqual(Evaluation.objects.filter(order=order).count(), 1)
        order.provider.escort_profile.refresh_from_db()
        self.assertEqual(order.provider.escort_profile.rating_count, 1)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        self.assertEqual(self.client.get(f'/api/orders/orders/{order.pk}/').data['data']['evaluation']['score'], 4)

    def test_two_orders_for_same_provider_refresh_one_accurate_summary(self):
        first = self.fulfill_order()
        second = self.fulfill_order(provider=first.provider)
        token, _ = issue_account_tokens(self.boss_account)
        barrier = Barrier(2)

        def submit(order_id, score):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                barrier.wait(timeout=10)
                return client.post('/api/orders/evaluate/', {
                    'order_id': order_id, 'score': score, 'skill_score': score,
                    'attitude_score': score, 'communication_score': score,
                }, format='json').data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, first.pk, 5), pool.submit(submit, second.pk, 1)]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual([result['code'] for result in results], [0, 0], results)
        profile = first.provider.escort_profile
        profile.refresh_from_db()
        self.assertEqual((profile.rating_count, float(profile.rating_avg)), (2, 3.0))
        provider_token, _ = issue_account_tokens(first.provider_account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + provider_token)
        actual = self.client.get('/api/orders/evaluations/mine/').data['data']
        self.assertEqual((actual['total'], actual['avg_score']), (2, 3.0))

    def test_rating_repair_and_new_review_serialize_on_profile(self):
        first = self.fulfill_order()
        second = self.fulfill_order(provider=first.provider)
        token, _ = issue_account_tokens(self.boss_account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        initial = self.client.post('/api/orders/evaluate/', {'order_id': first.pk, 'score': 4, 'skill_score': 4, 'attitude_score': 4, 'communication_score': 4}, format='json')
        self.assertEqual(initial.data['code'], 0, initial.data)
        profile = first.provider.escort_profile
        type(profile).objects.filter(pk=profile.pk).update(rating_avg=3)
        barrier = Barrier(2)

        def repair():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                output = StringIO()
                call_command('audit_escort_ratings', '--repair-averages', stdout=output)
                return output.getvalue()
            finally:
                close_old_connections()

        def submit():
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                barrier.wait(timeout=10)
                return client.post('/api/orders/evaluate/', {
                    'order_id': second.pk, 'score': 1, 'skill_score': 1,
                    'attitude_score': 1, 'communication_score': 1,
                }, format='json').data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            repair_future, review_future = pool.submit(repair), pool.submit(submit)
            self.assertIn('scanned=', repair_future.result(timeout=30))
            self.assertEqual(review_future.result(timeout=30)['code'], 0)
        profile.refresh_from_db()
        self.assertEqual((profile.rating_count, float(profile.rating_avg)), (2, 2.5))
