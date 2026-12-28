from contextlib import ExitStack
from datetime import timedelta

from django.db import connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from club_accounts.models import ClubAccount
from console.models import AdminAuditLog
from engagement.confirmation import aftersale_deadline
from engagement.models import DefaultPaymentSource
from orders.main_order_waiver import AUDIT_RESOURCE, PERMISSION, SCOPE
from orders.models import AfterSale
from orders.tests import test_main_order_waiver as waiver_fixtures
from orders.tests import test_release_flow as flow
from orders.tests.test_main_order_waiver import STORE_ALIAS, WAIVER_SETTINGS, WaiverFixture, waiver_store
from stores.context import resolve_store, store_context
from stores.models import Store
from wallet.models import IdempotencyKey, Wallet
from common.test_pk_alignment import align_store_pks_case


@override_settings(**WAIVER_SETTINGS)
@align_store_pks_case
class MainOrderWaiverReceiptTest(WaiverFixture, APITransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.enterContext(store_context(waiver_store('shenglang', STORE_ALIAS)))
        self.prepare_store('sl.esports.club')

    def read(self, order_id, *, client=None, client_request_id=None, **request_options):
        client = self.client if client is None else client
        params = {'order_id': order_id}
        if client_request_id is not None:
            params['client_request_id'] = client_request_id
        with ExitStack() as stack:
            queries = [stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in self.databases]
            response = client.get(self.route, params, **request_options)
        writes = []
        for captured in queries:
            for entry in captured:
                sql = entry['sql'].upper().strip()
                if sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE ')) or (
                        'FOR UPDATE' in sql or 'LOCK IN SHARE MODE' in sql):
                    writes.append(sql)
        self.assertEqual(writes, [])
        return response

    def assert_receipt(self, order, body, original, **request_options):
        response = self.read(order.pk, **request_options)
        self.assertEqual(response.status_code, 200, response.json())
        keys = ('status', 'approval_id', 'case_id', 'payment_id', 'refund_amount', 'coin_units_per_coin')
        outcome = 'shortfall' if original['status'] == 'PENDING_FUNDS' else 'refund_id'
        self.assertEqual(self.ok(response), {
            'order_id': order.pk, 'client_request_id': body['client_request_id'],
            **{key: original[key] for key in (*keys, outcome)},
        })
        self.assertIn('no-store', response.headers['Cache-Control'])

    def assert_denied(self, response, status):
        self.assertEqual(response.status_code, status, response.json())
        self.assertNotIn('data', response.json())

    def submit_partial(self, order, amount, key):
        body = self.payload(order, refund_amount=amount, client_request_id=key, reason='同店审批部分免单')
        return body, self.ok(self.client.post(self.route, body, format='json'))

    def assert_partial_credits(self, order, expected):
        credits = list(order.refund_records.order_by('pk').values_list(
            'client_request_id', 'operator_account_id', 'pk', 'customer_transaction__amount',
        ))
        self.assertEqual(credits, expected)
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual(source.refunded_amount, sum(amount for _, _, _, amount in expected))

    def test_owner_reads_pending_then_posted_with_current_waiver_permission(self):
        order = self.completed_order(available=190)
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '隔离原售后工单', 'client_request_id': 'waiver-case-before-approval',
        }, format='json'))
        approver = self.seeded_approver('aftersale')
        role = approver.admin_membership.roles.get()
        role.permissions = [PERMISSION]
        role.save(update_fields=['permissions'])
        self.login(approver)
        body = self.payload(order, refund_amount=10000, coin_units_per_coin=100)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['case_id'], pending['shortfall']),
                         ('PENDING_FUNDS', case['id'], 10))
        self.assert_receipt(order, body, pending)
        Store.objects.filter(slug='shenglang').update(initialized_at=timezone.now())
        resolve_store('shenglang')
        self.assert_receipt(order, body, pending, HTTP_HOST='admin.esports.club')

        # Another staff member's grant does not give access to the original receipt.
        self.login(self.admin)
        self.assert_denied(self.read(order.pk), 404)
        self.login(approver)
        role.permissions = ['order:view']
        role.save(update_fields=['permissions'])
        self.assert_denied(self.read(order.pk), 403)
        role.permissions = [PERMISSION]
        role.save(update_fields=['permissions'])

        cutoff = aftersale_deadline(order) + timedelta(seconds=1)
        with flow.settlement_time(cutoff):
            self.fund_provider(10, 'waiver-receipt-funds-supplement')
            self.login(approver)
            self.assert_receipt(order, body, pending)
            self.assertFalse(order.refund_records.exists())
            posted = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((posted['status'], posted['approval_id']), ('POSTED', pending['approval_id']))
            self.assert_receipt(order, body, posted)
            self.assert_receipt(order, body, posted)

        refund = order.refund_records.get()
        self.assertEqual((refund.pk, refund.customer_transaction.amount), (posted['refund_id'], 1000))
        # Damaged credit evidence must not produce an affirmative receipt.
        credit = refund.customer_transaction
        credit.balance_after += 1
        credit.save(update_fields=['balance_after'])
        conflict = self.read(order.pk)
        self.assert_denied(conflict, 409)
        self.assertEqual(conflict.data['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        credit.balance_after -= 1
        credit.save(update_fields=['balance_after'])

        actor = self.accounts[approver.pk]
        ClubAccount.objects.filter(pk=actor.pk).update(business_cycle=actor.business_cycle + 1)
        actor.refresh_from_db(fields=['business_cycle'])
        self.login(approver)
        self.assert_denied(self.read(order.pk), 404)

    def test_same_number_in_another_store_has_no_receipt(self):
        order, _, pending = self.pending_waiver()
        original_actor = self.accounts[self.admin.pk]
        original_client = self.client
        with store_context(waiver_store('xinan', 'store_b')):
            self.prepare_store('xa.esports.club')
            other_order = self.completed_order()
            case = AfterSale.objects.create(order=other_order, account=self.buyer,
                                            reason='隔离普通结案', status='RESOLVED')
            self.login(self.admin)
            self.assertEqual((other_order.pk, case.pk, self.accounts[self.admin.pk].pk),
                             (order.pk, pending['case_id'], original_actor.pk))
            self.assert_denied(self.read(order.pk), 404)
            self.assert_denied(self.read(order.pk, HTTP_HOST='sl.esports.club'), 401)
            self.assert_denied(self.read(order.pk, client=original_client, HTTP_HOST='xa.esports.club'), 401)

    def test_original_key_and_pending_amount_must_reconcile(self):
        order, body, pending = self.pending_waiver()
        receipt = IdempotencyKey.objects.get(scope=SCOPE, request_id=body['client_request_id'])
        fingerprint = receipt.request_fingerprint
        for fields in ({'request_id': 'different-key'}, {'request_fingerprint': '0' * 64},
                       {'response': {**pending, 'shortfall': pending['shortfall'] + 1}}):
            with self.subTest(field=next(iter(fields))):
                IdempotencyKey.objects.filter(pk=receipt.pk).update(**fields)
                response = self.read(order.pk)
                self.assert_denied(response, 409)
                self.assertEqual(response.data['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
                IdempotencyKey.objects.filter(pk=receipt.pk).update(
                    request_id=body['client_request_id'], request_fingerprint=fingerprint, response=pending,
                )
        self.assert_receipt(order, body, pending)
        self.assert_denied(self.read(order.pk + 1), 404)
        for value in (0, 2**63, 'invalid'):
            self.assert_denied(self.read(value), 400)

    def test_same_approver_uses_each_original_key_for_partials(self):
        order = self.completed_order()
        self.login(self.admin)
        first_key, second_key = 'waiver-read-first-30', 'waiver-read-second-20'
        first_body, first = self.submit_partial(order, 300, first_key)
        second_body, second = self.submit_partial(order, 200, second_key)
        self.assertEqual((first['status'], second['status']), ('POSTED', 'POSTED'))
        self.assertEqual((first['case_id'], first['payment_id']), (second['case_id'], second['payment_id']))
        self.assertNotEqual(first['approval_id'], second['approval_id'])
        self.assertNotEqual(first['refund_id'], second['refund_id'])
        self.assertEqual(order.aftersales.get().client_request_id, second_key)

        missing_key = self.read(order.pk)
        self.assert_denied(missing_key, 409)
        self.assertEqual(missing_key.json()['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        for key, body, receipt in ((second_key, second_body, second), (first_key, first_body, first)):
            with self.subTest(key=key):
                self.assert_receipt(order, body, receipt, client_request_id=key)
        with self.subTest(key='unknown'):
            self.assert_denied(self.read(order.pk, client_request_id='waiver-read-missing'), 404)
        with self.subTest(key='different case'):
            self.assert_denied(self.read(order.pk, client_request_id=first_key.upper()), 404)
        for invalid in ('', ' ' + first_key, 'x' * 65, 'auto:reserved', [first_key, second_key]):
            with self.subTest(invalid=invalid):
                self.assert_denied(self.read(order.pk, client_request_id=invalid), 400)

        actor_id = self.accounts[self.admin.pk].pk
        self.assert_partial_credits(order, [(first_key, actor_id, first['refund_id'], 300),
                                            (second_key, actor_id, second['refund_id'], 200)])
        saved = dict(IdempotencyKey.objects.filter(account_id=actor_id, scope=SCOPE)
                     .values_list('request_id', 'response'))
        self.assertEqual(saved, {first_key: first, second_key: second})

    def test_reads_each_original_receipt_after_cumulative_full_waiver(self):
        order = self.completed_order(available=190)
        payment = order.transactions.get(tx_type='PAY')
        self.login(self.admin)
        receipts = [self.submit_partial(order, amount, f'waiver-receipt-final-{amount}')
                    for amount in (300, 200)]
        body, pending = self.submit_partial(order, 500, 'waiver-receipt-final-500')
        key = body['client_request_id']
        self.assertEqual((pending['status'], pending['shortfall'], pending['payment_id'],
                          pending['remaining_refundable']), ('PENDING_FUNDS', 10, payment.pk, 0))
        self.assert_receipt(order, body, pending, client_request_id=key)
        other = self.seeded_approver('aftersale')
        self.login(other)
        self.assert_denied(self.client.post(self.route, body, format='json'), 409)
        self.assert_denied(self.read(order.pk, client_request_id=key), 404)
        self.login(self.admin)
        actor_id = self.accounts[self.admin.pk].pk
        saved = IdempotencyKey.objects.get(scope=SCOPE, account_id=actor_id, request_id=key)
        approval = AdminAuditLog.objects.get(pk=pending['approval_id'])
        terms = approval.request_body
        self.assertEqual((approval.operator_account_id, terms['payment_id'], terms['request_id'],
                          terms['approved_amount'], terms['fingerprint']),
                         (actor_id, payment.pk, key, 500, saved.request_fingerprint))
        saved.response = {**pending, 'remaining_refundable': 10}
        saved.save(update_fields=['response'])
        self.assert_denied(self.read(order.pk, client_request_id=key), 409)
        saved.response = pending
        saved.save(update_fields=['response'])
        credits = [(request['client_request_id'], actor_id, result['refund_id'], request['refund_amount'])
                   for request, result in receipts]
        self.assert_partial_credits(order, credits)
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_after + 500)

        self.fund_provider(10, 'waiver-cumulative-supplement')
        self.login(self.admin)
        posted = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((posted['status'], posted['approval_id'], posted['payment_id']),
                         ('POSTED', pending['approval_id'], payment.pk))
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'REFUNDED'))
        for request, receipt in (*receipts, (body, posted)):
            self.assert_receipt(order, request, receipt, client_request_id=request['client_request_id'])
        self.assert_partial_credits(order, [*credits, (key, actor_id, posted['refund_id'], 500)])
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_before)

    def test_two_approvers_read_only_their_own_partial_key(self):
        order = self.completed_order(available=140)
        self.login(self.admin)
        first_key, second_key = 'waiver-read-owner-30', 'waiver-read-other-65'
        first_body, first = self.submit_partial(order, 300, first_key)
        other = self.seeded_approver('aftersale')
        self.login(other)
        payment = order.transactions.get(tx_type='PAY')
        first_case = order.aftersales.values('client_request_id', 'status', 'history').get()
        original_ledger = list(order.transactions.order_by('pk').values_list('pk', 'amount'))
        duplicate = self.payload(order, refund_amount=650, client_request_id=first_key)
        rejected = self.client.post(self.route, duplicate, format='json')
        self.assert_denied(rejected, 409)
        self.assertIn('此操作编号已用于其他请求', str(rejected.data))
        self.assert_denied(self.read(order.pk, client_request_id=first_key), 404)
        self.assertFalse(IdempotencyKey.objects.filter(account=self.accounts[other.pk], request_id=first_key).exists())
        self.assertEqual(list(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(order.pk))
                              .values_list('pk', flat=True)), [first['approval_id']])
        self.assertEqual(order.aftersales.values('client_request_id', 'status', 'history').get(), first_case)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'amount')), original_ledger)
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_after + 300)

        second_body, pending = self.submit_partial(order, 650, second_key)
        self.assertEqual((first['status'], pending['status'], pending['shortfall']), ('POSTED', 'PENDING_FUNDS', 10))
        self.assertEqual((first['case_id'], first['payment_id']), (pending['case_id'], pending['payment_id']))
        self.assertNotEqual(first['approval_id'], pending['approval_id'])
        self.assertEqual(order.aftersales.get().client_request_id, second_key)

        first_id, second_id = (self.accounts[user.pk].pk for user in (self.admin, other))
        self.assertNotEqual(first_id, second_id)
        with self.subTest(stage='pending', key=second_key):
            self.assert_receipt(order, second_body, pending, client_request_id=second_key)
        self.login(self.admin)
        with self.subTest(stage='pending', key=first_key):
            self.assert_receipt(order, first_body, first, client_request_id=first_key)
        self.fund_provider(10, 'partial-waiver-read-supplement')
        self.login(other)
        with self.subTest(stage='supplemented'):
            self.assert_receipt(order, second_body, pending, client_request_id=second_key)
        self.assert_partial_credits(order, [(first_key, first_id, first['refund_id'], 300)])

        second = self.ok(self.client.post(self.route, second_body, format='json'))
        self.assertEqual((second['status'], second['approval_id']), ('POSTED', pending['approval_id']))
        self.assertNotEqual(first['refund_id'], second['refund_id'])
        self.assertEqual(self.ok(self.client.post(self.route, second_body, format='json')), second)
        self.assert_denied(self.client.post(
            self.route, {**second_body, 'reason': '更换原审批说明'}, format='json'), 409)
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_after + 950)
        for user, body, receipt, foreign_key in (
                (self.admin, first_body, first, second_key), (other, second_body, second, first_key)):
            self.login(user)
            key = body['client_request_id']
            with self.subTest(key=key, access='own'):
                self.assert_receipt(order, body, receipt, client_request_id=key)
            with self.subTest(key=foreign_key, access='other approver'):
                self.assert_denied(self.read(order.pk, client_request_id=foreign_key), 404)

        self.login(other)
        role = other.admin_membership.roles.get()
        role.permissions = ['order:view']
        role.save(update_fields=['permissions'])
        self.assert_denied(self.read(order.pk, client_request_id=second_key), 403)
        self.assert_partial_credits(order, [(first_key, first_id, first['refund_id'], 300),
                                            (second_key, second_id, second['refund_id'], 650)])
        saved = dict(IdempotencyKey.objects.filter(scope=SCOPE).values_list('request_id', 'response'))
        self.assertEqual(saved, {first_key: first, second_key: second})

        self.login(self.admin)
        original_client = self.client
        with store_context(waiver_store('xinan', 'store_b')):
            self.prepare_store('xa.esports.club')
            other_order = self.completed_order()
            self.login(self.admin)
            self.assertEqual((other_order.pk, self.accounts[self.admin.pk].pk), (order.pk, first_id))
            self.assert_denied(self.read(other_order.pk, client_request_id=first_key), 404)
            self.assert_denied(self.read(order.pk, client_request_id=first_key, HTTP_HOST='sl.esports.club'), 401)
            self.assert_denied(self.read(order.pk, client_request_id=first_key, client=original_client,
                                         HTTP_HOST='xa.esports.club'), 401)
            self.assert_partial_credits(other_order, [])

    def test_historical_pending_duplicate_conflicts_without_touching_original_credit(self):
        order = self.completed_order(available=140)
        payment = order.transactions.get(tx_type='PAY')
        self.login(self.admin)
        key = 'waiver-old-duplicate'
        first_body, first = self.submit_partial(order, 300, key)
        other = self.seeded_approver('aftersale')
        self.login(other)
        body, pending = self.submit_partial(order, 650, 'waiver-old-pending')
        self.assert_receipt(order, body, pending, client_request_id=body['client_request_id'])

        # Reproduce a pending approval from before the order-level collision check.
        approval = AdminAuditLog.objects.get(pk=pending['approval_id'])
        approval.request_body = {**approval.request_body, 'request_id': key, 'case_request_id': key}
        approval.save(update_fields=['request_body'])
        IdempotencyKey.objects.filter(account=self.accounts[other.pk], request_id=body['client_request_id']).update(
            request_id=key)
        case = order.aftersales.get()
        case.history[-1] = {**case.history[-1], 'client_request_id': key}
        case.client_request_id = key
        case.save(update_fields=['history', 'client_request_id'])
        self.fund_provider(10, 'waiver-old-duplicate-supplement')

        self.login(other)
        self.assert_denied(self.read(order.pk, client_request_id=key), 409)
        self.assert_denied(self.client.post(self.route, {**body, 'client_request_id': key}, format='json'), 409)
        self.login(self.admin)
        self.assert_receipt(order, first_body, first, client_request_id=key)
        self.assertEqual(self.ok(self.client.post(self.route, first_body, format='json')), first)
        self.assert_partial_credits(order, [(key, self.accounts[self.admin.pk].pk, first['refund_id'], 300)])
        self.assertEqual(list(order.transactions.order_by('pk').values_list('amount', flat=True)), [-1000, 300])
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_after + 300)
        self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 150)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.deposit_paid, 100)
        approval.refresh_from_db()
        self.assertEqual(approval.request_body['request_id'], key)
        self.assertEqual(IdempotencyKey.objects.get(account=self.accounts[other.pk], request_id=key).response, pending)

    def test_first_partial_pending_uses_its_original_hundredth_book(self):
        waiver_fixtures.MainOrderWaiverTest.use_hundredth_wallets(self)
        order = self.completed_order(available=140)
        self.login(self.admin)
        key = 'waiver-read-hundredth-pending'
        body = self.payload(order, refund_amount=9500, coin_units_per_coin=100,
                            reason='按原百分位审批部分免单', client_request_id=key)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 100))
        self.assert_receipt(order, body, pending, client_request_id=key)
        self.assert_denied(self.read(order.pk), 409)

        actor_id = self.accounts[self.admin.pk].pk
        receipt = IdempotencyKey.objects.get(scope=SCOPE, request_id=key, account_id=actor_id)
        receipt.response = {**pending, 'remaining_refundable': pending['remaining_refundable'] + 100}
        receipt.save(update_fields=['response'])
        conflict = self.read(order.pk, client_request_id=key)
        self.assert_denied(conflict, 409)
        self.assertEqual(conflict.json()['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        self.assert_partial_credits(order, [])
