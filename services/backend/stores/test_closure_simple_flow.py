"""End-to-end simplified closure flow on MySQL: start, one-step refunds, finalize, original-account read-only login."""
import hashlib
import time
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone as dj_timezone
from stores.db import transaction as store_transaction
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, OtpCredential
from club_accounts.otp import encrypt_secret, hotp
from engagement.models import MemberProfile, PointFundingLot
from orders.models import Order, ServiceItem
from orders.tests.factories import make_console_user
from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
from stores.context import resolve_store, store_context
from stores.models import (
    PlatformAccount, PlatformRoleGrant, Store, StoreClosureFinalization,
)
from stores.platform_auth import issue_tokens
from wallet.models import RechargeRecord, Transaction, Wallet


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan', 'testserver': 'shenglang',
    },
)
class SimplifiedClosureFlowTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}
    reset_sequences = True
    password = 'PilotClosure#2026'
    otp_secret = 'JBSWY3DPEHPK3PXP'

    def setUp(self):
        from django.conf import settings as dj_settings
        from django.utils import timezone as tz_now
        if dj_settings.ISOLATED_CONTROL_PLANE:
            now = tz_now.now()
            self.store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
                'name': '声浪', 'database_alias': 'store_a', 'status': Store.Status.ACTIVE,
                'initialized_at': now,
            })
            Store.objects.update_or_create(slug='xinan', defaults={
                'name': '兴安', 'database_alias': 'store_b', 'status': Store.Status.ACTIVE,
                'initialized_at': now,
            })
        else:
            self.store = resolve_store()
        self.store.status = Store.Status.ACTIVE
        if self.store.initialized_at is None:
            self.store.initialized_at = dj_timezone.now()
        self.store.save()
        self.host = 'sl.esports.club'
        self.super = PlatformAccount.objects.create(
            username='flow-super', phone='13800008401', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.super, role='SUPER_ADMIN', scope_slug='*')
        token, _ = issue_tokens(self.super, 'SMS', self.super.phone)
        self.platform_client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        patcher = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            dj_timezone.now(), CLOCK_SOURCE, 'mysql-test:default',
        ))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seq = 0

    def url(self, suffix=''):
        return f'/api/admin/platform/store-management/{self.store.pk}/closure{suffix}'

    def make_boss(self, username, phone, principal=0, gift=0):
        self.seq += 1
        with store_context(self.store):
            boss = ClubAccount.objects.create_account(
                username=username, account_type='BOSS', account_no=f'PILOTF{self.seq}',
                phone=phone, is_phone_verified=True,
            )
            boss.set_password(self.password)
            boss.save(update_fields=['password'])
            MemberProfile.objects.get_or_create(account=boss, defaults={'points_balance': 0})
            if principal or gift:
                wallet, _ = Wallet.objects.get_or_create(account=boss)
                trade_no = f'flow-recharge-{self.seq}'
                record = RechargeRecord.objects.create(
                    account=boss, account_business_cycle=boss.business_cycle,
                    amount=principal, gift_amount=gift, trade_no=trade_no,
                    receipt_key=hashlib.sha256(trade_no.encode()).hexdigest(),
                    proof_image='recharges/flow-proof.jpg',
                    bonus_snapshot={
                        'amount': principal, 'gift_amount': gift,
                        'remaining': 0 if gift else principal,
                        'matches': ([{'id': 1, 'amount': principal, 'gift_amount': gift,
                                      'count': 1, 'gift_total': gift}] if gift else []),
                        'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT',
                    },
                )
                before = wallet.balance
                tx = Transaction.objects.create(
                    wallet=wallet, tx_type='TOPUP', amount=principal, status='SUCCESS',
                    balance_before=before, balance_after=before + principal,
                )
                gift_tx = None
                if gift:
                    gift_tx = Transaction.objects.create(
                        wallet=wallet, tx_type='GIFT', amount=gift, status='SUCCESS',
                        balance_before=before + principal, balance_after=before + principal + gift,
                    )
                record.recharge_tx, record.gift_tx = tx, gift_tx
                record.save(update_fields=['recharge_tx', 'gift_tx'])
                wallet.balance = before + principal + gift
                wallet.total_recharge = principal
                wallet.total_gift = gift
                wallet.save(update_fields=['balance', 'total_recharge', 'total_gift'])
                PointFundingLot.objects.create(
                    account=boss, source_key=f'recharge:{record.pk}', kind='RECHARGE',
                    remaining=principal + gift, gift_remaining=gift,
                )
            return boss

    def start_closure(self):
        resp = self.platform_client.post(self.url(), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': '试单停业结清',
            'client_request_id': 'flow-start-1',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp

    def login_boss_with_sms(self, username, phone):
        anon = APIClient(HTTP_HOST=self.host)
        creds = {'audience': 'boss', 'username': username, 'password': self.password}
        with patch('users.password_login.send_verification_code') as send_sms:
            challenge = anon.post('/api/users/password-login/', creds, format='json')
            self.assertEqual(challenge.status_code, 200, challenge.content)
            code = send_sms.call_args.args[1]
            sms_challenge = challenge.data['data']['smsChallenge']
        return anon.post('/api/users/password-login/', {
            **creds, 'smsChallenge': sms_challenge, 'smsCode': code,
        }, format='json')

    def test_one_step_wallet_refund_idempotency_and_reference_conflict_rollback(self):
        boss1 = self.make_boss('flow-boss-1', '13900001001', principal=10000)
        boss2 = self.make_boss('flow-boss-2', '13900001002', principal=8000)
        self.start_closure()
        body = {'account_id': boss1.pk, 'external_reference': 'BANK-FLOW-001', 'client_request_id': 'flow-pay-1'}
        first = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.data['data']['status'], 'PAID')
        paid_fen = first.data['data']['paid_fen']
        case_id = first.data['data']['case_id']

        replay = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['case_id'], case_id)
        self.assertEqual(replay.data['data']['paid_fen'], paid_fen)

        conflict_same_req = self.platform_client.post(self.url('/refunds/confirm-offline'), {
            **body, 'external_reference': 'BANK-FLOW-DIFF',
        }, format='json')
        self.assertEqual(conflict_same_req.status_code, 409)
        self.assertEqual(conflict_same_req.data['errorCode'], 'REQUEST_ID_CONFLICT')

        # Reusing another boss's offline reference fails and rolls back the auto-prepare freeze completely.
        reused_ref = self.platform_client.post(self.url('/refunds/confirm-offline'), {
            'account_id': boss2.pk, 'external_reference': 'BANK-FLOW-001',
            'client_request_id': 'flow-pay-2-reuse',
        }, format='json')
        self.assertEqual(reused_ref.status_code, 409, reused_ref.content)
        self.assertEqual(reused_ref.data['errorCode'], 'CLOSURE_RETURN_REFERENCE_CONFLICT')
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(account=boss1).balance, 0)
            self.assertEqual(Wallet.objects.get(account=boss2).balance, 8000)
            self.assertEqual(StoreClosureFinalization.objects.count(), 0)
            from wallet.models import ClosureReturnCase
            self.assertEqual(ClosureReturnCase.objects.filter(account=boss2).count(), 0)
            self.assertEqual(ClosureReturnCase.objects.filter(account=boss1).count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_PAYMENT').count(), 1)

        listing = self.platform_client.get(self.url('/refunds'), {'page_size': 100})
        self.assertEqual(listing.status_code, 200, listing.content)
        row2 = next(r for r in listing.data['data']['list'] if r['account_id'] == boss2.pk)
        self.assertEqual((row2['status'], row2['principal_units']), ('READY_TO_PREPARE', 8000))

    def test_full_flow_finalize_and_post_closure_login_readonly(self):
        boss = self.make_boss('flow-readonly-boss', '13900002001', principal=10000, gift=200)
        self.start_closure()

        # Refund principal in one step; gift balance remains for finalize auto-clear.
        paid = self.platform_client.post(self.url('/refunds/confirm-offline'), {
            'account_id': boss.pk, 'external_reference': 'BANK-FLOW-RO-1',
            'client_request_id': 'flow-ro-refund-1',
        }, format='json')
        self.assertEqual(paid.status_code, 200, paid.content)

        with store_context(self.store):
            service = ServiceItem.objects.create(name='流程未结订单服务', price=1000)
            order = Order.objects.create(
                customer_account=boss, service=service, amount=1000, original_amount=1000,
                order_no='FLOW-RO-ORDER-1', status=Order.Status.PENDING,
            )
        blocked = self.platform_client.post(self.url('/finalize'), {
            'reason': '尝试完成停业', 'client_request_id': 'flow-ro-fin-1',
        }, format='json')
        self.assertEqual(blocked.status_code, 409, blocked.content)
        self.assertEqual(blocked.data['errorCode'], 'CLOSURE_NOT_READY')
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(account=boss).balance, 200)  # gift untouched after block

        with store_context(self.store):
            Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        done = self.platform_client.post(self.url('/finalize'), {
            'reason': '完成停业', 'client_request_id': 'flow-ro-fin-1',
        }, format='json')
        self.assertEqual(done.status_code, 201, done.content)
        self.assertEqual(done.data['data']['status'], 'FINALIZED')
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.DISABLED)
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(account=boss).balance, 0)
        replay_fin = self.platform_client.post(self.url('/finalize'), {
            'reason': '完成停业', 'client_request_id': 'flow-ro-fin-1',
        }, format='json')
        self.assertEqual(replay_fin.status_code, 200)
        self.assertTrue(replay_fin.data['data']['replayed'])
        self.assertEqual(StoreClosureFinalization.objects.filter(store=self.store).count(), 1)

        # Boss logs in with the ORIGINAL account and password + SMS after finalization.
        login = self.login_boss_with_sms(boss.username, boss.phone)
        self.assertEqual(login.status_code, 200, login.content)
        tokens = login.data['data']
        user_client = APIClient(HTTP_HOST=self.host, HTTP_AUTHORIZATION='Bearer ' + tokens['token'])
        for path in ('/api/users/me/', '/api/wallet/info/', '/api/wallet/transactions/', '/api/orders/orders/'):
            resp = user_client.get(path)
            self.assertEqual(resp.status_code, 200, (path, resp.status_code, resp.content[:300]))
        closed_notice = user_client.get('/api/stores/closure/')
        self.assertEqual(closed_notice.data['data']['status'], 'DISABLED')
        self.assertIn('原账号登录', closed_notice.data['data']['announcement'])

        # Refresh works, all business writes are rejected before reaching views.
        refreshed = APIClient(HTTP_HOST=self.host).post('/api/users/refresh/', {
            'refresh': tokens['refreshToken'],
        }, format='json')
        self.assertEqual(refreshed.status_code, 200, refreshed.content)
        with store_context(self.store):
            tx_count = Transaction.objects.count()
            order_count = Order.objects.count()
        for method, path in (
            ('POST', '/api/orders/create/'),
            ('POST', '/api/users/password/'),
            ('PUT', '/api/users/me/'),
            ('POST', '/api/wallet/topup/'),
        ):
            resp = user_client.generic(method, path, data={}, content_type='application/json')
            self.assertEqual(resp.status_code, 410, (path, resp.status_code, resp.content[:200]))
            self.assertEqual(resp.json()['errorCode'], 'STORE_FINALIZED')
        with store_context(self.store):
            self.assertEqual(Transaction.objects.count(), tx_count)
            self.assertEqual(Order.objects.count(), order_count)

        # Cross-store token still rejected on the other store's domain.
        cross = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + tokens['token'])
        cross_resp = cross.get('/api/wallet/info/')
        self.assertIn(cross_resp.status_code, (401, 403, 404))
        self.assertNotIn('balance', cross_resp.content.decode()[:500].lower())

        # Retired closure-history endpoints do not issue sessions or return data.
        self.assertIn(APIClient(HTTP_HOST=self.host).post(
            '/api/closure-history/session', {}, format='json',
        ).status_code, (404, 410))

        # Staff logs in via neutral admin entry, reads GET, gets 410 on writes.
        with store_context(self.store):
            staff_legacy = make_console_user(['order:view', 'dictionary:view'])
            staff_account = ClubAccount.objects.filter(username=staff_legacy.username, account_type='STAFF').first()
            if staff_account is None:
                from club_accounts.services import get_or_create_account_for_legacy_user
                staff_account = get_or_create_account_for_legacy_user(staff_legacy)
            staff_account.set_password(self.password)
            staff_account.save(update_fields=['password'])
            admin_membership = getattr(staff_legacy, 'admin_membership', None)
            if admin_membership is not None:
                admin_membership.account = staff_account
                admin_membership.save(update_fields=['account'])
            OtpCredential.objects.create(
                account=staff_account, secret_ciphertext=encrypt_secret(self.otp_secret),
            )
        staff_client = APIClient(HTTP_HOST='admin.esports.club')
        credentials = {'username': f'{self.store.slug}/{staff_account.username}', 'password': self.password}
        offered = staff_client.post('/api/admin/auth/password-login', credentials, format='json')
        self.assertEqual(offered.status_code, 200, offered.content)
        login_resp = staff_client.post('/api/admin/auth/password-login', {
            **credentials,
            'otpChallenge': offered.data['data']['otpChallenge'],
            'otpCode': hotp(self.otp_secret, int(time.time()) // 30),
        }, format='json')
        self.assertEqual(login_resp.status_code, 200, login_resp.content)
        staff_auth = APIClient(HTTP_HOST='admin.esports.club',
                               HTTP_AUTHORIZATION='Bearer ' + login_resp.data['data']['token'])
        self.assertEqual(staff_auth.get('/api/admin/config/order-timeout/').status_code, 200)
        staff_write = staff_auth.put('/api/admin/config/order-timeout/', {}, format='json')
        self.assertEqual(staff_write.status_code, 410)
        self.assertEqual(staff_write.json()['errorCode'], 'STORE_FINALIZED')

    def test_strict_replay_rejects_changed_amount_or_proof(self):
        boss = self.make_boss('strict-replay-boss', '13900004001', principal=5000)
        self.start_closure()
        body = {'account_id': boss.pk, 'external_reference': 'BANK-STRICT-1', 'client_request_id': 'strict-req-1',
                'occurred_at': '2026-12-28T06:00:00+00:00'}
        first = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(first.status_code, 200, first.content)
        ok_replay = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(ok_replay.status_code, 200, ok_replay.content)
        self.assertTrue(ok_replay.data['data']['replayed'])
        for change in ({'amount_fen': 1}, {'proof_sha256': '0' * 64}, {'occurred_at': '2026-12-28T06:01:00+00:00'}):
            bad = self.platform_client.post(self.url('/refunds/confirm-offline'), {**body, **change}, format='json')
            self.assertEqual(bad.status_code, 409, (change, bad.content))
            self.assertEqual(bad.data['errorCode'], 'REQUEST_ID_CONFLICT')

    def test_tail_only_sub_fen_principal_uses_settle_tail_and_replays(self):
        from wallet.models import get_platform_wallet
        boss = self.make_boss('tail-boss', '13900005001', principal=100)
        with store_context(self.store), store_transaction.atomic():
            wallet = Wallet.objects.get(account=boss)
            lot = PointFundingLot.objects.get(account=boss)
            # Convert the 100-unit lot to 9 hundredths (less than 1 RMB fen).
            old_units_balance = wallet.balance * 10
            Wallet.objects.filter(pk=wallet.pk).update(
                balance=9, total_recharge=wallet.total_recharge * 10, coin_units_per_coin=100,
            )
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=9, coin_units_per_coin=100)
            Transaction.objects.create(
                wallet=wallet, tx_type='PAY', coin_units_per_coin=100, amount=9 - old_units_balance,
                balance_before=old_units_balance, balance_after=9,
            )
            shop = get_platform_wallet(for_update=True)
            Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
        self.start_closure()
        body = {'account_id': boss.pk, 'amount_fen': 0, 'client_request_id': 'tail-only-req-1'}
        done = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual((done.data['data']['status'], done.data['data']['paid_fen']), ('TAIL_SETTLED', 0))
        replay = self.platform_client.post(self.url('/refunds/confirm-offline'), body, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        with store_context(self.store):
            wallet = Wallet.objects.get(account=boss)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (0, 0))
            self.assertEqual(Transaction.objects.filter(tx_type='CLOSURE_TAIL').count(), 1)

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True)
    def test_wallet_write_gate_enabled_one_step_refund_and_finalize(self):
        from django.conf import settings as dj_settings
        if not dj_settings.ISOLATED_CONTROL_PLANE:
            self.skipTest('钱包写门需要物理隔离门店库拓扑（TestIsolated）')
        boss = self.make_boss('gate-boss', '13900006001', principal=6000, gift=300)
        with store_context(self.store):
            from wallet.models import WalletBookWriteGate
            WalletBookWriteGate.objects.get_or_create(pk=1)
        self.start_closure()
        paid = self.platform_client.post(self.url('/refunds/confirm-offline'), {
            'account_id': boss.pk, 'external_reference': 'BANK-GATE-1', 'client_request_id': 'gate-pay-1',
        }, format='json')
        self.assertEqual(paid.status_code, 200, paid.content)
        check = self.platform_client.get(self.url('/settlement-readiness'))
        self.assertEqual(check.status_code, 200, check.content)
        self.assertTrue(check.data['data']['can_finalize'], check.content)
        done = self.platform_client.post(self.url('/finalize'), {
            'reason': '写门开启下完成停业', 'client_request_id': 'gate-fin-1',
        }, format='json')
        self.assertEqual(done.status_code, 201, done.content)
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(account=boss).balance, 0)

    def test_simple_settlement_check_scopes_reads_to_target_store_context(self):
        from .closure_simple import simple_settlement_check
        from stores.context import store_context as ctx
        from stores.tests_hosts import xinan_store
        self.make_boss('ctx-gift-boss', '13900007001', principal=100, gift=500)
        other = Store.objects.filter(slug='xinan').first()
        if other is None or (other.database_alias == 'default'):
            other = xinan_store() if other is None else other
            if other.database_alias == 'default':
                Store.objects.filter(pk=other.pk).update(database_alias='store_b')
                other.refresh_from_db()
        with ctx(None):
            other_result = simple_settlement_check(other)
            self_result = simple_settlement_check(self.store)
        self.assertEqual(other_result['noncash']['accounts_with_gift_or_compensation'], 0)
        self.assertEqual(self_result['noncash']['accounts_with_gift_or_compensation'], 1)

    def test_plain_disabled_store_without_finalization_keeps_legacy_403(self):
        boss = self.make_boss('plain-disabled-boss', '13900003001')
        from club_accounts.tokens import issue_account_tokens
        token = issue_account_tokens(boss)[0]
        self.store.status = Store.Status.DISABLED
        self.store.save(update_fields=['status'])
        resp = APIClient(HTTP_HOST=self.host, HTTP_AUTHORIZATION='Bearer ' + token).get('/api/wallet/info/')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()['errorCode'], 'STORE_UNAVAILABLE')
        login = APIClient(HTTP_HOST=self.host).post('/api/users/password-login/', {
            'audience': 'boss', 'username': boss.username, 'password': self.password,
        }, format='json')
        self.assertEqual(login.status_code, 403)
