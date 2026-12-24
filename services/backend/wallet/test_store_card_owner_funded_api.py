from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.db.models import F
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from stores.context import store_context
from wallet.models import StoreCardCredit, StoreCardReceipt, StoreReceiptClaim, WalletBookWriteGate
from wallet.money import LEGACY_COIN_UNITS
from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
from wallet.store_card_bank import verify_store_card_bank_reversal
from wallet.store_card_receipts import receipt_key
from wallet.test_store_card_admin import POST
from wallet.test_store_card_issuance import OPENING_FEN, StoreCardIssuanceFixtures, store_card_test_settings
from wallet.test_store_card_owner_api import LEFT_HOST, LIST_URL, RIGHT_HOST


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
@store_card_test_settings
class StoreCardOwnerFundedApiTest(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')

    def client_for(self, account, host):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {issue_account_tokens(account)[0]}')

    def funded_card(self, store, host=LEFT_HOST):
        self.configure(store=store, threshold=600_000)
        sale = self.seed_opening(store, bank=True, boss_id=820061)
        with store_context(store):
            opening = self.credit(sale, 'owner-cash-opening')
            owner = self.client_for(sale.boss, host)
        return sale, opening.receipt.card, owner

    def assert_detail(self, owner, card, *, balance, received, payments):
        response = owner.get(f'{LIST_URL}{card.pk}/')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        expected = {
            'card_id': card.pk,
            'status': 'ACTIVE',
            'balance': balance,
            'coin_units_per_coin': 100,
            'opening_terms': {'tier_id': card.product_id, 'tier_version': 1, 'price_rate': 95,
                              'eligible_service_ids': [11]},
            'consumed_amount': None,
            'refunded_amount': None,
            'received_fen': received,
            'payment_verification_status': 'VERIFIED' if received is not None else 'UNVERIFIED',
            'payments': [{'kind': kind, 'received_fen': fen} for kind, fen in payments],
        }
        self.assertEqual(response.json(), {'code': 0, 'data': expected})
        return expected

    def test_details_show_proven_cash_and_leave_missing_evidence_unknown(self):
        sale, card, owner = self.funded_card(self.store)
        opening = [('OPENING', OPENING_FEN)]
        with store_context(self.store):
            renewal = self.seed_renewal(sale, card, 'PILOT-OWNER-CASH-RENEWAL', 14_333)
        self.assert_detail(owner, card, balance=3_500_000, received=350_000, payments=opening)
        with store_context(self.store):
            self.credit(renewal, 'owner-cash-renewal')
        both = opening + [('RENEWAL', 14_333)]
        detail = self.assert_detail(owner, card, balance=3_643_330, received=364_333, payments=both)
        detail.pop('payments')
        detail.update(received_fen=None, payment_verification_status='UNVERIFIED')
        self.assertEqual(owner.get(LIST_URL).json(), {'code': 0, 'data': [detail]})
        with CaptureQueriesContext(connections[self.store.database_alias]) as captured:
            self.assert_detail(owner, card, balance=3_643_330, received=364_333, payments=both)
        self.assertTrue(any('wallet_storecardreceipt' in query['sql'].lower() for query in captured))
        self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE '))
                             for query in captured), list(captured))

        with store_context(self.store):
            StoreCardReceipt.objects.create(
                card=card, kind='RENEWAL', paid_fen=300, operator=sale.clerk,
                trade_no='PILOT-OWNER-CASH-LEGACY', receipt_key=receipt_key('PILOT-OWNER-CASH-LEGACY'),
            )
        self.assert_detail(owner, card, balance=3_643_330, received=None, payments=both + [('RENEWAL', None)])

    def test_proven_cash_stays_in_current_store_owner_and_session(self):
        left_sale, left, left_owner = self.funded_card(self.store)
        other = self.make_store('xinan', 'store_b')
        right_sale, right, right_owner = self.funded_card(other, RIGHT_HOST)
        self.assertEqual((left_sale.boss.pk, left.pk, left_sale.entry.trade_no),
                         (right_sale.boss.pk, right.pk, right_sale.entry.trade_no))
        with store_context(other):
            renewal = self.seed_renewal(right_sale, right, 'PILOT-OWNER-CASH-RIGHT-RENEWAL', 12_000)
            self.credit(renewal, 'owner-cash-right-renewal')
        opening = [('OPENING', OPENING_FEN)]
        self.assert_detail(left_owner, left, balance=3_500_000, received=350_000, payments=opening)
        self.assert_detail(right_owner, right, balance=3_620_000, received=362_000,
                           payments=opening + [('RENEWAL', 12_000)])
        url = f'{LIST_URL}{left.pk}/'
        self.assertEqual(left_owner.get(url, HTTP_HOST=RIGHT_HOST).status_code, 401)
        self.assertEqual(right_owner.get(url, HTTP_HOST=LEFT_HOST).status_code, 401)
        self.assertEqual(left_owner.get(url, {'store': other.slug}).status_code, 400)
        with store_context(self.store):
            outsider = ClubAccount.objects.create(username='owner-cash-outsider', account_no='owner-cash-outsider',
                                                  account_type=ClubAccount.AccountType.BOSS)
            outsider_client = self.client_for(outsider, LEFT_HOST)
        self.assertEqual(outsider_client.get(url).status_code, 404)

        for field in ('boss_session_generation', 'business_cycle'):
            with self.subTest(revoked_by=field):
                with store_context(self.store):
                    ClubAccount.objects.filter(pk=left_sale.boss.pk).update(**{field: F(field) + 1})
                    left_sale.boss.refresh_from_db()
                    fresh = self.client_for(left_sale.boss, LEFT_HOST)
                self.assertEqual(left_owner.get(url).status_code, 401)
                self.assert_detail(fresh, left, balance=3_500_000, received=350_000, payments=opening)
                left_owner = fresh

    def test_own_original_cash_remains_readable_through_reversal(self):
        sale, card, owner = self.funded_card(self.store)
        with store_context(self.store):
            renewal = self.seed_renewal(sale, card, 'PILOT-OWNER-CASH-BEFORE-REVERSAL', 14_333)
            self.credit(renewal, 'owner-cash-before-reversal')
            reversal = self.record_reversal(sale, 'PILOT-OWNER-CASH-FULL-REVERSAL')
        payments = [('OPENING', OPENING_FEN), ('RENEWAL', 14_333)]
        self.assert_detail(owner, card, balance=3_643_330, received=364_333, payments=payments)
        with store_context(self.store):
            verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version), ('REVERSED', 3))
        self.assert_detail(owner, card, balance=3_643_330, received=364_333, payments=payments)

    @skipUnless(connections['default'].vendor == 'mysql', 'requires the registered MySQL wallet write gate')
    def test_wallet_pause_does_not_add_unposted_cash_to_owner_detail(self):
        sale, card, owner = self.funded_card(self.store)
        with store_context(self.store):
            staff = self.client_for(sale.clerk, 'admin.esports.club')
            WalletBookWriteGate.objects.get_or_create(pk=1)
        with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            with store_context(self.store):
                self.assertTrue(pause_wallet_writes('owner-cash-wallet-pause'))
                renewal = self.seed_renewal(sale, card, 'PILOT-OWNER-CASH-PAUSED-RENEWAL', 14_333)
            fields = {'trade_no': renewal.entry.trade_no, 'receipt_version': renewal.proof.version,
                      'policy_version': 1, 'client_request_id': 'owner-cash-paused-renewal'}
            blocked = staff.post(POST, fields, format='json')
            self.assertEqual(blocked.status_code, 503, blocked.content)
            self.assertEqual(blocked.json()['errorCode'], 'WALLET_BOOK_WRITE_PAUSED')
            opening = [('OPENING', OPENING_FEN)]
            self.assert_detail(owner, card, balance=3_500_000, received=350_000, payments=opening)
            with store_context(self.store):
                self.assertEqual(card.receipts.count(), 1)
                self.assertFalse(StoreCardCredit.objects.filter(cash_proof=renewal.proof).exists())
                self.assertFalse(StoreReceiptClaim.objects.filter(receipt_key=renewal.proof.receipt_key).exists())
                self.assertTrue(resume_wallet_writes('owner-cash-wallet-pause', expected_coin_units=LEGACY_COIN_UNITS))
            posted = staff.post(POST, fields, format='json')
            self.assertEqual(posted.status_code, 200, posted.content)
            self.assertEqual(staff.post(POST, fields, format='json').json(), posted.json())
        self.assert_detail(owner, card, balance=3_643_330, received=364_333,
                           payments=opening + [('RENEWAL', 14_333)])
