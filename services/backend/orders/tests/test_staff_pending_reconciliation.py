from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderProvider
from orders.tests.factories import make_console_user, make_order, make_provider, make_service, make_user


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
class StaffPendingReconciliationTest(APITestCase):
    def setUp(self):
        from engagement.services import config as membership_config
        membership_config()
        self.boss = make_user()
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.service = make_service()

    def authenticate(self, permissions):
        user = make_console_user(permissions)
        account = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = account
        user.admin_membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def order(self, **fields):
        return make_order(self.boss, service=self.service, customer_account=self.boss_account, **fields)

    def test_equal_creation_times_have_stable_page_order(self):
        orders = [self.order(dispatch_route='STAFF') for _ in range(3)]
        same = timezone.now()
        Order.objects.filter(pk__in=[row.pk for row in orders]).update(created_at=same)
        self.authenticate(['order:view'])
        first = self.client.get('/api/admin/orders/?page=1&page_size=1').data['data']
        second = self.client.get('/api/admin/orders/?page=2&page_size=1').data['data']
        third = self.client.get('/api/admin/orders/?page=3&page_size=1').data['data']
        self.assertEqual([first['list'][0]['id'], second['list'][0]['id'], third['list'][0]['id']],
                         sorted([row.pk for row in orders], reverse=True))


    def test_expired_newer_rows_cannot_hide_actionable_order_on_first_page(self):
        active = self.order(dispatch_route='STAFF', auto_cancel_at=timezone.now() + timedelta(minutes=5))
        expired = self.order(dispatch_route='STAFF', auto_cancel_at=timezone.now() - timedelta(seconds=1))
        self.order(dispatch_route='PUBLIC', auto_cancel_at=timezone.now() + timedelta(minutes=5))
        self.order(dispatch_route='STAFF', payment_status=Order.PaymentStatus.REFUNDED)
        assigned = self.order(dispatch_route='STAFF', provider=make_provider(), auto_cancel_at=None)
        self.authenticate(['order:view', 'order:dispatch'])
        response = self.client.get('/api/admin/orders/?actionable_staff=1&page_size=1')
        self.assertEqual(response.data['data']['total'], 1)
        self.assertEqual(response.data['data']['list'][0]['id'], active.pk)
        self.assertTrue(response.data['data']['list'][0]['staff_dispatch_actionable'])
        expired_detail = self.client.get(f'/api/admin/orders/{expired.pk}/')
        self.assertFalse(expired_detail.data['data']['staff_dispatch_actionable'])
        assigned_detail = self.client.get(f'/api/admin/orders/{assigned.pk}/')
        self.assertFalse(assigned_detail.data['data']['staff_dispatch_actionable'])

    def test_reconciliation_requires_order_view_permission(self):
        self.order(dispatch_route='STAFF')
        self.authenticate(['order:dispatch'])
        response = self.client.get('/api/admin/orders/?actionable_staff=1&page_size=1')
        self.assertEqual(response.status_code, 403)

    def test_order_without_deadline_remains_actionable(self):
        order = self.order(dispatch_route='STAFF', auto_cancel_at=None)
        self.authenticate(['order:view'])
        result = self.client.get('/api/admin/orders/?actionable_staff=1&page_size=1').data['data']
        self.assertEqual(result['list'][0]['id'], order.pk)
        self.assertTrue(result['list'][0]['staff_dispatch_actionable'])







    def test_staff_team_with_existing_members_is_not_counted_as_actionable(self):
        legacy_single = self.order(dispatch_route='STAFF')
        OrderProvider.objects.create(order=legacy_single, provider=make_provider())
        team_service = make_service(fulfillment_provider_count=2, billing_provider_count=2)
        team = make_order(self.boss, service=team_service, customer_account=self.boss_account,
                          dispatch_route='STAFF')
        OrderProvider.objects.create(order=team, provider=make_provider())
        self.authenticate(['order:view', 'order:dispatch'])
        result = self.client.get('/api/admin/orders/?actionable_staff=1').data['data']
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['list'][0]['id'], legacy_single.pk)
        detail = self.client.get(f'/api/admin/orders/{team.pk}/').data['data']
        self.assertFalse(detail['staff_dispatch_actionable'])
        self.assertFalse(detail['dispatch_assignment_allowed'])

    def test_unscoped_admin_serialization_never_offers_assignment(self):
        from console.serializers import AdminOrderSerializer
        order = self.order(dispatch_route='STAFF')
        data = AdminOrderSerializer(order).data
        self.assertFalse(data['staff_dispatch_actionable'])
        self.assertFalse(data['dispatch_assignment_allowed'])
        self.assertFalse(data['dispatch_message_allowed'])

    def test_public_dispatch_message_respects_payment_and_team_rules(self):
        legacy = self.order(dispatch_route='PUBLIC', payment_status=Order.PaymentStatus.PAID)
        unpaid = self.order(dispatch_route='PUBLIC', payment_status=Order.PaymentStatus.UNPAID)
        team_service = make_service(fulfillment_provider_count=2, billing_provider_count=2)
        team = make_order(self.boss, service=team_service, customer_account=self.boss_account,
                          dispatch_route='PUBLIC', payment_status=Order.PaymentStatus.PAID)
        Order.objects.filter(pk__in=[legacy.pk, unpaid.pk, team.pk]).update(original_amount=10000)
        self.authenticate(['order:view', 'order:dispatch'])
        def detail(order_id):
            return self.client.get(f'/api/admin/orders/{order_id}/').data['data']
        self.assertTrue(detail(legacy.pk)['dispatch_message_allowed'])
        self.assertFalse(detail(unpaid.pk)['dispatch_message_allowed'])
        self.assertFalse(detail(team.pk)['dispatch_message_allowed'])
        self.assertIn('双陪订单暂不支持群发', detail(team.pk)['dispatch_message_unavailable_reason'])
        self.assertTrue(detail(legacy.pk)['dispatch_message_allowed'])

    def test_legacy_team_snapshot_and_missing_snapshot_are_distinguished(self):
        old_single = self.order(dispatch_route='STAFF')
        old_team = self.order(dispatch_route='STAFF')
        Order.objects.filter(pk=old_single.pk).update(required_provider_count=None, gameplay_snapshot={})
        Order.objects.filter(pk=old_team.pk).update(required_provider_count=None,
            gameplay_snapshot={'billing_provider_count': 2})
        for order in (old_single, old_team):
            OrderProvider.objects.create(order=order, provider=make_provider())
        self.authenticate(['order:view', 'order:dispatch'])
        data = self.client.get('/api/admin/orders/?actionable_staff=1').data['data']
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['list'][0]['id'], old_single.pk)
        detail = self.client.get(f'/api/admin/orders/{old_team.pk}/').data['data']
        self.assertFalse(detail['staff_dispatch_actionable'])
