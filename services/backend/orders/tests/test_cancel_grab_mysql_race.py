"""A real grab can win after staff read a pending order but before cancellation locks it."""
from datetime import timedelta
from unittest import skipUnless

from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderStatusLog
from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet
from wallet.models import Transaction, Wallet
from common.mysql_test_support import mysql_locking_statements


def waiting_on_order(observer):
    return mysql_locking_statements(observer, 'orders_order')


@skipUnless(connection.vendor == 'mysql', 'Requires real MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
                   GAME_COMMISSION_PAYMENT_ENABLED=False)
class CancelGrabMySQLRaceTest(TransactionTestCase):
    def test_staff_cancel_must_not_cancel_an_order_grabbed_after_initial_read(self):
        boss, provider = make_user(), make_provider(deposit_mode='EARNINGS')
        staff = make_console_user(['order:view', 'order:cancel'])
        accounts = []
        for user in (boss, provider, staff):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            accounts.append(account)
        provider.escort_profile.account = accounts[1]
        provider.escort_profile.save(update_fields=['account'])
        staff.admin_membership.account = accounts[2]
        staff.admin_membership.save(update_fields=['account'])
        wallet = make_wallet(boss, balance=50000)
        wallet.account = accounts[0]
        wallet.save(update_fields=['account'])
        from engagement.models import PointFundingLot
        PointFundingLot.objects.get_or_create(account=accounts[0], source_key='cancel-grab-opening-lot',
            defaults={'kind': PointFundingLot.Kind.PREPAID, 'remaining': wallet.balance})
        from engagement.models import ClubOperationConfig
        from console.grab_config import save_grab_window
        from console.capacity_config import save_capacity
        from orders.capacity import current_capacity_rules
        from wallet.models import SystemConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
        save_grab_window(30, 0, lambda *args: None)
        save_capacity(3, current_capacity_rules()['version'], lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        provider.escort_profile.wechat_avatar_legacy_exempt = True
        provider.escort_profile.pass_tier = 'BLACK'
        provider.escort_profile.pass_expires_at = timezone.now() + timedelta(hours=1)
        provider.escort_profile.save(update_fields=['wechat_avatar_legacy_exempt', 'pass_tier', 'pass_expires_at'])
        accounts[1].openid = f'cancel-grab-openid-{accounts[1].pk}'
        accounts[1].is_openid_bound = True
        accounts[1].save(update_fields=['openid', 'is_openid_bound'])
        service = make_service(price=10000, billing_provider_count=1)
        tokens = [issue_account_tokens(account)[0] for account in accounts]

        def post(token, url, body):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post(url, body, format='json').data
            finally:
                close_old_connections()

        created = post(tokens[0], '/api/orders/create/', {'service_id': service.pk,
            'dispatch_route': 'PUBLIC', 'dispatch_mode': 'AUTO_GRAB',
            'client_request_id': 'cancel-grab-race-order'})
        self.assertEqual(created['code'], 0, created)
        order_id = created['data']['id']
        grab_result = post(tokens[1], f'/api/orders/orders/{order_id}/grab/', {'team_size': 1, 'client_request_id': 'grab-1'})
        self.assertEqual(grab_result['code'], 0, grab_result)
        from orders.models import OrderGrabRound
        from orders.grab_single_flow import resolve
        from common.mysql_test_support import mysql_session_time
        round_row = OrderGrabRound.objects.filter(pool__order_id=order_id).first()
        with mysql_session_time(round_row.deadline + timedelta(seconds=2)):
            self.assertEqual(resolve(order_id), 'ASSIGNED')
        cancel_result = post(tokens[2], f'/api/admin/orders/{order_id}/cancel/', {'reason': '隔离测试'})
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', accounts[1].pk))
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 40000)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='REFUND').count(), 0)
        self.assertFalse(order.status_logs.filter(action=OrderStatusLog.Action.CANCEL).exists())
        for token, url in ((tokens[0], f'/api/orders/orders/{order_id}/'),
                           (tokens[1], f'/api/orders/orders/{order_id}/'),
                           (tokens[2], f'/api/admin/orders/{order_id}/')):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
            detail = client.get(url).data
            self.assertEqual(detail['code'], 0, detail)
            self.assertEqual((detail['data']['status'], detail['data']['payment_status']), ('GRABBED', 'PAID'))
