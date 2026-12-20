from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from club_accounts.tokens import issue_account_tokens
from console.store_roles import CARD_BANK_VERIFIER
from stores.context import store_context
from stores.tests_foundation import admin
from wallet.models import StoreCardReceipt, WalletBookWriteGate
from wallet.money import LEGACY_COIN_UNITS
from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
from wallet.store_card_bank import verify_store_card_bank_reversal
from wallet.store_card_receipts import receipt_key
from wallet.test_store_card_issuance import StoreCardIssuanceFixtures, store_card_test_settings


FUNDING = '/api/admin/store-card-funding/'
HISTORY = FUNDING + 'history/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
@store_card_test_settings
class StoreCardHistoryTest(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')

    def staff_client(self, account):
        token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')

    def opening_sale(self, store):
        self.configure(store=store, threshold=600_000)
        return self.seed_opening(store, bank=True, boss_id=820061)

    def assert_history(self, client, card_id, entries):
        response = client.get(HISTORY, {'card_id': card_id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.json(), {'code': 0, 'data': entries})

    def history_entry(self, receipt, credit=None):
        return {
            'credit_id': credit.pk if credit is not None else None,
            'kind': receipt.kind,
            'recorded_at': receipt.recorded_at.isoformat().replace('+00:00', 'Z'),
            'status': 'VERIFIED' if credit is not None else 'REVIEW_REQUIRED',
            'credited_hundredths': credit.credited_hundredths if credit is not None else None,
        }

    def test_reads_posted_entries_and_leaves_incomplete_evidence_unproven(self):
        sale = self.opening_sale(self.store)
        with store_context(self.store):
            opening = self.credit(sale, 'history-opening')
            card = opening.receipt.card
            renewal = self.seed_renewal(sale, card, 'PILOT-HISTORY-RENEWAL', 14_333)
            renewed = self.credit(renewal, 'history-renewal')
            self.seed_renewal(sale, card, 'PILOT-HISTORY-NOT-POSTED', 12_000)
            legacy = StoreCardReceipt.objects.create(
                card=card, kind='RENEWAL', paid_fen=300, operator=sale.clerk,
                trade_no='PILOT-HISTORY-LEGACY', receipt_key=receipt_key('PILOT-HISTORY-LEGACY'),
            )
            client = self.staff_client(sale.clerk)
        entries = [self.history_entry(opening.receipt, opening), self.history_entry(renewed.receipt, renewed),
                   self.history_entry(legacy)]
        self.assertEqual([entry['credited_hundredths'] for entry in entries], [3_500_000, 143_330, None])
        self.assert_history(client, card.pk, entries)
        with CaptureQueriesContext(connections[self.store.database_alias]) as captured:
            self.assert_history(client, card.pk, entries)
        self.assertTrue(any('wallet_storecardreceipt' in query['sql'].lower() for query in captured))
        self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE '))
                             for query in captured), list(captured))
        for data in ({}, {'card_id': 0}, {'card_id': [card.pk, card.pk]},
                     {'card_id': card.pk, 'trade_no': sale.entry.trade_no}):
            self.assertEqual(client.get(HISTORY, data).status_code, 400)
        self.assertEqual(client.post(HISTORY, {'card_id': card.pk}, format='json').status_code, 405)

        with store_context(self.store):
            StoreCardReceipt.objects.filter(pk=renewed.receipt_id).update(paid_fen=14_334)
        entries[1].update(status='REVIEW_REQUIRED', credited_hundredths=None)
        self.assert_history(client, card.pk, entries)

    def test_same_card_number_is_local_and_each_request_rechecks_verifier(self):
        left_sale = self.opening_sale(self.store)
        second = self.make_store('xinan', 'store_b')
        right_sale = self.opening_sale(second)
        with store_context(self.store):
            left = self.credit(left_sale, 'history-same-opening')
            card_id = left.receipt.card_id
            left_client = self.staff_client(left_sale.clerk)
            registrar = self.staff_client(left_sale.registrar)
            cashier = admin('history-wallet-cashier')
            role = cashier.admin_membership.roles.get()
            role.permissions = ['wallet:recharge']
            role.save(update_fields=['permissions'])
            cashier_client = self.staff_client(cashier)
        with store_context(second):
            right_client = self.staff_client(right_sale.clerk)
        self.assertEqual(right_client.get(HISTORY, {'card_id': card_id}).status_code, 404)
        with store_context(second):
            right = self.credit(right_sale, 'history-same-opening')
            renewal = self.seed_renewal(right_sale, right.receipt.card, 'PILOT-HISTORY-OTHER-STORE', 12_000)
            right_renewed = self.credit(renewal, 'history-other-renewal')
        self.assertEqual(right.receipt.card_id, card_id)
        left_entries = [self.history_entry(left.receipt, left)]
        right_entries = [self.history_entry(right.receipt, right),
                         self.history_entry(right_renewed.receipt, right_renewed)]
        self.assert_history(left_client, card_id, left_entries)
        self.assert_history(right_client, card_id, right_entries)
        self.assertEqual(left_client.get(HISTORY, {'card_id': card_id, 'store': second.slug}).status_code, 400)
        self.assertEqual(left_client.get(HISTORY, {'card_id': card_id}, HTTP_X_STORE_SLUG=second.slug).status_code, 400)
        for denied in (registrar, cashier_client):
            self.assertEqual(denied.get(HISTORY, {'card_id': card_id}).status_code, 403)
        with store_context(self.store):
            membership = left_sale.clerk.admin_membership
            membership.roles.remove(membership.roles.get(code=CARD_BANK_VERIFIER))
        for _ in range(2):
            self.assertEqual(left_client.get(HISTORY, {'card_id': card_id}).status_code, 403)
        self.assert_history(right_client, card_id, right_entries)

    def test_original_credit_stays_readable_with_a_pending_or_checked_reversal(self):
        sale = self.opening_sale(self.store)
        with store_context(self.store):
            opening = self.credit(sale, 'history-reversal-opening')
            card_id = opening.receipt.card_id
            client = self.staff_client(sale.clerk)
            reversal = self.record_reversal(sale, 'PILOT-HISTORY-FULL-REVERSAL')
        entries = [self.history_entry(opening.receipt, opening)]
        for checked in (False, True):
            with self.subTest(checked=checked):
                if checked:
                    with store_context(self.store):
                        verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
                self.assert_history(client, card_id, entries)
                blocked = client.post(FUNDING + 'orders/', {
                    'order_no': f'PILOT-HISTORY-REVERSAL-DENIED-{checked}', 'card_id': card_id,
                    'boss_id': sale.boss.pk, 'boss_cycle': sale.boss.business_cycle,
                    'product_id': sale.tier.pk, 'product_version': sale.tier.version, 'expected_fen': 10_000,
                }, format='json')
                self.assertEqual(blocked.status_code, 409, blocked.content)
                self.assertIn('本卡有银行冲正待财务核对', blocked.json()['msg'])

    @skipUnless(connections['default'].vendor == 'mysql', 'requires the registered MySQL wallet write gate')
    def test_history_during_wallet_pause_contains_only_committed_credits(self):
        sale = self.opening_sale(self.store)
        with store_context(self.store):
            opening = self.credit(sale, 'history-pause-opening')
            card = opening.receipt.card
            client = self.staff_client(sale.clerk)
            WalletBookWriteGate.objects.get_or_create(pk=1)
        with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            with store_context(self.store):
                self.assertTrue(pause_wallet_writes('history-wallet-pause'))
                renewal = self.seed_renewal(sale, card, 'PILOT-HISTORY-PAUSED-RENEWAL', 14_333)
            fields = {'trade_no': renewal.entry.trade_no, 'receipt_version': renewal.proof.version,
                      'policy_version': 1, 'client_request_id': 'history-paused-renewal'}
            blocked = client.post(FUNDING + 'post/', fields, format='json')
            self.assertEqual(blocked.status_code, 503, blocked.content)
            self.assertEqual(blocked.json()['errorCode'], 'WALLET_BOOK_WRITE_PAUSED')
            self.assert_history(client, card.pk, [self.history_entry(opening.receipt, opening)])
            with store_context(self.store):
                self.assertTrue(resume_wallet_writes('history-wallet-pause', expected_coin_units=LEGACY_COIN_UNITS))
            posted = client.post(FUNDING + 'post/', fields, format='json')
            self.assertEqual(posted.status_code, 200, posted.content)
            replay = client.post(FUNDING + 'post/', fields, format='json')
            self.assertEqual(replay.json(), posted.json())
        with store_context(self.store):
            receipt = StoreCardReceipt.objects.get(pk=posted.json()['data']['receipt_id'])
            entries = [self.history_entry(opening.receipt, opening), self.history_entry(receipt, receipt.credit)]
        self.assert_history(client, card.pk, entries)
