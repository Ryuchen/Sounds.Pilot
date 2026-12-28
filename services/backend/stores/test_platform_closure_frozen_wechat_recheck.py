"""Frozen WeChat principal and its original prepare receipt."""

from contextlib import contextmanager, nullcontext
from datetime import timedelta
from unittest.mock import patch

from django.db import connections
from django.test import TransactionTestCase, override_settings

from integrations import test_wechatpay_payment_evidence as payment_fixtures
from wallet.closure_return_audit import already_recorded
from wallet.closure_settlement_readiness import build_closure_funds_readiness
from wallet.models import ClosureReturnCase, ClosureReturnEvent, ClosureReturnOutbox, Transaction, WalletBookWriteGate
from wallet.precision_upgrade import pause_wallet_writes
from wallet.wechat_recharge_models import WeChatRechargeReceipt
from wallet.wechat_recharge_posting import verified_refund_observation
from wallet.wechat_recharge_views import _query_original

from . import test_platform_closure_returns as closure_fixtures
from .context import current_database, store_context
from .db import transaction
from .models import PlatformAuditEvent
from common.mysql_test_support import skip_unless_isolated_store_topology


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang',
        'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
@skip_unless_isolated_store_topology()
class FrozenWeChatSourceRecheckTest(TransactionTestCase):
    _fixtures = closure_fixtures.PlatformClosureReturnTests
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
    release = _fixtures.release
    listed = _fixtures.listed

    def _detail(self, store, case_id):
        response = self.finance_client.get(self.url(store, f'/{case_id}'))
        self.assertEqual(response.status_code, 200, response.content)
        return response.data['data']

    def _assert_frozen(self, store, case_id, principal):
        with store_context(store):
            case = ClosureReturnCase.objects.select_related('wallet').get(pk=case_id)
            source = case.lots.select_related('source_lot').get()
            self.assertEqual((case.status, case.wallet.balance, case.wallet.frozen_amount),
                             ('FROZEN', 0, principal))
            self.assertEqual((source.source_lot.remaining, source.principal_units), (0, principal))
            event = case.events.get()
            self.assertEqual(event.kind, 'PREPARED')
            self.assertTrue(already_recorded(store, event.pk))
            ledger = list(Transaction.objects.filter(wallet_id=case.wallet_id).order_by('pk')
                          .values_list('pk', 'tx_type', 'amount', 'balance_before', 'balance_after'))
            self.assertEqual([row for row in ledger if row[1].startswith('CLOSURE_')],
                             [(case.freeze_transaction_id, 'CLOSURE_FREEZE', -principal, principal, 0)])
            return (case.version, case.freeze_transaction_id, event.pk, event.detail, event.response,
                    event.request_fingerprint, event.outbox.audit_id, event.outbox.attempts, ledger)

    def _prepare_wechat_return(self, store, amount_fen, terms):
        account, record = self.wechat_recharge(store, amount_fen=amount_fen, gift=0)
        self.enter_settlement(store)
        prepared = self.prepare(store, account, **terms)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        return account, record, prepared.data['data']

    def _observe_signed_refund(self, store, record, amount_fen):
        payment_fixtures.PaymentEvidenceTest.setUpClass()
        channel = payment_fixtures.PaymentEvidenceTest()
        channel.setUp()
        with store_context(store):
            receipt = record.wechat_receipt
            intent = receipt.intent
            channel.set_response({
                **channel.payload(), 'trade_state': 'REFUND', 'out_trade_no': intent.merchant_order_no,
                'transaction_id': receipt.transaction_id, 'success_time': receipt.paid_at.isoformat(),
                'amount': {'total': amount_fen, 'payer_total': amount_fen,
                           'currency': 'CNY', 'payer_currency': 'CNY'},
                'promotion_detail': [],
            })
            self.assertEqual(_query_original(intent, channel.gateway), 'REFUND')
            intent.refresh_from_db()
            self.assertIsNotNone(verified_refund_observation(intent))
            return receipt, intent

    def test_signed_refund_flags_zero_remaining_frozen_source_only_in_its_store(self):
        amount_fen, principal = 123, 1230
        terms = dict(coin_units_per_coin=100, expected_wallet_units=principal, expected_principal_units=principal)
        self.assertNotEqual(self.first.database_alias, self.second.database_alias)
        neighbor, neighbor_record, neighbor_original = self._prepare_wechat_return(self.first, amount_fen, terms)
        account, record, original = self._prepare_wechat_return(self.second, amount_fen, terms)
        neighbor_case, case_id = neighbor_original['case_id'], original['case_id']
        self.assertEqual((neighbor.pk, neighbor_record.trade_no), (account.pk, record.trade_no))
        self._assert_frozen(self.first, neighbor_case, principal)
        self._assert_frozen(self.second, case_id, principal)

        neighbor_before, neighbor_row = self.listed(self.first, neighbor.pk)
        neighbor_detail_before = self._detail(self.first, neighbor_case)
        self.assertEqual((neighbor_row['status'], neighbor_row['refund_fen']), ('FROZEN', amount_fen))
        before, row = self.listed(self.second, account.pk)
        self.assertEqual((row['status'], row['refund_fen']), ('FROZEN', amount_fen))
        self.assertTrue(before.data['data']['summary']['complete'])
        self._observe_signed_refund(self.second, record, amount_fen)

        after, row = self.listed(self.second, account.pk)
        detail = self._detail(self.second, case_id)
        neighbor_after, _ = self.listed(self.first, neighbor.pk)
        self.assertEqual(neighbor_after.data['data'], neighbor_before.data['data'])
        self.assertEqual(self._detail(self.first, neighbor_case), neighbor_detail_before)
        with store_context(self.first):
            receipt = WeChatRechargeReceipt.objects.select_related('intent').get(recharge=neighbor_record)
            self.assertIsNone(verified_refund_observation(receipt.intent))
        self._assert_frozen(self.first, neighbor_case, principal)
        self._assert_frozen(self.second, case_id, principal)

        for name, result in (('list', row), ('detail', detail)):
            with self.subTest(view=name):
                self.assertEqual(result['status'], 'REVIEW_REQUIRED', result)
                self.assertIsNone(result['principal_units'])
                self.assertIsNone(result['refund_fen'])
                self.assertEqual(result['frozen_units'], principal)
                self.assertTrue(result['blocking_reasons'], result)
        summary = after.data['data']['summary']
        with self.subTest(view='summary'):
            self.assertFalse(summary['complete'], summary)
            self.assertIsNone(summary['totals'])

    @contextmanager
    def _sqlite_read_wallet_book(self):
        alias = current_database()
        self.assertIn(alias, {self.first.database_alias, self.second.database_alias})
        db = connections[alias]
        self.assertEqual(db.vendor, 'sqlite')
        self.assertIn('mode=memory', db.settings_dict['NAME'])
        with db.cursor() as cursor:
            cursor.execute('PRAGMA query_only=ON')
        try:
            with transaction.atomic():
                yield
        finally:
            with db.cursor() as cursor:
                cursor.execute('PRAGMA query_only=OFF')

    @contextmanager
    def _paused_wallet_gate(self):
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            if connections[self.second.database_alias].vendor == 'mysql':
                with store_context(self.second):
                    WalletBookWriteGate.objects.get_or_create(pk=1)
                    self.assertTrue(pause_wallet_writes('closure-history-pause'))
                yield
            else:
                with (
                    patch('stores.platform_closure_returns.read_wallet_book', self._sqlite_read_wallet_book),
                    patch('wallet.closure_returns.read_wallet_book', self._sqlite_read_wallet_book),
                ):
                    yield

    def _assert_history_errors(self, store, case_id, account, terms, detail_status, code):
        detail = self.finance_client.get(self.url(store, f'/{case_id}'))
        replay = self.prepare(store, account, **terms)
        self.assertEqual((detail.status_code, detail.data.get('errorCode')), (detail_status, code), detail.content)
        self.assertEqual((replay.status_code, replay.data.get('errorCode')), (503, code), replay.content)

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False)
    def test_wallet_gate_recovers_original_prepare_when_late_signed_refund_blocks_current_amounts(self):
        amount_fen, principal = 123, 1230
        terms = dict(coin_units_per_coin=100, expected_wallet_units=principal, expected_principal_units=principal)
        store = self.second
        neighbor, neighbor_record, neighbor_original = self._prepare_wechat_return(self.first, amount_fen, terms)
        account, record, original = self._prepare_wechat_return(store, amount_fen, terms)
        case_id, neighbor_case_id = original['case_id'], neighbor_original['case_id']
        self.assertNotEqual(store.database_alias, self.first.database_alias)
        self.assertEqual((account.pk, record.trade_no), (neighbor.pk, neighbor_record.trade_no))
        frozen = self._assert_frozen(store, case_id, principal)
        neighbor_frozen = self._assert_frozen(self.first, neighbor_case_id, principal)
        neighbor_list = self.listed(self.first, neighbor.pk)[0].data['data']
        neighbor_detail = self._detail(self.first, neighbor_case_id)
        original_events = self._detail(store, case_id)['events']
        self.assertEqual(original_events[0]['client_request_id'], neighbor_detail['events'][0]['client_request_id'])
        receipt, intent = self._observe_signed_refund(store, record, amount_fen)

        for gate_enabled in (False, True):
            with self.subTest(gate_enabled=gate_enabled), (self._paused_wallet_gate() if gate_enabled else nullcontext()):
                listing, row = self.listed(store, account.pk)
                self.assertEqual((row['status'], row['principal_units'], row['refund_fen'], row['frozen_units']),
                                 ('REVIEW_REQUIRED', None, None, principal))
                self.assertIn('CASH_RECEIPT_MISMATCH', row['blocking_reasons'])
                self.assertFalse(listing.data['data']['summary']['complete'])
                self.assertIsNone(listing.data['data']['summary']['totals'])
                detail = self.finance_client.get(self.url(store, f'/{case_id}'))
                replay = self.prepare(store, account, **terms)
                self.assertEqual((detail.status_code, replay.status_code), (200, 200), (detail.content, replay.content))
                self.assertEqual({key: detail.data['data'][key] for key in row}, row)
                self.assertEqual(detail.data['data']['events'], original_events)
                self.assertEqual(replay.data['data'], {**original, 'replayed': True})
                self.assertEqual(self.listed(self.first, neighbor.pk)[0].data['data'], neighbor_list)
                self.assertEqual(self._detail(self.first, neighbor_case_id), neighbor_detail)
                neighbor_replay = self.prepare(self.first, neighbor, **terms)
                self.assertEqual(neighbor_replay.status_code, 200, neighbor_replay.content)
                self.assertEqual(neighbor_replay.data['data'], {**neighbor_original, 'replayed': True})

                if gate_enabled and connections[store.database_alias].vendor == 'mysql':
                    expected = (503, 'WALLET_BOOK_WRITE_PAUSED')
                elif not gate_enabled:
                    expected = (409, 'CLOSURE_RETURN_LOT_MISMATCH')
                else:
                    continue
                for response in (self.payment(store, case_id, amount_fen=amount_fen), self.release(store, case_id)):
                    self.assertEqual((response.status_code, response.data.get('errorCode')), expected, response.content)

        funds = build_closure_funds_readiness(store)['funds']
        self.assertEqual(funds['status'], 'UNKNOWN')
        self.assertIsNone(funds['totals'])
        self.assertIn('FROZEN_SNAPSHOT_INVALID', {item['code'] for item in funds['blockers']})
        with self._paused_wallet_gate(), store_context(store):
            event = ClosureReturnEvent.objects.get(case_id=case_id)
            for name, rows, changed, status, code in (
                ('response', ClosureReturnEvent._base_manager.filter(pk=event.pk),
                 {'response': {**event.response, 'refund_fen': 0}}, 409, 'CLOSURE_RETURN_HISTORY_INVALID'),
                ('recharge_receipt', WeChatRechargeReceipt.objects.filter(pk=receipt.pk),
                 {'evidence_signature': 'damaged'}, 409, 'CLOSURE_RETURN_HISTORY_INVALID'),
                ('refund_observation', type(intent).objects.filter(pk=intent.pk),
                 {'refund_observation': 'damaged'}, 409, 'CLOSURE_RETURN_HISTORY_INVALID'),
                ('platform_audit', PlatformAuditEvent.objects.filter(pk=event.outbox.audit_id),
                 {'detail': {}}, 503, 'CLOSURE_RETURN_AUDIT_REVIEW'),
                ('outbox_pending', ClosureReturnOutbox.objects.filter(event=event),
                 {'status': 'PENDING', 'audit_id': None}, 503, 'CLOSURE_RETURN_AUDIT_UNAVAILABLE'),
            ):
                with self.subTest(damage=name):
                    saved = rows.values(*changed).get()
                    rows.update(**changed)
                    try:
                        self._assert_history_errors(store, case_id, account, terms, status, code)
                    finally:
                        rows.update(**saved)
        self.assertEqual(self._assert_frozen(store, case_id, principal), frozen)
        self.assertEqual(self._assert_frozen(self.first, neighbor_case_id, principal), neighbor_frozen)

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False)
    def test_wallet_gate_rejects_signed_refund_observed_before_original_prepare(self):
        store = self.second
        terms = dict(coin_units_per_coin=100, expected_wallet_units=1230, expected_principal_units=1230)
        account, record, original = self._prepare_wechat_return(store, 123, terms)
        case_id = original['case_id']
        with store_context(store):
            event = ClosureReturnEvent.objects.get(case_id=case_id)
        with patch('wallet.wechat_recharge_posting.timezone.now', return_value=event.created_at - timedelta(seconds=1)):
            self._observe_signed_refund(store, record, 123)
        with self._paused_wallet_gate():
            self._assert_history_errors(store, case_id, account, terms, 409, 'CLOSURE_RETURN_HISTORY_INVALID')
