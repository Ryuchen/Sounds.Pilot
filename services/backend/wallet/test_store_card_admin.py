from hashlib import sha256
from io import BytesIO
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog, AdminRole
from console.store_roles import CARD_BANK_REGISTRAR, CARD_BANK_REGISTER, CARD_BANK_VERIFIER
from stores.context import store_context
from stores.db import transaction
from stores.tests_foundation import admin
from wallet.models import (
    BossCard, IdempotencyKey, StoreCardBankEntry, StoreCardCashProof, StoreCardCredit, StoreCardPurchaseOrder,
    StoreCardReceipt, StoreReceiptClaim, Transaction, Wallet, WalletBookWriteGate,
)
from wallet.money import LEGACY_COIN_UNITS
from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
from wallet.store_card_receipts import claim_store_receipt
from wallet.test_store_card_cash_proof import proof_image
from wallet.test_store_card_issuance import OPENING_FEN, StoreCardIssuanceFixtures, store_card_test_settings


FUNDING = '/api/admin/store-card-funding/'
ORDERS = FUNDING + 'orders/'
BANK = FUNDING + 'bank-entries/'
VERIFY = BANK + 'verify/'
VERIFY_REVERSAL = BANK + 'verify-reversal/'
POST = FUNDING + 'post/'
API_TRADE = 'PILOT-PC01-API-ORIGINAL'


