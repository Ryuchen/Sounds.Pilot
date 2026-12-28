"""Provider bans serialize with dispatch; these checks need real row locks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
from threading import Event, current_thread
from unittest.mock import patch

from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.ban_utils import apply_ban
from console.models import AccountBan
from console.views_people import _provider_active_orders
from orders.models import Order, ProviderDispatchLock
from orders.services import ensure_provider_dispatch_locks, lock_provider_dispatch
from orders.tests.factories import make_console_user, make_order, make_provider, make_service, make_user, make_wallet
from users.models import EscortProfile
from wallet.models import Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
@skipUnlessDBFeature('has_select_for_update')
class ProviderBanDispatchRaceTest(TransactionTestCase):
    def setUp(self):
        self.boss = make_user()
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.wallet = make_wallet(self.boss, balance=50000)
        self.provider = make_provider(deposit_paid=40000)
        self.provider_account = get_or_create_account_for_legacy_user(self.provider)
        EscortProfile.objects.filter(user=self.provider).update(account=self.provider_account)
        self.profile = EscortProfile.objects.get(user=self.provider)
        staff = make_console_user(['escort:view', 'user:ban', 'order:view', 'order:dispatch'])
        self.staff_account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = self.staff_account
        staff.admin_membership.save(update_fields=['account'])
        self.staff_token, _ = issue_account_tokens(self.staff_account)
        self.boss_token, _ = issue_account_tokens(self.boss_account)
        from engagement.models import ClubOperationConfig, PointFundingLot
        ClubOperationConfig.objects.get_or_create(pk=1)
        from console.grab_config import save_grab_window
        save_grab_window(30, 0, lambda *args: None)
        PointFundingLot.objects.get_or_create(account=self.boss_account, source_key='ban-race-prepaid',
            defaults={'kind': PointFundingLot.Kind.PREPAID, 'remaining': 50000})
        self.service = make_service(price=10000)
        self.order = make_order(self.boss, service=self.service, customer_account=self.boss_account,
            dispatch_route='STAFF', auto_cancel_at=timezone.now() + timedelta(minutes=5))
        self.assertFalse(ProviderDispatchLock.objects.exists())

    def post(self, token, path, data):
        close_old_connections()
        try:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
            response = client.post(path, data, format='json')
            return response.status_code, response.data
        finally:
            close_old_connections()

    def ban(self):
        return self.post(self.staff_token, f'/api/admin/escorts/{self.profile.pk}/ban/', {'reason': '并发验收'})

    def assign(self):
        return self.post(self.staff_token, f'/api/admin/orders/{self.order.pk}/assign/',
                         {'provider_id': self.provider_account.pk})

    def test_checkout_wins_non_forced_ban_rechecks_active_orders(self):
        from orders.services import count_capacity_orders as real_count_capacity
        checked, release, ban_checked = Event(), Event(), Event()
        state = threading.local()

        def observe_provider_lock(ids):
            result = lock_provider_dispatch(ids)
            state.holding = True
            return result

        def hold_capacity(*args, **kwargs):
            result = real_count_capacity(*args, **kwargs)
            if getattr(state, 'holding', False):
                checked.set()
                if not release.wait(15):
                    raise AssertionError('Checkout lock was not released')
            return result

        def observe_ban(account):
            ban_checked.set()
            return _provider_active_orders(account)

        with patch('orders.views.lock_provider_dispatch', side_effect=observe_provider_lock), \
             patch('orders.views.count_capacity_orders', side_effect=hold_capacity), \
             patch('console.views_people._provider_active_orders', side_effect=observe_ban), \
             patch('orders.views.notify_order_update'), patch('orders.views._push_message_safe'), \
             ThreadPoolExecutor(max_workers=2) as workers:
            def checkout():
                state.holding = False
                return self.post(self.boss_token, '/api/orders/create/', {
                    'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
                    'provider_id': self.provider_account.pk, 'client_request_id': 'ban-checkout-wins',
                })

            purchase = workers.submit(checkout)
            try:
                self.assertTrue(checked.wait(10), 'Checkout did not hold the capacity lock')
                self.assertTrue(ProviderDispatchLock.objects.filter(account=self.provider_account).exists())
                ban = workers.submit(self.ban)
                self.assertFalse(ban_checked.wait(1), 'Ban checked active orders before taking provider lock')
            finally:
                release.set()
            _, purchase_data = purchase.result(timeout=15)
            ban_status, ban_data = ban.result(timeout=15)

        self.assertEqual(purchase_data.get('code'), 0, purchase_data)
        self.assertEqual((ban_status, ban_data.get('code')), (409, 409), ban_data)
        self.provider_account.refresh_from_db()
        self.assertTrue(self.provider_account.can_login)
        self.assertFalse(AccountBan.objects.filter(account=self.provider_account, status='ACTIVE').exists())
        self.assertEqual(Order.objects.filter(provider_account=self.provider_account, status='GRABBED').count(), 1)

    def test_ban_wins_checkout_rechecks_fresh_account(self):
        from orders.services import lock_provider_dispatch as real_lock
        ban_locked, release_ban, checkout_attempted = Event(), Event(), Event()
        state = threading.local()

        def hold_ban_active_orders(account):
            ban_locked.set()
            if not release_ban.wait(15):
                raise AssertionError('Ban lock was not released')
            return _provider_active_orders(account)

        def observe_checkout_lock(ids):
            if state.is_checkout:
                checkout_attempted.set()
            return real_lock(ids)

        with patch('console.views_people._provider_active_orders', side_effect=hold_ban_active_orders), \
             patch('orders.views.lock_provider_dispatch', side_effect=observe_checkout_lock), \
             patch('orders.views.notify_order_update'), patch('orders.views._push_message_safe'), \
             ThreadPoolExecutor(max_workers=2) as workers:
            ban = workers.submit(self.ban)
            try:
                self.assertTrue(ban_locked.wait(10), 'Ban did not hold the capacity lock')

                def checkout():
                    state.is_checkout = True
                    return self.post(self.boss_token, '/api/orders/create/', {
                        'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
                        'provider_id': self.provider_account.pk, 'client_request_id': 'ban-checkout-lose',
                    })

                purchase = workers.submit(checkout)
                self.assertTrue(checkout_attempted.wait(10), 'Checkout did not attempt the provider lock')
            finally:
                release_ban.set()
            ban_status, ban_data = ban.result(timeout=15)
            _, purchase_data = purchase.result(timeout=15)

        self.assertEqual((ban_status, ban_data.get('code')), (200, 0), ban_data)
        self.assertNotEqual(purchase_data.get('code'), 0, purchase_data)
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 50000)
        self.assertFalse(Transaction.objects.filter(wallet_id=self.wallet.pk, tx_type='PAY').exists())
        self.assertFalse(Order.objects.filter(provider_account=self.provider_account, status='GRABBED').exists())

    def test_ban_after_order_serializer_before_dispatch_does_not_debit_wallet(self):
        checked, release = Event(), Event()

        def before_provider_lock(ids):
            if current_thread().name == 'boss-checkout':
                checked.set()
                if not release.wait(15):
                    raise AssertionError('Checkout lock was not released')
            return lock_provider_dispatch(ids)

        def checkout():
            current_thread().name = 'boss-checkout'
            return self.post(self.boss_token, '/api/orders/create/', {
                'service_id': self.service.pk, 'provider_id': self.provider_account.pk,
                'client_request_id': 'ban-race-checkout',
            })

        with patch('orders.views.lock_provider_dispatch', side_effect=before_provider_lock), \
             patch('orders.views.notify_order_update'), patch('orders.views._schedule_auto_cancel'), \
             ThreadPoolExecutor(max_workers=2) as workers:
            purchase = workers.submit(checkout)
            try:
                self.assertTrue(checked.wait(10), 'Checkout did not reach the provider lock')
                ban_status, ban_data = workers.submit(self.ban).result(timeout=15)
                self.assertEqual((ban_status, ban_data.get('code')), (200, 0), ban_data)
            finally:
                release.set()
            _, purchase_data = purchase.result(timeout=15)

        self.assertNotEqual(purchase_data.get('code'), 0, purchase_data)
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 50000)
        self.assertFalse(Transaction.objects.filter(wallet_id=self.wallet.pk, tx_type='PAY').exists())
        self.assertEqual(Order.objects.count(), 1)  # The original pending test order only.

    def _assert_ban_wins_grab(self, *, with_receipt):
        Order.objects.filter(pk=self.order.pk).update(
            dispatch_route='PUBLIC', pool_entered_at=timezone.now() - timedelta(days=1),
        )
        token, _ = issue_account_tokens(self.provider_account)
        locked, release, attempted = Event(), Event(), Event()

        def hold_ban(*args, **kwargs):
            locked.set()
            if not release.wait(15):
                raise AssertionError('Ban lock was not released')
            return apply_ban(*args, **kwargs)

        def observe_grab_lock(ids):
            attempted.set()
            return lock_provider_dispatch(ids)

        payload = {'client_request_id': 'ban-race-grab'} if with_receipt else {}
        with patch('console.views_people.apply_ban', side_effect=hold_ban), \
             patch('orders.services.lock_provider_dispatch', side_effect=observe_grab_lock), \
             patch('orders.views.notify_order_update'), patch('orders.views._push_message_safe'), \
             ThreadPoolExecutor(max_workers=2) as workers:
            ban = workers.submit(self.ban)
            try:
                self.assertTrue(locked.wait(10), 'Ban did not hold the capacity lock')
                self.assertTrue(ProviderDispatchLock.objects.filter(account=self.provider_account).exists())
                grab = workers.submit(self.post, token, f'/api/orders/orders/{self.order.pk}/grab/', payload)
                if with_receipt:
                    self.assertTrue(attempted.wait(10), 'Grab did not attempt the provider lock')
            finally:
                release.set()
            ban_status, ban_data = ban.result(timeout=15)
            _, grab_data = grab.result(timeout=15)
        self.assertEqual((ban_status, ban_data.get('code')), (200, 0), ban_data)
        self.assertNotEqual(grab_data.get('code'), 0, grab_data)
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.order.provider_account_id), ('PENDING', None))
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 50000)
        self.assertFalse(Transaction.objects.filter(wallet=self.wallet, tx_type='PAY').exists())
        self.assertFalse(self.order.providers.exists())

    def test_ban_wins_grab_rechecks_fresh_account(self):
        self._assert_ban_wins_grab(with_receipt=False)

    def test_ban_wins_grab_with_receipt_rechecks_fresh_account(self):
        self._assert_ban_wins_grab(with_receipt=True)


class ProviderBanDispatchWarmRaceTest(ProviderBanDispatchRaceTest):
    """The same real races also work after the provider's first dispatch."""

    def setUp(self):
        super().setUp()
        ensure_provider_dispatch_locks([self.provider_account.pk])
