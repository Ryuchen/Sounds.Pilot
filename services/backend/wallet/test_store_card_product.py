from unittest import skipUnless

from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.test import TestCase
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from stores.context import resolve_store, store_context
from stores.models import Store
from wallet.models import BossCard, PrepaidCardProduct, StoreCardReceipt, Wallet
from wallet.recharge_receipts import receipt_key
from wallet.store_card_receipts import reject_wallet_recharge_reference


class StoreCardProductTest(TestCase):
    def create_product(self, **overrides):
        fields = dict(name='隔离测试卡', opening_fen=1_000, minimum_renewal_fen=100,
                      principal_ceiling_fen=2_000, price_rate=97, eligible_service_ids=[32])
        return PrepaidCardProduct.objects.create(**(fields | overrides))

    def enter_store(self):
        self.enterContext(store_context(Store(slug='sample', database_alias='default')))

    def test_new_tier_is_not_open_and_enable_requires_approval(self):
        self.enter_store()
        product = self.create_product()
        with self.assertRaisesRegex(ValueError, '未开放'):
            product.opening_terms(module_enabled=True)
        for review in (PrepaidCardProduct.Review.PENDING, PrepaidCardProduct.Review.REJECTED):
            with self.subTest(review=review), self.assertRaises(IntegrityError), transaction.atomic():
                PrepaidCardProduct.objects.filter(pk=product.pk).update(enabled=True, review=review)

    def test_opening_snapshot_uses_persisted_version_and_requires_module_gate(self):
        self.enter_store()
        product = self.create_product(enabled=True, review=PrepaidCardProduct.Review.APPROVED)
        product.refresh_from_db()
        with self.assertRaisesRegex(ValueError, '未开放'):
            product.opening_terms(module_enabled=False)
        old = product.opening_terms(module_enabled=True)
        PrepaidCardProduct.objects.filter(pk=product.pk).update(version=2, price_rate=95, eligible_service_ids=[33])
        product.refresh_from_db()
        new = product.opening_terms(module_enabled=True)
        self.assertEqual((old.tier_id, old.tier_version, old.price_rate, old.eligible_service_ids),
                         (product.pk, 1, 97, frozenset({32})))
        self.assertEqual((new.tier_id, new.tier_version, new.price_rate, new.eligible_service_ids),
                         (product.pk, 2, 95, frozenset({33})))

    def test_invalid_funding_limits_are_rejected_by_database(self):
        for fields in ({'opening_fen': 2_001}, {'minimum_renewal_fen': 0},
                       {'principal_ceiling_fen': 2_147_483_648}, {'price_rate': 101}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), transaction.atomic():
                self.create_product(**fields)

    def test_same_boss_cards_keep_separate_principal_and_opening_terms(self):
        self.enter_store()
        product = self.create_product()
        boss = ClubAccount.objects.create(username='store-card-test', account_no='card-boss-test',
                                          account_type=ClubAccount.AccountType.BOSS)
        first = BossCard.objects.create(boss=boss, product=product, status=BossCard.Status.ACTIVE,
                                        principal_hundredths=10_000, opening_version=1,
                                        opening_price_rate=97, opening_service_ids=[32])
        PrepaidCardProduct.objects.filter(pk=product.pk).update(version=2, price_rate=95, eligible_service_ids=[33])
        second = BossCard.objects.create(boss=boss, product=product, status=BossCard.Status.ACTIVE,
                                         principal_hundredths=15_000, opening_version=2,
                                         opening_price_rate=95, opening_service_ids=[33])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(list(boss.store_cards.order_by('pk').values_list('principal_hundredths', flat=True)),
                         [10_000, 15_000])
        self.assertEqual((first.opening_terms().price_rate, first.opening_terms().eligible_service_ids),
                         (97, frozenset({32})))
        self.assertEqual((second.opening_terms().price_rate, second.opening_terms().eligible_service_ids),
                         (95, frozenset({33})))
        self.assertFalse(Wallet.objects.filter(account=boss).exists())
        with self.assertRaises(IntegrityError), transaction.atomic():
            BossCard.objects.filter(pk=first.pk).update(status=BossCard.Status.CLOSED)

    def test_card_receipt_is_unique_across_cards_without_posting_funds(self):
        self.enter_store()
        product = self.create_product()
        boss = ClubAccount.objects.create(username='receipt-boss', account_no='receipt-boss',
                                          account_type=ClubAccount.AccountType.BOSS)
        clerk = ClubAccount.objects.create(username='receipt-clerk', account_no='receipt-clerk',
                                           account_type=ClubAccount.AccountType.STAFF)
        cards = [BossCard.objects.create(boss=boss, product=product, status=BossCard.Status.ACTIVE,
                                         opening_version=1, opening_price_rate=97)
                 for _ in range(2)]
        trade_no = 'test-card-receipt'
        receipt = StoreCardReceipt.objects.create(card=cards[0], kind=StoreCardReceipt.Kind.OPENING,
                                                  paid_fen=1_000, trade_no=trade_no,
                                                  receipt_key=receipt_key(trade_no), operator=clerk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StoreCardReceipt.objects.create(card=cards[1], kind=StoreCardReceipt.Kind.RENEWAL,
                                            paid_fen=2_000, trade_no=trade_no.upper(),
                                            receipt_key=receipt_key(trade_no.upper()), operator=clerk)
        self.assertEqual(list(cards[0].receipts.values_list('pk', 'paid_fen')), [(receipt.pk, 1_000)])
        self.assertFalse(cards[1].receipts.exists())
        self.assertEqual(list(boss.store_cards.values_list('principal_hundredths', flat=True)), [0, 0])
        self.assertFalse(Wallet.objects.filter(account=boss).exists())

    def test_store_card_prohibits_a_posted_ordinary_wallet_recharge_reference(self):
        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests import test_release_flow as release
        from orders.tests.factories import make_console_user, make_user
        from wallet.models import RechargeRecord, Transaction

        self.enter_store()
        boss = get_or_create_account_for_legacy_user(make_user())
        clerk = make_console_user(['wallet:recharge'])
        client = APIClient()
        client.force_authenticate(clerk)
        reference = 'Store-Card-Collision-Fixture'
        with self.settings(REQUIRE_RECHARGE_PROOF=True):
            posted = client.post('/api/admin/wallets/recharge/', {
                'account_id': boss.pk, 'amount': 1_000, 'trade_no': reference,
                'client_request_id': 'test-ordinary-recharge-reference', 'proof_image': release.screenshot(),
            }, format='multipart')
        self.assertEqual((posted.status_code, posted.data['code']), (200, 0), posted.data)
        record = RechargeRecord.objects.get(account=boss)
        self.assertEqual((record.recharge_tx.tx_type, record.recharge_tx.status),
                         (Transaction.TxType.TOPUP, Transaction.Status.SUCCESS))
        with self.assertRaisesRegex(ValueError, '已登记为普通钱包充值'):
            reject_wallet_recharge_reference(' store-card-collision-fixture ')
        reject_wallet_recharge_reference('no-record-for-this-test-reference')
        self.assertFalse(StoreCardReceipt.objects.exists())
        self.assertEqual(Wallet.objects.get(account=boss).balance, 1_000)

    def test_card_claim_rejects_original_trade_known_only_from_wallet_refund_query(self):
        from club_accounts.models import WechatIdentity
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest
        from wallet.models import RechargeRecord, StoreReceiptClaim, Transaction
        from wallet.store_card_receipts import claim_store_receipt
        from wallet.wechat_recharge import prepare_recharge
        from wallet.wechat_recharge_models import WeChatRechargeReceipt
        from wallet.wechat_recharge_posting import record_authenticated_refund, verified_refund_observation

        self.enterContext(store_context(resolve_store()))
        boss = ClubAccount.objects.create(username='refund-query-boss', account_no='refund-query-boss',
                                          account_type=ClubAccount.AccountType.BOSS)
        PaymentEvidenceTest.setUpClass()
        channel = PaymentEvidenceTest()
        channel.setUp()
        appid, mchid = channel.protocol.app_id, channel.protocol.merchant_id
        WechatIdentity.objects.create(account=boss, channel='OFFICIAL_H5', appid=appid, openid='refund-query-payer')
        intent = prepare_recharge(boss, appid=appid, mchid=mchid, amount_fen=1_000,
                                  client_request_id='isolated-original-recharge')
        reference = 'wx-card-refund-original-test'
        channel.set_response({
            'appid': appid, 'mchid': mchid, 'out_trade_no': intent.merchant_order_no,
            'transaction_id': reference, 'trade_state': 'REFUND',
        })
        record_authenticated_refund(intent.pk, channel.gateway.query_order(intent.merchant_order_no))
        intent.refresh_from_db()
        self.assertEqual(verified_refund_observation(intent)['transaction_id'], reference)
        self.assertFalse(WeChatRechargeReceipt.objects.filter(intent=intent).exists())

        with transaction.atomic():
            with self.assertRaisesRegex(ValueError, '已登记为普通钱包充值'):
                claim_store_receipt(f' {reference.upper()} ', purpose=StoreReceiptClaim.Purpose.CARD)
            self.assertFalse(StoreReceiptClaim.objects.exists())
        self.assertFalse(BossCard.objects.exists())
        self.assertFalse(StoreCardReceipt.objects.exists())
        self.assertFalse(Wallet.objects.filter(account=boss).exists())
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())

    def test_manual_wallet_recharge_arbitrates_before_credit_and_replays_original(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests import test_release_flow as release
        from orders.tests.factories import make_console_user, make_user
        from wallet.models import RechargeRecord, StoreReceiptClaim, Transaction
        from wallet.store_card_receipts import claim_store_receipt

        self.enter_store()
        boss = get_or_create_account_for_legacy_user(make_user())
        clerk = make_console_user(['wallet:recharge'])
        client = APIClient()
        client.force_authenticate(clerk)
        with transaction.atomic():
            self.assertTrue(claim_store_receipt('shared-cash-reference', purpose='CARD'))

        def post(reference, request_id):
            return client.post('/api/admin/wallets/recharge/', {
                'account_id': boss.pk, 'amount': 1_000, 'trade_no': reference, 'client_request_id': request_id,
                'proof_image': release.screenshot(),
            }, format='multipart')

        media = self.enterContext(TemporaryDirectory(prefix='pilot-card-claim-recharge-'))
        with self.settings(REQUIRE_RECHARGE_PROOF=True, MEDIA_ROOT=media):
            denied = post(' SHARED-CASH-REFERENCE ', 'wallet-claim-conflict')
            self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'RECHARGE_RECEIPT_CLAIM_CONFLICT'))
            self.assertFalse(RechargeRecord.objects.filter(account=boss).exists())
            self.assertFalse(Transaction.objects.filter(wallet__account=boss).exists())
            def fail_after_claim(*_args, **_kwargs):
                key = receipt_key('ordinary-cash-reference')
                self.assertEqual(StoreReceiptClaim.objects.get(receipt_key=key).purpose, 'WALLET')
                self.assertTrue(RechargeRecord.objects.filter(receipt_key=key).exists())
                raise RuntimeError('test rollback after claiming wallet receipt')

            with patch('console.views_wallet.post_recharge_assets', side_effect=fail_after_claim):
                with self.assertRaisesRegex(RuntimeError, 'after claiming wallet receipt'):
                    post('ordinary-cash-reference', 'wallet-claim-conflict')
            self.assertFalse(StoreReceiptClaim.objects.filter(receipt_key=receipt_key('ordinary-cash-reference')).exists())
            self.assertFalse(RechargeRecord.objects.filter(account=boss).exists())
            self.assertFalse(Transaction.objects.filter(wallet__account=boss).exists())
            normal = post('ordinary-cash-reference', 'wallet-claim-conflict')
            self.assertEqual((normal.status_code, normal.data['code']), (200, 0), normal.data)
            replay = post('ORDINARY-CASH-REFERENCE', 'wallet-claim-replay')
            self.assertEqual((replay.status_code, replay.data['code']), (200, 0), replay.data)
            self.assertTrue(replay.data['data']['replayed'])

        self.assertEqual(Wallet.objects.get(account=boss).balance, 1_000)
        self.assertEqual(Transaction.objects.filter(wallet__account=boss, tx_type='TOPUP').count(), 1)
        self.assertEqual(StoreReceiptClaim.objects.get(receipt_key=receipt_key('ordinary-cash-reference')).purpose,
                         StoreReceiptClaim.Purpose.WALLET)

    def test_missing_store_context_is_rejected(self):
        product = self.create_product(enabled=True, review=PrepaidCardProduct.Review.APPROVED)
        with store_context(None), self.assertRaisesRegex(ValueError, '不属于当前门店'):
            product.opening_terms(module_enabled=True)


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
            'requires two isolated store databases')
class StoreCardProductMultiTest(TestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def test_same_id_is_bound_to_the_source_store_database(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        stores = [
            Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })[0]
            for slug, alias in (('shenglang', 'store_a'), ('xinan', 'store_b'))
        ]
        rows = []
        for store, rate in zip(stores, (97, 95)):
            with store_context(store):
                product = PrepaidCardProduct.objects.create(
                    id=74001, name=store.slug, opening_fen=1_000, minimum_renewal_fen=100,
                    principal_ceiling_fen=2_000, price_rate=rate, eligible_service_ids=[32],
                    enabled=True, review=PrepaidCardProduct.Review.APPROVED,
                )
                rows.append(PrepaidCardProduct.objects.get(pk=product.pk))
        for index, (store, rate) in enumerate(zip(stores, (97, 95))):
            with store_context(store):
                with self.assertRaisesRegex(ValueError, '不属于当前门店'):
                    rows[1 - index].opening_terms(module_enabled=True)
                opening = rows[index].opening_terms(module_enabled=True)
                self.assertEqual((opening.tier_id, opening.store_slug, opening.price_rate),
                                 (74001, store.slug, rate))
        with self.assertRaisesRegex(ValueError, '不属于当前门店'):
            rows[0].opening_terms(module_enabled=True)
