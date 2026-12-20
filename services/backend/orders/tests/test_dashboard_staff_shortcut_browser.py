"""Dashboard shortcut opens the real actionable staff dispatch queue."""
import os
import tempfile
from unittest import skipUnless

from django.db import connection
from django.test import LiveServerTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, ServiceCategory
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot


@skipUnless(os.environ.get('PILOT_STAFF_SHORTCUT_BROWSER') == '1', 'Requires isolated browser and database')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class DashboardStaffShortcutBrowserTest(LiveServerTestCase):
    def test_workbench_opens_actionable_staff_queue(self):
        if not os.environ.get('PILOT_ASGI_NETWORK_TEST_DB') or connection.settings_dict['NAME'] != os.environ['PILOT_ASGI_NETWORK_TEST_DB']:
            self.skipTest('Requires an isolated file-backed database for concurrent requests')
        media = tempfile.TemporaryDirectory(prefix='pilot-staff-queue-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        boss, provider = make_user(), make_provider(display_name='待派验收陪玩')
        staff = make_console_user(['dashboard:view', 'order:view', 'order:dispatch', 'wallet:recharge'])
        boss_account, staff_account, provider_account = [get_or_create_account_for_legacy_user(user) for user in (boss, staff, provider)]
        for user, account in ((boss, boss_account), (staff, staff_account), (provider, provider_account)):
            link_legacy_relations(user, account)
        provider.escort_profile.account = provider_account
        provider.escort_profile.save(update_fields=['account'])
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        service = make_service(price=10000)
        provider.escort_profile.service_items.add(service)
        category = ServiceCategory.objects.create(name='待派验收礼物', is_gift=True)
        gift = make_service(name='隔离礼物', price=2100, service_category=category)
        client = APIClient(); client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff_account)[0])
        recharge = client.post('/api/admin/wallets/recharge/', {'account_id': boss_account.pk, 'amount': 50000,
            'gift_amount': 0, 'trade_no': 'staff-queue-recharge', 'proof_image': screenshot(),
            'client_request_id': 'staff-queue-recharge'}, format='multipart').data
        self.assertEqual(recharge['code'], 0, recharge)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        orders = {}
        for route in ('STAFF', 'PUBLIC'):
            response = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': route,
                'client_request_id': 'dashboard-shortcut-' + route}, format='json').data
            self.assertEqual(response['code'], 0, response)
            orders[route] = response['data']['order_no']
        sent = client.post('/api/orders/gifts/send/', {'gift_service_id': gift.pk, 'provider_id': provider_account.pk,
            'quantity': 1, 'expected_amount': 2100, 'client_request_id': 'staff-queue-gift'}, format='json').data
        self.assertEqual(sent['code'], 0, sent)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff_account)[0])
        queue = client.get('/api/admin/orders/', {'actionable_staff': '1'}).data['data']
        self.assertEqual([row['order_no'] for row in queue['list'] if row['order_no'] in orders.values()], [orders['STAFF']])
        order = Order.objects.get(order_no=orders['STAFF'])
        assigned = client.post(f'/api/admin/orders/{order.pk}/assign/', {'provider_id': provider_account.pk}, format='json').data
        self.assertEqual(assigned['code'], 0, assigned)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        boss_orders = client.get('/api/orders/orders/').data['data']
        boss_row = next(row for row in boss_orders if row['order_no'] == orders['STAFF'])
        self.assertEqual((boss_row['status'], boss_row['provider_name_snapshot']), ('GRABBED', '待派验收陪玩'))
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(provider_account)[0])
        provider_orders = client.get('/api/orders/orders/', {'status': 'grabbed'}).data['data']
        self.assertTrue(any(row['order_no'] == orders['STAFF'] for row in provider_orders))
        inbox = client.get('/api/messages/').data['data']['messages']
        self.assertTrue(any(row['related_order_id'] == order.pk and row['title'] == '客服派单给你' for row in inbox))
