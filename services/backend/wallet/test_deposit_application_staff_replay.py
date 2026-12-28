"""Exercise the actual staff replay path for paired historical deposit returns."""
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time
from console.models import AdminAuditLog
from identifiers.models import EntityNumber
from stores.context import store_context
from stores.db import connection
from wallet import test_deposit_clearance, test_wallet_precision_audit
from wallet.models import CashDepositTopup, DepositRefundApplication, IdempotencyKey, Transaction, Wallet
from common.test_pk_alignment import align_store_pks_method


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class DepositApplicationStaffReplayTest(APITransactionTestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE:
        databases.add('store_a')
    reset_sequences = True
    approval = {'request_id': 'staff-original-return', 'reason': '核对原申请后退还'}
    owner_path = '/api/wallet/deposit-applications/'
    owner_request = {'amount': 1000, 'request_id': 'owner-original-return'}

    @contextmanager
    def clock(self, at):
        # The writer records Django time, while MySQL eligibility uses database time.
        database_clock = mysql_settlement_time(at) if connection.vendor == 'mysql' else nullcontext()
        with patch('django.utils.timezone.now', return_value=at), database_clock:
            yield

    def open_store(self, store, host, *, legacy):
        with store_context(store):
            cash = test_deposit_clearance.CashDepositClearanceApiTest
            cash.setUp(self)
            self.client.defaults['HTTP_HOST'] = host
            self.assertEqual(cash.topup(self).data['code'], 0)
            paid = CashDepositTopup.objects.get(profile=self.profile)
            owner = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
            staff = cash.refund_client(self)
            staff.defaults['HTTP_HOST'] = host
            opened = owner.post(self.owner_path, self.owner_request, format='json')
            self.assertEqual((opened.status_code, opened.data['data']['status']), (200, 'PENDING'), opened.data)
            path = f"/api/admin/deposit-applications/{opened.data['data']['id']}/process/"
            due = paid.created_at + timedelta(days=8)
            with self.clock(due):
                posted = staff.post(path, self.approval, format='json')
            self.assertEqual((posted.status_code, posted.data['code']), (200, 0), posted.data)
            application = DepositRefundApplication.objects.get(pk=opened.data['data']['id'])
            if legacy:
                # Model the pre-receipt schema using the original API's actual paired postings.
                IdempotencyKey.objects.filter(pk=application.processing_request_id).update(
                    scope='deposit_refund', request_fingerprint='', response=None)
                DepositRefundApplication.objects.filter(pk=application.pk).update(processing_request_id=None)
                application.refresh_from_db()
            return staff, path, posted.data, application, paid

    def book(self, store):
        with store_context(store):
            return [list(model.objects.order_by('pk').values()) for model in
                    (Transaction, Wallet, IdempotencyKey, CashDepositTopup, DepositRefundApplication)]

    def refund_again(self, staff, application, paid):
        after = paid.created_at + timedelta(days=9)
        with self.clock(after):
            topup = test_deposit_clearance.CashDepositClearanceApiTest.topup(
                self, amount=1000, reference='BANK-2026-2', client_request_id='later-same-amount-topup')
            self.assertEqual(topup.data['code'], 0, topup.data)
        later_topup = CashDepositTopup.objects.get(pk=topup.data['data']['id']).platform_transaction
        later_at = paid.created_at + timedelta(days=17)
        with self.clock(later_at):
            later = staff.post(f'/api/admin/escorts/{self.profile.pk}/deposit-refund/', {
                'amount': application.amount, 'client_request_id': 'later-independent-return',
                'reason': self.approval['reason']}, format='json')
            self.assertEqual(later.data['code'], 0, later.data)
        later_refund = Transaction.objects.get(pk=later.data['data']['refund_transaction_id'])
        later_debit = Transaction.objects.get(deposit_pair=later_refund)
        return later_topup, later_refund, later_debit

    @align_store_pks_method
    def test_staff_reads_original_pair_and_rejects_later_same_amount(self):
        neighbour, target = test_wallet_precision_audit.WalletPrecisionAuditTests.make_stores(self)
        other_staff, other_path, other_response, other, _ = self.open_store(neighbour, 'sl.esports.club', legacy=False)
        staff, path, _, application, paid = self.open_store(target, 'xa.esports.club', legacy=True)
        self.assertEqual((application.pk, application.refund_transaction_id),
                         (other.pk, other.refund_transaction_id))
        with store_context(target):
            refund = application.refund_transaction
            debit = Transaction.objects.get(deposit_pair=refund)
            self.assertEqual((application.coin_units_per_coin, refund.coin_units_per_coin, debit.coin_units_per_coin),
                             (10, 10, 10))
            self.assertEqual((refund.amount, debit.amount), (1000, -1000))
            rows = DepositRefundApplication.objects.filter(pk=application.pk)
            later_topup, later_refund, later_debit = self.refund_again(staff, application, paid)
            self.assertEqual((later_refund.amount, later_refund.wallet_id, later_refund.deposit_owner_id,
                              later_refund.deposit_business_cycle, later_refund.operator_account_id, later_refund.remark),
                             (refund.amount, refund.wallet_id, refund.deposit_owner_id,
                              refund.deposit_business_cycle, refund.operator_account_id, refund.remark))
            self.assertEqual((later_topup.amount, later_debit.wallet_id), (refund.amount, debit.wallet_id))
            self.assertGreater(later_refund.created_at, application.processed_at)
            self.profile.refresh_from_db()
            paid_before_replay = self.profile.deposit_paid

        original_books = self.book(target), self.book(neighbour)
        replay = staff.post(path, self.approval, format='json')
        self.assertEqual((replay.status_code, replay.data['code'], replay.data['data']['refund_transaction_id']),
                         (200, 0, refund.pk), replay.data)
        debits = Transaction.objects.filter(pk=debit.pk)
        refunds = Transaction.objects.filter(pk=refund.pk)
        for label, records, updates, restored in (
            ('topup', rows, {'refund_transaction_id': later_topup.pk}, {'refund_transaction_id': refund.pk}),
            ('later refund pair', rows, {'refund_transaction_id': later_refund.pk}, {'refund_transaction_id': refund.pk}),
            ('no paired debit', debits,
             {'deposit_pair_id': None}, {'deposit_pair_id': refund.pk}),
            ('unknown original processing time', rows, {'processed_at': None}, {'processed_at': application.processed_at}),
            ('wrong original business cycle', refunds,
             {'deposit_business_cycle': refund.deposit_business_cycle + 1},
             {'deposit_business_cycle': refund.deposit_business_cycle}),
            ('wrong debit unit', debits, {'coin_units_per_coin': 100}, {'coin_units_per_coin': 10}),
            ('wrong debit operator', debits, {'operator_account_id': self.staff_account.pk},
             {'operator_account_id': debit.operator_account_id}),
            ('debit after original processing', debits, {'created_at': later_debit.created_at},
             {'created_at': debit.created_at}),
        ):
            with self.subTest(label=label):
                with store_context(target):
                    records.update(**updates)
                try:
                    denied = staff.post(path, self.approval, format='json')
                    self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                                     (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), denied.data)
                finally:
                    with store_context(target):
                        records.update(**restored)
                self.assertEqual(other_staff.post(other_path, self.approval, format='json').data, other_response)
                self.assertEqual((self.book(target), self.book(neighbour)), original_books)
        self.assertEqual(staff.post(path, self.approval, format='json').data, replay.data)
        with store_context(target):
            self.profile.refresh_from_db()
            self.assertEqual(self.profile.deposit_paid, paid_before_replay)


    def test_legacy_replay_requires_unique_eligible_pair_at_same_microsecond(self):
        stores = test_wallet_precision_audit.WalletPrecisionAuditTests.make_stores(self)
        for store, host, legacy in ((stores[0], 'sl.esports.club', False), (stores[1], 'xa.esports.club', True)):
            with self.subTest(legacy=legacy), store_context(store):
                staff, path, signed, application, paid = self.open_store(store, host, legacy=legacy)
                original_id = application.refund_transaction_id
                _, later_refund, later_debit = self.refund_again(staff, application, paid)
                later_postings = Transaction.objects.filter(pk__in=[later_refund.pk, later_debit.pk])
                # Keep both real postings and their balances. Make only the event clocks tie.
                later_postings.update(created_at=application.processed_at)
                self.assertEqual(set(later_postings.values_list('created_at', flat=True)), {application.processed_at})
                book = self.book(store)
                if not legacy:
                    self.assertEqual(staff.post(path, self.approval, format='json').data, signed)
                    self.assertEqual(self.book(store), book)
                    continue

                for linked_id in (original_id, later_refund.pk):
                    with self.subTest(linked_id=linked_id):
                        DepositRefundApplication.objects.filter(pk=application.pk).update(refund_transaction_id=linked_id)
                        with CaptureQueriesContext(connection) as queries:
                            response = staff.post(path, self.approval, format='json')
                        self.assertEqual((response.status_code, response.data.get('errorCode')),
                                         (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), response.data)
                        self.assertEqual(self.dml_statements(queries), [])
                DepositRefundApplication.objects.filter(pk=application.pk).update(refund_transaction_id=original_id)

                # A tied candidate with a broken posting is outside the original pair contract.
                bad_debit = Transaction.objects.filter(pk=later_debit.pk)
                bad_debit.update(balance_after=later_debit.balance_after + 1)
                book_with_bad_debit = self.book(store)
                audit_before = AdminAuditLog.objects.latest('pk').pk
                with CaptureQueriesContext(connection) as queries:
                    response = staff.post(path, self.approval, format='json')
                self.assertEqual((response.status_code, response.data['data']['refund_transaction_id']),
                                 (200, original_id), response.data)
                writes = self.dml_statements(queries)
                # The audit creates its existing public identifier through the model signal.
                self.assertEqual(len(writes), 2, writes)
                for statement, model in zip(writes, (AdminAuditLog, EntityNumber)):
                    self.assertTrue(statement.lstrip().upper().startswith('INSERT INTO '), writes)
                    self.assertIn(model._meta.db_table, statement)
                audit = AdminAuditLog.objects.get(pk__gt=audit_before)
                self.assertEqual((audit.operator_account_id, audit.operator_id, audit.method, audit.path,
                                  audit.resource, audit.object_id, audit.request_body, audit.status_code),
                                 (application.operator_id, application.refund_transaction.operator_id, 'POST', path,
                                  'deposit-applications', str(application.pk), self.approval, 200))
                self.assertTrue(EntityNumber.objects.filter(
                    entity_type=AdminAuditLog._meta.label_lower, entity_id=str(audit.pk)).exists())
                self.assertEqual(self.book(store), book_with_bad_debit)
                bad_debit.update(balance_after=later_debit.balance_after)
                self.assertEqual(self.book(store), book)

    @align_store_pks_method
    def test_owner_replay_requires_original_refund_evidence(self):
        neighbour, target = test_wallet_precision_audit.WalletPrecisionAuditTests.make_stores(self)
        _, _, _, other, _ = self.open_store(neighbour, 'sl.esports.club', legacy=False)
        staff, _, _, application, paid = self.open_store(target, 'xa.esports.club', legacy=True)
        self.assertEqual((application.pk, application.refund_transaction_id),
                         (other.pk, other.refund_transaction_id))
        with store_context(neighbour):
            other_owner = APIClient(HTTP_HOST='sl.esports.club',
                                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(other.account)[0])
        with store_context(target):
            owner = APIClient(HTTP_HOST='xa.esports.club',
                              HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(application.account)[0])
            later_topup, later_refund, later_debit = self.refund_again(staff, application, paid)
            self.assertEqual(later_refund.created_at, later_debit.created_at)
            archived_refund_id = application.refund_transaction_id
            original_debit = Transaction.objects.get(deposit_pair_id=archived_refund_id)
            self.profile.refresh_from_db()
            paid_before = self.profile.deposit_paid

        books = self.book(neighbour), self.book(target)
        legacy = owner.post(self.owner_path, self.owner_request, format='json')
        signed = other_owner.post(self.owner_path, self.owner_request, format='json')
        for response, expected in ((legacy, application), (signed, other)):
            self.assertEqual((response.status_code, response.data['data']['status'],
                              response.data['data']['refund_transaction_id']),
                             (200, 'REFUNDED', expected.refund_transaction_id), response.data)
        self.assertIn(owner.post(self.owner_path, self.owner_request, format='json',
                                 HTTP_HOST='sl.esports.club').status_code, (401, 403))

        original = DepositRefundApplication.objects.filter(pk=application.pk)
        debit = Transaction.objects.filter(pk=original_debit.pk)
        later_postings = Transaction.objects.filter(pk__in=[later_refund.pk, later_debit.pk])
        for label, rows, changed, restored in (
            ('valid neighbour with no local link', original, {'refund_transaction_id': None},
             {'refund_transaction_id': archived_refund_id}),
            ('same amount topup', original, {'refund_transaction_id': later_topup.pk},
             {'refund_transaction_id': archived_refund_id}),
            ('later refund pair', original, {'refund_transaction_id': later_refund.pk},
             {'refund_transaction_id': archived_refund_id}),
            ('ambiguous copies at original processing time', later_postings, {'created_at': application.processed_at},
             {'created_at': later_refund.created_at}),
            ('broken pair', debit, {'deposit_pair_id': None}, {'deposit_pair_id': archived_refund_id}),
            ('wrong operator', debit, {'operator_account_id': self.staff_account.pk},
             {'operator_account_id': original_debit.operator_account_id}),
            ('wrong cycle', debit, {'deposit_business_cycle': application.business_cycle + 1},
             {'deposit_business_cycle': application.business_cycle}),
            ('wrong unit', debit, {'coin_units_per_coin': 100}, {'coin_units_per_coin': 10}),
        ):
            with self.subTest(label=label), store_context(target):
                rows.update(**changed)
                try:
                    denied = owner.post(self.owner_path, self.owner_request, format='json')
                    self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                                     (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), denied.data)
                finally:
                    rows.update(**restored)
        self.assertEqual(owner.post(self.owner_path, self.owner_request, format='json').data, legacy.data)
        self.assertEqual(other_owner.post(self.owner_path, self.owner_request, format='json').data, signed.data)
        self.assertEqual((self.book(neighbour), self.book(target)), books)
        with store_context(target):
            self.profile.refresh_from_db()
            self.assertEqual(self.profile.deposit_paid, paid_before)

    def dml_statements(self, queries):
        return [item['sql'] for item in queries
                if item['sql'].lstrip().split(maxsplit=1)[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}]
