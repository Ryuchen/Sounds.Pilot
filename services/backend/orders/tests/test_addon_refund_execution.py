from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from unittest.mock import patch
from rest_framework.exceptions import ValidationError

from common import integration_gates
from orders.models import OrderAddonRefund
from orders.tests import test_addon_refund_flow
from orders.tests.test_addon_configuration import staff_client
from wallet.models import RefundDepositDeficit, Transaction, Wallet, get_platform_wallet
from wallet.services import get_wallet


@override_settings(ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class AddonRefundExecutionTests(TestCase):
    def setUp(self):
        self.fixture = test_addon_refund_flow.AddonRefundFlowTests(methodName='test_staff_boss_and_player_confirm_one_paid_addon_without_premature_refund')
        self.fixture.setUp()
        profile = self.fixture.fixture.provider_user.escort_profile
        profile.account = self.fixture.fixture.provider
        profile.save(update_fields=['account'])

    def approve(self, request_id, amount):
        data = {**self.fixture.body, 'request_id': request_id, 'amount_raw': amount}
        proposal = self.fixture.staff.post(self.fixture.staff_url, data, format='json')
        self.assertEqual(proposal.status_code, 200, proposal.data)
        proposal_id = proposal.data['data']['id']
        user_url = self.fixture.user_url + f'{proposal_id}/'
        self.assertEqual(self.fixture.fixture.client.post(user_url, {'accepted': True}, format='json').status_code, 200)
        self.assertEqual(self.fixture.fixture.provider_client.post(user_url, {'accepted': True}, format='json').status_code, 200)
        return self.fixture.staff_url + f'{proposal_id}/execute/'

    def test_invalid_segment_reference_rejects_receipt(self):
        from orders.addon_payment import verify_receipt
        response = self.fixture.staff.post(self.approve('invalid-segment', 500), {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        refund = OrderAddonRefund.objects.get()
        person = refund.proposal.participants.get()
        person.share_plan[0]['segment_id'] = []
        person.save(update_fields=['share_plan'])
        with self.assertRaisesMessage(ValidationError, '加购退款履约段分摊凭证异常'):
            verify_receipt(refund.payment)

    def test_confirmed_refunds_restore_original_sources_and_deduct_pending_earnings_once(self):
        buyer = self.fixture.fixture.client
        checkin_before = buyer.get('/api/users/checkin/').data['data']['today_spend']
        first_url = self.approve('refund-one', 500)
        before = self.fixture.staff.get(self.fixture.staff_url)
        self.assertEqual(before.status_code, 200, before.data)
        self.assertIsNone(before.data['data'][0]['execution_receipt'])
        first = self.fixture.staff.post(first_url, {}, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(buyer.get('/api/users/checkin/').data['data']['today_spend'], checkin_before - 500)
        self.assertTrue(first.data['data']['refund_executed'])
        refund = OrderAddonRefund.objects.get()
        self.assertEqual(refund.buyer_coin_units_per_coin, 10)
        Transaction.objects.filter(pk=refund.buyer_transaction_id).update(coin_units_per_coin=100)
        checkin = buyer.get('/api/users/checkin/')
        self.assertEqual((checkin.status_code, checkin.data.get('errorCode')), (503, 'CHECKIN_SPEND_REVIEW'))
        Transaction.objects.filter(pk=refund.buyer_transaction_id).update(coin_units_per_coin=10)
        receipt = {'refund_id': refund.pk, 'buyer_transaction_id': refund.buyer_transaction_id,
                   'amount_raw': 500, 'executed_at': refund.created_at}
        self.assertEqual(first.data['data']['execution_receipt'], receipt)
        retry = self.fixture.staff.post(first_url, {}, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['data']['execution_receipt'], receipt)
        read_only = staff_client(['order:view'])
        listed = read_only.get(self.fixture.staff_url)
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['data'][0]['execution_receipt'], receipt)
        self.assertEqual(read_only.post(first_url, {}, format='json').status_code, 403)
        for client in (self.fixture.fixture.client, self.fixture.fixture.provider_client):
            details = client.get(self.fixture.user_url + f'{refund.proposal_id}/')
            self.assertEqual(details.status_code, 200, details.data)
            self.assertTrue(details.data['data']['refund_executed'])
            self.assertNotIn('execution_receipt', details.data['data'])
        self.assertEqual((refund.amount, refund.addon_pending_deduction, refund.main_pending_deduction), (500, 500, 0))
        self.assertEqual(OrderAddonRefund.objects.filter(proposal_id=refund.proposal_id).count(), 1)
        self.assertEqual(list(refund.earning_deductions.values_list('payment_id', 'amount')), [(self.fixture.payment.pk, 500)])
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 2000)
        self.assertEqual(Transaction.objects.filter(wallet=self.fixture.wallet, tx_type='REFUND').count(), 1)
        history = self.fixture.fixture.client.get('/api/wallet/transactions/')
        self.assertEqual(history.status_code, 200, history.data)
        own_refund = next(item for item in history.data['data']['transactions'] if item['id'] == refund.buyer_transaction_id)
        self.assertEqual((own_refund['order_id'], own_refund['order_no'], own_refund['addon']['refund_id']),
                         (self.fixture.fixture.order.pk, self.fixture.fixture.order.order_no, refund.pk))
        finance = staff_client(['transaction:view'])
        records = finance.get('/api/admin/transactions/', {'order_no_exact': self.fixture.fixture.order.order_no})
        self.assertEqual(records.status_code, 200, records.data)
        matched = {item['id']: item for item in records.data['data']['list']}
        self.assertIn(self.fixture.payment.buyer_transaction_id, matched)
        self.assertEqual((matched[refund.buyer_transaction_id]['related_order_id'],
                          matched[refund.buyer_transaction_id]['addon']['refund_id']),
                         (self.fixture.fixture.order.pk, refund.pk))

        second_url = self.approve('refund-two', 1000)
        second = self.fixture.staff.post(second_url, {}, format='json')
        self.assertEqual(second.status_code, 200, second.data)
        refund = OrderAddonRefund.objects.order_by('pk').last()
        self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction), (700, 300))
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 3000)
        self.assertEqual(dict(self.fixture.payment.allocations.values_list('kind', 'refunded_amount')),
                         {'PREPAID': 1200, 'GIFT': 200, 'COMPENSATION': 100})
        self.assertEqual(OrderAddonRefund.objects.count(), 2)

    def test_executed_refund_with_unverified_wallet_transaction_has_no_receipt(self):
        execute_url = self.approve('refund-to-review', 500)
        posted = self.fixture.staff.post(execute_url, {}, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)
        refund = OrderAddonRefund.objects.get()
        Transaction.objects.filter(pk=refund.buyer_transaction_id).update(status='FAILED')

        listed = self.fixture.staff.get(self.fixture.staff_url)
        self.assertEqual(listed.status_code, 200, listed.data)
        proposal = listed.data['data'][0]
        self.assertTrue(proposal['refund_executed'])
        self.assertFalse(proposal['execution_available'])
        self.assertIsNone(proposal['execution_receipt'])

        exact = self.fixture.staff.get(execute_url.removesuffix('execute/') + 'execution-receipt/')
        self.assertEqual(exact.status_code, 200, exact.data)
        self.assertTrue(exact.data['data']['refund_executed'])
        self.assertIsNone(exact.data['data']['execution_receipt'])

    def test_original_payment_debit_corruption_keeps_execution_receipt_unknown(self):
        execute_url = self.approve('refund-source-review', 500)
        posted = self.fixture.staff.post(execute_url, {}, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)
        refund = OrderAddonRefund.objects.get()
        debit = self.fixture.payment.buyer_transaction
        receipt_url = execute_url.removesuffix('execute/') + 'execution-receipt/'
        foreign_wallet = Wallet.objects.create(account=self.fixture.fixture.other)
        unrelated_transaction = Transaction.objects.create(
            wallet=debit.wallet,
            amount=1,
            tx_type=Transaction.TxType.ADJUST,
            balance_before=0,
            balance_after=1,
        )
        original = {
            'wallet_id': debit.wallet_id,
            'order_id': debit.order_id,
            'amount': debit.amount,
            'balance_before': debit.balance_before,
            'balance_after': debit.balance_after,
            'reversal_of_id': debit.reversal_of_id,
            'operator_account_id': debit.operator_account_id,
        }

        def assert_receipt_unknown():
            listed = self.fixture.staff.get(self.fixture.staff_url)
            self.assertEqual(listed.status_code, 200, listed.data)
            self.assertIsNone(listed.data['data'][0]['execution_receipt'])
            exact = self.fixture.staff.get(receipt_url)
            self.assertEqual(exact.status_code, 200, exact.data)
            self.assertTrue(exact.data['data']['refund_executed'])
            self.assertIsNone(exact.data['data']['execution_receipt'])

        mutations = (
            ('balance_arithmetic', {'balance_after': debit.balance_after + 1}),
            ('amount', {'amount': debit.amount - 1, 'balance_after': debit.balance_after + 1}),
            ('wallet_owner', {'wallet_id': foreign_wallet.pk}),
            ('order_link', {'order_id': self.fixture.fixture.order.pk}),
            ('reversal_of', {'reversal_of_id': unrelated_transaction.pk}),
            ('operator', {'operator_account_id': self.fixture.fixture.other.pk}),
        )
        for name, changes in mutations:
            with self.subTest(name=name):
                Transaction.objects.filter(pk=debit.pk).update(**changes)
                try:
                    assert_receipt_unknown()
                finally:
                    Transaction.objects.filter(pk=debit.pk).update(**original)

        reversal = Transaction.objects.create(
            wallet=debit.wallet,
            amount=-debit.amount,
            tx_type=debit.tx_type,
            balance_before=0,
            balance_after=-debit.amount,
            reversal_of=debit,
        )
        try:
            assert_receipt_unknown()
        finally:
            reversal.delete()
            unrelated_transaction.delete()

    def test_exact_execution_receipt_checks_staff_and_never_writes_to_the_ledger(self):
        execute_url = self.approve('refund-for-readback', 500)
        receipt_url = execute_url.removesuffix('execute/') + 'execution-receipt/'
        reader = staff_client(['order:view'])
        before = reader.get(receipt_url)
        self.assertEqual(before.status_code, 200, before.data)
        self.assertFalse(before.data['data']['refund_executed'])
        self.assertIsNone(before.data['data']['execution_receipt'])

        posted = self.fixture.staff.post(execute_url, {}, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)
        proposal = posted.data['data']
        expected = {
            'order_id': self.fixture.fixture.order.pk,
            'payment_id': self.fixture.payment.pk,
            'proposal_id': proposal['id'],
            'case_id': self.fixture.case.pk,
            'case_request_id': self.fixture.case.client_request_id,
            'refund_executed': True,
            'execution_receipt': proposal['execution_receipt'],
        }
        with CaptureQueriesContext(connection) as queries:
            for _ in range(2):
                shown = reader.get(receipt_url)
                self.assertEqual(shown.status_code, 200, shown.data)
                self.assertEqual(shown.data['data'], expected)
        writes = [row['sql'] for row in queries if row['sql'].split()[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}]
        self.assertEqual(writes, [])
        self.assertEqual(self.fixture.staff.get(receipt_url).data['data'], expected)
        self.assertEqual(staff_client(['service:view']).get(receipt_url).status_code, 403)
        for client in (self.fixture.fixture.client, self.fixture.fixture.provider_client):
            self.assertEqual(client.get(receipt_url).status_code, 403)
        self.assertEqual(reader.get(receipt_url.replace(f"/payments/{self.fixture.payment.pk}/",
            f"/payments/{self.fixture.payment.pk + 1}/")).status_code, 404)
        self.assertEqual(reader.get(receipt_url.replace(f"/orders/{expected['order_id']}/",
            f"/orders/{expected['order_id'] + 1}/")).status_code, 404)
        self.assertEqual(reader.get(receipt_url.replace(f"/refund-proposals/{proposal['id']}/",
            f"/refund-proposals/{proposal['id'] + 1}/")).status_code, 404)
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 2000)
        self.assertEqual(Transaction.objects.filter(wallet=self.fixture.wallet, tx_type='REFUND').count(), 1)

    def test_unconfirmed_proposal_and_unprivileged_operator_do_not_refund(self):
        proposal = self.fixture.staff.post(self.fixture.staff_url, self.fixture.body, format='json')
        url = self.fixture.staff_url + f"{proposal.data['data']['id']}/execute/"
        self.assertEqual(self.fixture.fixture.denied.post(url, {}, format='json').status_code, 403)
        self.assertEqual(self.fixture.staff.post(url, {}, format='json').status_code, 400)
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 1500)
        self.assertFalse(OrderAddonRefund.objects.exists())

    def test_funding_rebalance_failure_rolls_back_wallet_and_refund_sources(self):
        url = self.approve('failed-rebalance', 500)
        with patch('orders.addon_funding_release.record_addon_funding_release',
                   side_effect=ValidationError('补资核算失败')):
            response = self.fixture.staff.post(url, {}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 1500)
        self.assertFalse(OrderAddonRefund.objects.exists())
        self.assertEqual(sum(self.fixture.payment.allocations.values_list('refunded_amount', flat=True)), 0)
        self.assertEqual(Transaction.objects.filter(wallet=self.fixture.wallet, tx_type='REFUND').count(), 0)

    def test_refund_uses_other_addon_pending_earnings_before_main_order(self):
        client = self.fixture.fixture.client
        self.fixture.case.status = 'RESOLVED'
        self.fixture.case.save(update_fields=['status'])
        payload = {**self.fixture.fixture.payload, 'request_id': 'second-addon', 'quantity': 1,
                   'expected_amount': 500, 'gift_balance_amount': 100, 'compensation_balance_amount': 0}
        response = client.post(self.fixture.fixture.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        second_intent = response.data['data']['id']
        response = client.post(self.fixture.fixture.url + f'{second_intent}/pay/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        second_payment = response.data['data']['payment_id']
        self.fixture.case.status = 'OPEN'
        self.fixture.case.save(update_fields=['status'])
        url = self.approve('refund-whole-first', 1500)
        response = self.fixture.staff.post(url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        refund = OrderAddonRefund.objects.get()
        self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction), (1500, 0))
        self.assertEqual(dict(refund.earning_deductions.values_list('payment_id', 'amount')),
                         {self.fixture.payment.pk: 1200, second_payment: 300})

    def limit_main_income(self):
        # 退款按实际履约段核对可扣额，主单分配和该段快照须一致。
        fixture = self.fixture.fixture
        fixture.order.providers.filter(provider_account=fixture.provider).update(commission_rate=99, provider_income=100)
        snapshot = fixture.segment.financial_snapshot
        snapshot.commission_rate = 99
        snapshot.income_at_entry = 100
        snapshot.save(update_fields=['commission_rate', 'income_at_entry'])

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    @integration_gates.ordinary_settlement
    def test_refund_uses_wallet_then_verified_cash_deposit_and_records_deficit(self):
        profile = self.fixture.fixture.provider_user.escort_profile
        profile.deposit_mode = 'CASH'
        profile.deposit_paid = 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.limit_main_income()
        wallet = get_wallet(account=self.fixture.fixture.provider, user=self.fixture.fixture.provider_user)
        wallet.balance = 100
        wallet.save(update_fields=['balance'])
        registrar = staff_client(['escort:view', 'escort:deposit_topup'])
        topup = registrar.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
            'amount': 100, 'reason': '核验线下补差', 'reference': 'addon-deposit-1',
            'client_request_id': 'addon-cash-1'}, format='multipart')
        self.assertEqual(topup.status_code, 200, topup.data)
        platform_before = get_platform_wallet().balance
        url = self.approve('refund-uses-deposit', 1500)
        response = self.fixture.staff.post(url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        refund = OrderAddonRefund.objects.get()
        self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction,
                          refund.wallet_deduction, refund.deposit_deduction), (1200, 100, 100, 100))
        wallet.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual((wallet.balance, profile.deposit_paid, get_platform_wallet().balance),
                         (0, 0, platform_before - 100))
        history = self.fixture.fixture.provider_client.get('/api/wallet/transactions/')
        self.assertEqual(history.status_code, 200, history.data)
        own_refund = next(item for item in history.data['data']['transactions'] if item['id'] == refund.provider_transaction_id)
        self.assertEqual((own_refund['order_id'], own_refund['addon']['refund_id']),
                         (self.fixture.fixture.order.pk, refund.pk))
        deficit = RefundDepositDeficit.objects.get(addon_refund=refund)
        self.assertEqual((deficit.amount, deficit.remaining), (100, 100))
        finance = staff_client(['transaction:view'])
        records = finance.get('/api/admin/transactions/', {'order_no_exact': self.fixture.fixture.order.order_no})
        self.assertEqual(records.status_code, 200, records.data)
        matched = {item['id']: item for item in records.data['data']['list']}
        self.assertEqual(matched[deficit.source_store_transaction_id]['addon']['refund_id'], refund.pk)
        self.assertEqual(self.fixture.staff.post(url, {}, format='json').status_code, 200)
        self.assertEqual(RefundDepositDeficit.objects.filter(addon_refund=refund).count(), 1)
        from orders.services import _credit_wallet
        from orders.tests.factories import make_completed_order
        from stores.db import transaction
        from wallet.refund_deposit import apply_released_income
        later = make_completed_order(self.fixture.fixture.boss_user, self.fixture.fixture.provider_user,
            provider_account=self.fixture.fixture.provider, amount=500, payment_status='PAID')
        with transaction.atomic():
            income = _credit_wallet(order=later, amount=200, tx_type='INCOME',
                remark=f'订单收入：{later.order_no}', event='test.order.income', trace_id='addon-deficit-test',
                user_id=profile.user_id, account_id=profile.account_id)
            wallet.refresh_from_db()
            self.assertEqual(apply_released_income(source=income, profile=profile, wallet=wallet), 100)
            self.assertEqual(apply_released_income(source=income, profile=profile, wallet=wallet), 100)
        deficit.refresh_from_db()
        profile.refresh_from_db()
        wallet.refresh_from_db()
        self.assertEqual((deficit.remaining, profile.deposit_paid, wallet.balance), (0, 100, 100))

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    @integration_gates.ordinary_settlement
    def test_insufficient_pending_wallet_and_deposit_leave_everything_unmodified(self):
        profile = self.fixture.fixture.provider_user.escort_profile
        profile.deposit_paid = 0
        profile.save(update_fields=['deposit_paid'])
        self.limit_main_income()
        url = self.approve('insufficient-refund', 1500)
        response = self.fixture.staff.post(url, {}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.fixture.wallet.refresh_from_db()
        self.assertEqual(self.fixture.wallet.balance, 1500)
        self.assertFalse(OrderAddonRefund.objects.exists())
        self.assertEqual(sum(self.fixture.payment.allocations.values_list('refunded_amount', flat=True)), 0)
