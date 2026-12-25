from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount, LicenseStatusSnapshot
from club_accounts.tokens import issue_account_tokens
from common.media import build_media_url
from common.mysql_test_support import require_disposable_mysql
from console.models import AdminAuditLog, AdminRole
from console.serializers import AdminRoleSerializer
from console.store_roles import CARD_BANK_REGISTRAR, CARD_BANK_REGISTER
from stores.context import store_context
from stores.db import transaction
from stores.license_activation import activate_for_authenticated_staff
from stores.license_benefits import LicenseDecisionUnavailable, check_new_benefits
from stores.license_codes import issue
from stores.license_features import change_feature
from stores.license_policy import FEATURE_DEFAULTS, TIERS
from stores.license_snapshot import business_status
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_accounts import AccountChangeError
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from wallet.models import (
    BossCard, IdempotencyKey, PrepaidCardProduct, StoreCardBankEntry, StoreCardCredit, StoreCardPurchaseOrder, StoreCardReceipt,
    StoreReceiptClaim, Transaction, Wallet,
)
from wallet.store_card_bank import (
    prepare_store_card_purchase, read_store_card_bank_entry, register_store_card_bank_entry, verify_store_card_bank_entry,
    verify_store_card_bank_reversal,
)
from wallet.store_card_cash_proof import (
    VERIFIER_ROLE, VERIFY_PERMISSION, StoreCardCashFacts, StoreCardCashProof, StoreCardCashSource,
    reconcile_store_card_cash_proof, register_store_card_cash_proof,
)
from wallet.store_card_issuance import (
    LICENSE_FEATURE, StoreCardHighAmountPermit, StoreCardIssuancePolicy,
    configure_store_card_issuance, lock_store_card_opening,
)
from wallet.store_card_funding import credit_store_card_cash
from wallet.store_card_models import review_store_card_tier, save_store_card_draft, set_store_card_tier_enabled
from wallet.store_card_receipts import claim_store_receipt
from wallet.test_store_card_cash_proof import proof_image


TRADE_NO = 'PILOT-PC05-ISOLATED-OPENING'
OPENING_FEN = 350_000


def store_card_test_settings(test_case):
    return override_settings(
        PREPAID_CARD_ENABLED=True, STORE_CARD_CASH_PROOF_ENABLED=True,
        LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True, LICENSE_SNAPSHOT_CACHE_ENABLED=False,
        STORE_CERTIFICATE_ENFORCEMENT_ENABLED=False, LICENSE_NOTICE_DISPATCH_ENABLED=False,
        PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    )(test_case)


