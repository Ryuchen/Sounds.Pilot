"""报名结束标记与受理守卫必须同源。

`application_data` 返回的 `registration_ended` 只用于陪玩端展示与按钮隐藏，
不得改变 `check_application_intake` 的受理规则、异常类型与文案。
"""
import types
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.applications import (ApplicationError, application_data, application_intake_open,
                                 application_registration_ended, check_application_intake,
                                 my_applications_data)
from orders.models import Order, OrderApplication
from orders.tests.factories import make_order, make_provider, make_service, make_user
from users.models import EscortProfile

ENDED = '订单已结束报名，请刷新订单'
PAYMENT_PENDING = '支付证据待核对，订单暂停报名'


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class ApplicationRegistrationFlagTest(TestCase):
    def setUp(self):
        self.boss = make_user()
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.service = make_service(price=10001, commission_rate=20)
        self.provider = make_provider(deposit_mode='EARNINGS')
        self.account = get_or_create_account_for_legacy_user(self.provider)
        EscortProfile.objects.filter(user=self.provider).update(account=self.account)
        self.order = make_order(self.boss, service=self.service, customer_account=self.boss_account,
                                requires_boss_selection=True)
        Order.objects.filter(pk=self.order.pk).update(created_at=timezone.now() - timedelta(hours=1))
        self.order.refresh_from_db()
        self.row = OrderApplication.objects.create(order=self.order, applicant=self.account,
                                                   status='PENDING', partner_confirmed=True)

    def reload(self, **fields):
        Order.objects.filter(pk=self.order.pk).update(**fields)
        self.order.refresh_from_db()
        return self.order

    def flag(self):
        return application_data(self.row, self.order)['registration_ended']

    def test_open_registration_reports_false_and_keeps_intake_open(self):
        self.assertTrue(application_intake_open(self.order))
        self.assertFalse(self.flag())
        self.assertFalse(application_registration_ended(self.order))
        check_application_intake(self.order)

    def test_every_closed_condition_reports_true_and_still_rejects(self):
        cases = [
            {'status': Order.Status.CANCELLED},
            {'status': Order.Status.GRABBED},
            {'dispatch_route': Order.DispatchRoute.STAFF},
            {'requires_boss_selection': False},
            {'provider_account': self.account},
            {'payment_status': Order.PaymentStatus.UNPAID},
            {'is_gift_snapshot': True},
            {'auto_cancel_at': timezone.now() - timedelta(seconds=1)},
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                order = self.reload(**fields)
                self.assertFalse(application_intake_open(order))
                self.assertTrue(self.flag())
                with self.assertRaises(ApplicationError) as caught:
                    check_application_intake(order)
                self.assertEqual(str(caught.exception), ENDED)

    def test_pending_direct_payment_evidence_shares_one_source(self):
        with patch('orders.applications._direct_payment_evidence_pending', return_value=True):
            self.assertFalse(application_intake_open(self.order))
            self.assertTrue(self.flag())
            with self.assertRaises(ApplicationError) as caught:
                check_application_intake(self.order)
            self.assertEqual(str(caught.exception), PAYMENT_PENDING)

    def test_own_application_list_carries_the_flag_without_repeating_lookups(self):
        request = types.SimpleNamespace(account=self.account)
        with patch('orders.applications._direct_payment_evidence_pending', return_value=False) as lookup:
            rows = my_applications_data(self.order, request)
            self.assertEqual([row['registration_ended'] for row in rows], [False])
            self.assertEqual(lookup.call_count, 1)
        self.reload(status=Order.Status.CANCELLED)
        rows = my_applications_data(self.order, request)
        self.assertEqual([row['registration_ended'] for row in rows], [True])

    def test_application_list_without_rows_stays_empty(self):
        OrderApplication.objects.all().delete()
        token, _ = issue_account_tokens(self.account)
        response = self.client.get(f'/api/orders/orders/{self.order.pk}/applications/mine/',
                                   HTTP_AUTHORIZATION='Bearer ' + token)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['applications'], [])
