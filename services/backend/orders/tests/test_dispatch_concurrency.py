"""两个独立请求争抢陪玩最后一个名额的 MySQL 行锁验证。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import close_old_connections
from django.test import override_settings, skipUnlessDBFeature
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.capacity_config import save_capacity
from console.grab_config import save_grab_window
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.services import count_active_orders
from orders.tests.factories import make_provider, make_service, make_user, make_wallet
from users.models import EscortProfile
from wallet.models import Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
@skipUnlessDBFeature('has_select_for_update')
class DispatchConcurrencyTest(APITransactionTestCase):
    def setUp(self):
        ClubOperationConfig.objects.get_or_create(pk=1)
        save_capacity(1, 0, lambda *args: None)
        save_grab_window(30, 0, lambda *args: None)
        self.provider = make_provider(deposit_mode='EARNINGS', deposit_paid=40000)
        self.provider_account = get_or_create_account_for_legacy_user(self.provider)
        EscortProfile.objects.filter(user=self.provider).update(account=self.provider_account)
        self.service = make_service(price=10000, billing_provider_count=1)
        self.bosses = []
        self.accounts = []
        for index in range(2):
            user = make_user()
            account = get_or_create_account_for_legacy_user(user)
            make_wallet(user, balance=100000)
            Wallet.objects.filter(user=user).update(account=account)
            PointFundingLot.objects.create(account=account, source_key=f'dispatch-race-principal-{index}',
                                           kind=PointFundingLot.Kind.PREPAID, remaining=100000)
            self.bosses.append(user)
            self.accounts.append(account)

    def create_once(self, token, request_key):
        close_old_connections()
        try:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
            return client.post('/api/orders/create/', {
                'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
                'provider_id': self.provider_account.pk, 'client_request_id': request_key,
            }, format='json').data
        finally:
            close_old_connections()

    def race(self, calls):
        barrier = Barrier(len(calls))
        tokens = [issue_account_tokens(account)[0] for account, _ in calls]

        def invoke(index):
            barrier.wait(timeout=10)
            token = tokens[index]
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post('/api/orders/create/', {
                    'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
                    'provider_id': self.provider_account.pk,
                    'client_request_id': calls[index][1],
                }, format='json').data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            return list(pool.map(invoke, range(len(calls))))

    def test_two_buyers_cannot_claim_last_provider_slot(self):
        responses = self.race([(self.accounts[0], 'cap-a'), (self.accounts[1], 'cap-b')])
        self.assertEqual(sum(row.get('code') == 0 for row in responses), 1, responses)
        self.assertEqual(count_active_orders(self.provider_account), 1)
        order = Order.objects.get(provider_account=self.provider_account)
        balances = [Wallet.objects.get(user=user).balance for user in self.bosses]
        self.assertEqual(sorted(balances), sorted([100000 - order.amount, 100000]), (balances, order.amount))
        self.assertEqual(Order.objects.count(), 1)

    def test_same_buyer_two_devices_cannot_oversell_last_slot(self):
        responses = self.race([(self.accounts[0], 'same-dev-a'), (self.accounts[0], 'same-dev-b')])
        self.assertEqual(sum(row.get('code') == 0 for row in responses), 1, responses)
        self.assertEqual(count_active_orders(self.provider_account), 1)
        order = Order.objects.get(provider_account=self.provider_account)
        self.assertEqual(Wallet.objects.get(user=self.bosses[0]).balance, 100000 - order.amount)
        self.assertEqual(Order.objects.count(), 1)

    def test_same_request_key_racing_creates_only_one_order(self):
        key = f'race-retry-{uuid4().hex[:8]}'
        responses = self.race([(self.accounts[0], key), (self.accounts[0], key)])
        orders = list(Order.objects.filter(provider_account=self.provider_account))
        self.assertEqual(len(orders), 1, responses)
        self.assertEqual(count_active_orders(self.provider_account), 1)
        self.assertEqual(Wallet.objects.get(user=self.bosses[0]).balance, 100000 - orders[0].amount)
        if all(row.get('code') == 0 for row in responses):
            self.assertEqual(responses[0]['data']['id'], responses[1]['data']['id'], responses)

    def test_existing_active_order_blocks_new_capacity_claim_without_debit(self):
        first = self.create_once(issue_account_tokens(self.accounts[0])[0], 'existing-capacity-order')
        self.assertEqual(first.get('code'), 0, first)
        second = self.create_once(issue_account_tokens(self.accounts[1])[0], 'overflow-capacity-order')
        self.assertNotEqual(second.get('code'), 0, second)
        self.assertEqual(count_active_orders(self.provider_account), 1)
        self.assertEqual(Wallet.objects.get(user=self.bosses[1]).balance, 100000)
        self.assertEqual(Order.objects.count(), 1)
