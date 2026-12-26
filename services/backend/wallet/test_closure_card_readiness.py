from contextlib import ExitStack
from datetime import timedelta
from json import dumps
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from stores.closure import ClosureError
from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
from stores.context import store_context
from stores.models import Store
from wallet.closure_card_readiness import read_closure_store_card_facts
from wallet.models import BossCard, PrepaidCardProduct, StoreCardReceipt, StoreReceiptClaim
from wallet.store_card_bank import StoreCardPurchaseOrder, prepare_store_card_purchase, verify_store_card_bank_reversal
from wallet.store_card_funding import StoreCardCredit
from wallet.test_store_card_issuance import OPENING_FEN, StoreCardIssuanceFixtures, store_card_test_settings


@store_card_test_settings
@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires independent control and tenant databases')
class ClosureCardReadinessTests(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def open_card(self, store):
        self.configure(store=store, threshold=600_000)
        sale = self.seed_opening(store, bank=True)
        with store_context(store):
            credit = self.credit(sale, 'closure-card-opening')
        return sale, credit

    def read(self, store):
        def select_only(execute, sql, params, many, context):
            self.assertEqual(context['connection'].alias, store.database_alias)
            self.assertTrue(sql.lstrip().upper().startswith('SELECT '), sql)
            self.assertNotIn('FOR UPDATE', sql.upper())
            return execute(sql, params, many, context)

        with store_context(store), ExitStack() as stack:
            for alias in self.databases:
                stack.enter_context(connections[alias].execute_wrapper(select_only))
            return read_closure_store_card_facts()

    def test_same_card_and_original_numbers_read_only_in_the_bound_store(self):
        self.set_feature_mode('FULL')
        other_store = self.make_store('xinan', 'store_b')
        first, first_opening = self.open_card(self.store)
        second, second_opening = self.open_card(other_store)
        with store_context(self.store):
            first_card = first_opening.receipt.card
            early_sale = self.seed_renewal(first, first_card, 'PILOT-CLOSURE-SAME-RENEWAL', 14_333)
            early_credit = self.credit(early_sale, 'closure-card-early')
            late_credit = self.credit(self.seed_renewal(first, first_card, 'PILOT-CLOSURE-LATE', 16_000),
                                      'closure-card-late')
            unposted = self.seed_renewal(first, first_card, 'PILOT-CLOSURE-UNPOSTED', 12_000)
            self.assertEqual(unposted.proof.status, 'VERIFIED')
        with store_context(other_store):
            second_early = self.seed_renewal(second, second_opening.receipt.card, early_sale.entry.trade_no, 12_231)
            self.credit(second_early, 'closure-card-early')

        self.assertEqual(first_opening.receipt.card_id, second_opening.receipt.card_id)
        self.assertEqual((first.order.pk, first.entry.pk, first.entry.trade_no),
                         (second.order.pk, second.entry.pk, second.entry.trade_no))
        first_read = self.read(self.store)
        other_read = self.read(other_store)
        self.assertEqual((first_read['store_slug'], other_read['store_slug']), ('shenglang', 'xinan'))
        self.assertEqual(first_read['coin_units_per_coin'], 100)
        first_row, = first_read['cards']
        other_row, = other_read['cards']
        self.assertEqual(first_row['reference'], other_row['reference'])
        self.assertEqual((first_row['principal_hundredths'], other_row['principal_hundredths']), (3_803_330, 3_622_310))
        self.assertEqual(first_row['opening_terms'], {'tier_id': first.tier.pk, 'tier_version': 1, 'price_rate': 95,
                                                      'eligible_service_ids': [11], 'credit_id': first_opening.pk})
        self.assertEqual([(row['credit_id'], row['kind'], row['paid_fen'], row['credited_hundredths'])
                          for row in first_row['confirmed_credits']],
                         [(first_opening.pk, 'OPENING', OPENING_FEN, 3_500_000),
                          (early_credit.pk, 'RENEWAL', 14_333, 143_330), (late_credit.pk, 'RENEWAL', 16_000, 160_000)])
        self.assertEqual(first_row['review_reasons'], ['PC04'])
        projected = dumps(first_read)
        for value in (first.entry.trade_no, first.entry.recipient_ref, first.entry.proof_image.name, first.boss.username):
            self.assertNotIn(value, projected)

        with store_context(self.store):
            reversal = self.record_reversal(early_sale, 'PILOT-CLOSURE-EARLY-REVERSAL', paid_fen=100)
        registered, = self.read(self.store)['cards']
        self.assertEqual(registered['review_reasons'], ['PC04', 'CARD_BANK_REVERSAL_REVIEW'])
        self.assertEqual([(row['recorded_reversal_fen'], row['checked_reversal_fen'])
                          for row in registered['confirmed_credits']], [(0, 0), (100, 0), (0, 0)])
        self.assertEqual(self.read(other_store), other_read)

        with store_context(self.store):
            verify_store_card_bank_reversal(first.clerk, **self.confirm_fields(reversal))
            early_sale.proof.refresh_from_db()
            self.assertEqual(early_sale.proof.status, 'VERIFIED')
        checked, = self.read(self.store)['cards']
        self.assertEqual(checked['review_reasons'], registered['review_reasons'])
        self.assertEqual(checked['principal_hundredths'], first_row['principal_hundredths'])
        self.assertEqual([(row['recorded_reversal_fen'], row['checked_reversal_fen'])
                          for row in checked['confirmed_credits']], [(0, 0), (100, 100), (0, 0)])
        self.assertEqual(self.read(other_store), other_read)

    def test_full_reversal_keeps_the_verified_opening_as_historical_evidence(self):
        self.set_feature_mode('FULL')
        sale, opening = self.open_card(self.store)
        with store_context(self.store):
            reversal = self.record_reversal(sale, 'PILOT-CLOSURE-FULL-REVERSAL')
            verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version), ('REVERSED', 3))
        row, = self.read(self.store)['cards']
        self.assertEqual(row['principal_hundredths'], 3_500_000)
        self.assertEqual(row['opening_terms']['credit_id'], opening.pk)
        self.assertEqual(row['confirmed_credits'], [{
            'credit_id': opening.pk, 'kind': 'OPENING', 'paid_fen': OPENING_FEN, 'credited_hundredths': 3_500_000,
            'cash_proof_version': 2, 'recorded_reversal_fen': OPENING_FEN, 'checked_reversal_fen': OPENING_FEN,
        }])
        self.assertEqual(row['review_reasons'], ['PC04', 'CARD_BANK_REVERSAL_REVIEW'])
        self.assertEqual((row['refund_status'], row['fee_fen'], row['refund_fen']), ('REVIEW_REQUIRED', None, None))

    def test_unposted_receipt_and_closed_zero_stay_unverified_for_pc04(self):
        sale = self.seed_opening(self.store, verify=False)
        with store_context(self.store):
            terms = {'boss': sale.boss, 'product': sale.tier, 'opening_version': 1,
                     'opening_price_rate': 95, 'opening_service_ids': [11]}
            legacy = BossCard.objects.create(status='ACTIVE', principal_hundredths=123, **terms)
            closed = BossCard.objects.create(status='CLOSED', principal_hundredths=0, **terms)
            StoreCardReceipt.objects.create(card=legacy, kind='OPENING', paid_fen=13, operator=sale.clerk,
                                            trade_no=sale.proof.trade_no, receipt_key=sale.proof.receipt_key)
            PrepaidCardProduct.objects.filter(pk=sale.tier.pk).update(version=2, price_rate=91)
        rows = self.read(self.store)['cards']
        self.assertEqual([(row['reference'], row['card_status'], row['principal_hundredths']) for row in rows],
                         [(f'store_card:{legacy.pk}', 'ACTIVE', 123), (f'store_card:{closed.pk}', 'CLOSED', 0)])
        for row in rows:
            self.assertEqual(row['opening_terms']['tier_version'], 1)
            self.assertEqual(row['opening_terms']['price_rate'], 95)
            self.assertIsNone(row['opening_terms']['credit_id'])
            self.assertEqual(row['confirmed_credits'], [])
            self.assertEqual(row['review_reasons'], ['PC04', 'CARD_LEDGER_REVIEW'])
            self.assertEqual((row['refund_status'], row['fee_fen'], row['refund_fen']), ('REVIEW_REQUIRED', None, None))

    def test_posted_receipt_with_conflicting_claim_is_not_confirmed(self):
        self.set_feature_mode('FULL')
        sale, opening = self.open_card(self.store)
        with store_context(self.store):
            claims = StoreReceiptClaim.objects.filter(pk=sale.entry.receipt_key)
            self.assertEqual(claims.get().purpose, StoreReceiptClaim.Purpose.CARD)
            claims.update(purpose=StoreReceiptClaim.Purpose.WALLET)
        row, = self.read(self.store)['cards']
        self.assertEqual(row['principal_hundredths'], opening.principal_after_hundredths)
        self.assertIsNone(row['opening_terms']['credit_id'])
        self.assertEqual(row['confirmed_credits'], [])
        self.assertEqual(row['review_reasons'], ['PC04', 'CARD_LEDGER_REVIEW'])

    def test_context_required_and_store_read_failure_is_not_an_empty_ledger(self):
        with store_context(None), self.assertRaises(ValueError):
            read_closure_store_card_facts()
        self.assertEqual(self.read(self.store)['cards'], [])

        def unavailable(*args):
            raise DatabaseError('synthetic store read failure')

        with store_context(self.store), connections[self.store.database_alias].execute_wrapper(unavailable):
            with self.assertRaisesMessage(DatabaseError, 'synthetic store read failure'):
                read_closure_store_card_facts()

    def closure_path(self, store):
        return f'/api/admin/platform/store-management/{store.pk}/closure'

    def closure_clock(self):
        return patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            self.now, CLOCK_SOURCE, 'test-control:default',
        ))

    def start_closure_notice(self, store):
        response = self.platform_client().post(self.closure_path(store), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': '不应外显的合成公示原因',
            'client_request_id': f'card-preflight-notice-{store.slug}',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def confirm_closure_expiry(self, store):
        response = self.platform_client().post(self.closure_path(store) + '/confirm-expiry', {
            'reason': '隔离验收公示到期', 'client_request_id': f'card-preflight-expiry-{store.slug}',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def get_preflight(self, store, *, include_cards=True):
        url = self.closure_path(store) + '/settlement-readiness'
        response = self.platform_client().get(url, {'include': 'store_cards'} if include_cards else {})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return response.json()['data']

    def test_notice_blocks_new_store_card_activity_and_keeps_original_receipts(self):
        self.set_feature_mode('FULL')
        other_store = self.make_store('xinan', 'store_b')
        sale, opening = self.open_card(self.store)
        other_sale, other_credit = self.open_card(other_store)
        card = opening.receipt.card
        self.assertEqual(card.pk, other_credit.receipt.card_id)
        with store_context(self.store):
            renewed = self.seed_renewal(sale, card, 'PILOT-CLOSURE-CREDITED-RENEWAL', 15_000)
            renewal_credit = self.credit(renewed, 'closure-card-renewal')
            unposted = self.seed_renewal(sale, card, 'PILOT-CLOSURE-KEEP-ORIGINAL', 14_333)
            card.refresh_from_db()
            before = (StoreCardPurchaseOrder.objects.count(), StoreCardCredit.objects.count(),
                      card.principal_hundredths)
        with self.closure_clock():
            self.start_closure_notice(self.store)
            for phase in ('NOTICE', 'SETTLEMENT_PENDING'):
                if phase == 'SETTLEMENT_PENDING':
                    self.now += timedelta(days=31)
                    self.confirm_closure_expiry(self.store)
                with self.subTest(phase=phase), store_context(self.store):
                    for kind, selected_card, amount in (('OPENING', None, OPENING_FEN),
                                                         ('RENEWAL', card, 14_333)):
                        with self.assertRaises(ClosureError) as denied:
                            prepare_store_card_purchase(
                                sale.clerk, order_no=f'PILOT-CLOSURE-NEW-{kind}', boss=sale.boss,
                                product=sale.tier, product_version=sale.tier.version,
                                expected_fen=amount, card=selected_card,
                            )
                        self.assertEqual(denied.exception.code, 'STORE_CLOSURE_RESTRICTED')
                    original = prepare_store_card_purchase(
                        sale.clerk, order_no=sale.order.order_no, boss=sale.boss,
                        product=sale.tier, product_version=sale.tier.version, expected_fen=OPENING_FEN,
                    )
                    self.assertEqual(original.pk, sale.order.pk)
                    self.assertEqual(self.credit(sale, 'closure-card-opening').pk, opening.pk)
                    self.assertEqual(self.credit(renewed, 'closure-card-renewal').pk, renewal_credit.pk)
                    with self.assertRaises(ClosureError) as denied:
                        self.credit(unposted, 'pilot-closure-unposted')
                    self.assertEqual(denied.exception.code, 'STORE_CLOSURE_RESTRICTED')
                    card.refresh_from_db()
                    self.assertEqual(
                        (StoreCardPurchaseOrder.objects.count(), StoreCardCredit.objects.count(),
                         card.principal_hundredths),
                        before,
                    )
            with store_context(other_store):
                prepared = prepare_store_card_purchase(
                    other_sale.clerk, order_no='PILOT-CLOSURE-NEW-OPENING', boss=other_sale.boss,
                    product=other_sale.tier, product_version=other_sale.tier.version, expected_fen=OPENING_FEN,
                )
                self.assertEqual(prepared.store_slug, other_store.slug)

    def test_platform_preflight_expansion_preserves_legacy_and_reports_same_store_card_evidence(self):
        self.set_feature_mode('FULL')
        other_store = self.make_store('xinan', 'store_b')
        sale, opening = self.open_card(self.store)
        other_sale, other_credit = self.open_card(other_store)
        with store_context(self.store):
            renewal = self.seed_renewal(sale, opening.receipt.card, 'PILOT-CLOSURE-API-RENEWAL', 14_333)
            renewal_credit = self.credit(renewal, 'closure-api-renewal')
            reversal = self.record_reversal(renewal, 'PILOT-CLOSURE-API-REVERSAL', paid_fen=100)
        self.assertEqual(opening.receipt_id, other_credit.receipt_id)
        self.assertEqual(sale.entry.trade_no, other_sale.entry.trade_no)

        with self.closure_clock():
            for store in (self.store, other_store):
                self.start_closure_notice(store)
            self.now += timedelta(days=31)
            for store in (self.store, other_store):
                self.confirm_closure_expiry(store)

            with ExitStack() as stack:
                queries = {alias: stack.enter_context(CaptureQueriesContext(connections[alias]))
                           for alias in self.databases}
                legacy = self.get_preflight(self.store, include_cards=False)
                # SA02-a obligation scan reads BossCard principal/status for STORE_CARD_REFUND_PENDING
                # blockers; only PC04 detail expansion reads StoreCardReceipt detail rows.
                self.assertFalse(any('wallet_storecardreceipt' in row['sql'].lower()
                                     for context in queries.values() for row in context.captured_queries))
                expanded = self.get_preflight(self.store)
                self.assertTrue(any('wallet_storecardreceipt' in row['sql'].lower()
                                    for context in queries.values() for row in context.captured_queries))
            for context in queries.values():
                self.assertFalse([row['sql'] for row in context.captured_queries
                                  if row['sql'].lstrip().split(None, 1)[0].upper() in {
                                      'INSERT', 'UPDATE', 'DELETE', 'CREATE', 'ALTER', 'DROP',
                                  }])
            self.assertFalse(any('wallet_bosscard' in row['sql'].lower()
                                 for row in queries[other_store.database_alias].captured_queries))
            self.assertIn('store_cards', expanded)
            self.assertNotIn('store_cards', legacy)
            self.assertEqual({key: value for key, value in expanded.items() if key not in ('observed_at', 'store_cards')},
                             {key: value for key, value in legacy.items() if key != 'observed_at'})
            self.assertFalse(expanded['can_finalize'])

            facts = expanded['store_cards']
            other_facts = self.get_preflight(other_store)['store_cards']
            first_row, = facts['cards']
            other_row, = other_facts['cards']
            self.assertEqual(set(facts), {'store_slug', 'coin_units_per_coin', 'cards', 'facts_sha256'})
            self.assertEqual(set(first_row), {
                'reference', 'card_status', 'principal_hundredths', 'opening_terms', 'confirmed_credits',
                'refund_status', 'fee_fen', 'refund_fen', 'review_reasons',
            })
            self.assertEqual(set(first_row['opening_terms']), {
                'tier_id', 'tier_version', 'price_rate', 'eligible_service_ids', 'credit_id',
            })
            for entry in first_row['confirmed_credits']:
                self.assertEqual(set(entry), {
                    'credit_id', 'kind', 'paid_fen', 'credited_hundredths', 'cash_proof_version',
                    'recorded_reversal_fen', 'checked_reversal_fen',
                })
            self.assertEqual((facts['store_slug'], other_facts['store_slug']), ('shenglang', 'xinan'))
            self.assertEqual(facts['coin_units_per_coin'], 100)
            self.assertEqual(first_row['reference'], f'store_card:{opening.receipt.card_id}')
            self.assertEqual(first_row['reference'], other_row['reference'])
            self.assertEqual(first_row['opening_terms']['tier_version'], 1)
            self.assertEqual(first_row['opening_terms']['credit_id'], opening.pk)
            self.assertEqual((first_row['principal_hundredths'], other_row['principal_hundredths']),
                             (3_643_330, 3_500_000))
            self.assertEqual((first_row['refund_status'], first_row['fee_fen'], first_row['refund_fen']),
                             ('REVIEW_REQUIRED', None, None))
            self.assertEqual([(row['credit_id'], row['cash_proof_version'], row['paid_fen'],
                               row['recorded_reversal_fen'], row['checked_reversal_fen'])
                              for row in first_row['confirmed_credits']],
                             [(opening.pk, 2, OPENING_FEN, 0, 0), (renewal_credit.pk, 2, 14_333, 100, 0)])
            self.assertEqual(first_row['review_reasons'], ['PC04', 'CARD_BANK_REVERSAL_REVIEW'])
            visible = dumps(expanded, ensure_ascii=False)
            for private in (sale.entry.trade_no, renewal.entry.trade_no, reversal.trade_no, sale.entry.recipient_ref,
                            sale.entry.proof_image.name, sale.clerk.username, sale.registrar.username,
                            sale.boss.username, '不应外显的合成公示原因'):
                self.assertNotIn(private, visible)
            self.assertRegex(facts['facts_sha256'], r'^[0-9a-f]{64}$')
            self.assertEqual(self.get_preflight(self.store)['store_cards'], facts)

            with store_context(self.store):
                verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
            checked = self.get_preflight(self.store)
            self.assertEqual(checked['store_cards']['cards'][0]['confirmed_credits'][1]['checked_reversal_fen'], 100)
            self.assertNotEqual(checked['store_cards']['facts_sha256'], facts['facts_sha256'])
            self.assertEqual(checked['snapshot_sha256'], legacy['snapshot_sha256'])
            self.assertEqual(self.get_preflight(other_store)['store_cards'], other_facts)

    def test_platform_preflight_expansion_reuses_authorization_expiry_and_unavailable_response(self):
        other_store = self.make_store('xinan', 'store_b')
        _, allowed = self.platform_identity('card-preflight-finance', role='FINANCE', scope=self.store.slug)
        _, other = self.platform_identity('card-preflight-other', role='FINANCE', scope=other_store.slug)
        _, viewer = self.platform_identity('card-preflight-viewer', role='ORDER_VIEWER')
        url = self.closure_path(self.store) + '/settlement-readiness'
        extended = {'include': 'store_cards'}
        with self.closure_clock():
            self.start_closure_notice(self.store)
            finance = self.platform_client(allowed)
            self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(url, extended).status_code, 401)
            self.assertEqual(self.platform_client(viewer).get(url, extended).status_code, 403)
            self.assertEqual(self.platform_client(other).get(url, extended).status_code, 403)
            self.assertEqual(finance.get(url, extended | {'store': other_store.slug}).status_code, 400)
            self.assertEqual(finance.get(url, extended, HTTP_X_STORE_SLUG=other_store.slug).status_code, 400)
            before_expiry = finance.get(url, extended)
            self.assertEqual(before_expiry.status_code, 409)
            self.assertEqual(before_expiry.json()['errorCode'], 'CLOSURE_NOT_SETTLEMENT_PENDING')
            self.now += timedelta(days=31)
            self.confirm_closure_expiry(self.store)

            def unavailable(execute, sql, params, many, context):
                if 'wallet_bosscard' in sql.lower():
                    raise DatabaseError('合成的门店库断开详情')
                return execute(sql, params, many, context)

            empty = finance.get(url, extended)
            self.assertEqual(empty.status_code, 200, empty.content)
            self.assertEqual(empty.json()['data']['store_cards']['cards'], [])
            with connections[self.store.database_alias].execute_wrapper(unavailable):
                affected = finance.get(url, extended)
                legacy = finance.get(url)
            self.assertEqual(legacy.status_code, 200, legacy.content)
            self.assertNotIn('store_cards', legacy.json()['data'])
            self.assertEqual(affected.status_code, 503, affected.content)
            self.assertEqual(affected.json()['errorCode'], 'CLOSURE_READINESS_UNAVAILABLE')
            self.assertEqual(affected['Cache-Control'], 'no-store')
            self.assertNotIn('data', affected.json())
            self.assertNotIn('合成的门店库断开详情', affected.content.decode())

            Store.objects.filter(pk=self.store.pk).update(database_alias='pilot_test_missing_card_store')
            missing = finance.get(url, extended)
            self.assertEqual(missing.status_code, 503, missing.content)
            self.assertEqual(missing.json()['errorCode'], 'CLOSURE_READINESS_UNAVAILABLE')
