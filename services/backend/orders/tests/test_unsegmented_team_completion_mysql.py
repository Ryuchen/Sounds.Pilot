from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.db import close_old_connections, connection, connections
from django.test import override_settings
from rest_framework.test import APITransactionTestCase, APIClient

from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderOriginalAttribution, OrderProviderCompletionFact
from orders.provider_ranking import capture_team_completion
from orders.tests import test_provider_completion_ranking as ranking_fixture
from orders.tests.test_staff_team_dispatch import screenshot


@override_settings(ORIGINAL_ATTRIBUTION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class UnsegmentedTeamCompletionMySQLTest(APITransactionTestCase):
    auth = ranking_fixture.ProviderCompletionRankingTest.auth
    create_specified = ranking_fixture.ProviderCompletionRankingTest.create_specified
    setUp = ranking_fixture.ProviderCompletionRankingTest.setUp

    def test_two_submissions_wait_on_order_row_and_keep_one_personal_fact(self):
        if connection.vendor != 'mysql':
            self.skipTest('requires isolated MySQL order-row locking')
        with connection.cursor() as cursor:
            cursor.execute('SELECT DATABASE()')
            database = cursor.fetchone()[0]
        self.assertTrue(database.startswith('test_pilot_test_'), database)

        order = self.create_specified(self.providers[:2])
        for provider in self.providers[:2]:
            self.auth(provider)
            response = self.client.post(f'/api/orders/orders/{order.pk}/start/',
                                        {'entry_image': screenshot()}, format='multipart')
            self.assertEqual(response.data['code'], 0, response.data)

        order.refresh_from_db()
        self.assertEqual((order.status, order.escort_mode, order.requires_boss_selection),
                         (Order.Status.IN_SERVICE, Order.EscortMode.DOUBLE, True))
        self.assertFalse(OrderOriginalAttribution.objects.filter(order=order).exists())
        account = self.accounts[self.providers[0].pk]
        token = issue_account_tokens(account)[0]
        first_capturing = Event()
        second_attempting_lock = Event()
        release_first = Event()
        second_capturing = Event()
        evidence = []

        def observe_capture(locked_order, actor, image, *, at):
            if not first_capturing.is_set():
                evidence.append(image)
                first_capturing.set()
                if not release_first.wait(10):
                    raise AssertionError('first request was never released')
            else:
                second_capturing.set()
            return capture_team_completion(locked_order, actor, image, at=at)

        def post(second=False):
            def observe_order_lock(execute, sql, params, many, context):
                if second and 'FROM ' + connection.ops.quote_name(Order._meta.db_table) in sql and 'FOR UPDATE' in sql:
                    second_attempting_lock.set()
                return execute(sql, params, many, context)
            close_old_connections()
            try:
                with connections['default'].execute_wrapper(observe_order_lock):
                    client = APIClient(HTTP_AUTHORIZATION='Bearer ' + token)
                    # No idempotency key: exercise the team handler's row lock.
                    response = client.post(f'/api/orders/orders/{order.pk}/complete/',
                                           {'completion_image': screenshot()}, format='multipart')
                    return response.status_code, response.data
            finally:
                connections.close_all()

        with patch('orders.provider_ranking.capture_team_completion', side_effect=observe_capture):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(post)
                try:
                    self.assertTrue(first_capturing.wait(10), 'first capture did not begin')
                    second = pool.submit(post, True)
                    self.assertTrue(second_attempting_lock.wait(10), 'second request did not reach SELECT FOR UPDATE')
                    self.assertFalse(second_capturing.wait(.25), 'second request reached write while first held order lock')
                finally:
                    release_first.set()
                results = [request.result(timeout=15) for request in (first, second)]

        self.assertEqual([(status, body['code']) for status, body in results], [(200, 0), (200, 0)], results)
        self.assertTrue(second_capturing.is_set(), 'second request did not execute real writer')
        facts = OrderProviderCompletionFact.objects.filter(order=order, provider_account=account, segment__isnull=True)
        self.assertEqual(facts.count(), 1)
        self.assertEqual(facts.get().evidence, evidence[0])
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.IN_SERVICE)