class StoreCardIssuanceFixtures:
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory(prefix='pilot-pc05-'))))
        self.now = timezone.now()
        self.store = self.make_store('shenglang', 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default')
        self.platform, self.token = self.platform_identity('pc05-platform')

    def make_store(self, slug, alias):
        return Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': self.now,
        })[0]

    def platform_identity(self, username, *, role='SUPER_ADMIN', scope='*'):
        actor = PlatformAccount.objects.create(username=username, phone='10000000000', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return actor, AccessToken(token)

    def set_feature_mode(self, mode, *, tier='BASIC'):
        change_feature(self.token, tier=tier, feature=LICENSE_FEATURE, mode=mode)

    def configure(self, *, store=None, version=0, threshold=OPENING_FEN, permit=None, token=None):
        return configure_store_card_issuance(
            self.token if token is None else token, store_slug=(store or self.store).slug, expected_version=version,
            high_amount_threshold_fen=threshold, permit=permit, reason='核对本店单卡门槛及许可原件',
        )

    def platform_client(self, token=None):
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {token or self.token}')

    def certificate(self, store, *, expected=''):
        response = self.platform_client().post(f'/api/admin/platform/store-management/{store.pk}/business-certificates', {
            'document': proof_image('navy'), 'expires_on': '', 'expected_certificate_id': expected,
            'long_term': True, 'client_request_id': str(uuid4()), 'confirm_verified': True,
        }, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        return response.data['data']['id']

    def seed_opening(self, store, *, paid_fen=OPENING_FEN, verify=True, license_tier='BASIC', bank=False,
                     boss_id=None, tier_id=None, price_rate=95, configuration_extra=None):
        with store_context(store):
            clerk = admin('pc05-clerk', super_admin=True)
            clerk.admin_membership.roles.add(AdminRole.objects.create(
                code=VERIFIER_ROLE, name=VERIFIER_ROLE, permissions=[VERIFY_PERMISSION],
            ))
            dictionary = clerk.admin_membership.roles.get(code__startswith='foundation_')
            dictionary.permissions = ['dictionary:edit']
            dictionary.save(update_fields=['permissions'])
            boss = ClubAccount.objects.create(pk=boss_id, username='pc05-boss', account_no='pc05-boss',
                                              account_type='BOSS')
            grant, code = issue(self.token, store_slug=store.slug, tier=license_tier, kind='INITIAL',
                                ends_at=self.now + timedelta(days=30))
            staff_token = AccessToken(issue_account_tokens(clerk)[0])
            activated, changed = activate_for_authenticated_staff(store=store, claims=staff_token,
                                                                  account_id=clerk.pk, code=code)
            self.assertTrue(changed)
            self.assertEqual(activated.pk, grant.pk)

            configuration = {
                'name': '单卡发卡隔离验收', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                'principal_ceiling_fen': 900_000, 'price_rate': price_rate, 'eligible_service_ids': [11],
            }
            configuration.update(configuration_extra or {})
            if tier_id is None:
                draft = save_store_card_draft(clerk, configuration=configuration)
            else:
                # The two store databases keep separate auto-increment counters.
                draft = PrepaidCardProduct.objects.create(pk=tier_id, **configuration)
            approved = review_store_card_tier(self.token, store_slug=store.slug, tier_id=draft.pk,
                                              expected_version=draft.version, decision='APPROVED', reason='核对原档条款')
            tier = set_store_card_tier_enabled(clerk, approved, expected_version=approved.version, enabled=True)
            if bank:
                registrar = admin('pc05-bank-registrar')
                registrar.admin_membership.roles.add(AdminRole.objects.create(
                    code=CARD_BANK_REGISTRAR, name=CARD_BANK_REGISTRAR, permissions=[CARD_BANK_REGISTER],
                ))
            balances = dict(wallets=list(Wallet.objects.order_by('pk').values()),
                            transactions=list(Transaction.objects.order_by('pk').values()))
            if bank:
                sale = self.seed_bank_payment(clerk, registrar, boss, tier, TRADE_NO, paid_fen, verify=verify)
                sale.grant = activated
                vars(sale).update(balances)
                return sale
            statement = StoreCardCashSource(StoreCardCashFacts(
                store.slug, TRADE_NO, f'{store.slug}:pc05-recipient', paid_fen, self.now, boss.pk, 1,
                'OPENING', tier.pk, 1, None,
            ), 'CNY', 'RECEIVED', f'{store.slug}:pc05-statement')
            proof = register_store_card_cash_proof(
                clerk, trade_no=TRADE_NO, recipient_ref=statement.facts.recipient_ref,
                paid_fen=paid_fen, received_at=self.now, boss=boss, product=tier, product_version=1,
                kind='OPENING', proof_image=proof_image('red'),
            )
            if verify:
                proof = reconcile_store_card_cash_proof(clerk, trade_no=TRADE_NO, expected_version=1,
                    decision='VERIFIED', read_source=lambda slug, number: statement)
            return SimpleNamespace(clerk=clerk, boss=boss, tier=tier, proof=proof, grant=activated,
                                   statement=statement, **balances)

    def opening(self, seed, *, policy_version=1, **overrides):
        def statement_reader(slug, number):
            self.assertEqual((slug, number), (seed.statement.facts.store_slug, TRADE_NO))
            return seed.statement

        fields = dict(boss=seed.boss, product=seed.tier, product_version=1, trade_no=TRADE_NO,
                      receipt_version=seed.proof.version, policy_version=policy_version, read_source=statement_reader)
        with lock_store_card_opening(seed.clerk, **(fields | overrides)) as authorization:
            return authorization

    def credit(self, seed, request_id, *, policy_version=1, **overrides):
        fields = dict(boss=seed.boss, product=seed.tier, product_version=seed.tier.version,
                      trade_no=seed.proof.trade_no if seed.proof else seed.entry.trade_no,
                      receipt_version=seed.proof.version if seed.proof else 2, policy_version=policy_version,
                      client_request_id=request_id, card=getattr(seed, 'card', None))
        return credit_store_card_cash(seed.clerk, **(fields | overrides))

    def seed_bank_payment(self, clerk, registrar, boss, tier, trade_no, paid_fen, *, verify=True, card=None):
        order = prepare_store_card_purchase(
            clerk, order_no=f'ORDER-{trade_no}', boss=boss, product=tier, product_version=tier.version,
            expected_fen=tier.opening_fen if card is None else paid_fen, card=card,
        )
        entry = register_store_card_bank_entry(
            registrar, trade_no=trade_no, recipient_ref=f'{order.store_slug}:isolated-bank-receiver',
            paid_fen=paid_fen, settled_at=self.now, proof_image=proof_image('red'), purchase_reference=order.order_no,
        )
        seed = SimpleNamespace(clerk=clerk, registrar=registrar, boss=boss, tier=tier, card=card,
                               entry=entry, order=order, proof=None)
        if verify:
            seed.proof = self.verify_bank(seed)
        return seed

    def seed_renewal(self, sale, card, trade_no, paid_fen, *, tier=None):
        return self.seed_bank_payment(sale.clerk, sale.registrar, sale.boss, tier or sale.tier, trade_no, paid_fen,
                                      card=card)

    def confirm_fields(self, entry):
        return dict(trade_no=entry.trade_no, expected_version=1, content_sha256=entry.content_sha256,
                    paid_fen=entry.paid_fen, recipient_ref=entry.recipient_ref, settled_at=entry.settled_at)

    def verify_bank(self, seed, *, actor=None, **overrides):
        fields = self.confirm_fields(seed.entry) | {'order_no': seed.order.order_no} | overrides
        return verify_store_card_bank_entry(actor or seed.clerk, **fields)

    def record_reversal(self, sale, trade_no, *, paid_fen=None):
        return register_store_card_bank_entry(
            sale.registrar, trade_no=trade_no, reverses_trade_no=sale.entry.trade_no,
            recipient_ref=sale.entry.recipient_ref, paid_fen=paid_fen or sale.entry.paid_fen,
            settled_at=timezone.now(), proof_image=proof_image('blue'),
        )

    def assert_no_posting(self, seed):
        self.assertEqual(list(Wallet.objects.order_by('pk').values()), seed.wallets)
        self.assertEqual(list(Transaction.objects.order_by('pk').values()), seed.transactions)
        for model in (BossCard, StoreCardReceipt, StoreReceiptClaim, StoreCardCredit):
            self.assertFalse(model.objects.exists(), model._meta.label)


@store_card_test_settings
class StoreCardIssuanceTest(StoreCardIssuanceFixtures, TestCase):
    def test_feature_requires_an_explicit_platform_override_and_current_license(self):
        self.configure()
        sale = self.seed_opening(self.store)
        client = self.platform_client()
        tier_feature = f'/api/admin/platform/license-tiers/BASIC/features/{LICENSE_FEATURE}'
        for tier in TIERS:
            listing = client.get(f'/api/admin/platform/license-tiers/{tier}/features')
            self.assertEqual(listing.status_code, 200, listing.content)
            self.assertEqual(listing.data['data']['features'][LICENSE_FEATURE],
                             {'mode': 'OFF', 'default_mode': 'OFF', 'overridden': False})
        _, scoped_admin = self.platform_identity('scoped-card-license-admin', scope=self.store.slug)
        self.assertEqual(self.platform_client(scoped_admin).put(tier_feature, {'mode': 'FULL'}, format='json').status_code,
                         403)
        with store_context(self.store), self.assertRaisesRegex(ValueError, 'License 暂不支持发卡'):
            self.opening(sale)
        with store_context(self.store), self.settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False):
            outcome, evidence = check_new_benefits(LICENSE_FEATURE)
            self.assertEqual((outcome, evidence['feature_mode']), ('DENY', 'OFF'))
        updated = client.put(tier_feature, {'mode': 'FULL'}, format='json')
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.data['data']['mode'], 'FULL')
        audit = client.get(tier_feature).data['data']['audit_events'][0]
        self.assertEqual((audit['actor']['id'], audit['before_override'], audit['after_override']),
                         (str(self.platform.pk), None, 'FULL'))
        store_status = client.get(f'/api/admin/platform/store-management/{self.store.pk}/license-status')
        self.assertEqual(store_status.status_code, 200, store_status.content)
        self.assertEqual(store_status.data['data']['feature_modes'][LICENSE_FEATURE], 'FULL')
        with store_context(self.store):
            authorized = self.opening(sale)
            self.assertEqual((authorized.license_id, authorized.terms.tier_id, authorized.policy_version,
                              authorized.paid_fen, authorized.permit),
                             (str(sale.grant.pk), sale.tier.pk, 1, OPENING_FEN, None))
            with self.settings(PREPAID_CARD_ENABLED=False), self.assertRaisesRegex(ValueError, '发卡尚未开放'):
                self.opening(sale)
            with patch('django.utils.timezone.now', return_value=sale.grant.ends_at + timedelta(days=1)):
                self.assertEqual(self.opening(sale).license_id, str(sale.grant.pk))
            with (patch('django.utils.timezone.now', return_value=sale.grant.ends_at + timedelta(days=10)),
                  self.assertRaisesRegex(ValueError, 'License 暂不支持发卡')):
                self.opening(sale)
            self.assert_no_posting(sale)
        self.set_feature_mode('READ_ONLY')
        with store_context(self.store), self.assertRaisesRegex(ValueError, 'License 暂不支持发卡'):
            self.opening(sale)

    def test_downgrade_and_expiry_restrict_new_benefits_and_preserve_existing_card(self):
        self.set_feature_mode('FULL', tier='PRO')
        self.configure()
        sale = self.seed_opening(self.store, license_tier='PRO')
        with store_context(self.store):
            # Existing card fixture with its historical terms and original receipt.
            old_card = BossCard.objects.create(boss=sale.boss, product=sale.tier, status='ACTIVE',
                                               principal_hundredths=150_019, opening_version=1,
                                               opening_price_rate=97, opening_service_ids=[31])
            old_receipt = StoreCardReceipt.objects.create(card=old_card, kind='OPENING', paid_fen=20_000,
                trade_no='PC05-ORIGINAL-CARD-FIXTURE', receipt_key='historic-card-fixture', operator=sale.clerk)
            before_card = BossCard.objects.values().get(pk=old_card.pk)
            before_receipt = StoreCardReceipt.objects.values().get(pk=old_receipt.pk)
            self.assertEqual(self.opening(sale).license_id, str(sale.grant.pk))
            change_at = self.now + timedelta(days=2)
            reduced, code = issue(self.token, store_slug=self.store.slug, tier='BASIC', kind='CHANGE',
                                  starts_at=change_at, ends_at=sale.grant.ends_at)
            staff_token = AccessToken(issue_account_tokens(sale.clerk)[0])
            activate_for_authenticated_staff(store=self.store, claims=staff_token, account_id=sale.clerk.pk, code=code)
            for now, status in ((change_at, 'ACTIVE'), (reduced.ends_at + timedelta(days=7), 'EXPIRED')):
                with self.subTest(status=status), patch('django.utils.timezone.now', return_value=now):
                    outcome, evidence = check_new_benefits(LICENSE_FEATURE)
                    self.assertEqual((outcome, evidence['status'], evidence['tier'], evidence['feature_mode']),
                                     ('DENY', status, 'BASIC', 'OFF'))
                    self.assertEqual(evidence['current']['id'], str(reduced.pk))
                    with self.assertRaisesRegex(ValueError, 'License 暂不支持发卡'):
                        self.opening(sale)
                    retained = BossCard.objects.get(pk=old_card.pk)
                    terms = retained.opening_terms()
                    self.assertEqual((retained.principal_hundredths, terms.tier_version, terms.price_rate),
                                     (150_019, 1, 97))
                    self.assertEqual(terms.rate_for_service(store_slug=self.store.slug, service_id=31,
                                                           is_companion_service=True), 97)
            self.assertEqual(BossCard.objects.values().get(pk=old_card.pk), before_card)
            self.assertEqual(StoreCardReceipt.objects.values().get(pk=old_receipt.pk), before_receipt)
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), sale.wallets)
            self.assertEqual(list(Transaction.objects.order_by('pk').values()), sale.transactions)

    def refresh_store_snapshot(self):
        with (self.captureOnCommitCallbacks(using='default', execute=True),
              self.captureOnCommitCallbacks(using=self.store.database_alias, execute=True), store_context(self.store)):
            business_status(self.store)
        with store_context(self.store):
            return LicenseStatusSnapshot.objects.values('store_slug', 'payload', 'signature', 'checked_at').get(pk=1)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires independent control and tenant databases')
    @override_settings(LICENSE_SNAPSHOT_CACHE_ENABLED=True)
    def test_signed_store_snapshot_reads_explicit_card_mode_without_authorizing_offline_issuance(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store)
        snapshot = self.refresh_store_snapshot()
        self.assertEqual(snapshot['payload']['tier_modes']['BASIC'][LICENSE_FEATURE], 'FULL')
        with patch('stores.license_status.status_for_store', side_effect=DatabaseError('isolated outage')):
            with store_context(self.store):
                outcome, evidence = check_new_benefits(LICENSE_FEATURE)
                self.assertEqual((outcome, evidence['license_source'], evidence['feature_mode']),
                                 ('ALLOW', 'CACHE', 'FULL'))
                with self.assertRaises(LicenseDecisionUnavailable):
                    self.opening(sale)
                with patch('django.utils.timezone.now', return_value=sale.grant.ends_at + timedelta(days=7)):
                    outcome, evidence = check_new_benefits(LICENSE_FEATURE)
                    self.assertEqual((outcome, evidence['status'], evidence['feature_mode']),
                                     ('DENY', 'EXPIRED', 'READ_ONLY'))
                self.assert_no_posting(sale)
            other = self.make_store('xinan', 'store_b')
            with store_context(other):
                LicenseStatusSnapshot.objects.update_or_create(pk=1, defaults=snapshot)
                self.assertEqual(check_new_benefits(LICENSE_FEATURE)[0], 'UNKNOWN')
        with self.captureOnCommitCallbacks(using='default', execute=True):
            self.set_feature_mode(None)
            with (store_context(self.store),
                  patch('stores.license_status.status_for_store', side_effect=DatabaseError('isolated outage'))):
                self.assertEqual(check_new_benefits(LICENSE_FEATURE)[0], 'UNKNOWN')
        with (store_context(self.store),
              patch('stores.license_status.status_for_store', side_effect=DatabaseError('isolated outage'))):
            outcome, evidence = check_new_benefits(LICENSE_FEATURE)
            self.assertEqual((outcome, evidence['license_source'], evidence['feature_mode']), ('DENY', 'CACHE', 'OFF'))

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires independent control and tenant databases')
    @override_settings(LICENSE_SNAPSHOT_CACHE_ENABLED=True)
    def test_signed_legacy_snapshot_preserves_existing_modes_with_card_off(self):
        self.seed_opening(self.store)
        with patch.dict(FEATURE_DEFAULTS):
            del FEATURE_DEFAULTS[LICENSE_FEATURE]
            legacy = self.refresh_store_snapshot()
        self.assertNotIn(LICENSE_FEATURE, legacy['payload']['tier_modes']['BASIC'])
        with (store_context(self.store),
              patch('stores.license_status.status_for_store', side_effect=DatabaseError('isolated outage'))):
            outcome, evidence = check_new_benefits(LICENSE_FEATURE)
            self.assertEqual((outcome, evidence['license_source'], evidence['feature_mode']), ('DENY', 'CACHE', 'OFF'))
            self.assertEqual(check_new_benefits('PROVIDER_PASS')[0], 'ALLOW')
            self.assertEqual(evidence['verified_snapshot'], {'payload': legacy['payload'], 'signature': legacy['signature']})
            self.assertEqual(LicenseStatusSnapshot.objects.values(*legacy).get(pk=1), legacy)
            # A local edit of the card mode invalidates the signed snapshot.
            legacy['payload']['tier_modes']['BASIC'][LICENSE_FEATURE] = 'FULL'
            LicenseStatusSnapshot.objects.filter(pk=1).update(payload=legacy['payload'])
            self.assertEqual(check_new_benefits(LICENSE_FEATURE)[0], 'UNKNOWN')

    def test_missing_threshold_pending_cash_and_current_source_absence_deny(self):
        self.set_feature_mode('FULL')
        sale = self.seed_opening(self.store, verify=False)
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '实收回执未核实'):
                self.opening(sale)
            sale.proof = reconcile_store_card_cash_proof(sale.clerk, trade_no=TRADE_NO, expected_version=1,
                decision='VERIFIED', read_source=lambda slug, number: sale.statement)
            with self.assertRaisesRegex(ValueError, '尚未登记高额发卡门槛'):
                self.opening(sale)
        self.configure()
        with store_context(self.store):
            for reader in (None, lambda slug, number: replace(sale.statement, state='REVERSED')):
                with self.assertRaisesRegex(ValueError, '独立实收或冲正凭证待核对'):
                    self.opening(sale, read_source=reader)
            self.assert_no_posting(sale)

    def test_high_amount_needs_live_permit_limit_and_current_issuer_certificate(self):
        self.set_feature_mode('FULL')
        threshold = 320_000
        self.configure(threshold=threshold)
        sale = self.seed_opening(self.store)
        with store_context(self.store), self.assertRaisesRegex(ValueError, '缺少有效许可'):
            self.opening(sale)

        issuer = self.certificate(self.store)
        permit = StoreCardHighAmountPermit('隔离发卡主体', issuer, 'PILOT-PC05-PERMIT', OPENING_FEN,
                                          self.now - timedelta(days=1), self.now + timedelta(days=1))
        self.configure(version=1, threshold=threshold, permit=permit)
        with store_context(self.store):
            self.assertEqual(self.opening(sale, policy_version=2).permit, permit)
            with (patch('django.utils.timezone.now', return_value=permit.valid_until),
                  self.assertRaisesRegex(ValueError, '缺少有效许可')):
                self.opening(sale, policy_version=2)

        self.configure(version=2, threshold=threshold, permit=replace(permit, maximum_fen=OPENING_FEN - 1))
        with store_context(self.store), self.assertRaisesRegex(ValueError, '超过许可限额'):
            self.opening(sale, policy_version=3)
        self.configure(version=3, threshold=threshold, permit=permit)
        self.assertNotEqual(self.certificate(self.store, expected=issuer), issuer)
        with store_context(self.store), self.assertRaisesRegex(ValueError, '当前有效发卡主体证照'):
            self.opening(sale, policy_version=4)
        self.configure(version=4, threshold=threshold)
        with store_context(self.store):
            for version, message in ((4, '许可配置版本已变化'), (5, '缺少有效许可')):
                with self.assertRaisesRegex(ValueError, message):
                    self.opening(sale, policy_version=version)
            audit = AdminAuditLog.objects.filter(resource='store-card-issuance-policy').latest('pk').request_body
            self.assertEqual((audit['platform_account_id'], audit['before']['permit_ref'], audit['after']['permit_ref']),
                             (str(self.platform.pk), permit.permit_ref, ''))
            self.assert_no_posting(sale)

    def test_configure_rechecks_live_platform_grant_and_version(self):
        _, finance = self.platform_identity('pc05-finance', role='FINANCE', scope=self.store.slug)
        _, scoped_admin = self.platform_identity('pc05-scoped-admin', scope=self.store.slug)
        for denied in (finance, scoped_admin, str(self.token)):
            with self.assertRaises(AccountChangeError):
                self.configure(token=denied)
        original = self.configure(threshold=0)
        with self.assertRaisesRegex(ValueError, '许可配置版本已变化'):
            self.configure(threshold=OPENING_FEN)
        PlatformRoleGrant.objects.filter(account=self.platform).update(is_active=False)
        with self.assertRaises(AccountChangeError):
            self.configure(version=1, threshold=OPENING_FEN)
        with store_context(self.store):
            self.assertEqual(StoreCardIssuancePolicy.objects.get(pk=original.pk).high_amount_threshold_fen, 0)
            self.assertEqual(AdminAuditLog.objects.filter(resource='store-card-issuance-policy').count(), 1)

    def test_verified_underpayment_does_not_authorize_issuance(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, paid_fen=OPENING_FEN - 1)
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '卡档版本或金额不符'):
                self.opening(sale)
            self.assert_no_posting(sale)

    def test_existing_cash_claim_denies_new_issuance(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store)
        with store_context(self.store):
            # Seed the legacy receipt conflict independently of any card posting.
            claim = StoreReceiptClaim.objects.create(receipt_key=sale.proof.receipt_key, purpose='CARD')
            with self.assertRaisesRegex(ValueError, '流水已登记'):
                self.opening(sale)
            self.assertEqual(list(StoreReceiptClaim.objects.values_list('pk', 'purpose')), [(claim.pk, 'CARD')])
            self.assertFalse(BossCard.objects.exists())
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), sale.wallets)
            self.assertEqual(list(Transaction.objects.order_by('pk').values()), sale.transactions)

    def test_bank_roles_are_separate_from_general_finance_and_wallet_permissions(self):
        with store_context(self.store):
            for code, permissions, valid in (
                    (CARD_BANK_REGISTRAR, [CARD_BANK_REGISTER], True),
                    (VERIFIER_ROLE, [VERIFY_PERMISSION], True),
                    ('store_finance', [CARD_BANK_REGISTER], False),
                    ('ordinary', ['wallet:recharge', CARD_BANK_REGISTER], False),
                    (CARD_BANK_REGISTRAR, [CARD_BANK_REGISTER, VERIFY_PERMISSION], False)):
                serializer = AdminRoleSerializer(data={'code': code, 'name': code, 'permissions': permissions})
                self.assertEqual(serializer.is_valid(), valid, serializer.errors)

    def test_bank_verification_requires_another_person_and_rechecks_both_roles(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True, verify=False)
        with store_context(self.store):
            verifier_role = sale.clerk.admin_membership.roles.get(code=VERIFIER_ROLE)
            registrar_role = sale.registrar.admin_membership.roles.get(code=CARD_BANK_REGISTRAR)
            sale.registrar.admin_membership.roles.add(verifier_role)
            cashier = admin('ordinary-wallet-cashier')
            cashier.admin_membership.roles.add(AdminRole.objects.create(
                code='wallet-cashier', name='普通充值验收', permissions=['wallet:recharge', 'recharge:view'],
            ))
            sale.wallets = list(Wallet.objects.order_by('pk').values())
            with self.assertRaisesRegex(PermissionDenied, '两名不同经办'):
                self.verify_bank(sale, actor=sale.registrar)
            with self.assertRaises(PermissionDenied):
                self.verify_bank(sale, actor=cashier)
            self.assertEqual(build_media_url(SimpleNamespace(account=cashier), sale.entry.proof_image), '')
            self.assertTrue(build_media_url(SimpleNamespace(account=sale.clerk), sale.entry.proof_image))
            registrar_role.is_active = False
            registrar_role.save(update_fields=['is_active'])
            with self.assertRaises(PermissionDenied):
                self.verify_bank(sale)
            self.assertFalse(StoreCardCashProof.objects.exists())
            registrar_role.is_active = True
            registrar_role.save(update_fields=['is_active'])
            sale.proof = self.verify_bank(sale)
            registrar_role.is_active = False
            registrar_role.save(update_fields=['is_active'])
            with self.assertRaises(PermissionDenied):
                self.credit(sale, 'bank-revoked-registrar')
            registrar_role.is_active = True
            registrar_role.save(update_fields=['is_active'])
            with self.assertRaisesRegex(PermissionDenied, '原款的授权核证经办'):
                credit_store_card_cash(sale.registrar, boss=sale.boss, product=sale.tier, product_version=1,
                                       policy_version=1, trade_no=TRADE_NO, receipt_version=sale.proof.version,
                                       client_request_id='bank-registrar-cannot-post')
            verifier_role.is_active = False
            verifier_role.save(update_fields=['is_active'])
            with self.assertRaises(PermissionDenied):
                self.credit(sale, 'bank-revoked-verifier')
            self.assertEqual(build_media_url(SimpleNamespace(account=sale.clerk), sale.entry.proof_image), '')
            self.assert_no_posting(sale)
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())

    def test_bank_original_and_purchase_both_required_with_exact_facts_and_retry(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, verify=False, bank=True)
        with store_context(self.store):
            another = prepare_store_card_purchase(sale.clerk, order_no='OTHER-CARD-ORDER-SAME-AMOUNT',
                boss=sale.boss, product=sale.tier, product_version=1, expected_fen=OPENING_FEN)
            self.assertEqual((sale.entry.settlement, sale.entry.currency, sale.entry.purchase_reference),
                             ('RECEIVED', 'CNY', sale.order.order_no))
            for changes in ({'paid_fen': OPENING_FEN - 1}, {'settled_at': sale.entry.settled_at - timedelta(seconds=1)},
                            {'recipient_ref': 'other:receiver'}, {'content_sha256': '0' * 64}, {'expected_version': 2}):
                with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, '银行原凭证版本、金额或结算信息不符'):
                    self.verify_bank(sale, **changes)
            with self.assertRaisesRegex(ValueError, '用途单号与本店原单不符'):
                self.verify_bank(sale, order_no=another.order_no)
            bank_fields = {'trade_no': TRADE_NO.lower(), 'recipient_ref': sale.entry.recipient_ref,
                           'paid_fen': OPENING_FEN, 'settled_at': sale.entry.settled_at,
                           'purchase_reference': sale.order.order_no}
            same = register_store_card_bank_entry(sale.registrar, **bank_fields, proof_image=proof_image('red'))
            self.assertEqual(same.pk, sale.entry.pk)
            with self.assertRaisesRegex(ValueError, '银行原号已登记'):
                register_store_card_bank_entry(sale.registrar, **(bank_fields | {'paid_fen': OPENING_FEN + 1}),
                                               proof_image=proof_image('red'))
            with self.assertRaisesRegex(ValueError, '银行收款方或实际人民币分无效'):
                register_store_card_bank_entry(sale.registrar, **bank_fields, currency='USD', proof_image=proof_image('red'))
            sale.proof = self.verify_bank(sale)
            self.assertEqual(self.verify_bank(sale).pk, sale.proof.pk)
            self.assertEqual((StoreCardBankEntry.objects.count(), StoreCardPurchaseOrder.objects.count(),
                              StoreCardCashProof.objects.count()), (1, 2, 1))
            self.assertEqual(list(AdminAuditLog.objects.filter(resource='store-card-bank-entry').order_by('pk')
                                  .values_list('request_body__action', 'operator_account_id')),
                             [('register', sale.registrar.pk), ('verify', sale.clerk.pk)])
            self.assert_no_posting(sale)

    def test_legacy_card_receipt_alone_is_not_an_independent_bank_entry(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store)
        with store_context(self.store):
            self.assertEqual(sale.proof.status, 'VERIFIED')
            with self.assertRaisesRegex(ValueError, '尚未关联独立银行到账与本店原单'):
                self.credit(sale, 'standalone-legacy-proof')
            self.assert_no_posting(sale)

    def test_bank_reversal_facts_are_separate_and_partial_reversal_already_blocks(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store):
            first = self.record_reversal(sale, 'PILOT-PC01-PARTIAL-REVERSAL', paid_fen=100)
            self.assertEqual((first.reverses_id, first.settlement, first.version), (sale.entry.pk, 'REVERSED', 1))
            with self.assertRaisesRegex(ValueError, '银行原款已冲正'):
                self.credit(sale, 'bank-partial-reversal')
            sale.registrar.admin_membership.roles.add(sale.clerk.admin_membership.roles.get(code=VERIFIER_ROLE))
            with self.assertRaisesRegex(PermissionDenied, '两名不同经办'):
                verify_store_card_bank_reversal(sale.registrar, **self.confirm_fields(first))
            first = verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(first))
            self.assertEqual(verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(first)).checked_at,
                             first.checked_at)
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version), ('VERIFIED', 2))
            with self.assertRaisesRegex(ValueError, '冲正累计超过'):
                self.record_reversal(sale, 'PILOT-PC01-EXCESS-REVERSAL', paid_fen=OPENING_FEN - 99)
            last = self.record_reversal(sale, 'PILOT-PC01-FINAL-REVERSAL', paid_fen=OPENING_FEN - 100)
            verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(last))
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version, sale.proof.source_ref, sale.proof.reversal_ref),
                             ('REVERSED', 3, sale.entry.source_ref, last.source_ref))
            self.assertEqual((sale.entry.paid_fen, sale.entry.settled_at, sale.entry.version),
                             (OPENING_FEN, self.now, 1))
            self.assertEqual(list(sale.entry.reversals.order_by('pk').values_list('paid_fen', 'version')),
                             [(100, 2), (OPENING_FEN - 100, 2)])
            self.assert_no_posting(sale)

    def test_verified_originals_open_and_renew_once_with_actual_tier_version(self):
        self.set_feature_mode('FULL')
        self.configure(threshold=600_000)
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store):
            opened = self.credit(sale, 'pc05-opening')
            card = opened.receipt.card
            self.assertEqual((card.boss_id, card.product_id, card.status, card.principal_hundredths),
                             (sale.boss.pk, sale.tier.pk, 'ACTIVE', 3_500_000))
            self.assertEqual((opened.principal_before_hundredths, opened.credited_hundredths,
                              opened.principal_after_hundredths), (0, 3_500_000, 3_500_000))
            self.assertEqual((opened.cash_proof_id, opened.cash_proof_version, opened.source_ref,
                              opened.receipt.operator_id, opened.operator_cycle, str(opened.license_id)),
                             (sale.proof.pk, 2, sale.entry.source_ref, sale.clerk.pk,
                              sale.clerk.business_cycle, str(sale.grant.pk)))
            self.assertEqual((opened.cash_proof.bank_entry_id, opened.cash_proof.purchase_order_id,
                              opened.cash_proof.registered_by_id, opened.cash_proof.verified_by_id),
                             (sale.entry.pk, sale.order.pk, sale.registrar.pk, sale.clerk.pk))
            self.assertEqual(self.credit(sale, 'pc05-opening', trade_no=TRADE_NO.lower()).pk, opened.pk)
            with self.assertRaisesRegex(ValueError, '流水已登记'):
                self.credit(sale, 'different-request-for-original')
            with transaction.atomic(), self.assertRaisesRegex(ValueError, '流水已登记为其他用途'):
                claim_store_receipt(TRADE_NO.lower(), purpose=StoreReceiptClaim.Purpose.WALLET)
            draft = save_store_card_draft(sale.clerk, product=sale.tier, expected_version=1, configuration={
                'name': sale.tier.name, 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                'principal_ceiling_fen': 900_000, 'price_rate': 91, 'eligible_service_ids': [12],
            })
            self.assertEqual(draft.version, 2)
            with self.assertRaisesRegex(ValueError, '卡档版本已变化'):
                self.credit(sale, 'pc05-opening')
            approved = review_store_card_tier(self.token, store_slug=self.store.slug, tier_id=draft.pk,
                                              expected_version=2, decision='APPROVED', reason='核对第二版卡档')
            tier = set_store_card_tier_enabled(sale.clerk, approved, expected_version=2, enabled=True)
            renewal = self.seed_renewal(sale, card, 'PILOT-PC05-ISOLATED-RENEWAL', 14_333, tier=tier)
            with self.assertRaisesRegex(ValueError, '请求编号已用于其他操作或店存卡实收内容不同'):
                self.credit(renewal, 'pc05-opening')
            renewed = self.credit(renewal, 'pc05-renewal')
            self.assertEqual(self.credit(renewal, 'pc05-renewal').pk, renewed.pk)
            card.refresh_from_db()
            self.assertEqual((renewed.receipt.card_id, renewed.cash_proof.product_version, renewed.receipt.kind,
                              renewed.receipt.paid_fen, renewed.principal_before_hundredths,
                              renewed.credited_hundredths, renewed.principal_after_hundredths),
                             (card.pk, 2, 'RENEWAL', 14_333, 3_500_000, 143_330, 3_643_330))
            self.assertEqual((card.principal_hundredths, card.opening_version, card.opening_price_rate,
                              card.opening_service_ids), (3_643_330, 1, 95, [11]))
            self.assertEqual(list(StoreCardReceipt.objects.order_by('pk').values_list('trade_no', flat=True)),
                             [TRADE_NO, renewal.proof.trade_no])
            self.assertCountEqual(StoreReceiptClaim.objects.values_list('receipt_key', 'purpose'),
                                  [(sale.proof.receipt_key, 'CARD'), (renewal.proof.receipt_key, 'CARD')])
            self.assertEqual((BossCard.objects.count(), StoreCardCredit.objects.count(),
                              IdempotencyKey.objects.filter(scope='store-card.credit').count()), (1, 2, 2))
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), sale.wallets)
            self.assertEqual(list(Transaction.objects.order_by('pk').values()), sale.transactions)
            with self.assertRaises(ValidationError):
                StoreCardCredit.objects.filter(pk=opened.pk).update(credited_hundredths=1)

    def test_credit_denies_unverified_original_or_invalid_current_authority_without_writes(self):
        self.configure()
        sale = self.seed_opening(self.store, verify=False, bank=True)
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '未登记该实收凭证'):
                self.credit(sale, 'pc05-denied')
            sale.proof = self.verify_bank(sale)
            with self.assertRaisesRegex(ValueError, 'License 暂不支持发卡'):
                self.credit(sale, 'pc05-denied')
        self.set_feature_mode('FULL')
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '未登记该实收凭证'):
                self.credit(sale, 'pc05-denied', trade_no='PILOT-PC05-UNKNOWN-ORIGINAL')
            with self.assertRaisesRegex(ValueError, '版本已变化'):
                self.credit(sale, 'pc05-denied', receipt_version=1)
            wrong_boss = ClubAccount.objects.create(username='another-pc05-boss', account_no='another-pc05-boss',
                                                    account_type='BOSS')
            with self.assertRaisesRegex(ValueError, '老板、用途、卡档版本或金额不符'):
                self.credit(sale, 'pc05-denied', boss=wrong_boss)
            ClubAccount.objects.filter(pk=sale.boss.pk).update(business_cycle=sale.boss.business_cycle + 1)
            with self.assertRaisesRegex(ValueError, '老板在店周期已变化'):
                self.credit(sale, 'pc05-denied')
            ClubAccount.objects.filter(pk=sale.boss.pk).update(business_cycle=sale.boss.business_cycle)
            role = sale.clerk.admin_membership.roles.get(code=VERIFIER_ROLE)
            role.is_active = False
            role.save(update_fields=['is_active'])
            with self.assertRaisesRegex(PermissionDenied, '实收核证授权'):
                self.credit(sale, 'pc05-denied')
            role.is_active = True
            role.save(update_fields=['is_active'])
            with (patch('django.utils.timezone.now', return_value=sale.grant.ends_at + timedelta(days=10)),
                  self.assertRaisesRegex(ValueError, 'License 暂不支持发卡')):
                self.credit(sale, 'pc05-denied')
            reversal = self.record_reversal(sale, 'PILOT-PC05-OPENING-REVERSED')
            with self.assertRaisesRegex(ValueError, '银行原款已冲正'):
                self.credit(sale, 'pc05-denied')
            verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version), ('REVERSED', 3))
            with self.assertRaisesRegex(ValueError, '已冲正'):
                self.credit(sale, 'pc05-denied')
            self.assert_no_posting(sale)
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())

    def test_verified_card_receipt_cannot_use_an_original_number_claimed_by_wallet(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store), transaction.atomic():
            self.assertTrue(claim_store_receipt(TRADE_NO.lower(), purpose=StoreReceiptClaim.Purpose.WALLET))
        with store_context(self.store):
            other_trade = 'WALLET-FIRST-BANK-FIXTURE'
            with transaction.atomic():
                self.assertTrue(claim_store_receipt(other_trade, purpose=StoreReceiptClaim.Purpose.WALLET))
            with self.assertRaisesRegex(ValueError, '已登记为普通钱包充值'):
                register_store_card_bank_entry(sale.registrar, trade_no=other_trade, recipient_ref=sale.entry.recipient_ref,
                    paid_fen=OPENING_FEN, settled_at=sale.entry.settled_at, proof_image=proof_image('red'),
                    purchase_reference=sale.order.order_no)
            self.assertFalse(StoreCardBankEntry.objects.filter(trade_no=other_trade).exists())
            with self.assertRaisesRegex(ValueError, '已登记为普通钱包充值'):
                self.credit(sale, 'pc05-wallet-source')
            self.assertEqual(StoreReceiptClaim.objects.filter(purpose='WALLET').count(), 2)
            self.assertTrue(StoreReceiptClaim.objects.filter(receipt_key=sale.proof.receipt_key, purpose='WALLET').exists())
            for model in (BossCard, StoreCardReceipt, StoreCardCredit):
                self.assertFalse(model.objects.exists(), model._meta.label)
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())

    def test_renewal_rechecks_minimum_ceiling_and_permit_for_resulting_principal(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store):
            opened = self.credit(sale, 'pc05-threshold-opening')
            card = opened.receipt.card
            for suffix, paid_fen, reason in (
                    ('small', 99, '最低续充金额'), ('large', 550_001, '本金上限'), ('permit', 100, '缺少有效许可')):
                renewal = self.seed_renewal(sale, card, f'PILOT-PC05-RENEWAL-{suffix}', paid_fen)
                with self.assertRaisesRegex(ValueError, reason):
                    self.credit(renewal, f'pc05-renewal-{suffix}')
            card.refresh_from_db()
            self.assertEqual(card.principal_hundredths, 3_500_000)
            self.assertEqual((StoreReceiptClaim.objects.count(), StoreCardReceipt.objects.count(),
                              StoreCardCredit.objects.count(),
                              IdempotencyKey.objects.filter(scope='store-card.credit').count()), (1, 1, 1, 1))
        permit = StoreCardHighAmountPermit('隔离发卡主体', self.certificate(self.store), 'PILOT-PC05-RENEWAL-PERMIT',
            OPENING_FEN + 100, self.now - timedelta(days=1), self.now + timedelta(days=1))
        self.configure(version=1, permit=permit)
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '许可配置版本已变化'):
                self.credit(renewal, 'pc05-renewal-permit')
            credited = self.credit(renewal, 'pc05-renewal-permit', policy_version=2)
            self.assertEqual((credited.principal_after_hundredths, credited.permit_ref, credited.policy_version),
                             (3_501_000, permit.permit_ref, 2))

    def test_renewal_denies_an_original_opening_that_was_reversed(self):
        self.set_feature_mode('FULL')
        self.configure(threshold=600_000)
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store):
            opened = self.credit(sale, 'pc05-reversed-opening')
            card = opened.receipt.card
            renewal = self.seed_renewal(sale, card, 'PILOT-PC05-OPENING-REVERSED-RENEWAL', 10_000)
            reversal = self.record_reversal(sale, 'PILOT-PC05-REVERSED-FUNDED-RECEIPT')
            verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
            with self.assertRaisesRegex(ValueError, '本卡有银行冲正待财务核对'):
                self.credit(renewal, 'pc05-reversed-opening-renewal')
            card.refresh_from_db()
            self.assertEqual(card.principal_hundredths, 3_500_000)
            self.assertEqual(list(StoreCardCredit.objects.values_list('pk', 'cash_proof_version', 'source_ref')),
                             [(opened.pk, 2, sale.entry.source_ref)])
            self.assertEqual((StoreReceiptClaim.objects.count(), StoreCardReceipt.objects.count(),
                              IdempotencyKey.objects.filter(scope='store-card.credit').count()), (1, 1, 1))

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_credit_same_original_number_is_independent_in_two_store_databases(self):
        self.set_feature_mode('FULL')
        self.configure()
        identical_ids = {'boss_id': 820051, 'tier_id': 820052}
        sale = self.seed_opening(self.store, bank=True, **identical_ids)
        other = self.make_store('xinan', 'store_b')
        self.configure(store=other)
        other_sale = self.seed_opening(other, bank=True, **identical_ids)
        self.assertEqual((sale.tier.pk, sale.boss.pk, sale.proof.trade_no),
                         (other_sale.tier.pk, other_sale.boss.pk, other_sale.proof.trade_no))
        with store_context(other):
            with self.assertRaisesRegex(ValueError, '不属于本店'):
                self.credit(sale, 'pc05-same-number')
            with self.assertRaises(PermissionDenied):
                read_store_card_bank_entry(sale.clerk, TRADE_NO)
            with self.assertRaisesRegex(ValueError, '银行原凭证版本、金额或结算信息不符'):
                self.verify_bank(other_sale, recipient_ref=sale.entry.recipient_ref)
            self.assert_no_posting(other_sale)
            second = self.credit(other_sale, 'pc05-same-number')
            self.assertEqual(second._state.db, 'store_b')
            self.assertEqual(StoreCardCredit.objects.get().cash_proof.bank_entry.store_slug, other.slug)
        with store_context(self.store):
            self.assert_no_posting(sale)
            first = self.credit(sale, 'pc05-same-number')
            self.assertEqual(first._state.db, 'store_a')
            self.assertEqual(StoreCardCredit.objects.get().cash_proof.bank_entry.store_slug, self.store.slug)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_number_and_tier_cannot_borrow_another_stores_threshold_or_issuer(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, tier_id=820053)
        other = self.make_store('xinan', 'store_b')
        other_sale = self.seed_opening(other, tier_id=820053)
        self.assertEqual((sale.tier.pk, sale.proof.trade_no), (other_sale.tier.pk, other_sale.proof.trade_no))
        with store_context(other):
            with self.assertRaisesRegex(ValueError, '不属于本店'):
                self.opening(sale)
            with self.assertRaisesRegex(ValueError, '尚未登记高额发卡门槛'):
                self.opening(other_sale)
        foreign_permit = StoreCardHighAmountPermit('邻店主体', self.certificate(self.store), 'NEIGHBOR-PERMIT',
            OPENING_FEN, self.now - timedelta(days=1), self.now + timedelta(days=1))
        with self.assertRaisesRegex(ValueError, '当前有效发卡主体证照'):
            self.configure(store=other, threshold=OPENING_FEN - 1, permit=foreign_permit)
        self.configure(store=other, threshold=OPENING_FEN - 1)
        with store_context(other):
            with self.assertRaisesRegex(ValueError, '缺少有效许可'):
                self.opening(other_sale)
            self.assert_no_posting(other_sale)
        with store_context(self.store):
            self.assertEqual(self.opening(sale).high_amount_threshold_fen, OPENING_FEN)
            self.assert_no_posting(sale)


