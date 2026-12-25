"""普通（非精确）后台转单携带 client_request_id 时的幂等与重放保护。"""

from django.test import override_settings

from orders.models import OrderProvider
from orders.tests.test_ordinary_transfer_funding import TransferFundingFixture
from orders.tests.test_staff_team_dispatch import screenshot
from wallet.models import IdempotencyKey, Transaction


class LegacyTransferIdempotencyTest(TransferFundingFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(
            DEFAULT_PRINCIPAL_SEGMENTS_ENABLED=False,
            DEFAULT_PRINCIPAL_SERVICE_FUNDING_ENABLED=False,
            ORDINARY_SERVICE_FUNDING_ENABLED=True,
            PLATFORM_IDENTITY_ENABLED=True,
            PLATFORM_PASS_REPAYMENT_ENABLED=True,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
        ))

    def _started_order(self):
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(
            f'/api/orders/orders/{order.pk}/start/',
            {'entry_image': screenshot()}, format='multipart',
        ))
        order.refresh_from_db()
        return order

    def _post_transfer(self, order, old_provider, new_user, request_id=None, retained=4000, transferred=6000):
        self.login(self.admin)
        payload = {
            'reason': '测试普通转单',
            'transfers': [{
                'old_provider_id': self.accounts[old_provider.pk].pk,
                'new_provider_id': self.accounts[new_user.pk].pk,
                'split_type': OrderProvider.CommissionType.PERCENT,
                'split_value': 0,
                'penalty_amount': 0,
                'original_share': {
                    'retained': retained,
                    'transferred': transferred,
                    'agreement': '双方确认份额',
                },
            }],
        }
        if request_id is not None:
            payload['client_request_id'] = request_id
        return self.client.post(f'/api/admin/orders/{order.pk}/transfer/', payload, format='json')

    def test_repeat_same_request_id_replays_original_response_without_double_transfer(self):
        order = self._started_order()
        replacement = self.replacement()
        first = self._post_transfer(order, self.provider, replacement, 'legacy-transfer-repeat-1')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['code'], 0, first.data)
        rows_after = list(OrderProvider.objects.filter(order=order).values_list('pk', 'provider_account_id'))
        tx_after = list(Transaction.objects.filter(order=order).values_list('pk', 'amount', 'tx_type'))
        self.assertTrue(IdempotencyKey.objects.filter(
            request_id='legacy-transfer-repeat-1', response__isnull=False,
        ).exists())

        repeat = self._post_transfer(order, self.provider, replacement, 'legacy-transfer-repeat-1')
        self.assertEqual(repeat.status_code, 200, repeat.data)
        self.assertEqual(repeat.data['code'], 0, repeat.data)
        self.assertEqual(
            list(OrderProvider.objects.filter(order=order).values_list('pk', 'provider_account_id')),
            rows_after,
        )
        self.assertEqual(
            list(Transaction.objects.filter(order=order).values_list('pk', 'amount', 'tx_type')),
            tx_after,
        )

    def test_same_request_id_with_different_payload_conflicts_without_second_write(self):
        order = self._started_order()
        replacement = self.replacement()
        first = self._post_transfer(order, self.provider, replacement, 'legacy-transfer-conflict-1')
        self.assertEqual(first.data['code'], 0, first.data)
        rows_after = list(OrderProvider.objects.filter(order=order).values_list('pk', 'provider_account_id'))
        tx_after = list(Transaction.objects.filter(order=order).values_list('pk'))

        conflict = self._post_transfer(
            order, self.provider, replacement, 'legacy-transfer-conflict-1', retained=3000, transferred=7000,
        )
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(conflict.data.get('code'), 409, conflict.data)
        self.assertEqual(conflict.data.get('errorCode'), 'REQUEST_ID_CONFLICT')
        self.assertEqual(
            list(OrderProvider.objects.filter(order=order).values_list('pk', 'provider_account_id')),
            rows_after,
        )
        self.assertEqual(list(Transaction.objects.filter(order=order).values_list('pk')), tx_after)

    def test_failed_transfer_releases_request_key_for_same_id_retry(self):
        order = self._started_order()
        replacement = self.replacement()
        bad = self._post_transfer(
            order, self.provider, replacement, 'legacy-transfer-rollback-1', retained=4000, transferred=5000,
        )
        self.assertNotEqual(bad.data.get('code'), 0, bad.data)
        self.assertFalse(IdempotencyKey.objects.filter(request_id='legacy-transfer-rollback-1').exists())

        retried = self._post_transfer(order, self.provider, replacement, 'legacy-transfer-rollback-1')
        self.assertEqual(retried.status_code, 200, retried.data)
        self.assertEqual(retried.data['code'], 0, retried.data)

    def test_legacy_transfer_without_request_id_still_works(self):
        order = self._started_order()
        replacement = self.replacement()
        res = self._post_transfer(order, self.provider, replacement)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['code'], 0, res.data)

    def test_repeat_with_zero_penalty_hundredth_hint_still_replays_legacy_receipt(self):
        order = self._started_order()
        replacement = self.replacement()

        def send():
            self.login(self.admin)
            return self.client.post(
                f'/api/admin/orders/{order.pk}/transfer/',
                {
                    'reason': '测试带百分位提示的零罚款转单',
                    'penalty_coin_units_per_coin': 100,
                    'transfers': [{
                        'old_provider_id': self.accounts[self.provider.pk].pk,
                        'new_provider_id': self.accounts[replacement.pk].pk,
                        'split_type': OrderProvider.CommissionType.PERCENT,
                        'split_value': 0,
                        'penalty_amount': 0,
                        'original_share': {
                            'retained': 4000, 'transferred': 6000, 'agreement': '双方确认份额',
                        },
                    }],
                    'client_request_id': 'legacy-transfer-zero-hint-1',
                },
                format='json',
            )

        first = send()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['code'], 0, first.data)
        rows_after = list(OrderProvider.objects.filter(order=order).values_list('pk'))
        repeat = send()
        self.assertEqual(repeat.status_code, 200, repeat.data)
        self.assertEqual(repeat.data['code'], 0, repeat.data)
        self.assertEqual(list(OrderProvider.objects.filter(order=order).values_list('pk')), rows_after)
