from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image

from club_accounts.models import ClubAccount
from common.media import build_media_url
from common.mysql_test_support import require_disposable_mysql
from console.models import AdminMembership, AdminRole
from stores.context import current_store, store_context
from stores.models import Store
from wallet.models import BossCard, PrepaidCardProduct, RechargeRecord, StoreCardReceipt, StoreReceiptClaim, Transaction, Wallet
from wallet.recharge_receipts import receipt_key
from wallet.store_card_cash_proof import (
    VERIFIER_ROLE, VERIFY_PERMISSION, StoreCardCashFacts, StoreCardCashProof, StoreCardCashSource,
    read_store_card_cash_proof, reconcile_store_card_cash_proof, register_store_card_cash_proof,
)


TRADE_NO = 'PILOT-ISOLATED-OFFLINE-01'
PAID_FEN = 1350
PRODUCT_VERSION = 3


def proof_image(color):
    data = BytesIO()
    Image.new('RGB', (12, 12), color).save(data, 'PNG')
    return SimpleUploadedFile('synthetic-statement.png', data.getvalue(), content_type='image/png')


@override_settings(STORE_CARD_CASH_PROOF_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class StoreCardCashProofTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}
    reset_sequences = True

    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        self.media_root = self.enterContext(TemporaryDirectory(prefix='pilot-card-cash-proof-'))
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))
        self.received_at = timezone.now()
        self.first = self.store('shenglang', 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default')

    def store(self, slug, alias):
        return Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })[0]

    def staff(self, *, code=VERIFIER_ROLE, permissions=(VERIFY_PERMISSION,)):
        user = get_user_model().objects.create(username=code, role='ADMIN')
        account = ClubAccount.objects.create(username=code, account_no=code[:32], account_type='STAFF')
        role = AdminRole.objects.create(code=code, name=code, permissions=list(permissions))
        AdminMembership.objects.create(user=user, account=account).roles.add(role)
        return account, role

    def seed_cash_context(self):
        actor, role = self.staff()
        boss = ClubAccount.objects.create(username='cash-proof-boss', account_no='cash-proof-boss', account_type='BOSS')
        product = PrepaidCardProduct.objects.create(name='隔离店存卡档', version=PRODUCT_VERSION, opening_fen=PAID_FEN,
                                                     minimum_renewal_fen=100, principal_ceiling_fen=3_000, price_rate=97)
        return SimpleNamespace(actor=actor, role=role, boss=boss, product=product,
                               wallets=list(Wallet.objects.order_by('pk').values()),
                               transactions=list(Transaction.objects.order_by('pk').values()))

    def register(self, fixture, store, **overrides):
        fields = dict(trade_no=TRADE_NO, recipient_ref=f'{store.slug}:collection-account', paid_fen=PAID_FEN,
                      received_at=self.received_at, boss=fixture.boss, product=fixture.product,
                      product_version=PRODUCT_VERSION, kind='OPENING', proof_image=proof_image('red'))
        return register_store_card_cash_proof(fixture.actor, **(fields | overrides))

    def statement(self, fixture, store, *, paid_fen=PAID_FEN):
        # An isolated statement reader substitutes only for the unavailable offline source.
        facts = StoreCardCashFacts(store.slug, TRADE_NO, f'{store.slug}:collection-account', paid_fen, self.received_at,
                                   fixture.boss.pk, 1, 'OPENING', fixture.product.pk, PRODUCT_VERSION, None)
        return StoreCardCashSource(facts, 'CNY', 'RECEIVED', f'{store.slug}:statement:01')

    def reconcile(self, staff, *, source=None, version=1, decision='VERIFIED'):
        def statement_reader(store_slug, trade_no):
            self.assertEqual((store_slug, trade_no), (current_store().slug, TRADE_NO))
            return source

        return reconcile_store_card_cash_proof(
            staff, trade_no=f' {TRADE_NO.lower()} ', expected_version=version, decision=decision,
            read_source=statement_reader if source is not None else None,
        )

    def assert_no_posting(self, fixture):
        self.assertEqual(list(Wallet.objects.order_by('pk').values()), fixture.wallets)
        self.assertEqual(list(Transaction.objects.order_by('pk').values()), fixture.transactions)
        for model in (BossCard, StoreCardReceipt, StoreReceiptClaim):
            self.assertFalse(model.objects.exists(), model._meta.label)

    def test_pending_requires_independent_statement_and_verification_is_replayable(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            pending = self.register(fixture, self.first)
            self.assertEqual((pending.status, pending.version, pending.verified_at, pending.source_ref),
                             ('PENDING', 1, None, None))
            self.assertEqual(pending.registered_by_id, fixture.actor.pk)
            statement = self.statement(fixture, self.first)
            for source in (None, {'trade_state': 'REFUND', 'transaction_id': TRADE_NO},
                           replace(statement, state='REVERSED'), replace(statement, currency='USD'),
                           replace(statement, facts=replace(statement.facts, boss_cycle=2)),
                           replace(statement, facts=replace(statement.facts, product_version=2)),
                           replace(statement, facts=replace(statement.facts, paid_fen=PAID_FEN + 1)),
                           replace(statement, facts=replace(statement.facts, kind='RENEWAL'))):
                with self.subTest(source=source), self.assertRaisesRegex(ValueError, '独立实收或冲正凭证待核对'):
                    self.reconcile(fixture.actor, source=source)
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.version), ('PENDING', 1))

            checked = self.reconcile(fixture.actor, source=statement)
            found = read_store_card_cash_proof(fixture.actor, f' {TRADE_NO.lower()} ')
            self.assertEqual(found.facts(), statement.facts)
            self.assertEqual((found.pk, found.status, found.version, found.verified_by_id, found.verified_cycle),
                             (checked.pk, 'VERIFIED', 2, fixture.actor.pk, fixture.actor.business_cycle))
            self.assertEqual((found.source_ref, found.proof_image.name, found.content_sha256),
                             (statement.source_ref, pending.proof_image.name, pending.content_sha256))
            self.assertEqual(self.reconcile(fixture.actor, source=statement).verified_at, found.verified_at)
            self.assert_no_posting(fixture)

    def test_retry_rejects_a_changed_amount_purpose_or_original_artifact(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            card = BossCard.objects.create(boss=fixture.boss, product=fixture.product, status='ACTIVE',
                                           opening_version=PRODUCT_VERSION, opening_price_rate=97)
            pending = self.register(fixture, self.first)
            same = self.register(fixture, self.first, trade_no=f' {TRADE_NO.lower()} ')
            self.assertEqual((same.pk, same.version, same.proof_image.name), (pending.pk, 1, pending.proof_image.name))
            for changes in ({'paid_fen': PAID_FEN + 1}, {'kind': 'RENEWAL', 'card': card},
                            {'proof_image': proof_image('blue')}):
                with self.subTest(fields=changes.keys()), self.assertRaisesRegex(ValueError, '原单号已登记'):
                    self.register(fixture, self.first, **changes)
            pending.refresh_from_db()
            card.refresh_from_db()
            self.assertEqual((pending.paid_fen, pending.kind, pending.version, card.principal_hundredths),
                             (PAID_FEN, 'OPENING', 1, 0))
            self.assertEqual(StoreCardCashProof.objects.count(), 1)
            self.assertFalse(StoreReceiptClaim.objects.exists())
            self.assertFalse(StoreCardReceipt.objects.exists())

    def test_default_off_ordinary_recharge_role_and_revoked_verifier_all_deny(self):
        with store_context(self.first):
            ordinary, _ = self.staff(code='ordinary-recharge', permissions=('wallet:recharge', 'recharge:view'))
            fixture = self.seed_cash_context()
            with self.settings():
                del settings.STORE_CARD_CASH_PROOF_ENABLED
                with self.assertRaises(PermissionDenied):
                    self.register(fixture, self.first)
            pending = self.register(fixture, self.first)
            with self.assertRaises(PermissionDenied):
                self.reconcile(ordinary, source=self.statement(fixture, self.first))
            self.assertEqual(build_media_url(SimpleNamespace(account=ordinary), pending.proof_image), '')
            fixture.role.is_active = False
            fixture.role.save(update_fields=['is_active'])
            with self.assertRaises(PermissionDenied):
                self.reconcile(fixture.actor, source=self.statement(fixture, self.first))
            with self.assertRaises(PermissionDenied):
                read_store_card_cash_proof(fixture.actor, TRADE_NO)
            self.assertEqual(build_media_url(SimpleNamespace(account=fixture.actor), pending.proof_image), '')
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.version), ('PENDING', 1))
            self.assert_no_posting(fixture)

    def test_reversal_retains_original_verification_and_rejects_old_versions(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            self.register(fixture, self.first)
            statement = self.statement(fixture, self.first)
            verified = self.reconcile(fixture.actor, source=statement)
            undo = replace(statement, state='REVERSED', reversal_ref='bank-reversal-01')
            with self.assertRaisesRegex(ValueError, '回执版本已变化'):
                self.reconcile(fixture.actor, source=undo, decision='REVERSED')
            reversed_proof = self.reconcile(fixture.actor, source=undo, version=2, decision='REVERSED')
            replay = self.reconcile(fixture.actor, source=undo, version=2, decision='REVERSED')
            self.assertEqual((replay.status, replay.version, replay.reversal_ref, replay.reversed_by_id),
                             ('REVERSED', 3, undo.reversal_ref, fixture.actor.pk))
            self.assertEqual((replay.verified_at, replay.source_ref, replay.reversed_at, replay.facts()),
                             (verified.verified_at, verified.source_ref, reversed_proof.reversed_at, verified.facts()))
            for version in (1, 3):
                with self.subTest(version=version), self.assertRaisesRegex(ValueError, '回执版本已变化'):
                    self.reconcile(fixture.actor, source=statement, version=version)
            self.assert_no_posting(fixture)

    def test_original_already_reversed_can_be_recorded_without_verifying_receipt(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            self.register(fixture, self.first)
            statement = replace(self.statement(fixture, self.first), state='REVERSED', reversal_ref='bank-reversal-01')
            reversed_proof = self.reconcile(fixture.actor, source=statement, decision='REVERSED')
            self.assertEqual((reversed_proof.status, reversed_proof.version, reversed_proof.verified_at),
                             ('REVERSED', 2, None))
            self.assert_no_posting(fixture)

    def test_ordinary_recharge_cannot_be_used_even_when_registered_after_the_proof(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            pending = self.register(fixture, self.first)
            ordinary = RechargeRecord.objects.create(account=fixture.boss, amount=PAID_FEN, trade_no=TRADE_NO,
                                                     receipt_key=receipt_key(TRADE_NO))
            with self.assertRaisesRegex(ValueError, '已登记为普通钱包充值'):
                self.reconcile(fixture.actor, source=self.statement(fixture, self.first))
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.version, ordinary.recharge_tx_id), ('PENDING', 1, None))
            self.assert_no_posting(fixture)

    def test_replaced_proof_bytes_cannot_be_checked_or_served(self):
        with store_context(self.first):
            fixture = self.seed_cash_context()
            pending = self.register(fixture, self.first)
            url = build_media_url(SimpleNamespace(account=fixture.actor), pending.proof_image)
            self.assertTrue(url)
            Path(pending.proof_image.path).write_bytes(proof_image('blue').read())
            with self.assertRaisesRegex(ValueError, '原收款凭证内容已变化'):
                self.reconcile(fixture.actor, source=self.statement(fixture, self.first))
        self.assertEqual(Client().get(url, HTTP_HOST='sl.esports.club').status_code, 404)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_original_number_and_media_stay_in_each_store(self):
        second = self.store('xinan', 'store_b')
        with store_context(self.first):
            first = self.seed_cash_context()
            proof_a = self.register(first, self.first)
            statement_a = self.statement(first, self.first)
            self.reconcile(first.actor, source=statement_a)
            url_a = build_media_url(SimpleNamespace(account=first.actor), proof_a.proof_image)
        with store_context(second):
            other = self.seed_cash_context()
            proof_b = self.register(other, second, paid_fen=2750, proof_image=proof_image('blue'))
            self.assertEqual((proof_a.pk, first.actor.pk), (proof_b.pk, other.actor.pk))
            with self.assertRaises(PermissionDenied):
                read_store_card_cash_proof(first.actor, TRADE_NO)
            with self.assertRaisesRegex(ValueError, '独立实收或冲正凭证待核对'):
                self.reconcile(other.actor, source=statement_a)
            checked = self.reconcile(other.actor, source=self.statement(other, second, paid_fen=2750))
            self.assertEqual((checked.store_slug, checked.paid_fen, checked.status), ('xinan', 2750, 'VERIFIED'))
            url_b = build_media_url(SimpleNamespace(account=other.actor), proof_b.proof_image)
            self.assert_no_posting(other)
        for host, url, other_url, color in (('sl.esports.club', url_a, url_b, (255, 0, 0)),
                                           ('xa.esports.club', url_b, url_a, (0, 0, 255))):
            browser = Client(HTTP_HOST=host)
            response = browser.get(urlsplit(url).path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            with Image.open(BytesIO(b''.join(response.streaming_content))) as result:
                self.assertEqual(result.getpixel((0, 0)), color)
            self.assertEqual(browser.get(urlsplit(other_url).path).status_code, 404)

        with store_context(self.first):
            stored = read_store_card_cash_proof(first.actor, TRADE_NO)
            self.assertEqual((stored.paid_fen, stored.recipient_ref), (PAID_FEN, statement_a.facts.recipient_ref))
            first.role.is_active = False
            first.role.save(update_fields=['is_active'])
            self.assert_no_posting(first)
        browser = Client(HTTP_HOST='sl.esports.club')
        self.assertEqual(browser.get(urlsplit(url_a).path).status_code, 404)
        self.assertEqual(browser.get(f'/media/{proof_a.proof_image.name}').status_code, 404)
