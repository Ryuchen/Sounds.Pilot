"""SA02 boss-principal closure returns: scoped APIs, conservation and recovery."""
from datetime import datetime, timedelta, timezone as datetime_timezone
from concurrent.futures import ThreadPoolExecutor
import hashlib
from threading import Barrier, Event
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from engagement.models import MemberProfile, PointFundingLot, PointLedger, RechargePackage
from engagement.recharge_pricing import recharge_quote
from wallet.models import ClosureReturnCase, ClosureReturnEvent, ClosureReturnOutbox, RechargeRecord, Transaction, Wallet, get_platform_wallet

from .closure_clock import CLOCK_SOURCE, ControlClockEvidence
from .context import resolve_store, store_context
from .db import transaction
from .models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store
from .platform_auth import issue_tokens
from .tests_hosts import xinan_store


ROW_FIELDS = {
    'case_id', 'account_id', 'business_cycle', 'account_label', 'status',
    'wallet_units', 'principal_units', 'gift_units', 'compensation_units',
    'points_hundredths', 'frozen_units', 'refund_fen', 'paid_fen', 'version',
    'blocking_reasons', 'updated_at',
}


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class PlatformClosureReturnTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE and 'store_a' in self.databases:
            self.first, self.second = [
                Store.objects.update_or_create(slug=slug, defaults={
                    'database_alias': alias, 'name': name, 'status': Store.Status.ACTIVE,
                    'initialized_at': datetime.now(datetime_timezone.utc),
                })[0] for slug, alias, name in (
                    ('shenglang', 'store_a', '声浪电竞'), ('xinan', 'store_b', '兴安电竞'),
                )
            ]
        else:
            self.first, self.second = resolve_store(), xinan_store()
        self.first.status = Store.Status.ACTIVE
        self.first.save(update_fields=['status', 'updated_at'])
        self.super = self.actor('return-super', 'SUPER_ADMIN', '*', '13800009001')
        self.second_super = self.actor('return-second-super', 'SUPER_ADMIN', self.second.slug, '13800009002')
        self.finance = self.actor('return-finance', 'FINANCE', '*', '13800009003')
        self.viewer = self.actor('return-viewer', 'ORDER_VIEWER', '*', '13800009004')
        self.client = self.platform_client(self.super)
        self.second_client = self.platform_client(self.second_super)
        self.finance_client = self.platform_client(self.finance)
        self.viewer_client = self.platform_client(self.viewer)
        self.accounts = {}
        self.wallets = {}
        self.lots = {}
        self.recharge_sequence = 0
        for store, amount in ((self.first, 12500), (self.second, 7700)):
            with store_context(store):
                account = self.boss(807101, 'return-principal', store.slug + '-principal')
                wallet = Wallet.objects.create(account=account, balance=0)
                _record, lot = self.verified_recharge(store, account, wallet, amount)
                self.points(account, 321)
                self.accounts[store.slug] = account
                self.wallets[store.slug] = wallet
                self.lots[store.slug] = lot
        with store_context(self.first):
            self.gift = self.boss(807102, 'return-gift', '赠送待核')
            gift_wallet = Wallet.objects.create(account=self.gift, balance=0)
            self.verified_recharge(self.first, self.gift, gift_wallet, 600, gift=400)
            self.points(self.gift, 0)
            self.unknown = self.boss(807103, 'return-unknown', '混合快照待核')
            unknown_wallet = Wallet.objects.create(account=self.unknown, balance=0)
            _record, unknown_lot = self.verified_recharge(self.first, self.unknown, unknown_wallet, 1000)
            PointFundingLot.objects.filter(pk=unknown_lot.pk).update(gift_remaining=None)
            self.points(self.unknown, 0)
            self.compensation = self.boss(807104, 'return-compensation', '赔付待核')
            Wallet.objects.create(account=self.compensation, balance=900)
            PointFundingLot.objects.create(
                account=self.compensation, source_key='closure:compensation', remaining=900,
                kind='COMPENSATION',
            )
            self.points(self.compensation, 0)
            self.mismatch = self.boss(807105, 'return-mismatch', '钱包批次不一致')
            Wallet.objects.create(account=self.mismatch, balance=500)
            PointFundingLot.objects.create(
                account=self.mismatch, source_key='closure:mismatch', remaining=400, kind='PREPAID',
            )
            self.points(self.mismatch, 0)
            self.releasable = self.boss(807106, 'return-releasable', '可解除本金')
            releasable_wallet = Wallet.objects.create(account=self.releasable, balance=0)
            self.verified_recharge(self.first, self.releasable, releasable_wallet, 2300)
            self.points(self.releasable, 0)
            self.retirement_operator = ClubAccount.objects.create_account(
                id=807199, username='return-retirement-operator', account_type='STAFF', account_no='PILOT807199',
            )
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)
        patcher = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            self.now, CLOCK_SOURCE, 'sqlite-test:default',
        ))
        patcher.start()
        self.addCleanup(patcher.stop)

    def actor(self, username, role, scope, phone):
        actor = PlatformAccount.objects.create(
            username=username, nickname=username, phone=phone, is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
        return actor

    def platform_client(self, actor, host='admin.esports.club'):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def boss(self, pk, username, nickname):
        return ClubAccount.objects.create_account(
            id=pk, username=username, account_type='BOSS', account_no=f'PILOT{pk}', nickname=nickname,
        )

    def points(self, account, amount):
        MemberProfile.objects.create(account=account, points_balance=amount)
        if amount:
            PointLedger.objects.create(
                account=account, event_key=f'closure-return:points:{account.pk}', kind='TEST',
                amount=amount, balance_after=amount, remark='闭店返还测试积分',
            )

    def verified_recharge(self, store, account, wallet, amount, *, gift=0, bonus_snapshot=None):
        self.recharge_sequence += 1
        trade_no = f'{store.slug}-closure-cash-{account.pk}-{self.recharge_sequence}'
        record = RechargeRecord.objects.create(
            account=account, account_business_cycle=account.business_cycle,
            amount=amount, gift_amount=gift, trade_no=trade_no,
            receipt_key=hashlib.sha256(trade_no.casefold().encode()).hexdigest(),
            proof_image='recharges/closure-return-proof.jpg',
            bonus_snapshot=bonus_snapshot if bonus_snapshot is not None else {
                'amount': amount, 'gift_amount': gift, 'remaining': amount,
                'matches': [], 'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT',
            },
        )
        before = wallet.balance
        recharge_tx = Transaction.objects.create(
            wallet=wallet, tx_type='TOPUP', amount=amount, status='SUCCESS',
            balance_before=before, balance_after=before + amount,
            remark='闭店返还真实充值夹具',
        )
        gift_tx = None
        if gift:
            gift_tx = Transaction.objects.create(
                wallet=wallet, tx_type='GIFT', amount=gift, status='SUCCESS',
                balance_before=before + amount, balance_after=before + amount + gift,
                remark='闭店返还真实赠送夹具',
            )
        record.recharge_tx, record.gift_tx = recharge_tx, gift_tx
        record.save(update_fields=['recharge_tx', 'gift_tx'])
        wallet.balance += amount + gift
        wallet.total_recharge += amount
        wallet.total_gift += gift
        wallet.save(update_fields=['balance', 'total_recharge', 'total_gift'])
        lot = PointFundingLot.objects.create(
            account=account, source_key=f'recharge:{record.pk}', kind='RECHARGE',
            remaining=amount + gift, gift_remaining=gift,
        )
        return record, lot

    def wechat_recharge(self, store, *, amount_fen=123, gift=8, units=100):
        from django.utils import timezone

        from club_accounts.models import WechatIdentity
        from club_accounts.services import get_or_create_account_for_legacy_user
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest
        from integrations.wechatpay_payment_evidence import query_payment_evidence
        from orders.tests.factories import make_console_user
        from wallet.wechat_recharge import prepare_recharge
        from wallet.wechat_recharge_posting import post_verified_recharge, register_verified_receipt

        PaymentEvidenceTest.setUpClass()
        channel = PaymentEvidenceTest()
        channel.setUp()
        with store_context(store):
            account = self.boss(807107, 'return-wechat', '微信充值返还')
            Wallet.objects.create(account=account, coin_units_per_coin=units)
            self.points(account, 321)
            WechatIdentity.objects.create(account=account, channel='OFFICIAL_H5', appid='wx-test', openid='test-openid')
            RechargePackage.objects.create(amount=amount_fen, gift_amount=gift, points_rate=120, active=True)
            staff_user = make_console_user(['wallet:recharge'])
            staff = get_or_create_account_for_legacy_user(staff_user)
            staff_user.admin_membership.account = staff
            staff_user.admin_membership.save(update_fields=['account'])
            intent = prepare_recharge(
                account, appid='wx-test', mchid='123456', amount_fen=amount_fen, client_request_id='wechat-closure-topup',
            )
            channel.set_response({
                **channel.payload(), 'out_trade_no': intent.merchant_order_no, 'success_time': timezone.now().isoformat(),
                'amount': {'total': amount_fen, 'payer_total': amount_fen, 'currency': 'CNY', 'payer_currency': 'CNY'},
                'promotion_detail': [],
            })
            register_verified_receipt(query_payment_evidence(
                channel.gateway, intent_mchid=intent.mchid, intent_appid=intent.appid, out_trade_no=intent.merchant_order_no,
            ))
            return account, post_verified_recharge(intent.pk, actor=staff)

    def url(self, store, suffix=''):
        return f'/api/admin/platform/store-management/{store.pk}/closure/returns{suffix}'

    def enter_settlement(self, store):
        started = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure',
            {'reason_category': 'OPERATOR_REQUEST', 'reason': '闭店返还测试', 'client_request_id': f'closure-{store.slug}'},
            format='json',
        )
        self.assertEqual(started.status_code, 201, started.content)
        self.now += timedelta(days=31)
        confirmed = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/confirm-expiry',
            {'reason': '公示已满三十天', 'client_request_id': f'expiry-{store.slug}'}, format='json',
        )
        self.assertEqual(confirmed.status_code, 201, confirmed.content)

    def prepare(self, store, account=None, *, client=None, request_id='return-prepare-1', **overrides):
        account = account or self.accounts[store.slug]
        expected = 12500 if store == self.first else 7700
        if account == self.releasable:
            expected = 2300
        body = {
            'account_id': account.pk, 'business_cycle': account.business_cycle,
            'expected_wallet_units': expected, 'expected_principal_units': expected,
            'client_request_id': request_id,
        }
        body.update(overrides)
        return (client or self.client).post(self.url(store, '/prepare'), body, format='json')

    def payment(self, store, case_id, *, client=None, request_id='return-payment-1', **overrides):
        body = {
            'amount_fen': 12500, 'external_reference': 'OFFLINE-RETURN-0001',
            'proof_sha256': hashlib.sha256(b'closure-return-proof').hexdigest(),
            'occurred_at': '2026-11-25T02:00:00+00:00', 'client_request_id': request_id,
        }
        body.update(overrides)
        return (client or self.client).post(self.url(store, f'/{case_id}/record-payment'), body, format='json')

    def release(self, store, case_id, *, client=None, request_id='return-release-1', **overrides):
        body = {'reason': '核实尚未线下实付，解除本次冻结', 'client_request_id': request_id}
        body.update(overrides)
        return (client or self.client).post(self.url(store, f'/{case_id}/release'), body, format='json')

    def listed(self, store, account_id, *, client=None):
        response = (client or self.finance_client).get(self.url(store), {'page': 1, 'page_size': 100})
        self.assertEqual(response.status_code, 200, response.content)
        return response, next(row for row in response.data['data']['list'] if row['account_id'] == account_id)

    def hundredth_balance(self, store, remaining):
        with store_context(store), transaction.atomic():
            wallet = self.wallets[store.slug]
            old_balance = wallet.balance * 10
            source = self.lots[store.slug]
            legacy_lots = PointFundingLot.objects.filter(account=wallet.account).exclude(pk=source.pk)
            total = remaining + sum(10 * lot.remaining for lot in legacy_lots)
            Wallet.objects.filter(pk=wallet.pk).update(
                balance=total, total_recharge=wallet.total_recharge * 10,
                total_gift=wallet.total_gift * 10, coin_units_per_coin=100,
            )
            PointFundingLot.objects.filter(pk=source.pk).update(
                remaining=remaining, coin_units_per_coin=100,
            )
            Transaction.objects.create(
                wallet=wallet, tx_type='PAY', coin_units_per_coin=100, amount=total - old_balance,
                balance_before=old_balance, balance_after=total,
            )
            shop = get_platform_wallet(for_update=True)
            Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
            return shop.pk

    def test_hundredth_mixed_balance_records_principal_cash_and_credits_tail_once(self):
        store = self.first
        with store_context(store):
            self.verified_recharge(store, self.accounts[store.slug], self.wallets[store.slug], 1, gift=80)
        shop_id = self.hundredth_balance(store, 99_999)
        self.enter_settlement(store)
        _, ready = self.listed(store, self.accounts[store.slug].pk)
        self.assertEqual((ready['status'], ready['wallet_units'], ready['principal_units'], ready['gift_units'],
                          ready['refund_fen'], ready['tail_hundredths']),
                         ('READY_TO_PREPARE', 100_809, 100_009, 800, 10_000, 9))
        body = dict(expected_wallet_units=100_809, expected_principal_units=100_009, coin_units_per_coin=100)
        prepared = self.prepare(store, **body)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        row = prepared.data['data']
        self.assertEqual((row['principal_units'], row['refund_fen'], row['tail_hundredths']), (100_009, 10_000, 9))
        self.assertEqual((row['wallet_units'], row['wallet_balance'], row['gift_units'], row['wallet_frozen_units']),
                         (800, 800, 800, 100_009))
        self.assertEqual(self.prepare(store, **body).data['data'], {**row, 'replayed': True})
        case_id = row['case_id']
        failed = self.payment(store, case_id, amount_fen=10_001, request_id='wrong-hundredth-payment')
        self.assertEqual(failed.status_code, 409, failed.content)
        success = self.payment(store, case_id, amount_fen=10_000)
        self.assertEqual(success.status_code, 200, success.content)
        self.assertTrue(self.payment(store, case_id, amount_fen=10_000).data['data']['replayed'])
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            case.wallet.refresh_from_db()
            self.assertEqual((case.paid_fen, case.wallet.balance, case.wallet.frozen_amount), (10_000, 800, 0))
            self.assertEqual((case.tail_transaction.wallet_id, case.tail_transaction.amount), (shop_id, 9))
            self.assertEqual(Wallet.objects.get(pk=shop_id).balance, 9)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_TAIL').count(), 1)
            self.assertEqual(list(case.lots.order_by('source_lot_id').values_list('principal_units', flat=True)),
                             [99_999, 10])
            self.assertEqual(ClosureReturnOutbox.objects.filter(event__case=case, status='RECORDED').count(), 2)

    def test_tail_only_principal_settlement_has_no_external_payment(self):
        store = self.second
        shop_id = self.hundredth_balance(store, 9)
        self.enter_settlement(store)
        prepared = self.prepare(store, expected_wallet_units=9, expected_principal_units=9, coin_units_per_coin=100)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        url = self.url(store, f'/{case_id}/settle-tail')
        payload = {'client_request_id': 'tail-only-settlement'}
        self.assertEqual(self.finance_client.post(url, payload, format='json').status_code, 403)
        with store_context(store):
            Wallet.objects.filter(pk=shop_id).update(coin_units_per_coin=10)
        unready = self.client.post(url, payload, format='json')
        self.assertEqual(unready.data['errorCode'], 'CLOSURE_RETURN_TAIL_WALLET_REVIEW', unready.content)
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual((case.wallet.frozen_amount, case.events.count()), (9, 1))
            Wallet.objects.filter(pk=shop_id).update(coin_units_per_coin=100)
        settled = self.client.post(url, payload, format='json')
        self.assertEqual(settled.status_code, 200, settled.content)
        self.assertEqual((settled.data['data']['status'], settled.data['data']['paid_fen']), ('TAIL_SETTLED', 0))
        self.assertTrue(self.client.post(url, payload, format='json').data['data']['replayed'])
        self.assertEqual(self.release(store, case_id).status_code, 409)
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual((case.wallet.frozen_amount, case.payment_transaction_id, case.proof_sha256), (0, None, ''))
            self.assertEqual((case.tail_transaction.wallet_id, case.tail_transaction.amount), (shop_id, 9))
            self.assertEqual(Wallet.objects.get(pk=shop_id).balance, 9)
            event = ClosureReturnEvent.objects.get(case=case, kind='TAIL_SETTLED')
            self.assertNotIn('external_reference_sha256', event.detail)
            self.assertTrue(ClosureReturnOutbox.objects.filter(event=event, status='RECORDED').exists())
        from wallet.closure_settlement_readiness import build_closure_funds_readiness
        readiness = build_closure_funds_readiness(store)['funds']
        self.assertEqual(readiness['status'], 'CLEAR', readiness)
        self.assertEqual(readiness['counts']['completed'], 1)
        self.assertEqual(readiness['totals']['paid_fen'], 0)
        with store_context(store):
            Transaction.objects.filter(pk=case.tail_transaction_id).update(amount=8)
        damaged = build_closure_funds_readiness(store)['funds']
        self.assertEqual(damaged['status'], 'UNKNOWN', damaged)
        self.assertIn('TAIL_SETTLEMENT_INVALID', {row['code'] for row in damaged['blockers']})

    def test_legacy_freeze_releases_in_current_units_without_editing_old_receipt(self):
        store = self.first
        self.enter_settlement(store)
        prepared = self.prepare(store)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        original = prepared.data['data']
        with store_context(store):
            Wallet.objects.filter(pk=self.wallets[store.slug].pk).update(coin_units_per_coin=100, frozen_amount=125_000)
            PointFundingLot.objects.filter(pk=self.lots[store.slug].pk).update(coin_units_per_coin=100)
        self.assertEqual(self.prepare(store).data['data'], {**original, 'replayed': True})
        released = self.release(store, original['case_id'])
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual(released.data['data']['wallet_balance'], 125_000)
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=original['case_id'])
            self.assertEqual((case.freeze_transaction.amount, case.freeze_transaction.coin_units_per_coin), (-12_500, 10))
            self.assertEqual((case.release_transaction.amount, case.release_transaction.coin_units_per_coin), (125_000, 100))
            self.assertEqual(case.lots.get().source_lot.remaining, 125_000)
            event = ClosureReturnEvent.objects.get(case=case, kind='RELEASED')
            self.assertEqual((event.detail['principal_units'], event.detail['coin_units_per_coin']), (125_000, 100))

    def enable_wallet_cutover(self):
        from wallet.models import WalletBookWriteGate
        from .db import connection

        if not settings.ISOLATED_CONTROL_PLANE:
            self.skipTest('闭店资金停写需要物理隔离的门店 MySQL')
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True))
        for store in (self.first, self.second):
            with store_context(store):
                if connection.vendor != 'mysql':
                    self.skipTest('闭店资金停写需要 MySQL 共享行锁')
                WalletBookWriteGate.objects.get_or_create(pk=1)
            self.enter_settlement(store)

    def test_wallet_cutover_blocks_all_new_closure_writes_and_preserves_legacy_freeze(self):
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enable_wallet_cutover()
        store = self.second
        response = self.prepare(store)
        self.assertEqual(response.status_code, 201, response.content)
        original = response.data['data']
        case_id = original['case_id']
        with store_context(store):
            self.assertTrue(pause_wallet_writes('close-returns-before-cutover'))
        for action in (
            self.prepare(store, request_id='new-prepare-during-cutover'),
            self.payment(store, case_id, amount_fen=7700), self.release(store, case_id),
            self.client.post(self.url(store, f'/{case_id}/settle-tail'),
                             {'client_request_id': 'new-tail-during-cutover'}, format='json'),
        ):
            self.assertEqual((action.status_code, action.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), action.content)
            self.assertEqual(action['Cache-Control'], 'no-store')
        self.assertEqual(self.prepare(store).data['data'], {**original, 'replayed': True})
        self.assertEqual(self.prepare(store, expected_principal_units=7699).data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.assertEqual(self.prepare(store, client=self.finance_client).status_code, 403)
        other = self.prepare(self.first)
        self.assertEqual(other.status_code, 201, other.content)
        self.assertEqual(other.data['data']['principal_units'], 12500)
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual((case.status, case.wallet.frozen_amount, case.events.count()), ('FROZEN', 7700, 1))
            event = case.events.get()
            self.assertEqual(event.outbox.attempts, 1)
            ClosureReturnEvent._base_manager.filter(pk=event.pk).update(request_fingerprint='坏账据')
        invalid = self.prepare(store)
        self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                         (503, 'CLOSURE_RETURN_HISTORY_INVALID'), invalid.content)
        with store_context(store):
            ClosureReturnEvent._base_manager.filter(pk=event.pk).update(request_fingerprint=event.request_fingerprint)
        from wallet.closure_returns import _account_projection

        reading, converted = Event(), Event()

        def wait_for_conversion(account, **kwargs):
            reading.set()
            if not converted.wait(timeout=10):
                raise AssertionError('清单读请求未观察到换算完成')
            return _account_projection(account, **kwargs)

        def read_list():
            close_old_connections()
            try:
                return self.platform_client(self.finance).get(self.url(store))
            finally:
                close_old_connections()

        with patch('wallet.closure_returns._account_projection', side_effect=wait_for_conversion):
            with ThreadPoolExecutor(max_workers=1) as executor:
                before_cutover = executor.submit(read_list)
                try:
                    self.assertTrue(reading.wait(timeout=10))
                    with store_context(store):
                        self.assertTrue(convert_live_wallets(pause_request_id='close-returns-before-cutover')['changed'])
                finally:
                    converted.set()
                listing = before_cutover.result(timeout=10)
        self.assertEqual(listing.status_code, 200, listing.content)
        listed = listing.data['data']['list'][0]
        self.assertEqual((listed['principal_units'], listed.get('coin_units_per_coin', 10)), (7700, 10))
        self.assertEqual(self.prepare(store).data['data'], {**original, 'replayed': True})
        detail = self.client.get(self.url(store, f'/{case_id}'))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual((detail.data['data']['principal_units'], detail.data['data']['coin_units_per_coin']), (77000, 100))
        with store_context(store):
            self.assertTrue(resume_wallet_writes('close-returns-before-cutover', expected_coin_units=100))
        released = self.release(store, case_id)
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual((released.data['data']['wallet_balance'], released.data['data']['coin_units_per_coin']), (77000, 100))
        with store_context(store):
            self.assertEqual(list(Transaction.objects.filter(tx_type__in=('CLOSURE_FREEZE', 'CLOSURE_RELEASE'))
                                  .order_by('pk').values_list('amount', 'coin_units_per_coin')), [(-7700, 10), (77000, 100)])
            self.assertTrue(pause_wallet_writes('close-returns-after-release'))
        self.assertEqual(self.release(store, case_id).data['data'], {**released.data['data'], 'replayed': True})

    def test_cutover_replays_paid_and_tail_receipts_only_with_the_original_ledger(self):
        from wallet.precision_upgrade import pause_wallet_writes

        self.enable_wallet_cutover()
        for store, principal in ((self.first, 100009), (self.second, 9)):
            with self.subTest(store=store.slug):
                shop_id = self.hundredth_balance(store, principal)
                prepared = self.prepare(store, expected_wallet_units=principal, expected_principal_units=principal,
                                        coin_units_per_coin=100)
                self.assertEqual(prepared.status_code, 201, prepared.content)
                case_id = prepared.data['data']['case_id']

                def submit():
                    if principal >= 10:
                        return self.payment(store, case_id, amount_fen=principal // 10)
                    return self.client.post(self.url(store, f'/{case_id}/settle-tail'),
                                            {'client_request_id': 'tail-during-cutover'}, format='json')

                original = submit()
                self.assertEqual(original.status_code, 200, original.content)
                with store_context(store):
                    self.assertTrue(pause_wallet_writes('close-returns-after-payment'))
                replay = submit()
                self.assertEqual(replay.data['data'], {**original.data['data'], 'replayed': True})
                with store_context(store):
                    case = ClosureReturnCase.objects.get(pk=case_id)
                    self.assertEqual((case.wallet.frozen_amount, case.events.count(), case.paid_fen),
                                     (0, 2, principal // 10))
                    self.assertEqual(Wallet.objects.get(pk=shop_id).balance, 9)
                    event = case.events.exclude(kind='PREPARED').get()
                    self.assertEqual(event.outbox.attempts, 1)
                    ClosureReturnEvent._base_manager.filter(pk=event.pk).update(
                        response={**event.response, 'wallet_balance': 999, 'wallet_units': 999})
                damaged_response = submit()
                self.assertEqual((damaged_response.status_code, damaged_response.data.get('errorCode')),
                                 (503, 'CLOSURE_RETURN_HISTORY_INVALID'), damaged_response.content)
                with store_context(store):
                    ClosureReturnEvent._base_manager.filter(pk=event.pk).update(response=event.response)
                    Transaction.objects.filter(pk=case.tail_transaction_id).update(amount=8)
                damaged = submit()
                self.assertEqual((damaged.status_code, damaged.data.get('errorCode')),
                                 (503, 'CLOSURE_RETURN_HISTORY_INVALID'), damaged.content)
                detail = self.client.get(self.url(store, f'/{case_id}'))
                self.assertEqual((detail.status_code, detail.data.get('errorCode')),
                                 (409, 'CLOSURE_RETURN_HISTORY_INVALID'), detail.content)

    def test_original_closure_payment_completes_only_pending_audit_during_cutover(self):
        from wallet.precision_upgrade import pause_wallet_writes

        self.enable_wallet_cutover()
        store = self.second
        case_id = self.prepare(store).data['data']['case_id']
        with patch('wallet.closure_return_audit.record_committed_event', side_effect=DatabaseError):
            response = self.payment(store, case_id, amount_fen=7700)
        self.assertEqual((response.status_code, response.data.get('errorCode')),
                         (503, 'CLOSURE_RETURN_AUDIT_UNAVAILABLE'), response.content)
        with store_context(store):
            event = ClosureReturnEvent.objects.get(case_id=case_id, kind='PAYMENT_RECORDED')
            self.assertEqual((event.case.status, event.outbox.status), ('PAID', 'PENDING'))
            self.assertTrue(pause_wallet_writes('close-returns-awaiting-audit'))
        replay = self.payment(store, case_id, amount_fen=7700)
        self.assertEqual(replay.data['data'], {**event.response, 'replayed': True})
        with store_context(store):
            pending = ClosureReturnOutbox.objects.get(event=event)
            self.assertEqual((pending.status, pending.attempts), ('RECORDED', 2))
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_PAYMENT').count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='closure_return.payment_recorded',
                         target_store_slug=store.slug, target_id=str(event.pk)).count(), 1)

    def test_cutover_audit_worker_repairs_pending_tail_before_read_only_recovery(self):
        from wallet.closure_return_audit import mark_recorded
        from wallet.precision_upgrade import pause_wallet_writes
        from wallet.tasks import recover_closure_return_audits

        self.enable_wallet_cutover()
        store = self.second
        shop_id = self.hundredth_balance(store, 9)
        prepared = self.prepare(store, expected_wallet_units=9, expected_principal_units=9, coin_units_per_coin=100)
        case_id = prepared.data['data']['case_id']
        path = self.url(store, f'/{case_id}')
        with patch('wallet.closure_return_audit.record_committed_event', side_effect=DatabaseError):
            uncertain = self.client.post(path + '/settle-tail', {'client_request_id': 'tail-audit-scan'}, format='json')
        self.assertEqual((uncertain.status_code, uncertain.data.get('errorCode')),
                         (503, 'CLOSURE_RETURN_AUDIT_UNAVAILABLE'), uncertain.content)
        with store_context(store):
            self.assertTrue(pause_wallet_writes('pause-for-tail-audit'))
        waiting = self.client.get(path)
        self.assertEqual((waiting.status_code, waiting.data.get('errorCode')),
                         (503, 'CLOSURE_RETURN_AUDIT_UNAVAILABLE'), waiting.content)

        self.hundredth_balance(self.first, 9)
        other = self.prepare(self.first, expected_wallet_units=9, expected_principal_units=9, coin_units_per_coin=100)
        other_id = other.data['data']['case_id']
        with patch('wallet.closure_return_audit.record_committed_event', side_effect=DatabaseError):
            failed = self.client.post(self.url(self.first, f'/{other_id}/settle-tail'),
                                      {'client_request_id': 'tail-audit-scan'}, format='json')
        self.assertEqual(failed.data['errorCode'], 'CLOSURE_RETURN_AUDIT_UNAVAILABLE')
        with store_context(self.first):
            tampered = ClosureReturnEvent.objects.get(case_id=other_id, kind='TAIL_SETTLED')
            ClosureReturnEvent._base_manager.filter(pk=tampered.pk).update(platform_actor_id=self.second_super.pk)
            self.assertEqual(recover_closure_return_audits(), 0)
            self.assertEqual(tampered.outbox.status, 'REVIEW')
            with self.assertRaises(ValueError):
                mark_recorded(self.first, tampered.pk, 1)
        self.assertFalse(PlatformAuditEvent.objects.filter(action='closure_return.tail_settled',
                         target_store_slug=self.first.slug, target_id=str(tampered.pk)).exists())
        with store_context(store):
            self.assertEqual(recover_closure_return_audits(), 1)
            self.assertEqual(recover_closure_return_audits(), 0)
            self.assertEqual(Wallet.objects.get(pk=shop_id).balance, 9)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_TAIL').count(), 1)
        complete = self.client.get(path)
        self.assertEqual(complete.status_code, 200, complete.content)
        self.assertEqual(complete.data['data']['status'], 'TAIL_SETTLED')

    def test_cutover_rechecks_closure_permission_after_waiting_for_wallet_lock(self):
        from wallet.closure_returns import _lock_wallet_account

        self.enable_wallet_cutover()
        store = self.second
        case_id = self.prepare(store).data['data']['case_id']
        entered = Event()

        def observe_wallet_lock(*args, **kwargs):
            entered.set()
            return _lock_wallet_account(*args, **kwargs)

        def register_payment():
            close_old_connections()
            try:
                return self.payment(store, case_id, client=self.platform_client(self.super), amount_fen=7700)
            finally:
                close_old_connections()

        with patch('wallet.closure_returns._lock_wallet_account', side_effect=observe_wallet_lock):
            with ThreadPoolExecutor(max_workers=1) as executor:
                with store_context(store), transaction.atomic():
                    Wallet.objects.select_for_update().get(pk=self.wallets[store.slug].pk)
                    submitted = executor.submit(register_payment)
                    self.assertTrue(entered.wait(timeout=10))
                    PlatformRoleGrant.objects.filter(account=self.super).update(is_active=False)
                denied = submitted.result(timeout=10)
        self.assertEqual((denied.status_code, denied.data.get('errorCode')), (403, 'PLATFORM_FORBIDDEN'), denied.content)
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual((case.status, case.wallet.frozen_amount, case.events.count()), ('FROZEN', 7700, 1))
            self.assertFalse(Transaction.objects.filter(tx_type='CLOSURE_PAYMENT').exists())

    def test_same_offline_receipt_cannot_settle_two_different_closure_cases(self):
        self.enable_wallet_cutover()
        store = self.first
        first = self.prepare(store).data['data']['case_id']
        second = self.prepare(store, self.releasable, request_id='shared-cash-reference-prepare').data['data']['case_id']
        parallel = Barrier(2)

        def payment(case, amount):
            close_old_connections()
            try:
                client = self.platform_client(self.super)
                parallel.wait(timeout=10)
                return self.payment(store, case, client=client, amount_fen=amount, request_id=f'case-payment-{amount}')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = (executor.submit(payment, first, 12500), executor.submit(payment, second, 2300))
            responses = [future.result(timeout=20) for future in futures]
        self.assertCountEqual([(response.status_code, response.data.get('errorCode')) for response in responses],
                              [(200, None), (409, 'CLOSURE_RETURN_REFERENCE_CONFLICT')])
        with store_context(store):
            cases = list(ClosureReturnCase.objects.order_by('status').select_related('wallet'))
            self.assertEqual(len(cases), 2)
            frozen, paid = cases
            self.assertEqual((frozen.status, frozen.wallet.frozen_amount), ('FROZEN', frozen.principal_units))
            self.assertEqual((paid.status, paid.wallet.frozen_amount, paid.paid_fen), ('PAID', 0, paid.principal_units))
            self.assertEqual(ClosureReturnEvent.objects.filter(kind='PAYMENT_RECORDED').count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_PAYMENT').count(), 1)

    def test_permissions_scope_host_status_and_no_store(self):
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(self.url(self.first)).status_code, 401)
        self.assertEqual(self.finance_client.get(self.url(self.first)).status_code, 409)
        self.enter_settlement(self.first)
        self.assertEqual(self.viewer_client.get(self.url(self.first)).status_code, 403)
        self.assertEqual(self.second_client.get(self.url(self.first)).status_code, 403)
        self.assertEqual(self.prepare(self.first, client=self.finance_client).status_code, 403)
        self.assertEqual(self.prepare(self.first, client=self.second_client).status_code, 403)
        wrong_host = self.platform_client(self.super, host='sl.esports.club')
        self.assertEqual(wrong_host.get(self.url(self.first)).status_code, 403)
        response = self.finance_client.get(self.url(self.first))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(set(response.data['data']), {'list', 'total', 'page', 'page_size', 'has_more', 'summary'})

    def test_two_stores_same_numeric_account_and_request_id_are_independent(self):
        self.enter_settlement(self.first)
        self.enter_settlement(self.second)
        self.assertEqual(self.accounts[self.first.slug].pk, self.accounts[self.second.slug].pk)
        first = self.prepare(self.first, request_id='shared-return-request')
        second = self.prepare(self.second, request_id='shared-return-request')
        self.assertEqual((first.status_code, second.status_code), (201, 201), (first.content, second.content))
        self.assertNotEqual(first.data['data']['case_id'], second.data['data']['case_id'])
        self.assertEqual((first.data['data']['wallet_balance'], first.data['data']['wallet_frozen_units']), (0, 12500))
        self.assertEqual((second.data['data']['wallet_balance'], second.data['data']['wallet_frozen_units']), (0, 7700))
        with store_context(self.first):
            self.assertEqual((Wallet.objects.get(account=self.accounts[self.first.slug]).balance,
                              Wallet.objects.get(account=self.accounts[self.first.slug]).frozen_amount), (0, 12500))
            self.assertEqual(PointFundingLot.objects.get(pk=self.lots[self.first.slug].pk).remaining, 0)
        with store_context(self.second):
            self.assertEqual((Wallet.objects.get(account=self.accounts[self.second.slug]).balance,
                              Wallet.objects.get(account=self.accounts[self.second.slug]).frozen_amount), (0, 7700))
            self.assertEqual(ClosureReturnCase.objects.count(), 1)

    def test_inventory_is_fail_closed_and_summary_never_turns_unknown_into_zero(self):
        self.enter_settlement(self.first)
        self.enter_settlement(self.second)
        second_response, ready = self.listed(self.second, 807101)
        self.assertEqual(set(ready), ROW_FIELDS)
        self.assertEqual(ready['status'], 'READY_TO_PREPARE')
        self.assertEqual((ready['wallet_units'], ready['principal_units'], ready['refund_fen']), (7700, 7700, 7700))
        self.assertEqual((ready['gift_units'], ready['compensation_units'], ready['points_hundredths']), (0, 0, 321))
        self.assertTrue(second_response.data['data']['summary']['complete'])
        self.assertEqual(second_response.data['data']['summary']['totals']['principal_units'], 7700)
        response = self.finance_client.get(self.url(self.first), {'page_size': 100})
        data = response.data['data']
        rows = {row['account_id']: row for row in data['list']}
        self.assertFalse(data['summary']['complete'])
        self.assertIsNone(data['summary']['totals'])
        self.assertEqual(rows[self.gift.pk]['status'], 'READY_TO_PREPARE')
        self.assertEqual((rows[self.gift.pk]['principal_units'], rows[self.gift.pk]['gift_units']), (600, 400))
        self.assertEqual(rows[self.gift.pk]['refund_fen'], 600)
        self.assertEqual(rows[self.unknown.pk]['status'], 'REVIEW_REQUIRED')
        self.assertIsNone(rows[self.unknown.pk]['principal_units'])
        self.assertIsNone(rows[self.unknown.pk]['gift_units'])
        self.assertIn('UNKNOWN_RECHARGE_SPLIT', rows[self.unknown.pk]['blocking_reasons'])
        self.assertEqual(rows[self.compensation.pk]['compensation_units'], 900)
        self.assertIsNone(rows[self.compensation.pk]['refund_fen'])
        self.assertEqual(rows[self.mismatch.pk]['status'], 'REVIEW_REQUIRED')
        for field in ('principal_units', 'gift_units', 'compensation_units', 'refund_fen'):
            self.assertIsNone(rows[self.mismatch.pk][field])
        self.assertIn('WALLET_LOT_MISMATCH', rows[self.mismatch.pk]['blocking_reasons'])

    def test_prepare_validates_expected_amount_cycle_and_request_fingerprint(self):
        self.enter_settlement(self.first)
        wrong = self.prepare(self.first, expected_wallet_units=12499)
        self.assertEqual(wrong.status_code, 409)
        wrong_cycle = self.prepare(self.first, request_id='return-cycle-wrong', business_cycle=2)
        self.assertEqual(wrong_cycle.status_code, 409)
        with store_context(self.first):
            self.assertFalse(ClosureReturnCase.objects.exists())
            self.assertEqual(Wallet.objects.get(account=self.accounts[self.first.slug]).balance, 12500)
        created = self.prepare(self.first)
        self.assertEqual(created.status_code, 201, created.content)
        self.assertFalse(created.data['data']['replayed'])
        self.assertEqual(set(created.data['data']), ROW_FIELDS | {
            'replayed', 'wallet_balance', 'wallet_frozen_units',
        })
        replay = self.prepare(self.first)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['case_id'], created.data['data']['case_id'])
        conflict = self.prepare(self.first, expected_principal_units=12499)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        other = self.prepare(self.first, request_id='return-prepare-other')
        self.assertEqual(other.status_code, 409)
        with store_context(self.first):
            self.assertEqual(ClosureReturnCase.objects.count(), 1)
            self.assertEqual(ClosureReturnEvent.objects.count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_FREEZE').count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.count(), 1)

    def test_claiming_nonprincipal_as_cash_and_unknown_sources_cannot_prepare(self):
        self.enter_settlement(self.first)
        for account, amount in ((self.gift, 1000), (self.unknown, 1000), (self.compensation, 900), (self.mismatch, 500)):
            with self.subTest(account=account.pk):
                response = self.prepare(
                    self.first, account, request_id=f'review-prepare-{account.pk}',
                    expected_wallet_units=amount, expected_principal_units=amount,
                )
                self.assertEqual(response.status_code, 409, response.content)
                with store_context(self.first):
                    self.assertFalse(ClosureReturnCase.objects.filter(account=account).exists())
                    self.assertEqual(Wallet.objects.get(account=account).balance, amount)
        with store_context(self.first):
            self.assertFalse(Transaction.objects.filter(tx_type__startswith='CLOSURE_').exists())

    def test_mixed_wallet_freezes_releases_and_pays_only_verified_principal(self):
        with store_context(self.first):
            boss = self.boss(807107, 'return-mixed-principal', '本人混合余额')
            wallet = Wallet.objects.create(account=boss, balance=0)
            _record, lot = self.verified_recharge(self.first, boss, wallet, 8000, gift=1000)
            self.points(boss, 0)
        self.enter_settlement(self.first)
        expected = {'expected_wallet_units': 9000, 'expected_principal_units': 8000}
        prepared = self.prepare(self.first, boss, request_id='mixed-prepare-release', **expected)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        self.assertEqual((prepared.data['data']['wallet_units'], prepared.data['data']['frozen_units'],
                          prepared.data['data']['gift_units']), (1000, 8000, 1000))
        case_id = prepared.data['data']['case_id']
        released = self.release(self.first, case_id, request_id='mixed-release')
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual((released.data['data']['wallet_units'], released.data['data']['frozen_units'],
                          released.data['data']['gift_units']), (9000, 0, 1000))
        with store_context(self.first):
            lot.refresh_from_db()
            self.assertEqual((lot.remaining, lot.gift_remaining), (9000, 1000))

        prepared = self.prepare(self.first, boss, request_id='mixed-prepare-pay', **expected)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        paid = self.payment(self.first, case_id, amount_fen=8000, request_id='mixed-payment')
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual((paid.data['data']['wallet_units'], paid.data['data']['frozen_units'],
                          paid.data['data']['gift_units'], paid.data['data']['paid_fen'],
                          paid.data['data']['fee_fen']), (1000, 0, 1000, 8000, 0))
        replay = self.payment(self.first, case_id, amount_fen=8000, request_id='mixed-payment')
        self.assertEqual(replay.data['data'], {**paid.data['data'], 'replayed': True})
        history = self.finance_client.get(self.url(self.first, f'/{case_id}')).data['data']
        prepared_event = next(event for event in history['events'] if event['kind'] == 'PREPARED')
        self.assertEqual(prepared_event['detail']['source_parts'], [
            {'lot_id': lot.pk, 'remaining_before': 9000, 'gift_before': 1000, 'principal_frozen': 8000},
        ])
        with store_context(self.first):
            lot.refresh_from_db()
            self.assertEqual((lot.remaining, lot.gift_remaining), (1000, 1000))
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual(sum(part.principal_units for part in case.lots.all()), 8000)
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_PAYMENT').count(), 1)
        _, remaining = self.listed(self.first, boss.pk)
        self.assertEqual((remaining['principal_units'], remaining['gift_units']), (0, 1000))
        self.assertIn('NON_PRINCIPAL_BALANCE', remaining['blocking_reasons'])
        with store_context(self.first), transaction.atomic():
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=1010)
            Wallet.objects.filter(pk=wallet.pk).update(balance=1010)
            _, overstated = self.listed(self.first, boss.pk)
            self.assertIsNone(overstated['principal_units'])
            self.assertIn('CASH_LOT_AMOUNT_INVALID', overstated['blocking_reasons'])
            transaction.set_rollback(True)

    def test_full_payment_conserves_wallet_lots_and_immutable_transactions(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first).data['data']['case_id']
        with store_context(self.first):
            case = ClosureReturnCase.objects.get(pk=case_id)
            original = case.freeze_transaction
            original_facts = (original.status, original.amount, original.balance_before, original.balance_after, original.remark)
        partial = self.payment(self.first, case_id, request_id='return-partial', amount_fen=12499)
        self.assertEqual(partial.status_code, 409)
        paid = self.payment(self.first, case_id)
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual(paid.data['data']['channel_status'], 'NOT_REQUESTED')
        self.assertEqual((paid.data['data']['status'], paid.data['data']['paid_fen']), ('PAID', 12500))
        self.assertEqual((paid.data['data']['fee_fen'], paid.data['data']['fee_policy']),
                         (0, 'SA02_PRINCIPAL_ZERO_V1'))
        self.assertEqual((paid.data['data']['wallet_balance'], paid.data['data']['wallet_frozen_units']), (0, 0))
        replay = self.payment(self.first, case_id)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual((replay.data['data']['fee_fen'], replay.data['data']['fee_policy']),
                         (0, 'SA02_PRINCIPAL_ZERO_V1'))
        conflict = self.payment(self.first, case_id, proof_sha256=hashlib.sha256(b'different').hexdigest())
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.assertEqual(self.release(self.first, case_id).status_code, 409)
        with store_context(self.first):
            case = ClosureReturnCase.objects.select_related('freeze_transaction', 'payment_transaction').get(pk=case_id)
            self.assertEqual(case.status, 'PAID')
            self.assertEqual(case.paid_fen, case.principal_units)
            self.assertEqual((case.freeze_transaction.status, case.freeze_transaction.amount,
                              case.freeze_transaction.balance_before, case.freeze_transaction.balance_after,
                              case.freeze_transaction.remark), original_facts)
            self.assertEqual(case.payment_transaction.amount, 0)
            self.assertEqual(PointFundingLot.objects.get(pk=self.lots[self.first.slug].pk).remaining, 0)
            wallet = Wallet.objects.get(account=self.accounts[self.first.slug])
            self.assertEqual((wallet.balance, wallet.frozen_amount), (0, 0))
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type__startswith='CLOSURE_').count(), 2)
        detail = self.finance_client.get(self.url(self.first, f'/{case_id}'))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail['Cache-Control'], 'no-store')
        self.assertEqual(detail.data['data']['channel_status'], 'NOT_REQUESTED')
        self.assertEqual(len(detail.data['data']['events']), 2)
        self.assertEqual((detail.data['data']['fee_fen'], detail.data['data']['fee_policy']),
                         (0, 'SA02_PRINCIPAL_ZERO_V1'))
        payment_event = detail.data['data']['events'][-1]
        self.assertEqual(payment_event['kind'], 'PAYMENT_RECORDED')
        self.assertEqual((payment_event['detail']['fee_fen'], payment_event['detail']['fee_policy']),
                         (0, 'SA02_PRINCIPAL_ZERO_V1'))
        rendered = str(detail.data)
        self.assertNotIn('OFFLINE-RETURN-0001', rendered)
        self.assertNotIn('closure-return-proof', rendered)

    def test_release_restores_exact_freeze_and_can_prepare_a_new_case(self):
        self.enter_settlement(self.first)
        created = self.prepare(self.first, self.releasable)
        case_id = created.data['data']['case_id']
        with store_context(self.first):
            case = ClosureReturnCase.objects.get(pk=case_id)
            freeze_id = case.freeze_transaction_id
            self.assertEqual(PointFundingLot.objects.get(account=self.releasable).remaining, 0)
        released = self.release(self.first, case_id)
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual(released.data['data']['status'], 'RELEASED')
        self.assertEqual((released.data['data']['wallet_balance'], released.data['data']['wallet_frozen_units']), (2300, 0))
        replay = self.release(self.first, case_id)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(self.release(self.first, case_id, reason='同号异内容').data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.assertEqual(self.payment(self.first, case_id, amount_fen=2300).status_code, 409)
        with store_context(self.first):
            case = ClosureReturnCase.objects.select_related('release_transaction').get(pk=case_id)
            wallet = Wallet.objects.get(account=self.releasable)
            self.assertEqual((case.status, wallet.balance, wallet.frozen_amount), ('RELEASED', 2300, 0))
            self.assertEqual(case.release_transaction.amount, 2300)
            self.assertEqual(case.release_transaction.reversal_of_id, freeze_id)
            self.assertEqual(PointFundingLot.objects.get(account=self.releasable).remaining, 2300)
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type__startswith='CLOSURE_').count(), 2)
        again = self.prepare(self.first, self.releasable, request_id='return-prepare-after-release')
        self.assertEqual(again.status_code, 201, again.content)
        self.assertNotEqual(again.data['data']['case_id'], case_id)

    def test_changed_original_lot_identity_blocks_payment_and_release_without_moving_money(self):
        self.enter_settlement(self.first)
        for action in ('payment', 'release'):
            with self.subTest(action=action):
                account = self.accounts[self.first.slug] if action == 'payment' else self.releasable
                case_id = self.prepare(self.first, account, request_id=f'lot-guard-prepare-{action}').data['data']['case_id']
                with store_context(self.first):
                    lot = PointFundingLot.objects.get(account=account)
                    PointFundingLot.objects.filter(pk=lot.pk).update(source_key=f'changed-source-identity-{action}')
                if action == 'payment':
                    response = self.payment(self.first, case_id)
                else:
                    response = self.release(self.first, case_id)
                self.assertEqual(response.status_code, 409, response.content)
                with store_context(self.first):
                    wallet = Wallet.objects.get(account=account)
                    expected = 12500 if action == 'payment' else 2300
                    self.assertEqual((wallet.balance, wallet.frozen_amount), (0, expected))
                    self.assertEqual(ClosureReturnCase.objects.get(pk=case_id).status, 'FROZEN')
                    self.assertEqual(ClosureReturnEvent.objects.filter(case_id=case_id).count(), 1)

    def test_outbox_failure_rolls_back_every_store_write(self):
        self.enter_settlement(self.first)
        with patch('wallet.closure_returns.ClosureReturnOutbox.objects.create', side_effect=DatabaseError('outbox offline')):
            response = self.prepare(self.first)
        self.assertEqual(response.status_code, 503)
        with store_context(self.first):
            self.assertFalse(ClosureReturnCase.objects.exists())
            self.assertFalse(ClosureReturnEvent.objects.exists())
            self.assertFalse(Transaction.objects.filter(tx_type__startswith='CLOSURE_').exists())
            wallet = Wallet.objects.get(account=self.accounts[self.first.slug])
            self.assertEqual((wallet.balance, wallet.frozen_amount), (12500, 0))
        self.assertEqual(self.prepare(self.first).status_code, 201)

    def test_audit_failure_recovers_by_original_request_without_double_money(self):
        self.enter_settlement(self.first)
        with patch('wallet.closure_return_audit.PlatformAuditEvent.objects.create', side_effect=DatabaseError('audit offline')):
            uncertain = self.prepare(self.first)
        self.assertEqual(uncertain.status_code, 503, uncertain.content)
        with store_context(self.first):
            case = ClosureReturnCase.objects.get()
            event = ClosureReturnEvent.objects.get()
            self.assertEqual((case.status, event.kind, event.outbox.status), ('FROZEN', 'PREPARED', 'PENDING'))
            self.assertEqual(Wallet.objects.get(account=self.accounts[self.first.slug]).frozen_amount, 12500)
            case_id = case.pk
        recovered = self.prepare(self.first)
        self.assertEqual(recovered.status_code, 200, recovered.content)
        self.assertTrue(recovered.data['data']['replayed'])
        with store_context(self.first):
            self.assertEqual(ClosureReturnCase.objects.count(), 1)
            self.assertEqual(ClosureReturnEvent.objects.count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_FREEZE').count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.get().status, 'RECORDED')
        audits = PlatformAuditEvent.objects.filter(
            action='closure_return.prepared', target_store_slug=self.first.slug,
        )
        self.assertEqual(audits.count(), 1)
        with patch('wallet.closure_return_audit.PlatformAuditEvent.objects.create', side_effect=DatabaseError('audit offline')):
            payment_uncertain = self.payment(self.first, case_id)
        self.assertEqual(payment_uncertain.status_code, 503)
        with store_context(self.first):
            self.assertEqual(ClosureReturnCase.objects.get(pk=case_id).status, 'PAID')
            self.assertEqual(Wallet.objects.get(account=self.accounts[self.first.slug]).frozen_amount, 0)
        self.assertTrue(self.payment(self.first, case_id).data['data']['replayed'])
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='closure_return.payment_recorded', target_store_slug=self.first.slug,
        ).count(), 1)

    def test_release_audit_failure_also_recovers_without_second_release(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first, self.releasable).data['data']['case_id']
        with patch('wallet.closure_return_audit.PlatformAuditEvent.objects.create', side_effect=DatabaseError('audit offline')):
            response = self.release(self.first, case_id)
        self.assertEqual(response.status_code, 503)
        with store_context(self.first):
            self.assertEqual(Wallet.objects.get(account=self.releasable).balance, 2300)
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=case_id).count(), 2)
        self.assertTrue(self.release(self.first, case_id).data['data']['replayed'])
        with store_context(self.first):
            wallet = Wallet.objects.get(account=self.releasable)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (2300, 0))
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_RELEASE').count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='closure_return.released', target_store_slug=self.first.slug,
        ).count(), 1)

    def test_reads_do_not_write_and_events_are_append_only(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first).data['data']['case_id']
        with store_context(self.first):
            event = ClosureReturnEvent.objects.get(case_id=case_id)
            original = event.detail.copy()
        before_audits = PlatformAuditEvent.objects.count()
        self.assertEqual(self.finance_client.get(self.url(self.first)).status_code, 200)
        self.assertEqual(self.finance_client.get(self.url(self.first, f'/{case_id}')).status_code, 200)
        self.assertEqual(PlatformAuditEvent.objects.count(), before_audits)
        with store_context(self.first):
            self.assertEqual(ClosureReturnEvent.objects.count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.count(), 1)
            event.refresh_from_db()
            self.assertEqual(event.detail, original)
            event.detail = {'tampered': True}
            with self.assertRaises(DjangoValidationError):
                event.save()
            with self.assertRaises(DjangoValidationError):
                event.delete()
            with self.assertRaises(DjangoValidationError):
                ClosureReturnEvent.objects.filter(pk=event.pk).update(detail={'tampered': True})
            with self.assertRaises(DjangoValidationError):
                ClosureReturnEvent.objects.filter(pk=event.pk).delete()

    def test_strict_payload_and_sensitive_reference_validation(self):
        self.enter_settlement(self.first)
        extra = self.prepare(self.first, proof='not-in-contract')
        self.assertEqual(extra.status_code, 400)
        case_id = self.prepare(self.first).data['data']['case_id']
        bank_reference = self.payment(self.first, case_id, external_reference='6222 0202 0011 2233 456')
        self.assertEqual(bank_reference.status_code, 400)
        bad_hash = self.payment(self.first, case_id, proof_sha256='not-a-sha')
        self.assertEqual(bad_hash.status_code, 400)
        naive_time = self.payment(self.first, case_id, occurred_at='2026-11-25T10:00:00')
        self.assertEqual(naive_time.status_code, 400)
        with store_context(self.first):
            self.assertEqual(ClosureReturnCase.objects.get(pk=case_id).status, 'FROZEN')
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=case_id).count(), 1)


    def test_prepare_competition_commits_only_one_freeze(self):
        self.enter_settlement(self.first)
        barrier = Barrier(2)
        clients = [self.platform_client(self.super), self.platform_client(self.super)]

        def invoke(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return self.prepare(
                    self.first, client=clients[index], request_id=f'prepare-race-{index}',
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(invoke, index) for index in range(2)]
            statuses = [future.result(timeout=30) for future in futures]
        self.assertTrue(all(status in (201, 409, 503) for status in statuses), statuses)
        with store_context(self.first):
            committed = ClosureReturnCase.objects.filter(account=self.accounts[self.first.slug]).exists()
        if not committed:
            # SQLite may reject both simultaneous writers with database-locked.
            # Recovery with one original key must then commit exactly one freeze.
            recovered = self.prepare(self.first, request_id='prepare-race-0')
            self.assertEqual(recovered.status_code, 201, recovered.content)
        with store_context(self.first):
            account = self.accounts[self.first.slug]
            wallet = Wallet.objects.get(account=account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (0, 12500))
            self.assertEqual(ClosureReturnCase.objects.filter(account=account, status='FROZEN').count(), 1)
            self.assertEqual(ClosureReturnEvent.objects.filter(kind='PREPARED').count(), 1)
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_FREEZE').count(), 1)
            self.assertEqual(PointFundingLot.objects.get(pk=self.lots[self.first.slug].pk).remaining, 0)

    def test_payment_and_release_competition_has_exactly_one_terminal_fact(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first).data['data']['case_id']
        barrier = Barrier(2)
        clients = [self.platform_client(self.super), self.platform_client(self.super)]

        def invoke(kind):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                if kind == 'payment':
                    response = self.payment(
                        self.first, case_id, client=clients[0], request_id='terminal-race-payment',
                    )
                else:
                    response = self.release(
                        self.first, case_id, client=clients[1], request_id='terminal-race-release',
                    )
                return response.status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(invoke, kind) for kind in ('payment', 'release')]
            statuses = [future.result(timeout=30) for future in futures]
        self.assertTrue(all(status in (200, 409, 503) for status in statuses), statuses)
        with store_context(self.first):
            unresolved = ClosureReturnCase.objects.get(pk=case_id).status == 'FROZEN'
        if unresolved:
            recovered = self.payment(self.first, case_id, request_id='terminal-race-payment')
            self.assertEqual(recovered.status_code, 200, recovered.content)
        with store_context(self.first):
            case = ClosureReturnCase.objects.get(pk=case_id)
            account = self.accounts[self.first.slug]
            wallet = Wallet.objects.get(account=account)
            lot = PointFundingLot.objects.get(pk=self.lots[self.first.slug].pk)
            self.assertIn(case.status, ('PAID', 'RELEASED'))
            if case.status == 'PAID':
                self.assertEqual((wallet.balance, wallet.frozen_amount, lot.remaining), (0, 0, 0))
                self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_PAYMENT').count(), 1)
                self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_RELEASE').count(), 0)
                self.assertEqual(ClosureReturnEvent.objects.filter(case=case, kind='PAYMENT_RECORDED').count(), 1)
            else:
                self.assertEqual((wallet.balance, wallet.frozen_amount, lot.remaining), (12500, 0, 12500))
                self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_PAYMENT').count(), 0)
                self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_RELEASE').count(), 1)
                self.assertEqual(ClosureReturnEvent.objects.filter(case=case, kind='RELEASED').count(), 1)
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type__startswith='CLOSURE_').count(), 2)
            self.assertEqual(ClosureReturnEvent.objects.filter(case=case).count(), 2)


    def test_cycle_change_after_freeze_blocks_payment_and_release(self):
        self.enter_settlement(self.first)
        paid_case = self.prepare(self.first, request_id='cycle-payment-prepare').data['data']['case_id']
        released_case = self.prepare(
            self.first, self.releasable, request_id='cycle-release-prepare',
        ).data['data']['case_id']
        with store_context(self.first):
            for account in (self.accounts[self.first.slug], self.releasable):
                ClubAccount.objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)
        payment = self.payment(self.first, paid_case, request_id='cycle-payment-blocked')
        release = self.release(self.first, released_case, request_id='cycle-release-blocked')
        self.assertEqual((payment.status_code, release.status_code), (409, 409))
        with store_context(self.first):
            principal_wallet = Wallet.objects.get(account_id=self.accounts[self.first.slug].pk)
            released_wallet = Wallet.objects.get(account_id=self.releasable.pk)
            self.assertEqual((principal_wallet.balance, principal_wallet.frozen_amount), (0, 12500))
            self.assertEqual((released_wallet.balance, released_wallet.frozen_amount), (0, 2300))
            self.assertEqual(ClosureReturnCase.objects.get(pk=paid_case).status, 'FROZEN')
            self.assertEqual(ClosureReturnCase.objects.get(pk=released_case).status, 'FROZEN')
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=paid_case).count(), 1)
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=released_case).count(), 1)

    def test_audit_committed_but_receipt_update_failed_recovers_without_duplicate(self):
        self.enter_settlement(self.first)
        with patch('stores.platform_closure_returns.mark_recorded', side_effect=DatabaseError('receipt offline')):
            uncertain = self.prepare(self.first)
        self.assertEqual(uncertain.status_code, 503)
        with store_context(self.first):
            case = ClosureReturnCase.objects.get()
            self.assertEqual(ClosureReturnOutbox.objects.get().status, 'PENDING')
            case_id = case.pk
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='closure_return.prepared', target_store_slug=self.first.slug,
        ).count(), 1)
        recovered = self.prepare(self.first)
        self.assertEqual(recovered.status_code, 200, recovered.content)
        self.assertTrue(recovered.data['data']['replayed'])
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='closure_return.prepared', target_store_slug=self.first.slug,
        ).count(), 1)
        with store_context(self.first):
            self.assertEqual(ClosureReturnCase.objects.filter(pk=case_id).count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.get().status, 'RECORDED')
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_FREEZE').count(), 1)

    def test_paginated_rows_still_use_store_wide_counts_and_unknown_totals(self):
        self.enter_settlement(self.first)
        response = self.finance_client.get(self.url(self.first), {'page': 1, 'page_size': 1})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data['data']
        self.assertEqual(len(data['list']), 1)
        self.assertEqual(data['total'], 6)
        self.assertTrue(data['has_more'])
        self.assertEqual(sum(data['summary']['counts'].values()), 6)
        self.assertFalse(data['summary']['complete'])
        self.assertIsNone(data['summary']['totals'])


    def test_isolated_second_store_recovers_audit_without_control_transaction(self):
        from django.db import connections

        self.enter_settlement(self.second)
        from wallet import closure_returns as return_service

        original = return_service._revalidate_control
        observations = []

        def observe(actor, store):
            observations.append(connections['default'].in_atomic_block)
            self.assertFalse(connections['default'].in_atomic_block)
            return original(actor, store)

        with patch('wallet.closure_returns._revalidate_control', side_effect=observe):
            with patch('wallet.closure_return_audit.PlatformAuditEvent.objects.create',
                       side_effect=DatabaseError('cross-db audit offline')):
                uncertain = self.prepare(self.second, request_id='isolated-audit-recovery')
            self.assertEqual(uncertain.status_code, 503)
            recovered = self.prepare(self.second, request_id='isolated-audit-recovery')
        self.assertEqual(recovered.status_code, 200, recovered.content)
        self.assertTrue(recovered.data['data']['replayed'])
        self.assertEqual(observations, [False, False, False])
        with store_context(self.second):
            account = self.accounts[self.second.slug]
            wallet = Wallet.objects.get(account=account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (0, 7700))
            self.assertEqual(ClosureReturnCase.objects.count(), 1)
            self.assertEqual(ClosureReturnEvent.objects.count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_FREEZE').count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.get().status, 'RECORDED')
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='closure_return.prepared', target_store_slug=self.second.slug,
        ).count(), 1)


    def _freeze_refund_and_existing_gift(self, request_id):
        """12500 frozen; a later 400 refund and 300 gift use only new funds."""
        from engagement.funding_wallet import allocate_locked_order_funding, refund_locked_order_funding
        from orders.tests.factories import make_order, make_service, make_user
        from stores.db import transaction

        account = self.accounts[self.first.slug]
        with store_context(self.first):
            user = make_user()
            original_order = make_order(
                user, make_service(price=400), customer_account=account,
            )
            wallet = Wallet.objects.get(account=account)
            with transaction.atomic():
                allocate_locked_order_funding(original_order, wallet)
                wallet.balance -= 400
                wallet.save(update_fields=['balance'])
            self.verified_recharge(self.first, account, wallet, 400)
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 12500)
        self.enter_settlement(self.first)
        created = self.prepare(self.first, request_id=request_id)
        self.assertEqual(created.status_code, 201, created.content)
        case_id = created.data['data']['case_id']
        with store_context(self.first):
            # The original available lots moved into independent frozen shares.
            self.assertEqual(sum(PointFundingLot.objects.filter(
                account=account).values_list('remaining', flat=True)), 0)
            self.assertEqual(sum(row.principal_units for row in ClosureReturnCase.objects.get(
                pk=case_id).lots.all()), 12500)
            wallet = Wallet.objects.get(account=account)
            with transaction.atomic():
                refund_locked_order_funding(original_order, wallet, 400)
                wallet.balance += 400
                wallet.save(update_fields=['balance'])
            wallet.refresh_from_db()
            gift_order = make_order(
                user, make_service(price=300), customer_account=account, is_gift_snapshot=True,
            )
            with transaction.atomic():
                allocate_locked_order_funding(gift_order, wallet)
                wallet.balance -= 300
                wallet.save(update_fields=['balance'])
            wallet.refresh_from_db()
            current_lots = sum(PointFundingLot.objects.filter(
                account=account).values_list('remaining', flat=True))
            case = ClosureReturnCase.objects.get(pk=case_id)
            self.assertEqual((wallet.balance, wallet.frozen_amount, current_lots), (100, 12500, 100))
            self.assertEqual(wallet.balance + wallet.frozen_amount,
                             current_lots + case.principal_units)
            self.assertEqual(sum(row.refunded_amount for row in original_order.funding_allocations.all()), 400)
            self.assertEqual(sum(row.amount for row in gift_order.funding_allocations.all()), 300)
        return case_id

    def test_frozen_shares_survive_original_refund_and_existing_gift_before_payment(self):
        case_id = self._freeze_refund_and_existing_gift('independent-share-payment')
        _response, row = self.listed(self.first, self.accounts[self.first.slug].pk)
        self.assertEqual(row['status'], 'FROZEN')
        self.assertEqual((row['wallet_units'], row['principal_units'], row['frozen_units']), (100, 12600, 12500))
        self.assertIn('NEW_AVAILABLE_BALANCE', row['blocking_reasons'])
        detail = self.finance_client.get(self.url(self.first, f'/{case_id}'))
        self.assertEqual(detail.data['data']['status'], 'FROZEN')
        self.assertEqual(detail.data['data']['wallet_units'], 100)
        paid = self.payment(self.first, case_id)
        self.assertEqual(paid.status_code, 200, paid.content)
        with store_context(self.first):
            account = self.accounts[self.first.slug]
            wallet = Wallet.objects.get(account=account)
            case = ClosureReturnCase.objects.get(pk=case_id)
            current_lots = sum(PointFundingLot.objects.filter(
                account=account).values_list('remaining', flat=True))
            self.assertEqual(case.status, 'PAID')
            self.assertEqual((wallet.balance, wallet.frozen_amount, current_lots), (100, 0, 100))
            self.assertEqual(sum(row.principal_units for row in case.lots.all()), 12500)
            self.assertEqual(Transaction.objects.filter(
                wallet=wallet, tx_type__startswith='CLOSURE_').count(), 2)

    def test_frozen_shares_survive_original_refund_and_existing_gift_before_release(self):
        case_id = self._freeze_refund_and_existing_gift('independent-share-release')
        released = self.release(self.first, case_id)
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual(released.data['data']['status'], 'RELEASED')
        with store_context(self.first):
            account = self.accounts[self.first.slug]
            wallet = Wallet.objects.get(account=account)
            case = ClosureReturnCase.objects.get(pk=case_id)
            current_lots = sum(PointFundingLot.objects.filter(
                account=account).values_list('remaining', flat=True))
            self.assertEqual(case.status, 'RELEASED')
            self.assertEqual((wallet.balance, wallet.frozen_amount, current_lots), (12600, 0, 12600))
            self.assertEqual(sum(row.principal_units for row in case.lots.all()), 12500)
            self.assertEqual(case.release_transaction.reversal_of_id, case.freeze_transaction_id)

    def test_original_receipts_replay_before_cycle_guard_after_real_retirement(self):
        from engagement.retirement import preview_retirement, retire

        self.enter_settlement(self.first)
        account = self.accounts[self.first.slug]
        prepare_body = {
            'account_id': account.pk, 'business_cycle': 1,
            'expected_wallet_units': 12500, 'expected_principal_units': 12500,
            'client_request_id': 'cycle-one-original-prepare',
        }
        prepared = self.client.post(self.url(self.first, '/prepare'), prepare_body, format='json')
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        payment_body = {
            'amount_fen': 12500, 'external_reference': 'OFFLINE-RETURN-0001',
            'proof_sha256': hashlib.sha256(b'closure-return-proof').hexdigest(),
            'occurred_at': '2026-11-25T02:00:00+00:00',
            'client_request_id': 'cycle-one-original-payment',
        }
        paid = self.client.post(
            self.url(self.first, f'/{case_id}/record-payment'), payment_body, format='json',
        )
        self.assertEqual(paid.status_code, 200, paid.content)
        with store_context(self.first):
            account.refresh_from_db()
            preview = preview_retirement(account, self.retirement_operator)
            retired = retire(
                account, self.retirement_operator, '核对周期一历史回执', preview['confirmation_token'],
            )
            self.assertEqual(retired.business_cycle, 2)
            self.assertEqual(Wallet.objects.get(account=account).balance, 0)
        prepare_replay = self.client.post(self.url(self.first, '/prepare'), prepare_body, format='json')
        payment_replay = self.client.post(
            self.url(self.first, f'/{case_id}/record-payment'), payment_body, format='json',
        )
        self.assertEqual(prepare_replay.status_code, 200, prepare_replay.content)
        self.assertEqual(payment_replay.status_code, 200, payment_replay.content)
        self.assertTrue(prepare_replay.data['data']['replayed'])
        self.assertTrue(payment_replay.data['data']['replayed'])
        self.assertEqual(prepare_replay.data['data']['business_cycle'], 1)
        self.assertEqual(payment_replay.data['data']['business_cycle'], 1)
        with store_context(self.first):
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=case_id).count(), 2)
            self.assertEqual(Transaction.objects.filter(
                wallet__account=account, tx_type__startswith='CLOSURE_').count(), 2)
        detail = self.finance_client.get(self.url(self.first, f'/{case_id}'))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.data['data']['business_cycle'], 1)
        self.assertEqual(detail.data['data']['status'], 'PAID')
        self.assertEqual((detail.data['data']['wallet_units'], detail.data['data']['principal_units'],
                          detail.data['data']['paid_fen']), (0, 12500, 12500))

    def test_frozen_source_identity_damage_is_visible_in_list_detail_and_summary(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first).data['data']['case_id']
        with store_context(self.first):
            PointFundingLot.objects.filter(pk=self.lots[self.first.slug].pk).update(source_key='damaged-source')
        response, row = self.listed(self.first, self.accounts[self.first.slug].pk)
        self.assertEqual(row['status'], 'REVIEW_REQUIRED')
        self.assertIn('FROZEN_SOURCE_MISMATCH', row['blocking_reasons'])
        self.assertFalse(response.data['data']['summary']['complete'])
        self.assertIsNone(response.data['data']['summary']['totals'])
        detail = self.finance_client.get(self.url(self.first, f'/{case_id}'))
        self.assertEqual(detail.data['data']['status'], 'REVIEW_REQUIRED')
        self.assertIn('FROZEN_SOURCE_MISMATCH', detail.data['data']['blocking_reasons'])

    def test_new_refund_after_paid_is_visible_and_can_be_prepared_separately(self):
        old_case_id = self._freeze_refund_and_existing_gift('paid-terminal-new-funds')
        paid = self.payment(self.first, old_case_id)
        self.assertEqual(paid.status_code, 200, paid.content)
        response, row = self.listed(self.first, self.accounts[self.first.slug].pk)
        self.assertEqual(row['status'], 'READY_TO_PREPARE')
        self.assertEqual((row['wallet_units'], row['principal_units'], row['refund_fen']), (100, 100, 100))
        self.assertEqual(row['paid_fen'], 0)
        detail = self.finance_client.get(self.url(self.first, f'/{old_case_id}'))
        self.assertEqual(detail.data['data']['status'], 'PAID')
        self.assertEqual(detail.data['data']['wallet_units'], paid.data['data']['wallet_balance'])
        self.assertEqual((detail.data['data']['principal_units'], detail.data['data']['refund_fen'],
                          detail.data['data']['paid_fen']), (12500, 12500, 12500))
        created = self.prepare(
            self.first, request_id='paid-terminal-new-case',
            expected_wallet_units=100, expected_principal_units=100,
        )
        self.assertEqual(created.status_code, 201, created.content)
        self.assertNotEqual(created.data['data']['case_id'], old_case_id)
        old_detail = self.finance_client.get(self.url(self.first, f'/{old_case_id}'))
        self.assertEqual(old_detail.data['data']['status'], 'PAID')
        with store_context(self.first):
            self.assertEqual(ClosureReturnEvent.objects.filter(case_id=old_case_id).count(), 2)

    def test_prepare_payment_release_use_wallet_then_account_lock_order(self):
        from django.db.models import QuerySet

        original = QuerySet.select_for_update
        operations = []

        def observe(queryset, *args, **kwargs):
            if queryset.model in (Wallet, ClubAccount):
                operations.append('WALLET' if queryset.model is Wallet else 'ACCOUNT')
            return original(queryset, *args, **kwargs)

        self.enter_settlement(self.first)
        with patch.object(QuerySet, 'select_for_update', new=observe):
            prepared = self.prepare(self.first)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        self.assertEqual(operations[:2], ['WALLET', 'ACCOUNT'], operations)
        case_id = prepared.data['data']['case_id']
        operations.clear()
        with patch.object(QuerySet, 'select_for_update', new=observe):
            paid = self.payment(self.first, case_id)
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual(operations[:2], ['WALLET', 'ACCOUNT'], operations)
        released_case = self.prepare(
            self.first, self.releasable, request_id='lock-order-release-prepare',
        ).data['data']['case_id']
        operations.clear()
        with patch.object(QuerySet, 'select_for_update', new=observe):
            released = self.release(self.first, released_case)
        self.assertEqual(released.status_code, 200, released.content)
        self.assertEqual(operations[:2], ['WALLET', 'ACCOUNT'], operations)


    def test_migration_review_required_blocks_payment_and_release_without_money_changes(self):
        self.enter_settlement(self.first)
        case_id = self.prepare(self.first).data['data']['case_id']
        with store_context(self.first):
            ClosureReturnCase.objects.filter(pk=case_id).update(
                migration_review_required=True, migration_review_reason='FROZEN_LOT_CHANGED',
            )
        response, row = self.listed(self.first, self.accounts[self.first.slug].pk)
        self.assertEqual(row['status'], 'REVIEW_REQUIRED')
        self.assertIn('MIGRATION_REVIEW_REQUIRED', row['blocking_reasons'])
        self.assertFalse(response.data['data']['summary']['complete'])
        detail = self.finance_client.get(self.url(self.first, f'/{case_id}'))
        self.assertEqual(detail.data['data']['status'], 'REVIEW_REQUIRED')
        self.assertIn('MIGRATION_REVIEW_REQUIRED', detail.data['data']['blocking_reasons'])
        paid = self.payment(self.first, case_id)
        released = self.release(self.first, case_id)
        self.assertEqual((paid.status_code, released.status_code), (409, 409))
        self.assertEqual((paid.data['errorCode'], released.data['errorCode']),
                         ('MIGRATION_REVIEW_REQUIRED', 'MIGRATION_REVIEW_REQUIRED'))
        with store_context(self.first):
            case = ClosureReturnCase.objects.get(pk=case_id)
            wallet = Wallet.objects.get(account=self.accounts[self.first.slug])
            self.assertEqual((case.status, case.migration_review_required), ('FROZEN', True))
            self.assertEqual((wallet.balance, wallet.frozen_amount), (0, 12500))
            self.assertEqual(PointFundingLot.objects.get(pk=self.lots[self.first.slug].pk).remaining, 0)
            self.assertEqual(ClosureReturnEvent.objects.filter(case=case).count(), 1)
            self.assertEqual(ClosureReturnOutbox.objects.filter(event__case=case).count(), 1)
            self.assertEqual(Transaction.objects.filter(
                wallet=wallet, tx_type__startswith='CLOSURE_').count(), 1)

    def test_confirmed_return_updates_only_its_store_and_never_opens_final_stop(self):
        for store in (self.first, self.second):
            self.enter_settlement(store)

        def preflight(store):
            response = self.client.get(
                f'/api/admin/platform/store-management/{store.pk}/closure/settlement-readiness',
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.data['data']

        neighbor_before = preflight(self.first)['snapshot_sha256']
        prepared = self.prepare(self.second)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        frozen = preflight(self.second)
        self.assertIn('FROZEN', {row['code'] for row in frozen['funds']['blockers']})
        self.assertEqual(frozen['funds']['totals']['frozen_units'], 7700)

        paid = self.payment(self.second, case_id, amount_fen=7700)
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual(paid.data['data']['channel_status'], 'NOT_REQUESTED')
        verified = preflight(self.second)
        self.assertEqual((verified['funds']['completed_count'], verified['funds']['totals']['frozen_units']), (1, 0))
        self.assertEqual(verified['funds']['totals']['paid_fen'], 7700)
        self.assertNotIn('FROZEN', {row['code'] for row in verified['funds']['blockers']})
        self.assertNotEqual(verified['snapshot_sha256'], frozen['snapshot_sha256'])
        self.assertFalse(verified['can_finalize'])
        self.assertEqual(preflight(self.first)['snapshot_sha256'], neighbor_before)
        self.second.refresh_from_db()
        self.assertEqual(self.second.status, Store.Status.ACTIVE)

    def test_preflight_retains_mixed_gift_after_principal_return_and_checks_original_terms(self):
        fixtures = {}
        case_ids = {}
        for store, gift in ((self.first, 400), (self.second, 1000)):
            with store_context(store):
                RechargePackage.objects.bulk_create([
                    RechargePackage(amount=3500, gift_amount=gift // 2, active=True),
                    RechargePackage(amount=800, gift_amount=0, active=True),
                    RechargePackage(amount=500, gift_amount=200, active=True),
                ])
                boss = self.boss(807110, 'return-mixed-terms', '混合充值核对')
                wallet = Wallet.objects.create(account=boss, balance=0)
                quote = recharge_quote(8000)
                self.assertEqual((quote['gift_amount'], quote['remaining']), (gift, 200))
                record, lot = self.verified_recharge(store, boss, wallet, 8000, gift=gift, bonus_snapshot=quote)
                self.points(boss, 0)
                fixtures[store.slug] = (boss, record, lot, wallet)
                if store == self.second:
                    other = self.boss(807111, 'other-mixed-terms', '另一老板')
                    other_wallet = Wallet.objects.create(account=other, balance=0)
                    other_quote = recharge_quote(600)
                    self.assertEqual((other_quote['gift_amount'], other_quote['remaining']), (200, 100))
                    self.verified_recharge(store, other, other_wallet, 600, gift=200, bonus_snapshot=other_quote)
                    self.points(other, 0)
                RechargePackage.objects.update(active=False)
            self.enter_settlement(store)
            prepared = self.prepare(store, boss, expected_wallet_units=8000 + gift, expected_principal_units=8000)
            self.assertEqual(prepared.status_code, 201, prepared.content)
            case_ids[store.slug] = prepared.data['data']['case_id']
            paid = self.payment(store, case_ids[store.slug], amount_fen=8000)
            self.assertEqual(paid.status_code, 200, paid.content)

        def preflight(store):
            response = self.finance_client.get(
                f'/api/admin/platform/store-management/{store.pk}/closure/settlement-readiness',
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertFalse(response.data['data']['can_finalize'])
            return response.data['data']['funds']

        boss, record, lot, wallet = fixtures[self.second.slug]
        detail_url = self.url(self.second, f'/{case_ids[self.second.slug]}')
        detail_response = self.finance_client.get(detail_url)
        self.assertEqual(detail_response.status_code, 200, detail_response.content)
        receipt = detail_response.data['data']
        self.assertEqual((receipt['account_id'], receipt['business_cycle'], receipt['paid_fen']),
                         (boss.pk, boss.business_cycle, 8000))
        _, left = self.listed(self.first, boss.pk)
        _, right = self.listed(self.second, boss.pk)
        self.assertEqual((left['principal_units'], left['gift_units']), (0, 400))
        self.assertEqual((right['principal_units'], right['gift_units']), (0, 1000))
        neighbor = preflight(self.first)
        with (CaptureQueriesContext(connections['default']) as control_queries,
              CaptureQueriesContext(connections[wallet._state.db]) as store_queries):
            proven = preflight(self.second)
        for queries in (control_queries, store_queries):
            self.assertTrue(all(query['sql'].lstrip().upper().startswith(('SELECT', 'BEGIN', 'COMMIT'))
                                for query in queries), queries.captured_queries)
        self.assertEqual((proven['status'], proven['totals']['gift_units'], proven['totals']['paid_fen']),
                         ('BLOCKED', 1200, 8000))

        snapshot = record.bonus_snapshot
        first_tier, second_tier = snapshot['matches']
        for label, changes, code in (
            ('missing_version', {'bonus_snapshot': {**snapshot, 'version': None}}, 'CASH_TERMS_MISMATCH'),
            ('empty_matches', {'bonus_snapshot': {**snapshot, 'matches': [], 'remaining': snapshot['amount']}},
             'CASH_TERMS_MISMATCH'),
            ('bad_subtotal', {'bonus_snapshot': {**snapshot, 'matches': [
                {**first_tier, 'gift_total': 999}, second_tier,
            ]}}, 'CASH_TERMS_MISMATCH'),
            ('bad_count', {'bonus_snapshot': {**snapshot, 'matches': [
                {**first_tier, 'count': 1, 'gift_total': 500}, second_tier,
            ]}}, 'CASH_TERMS_MISMATCH'),
            ('bad_total', {'bonus_snapshot': {**snapshot, 'matches': [
                {**first_tier, 'gift_amount': 499, 'gift_total': 998}, second_tier,
            ]}}, 'CASH_TERMS_MISMATCH'),
            ('bad_remainder', {'bonus_snapshot': {**snapshot, 'remaining': 201}}, 'CASH_TERMS_MISMATCH'),
            ('other_owner', {'account_id': other.pk}, 'CASH_SOURCE_UNVERIFIED'),
            ('other_cycle', {'account_business_cycle': boss.business_cycle + 1}, 'CASH_CYCLE_MISMATCH'),
        ):
            with self.subTest(label=label), store_context(self.second), transaction.atomic():
                RechargeRecord.objects.filter(pk=record.pk).update(**changes)
                unknown = preflight(self.second)
                self.assertEqual((unknown['status'], unknown['totals']), ('UNKNOWN', None))
                self.assertIn({'code': code, 'resource': 'boss_account', 'reference': f'account:{boss.pk}'},
                              unknown['blockers'])
                self.assertEqual(preflight(self.first), neighbor)
                readback = self.finance_client.get(detail_url)
                self.assertEqual(readback.status_code, 200, readback.content)
                self.assertEqual(readback.data['data'], receipt)
                wallet.refresh_from_db()
                lot.refresh_from_db()
                self.assertEqual((wallet.balance, wallet.frozen_amount), (1000, 0))
                self.assertEqual((lot.remaining, lot.gift_remaining), (1000, 1000))
                self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='CLOSURE_PAYMENT').count(), 1)
                transaction.set_rollback(True)
        self.assertEqual(preflight(self.second), proven)

    def test_preflight_binds_paid_receipts_to_the_original_owner_posting_and_request(self):
        def preflight(store):
            response = self.client.get(
                f'/api/admin/platform/store-management/{store.pk}/closure/settlement-readiness',
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.data['data']

        # Both tenants use the same local owner and request numbers for different payments.
        for store, amount in ((self.first, 12500), (self.second, 7700)):
            self.enter_settlement(store)
            prepared = self.prepare(store)
            self.assertEqual(prepared.status_code, 201, prepared.content)
            paid = self.payment(store, prepared.data['data']['case_id'], amount_fen=amount)
            self.assertEqual(paid.status_code, 200, paid.content)
            self.assertEqual((paid.data['data']['paid_fen'], paid.data['data']['fee_fen']), (amount, 0))

        neighbor = preflight(self.first)['snapshot_sha256']
        store = self.second
        original = preflight(store)
        self.assertEqual((original['funds']['status'], original['funds']['totals']['paid_fen']), ('CLEAR', 7700))
        self.assertEqual({row['code']: row['count'] for row in original['obligations']['metrics']
                          if row['code'] in ('PAYROLL', 'OTHER_RIGHTS')}, {'PAYROLL': None, 'OTHER_RIGHTS': None})
        self.assertFalse(original['can_finalize'])
        with store_context(store):
            event = ClosureReturnEvent.objects.get(kind='PAYMENT_RECORDED')
            case = event.case
            audit = PlatformAuditEvent.objects.get(pk=event.outbox.audit_id)
            original_request = event.client_request_id
            original_posting = case.payment_transaction_id
            self.assertEqual((audit.target_store_slug, audit.detail['request_id']), (store.slug, original_request))
            self.assertEqual((case.account_id, case.business_cycle, case.paid_fen),
                             (self.accounts[store.slug].pk, self.accounts[store.slug].business_cycle, 7700))

        for damage in (
            {'account_id': self.gift.pk},
            {'wallet_balance': 71, 'wallet_units': 71},
            {'wallet_frozen_units': 19, 'frozen_units': 19},
            {'wallet_units': False},
            {'business_cycle': True},
        ):
            with self.subTest(damage=damage):
                with store_context(store):
                    ClosureReturnEvent._base_manager.filter(pk=event.pk).update(response={**event.response, **damage})
                read = preflight(store)
                self.assertEqual(read['funds']['status'], 'UNKNOWN')
                self.assertIsNone(read['funds']['totals'])
                self.assertEqual(read['funds']['completed_count'], 0)
                self.assertIn('PAYMENT_EVENT_INVALID', {row['code'] for row in read['funds']['blockers']})
                self.assertFalse(read['can_finalize'])

        with store_context(store):
            ClosureReturnEvent._base_manager.filter(pk=event.pk).update(response=event.response)
        self.assertEqual(preflight(store)['snapshot_sha256'], original['snapshot_sha256'])

        with store_context(store):
            freeze = case.events.get(kind='PREPARED')
            ClosureReturnEvent._base_manager.filter(pk=freeze.pk).update(
                response={**freeze.response, 'account_id': self.gift.pk},
            )
        damaged_freeze = preflight(store)['funds']
        self.assertEqual(damaged_freeze['status'], 'UNKNOWN')
        self.assertIsNone(damaged_freeze['totals'])
        self.assertIn('PREPARE_EVENT_INVALID', {row['code'] for row in damaged_freeze['blockers']})
        with store_context(store):
            ClosureReturnEvent._base_manager.filter(pk=freeze.pk).update(response=freeze.response)

        # A change in *both* copies of the request number must still invalidate the old snapshot.
        changed_request = 'changed-original-payment'
        with store_context(store):
            ClosureReturnEvent._base_manager.filter(pk=event.pk).update(client_request_id=changed_request)
        PlatformAuditEvent.objects.filter(pk=audit.pk).update(detail={**audit.detail, 'request_id': changed_request})
        self.assertNotEqual(preflight(store)['snapshot_sha256'], original['snapshot_sha256'])
        with store_context(store):
            ClosureReturnEvent._base_manager.filter(pk=event.pk).update(client_request_id=original_request)
        PlatformAuditEvent.objects.filter(pk=audit.pk).update(detail=audit.detail)

        replay = self.payment(store, str(case.pk), request_id=original_request, amount_fen=7700)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        with store_context(store):
            case.refresh_from_db()
            self.assertEqual((case.status, case.payment_transaction_id, case.paid_fen), ('PAID', original_posting, 7700))
            self.assertEqual((case.wallet.balance, case.wallet.frozen_amount, case.events.count()), (0, 0, 2))
            self.assertEqual(Transaction.objects.filter(wallet_id=case.wallet_id, tx_type='CLOSURE_PAYMENT').count(), 1)
        self.assertEqual(preflight(store)['snapshot_sha256'], original['snapshot_sha256'])
        self.assertEqual(preflight(self.first)['snapshot_sha256'], neighbor)
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.ACTIVE)

    def test_paid_return_without_original_fee_remains_readable_and_blocks_preflight(self):
        store = self.second
        self.enter_settlement(store)
        prepared = self.prepare(store)
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        paid = self.payment(store, case_id, amount_fen=7700)
        self.assertEqual(paid.status_code, 200, paid.content)
        # The original writer predated source_parts and explicit fee fields.
        with store_context(store):
            case = ClosureReturnCase.objects.get(pk=case_id)
            for event in case.events.all():
                detail, body = dict(event.detail), dict(event.response)
                if event.kind == 'PREPARED':
                    detail.pop('source_parts')
                else:
                    for field in ('fee_fen', 'fee_policy'):
                        detail.pop(field)
                        body.pop(field)
                ClosureReturnEvent._base_manager.filter(pk=event.pk).update(detail=detail, response=body)
                audit = PlatformAuditEvent.objects.get(pk=event.outbox.audit_id)
                PlatformAuditEvent.objects.filter(pk=audit.pk).update(detail={**audit.detail, 'event_detail': detail})

        history = self.finance_client.get(self.url(store, f'/{case_id}'))
        self.assertEqual(history.status_code, 200, history.content)
        receipt = history.data['data']
        self.assertEqual((receipt['status'], receipt['paid_fen'], receipt['fee_fen']), ('PAID', 7700, None))
        preflight = self.client.get(f'/api/admin/platform/store-management/{store.pk}/closure/settlement-readiness')
        self.assertEqual(preflight.status_code, 200, preflight.content)
        data = preflight.data['data']
        self.assertEqual(data['funds']['status'], 'UNKNOWN')
        self.assertIsNone(data['funds']['totals'])
        self.assertIn('PAYMENT_EVENT_INVALID', {row['code'] for row in data['funds']['blockers']})
        self.assertFalse(data['can_finalize'])
        with store_context(store):
            self.assertEqual(case.events.get(kind='PAYMENT_RECORDED').client_request_id, 'return-payment-1')
            self.assertEqual(Transaction.objects.filter(wallet_id=case.wallet_id, tx_type='CLOSURE_PAYMENT').count(), 1)

    def test_signed_wechat_recharge_can_freeze_principal_and_record_zero_fee(self):
        for store, amount_fen, gift_fen in ((self.second, 123, 8), (self.first, 8000, 1000)):
            with self.subTest(store=store.slug):
                account, record = self.wechat_recharge(store, amount_fen=amount_fen, gift=gift_fen)
                self.assertFalse(record.proof_image)
                self.assertEqual(record.paid_fen, amount_fen)
                self.enter_settlement(store)

                principal, gift = amount_fen * 10, gift_fen * 10
                _, row = self.listed(store, account.pk)
                self.assertEqual((row['status'], row['principal_units'], row['gift_units'], row['refund_fen']),
                                 ('READY_TO_PREPARE', principal, gift, amount_fen), row)
                prepared = self.prepare(
                    store, account, coin_units_per_coin=100, expected_wallet_units=principal + gift,
                    expected_principal_units=principal,
                )
                self.assertEqual(prepared.status_code, 201, prepared.content)
                self.assertEqual((prepared.data['data']['wallet_balance'], prepared.data['data']['wallet_frozen_units']),
                                 (gift, principal))
                case_id = prepared.data['data']['case_id']
                paid = self.payment(store, case_id, amount_fen=amount_fen)
                self.assertEqual(paid.status_code, 200, paid.content)
                self.assertEqual(
                    tuple(paid.data['data'][key] for key in ('paid_fen', 'fee_fen', 'fee_policy', 'channel_status')),
                    (amount_fen, 0, 'SA02_PRINCIPAL_ZERO_V1', 'NOT_REQUESTED'),
                )
                replayed = self.payment(store, case_id, amount_fen=amount_fen)
                self.assertEqual(replayed.status_code, 200, replayed.content)
                self.assertEqual(replayed.data['data'], {**paid.data['data'], 'replayed': True})
                with store_context(store):
                    wallet = Wallet.objects.get(account=account)
                    lot = PointFundingLot.objects.get(source_key=f'recharge:{record.pk}')
                    self.assertEqual((wallet.balance, wallet.frozen_amount, lot.remaining, lot.gift_remaining),
                                     (gift, 0, gift, gift))
                    self.assertEqual(MemberProfile.objects.get(account=account).points_balance, 321)
                    self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type__startswith='CLOSURE_').count(), 2)

    def assert_wechat_return_pending(self, store, account, *, balance, principal, reason, units=100):
        response, row = self.listed(store, account.pk)
        self.assertEqual((row['status'], row['principal_units'], row['refund_fen']), ('REVIEW_REQUIRED', None, None), row)
        self.assertIn(reason, row['blocking_reasons'])
        self.assertFalse(response.data['data']['summary']['complete'])
        self.assertIsNone(response.data['data']['summary']['totals'])
        prepared = self.prepare(
            store, account, coin_units_per_coin=units, expected_wallet_units=balance, expected_principal_units=principal,
        )
        self.assertEqual((prepared.status_code, prepared.data['errorCode']), (409, 'CLOSURE_RETURN_REVIEW_REQUIRED'))
        with store_context(store):
            wallet = Wallet.objects.get(account=account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (balance, 0))
            self.assertFalse(ClosureReturnCase.objects.filter(account=account).exists())
            self.assertFalse(Transaction.objects.filter(wallet=wallet, tx_type__startswith='CLOSURE_').exists())

    def test_signed_wechat_recharge_requires_same_store_and_exact_credit(self):
        from wallet.closure_returns import closure_return_row
        from wallet.wechat_recharge_models import WeChatRechargeReceipt

        other_account, other_record = self.wechat_recharge(self.first)
        account, record = self.wechat_recharge(self.second)
        self.assertEqual((account.pk, record.trade_no), (other_account.pk, other_record.trade_no))
        with store_context(self.first):
            foreign_signature = other_record.wechat_receipt.evidence_signature
        self.enter_settlement(self.second)
        with store_context(self.second):
            misrouted = closure_return_row(other_account)
            self.assertIsNone(misrouted['principal_units'])
            self.assertIn('CASH_SOURCE_UNVERIFIED', misrouted['blocking_reasons'])
            original_receipt = record.wechat_receipt
            receipts = WeChatRechargeReceipt.objects.filter(pk=original_receipt.pk)
            receipts.update(evidence_signature=foreign_signature)
        self.assert_wechat_return_pending(
            self.second, account, balance=1310, principal=1230, reason='CASH_RECEIPT_MISMATCH',
        )

        # A balanced local posting for 124 fen still cannot prove the signed 123 fen.
        with store_context(self.second):
            receipts.update(evidence_signature=original_receipt.evidence_signature)
            RechargeRecord.objects.filter(pk=record.pk).update(
                amount=1240, bonus_snapshot={**record.bonus_snapshot, 'amount': 1240},
            )
            Transaction.objects.filter(pk=record.recharge_tx_id).update(amount=1240, balance_after=1240)
            Transaction.objects.filter(pk=record.gift_tx_id).update(balance_before=1240, balance_after=1320)
            PointFundingLot.objects.filter(source_key=f'recharge:{record.pk}').update(remaining=1320)
            Wallet.objects.filter(account=account).update(balance=1320, total_recharge=1240)
            self.assertEqual(RechargeRecord.objects.get(pk=record.pk).paid_fen, 124)
        self.assert_wechat_return_pending(
            self.second, account, balance=1320, principal=1240, reason='CASH_RECEIPT_MISMATCH',
        )

    def test_missing_wechat_proof_or_unposted_refund_cannot_use_an_image_as_fallback(self):
        from wallet.wechat_recharge_models import WeChatRechargeIntent, WeChatRechargeReceipt

        account, record = self.wechat_recharge(self.second)
        self.enter_settlement(self.second)
        with store_context(self.second):
            receipt = record.wechat_receipt
            RechargeRecord.objects.filter(pk=record.pk).update(proof_image='recharges/unverified-image.jpg')
            WeChatRechargeReceipt.objects.filter(pk=receipt.pk).update(evidence_signature='')
        self.assert_wechat_return_pending(
            self.second, account, balance=1310, principal=1230, reason='CASH_RECEIPT_MISMATCH',
        )
        with store_context(self.second):
            WeChatRechargeReceipt.objects.filter(pk=receipt.pk).update(
                recharge=None, evidence_signature=receipt.evidence_signature,
            )
            WeChatRechargeIntent.objects.filter(pk=receipt.intent_id).update(refund_transaction_id=receipt.transaction_id)
        self.assert_wechat_return_pending(
            self.second, account, balance=1310, principal=1230, reason='CASH_RECEIPT_MISMATCH',
        )

    def test_verified_mixed_recharge_sources_keep_legacy_units(self):
        account, _record = self.wechat_recharge(self.second, units=10)
        with store_context(self.second):
            self.verified_recharge(self.second, account, Wallet.objects.get(account=account), 100)
        self.enter_settlement(self.second)
        response, row = self.listed(self.second, account.pk)
        fields = ('status', 'wallet_units', 'principal_units', 'gift_units', 'refund_fen')
        self.assertEqual(tuple(row[key] for key in fields), ('READY_TO_PREPARE', 231, 223, 8, 223), row)
        self.assertTrue(response.data['data']['summary']['complete'])
        self.assertNotIn('coin_units_per_coin', row)

    def test_wechat_refund_observed_after_prepare_preserves_freeze(self):
        from django.db import connections
        from engagement.recharge_pricing import lock_recharge_packages
        from wallet.wechat_recharge_models import WeChatRechargeIntent

        account, record = self.wechat_recharge(self.second)
        self.enter_settlement(self.second)
        prepared = self.prepare(
            self.second, account, coin_units_per_coin=100, expected_wallet_units=1310, expected_principal_units=1230,
        )
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']

        def record_pending_observation():
            WeChatRechargeIntent.objects.filter(channel_receipt__recharge=record).update(
                refund_observation='test-refund-not-yet-verified',
            )

        if connections[self.second.database_alias].vendor == 'mysql':
            waiting = Event()
            client = self.platform_client(self.super)

            def wait_for_recharge_lock():
                waiting.set()
                return lock_recharge_packages()

            def submit_payment():
                close_old_connections()
                try:
                    return self.payment(self.second, case_id, client=client, amount_fen=123)
                finally:
                    close_old_connections()

            with patch('wallet.closure_returns.lock_recharge_packages', side_effect=wait_for_recharge_lock):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with store_context(self.second), transaction.atomic():
                        lock_recharge_packages()
                        submitted = pool.submit(submit_payment)
                        self.assertTrue(waiting.wait(timeout=10))
                        record_pending_observation()
                    paid = submitted.result(timeout=10)
        else:
            with store_context(self.second):
                record_pending_observation()
            paid = self.payment(self.second, case_id, amount_fen=123)

        self.assertEqual((paid.status_code, paid.data['errorCode']), (409, 'CLOSURE_RETURN_LOT_MISMATCH'))
        with store_context(self.second):
            case = ClosureReturnCase.objects.get(pk=case_id)
            wallet = Wallet.objects.get(account=account)
            self.assertEqual((case.status, wallet.balance, wallet.frozen_amount), ('FROZEN', 80, 1230))
            self.assertEqual(list(case.events.values_list('kind', flat=True)), ['PREPARED'])