@store_card_test_settings
class StoreCardBankAPITest(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')

    def response_data(self, response, expected=200):
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()['data']

    def staff_client(self, account):
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {issue_account_tokens(account)[0]}')

    def assign(self, grantor, account, roles):
        result = grantor.patch(f'/api/admin/admins/{account.admin_membership.pk}/', {'roles': roles}, format='json')
        self.assertCountEqual(self.response_data(result)['role_ids'], roles)

    def fixture(self, store=None):
        store = store or self.store
        self.configure(store=store, threshold=600_000)
        sale = self.seed_opening(store, verify=False)
        with store_context(store):
            role = sale.clerk.admin_membership.roles.get(code__startswith='foundation_')
            role.permissions += ['role:edit', 'admin:edit']
            role.save(update_fields=['permissions'])
            grantor = self.staff_client(sale.clerk)
            finance = admin('pc01-http-finance')
            verifier = admin('pc01-http-verifier')
            cashier = admin('pc01-http-ordinary-cashier')
            registrar_role = self.response_data(grantor.post('/api/admin/roles/', {
                'name': '店存卡银行登记经办', 'code': CARD_BANK_REGISTRAR, 'permissions': [CARD_BANK_REGISTER],
            }, format='json'), 201)['id']
            verifier_role = AdminRole.objects.get(code=CARD_BANK_VERIFIER).pk
            cashier_role = self.response_data(grantor.post('/api/admin/roles/', {
                'name': '普通钱包充值经办', 'code': 'pc01-ordinary-cashier', 'permissions': ['wallet:recharge'],
            }, format='json'), 201)['id']
            self.assign(grantor, finance, [registrar_role])
            self.assign(grantor, verifier, [verifier_role])
            self.assign(grantor, cashier, [cashier_role])
            return SimpleNamespace(
                store=store, boss=sale.boss, tier=sale.tier, registrar=finance, verifier=verifier,
                registrar_role=registrar_role, verifier_role=verifier_role, grantor=grantor,
                finance=self.staff_client(finance), reviewer=self.staff_client(verifier), cashier=self.staff_client(cashier),
                wallets=list(Wallet.objects.order_by('pk').values()), transactions=list(Transaction.objects.values()),
            )

    def order_fields(self, fixture, name, paid_fen, *, card_id=None):
        return {'order_no': name, 'boss_id': fixture.boss.pk, 'boss_cycle': fixture.boss.business_cycle,
                'product_id': fixture.tier.pk, 'product_version': fixture.tier.version,
                'expected_fen': paid_fen, 'card_id': card_id}

    def prepare(self, fixture, name, paid_fen=OPENING_FEN, *, card_id=None):
        return self.response_data(fixture.reviewer.post(
            ORDERS, self.order_fields(fixture, name, paid_fen, card_id=card_id), format='json',
        ))

    def bank_fields(self, fixture, trade_no, paid_fen=OPENING_FEN, *, reference=''):
        return {'trade_no': trade_no, 'recipient_ref': f'{fixture.store.slug}:synthetic-receiver',
                'settled_at': self.now.isoformat(), 'paid_fen': paid_fen, 'currency': 'CNY',
                'purchase_reference': reference, 'proof_image': proof_image('red')}

    def register(self, fixture, order, trade_no=API_TRADE):
        return self.response_data(fixture.finance.post(BANK, self.bank_fields(
            fixture, trade_no, order['expected_fen'], reference=order['order_no'],
        ), format='multipart'))

    def confirmation(self, entry):
        return {key: entry[key] for key in ('trade_no', 'recipient_ref', 'settled_at', 'paid_fen', 'content_sha256')}

    def match_fields(self, order, entry):
        return self.confirmation(entry) | {'order_no': order['order_no'], 'expected_version': 1}

    def confirm(self, fixture, order, entry):
        return self.response_data(fixture.reviewer.post(VERIFY, self.match_fields(order, entry), format='json'))

    def post_fields(self, proof, key):
        return {field: proof[field] for field in ('trade_no', 'receipt_version', 'policy_version')} | {'client_request_id': key}

    def post_bank_payment(self, staff, number, paid_fen=OPENING_FEN, *, card_id=None):
        order = self.prepare(staff, number, paid_fen, card_id=card_id)
        proof = self.confirm(staff, order, self.register(staff, order, number))
        return self.response_data(staff.reviewer.post(POST, self.post_fields(proof, number), format='json'))

    def evidence_response(self, url, *, host='admin.esports.club'):
        parts = urlsplit(url)
        self.assertTrue(parts.path.startswith('/api/media/private/'))
        return APIClient(HTTP_HOST=host).get(parts.path + ('?' + parts.query if parts.query else ''))

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_large_bank_evidence_serves_original_bytes_with_current_staff_access(self):
        staff = self.fixture()
        other = self.fixture(self.make_store('xinan', 'store_b'))
        order = self.prepare(staff, 'PILOT-API-LARGE-EVIDENCE')
        image = BytesIO()
        Image.frombytes('RGB', (384, 384), Random(3).randbytes(384 * 384 * 3)).save(image, 'PNG')
        raw = image.getvalue()
        self.assertGreater(len(raw), 200_000)
        bank_fields = self.bank_fields(staff, API_TRADE, reference=order['order_no'])
        bank_fields['proof_image'] = SimpleUploadedFile('synthetic-large-bank.png', raw, content_type='image/png')
        entry = self.response_data(staff.finance.post(BANK, bank_fields, format='multipart'))
        reloaded = self.response_data(staff.reviewer.get(BANK, {'trade_no': API_TRADE}))
        digest = sha256(raw).hexdigest()
        self.assertEqual((entry['content_sha256'], reloaded['content_sha256']), (digest, digest))
        finance_url, reviewer_url = entry['proof_image_url'], reloaded['proof_image_url']
        for url in (finance_url, reviewer_url):
            response = self.evidence_response(url)
            self.assertEqual(response.status_code, 200)
            body = b''.join(response.streaming_content)
            self.assertEqual((len(body), sha256(body).hexdigest()), (len(raw), digest))
            self.assertEqual(response['Content-Type'], 'image/png')
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

        neighbor_entry = self.register(other, self.prepare(other, order['order_no']))
        neighbor_image = self.evidence_response(neighbor_entry['proof_image_url'])
        self.assertEqual(neighbor_image.status_code, 200)
        self.assertNotEqual(sha256(b''.join(neighbor_image.streaming_content)).hexdigest(), digest)
        self.assertEqual(self.evidence_response(reviewer_url, host='xa.esports.club').status_code, 404)

        with store_context(staff.store):
            original = StoreCardBankEntry.objects.get(pk=entry['id']).proof_image
            private_path, unsigned_url = Path(original.path), original.url
        self.assertEqual(APIClient(HTTP_HOST='sl.esports.club').get(unsigned_url).status_code, 404)
        private_path.write_bytes(raw + b'changed')
        self.assertEqual(self.evidence_response(reviewer_url).status_code, 404)
        private_path.write_bytes(raw)
        self.assign(staff.grantor, staff.verifier, [])
        self.assertEqual(self.evidence_response(reviewer_url).status_code, 404)
        self.response_data(staff.grantor.patch(f'/api/admin/admins/{staff.registrar.admin_membership.pk}/',
                                                {'is_active': False}, format='json'))
        self.assertEqual(self.evidence_response(finance_url).status_code, 401)
        self.assertEqual(self.evidence_response(finance_url, host='sl.esports.club').status_code, 404)

    def test_staff_api_opens_and_renews_from_independent_verified_receipts_once(self):
        staff = self.fixture()
        order = self.prepare(staff, 'PILOT-API-OPEN-ORDER')
        self.assertEqual(self.response_data(staff.reviewer.get(ORDERS, {'order_no': order['order_no']})), order)
        entry = self.register(staff, order)
        self.assertEqual((entry['recorded_by_id'], entry['recorded_cycle']),
                         (staff.registrar.pk, staff.registrar.business_cycle))
        self.assertNotIn('verification', entry)
        self.assertEqual(self.register(staff, order)['id'], entry['id'])
        read = staff.reviewer.get(BANK, {'trade_no': API_TRADE.lower()})
        self.assertEqual(read['Cache-Control'], 'no-store')
        pending = self.response_data(read)
        self.assertIsNone(pending['verification'])
        media = self.evidence_response(pending['proof_image_url'])
        self.assertEqual(media.status_code, 200)
        self.assertEqual(sha256(b''.join(media.streaming_content)).hexdigest(), pending['content_sha256'])
        unverified = staff.reviewer.post(POST, {'trade_no': API_TRADE, 'receipt_version': 2, 'policy_version': 1,
                                                'client_request_id': 'api-unverified'}, format='json')
        self.assertEqual(unverified.status_code, 404, unverified.content)
        proof = self.confirm(staff, order, pending)
        self.assertEqual((proof['bank_entry_id'], proof['purchase_order_id'], proof['verified_by_id'],
                          proof['verified_cycle'], proof['receipt_version'], proof['policy_version'], proof['credit_id']),
                         (entry['id'], order['id'], staff.verifier.pk, staff.verifier.business_cycle, 2, 1, None))
        self.assertEqual(self.confirm(staff, order, pending), proof)
        first_request = self.post_fields(proof, 'api-open-request')
        altered = staff.reviewer.post(POST, first_request | {'paid_fen': 1, 'boss_id': staff.boss.pk}, format='json')
        self.assertEqual(altered.status_code, 400, altered.content)
        outdated = staff.reviewer.post(POST, first_request | {'policy_version': 2}, format='json')
        self.assertEqual(outdated.status_code, 409, outdated.content)
        self.set_feature_mode('OFF')
        denied = staff.reviewer.post(POST, first_request, format='json')
        self.assertEqual(denied.status_code, 409, denied.content)
        self.set_feature_mode('FULL')
        first = self.response_data(staff.reviewer.post(POST, first_request, format='json'))
        self.assertEqual((first['kind'], first['paid_fen'], first['principal_before'], first['credited'],
                          first['principal_after'], first['coin_units_per_coin']),
                         ('OPENING', 350_000, 0, 3_500_000, 3_500_000, 100))
        self.assertEqual(self.response_data(staff.reviewer.post(POST, first_request | {'trade_no': API_TRADE.lower()},
                                                               format='json')), first)
        current = self.response_data(staff.reviewer.get(BANK, {'trade_no': API_TRADE}))
        self.assertEqual(current['verification']['credit_id'], first['id'])

        renewal = self.prepare(staff, 'PILOT-API-RENEWAL-ORDER', 14_333, card_id=first['card_id'])
        renewal_entry = self.register(staff, renewal, 'PILOT-PC01-API-RENEWAL')
        renewal_proof = self.confirm(staff, renewal, renewal_entry)
        conflict = staff.reviewer.post(POST, self.post_fields(renewal_proof, 'api-open-request'), format='json')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        second_request = self.post_fields(renewal_proof, 'api-renewal-request')
        second = self.response_data(staff.reviewer.post(POST, second_request, format='json'))
        self.assertEqual((second['card_id'], second['kind'], second['principal_before'], second['credited'],
                          second['principal_after']), (first['card_id'], 'RENEWAL', 3_500_000, 143_330, 3_643_330))
        self.assertEqual(self.response_data(staff.reviewer.post(POST, second_request, format='json')), second)
        with store_context(staff.store):
            self.assertEqual(BossCard.objects.get(pk=first['card_id']).principal_hundredths, 3_643_330)
            self.assertEqual((StoreCardCredit.objects.count(), StoreCardReceipt.objects.count(),
                              StoreReceiptClaim.objects.filter(purpose='CARD').count()), (2, 2, 2))
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), staff.wallets)
            self.assertEqual(list(Transaction.objects.values()), staff.transactions)
            self.assertEqual(list(AdminAuditLog.objects.filter(resource='store-card-bank-entry').order_by('pk')
                                  .values_list('request_body__action', 'operator_account_id')),
                             [('register', staff.registrar.pk), ('verify', staff.verifier.pk)] * 2)
            self.assertFalse(AdminAuditLog.objects.filter(resource='store-card-funding').exists())

    def test_defaults_role_revocation_and_live_private_file_access(self):
        staff = self.fixture()
        with self.settings(STORE_CARD_CASH_PROOF_ENABLED=False, PREPAID_CARD_ENABLED=False):
            self.assertEqual(staff.reviewer.post(ORDERS, self.order_fields(staff, 'DISABLED', OPENING_FEN),
                                                 format='json').status_code, 403)
            self.assertEqual(staff.finance.post(BANK, self.bank_fields(staff, 'DISABLED'),
                                                format='multipart').status_code, 403)
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(BANK, {'trade_no': API_TRADE}).status_code, 401)
        wrong_cycle = staff.reviewer.post(ORDERS, self.order_fields(staff, 'STALE-BOSS-CYCLE', OPENING_FEN) | {
            'boss_cycle': staff.boss.business_cycle + 1,
        }, format='json')
        self.assertEqual(wrong_cycle.status_code, 409, wrong_cycle.content)
        order = self.prepare(staff, 'UA-API-OPEN-ORDER')
        self.assertEqual(staff.finance.get(ORDERS, {'order_no': order['order_no']}).status_code, 403)
        self.assertEqual(staff.cashier.get(BANK, {'trade_no': API_TRADE}).status_code, 403)
        self.assertEqual(staff.reviewer.post(BANK, self.bank_fields(staff, API_TRADE), format='multipart').status_code, 403)
        fields = self.bank_fields(staff, API_TRADE, reference=order['order_no'])
        wrong_scope = staff.finance.post(BANK, fields | {'store_slug': 'xinan'}, format='multipart')
        self.assertEqual(wrong_scope.status_code, 400, wrong_scope.content)
        naive = staff.finance.post(BANK, self.bank_fields(staff, API_TRADE) | {
            'settled_at': self.now.replace(tzinfo=None).isoformat(),
        }, format='multipart')
        self.assertEqual(naive.status_code, 400, naive.content)
        entry = self.register(staff, order)
        duplicate = staff.reviewer.get(BANK, {'trade_no': [API_TRADE, API_TRADE]})
        self.assertEqual(duplicate.status_code, 400, duplicate.content)
        self.assign(staff.grantor, staff.registrar, [staff.registrar_role, staff.verifier_role])
        self_review = staff.finance.post(VERIFY, self.match_fields(order, entry), format='json')
        self.assertEqual(self_review.status_code, 403, self_review.content)
        proof = self.confirm(staff, order, entry)
        pair = self.post_fields(proof, 'api-actor-revoked')
        self.assertEqual(staff.finance.post(POST, pair, format='json').status_code, 403)
        read = self.response_data(staff.reviewer.get(BANK, {'trade_no': API_TRADE}))
        self.assertEqual(self.evidence_response(read['proof_image_url']).status_code, 200)
        self.assign(staff.grantor, staff.verifier, [])
        self.assertEqual(staff.reviewer.post(POST, pair, format='json').status_code, 403)
        self.assertEqual(self.evidence_response(read['proof_image_url']).status_code, 404)
        self.assign(staff.grantor, staff.verifier, [staff.verifier_role])
        self.assign(staff.grantor, staff.registrar, [])
        self.assertEqual(staff.reviewer.post(POST, pair, format='json').status_code, 403)
        with store_context(staff.store):
            self.assertEqual(StoreCardBankEntry.objects.count(), 1)
            self.assertEqual(StoreCardCashProof.objects.get(bank_entry_id=entry['id']).verified_by_id, staff.verifier.pk)
            self.assertFalse(StoreCardCredit.objects.exists())
            self.assertFalse(StoreReceiptClaim.objects.exists())

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_original_number_and_evidence_are_scoped_by_store_token(self):
        first = self.fixture()
        second = self.fixture(self.make_store('xinan', 'store_b'))
        first_order = self.prepare(first, 'PILOT-API-SAME-ORDER')
        first_entry = self.register(first, first_order)
        self.assertEqual(second.reviewer.get(BANK, {'trade_no': API_TRADE}).status_code, 404)
        wrong_scope = first.reviewer.get(BANK, {'trade_no': API_TRADE}, HTTP_X_STORE_SLUG=second.store.slug)
        self.assertEqual(wrong_scope.status_code, 400, wrong_scope.content)
        self.assertNotEqual(self.evidence_response(first_entry['proof_image_url'], host='xa.esports.club').status_code, 200)
        second_order = self.prepare(second, 'PILOT-API-SAME-ORDER')
        second_entry = self.register(second, second_order)
        self.assertEqual((first_entry['id'], first_order['id'], first_order['boss_id']),
                         (second_entry['id'], second_order['id'], second_order['boss_id']))
        wrong_evidence = second.reviewer.post(VERIFY, self.match_fields(second_order, first_entry), format='json')
        self.assertEqual(wrong_evidence.status_code, 409, wrong_evidence.content)
        for staff, order, entry in ((first, first_order, first_entry), (second, second_order, second_entry)):
            proof = self.confirm(staff, order, entry)
            self.response_data(staff.reviewer.post(POST, self.post_fields(proof, 'same-request-and-trade'), format='json'))
            with store_context(staff.store):
                self.assertEqual(StoreCardCredit.objects.get().cash_proof.bank_entry.store_slug, staff.store.slug)
                self.assertEqual(BossCard.objects.get().principal_hundredths, 3_500_000)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['store_b'].vendor == 'mysql',
                'requires two isolated MySQL store databases for the wallet write gate')
    def test_bank_evidence_survives_local_wallet_pause_and_same_request_posts_once(self):
        paused = self.fixture()
        other = self.fixture(self.make_store('xinan', 'store_b'))
        for staff in (paused, other):
            with store_context(staff.store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
        self.enterContext(self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=True))

        opening = self.prepare(paused, 'PILOT-API-PAUSE-ORIGINAL')
        opening_proof = self.confirm(paused, opening, self.register(paused, opening))
        original = self.response_data(paused.reviewer.post(
            POST, self.post_fields(opening_proof, 'api-pause-opening'), format='json',
        ))
        renewal = self.prepare(paused, 'PILOT-API-PAUSE-RENEWAL', 14_333, card_id=original['card_id'])
        other_order = self.prepare(other, renewal['order_no'])
        trade_no, request_id = 'PILOT-PC01-API-PAUSED-TRADE', 'api-pause-credit'
        pause_id = 'pc01-bank-api-wallet-pause'
        with store_context(paused.store):
            self.assertTrue(pause_wallet_writes(pause_id))

        entry = self.register(paused, renewal, trade_no)
        proof = self.confirm(paused, renewal, entry)
        self.assertEqual((proof['bank_entry_id'], proof['purchase_order_id'], proof['verified_by_id'], proof['status']),
                         (entry['id'], renewal['id'], paused.verifier.pk, 'VERIFIED'))
        request = self.post_fields(proof, request_id)
        blocked = paused.reviewer.post(POST, request, format='json')
        self.assertEqual(blocked.status_code, 503, blocked.content)
        self.assertEqual(blocked.data.get('errorCode'), 'WALLET_BOOK_WRITE_PAUSED')
        saved = self.response_data(paused.reviewer.get(BANK, {'trade_no': trade_no}))
        self.assertEqual((saved['id'], saved['recorded_by_id'], saved['content_sha256'], saved['verification']),
                         (entry['id'], paused.registrar.pk, entry['content_sha256'], proof))
        self.assertIsNone(saved['verification']['credit_id'])
        with store_context(paused.store):
            receipt_key = StoreCardCashProof.objects.get(pk=proof['id']).receipt_key
            self.assertFalse(StoreReceiptClaim.objects.filter(receipt_key=receipt_key).exists())
            self.assertFalse(IdempotencyKey.objects.filter(account_id=paused.verifier.pk, request_id=request_id).exists())
            self.assertEqual((StoreCardCredit.objects.count(), StoreCardReceipt.objects.count()), (1, 1))
            self.assertEqual(BossCard.objects.get(pk=original['card_id']).principal_hundredths, original['principal_after'])
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), paused.wallets)
            self.assertEqual(list(Transaction.objects.values()), paused.transactions)

        other_proof = self.confirm(other, other_order, self.register(other, other_order, trade_no))
        other_credit = self.response_data(other.reviewer.post(POST, self.post_fields(other_proof, request_id), format='json'))
        with store_context(paused.store):
            self.assertTrue(resume_wallet_writes(pause_id, expected_coin_units=LEGACY_COIN_UNITS))

        accepted = self.response_data(paused.reviewer.post(POST, request, format='json'))
        self.assertEqual(self.response_data(paused.reviewer.post(POST, request, format='json')), accepted)
        duplicate = paused.reviewer.post(POST, request | {'client_request_id': 'api-pause-duplicate'}, format='json')
        self.assertEqual(duplicate.status_code, 409, duplicate.content)
        self.assertEqual((accepted['cash_proof_id'], accepted['card_id'], accepted['principal_before'],
                          accepted['credited'], accepted['principal_after']),
                         (proof['id'], original['card_id'], 3_500_000, 143_330, 3_643_330))
        with store_context(paused.store):
            self.assertEqual(BossCard.objects.get(pk=accepted['card_id']).principal_hundredths, 3_643_330)
            self.assertEqual(StoreReceiptClaim.objects.get(receipt_key=receipt_key).purpose, 'CARD')
            self.assertEqual((StoreCardCredit.objects.count(), StoreCardReceipt.objects.count()), (2, 2))
        with store_context(other.store):
            self.assertEqual(BossCard.objects.get(pk=other_credit['card_id']).principal_hundredths, 3_500_000)
            self.assertEqual(StoreCardCredit.objects.get().pk, other_credit['id'])

    def test_reversal_and_wallet_first_claim_block_posting(self):
        staff = self.fixture()
        order = self.prepare(staff, 'PILOT-API-REVERSAL-ORDER')
        entry = self.register(staff, order)
        proof = self.confirm(staff, order, entry)
        reverse = self.response_data(staff.finance.post(BANK, self.bank_fields(staff, 'PILOT-API-REVERSAL') | {
            'reverses_trade_no': API_TRADE, 'settled_at': timezone.now().isoformat(), 'proof_image': proof_image('navy'),
        }, format='multipart'))
        self.assertEqual((reverse['settlement'], reverse['version'], reverse['reverses_trade_no']),
                         ('REVERSED', 1, API_TRADE))
        rejected = staff.reviewer.post(POST, self.post_fields(proof, 'blocked-by-reversal'), format='json')
        self.assertEqual(rejected.status_code, 409, rejected.content)
        reversed_data = self.response_data(staff.reviewer.post(VERIFY_REVERSAL, self.confirmation(reverse) | {
            'expected_version': 1,
        }, format='json'))
        self.assertEqual((reversed_data['version'], reversed_data['checked_by_id']), (2, staff.verifier.pk))
        original = self.response_data(staff.reviewer.get(BANK, {'trade_no': API_TRADE}))
        self.assertEqual((original['recorded_reversal_fen'], original['checked_reversal_fen'],
                          original['verification']['status'], original['verification']['receipt_version']),
                         (OPENING_FEN, OPENING_FEN, 'REVERSED', 3))

        second = self.prepare(staff, 'PILOT-API-WALLET-COLLISION')
        second_entry = self.register(staff, second, 'PILOT-API-WALLET-COLLISION')
        second_proof = self.confirm(staff, second, second_entry)
        with store_context(staff.store), transaction.atomic():
            self.assertTrue(claim_store_receipt(second_entry['trade_no'], purpose=StoreReceiptClaim.Purpose.WALLET))
        collision = staff.reviewer.post(POST, self.post_fields(second_proof, 'blocked-by-wallet'), format='json')
        self.assertEqual(collision.status_code, 409, collision.content)
        with store_context(staff.store):
            self.assertEqual(list(StoreReceiptClaim.objects.values_list('purpose', flat=True)), ['WALLET'])
            self.assertFalse(StoreCardCredit.objects.exists())
            self.assertFalse(BossCard.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())

    def test_registered_reversal_holds_new_transactions_for_opening_or_any_posted_renewal(self):
        staff = self.fixture()
        money_models = (BossCard, StoreCardCredit, StoreCardReceipt, StoreReceiptClaim, IdempotencyKey, Transaction, Wallet)
        saved_models = (StoreCardBankEntry, StoreCardPurchaseOrder, StoreCardCashProof, *money_models)
        for kind in ('OPENING', 'RENEWAL'):
            with self.subTest(reversed_credit=kind):
                number = f'PILOT-API-HOLD-{kind}'
                opened = self.post_bank_payment(staff, number + '-OPEN')
                card_id = opened['card_id']
                reversed_credit = opened
                if kind == 'RENEWAL':
                    reversed_credit = self.post_bank_payment(staff, number + '-EARLY', 14_333, card_id=card_id)
                    self.post_bank_payment(staff, number + '-LATE', 16_000, card_id=card_id)
                pending = self.prepare(staff, number + '-UNVERIFIED', 13_000, card_id=card_id)
                pending_entry = self.register(staff, pending, pending['order_no'])
                ready = self.prepare(staff, number + '-UNPOSTED', 12_000, card_id=card_id)
                ready_proof = self.confirm(staff, ready, self.register(staff, ready, ready['order_no']))
                reverse_fen = reversed_credit['paid_fen'] if kind == 'OPENING' else 100
                reversal = self.response_data(staff.finance.post(BANK, self.bank_fields(
                    staff, number + '-REVERSAL', reverse_fen,
                ) | {'reverses_trade_no': reversed_credit['trade_no'], 'proof_image': proof_image('navy')},
                    format='multipart'))
                self.assertEqual((reversal['settlement'], reversal['version']), ('REVERSED', 1))
                original_query = {'trade_no': reversed_credit['trade_no']}
                original = self.response_data(staff.reviewer.get(BANK, original_query))
                self.assertEqual((original['recorded_reversal_fen'], original['checked_reversal_fen'],
                                  original['verification']['credit_id'], original['verification']['status']),
                                 (reverse_fen, 0, reversed_credit['id'], 'VERIFIED'))
                with store_context(staff.store):
                    saved_rows = {model: list(model.objects.order_by('pk').values()) for model in saved_models}

                new_order = self.order_fields(staff, number + '-DENIED', 11_000, card_id=card_id)
                denied = (
                    staff.reviewer.post(ORDERS, new_order, format='json'),
                    staff.reviewer.post(VERIFY, self.match_fields(pending, pending_entry), format='json'),
                    staff.reviewer.post(POST, self.post_fields(ready_proof, number + '-DENIED'), format='json'),
                )
                for path, response in zip((ORDERS, VERIFY, POST), denied, strict=True):
                    with self.subTest(path=path):
                        self.assertEqual(response.status_code, 409, response.content)
                        self.assertIn('本卡有银行冲正待财务核对', response.data['msg'])
                with store_context(staff.store):
                    for model in saved_models:
                        self.assertEqual(list(model.objects.order_by('pk').values()), saved_rows[model])
                self.assertEqual(self.response_data(staff.reviewer.get(ORDERS, {'order_no': ready['order_no']})), ready)
                self.assertEqual(self.prepare(staff, ready['order_no'], ready['expected_fen'], card_id=card_id), ready)

                self.response_data(staff.reviewer.post(VERIFY_REVERSAL, self.confirmation(reversal) | {
                    'expected_version': 1,
                }, format='json'))
                checked = self.response_data(staff.reviewer.get(BANK, original_query))
                self.assertEqual((checked['checked_reversal_fen'], checked['verification']['credit_id'],
                                  checked['verification']['status']),
                                 (reverse_fen, reversed_credit['id'], 'REVERSED' if kind == 'OPENING' else 'VERIFIED'))
                self.assertEqual(staff.reviewer.post(ORDERS, new_order, format='json').status_code, 409)
                with store_context(staff.store):
                    for model in money_models:
                        self.assertEqual(list(model.objects.order_by('pk').values()), saved_rows[model])

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_committed_credits_replay_original_receipts_after_bank_reversal_in_each_store(self):
        from django.test.utils import CaptureQueriesContext

        first = self.fixture()
        second = self.fixture(self.make_store('xinan', 'store_b'))
        opening_no = 'PILOT-PC01-CREDIT-REPLAY-OPEN'
        renewal_no = 'PILOT-PC01-CREDIT-REPLAY-RENEW'
        receipts = []
        for staff, renewal_fen in ((first, 14_333), (second, 16_000)):
            opened = self.post_bank_payment(staff, opening_no)
            renewed = self.post_bank_payment(staff, renewal_no, renewal_fen, card_id=opened['card_id'])
            receipts.append((opened, renewed))
        self.assertEqual(receipts[0][0]['card_id'], receipts[1][0]['card_id'])
        self.assertEqual(receipts[0][1]['id'], receipts[1][1]['id'])
        models = (BossCard, StoreCardCredit, StoreCardReceipt, StoreReceiptClaim, IdempotencyKey, Wallet, Transaction)

        for staff, original_receipts, target in ((first, receipts[0], 0), (second, receipts[1], 1)):
            with self.subTest(store=staff.store.slug, kind=original_receipts[target]['kind']):
                original = original_receipts[target]
                card_id = original['card_id']
                request = self.post_fields(original | {'policy_version': 1}, original['client_request_id'])
                reversal_fen = original['paid_fen'] if target == 0 else 100
                reversal = self.response_data(staff.finance.post(BANK, self.bank_fields(
                    staff, 'PILOT-PC01-POSTED-REVERSAL', reversal_fen,
                ) | {'reverses_trade_no': original['trade_no'], 'proof_image': proof_image('navy')},
                    format='multipart'))
                with store_context(staff.store):
                    alternate = admin('pc01-http-alternate-verifier')
                    self.assign(staff.grantor, alternate, [staff.verifier_role])
                    alternate_client = self.staff_client(alternate)
                    before = {model: list(model.objects.order_by('pk').values()) for model in models}
                for checked in (False, True):
                    if checked:
                        self.response_data(staff.reviewer.post(VERIFY_REVERSAL, self.confirmation(reversal) |
                                                              {'expected_version': 1}, format='json'))
                    for credit in original_receipts:
                        fields = self.post_fields(credit | {'policy_version': 1}, credit['client_request_id'])
                        with CaptureQueriesContext(connections[staff.store.database_alias]) as captured:
                            replay = self.response_data(staff.reviewer.post(POST, fields, format='json'))
                        self.assertEqual(replay, credit)
                        self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))
                                             for query in captured.captured_queries))
                    risk = self.response_data(staff.reviewer.get(BANK, {'trade_no': original['trade_no']}))
                    self.assertEqual((risk['recorded_reversal_fen'], risk['checked_reversal_fen'],
                                      risk['verification']['credit_id'], risk['verification']['receipt_version']),
                                     (reversal_fen, reversal_fen if checked else 0, original['id'],
                                      3 if checked and target == 0 else 2))
                blocked = staff.reviewer.post(ORDERS, self.order_fields(staff, 'PILOT-PC01-DURING-HOLD', 10_000,
                                                                      card_id=card_id), format='json')
                self.assertEqual(blocked.status_code, 409, blocked.content)
                for changed in ({'receipt_version': request['receipt_version'] + 1}, {'policy_version': 2},
                                {'trade_no': original_receipts[1 - target]['trade_no']},
                                {'client_request_id': 'pilot-pc01-new-credit-during-hold'}):
                    resp = staff.reviewer.post(POST, request | changed, format='json')
                    self.assertEqual(resp.status_code, 409, resp.content)
                wrong_actor = alternate_client.post(POST, request, format='json')
                self.assertIn(wrong_actor.status_code, (403, 409), wrong_actor.content)
                other_slug = second.store.slug if staff == first else first.store.slug
                wrong_store = staff.reviewer.post(POST, request, format='json', HTTP_X_STORE_SLUG=other_slug)
                self.assertEqual(wrong_store.status_code, 400, wrong_store.content)

                with store_context(staff.store):
                    receipt = StoreCardReceipt.objects.filter(pk=original['receipt_id'])
                    receipt.update(paid_fen=original['paid_fen'] + 1)
                try:
                    bad_credit = staff.reviewer.post(POST, request, format='json')
                    self.assertEqual(bad_credit.status_code, 409, bad_credit.content)
                    self.assertIn('原店存卡入账结果缺少可核对的回执', bad_credit.data['msg'])
                finally:
                    with store_context(staff.store):
                        receipt.update(paid_fen=original['paid_fen'])
                with store_context(staff.store):
                    for model in models:
                        self.assertEqual(list(model.objects.order_by('pk').values()), before[model])

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_opening_replay_rejects_receipt_linked_to_same_tier_neighbor(self):
        from django.test.utils import CaptureQueriesContext

        first = self.fixture()
        other = self.fixture(self.make_store('xinan', 'store_b'))
        opening_no = 'PILOT-PC01-OPENING-BINDING'
        original = self.post_bank_payment(first, opening_no)
        neighbor = self.post_bank_payment(first, 'PILOT-PC01-OPENING-NEIGHBOR')
        other_original = self.post_bank_payment(other, opening_no)
        for field in ('id', 'card_id', 'receipt_id', 'trade_no', 'client_request_id'):
            self.assertEqual(original[field], other_original[field])
        request = self.post_fields(original | {'policy_version': 1}, original['client_request_id'])
        reversal = self.response_data(first.finance.post(BANK, self.bank_fields(
            first, 'PILOT-PC01-OPENING-BINDING-REVERSAL', original['paid_fen'],
        ) | {'reverses_trade_no': original['trade_no'], 'proof_image': proof_image('navy')},
            format='multipart'))
        self.response_data(first.reviewer.post(VERIFY_REVERSAL, self.confirmation(reversal) |
                                              {'expected_version': 1}, format='json'))
        with store_context(first.store):
            cards = BossCard.objects.in_bulk([original['card_id'], neighbor['card_id']])
            self.assertEqual(len(cards), 2)
            self.assertEqual(len({(card.boss_id, card.product_id, card.opening_version)
                                  for card in cards.values()}), 1)
            receipt = StoreCardReceipt.objects.filter(pk=original['receipt_id'])
            self.assertEqual(receipt.update(card_id=neighbor['card_id']), 1)
        try:
            with CaptureQueriesContext(connections[first.store.database_alias]) as captured:
                response = first.reviewer.post(POST, request, format='json')
            self.assertEqual(response.status_code, 409, response.content)
            self.assertIn('原开卡入账卡号待核对', response.data['msg'])
            self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))
                                 for query in captured.captured_queries))
            self.assertEqual(self.response_data(other.reviewer.post(POST, request, format='json')), other_original)
        finally:
            with store_context(first.store):
                receipt.update(card_id=original['card_id'])
        self.assertEqual(self.response_data(first.reviewer.post(POST, request, format='json')), original)
        blocked = first.reviewer.post(ORDERS, self.order_fields(
            first, 'PILOT-PC01-OPENING-BINDING-HELD', 10_000, card_id=original['card_id'],
        ), format='json')
        self.assertEqual(blocked.status_code, 409, blocked.content)

    def test_failed_http_post_rolls_back_and_the_same_request_can_retry(self):
        staff = self.fixture()
        order = self.prepare(staff, 'PILOT-API-RETRY-ORDER')
        proof = self.confirm(staff, order, self.register(staff, order))
        fields = self.post_fields(proof, 'api-commit-retry')
        staff.reviewer.raise_request_exception = False
        with patch.object(StoreCardCredit.objects, 'create', side_effect=RuntimeError('isolated ledger write failure')):
            failed = staff.reviewer.post(POST, fields, format='json')
        self.assertEqual(failed.status_code, 500)
        with store_context(staff.store):
            self.assertFalse(StoreReceiptClaim.objects.exists())
            self.assertFalse(BossCard.objects.exists())
            self.assertFalse(StoreCardReceipt.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())
            self.assertTrue(StoreCardCashProof.objects.filter(pk=proof['id'], status='VERIFIED').exists())
        accepted = self.response_data(staff.reviewer.post(POST, fields, format='json'))
        self.assertEqual(self.response_data(staff.reviewer.post(POST, fields, format='json')), accepted)
        with store_context(staff.store):
            self.assertEqual(StoreCardCredit.objects.get().principal_after_hundredths, 3_500_000)
