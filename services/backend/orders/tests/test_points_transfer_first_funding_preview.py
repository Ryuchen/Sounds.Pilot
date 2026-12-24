from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from orders.aftersale import AfterSaleViewSet


class PointsTransferFirstFundingPreviewTests(TestCase):
    def setUp(self):
        self.order = Mock(pk=1)
        self.order.refund_records.exists.return_value = False
        self.order.refund_records.count.return_value = 0
        self.case = SimpleNamespace(pk=2, order=self.order, client_request_id='transfer-case', addon_payment_id=None)
        self.view = AfterSaleViewSet()
        self.enterContext(patch.object(self.view, 'get_object', return_value=self.case))
        for target, value in (
            ('orders.points_business_access.case_refund_scope', nullcontext()),
            ('orders.negotiation_proposals._lock_case', (self.order, self.case)),
            ('orders.negotiation_proposals.enabled', True),
            ('orders.negotiation_proposals.latest_for_case', (0, None)),
            ('orders.precise_negotiation.applies', False),
            ('orders.legacy_negotiation_wallet.uses_current_proposal_api', False),
            ('orders.points_service_payment.needs_integrated_processing', True),
            ('orders.refunds.authorized_refund', True),
        ):
            self.enterContext(patch(target, return_value=value))
        transfers = self.enterContext(patch('orders.models.OrderOriginalShareTransfer.objects.filter'))
        transfers.return_value.exists.return_value = True
        self.permits = self.enterContext(patch('orders.points_business_access.permits'))
        self.available = self.enterContext(patch('orders.points_negotiation_termination.available_for_order'))
        self.preview = self.enterContext(patch('orders.points_transfer_refund_preview.preview_locked'))

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=False)
    def test_first_transfer_funding_requires_the_formal_path_and_enough_recovery(self):
        request = SimpleNamespace(query_params={'refund_units': '150'}, account=object())
        calculations = {'coin_units': 120, 'points_hundredths': 100, 'provider_recovery_coin_units_per_coin': 10,
                        'conditional_funding_if_recovered': {'remaining_units': 80}}
        for label, formal, enabled, people, deposit, short, expected in (
            ('formal with outstanding store funding', True, True, 1, 0, 0, (True, False, True)),
            ('formal switch disabled', True, False, 1, 0, 0, (True, True, False)),
            ('provider amount short', True, True, 1, 0, 30, (True, False, False)),
            ('deposit recovery disabled', True, True, 1, 30, 0, (True, False, False)),
            ('three affected providers', True, False, 3, 0, 0, (True, True, False)),
            ('isolated preview', False, True, 1, 0, 0, (None, True, False)),
        ):
            with self.subTest(label=label):
                self.permits.side_effect = lambda current, *, phase, kind: (
                    formal and current is self.order and phase == 'refund' and kind == 'transfer')
                self.available.return_value = enabled
                self.preview.return_value = {**calculations, 'estimated_sufficient': not short,
                    'provider_recovery_preview': [{'account_id': 3 + i, 'pending_units': 150 // people - deposit - short,
                        'wallet_units': 0, 'deposit_units': deposit, 'shortfall_units': short} for i in range(people)]}
                result = self.view.negotiation_funding(request).data
                data = result['data']
                self.assertEqual((data.get('execution_check_required'), data['read_only_points'],
                                  data['executable']), expected)
                self.assertEqual(data['book_amounts_sufficient'], not short)
                self.assertEqual((data['refund_coin_units'], data['refund_points_hundredths']), (120, 100))
                if people > 2:
                    self.assertIn('最多支持两名', result['msg'])

    def test_hundredths_funding_is_read_only_and_can_project_the_original_unit(self):
        self.permits.side_effect = lambda current, *, phase, kind: (
            current is self.order and phase == 'refund' and kind == 'transfer')
        self.available.return_value = False
        for tail in (0, 1):
            self.preview.return_value = {'coin_units': 120, 'points_hundredths': 100,
                'provider_recovery_coin_units_per_coin': 100, 'estimated_sufficient': tail == 0,
                'provider_recovery_preview': [{'account_id': 3, 'pending_units': 1000, 'wallet_units': 495,
                    'deposit_units': 5 - tail, 'shortfall_units': tail}]}
            for units, requested in ((10, 150), (100, 1500)):
                with self.subTest(units=units, exact_shortfall=tail):
                    query = {'refund_units': str(requested)}
                    if units == 100:
                        query['coin_units_per_coin'] = '100'
                    request = SimpleNamespace(query_params=query, account=object())
                    result = self.view.negotiation_funding(request).data['data']
                    self.preview.assert_called_with(self.case.pk, refund_equivalent_units=150)
                    self.assertEqual((result.get('coin_units_per_coin', 10), result['refund_units'],
                                      result['refund_coin_units'], result['refund_points_hundredths']),
                                     (units, requested, 12 * units, 100))
                    self.assertEqual(result['providers'], [{'account_id': 3, 'pending_income_units': 100 if units == 10 else 1000,
                        'wallet_units': 49 if units == 10 else 495, 'deposit_units': 0 if units == 10 else 5 - tail,
                        'shortfall_units': 0 if units == 10 else tail}])
                    self.assertEqual(bool(result.get('provider_recovery_display_only')), units == 10)
                    self.assertEqual(result['book_amounts_sufficient'], tail == 0)
                    self.assertTrue(result['execution_check_required'])
                    self.assertTrue(result['read_only_points'])
                    self.assertFalse(result['executable'])
