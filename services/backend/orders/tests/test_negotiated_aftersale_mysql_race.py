"""The boss's committed in-service case wins over waiting transfer and completion."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from unittest import skipUnless

from django.db import close_old_connections, connection, connections, transaction
from django.test import override_settings
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.tokens import issue_account_tokens
from orders.tests import test_release_flow as flow
from orders.tests.test_negotiated_transfer_refund import SEGMENT_TRANSFER, TransferredService
from orders.tests import test_segment_settlement_credit as credits
from wallet.models import Transaction, Wallet
from common.mysql_test_support import mysql_locking_statements


@skipUnless(connection.vendor == 'mysql', 'Requires real MySQL row locks')
@override_settings(**SEGMENT_TRANSFER, REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
                   LEGACY_FORCE_AUTH_COMPAT=False)
class NegotiatedAfterSaleMySQLRaceTest(TransferredService, APITransactionTestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order
    act = credits.SegmentSettlementCreditTest.act
    review = credits.SegmentSettlementCreditTest.review
    submit_and_approve = credits.SegmentSettlementCreditTest.submit_and_approve
    mature = credits.SegmentSettlementCreditTest.mature
    settle = credits.SegmentSettlementCreditTest.settle

    def aftersale_waiting_for(self, order, operation, *, incoming=None):
        actor = self.admin if incoming else self.boss
        token = issue_account_tokens(self.accounts[actor.pk])[0]

        def submit():
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                if incoming:
                    return client.post('/api/admin/aftersales/open-negotiation/', {
                        'order_id': order.pk, 'affected_provider_account_ids': [incoming.pk],
                        'reason': '老板联系后申请协商', 'client_request_id': 'after-operation-case',
                    }, format='json').data
                return client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
                    'reason': '服务安排需要客服处理', 'client_request_id': 'after-operation-case',
                }, format='json').data
            finally:
                close_old_connections()

        observer = connections['default'].copy()
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with transaction.atomic():
                    self.ok(operation())
                    future = pool.submit(submit)
                    deadline = monotonic() + 15
                    while monotonic() < deadline:
                        if mysql_locking_statements(observer, 'orders_order'):
                            break
                        sleep(.03)
                    else:
                        self.fail('售后请求未等待订单锁')
                result = future.result(timeout=25)
        finally:
            observer.close()
        self.assertEqual(result['code'], 0, result)
        return result['data']

    def test_transfer_commits_first_then_aftersale_attaches_to_latest_participant(self):
        order, incoming = self.start_transferred_service()
        replacement = self.replacement('并发转单后接手陪玩')
        account = self.accounts[replacement.pk]
        case = self.aftersale_waiting_for(order, lambda: self.transfer(order.pk, incoming, replacement,
            original_share={'retained': 3000, 'transferred': 3000, 'agreement': '双方确认再次转单份额'}),
            incoming=account)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('IN_SERVICE', account.pk))
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'OPEN')
        self.assertTrue(order.providers.filter(provider_account=account, released_at__isnull=True).exists())
        active = APIClient()
        active.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        detail = self.ok(active.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(detail['completion_block_reason'], '售后处理中，暂不能结单，请等待客服处理')
        self.assertNotIn('COMPLETE', detail['allowed_actions'])
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='REFUND').count(), 0)

    def test_completion_commits_first_then_boss_can_open_completed_order_aftersale(self):
        from orders.models import OrderParticipationSegment, OrderSegmentPersonSettlement
        order, incoming = self.start_transferred_service()
        case = self.aftersale_waiting_for(order, lambda: self.client.post(
            f'/api/orders/orders/{order.pk}/complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        self.assertIsNone(order.settled_at)
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'OPEN')
        for user in (self.provider, incoming):
            segment = OrderParticipationSegment.objects.get(attribution__order=order, provider_account=self.accounts[user.pk])
            self.submit_and_approve(order, segment, user)
        self.assertEqual(list(order.transactions.values_list('tx_type', flat=True)), ['PAY'])
        self.mature(order)
        self.assertEqual(self.settle(order), [])
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                 {'resolution': '服务已核对'}, format='json'))
        self.assertCountEqual(self.settle(order), [self.provider.pk, incoming.pk])
        self.assertEqual(self.settle(order), [])
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 3200)
        credit = OrderSegmentPersonSettlement.objects.get(manifest__order=order, account=self.accounts[incoming.pk])
        self.assertEqual((credit.income_transaction.amount, credit.deposit_debit.amount,
                          credit.deposit_credit.amount), (4800, -2880, 2880))
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 1920)
        self.assertEqual(order.transactions.filter(tx_type='INCOME').count(), 2)
        self.assertFalse(Transaction.objects.filter(order=order, tx_type='REFUND').exists())

    def test_committed_aftersale_blocks_waiting_completion_and_transfer(self):
        order, incoming = self.start_transferred_service()
        replacement = self.replacement('并发接手陪玩')
        replacement_account = self.accounts[replacement.pk]
        admin_token = issue_account_tokens(self.accounts[self.admin.pk])[0]
        incoming_token = issue_account_tokens(self.accounts[incoming.pk])[0]
        before_wallets = list(Wallet.objects.order_by('pk').values_list('pk', 'balance', 'frozen_amount'))
        before_transactions = list(Transaction.objects.order_by('pk').values_list('pk', flat=True))
        transfer = {'transfers': [{'old_provider_id': self.accounts[incoming.pk].pk,
                    'new_provider_id': replacement_account.pk, 'split_type': 'PERCENT', 'split_value': 0,
                    'original_share': {'retained': 3000, 'transferred': 3000, 'agreement': '双方确认再次转单份额'},
                    'penalty_amount': 0}], 'reason': '并发转单'}

        def submit(token, action):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                if action == 'complete':
                    return client.post(f'/api/orders/orders/{order.pk}/complete/',
                                       {'completion_image': flow.screenshot()}, format='multipart').data
                return client.post(f'/api/admin/orders/{order.pk}/transfer/', transfer, format='json').data
            finally:
                close_old_connections()

        observer = connections['default'].copy()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                with transaction.atomic():
                    case = self.open_transfer_case(order, incoming)
                    futures = [pool.submit(submit, incoming_token, 'complete'),
                               pool.submit(submit, admin_token, 'transfer')]
                    deadline = monotonic() + 15
                    while monotonic() < deadline:
                        waits = mysql_locking_statements(observer, 'orders_order')
                        if waits >= 2:
                            break
                        sleep(.03)
                    else:
                        self.fail('两项请求未同时等待订单锁')
                results = [future.result(timeout=25) for future in futures]
        finally:
            observer.close()
        for result in results:
            self.assertEqual(result['code'], 400, result)
            self.assertIn('售后处理中', result['msg'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'IN_SERVICE')
        self.assertIsNone(order.settled_at)
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'OPEN')
        self.assertFalse(order.providers.filter(provider_account=replacement_account).exists())
        self.assertEqual(list(Wallet.objects.order_by('pk').values_list('pk', 'balance', 'frozen_amount')), before_wallets)
        self.assertEqual(list(Transaction.objects.order_by('pk').values_list('pk', flat=True)), before_transactions)
