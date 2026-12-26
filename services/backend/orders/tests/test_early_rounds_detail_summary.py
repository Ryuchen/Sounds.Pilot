from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from orders.models import Order
from orders.tests import test_provider_aftersale_status as fixture


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=True)
class EarlyRoundsDetailSummaryTest(APITransactionTestCase):
    setUp = fixture.ProviderAfterSaleStatusTest.setUp
    login = fixture.ProviderAfterSaleStatusTest.login
    ok = fixture.ProviderAfterSaleStatusTest.ok

    def create_round_order(self):
        self.service.price = 200
        self.service.price_unit = '局'
        self.service.save(update_fields=['price', 'price_unit'])
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'game_rounds': 5, 'client_request_id': f'rounds-detail-{self._testMethodName}',
        }, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': fixture.image()}, format='multipart'))
        return order_id

    def detail_rounds(self, order_id, user):
        self.login(user)
        response = self.client.get(f'/api/orders/orders/{order_id}/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['early_completion_rounds']

    def confirm_rounds(self, order_id, rounds=3):
        path = f'/api/orders/orders/{order_id}/early-completion/rounds/'
        for user in (self.boss, self.provider):
            self.login(user)
            response = self.client.post(path, {
                'completed_rounds': rounds, 'client_request_id': f'rounds-detail-{user.pk}',
            }, format='json')
            self.assertEqual(response.status_code, 201, response.data)

    def test_disabled_without_history_returns_none(self):
        order_id = self.create_round_order()
        with override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=False):
            for user in (self.boss, self.provider):
                self.assertIsNone(self.detail_rounds(order_id, user))

    def test_disabled_with_history_returns_state_dict(self):
        order_id = self.create_round_order()
        self.confirm_rounds(order_id)
        with override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=False):
            state = self.detail_rounds(order_id, self.boss)
        self.assertIsInstance(state, dict)
        self.assertEqual((state['order_id'], state['state'], state['purchased_rounds'], state['agreed_rounds']),
                         (order_id, 'AGREED', 5, 3))

    def test_enabled_qualified_order_returns_state_dict(self):
        order_id = self.create_round_order()
        for user in (self.boss, self.provider):
            state = self.detail_rounds(order_id, user)
            self.assertIsInstance(state, dict)
            self.assertEqual((state['order_id'], state['state'], state['purchased_rounds']),
                             (order_id, 'AWAITING_CONFIRMATIONS', 5))

    def test_enabled_ineligible_order_returns_none(self):
        order_id = self.create_round_order()
        Order.objects.filter(pk=order_id).update(boss_discount=1)
        for user in (self.boss, self.provider):
            self.assertIsNone(self.detail_rounds(order_id, user))
