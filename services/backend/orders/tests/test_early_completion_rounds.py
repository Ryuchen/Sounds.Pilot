from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from orders.models import Order
from orders.tests import test_provider_aftersale_status as fixture
from wallet.models import Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=True)
class EarlyCompletionRoundsTest(APITransactionTestCase):
    setUp = fixture.ProviderAfterSaleStatusTest.setUp
    login = fixture.ProviderAfterSaleStatusTest.login
    ok = fixture.ProviderAfterSaleStatusTest.ok

    def test_only_matching_current_parties_confirm_rounds_once(self):
        self.service.price = 200
        self.service.price_unit = '局'
        self.service.save(update_fields=['price', 'price_unit'])
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'game_rounds': 5, 'client_request_id': 'rounds-original-pay',
        }, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': fixture.image()}, format='multipart'))
        self.assertEqual(Order.objects.get(pk=order_id).price_unit_snapshot, '局')
        self.service.price_unit = '小时'
        self.service.save(update_fields=['price_unit'])
        path = f'/api/orders/orders/{order_id}/early-completion/rounds/'
        detail_path = f'/api/orders/orders/{order_id}/'
        self.login(self.boss)
        boss_detail = self.client.get(detail_path)
        self.assertEqual(boss_detail.status_code, 200, boss_detail.data)
        self.assertEqual(boss_detail.data['data']['quantity_unit'], '局')
        self.login(self.provider)
        provider_detail = self.client.get(detail_path)
        self.assertEqual(provider_detail.status_code, 200, provider_detail.data)
        self.assertEqual(provider_detail.data['data']['quantity_unit'], '局')
        request = {'completed_rounds': 3, 'client_request_id': 'rounds-boss-1'}

        self.login(self.staff)
        self.assertEqual(self.client.post(path, request, format='json').status_code, 403)
        self.login(self.boss)
        offered = self.client.post(path, request, format='json')
        self.assertEqual(offered.status_code, 201, offered.data)
        self.assertEqual(offered.data['data']['state'], 'AWAITING_OTHER_PARTY')
        self.assertEqual(self.client.post(path, {**request, 'completed_rounds': 4}, format='json').status_code, 409)

        self.login(self.provider)
        disagreed = self.client.post(path, {'completed_rounds': 2, 'client_request_id': 'rounds-provider-1'}, format='json')
        self.assertEqual(disagreed.status_code, 201, disagreed.data)
        self.assertEqual(disagreed.data['data']['state'], 'DISAGREEMENT')
        agreed = self.client.post(path, {'completed_rounds': 3, 'client_request_id': 'rounds-provider-2'}, format='json')
        self.assertEqual(agreed.status_code, 201, agreed.data)
        state = agreed.data['data']
        self.assertEqual((state['state'], state['purchased_rounds'], state['agreed_rounds']), ('AGREED', 5, 3))
        self.assertEqual(state['provider_confirmation']['account_id'], self.accounts[self.provider.pk].pk)
        self.assertEqual(state['boss_confirmation']['account_id'], self.accounts[self.boss.pk].pk)
        self.assertEqual(self.client.get(path).data['data'], state)
        self.assertEqual(self.client.post(path, {'completed_rounds': 1, 'client_request_id': 'late-edit'},
                                          format='json').status_code, 409)

        self.login(self.boss)
        with override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=False):
            replay = self.client.post(path, request, format='json')
        self.assertEqual(replay.json(), offered.json())
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.amount), (Order.Status.IN_SERVICE, 1000))
        self.assertEqual(list(order.early_rounds_confirmations.order_by('pk').values_list('completed_rounds', flat=True)),
                         [3, 2, 3])
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [(Transaction.TxType.PAY, -1000)])
        self.assertEqual(Wallet.objects.get(account=self.accounts[self.boss.pk]).balance, 49000)

    def begin_agreed(self, rounds):
        from wallet.settlement_clocks import CONFIG_KEY
        from wallet.models import SystemConfig
        SystemConfig.objects.update_or_create(
            key=CONFIG_KEY,
            defaults={'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}'},
        )
        self.service.price = 200
        self.service.price_unit = '局'
        self.service.save(update_fields=['price', 'price_unit'])
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'game_rounds': 5, 'client_request_id': f'rounds-begin-{rounds}',
        }, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': fixture.image()}, format='multipart'))
        path = f'/api/orders/orders/{order_id}/early-completion/rounds/'
        for account, state in ((self.boss, 'AWAITING_OTHER_PARTY'), (self.provider, 'AGREED')):
            self.login(account)
            agreed = self.client.post(path, {'completed_rounds': rounds, 'client_request_id': f'rounds-agree-{account.pk}'},
                                      format='json')
            self.assertEqual(agreed.status_code, 201, agreed.data)
            self.assertEqual(agreed.data['data']['state'], state)
        return order_id

    def complete_and_confirm(self, order_id, wallet):
        from engagement.tasks import confirm_due_consumption
        from wallet.models import ProviderReport
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                        {'completion_image': fixture.image(), 'client_request_id': 'rounds-complete'},
                                        format='multipart'))
        replay = self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                  {'completion_image': fixture.image(), 'client_request_id': 'rounds-complete'},
                                  format='multipart')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertTrue(self.ok(replay)['request_replayed'])
        detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        entry = detail['report_entry']
        payment_status = Order.objects.get(pk=order_id).payment_status
        if payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
            self.assertFalse(entry['available'])
            self.assertEqual(entry['reason'], '订单已部分退款，请在报单记录中查看已有报单')
        else:
            self.assertFalse(entry['available'])
            self.assertEqual(entry['reason'], '订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看')
        report = ProviderReport.objects.get(order_id=order_id, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': fixture.image()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.staff)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        confirm_due_consumption()
        order = Order.objects.get(pk=order_id)
        self.assertTrue(order.settled_at)
        self.assertTrue(order.consumption_confirmed_at)
        self.assertEqual(confirm_due_consumption(), 0)
        wallet.refresh_from_db()

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_actual_round_income_controls_fee_and_cross_period_cost(self):
        from console.roi_period import ordinary_negotiation_cost
        from datetime import timedelta
        from django.utils import timezone
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.precise_round_completion import verify_legacy_round_credits
        from orders.settlement import SettlementError
        from stores.db import transaction
        MaturedSettlementRealTest.authorize_platform_service_fee_store(self)
        order_id = self.begin_agreed(3)
        wallet = Wallet.objects.get(account=self.accounts[self.boss.pk])
        self.complete_and_confirm(order_id, wallet)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths, fee.status), (10000, 6000, 60, 'ACCRUED'))
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
        refund_at = order.refund_records.get().customer_transaction.created_at
        period_end = timezone.now() + timedelta(minutes=1)
        cost = ordinary_negotiation_cost(order, payment.created_at, refund_at)
        self.assertEqual((cost['provider'], cost['coin_units_per_coin']), (800, 10))
        cost = ordinary_negotiation_cost(order, refund_at, period_end)
        self.assertEqual((cost['provider'], cost['coin_units_per_coin']), (-320, 10))
        cost = ordinary_negotiation_cost(order, payment.created_at, period_end)
        self.assertEqual((cost['provider'], cost['coin_units_per_coin']), (480, 10))
        verify_legacy_round_credits(order, payment=payment)
        with transaction.atomic():
            Transaction.objects.filter(pk=payment.pk).update(
                amount=payment.amount + 1, balance_after=payment.balance_after + 1)
            with self.assertRaises(SettlementError):
                verify_legacy_round_credits(order, payment=payment)
            self.assertIsNone(ordinary_negotiation_cost(order, payment.created_at, period_end))
            transaction.set_rollback(True)

    def test_three_rounds_partial_refund_settles_income(self):
        order_id = self.begin_agreed(3)
        wallet = Wallet.objects.get(account=self.accounts[self.boss.pk])
        self.complete_and_confirm(order_id, wallet)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.payment_status),
                         (Order.Status.COMPLETED, Order.PaymentStatus.PARTIALLY_REFUNDED))
        self.assertEqual(wallet.balance, 49400)
        self.assertEqual(
            list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
            [(Transaction.TxType.PAY, -1000, 10), (Transaction.TxType.REFUND, 400, 10),
             (Transaction.TxType.INCOME, 480, 10), (Transaction.TxType.SHOP_INCOME, 120, 10)],
        )

    def test_zero_rounds_full_refund_without_income(self):
        order_id = self.begin_agreed(0)
        wallet = Wallet.objects.get(account=self.accounts[self.boss.pk])
        self.complete_and_confirm(order_id, wallet)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.payment_status),
                         (Order.Status.COMPLETED, Order.PaymentStatus.REFUNDED))
        self.assertEqual(wallet.balance, 50000)
        self.assertEqual(
            list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
            [(Transaction.TxType.PAY, -1000, 10), (Transaction.TxType.REFUND, 1000, 10)],
        )

    def test_tampered_pay_rate_fails_completion_without_refund(self):
        order_id = self.begin_agreed(3)
        Order.objects.get(pk=order_id).transactions.filter(tx_type='PAY').update(coin_units_per_coin=100)
        wallet = Wallet.objects.get(account=self.accounts[self.boss.pk])
        self.login(self.provider)
        response = self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                    {'completion_image': fixture.image(), 'client_request_id': 'rounds-complete-tampered'},
                                    format='multipart')
        self.assertGreaterEqual(response.status_code, 400, response.data)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 49000)
        order = Order.objects.get(pk=order_id)
        self.assertFalse(order.transactions.filter(tx_type=Transaction.TxType.REFUND).exists())
