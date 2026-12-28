"""Verify closure principal from posted cash and WeChat lots in the same wallet."""
from tempfile import TemporaryDirectory

from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointFundingLot
from orders.tests.factories import make_console_user
from orders.tests.test_release_flow import screenshot
from wallet.closure_return_audit import already_recorded
from wallet.models import ClosureReturnCase, RechargeRecord, Transaction, Wallet, get_platform_wallet
from wallet.wechat_recharge_models import WeChatRechargeReceipt

from . import test_platform_closure_frozen_wechat_recheck as freeze_fixtures
from . import test_platform_closure_returns as closure_fixtures
from .context import store_context
from .db import transaction
from common.mysql_test_support import skip_unless_isolated_store_topology


TERMS = {'coin_units_per_coin': 100, 'expected_wallet_units': 2009, 'expected_principal_units': 1929}


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    REQUIRE_RECHARGE_PROOF=True, WALLET_BOOK_WRITE_GATE_ENABLED=False,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_BROKER_URL='memory://', ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan', 'testserver': 'shenglang'},
)
class MixedCashClosureReturnTest(TransactionTestCase):
    _fixtures = freeze_fixtures.FrozenWeChatSourceRecheckTest
    databases = _fixtures.databases
    setUp = _fixtures.setUp
    actor = _fixtures.actor
    platform_client = _fixtures.platform_client
    boss = _fixtures.boss
    points = _fixtures.points
    verified_recharge = _fixtures.verified_recharge
    wechat_recharge = _fixtures.wechat_recharge
    url = _fixtures.url
    enter_settlement = _fixtures.enter_settlement
    prepare = _fixtures.prepare
    payment = _fixtures.payment
    listed = _fixtures.listed
    assert_wechat_return_pending = closure_fixtures.PlatformClosureReturnTests.assert_wechat_return_pending
    _detail = _fixtures._detail
    _observe_signed_refund = _fixtures._observe_signed_refund
    _paused_wallet_gate = _fixtures._paused_wallet_gate
    _sqlite_read_wallet_book = _fixtures._sqlite_read_wallet_book

    def _posted_mixed_balance(self, store):
        account, wechat = self.wechat_recharge(store, amount_fen=123, gift=8)
        media = self.enterContext(TemporaryDirectory(prefix='pilot-closure-cash-proof-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        with store_context(store):
            user = make_console_user(['wallet:recharge', 'wallet:adjust'])
            cashier = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = cashier
            user.admin_membership.save(update_fields=['account'])
            client = APIClient(HTTP_HOST='admin.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(cashier)[0])
            quote = client.get('/api/admin/wallets/recharge-quote/', {'amount': 1000, 'coin_units_per_coin': 100})
            self.assertEqual(quote.data['code'], 0, quote.data)
            self.assertEqual(quote.data['data']['gift_amount'], 0)
            posted = client.post('/api/admin/wallets/recharge/', {
                'account_id': account.pk, 'amount': 1000, 'coin_units_per_coin': 100, 'gift_amount': 0,
                'trade_no': 'closure-mixed-cash-receipt', 'client_request_id': 'closure-mixed-cash-topup',
                'bonus_version': quote.data['data']['version'], 'proof_image': screenshot(),
            }, format='multipart')
            self.assertEqual(posted.data['code'], 0, posted.data)
            cash = RechargeRecord.objects.get(trade_no='closure-mixed-cash-receipt', account=account)
            self.assertTrue(cash.proof_image.storage.exists(cash.proof_image.name))
            wallet = cash.recharge_tx.wallet
            self.assertEqual((wechat.paid_fen, cash.paid_fen), (123, 100))
            self.assertEqual((wechat.recharge_tx.wallet_id, wallet.account_id), (wallet.pk, account.pk))
            adjusted = client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
                'amount': -301, 'coin_units_per_coin': 100, 'balance_kind': 'PREPAID',
                'remark': '隔离测试原钱包批次扣减', 'client_request_id': 'closure-mixed-cash-adjustment',
            }, format='json')
            self.assertEqual(adjusted.data['code'], 0, adjusted.data)
            self.assertEqual(list(Transaction.objects.filter(wallet=wallet).order_by('pk')
                                  .values_list('tx_type', 'amount', 'balance_after')),
                             [('TOPUP', 1230, 1230), ('GIFT', 80, 1310), ('TOPUP', 1000, 2310), ('ADJUST', -301, 2009)])
            self.assertEqual(dict(PointFundingLot.objects.filter(account=account).values_list('source_key', 'remaining')),
                             {f'recharge:{wechat.pk}': 1009, f'recharge:{cash.pk}': 1000})
        self.enter_settlement(store)
        return account, wechat, cash

    def _prepare_mixed(self, store, account):
        prepared = self.prepare(store, account, **TERMS)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        original = prepared.data['data']
        self.assertEqual(tuple(original[key] for key in ('wallet_balance', 'wallet_frozen_units', 'refund_fen',
                                                         'tail_hundredths')), (80, 1929, 192, 9))
        return original

    def _assert_original_parts(self, case, wechat, cash):
        parts = case.lots.values_list('source_key', 'principal_units', 'source_lot__remaining',
                                     'source_lot__gift_remaining')
        self.assertEqual({key: (principal, remaining, gift) for key, principal, remaining, gift in parts},
                         {f'recharge:{wechat.pk}': (929, 80, 80), f'recharge:{cash.pk}': (1000, 0, 0)})
        event = case.events.get(kind='PREPARED')
        self.assertEqual([(part['remaining_before'], part['gift_before'], part['principal_frozen'])
                          for part in event.detail['source_parts']], [(1009, 80, 929), (1000, 0, 1000)])
        self.assertTrue(already_recorded(self.second, event.pk))

    def test_posted_cash_and_wechat_return_remaining_principal_with_zero_fee(self):
        store = self.second
        account, wechat, cash = self._posted_mixed_balance(store)
        listing, row = self.listed(store, account.pk)
        fields = ('status', 'wallet_units', 'principal_units', 'gift_units', 'refund_fen', 'tail_hundredths')
        self.assertEqual(tuple(row[key] for key in fields), ('READY_TO_PREPARE', 2009, 1929, 80, 192, 9), row)
        self.assertTrue(listing.data['data']['summary']['complete'])
        original = self._prepare_mixed(store, account)
        case_id = original['case_id']
        with store_context(store):
            shop = get_platform_wallet()
            self.assertEqual(shop.balance, 0)
            Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
        # Record the isolated offline proof through the normal entry; the channel remains NOT_REQUESTED.
        payment = self.payment(store, case_id, amount_fen=192)
        self.assertEqual(payment.status_code, 200, payment.content)
        result = payment.data['data']
        self.assertEqual(tuple(result[key] for key in ('paid_fen', 'fee_fen', 'fee_policy', 'channel_status')),
                         (192, 0, 'SA02_PRINCIPAL_ZERO_V1', 'NOT_REQUESTED'))
        self.assertEqual(self.payment(store, case_id, amount_fen=192).data['data'], {**result, 'replayed': True})
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self._assert_original_parts(case, wechat, cash)
            event = case.events.get(kind='PAYMENT_RECORDED')
            self.assertEqual((event.detail['fee_fen'], event.detail['fee_policy']), (0, 'SA02_PRINCIPAL_ZERO_V1'))
            self.assertTrue(already_recorded(store, event.pk))
            self.assertEqual(case.paid_fen * 10 + case.tail_transaction.amount, case.principal_units)
            self.assertEqual((case.wallet.balance, case.wallet.frozen_amount), (80, 0))
            self.assertEqual((case.tail_transaction.wallet_id, case.tail_transaction.amount), (shop.pk, 9))

    def test_incomplete_mixed_sources_keep_total_unknown_even_when_wallet_balances(self):
        store = self.second
        account, wechat, cash = self._posted_mixed_balance(store)
        with store_context(store):
            for fault, reason in (
                ('cash proof', 'CASH_RECEIPT_MISSING'),
                ('wechat signature', 'CASH_RECEIPT_MISMATCH'),
                ('per-lot cap', 'CASH_LOT_AMOUNT_INVALID'),
            ):
                with self.subTest(fault=fault), transaction.atomic():
                    if fault == 'cash proof':
                        RechargeRecord.objects.filter(pk=cash.pk).update(proof_image='')
                    elif fault == 'wechat signature':
                        WeChatRechargeReceipt.objects.filter(recharge=wechat).update(evidence_signature='')
                    else:
                        # The wallet total still ties, but one batch exceeds its own original receipt.
                        PointFundingLot.objects.filter(source_key=f'recharge:{wechat.pk}').update(remaining=1311)
                        PointFundingLot.objects.filter(source_key=f'recharge:{cash.pk}').update(remaining=698)
                    self.assert_wechat_return_pending(
                        store, account, balance=2009, principal=1929, reason=reason,
                    )
                    transaction.set_rollback(True)

    @skip_unless_isolated_store_topology()
    def test_late_signed_refund_blocks_mixed_payout_and_preserves_original_prepare(self):
        store = self.second
        account, wechat, cash = self._posted_mixed_balance(store)
        original = self._prepare_mixed(store, account)
        case_id = original['case_id']
        original_events = self._detail(store, case_id)['events']
        self._observe_signed_refund(store, wechat, 123)
        blocked = self.payment(store, case_id, amount_fen=192)
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (409, 'CLOSURE_RETURN_LOT_MISMATCH'), blocked.content)
        with self._paused_wallet_gate():
            listing, row = self.listed(store, account.pk)
            fields = ('status', 'principal_units', 'refund_fen', 'frozen_units', 'paid_fen')
            self.assertEqual(tuple(row[key] for key in fields), ('REVIEW_REQUIRED', None, None, 1929, 0))
            self.assertIn('CASH_RECEIPT_MISMATCH', row['blocking_reasons'])
            self.assertFalse(listing.data['data']['summary']['complete'])
            self.assertIsNone(listing.data['data']['summary']['totals'])
            detail = self._detail(store, case_id)
            self.assertEqual({key: detail[key] for key in row}, row)
            self.assertEqual(detail['events'], original_events)
            self.assertEqual(self.prepare(store, account, **TERMS).data['data'], {**original, 'replayed': True})
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self._assert_original_parts(case, wechat, cash)
            self.assertEqual((case.wallet.balance, case.wallet.frozen_amount, case.version), (80, 1929, 1))
            self.assertEqual(list(case.events.values_list('kind', flat=True)), ['PREPARED'])
            self.assertEqual(list(Transaction.objects.filter(wallet=case.wallet, tx_type__startswith='CLOSURE_')
                                  .values_list('tx_type', 'amount')), [('CLOSURE_FREEZE', -1929)])
            self.assertIsNone(case.tail_transaction_id)