@store_card_test_settings
class StoreCardFundingCommitTest(StoreCardIssuanceFixtures, TransactionTestCase):
    @skipUnless(connections['default'].vendor == 'mysql', 'Requires same-store MySQL row locks')
    def test_bank_verification_and_posting_take_two_staff_accounts_in_payroll_order(self):
        from concurrent.futures import ThreadPoolExecutor
        from queue import Queue
        from time import monotonic, sleep

        from common.mysql_test_support import mysql_locking_sessions

        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True, verify=False)
        with store_context(self.store):
            higher = admin('pc05-higher-bank-verifier')
            higher.admin_membership.roles.add(sale.clerk.admin_membership.roles.get(code=VERIFIER_ROLE))
            sale.clerk = higher
            wallets = list(Wallet.objects.order_by('pk').values())
            transactions = list(Transaction.objects.order_by('pk').values())
            low_id, high_id = sale.registrar.pk, higher.pk
            self.assertLess(low_id, high_id)
            database = connections[self.store.database_alias]

            for branch, operation in (
                    ('verify', lambda: self.verify_bank(sale)),
                    ('post', lambda: self.credit(sale, 'bank-staff-ascending-original'))):
                with self.subTest(branch=branch):
                    session = Queue()

                    def bank_request():
                        try:
                            with store_context(self.store):
                                with connections[self.store.database_alias].cursor() as cursor:
                                    cursor.execute('SELECT CONNECTION_ID()')
                                    session.put(cursor.fetchone()[0])
                                return operation()
                        finally:
                            connections.close_all()

                    with ThreadPoolExecutor(max_workers=1) as workers:
                        with transaction.atomic():
                            ClubAccount.objects.select_for_update().get(pk=low_id)
                            task = workers.submit(bank_request)
                            waiter = session.get(timeout=10)
                            deadline = monotonic() + 8
                            table = ClubAccount._meta.db_table
                            while not mysql_locking_sessions(database, table, session_id=waiter):
                                if task.done() or monotonic() >= deadline:
                                    self.fail(f'{branch} did not wait for registrar {low_id}')
                                sleep(0.05)
                            # Probe the next account in payroll's actual ascending order without creating a deadlock.
                            with database.cursor() as cursor:
                                cursor.execute('SELECT CONNECTION_ID()')
                                holder = cursor.fetchone()[0]
                                try:
                                    cursor.execute(f'SELECT id FROM {database.ops.quote_name(table)} '
                                                   'WHERE id = %s FOR UPDATE NOWAIT', [high_id])
                                except DatabaseError as exc:
                                    self.fail(f'{branch}: session {waiter} waits on low {low_id} while holding high '
                                              f'{high_id}; payroll-order session {holder} NOWAIT: {exc}')
                                self.assertEqual(cursor.fetchone()[0], high_id)
                            print(f'{branch}: session {waiter} waits on registrar {low_id}; '
                                  f'payroll-order session {holder} acquires verifier {high_id}', flush=True)
                        result = task.result(timeout=10)
                    if branch == 'verify':
                        sale.proof = result
                        self.assertEqual((result.registered_by_id, result.verified_by_id), (low_id, high_id))
                        self.assertFalse(StoreCardCredit.objects.exists())
                    else:
                        self.assertEqual(result.receipt.operator_id, high_id)
                        self.assertEqual(self.credit(sale, 'bank-staff-ascending-original').pk, result.pk)
                        self.assertEqual(StoreCardCredit.objects.count(), 1)
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), wallets)
            self.assertEqual(list(Transaction.objects.order_by('pk').values()), transactions)

    def test_bank_registration_and_match_audit_failure_roll_back_without_funds(self):
        self.set_feature_mode('FULL')
        self.configure()
        sale = self.seed_opening(self.store, bank=True, verify=False)
        with store_context(self.store):
            self.assertTrue(transaction.get_autocommit())
            files = sorted(path for path in Path(settings.MEDIA_ROOT).rglob('*') if path.is_file())
            with (patch('wallet.store_card_bank._audit_bank', side_effect=RuntimeError('银行凭证审计不可用')),
                  self.assertRaisesRegex(RuntimeError, '银行凭证审计不可用')):
                register_store_card_bank_entry(sale.registrar, trade_no='PILOT-PC01-BANK-AUDIT-ROLLBACK',
                    recipient_ref=sale.entry.recipient_ref, paid_fen=OPENING_FEN, settled_at=sale.entry.settled_at,
                    proof_image=proof_image('navy'), purchase_reference=sale.order.order_no)
            self.assertEqual(list(StoreCardBankEntry.objects.values_list('pk', flat=True)), [sale.entry.pk])
            self.assertEqual(sorted(path for path in Path(settings.MEDIA_ROOT).rglob('*') if path.is_file()), files)
            with (patch('wallet.store_card_bank._audit_bank', side_effect=RuntimeError('银行核证审计不可用')),
                  self.assertRaisesRegex(RuntimeError, '银行核证审计不可用')):
                self.verify_bank(sale)
            self.assertFalse(StoreCardCashProof.objects.exists())
            self.assertEqual(StoreCardPurchaseOrder.objects.get().pk, sale.order.pk)
            self.assertEqual(read_store_card_bank_entry(sale.clerk, TRADE_NO).version, 1)
            self.assertEqual(self.verify_bank(sale).status, 'VERIFIED')
            self.assert_no_posting(sale)

    def test_opening_and_renewal_roll_back_with_original_claim_and_allow_retry(self):
        self.set_feature_mode('FULL')
        self.configure(threshold=600_000)
        sale = self.seed_opening(self.store, bank=True)

        def credit_log_unavailable(*, receipt, cash_proof, request, **fields):
            self.assertEqual(BossCard.objects.get(pk=receipt.card_id).principal_hundredths,
                             fields['principal_after_hundredths'])
            self.assertTrue(StoreCardReceipt.objects.filter(pk=receipt.pk).exists())
            self.assertTrue(IdempotencyKey.objects.filter(pk=request.pk).exists())
            self.assertTrue(StoreReceiptClaim.objects.filter(receipt_key=cash_proof.receipt_key, purpose='CARD').exists())
            raise RuntimeError('模拟入账流水保存失败')

        with store_context(self.store):
            self.assertTrue(transaction.get_autocommit())
            with (patch.object(StoreCardCredit.objects, 'create', side_effect=credit_log_unavailable),
                  self.assertRaisesRegex(RuntimeError, '入账流水保存失败')):
                self.credit(sale, 'pc05-retry-opening')
            self.assert_no_posting(sale)
            self.assertFalse(IdempotencyKey.objects.filter(scope='store-card.credit').exists())
            sale.proof.refresh_from_db()
            self.assertEqual((sale.proof.status, sale.proof.version), ('VERIFIED', 2))
            opened = self.credit(sale, 'pc05-retry-opening')
            self.assertTrue(transaction.get_autocommit())
            self.assertEqual(StoreCardCredit.objects.get(pk=opened.pk).request.response,
                             {'credit_id': opened.pk})
            card = opened.receipt.card
            renewal = self.seed_renewal(sale, card, 'PILOT-PC05-RETRY-RENEWAL', 10_000)
            with (patch.object(StoreCardCredit.objects, 'create', side_effect=credit_log_unavailable),
                  self.assertRaisesRegex(RuntimeError, '入账流水保存失败')):
                self.credit(renewal, 'pc05-retry-renewal')
            card.refresh_from_db()
            renewal.proof.refresh_from_db()
            self.assertEqual((card.principal_hundredths, renewal.proof.status, renewal.proof.version),
                             (3_500_000, 'VERIFIED', 2))
            self.assertFalse(StoreReceiptClaim.objects.filter(receipt_key=renewal.proof.receipt_key).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id='pc05-retry-renewal').exists())
            self.assertEqual((StoreCardReceipt.objects.count(), StoreCardCredit.objects.count()), (1, 1))
            renewed = self.credit(renewal, 'pc05-retry-renewal')
            self.assertTrue(transaction.get_autocommit())
            self.assertEqual(BossCard.objects.get(pk=card.pk).principal_hundredths, 3_600_000)
            self.assertEqual(StoreCardCredit.objects.get(pk=renewed.pk).request.response, {'credit_id': renewed.pk})
