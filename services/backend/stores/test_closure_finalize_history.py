"""SA02-b final settlement stop, closed entrypoints, 90-day history and disposal evidence."""
from datetime import datetime, timedelta, timezone as datetime_timezone
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount, OtpCredential
from club_accounts.otp import encrypt_secret, hotp
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership, AdminRole
from orders.models import Order, OrderProvider, ServiceItem
from stores.closure_clock import CLOCK_SOURCE, ControlClockUnavailable
from stores.context import store_context
from stores.models import (
    PlatformAuditEvent, Store, StoreClosureDisposalApproval, StoreClosureFinalization,
    StoreClosureHistoryAccessGrant,
)
from stores.platform_closure_readiness import settlement_readiness
from stores.serializers import StoreUpdateSerializer
import stores.test_closure_asset_disposal as _asset_module

PROOF = _asset_module.PROOF
from wallet.models import (
    BossCard, PrepaidCardProduct, StoreCardReceipt, StoreCardRefundCase, Transaction, Wallet,
    WithdrawRequest,
)

PASSWORD = 'Closure-History-Pass-2026!'
FORBIDDEN_KEYS = {'commission_rate', 'shop_income', 'provider_income'}


def _all_keys(value):
    keys = set()
    if isinstance(value, dict):
        for key, child in value.items():
            keys.add(key)
            keys |= _all_keys(child)
    elif isinstance(value, list):
        for child in value:
            keys |= _all_keys(child)
    return keys


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class ClosureFinalizeHistoryTests(TransactionTestCase):
    databases = _asset_module.ClosureAssetDisposalTests.databases
    actor = _asset_module.ClosureAssetDisposalTests.actor
    platform_client = _asset_module.ClosureAssetDisposalTests.platform_client
    boss = _asset_module.ClosureAssetDisposalTests.boss
    points = _asset_module.ClosureAssetDisposalTests.points
    verified_recharge = _asset_module.ClosureAssetDisposalTests.verified_recharge
    enter_settlement = _asset_module.ClosureAssetDisposalTests.enter_settlement
    url = _asset_module.ClosureAssetDisposalTests.url
    dispose = _asset_module.ClosureAssetDisposalTests.dispose
    confirm_payroll = _asset_module.ClosureAssetDisposalTests.confirm_payroll
    confirm_rights = _asset_module.ClosureAssetDisposalTests.confirm_rights
    funds = _asset_module.ClosureAssetDisposalTests.funds
    obligations = _asset_module.ClosureAssetDisposalTests.obligations
    codes = _asset_module.ClosureAssetDisposalTests.codes

    def setUp(self):
        _asset_module.ClosureAssetDisposalTests.setUp(self)
        # Keep the control clock near real time so issued JWT exp is accepted.
        self.now = datetime.now(datetime_timezone.utc).replace(microsecond=0)

    def closure_url(self, store, suffix=''):
        return f'/api/admin/platform/store-management/{store.pk}/closure{suffix}'

    def finalize(self, store, *, request_id='finalize-1', reason='全部义务已结清，办理最终停用',
                 client=None):
        return (client or self.client).post(
            self.closure_url(store, '/finalize'),
            {'reason': reason, 'client_request_id': request_id}, format='json',
        )

    def host_for(self, store):
        return 'sl.esports.club' if store.slug == 'shenglang' else 'xa.esports.club'

    def account(self, store, pk, username, account_type='BOSS', *, password=PASSWORD,
                phone=None):
        with store_context(store):
            account = ClubAccount.objects.create_account(
                id=pk, username=username, password=password, account_type=account_type,
                account_no=f'PILOT{pk}', nickname=username,
                phone=phone or f'138{str(pk)[-8:].rjust(8, "0")}',
                is_phone_verified=True,
            )
            return account

    def clear_store(self, store, *, boss_id=820001, username='history-boss', recharge=8000,
                    gift=1000, points=321):
        with store_context(store):
            boss = self.boss(boss_id, username)
            boss.set_password(PASSWORD)
            boss.phone = f'138{str(boss_id)[-8:].rjust(8, "0")}'
            boss.is_phone_verified = True
            boss.save(update_fields=['password', 'phone', 'is_phone_verified', 'updated_at'])
            wallet = Wallet.objects.create(account=boss, balance=0)
            self.verified_recharge(store, boss, wallet, recharge, gift=gift)
            self.points(boss, points)
        self.enter_settlement(store)
        tag = f'{store.slug}-{boss.pk}'
        disposed = self.dispose(store, {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'reason': '闭店最终结清前处置非本金资产', 'client_request_id': f'final-dispose-{tag}',
        })
        self.assertEqual(disposed.status_code, 201, disposed.content)
        prepared = self.client.post(self.closure_url(store, '/returns/prepare'), {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'expected_wallet_units': recharge, 'expected_principal_units': recharge,
            'client_request_id': f'final-prepare-{tag}',
        }, format='json')
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        paid = self.client.post(
            self.closure_url(store, f'/returns/{case_id}/record-payment'), {
                'amount_fen': recharge,
                'external_reference': f'OFFLINE-{tag}'.upper().replace('_', '-'),
                'proof_sha256': PROOF, 'occurred_at': (self.now - timedelta(hours=1)).isoformat(),
                'client_request_id': f'final-payment-{tag}',
            }, format='json',
        )
        self.assertEqual(paid.status_code, 200, paid.content)
        payroll = self.confirm_payroll(store, f'final-payroll-{tag}')
        self.assertEqual(payroll.status_code, 201, payroll.content)
        rights = self.confirm_rights(store, f'final-rights-{tag}')
        self.assertEqual(rights.status_code, 201, rights.content)
        return boss

    def sms_session(self, store, account, password=PASSWORD):
        client = APIClient(HTTP_HOST=self.host_for(store))
        credentials = {'username': account.username, 'password': password}
        with patch('users.password_login.send_verification_code') as send:
            challenge = client.post('/api/closure-history/session', credentials, format='json')
            self.assertEqual(challenge.status_code, 200, challenge.content)
            data = challenge.data['data']
            self.assertTrue(data.get('requiresSms'), challenge.content)
            self.assertNotIn('token', data)
            code = send.call_args.args[1]
            issued = client.post('/api/closure-history/session', {
                **credentials, 'smsChallenge': data['smsChallenge'], 'smsCode': code,
            }, format='json')
        self.assertEqual(issued.status_code, 200, issued.content)
        token = issued.data['data']['token']
        claims = AccessToken(token)
        self.assertIs(claims['closure_history_only'], True)
        self.assertEqual(claims['account_id'], account.pk)
        self.assertEqual(claims['store_slug'], store.slug)
        return token, client, issued.data['data']

    def make_order(self, store, boss, *, service_name, amount=10000, provider=None,
                   order_no=None):
        with store_context(store):
            service = ServiceItem.objects.create(name=service_name, price=amount)
            shop_income = amount * 30 // 100
            provider_income = amount - shop_income
            order = Order.objects.create(
                customer_account=boss, service=service, amount=amount,
                status=Order.Status.COMPLETED, payment_status=Order.PaymentStatus.PAID,
                commission_rate=30, shop_income=shop_income, provider_income=provider_income,
                service_name_snapshot=service_name, completed_at=self.now,
                settled_at=self.now, order_no=order_no or f'ORD{store.slug.upper()}{amount}XYZ',
            )
            assignment = None
            if provider is not None:
                assignment = OrderProvider.objects.create(
                    order=order, provider_account=provider,
                    provider_name_snapshot=provider.nickname or provider.username,
                    settlement_base=amount, commission_type='PERCENT', commission_rate=30,
                    provider_income=provider_income, settled_at=self.now,
                )
            return order, assignment

    # --- readiness and finalization -----------------------------------------

    def test_unsettled_store_cannot_finalize_and_cleared_store_can(self):
        store = self.first
        with store_context(store):
            boss = self.boss(820011, 'unsettled-boss')
            Wallet.objects.create(account=boss, balance=0)
            self.verified_recharge(store, boss, Wallet.objects.get(account=boss), 8000, gift=1000)
            self.points(boss, 321)
        self.enter_settlement(store)
        readiness = settlement_readiness(store)
        self.assertFalse(readiness['complete'])
        self.assertFalse(readiness['can_finalize'])
        refused = self.finalize(store, request_id='finalize-unsettled')
        self.assertEqual(refused.status_code, 409, refused.content)
        self.assertEqual(refused.data['errorCode'], 'CLOSURE_NOT_READY')
        self.assertIn('FUNDS_REVIEW_REQUIRED', refused.data['data']['blocking_reasons'])
        self.assertFalse(StoreClosureFinalization.objects.filter(store=store).exists())
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.ACTIVE)

        second = self.second
        cleared_boss = self.clear_store(second, boss_id=820012, username='cleared-but-payroll')
        cleared = settlement_readiness(second)
        self.assertTrue(cleared['complete'])
        self.assertTrue(cleared['can_finalize'])
        self.assertEqual((cleared['status'], cleared['policy']['fee_rules'],
                          cleared['policy']['final_write_barrier']),
                         ('CLEAR', 'PC04_READY', 'ENFORCED'))
        self.assertEqual(cleared['blocking_reasons'], [])

        from console.payroll_models import SalaryActivity
        with store_context(second):
            staff = ClubAccount.objects.create_account(
                id=820013, username='final-payroll-staff', account_type='STAFF',
                account_no='PILOT820013', nickname='有未结工资的店员',
            )
            SalaryActivity.objects.create(
                kind='EXAM', account=staff, source_key='final-unsettled-payroll-1',
                performed_at=timezone.now(), reason='尚未结清的工资活动', created_by=staff,
            )
        reblocked = settlement_readiness(second)
        self.assertFalse(reblocked['can_finalize'])
        self.assertIn('BUSINESS_OBLIGATIONS', reblocked['blocking_reasons'])
        refused_payroll = self.finalize(second, request_id='finalize-payroll-blocked')
        self.assertEqual(refused_payroll.status_code, 409, refused_payroll.content)
        self.assertEqual(refused_payroll.data['errorCode'], 'CLOSURE_NOT_READY')
        self.assertFalse(StoreClosureFinalization.objects.filter(store=second).exists())
        second.refresh_from_db()
        self.assertEqual(second.status, Store.Status.ACTIVE)
        self.assertEqual(cleared_boss.pk, 820012)

    def test_finalize_success_replay_conflict_audit_and_status_protection(self):
        store = self.first
        self.clear_store(store)
        self.assertEqual(self.finalize(store, client=self.finance_client).status_code, 403)
        self.assertEqual(self.finalize(store, client=self.viewer_client).status_code, 403)
        self.assertEqual(self.client.post(
            self.closure_url(store, '/finalize'),
            {'reason': '缺少请求编号'}, format='json',
        ).status_code, 400)
        self.assertEqual(self.finalize(store, reason='').status_code, 400)

        expected_finalized_at = self.now
        created = self.finalize(store)
        self.assertEqual(created.status_code, 201, created.content)
        data = created.data['data']
        self.assertEqual(data['status'], 'FINALIZED')
        self.assertEqual(data['store_status'], 'DISABLED')
        self.assertFalse(data['replayed'])
        self.assertEqual(data['finalized_at'], expected_finalized_at.isoformat())
        self.assertEqual(
            data['self_service_expires_at'],
            (expected_finalized_at + timedelta(days=90)).isoformat(),
        )
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.DISABLED)
        finalization = StoreClosureFinalization.objects.get(store=store)
        self.assertEqual(finalization.finalized_at, expected_finalized_at)
        self.assertEqual(finalization.snapshot_sha256, data['snapshot_sha256'])
        self.assertEqual(finalization.clock_source, CLOCK_SOURCE)
        self.assertEqual(finalization.actor_id, self.super.pk)
        self.assertEqual(finalization.snapshot['funds']['status'], 'CLEAR')
        self.assertEqual(finalization.snapshot['obligations']['status'], 'CLEAR')
        audit = PlatformAuditEvent.objects.get(action='closure.finalized')
        self.assertEqual(audit.target_store_slug, store.slug)
        self.assertEqual(audit.detail['client_request_id'], 'finalize-1')
        self.assertEqual(audit.detail['finalized_at'], expected_finalized_at.isoformat())
        self.assertEqual(audit.detail['snapshot_sha256'], data['snapshot_sha256'])
        self.assertEqual(
            PlatformAuditEvent.objects.filter(action='closure.finalized').count(), 1,
        )

        replay = self.finalize(store)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['id'], data['id'])
        self.assertEqual(replay.data['data']['snapshot_sha256'], data['snapshot_sha256'])
        self.assertEqual(StoreClosureFinalization.objects.filter(store=store).count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='closure.finalized').count(), 1)

        conflict = self.finalize(store, reason='同号不同原因')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        second = self.finalize(store, request_id='finalize-2')
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.data['errorCode'], 'CLOSURE_ALREADY_FINALIZED')

        finalized_readiness = settlement_readiness(store)
        self.assertFalse(finalized_readiness['can_finalize'])
        self.assertEqual(finalized_readiness['status'], 'FINALIZED')
        self.assertEqual(finalized_readiness['blocking_reasons'], ['CLOSURE_FINALIZED'])
        self.assertEqual(set(finalized_readiness), {
            'status', 'complete', 'can_finalize', 'observed_at', 'snapshot_sha256',
            'funds', 'obligations', 'policy', 'blocking_reasons',
        })

        with patch('stores.dynamic_database.store_connection_ready', return_value=True):
            serializer = StoreUpdateSerializer(store, data={'status': 'ACTIVE'}, partial=True)
            self.assertFalse(serializer.is_valid())
            self.assertIn('闭店公示撤回', str(serializer.errors))
        patched = self.client.patch(
            f'/api/admin/platform/store-management/{store.pk}',
            {'status': 'ACTIVE', 'expected_updated_at': store.updated_at.isoformat()},
            format='json',
        )
        self.assertEqual(patched.status_code, 400, patched.content)
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.DISABLED)

    def test_finalize_fails_closed_when_control_clock_is_unavailable(self):
        store = self.first
        self.clear_store(store)
        with patch('stores.closure.read_control_clock',
                   side_effect=ControlClockUnavailable('clock offline')):
            failed = self.finalize(store, request_id='finalize-clock-failed')
        self.assertEqual(failed.status_code, 503, failed.content)
        self.assertEqual(failed.data['errorCode'], 'CLOSURE_CLOCK_UNAVAILABLE')
        self.assertFalse(StoreClosureFinalization.objects.filter(store=store).exists())
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.ACTIVE)

    # --- middleware write barrier -------------------------------------------

    def test_finalized_store_closes_entries_while_ordinary_disabled_is_unchanged(self):
        store = self.first
        self.clear_store(store)
        finalized = self.finalize(store)
        self.assertEqual(finalized.status_code, 201, finalized.content)
        host = self.host_for(store)
        anon = APIClient(HTTP_HOST=host)
        for method, path, payload in (
            ('get', '/api/orders/orders/', None),
            ('get', '/api/wallet/info/', None),
            ('post', '/api/orders/create/', {'service_id': 1}),
            ('post', '/api/users/password-login/', {
                'audience': 'boss', 'username': 'history-boss', 'password': PASSWORD,
            }),
            ('post', '/api/users/refresh/', {'refresh': 'invalid'}),
            ('get', '/api/users/me/', None),
        ):
            with self.subTest(path=path):
                if payload is None:
                    response = getattr(anon, method)(path)
                else:
                    response = getattr(anon, method)(path, payload, format='json')
                self.assertEqual(response.status_code, 410, response.content)
                self.assertEqual(response.json()['errorCode'], 'STORE_FINALIZED')
                self.assertEqual(response['X-Store-Slug'], store.slug)
                self.assertEqual(response['Cache-Control'], 'no-store')

        current = anon.get('/api/stores/current/')
        self.assertEqual(current.status_code, 200, current.content)
        self.assertEqual(current.data['data']['status'], Store.Status.DISABLED)
        self.assertFalse(current.data['data']['is_active'])
        closure = anon.get('/api/stores/closure/')
        self.assertEqual(closure.status_code, 200, closure.content)
        self.assertEqual(closure.data['data']['status'], 'DISABLED')

        # POST other than the exact session path is rejected even under prefix.
        other_history = anon.post('/api/closure-history/me/summary', {}, format='json')
        self.assertEqual(other_history.status_code, 410)
        self.assertEqual(other_history.json()['errorCode'], 'STORE_FINALIZED')
        self.assertEqual(anon.get('/api/closure-history/unknown').status_code, 404)

        # Ordinary manually disabled store without finalization keeps legacy 403.
        second = self.second
        disabled = self.client.patch(
            f'/api/admin/platform/store-management/{second.pk}',
            {'status': 'DISABLED', 'expected_updated_at': second.updated_at.isoformat()},
            format='json',
        )
        self.assertEqual(disabled.status_code, 200, disabled.content)
        second.refresh_from_db()
        self.assertEqual(second.status, Store.Status.DISABLED)
        legacy = APIClient(HTTP_HOST=self.host_for(second))
        legacy_denied = legacy.get('/api/users/me/')
        self.assertEqual(legacy_denied.status_code, 403, legacy_denied.content)
        self.assertEqual(legacy_denied.json()['errorCode'], 'STORE_UNAVAILABLE')
        self.assertEqual(legacy.post('/api/users/password-login/', {}, format='json').status_code, 403)
        self.assertEqual(legacy.get('/api/stores/current/').status_code, 200)
        self.assertEqual(legacy.get('/api/stores/closure/').status_code, 200)
        self.assertEqual(legacy.get('/api/closure-history/me/summary').status_code, 403)

    # --- 90-day self-service history ---------------------------------------

    def _seed_history_data(self, store, boss):
        provider = self.account(store, 820101, 'history-provider', 'PROVIDER')
        other_boss = self.account(store, 820102, 'other-history-boss', 'BOSS')
        with store_context(store):
            boss_wallet = Wallet.objects.get(account=boss)
            Transaction.objects.create(
                wallet=boss_wallet, tx_type='PAY', amount=-1000, status='SUCCESS',
                balance_before=2000, balance_after=1000, remark='闭店历史本人支付',
            )
            Transaction.objects.create(
                wallet=boss_wallet, tx_type='SHOP_INCOME', amount=500, status='SUCCESS',
                balance_before=1000, balance_after=1500, remark='不应向老板展示的内部类型',
            )
            other_wallet = Wallet.objects.create(account=other_boss, balance=500)
            Transaction.objects.create(
                wallet=other_wallet, tx_type='TOPUP', amount=500, status='SUCCESS',
                balance_before=0, balance_after=500, remark='他人充值',
            )
            provider_wallet = Wallet.objects.create(account=provider, balance=7000)
            Transaction.objects.create(
                wallet=provider_wallet, tx_type='INCOME', amount=7000, status='SUCCESS',
                balance_before=0, balance_after=7000, remark='陪玩收益',
            )
            Transaction.objects.create(
                wallet=provider_wallet, tx_type='WITHDRAW', amount=-1000, status='SUCCESS',
                balance_before=7000, balance_after=6000, remark='陪玩提现',
            )
            WithdrawRequest.objects.create(
                account=provider, amount=1000, tax_amount=0, actual_amount=1000,
                payee_method='WECHAT', payee_account='private-account',
                payee_name='private-name', status=WithdrawRequest.Status.PAID,
            )
            product = PrepaidCardProduct.objects.create(
                name='闭店历史卡档', opening_fen=10000, minimum_renewal_fen=100,
                principal_ceiling_fen=900000, price_rate=100, eligible_service_ids=[11],
                enabled=True, review=PrepaidCardProduct.Review.APPROVED,
            )
            staff_operator = ClubAccount.objects.create_account(
                id=820109, username='history-card-operator', account_type='STAFF',
                account_no='PILOT820109', nickname='卡操作员',
            )
            card = BossCard.objects.create(
                boss=boss, product=product, status=BossCard.Status.CLOSED,
                principal_hundredths=0, opening_version=1, opening_price_rate=100,
                opening_service_ids=[11],
            )
            StoreCardReceipt.objects.create(
                card=card, kind='OPENING', paid_fen=100, trade_no='CARD-HISTORY-1',
                receipt_key='a' * 64, operator=staff_operator,
            )
            StoreCardRefundCase.objects.create(
                card=card, boss=boss, store_slug=store.slug, business_cycle=boss.business_cycle,
                status='PAID', active_key=None, version=2,
                principal_hundredths=1000, tail_hundredths=0, gross_refund_fen=100,
                fee_mode='NONE', fee_fen=0, refund_fen=100, fee_policy='PC04_NONE_V1',
                terms_snapshot={}, prepared_by=str(self.super.pk), prepared_at=self.now,
                refund_paid_fen=100, paid_by=str(self.super.pk), paid_at=self.now,
                refund_reference_masked='BA****01', refund_reference_sha256='b' * 64,
                proof_sha256=PROOF, refund_occurred_at=self.now,
            )
        boss_order, _ = self.make_order(
            store, boss, service_name='老板本人服务', amount=10000,
            order_no='ORD-BOSS-HISTORY-1',
        )
        other_order, _ = self.make_order(
            store, other_boss, service_name='他人服务', amount=5000,
            order_no='ORD-OTHER-HISTORY-2',
        )
        provider_order, _ = self.make_order(
            store, other_boss, service_name='陪玩本人份额服务', amount=10000, provider=provider,
            order_no='ORD-PROVIDER-HISTORY-3',
        )
        return provider, provider_order, boss_order, other_order

    def test_self_service_session_reads_redaction_and_90_day_boundary(self):
        store = self.first
        boss = self.clear_store(store)
        finalized = self.finalize(store)
        self.assertEqual(finalized.status_code, 201, finalized.content)
        provider, provider_order, boss_order, other_order = self._seed_history_data(store, boss)

        # Wrong password is generic 401 and does not leak whether the account exists.
        anon = APIClient(HTTP_HOST=self.host_for(store))
        wrong = anon.post('/api/closure-history/session', {
            'username': boss.username, 'password': 'wrong-password-2026',
        }, format='json')
        self.assertIn(wrong.status_code, (400, 401))
        self.assertNotIn('token', wrong.json())
        unknown = anon.post('/api/closure-history/session', {
            'username': 'not-exist-user', 'password': 'wrong-password-2026',
        }, format='json')
        self.assertEqual(wrong.status_code, unknown.status_code)
        self.assertEqual(wrong.json()['msg'], unknown.json()['msg'])
        self.assertFalse(StoreClosureHistoryAccessGrant.objects.exists())

        token, client, issued = self.sms_session(store, boss)
        finalization = StoreClosureFinalization.objects.get(store=store)
        window_end = finalization.finalized_at + timedelta(days=90)
        claims = AccessToken(token)
        self.assertLessEqual(claims['exp'], int(window_end.timestamp()))
        self.assertLessEqual(claims['exp'], int((self.now + timedelta(hours=2)).timestamp()))
        self.assertIn('self_service_expires_at', issued)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

        summary = client.get('/api/closure-history/me/summary')
        self.assertEqual(summary.status_code, 200, summary.content)
        self.assertEqual(summary.data['data']['account_id'], boss.pk)
        self.assertEqual(summary.data['data']['account_type'], 'BOSS')
        self.assertEqual(summary.data['data']['finalized_at'], finalization.finalized_at.isoformat())

        with store_context(store):
            other = ClubAccount.objects.get(pk=820102)
        other_token, _, _ = self.sms_session(store, other)
        other_client = APIClient(HTTP_HOST=self.host_for(store),
                                 HTTP_AUTHORIZATION='Bearer ' + other_token)

        # account_id query is ignored; only own transactions are returned.
        tx_response = client.get(f'/api/closure-history/me/transactions?account_id={other.pk}')
        self.assertEqual(tx_response.status_code, 200, tx_response.content)
        tx_items = tx_response.data['data']['items']
        self.assertTrue(tx_items)
        self.assertNotIn('SHOP_INCOME', tx_response.content.decode())
        for row in tx_items:
            self.assertEqual(set(row), {
                'id', 'tx_type', 'amount', 'coin_units_per_coin', 'balance_before',
                'balance_after', 'status', 'created_at',
            })
        other_tx = other_client.get('/api/closure-history/me/transactions')
        self.assertEqual(other_tx.status_code, 200)
        self.assertEqual([row['tx_type'] for row in other_tx.data['data']['items']], ['TOPUP'])
        own_amounts = {row['amount'] for row in tx_items}
        self.assertNotIn(500, own_amounts)  # other boss TOPUP 500 is not visible

        orders = client.get(f'/api/closure-history/me/orders?account_id={other.pk}')
        self.assertEqual(orders.status_code, 200, orders.content)
        order_items = orders.data['data']['items']
        self.assertEqual([row['order_no'] for row in order_items], [boss_order.order_no])
        self.assertNotIn(other_order.order_no, orders.content.decode())
        self.assertFalse(FORBIDDEN_KEYS & _all_keys(orders.data['data']))
        self.assertNotIn('commission_rate', orders.content.decode())
        self.assertNotIn('shop_income', orders.content.decode())
        self.assertNotIn('provider_income', orders.content.decode())

        cards = client.get('/api/closure-history/me/cards')
        self.assertEqual(cards.status_code, 200, cards.content)
        card_items = cards.data['data']['items']
        self.assertEqual(len(card_items), 1)
        self.assertEqual(card_items[0]['status'], 'CLOSED')
        self.assertEqual(card_items[0]['receipts'][0]['paid_fen'], 100)
        self.assertEqual(card_items[0]['refund_cases'][0]['refund_paid_fen'], 100)
        self.assertNotIn('private-account', cards.content.decode())

        # Provider self-service: only own share/orders/withdrawals.
        provider_token, provider_client, provider_issued = self.sms_session(store, provider)
        provider_client.credentials(HTTP_AUTHORIZATION='Bearer ' + provider_token)
        provider_orders = provider_client.get('/api/closure-history/me/orders')
        self.assertEqual(provider_orders.status_code, 200, provider_orders.content)
        rows = provider_orders.data['data']['items']
        self.assertEqual([row['order_no'] for row in rows], [provider_order.order_no])
        self.assertEqual(
            (rows[0]['provider_income'], rows[0]['settlement_base']), (7000, 10000),
        )
        self.assertFalse((FORBIDDEN_KEYS - {'provider_income'}) & _all_keys(provider_orders.data['data']))
        self.assertNotIn('ORD-BOSS-HISTORY-1', provider_orders.content.decode())
        provider_tx = provider_client.get('/api/closure-history/me/transactions')
        self.assertEqual(provider_tx.status_code, 200)
        self.assertEqual(
            {row['tx_type'] for row in provider_tx.data['data']['items']}, {'INCOME', 'WITHDRAW'},
        )
        withdrawals = provider_client.get('/api/closure-history/me/withdrawals')
        self.assertEqual(withdrawals.status_code, 200, withdrawals.content)
        self.assertEqual(len(withdrawals.data['data']['items']), 1)
        self.assertNotIn('private-account', withdrawals.content.decode())
        self.assertNotIn('private-name', withdrawals.content.decode())
        self.assertEqual(provider_client.get('/api/closure-history/me/cards').status_code, 403)

        # Window boundary: +90 days - 1s still open; exactly +90 days and +1s closed.
        self.now = window_end - timedelta(seconds=1)
        self.assertEqual(client.get('/api/closure-history/me/summary').status_code, 200)
        self.now = window_end
        expired = client.get('/api/closure-history/me/summary')
        self.assertEqual(expired.status_code, 410, expired.content)
        self.assertEqual(expired.data['errorCode'], 'CLOSURE_HISTORY_WINDOW_EXPIRED')
        self.assertEqual(client.get('/api/closure-history/me/orders').status_code, 410)
        self.assertEqual(other_client.get('/api/closure-history/me/summary').status_code, 410)
        with patch('users.password_login.send_verification_code') as send:
            after = APIClient(HTTP_HOST=self.host_for(store)).post(
                '/api/closure-history/session',
                {'username': boss.username, 'password': PASSWORD}, format='json',
            )
        self.assertEqual(after.status_code, 410, after.content)
        self.assertEqual(after.data['errorCode'], 'CLOSURE_HISTORY_WINDOW_EXPIRED')
        self.assertEqual(send.call_count, 0)
        self.now = window_end + timedelta(seconds=1)
        self.assertEqual(client.get('/api/closure-history/me/summary').status_code, 410)
        self.assertEqual(APIClient(HTTP_HOST=self.host_for(store)).post(
            '/api/closure-history/session',
            {'username': boss.username, 'password': PASSWORD}, format='json',
        ).status_code, 410)

    def test_history_only_token_rejected_at_authentication_outside_prefix(self):
        store = self.first
        boss = self.clear_store(store)
        self.assertEqual(self.finalize(store).status_code, 201)
        token, _, _ = self.sms_session(store, boss)
        factory = APIRequestFactory()
        with store_context(store):
            outside = factory.get(
                '/api/wallet/info/', HTTP_AUTHORIZATION='Bearer ' + token,
            )
            with self.assertRaisesMessage(AuthenticationFailed, '闭店历史令牌仅限闭店历史查询使用'):
                ClubAccountAuthentication().authenticate(outside)
            inside = factory.get(
                '/api/closure-history/me/summary', HTTP_AUTHORIZATION='Bearer ' + token,
            )
            drf_request = Request(inside)
            _, auth_token = ClubAccountAuthentication().authenticate(drf_request)
            self.assertEqual(drf_request.account.pk, boss.pk)
            self.assertIs(auth_token['closure_history_only'], True)
            self.assertTrue(drf_request.path.startswith('/api/closure-history/'))
            # Ordinary tokens without the claim are unaffected by the path guard.
            normal_token, _ = issue_account_tokens(boss)
            normal = Request(factory.get(
                '/api/wallet/info/', HTTP_AUTHORIZATION='Bearer ' + normal_token,
            ))
            ClubAccountAuthentication().authenticate(normal)
            self.assertEqual(normal.account.pk, boss.pk)

    def test_me_cards_query_count_does_not_grow_with_card_count(self):
        store = self.first
        boss = self.clear_store(store)
        self.assertEqual(self.finalize(store).status_code, 201)
        self._seed_history_data(store, boss)
        token, client, _ = self.sms_session(store, boss)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        alias = store.database_alias

        def card_query_counts():
            with CaptureQueriesContext(connections[alias]) as context:
                response = client.get('/api/closure-history/me/cards?page_size=50')
            self.assertEqual(response.status_code, 200, response.content)
            sqls = [row['sql'].lower() for row in context.captured_queries]
            return response, (
                sum(bool(re.search(r'\bwallet_bosscard\b', sql)) for sql in sqls),
                sum(bool(re.search(r'\bwallet_bosscardreceipt\b', sql)) for sql in sqls),
                sum(bool(re.search(r'\bwallet_storecardrefundcase\b', sql)) for sql in sqls),
            )

        one_response, one_counts = card_query_counts()
        self.assertEqual(len(one_response.data['data']['items']), 1)
        with store_context(store):
            product = PrepaidCardProduct.objects.first()
            for _ in range(4):
                BossCard.objects.create(
                    boss=boss, product=product, status=BossCard.Status.CLOSED,
                    principal_hundredths=0, opening_version=1, opening_price_rate=100,
                    opening_service_ids=[11],
                )
        many_response, many_counts = card_query_counts()
        self.assertEqual(len(many_response.data['data']['items']), 5)
        self.assertEqual(many_counts, one_counts)
        self.assertLessEqual(many_counts[1], 1)
        self.assertLessEqual(many_counts[2], 1)

    def test_session_enforces_bound_otp_second_factor(self):
        store = self.first
        boss = self.clear_store(store)
        self.assertEqual(self.finalize(store).status_code, 201)
        secret = 'JBSWY3DPEHPK3PXP'
        with store_context(store):
            OtpCredential.objects.create(
                account=ClubAccount.objects.get(pk=boss.pk),
                secret_ciphertext=encrypt_secret(secret), recovery_hashes=[],
            )
        client = APIClient(HTTP_HOST=self.host_for(store))
        password_only = client.post('/api/closure-history/session', {
            'username': boss.username, 'password': PASSWORD,
        }, format='json')
        self.assertEqual(password_only.status_code, 200, password_only.content)
        self.assertTrue(password_only.data['data'].get('requiresOTP'))
        self.assertNotIn('token', password_only.data['data'])
        challenge = password_only.data['data']['otpChallenge']
        wrong = client.post('/api/closure-history/session', {
            'username': boss.username, 'password': PASSWORD,
            'otpChallenge': challenge, 'otpCode': '000000',
        }, format='json')
        self.assertNotIn('token', wrong.json())
        # Re-request a fresh challenge because attempts may have advanced the old one.
        fresh = client.post('/api/closure-history/session', {
            'username': boss.username, 'password': PASSWORD,
        }, format='json')
        challenge = fresh.data['data']['otpChallenge']
        code = hotp(secret, int(timezone.now().timestamp()) // 30)
        issued = client.post('/api/closure-history/session', {
            'username': boss.username, 'password': PASSWORD,
            'otpChallenge': challenge, 'otpCode': code,
        }, format='json')
        self.assertEqual(issued.status_code, 200, issued.content)
        claims = AccessToken(issued.data['data']['token'])
        self.assertIs(claims['closure_history_only'], True)
        self.assertEqual(claims['auth_method'], 'password_otp')

    # --- store authorized staff --------------------------------------------

    def test_store_staff_reads_own_store_only_and_requires_order_view(self):
        store = self.first
        boss = self.clear_store(store)
        self.assertEqual(self.finalize(store).status_code, 201)
        provider, provider_order, boss_order, _ = self._seed_history_data(store, boss)
        with store_context(store):
            staff = ClubAccount.objects.create_account(
                id=820201, username='history-staff', password=PASSWORD, account_type='STAFF',
                account_no='PILOT820201', nickname='历史只读店员', phone='13882020101',
                is_phone_verified=True,
            )
            user = get_user_model().objects.create_user(
                username='history-staff-user', password='user-pass',
            )
            role = AdminRole.objects.create(
                name='闭店历史订单查看', code='closure_history_order_view',
                permissions=['order:view'],
            )
            membership = AdminMembership.objects.create(
                user=user, account=staff, is_active=True,
            )
            membership.roles.set([role])
            plain = ClubAccount.objects.create_account(
                id=820202, username='history-staff-plain', password=PASSWORD,
                account_type='STAFF', account_no='PILOT820202', nickname='无权限店员',
                phone='13882020201', is_phone_verified=True,
            )
            plain_user = get_user_model().objects.create_user(
                username='history-staff-plain-user', password='user-pass',
            )
            plain_role = AdminRole.objects.create(
                name='闭店历史无权限', code='closure_history_no_view', permissions=[],
            )
            plain_membership = AdminMembership.objects.create(
                user=plain_user, account=plain, is_active=True,
            )
            plain_membership.roles.set([plain_role])
            staff_token, _ = issue_account_tokens(staff)
            plain_token, _ = issue_account_tokens(plain)

        # Create an order in the other store to prove DB scope isolation.
        other = self.second
        other_boss = self.account(other, 820203, 'other-store-history-boss', 'BOSS')
        other_order, _ = self.make_order(
            other, other_boss, service_name='外店服务', amount=3000,
            order_no='ORD-OTHER-STORE-999',
        )

        host = self.host_for(store)
        staff_client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + staff_token)
        orders = staff_client.get('/api/closure-history/store/orders')
        self.assertEqual(orders.status_code, 200, orders.content)
        order_numbers = {row['order_no'] for row in orders.data['data']['items']}
        self.assertIn(boss_order.order_no, order_numbers)
        self.assertIn(provider_order.order_no, order_numbers)
        self.assertNotIn(other_order.order_no, order_numbers)
        self.assertNotIn(other_order.order_no, orders.content.decode())
        self.assertFalse(FORBIDDEN_KEYS & _all_keys(orders.data['data']))

        filtered = staff_client.get(
            f'/api/closure-history/store/orders?account_id={provider.pk}',
        )
        self.assertEqual(filtered.status_code, 200, filtered.content)
        self.assertEqual(
            {row['order_no'] for row in filtered.data['data']['items']},
            {provider_order.order_no},
        )
        failed_other = staff_client.get(
            f'/api/closure-history/store/orders?account_id={other_boss.pk}',
        )
        self.assertEqual(failed_other.status_code, 200)
        self.assertEqual(failed_other.data['data']['items'], [])
        tx_store = staff_client.get('/api/closure-history/store/transactions')
        self.assertEqual(tx_store.status_code, 200, tx_store.content)
        self.assertTrue(tx_store.data['data']['items'])
        self.assertNotIn('ORD-OTHER-STORE-999', tx_store.content.decode())

        plain_client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + plain_token)
        self.assertEqual(plain_client.get('/api/closure-history/store/orders').status_code, 403)
        # A boss history token cannot use the store-authorized endpoint.
        boss_token, _, _ = self.sms_session(store, boss)
        boss_client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + boss_token)
        self.assertEqual(boss_client.get('/api/closure-history/store/orders').status_code, 403)

    # --- platform overview, grants and disposal approvals -------------------

    def test_platform_grants_records_disposal_approval_and_no_data_deletion(self):
        store = self.first
        boss = self.clear_store(store)
        finalized = self.finalize(store)
        self.assertEqual(finalized.status_code, 201, finalized.content)
        provider, provider_order, boss_order, _ = self._seed_history_data(store, boss)
        with store_context(store):
            staff = ClubAccount.objects.create_account(
                id=820301, username='history-grant-staff', account_type='STAFF',
                account_no='PILOT820301', nickname='店员不许授权',
            )
        finalization = StoreClosureFinalization.objects.get(store=store)
        window_end = finalization.finalized_at + timedelta(days=90)

        # closure:view may read overview/grants, but cannot create grants or approvals.
        overview = self.finance_client.get(
            self.closure_url(store, '/closure-history/overview'),
        )
        self.assertEqual(overview.status_code, 200, overview.content)
        self.assertEqual(overview.data['data']['finalized_at'], finalization.finalized_at.isoformat())
        self.assertEqual(
            overview.data['data']['self_service_expires_at'], window_end.isoformat(),
        )
        self.assertTrue(overview.data['data']['within_self_service_window'])
        self.assertEqual(self.viewer_client.get(
            self.closure_url(store, '/closure-history/overview'),
        ).status_code, 403)
        self.assertEqual(self.finance_client.get(
            self.closure_url(store, '/closure-history/grants'),
        ).status_code, 200)

        grant_url = self.closure_url(store, '/closure-history/grants')
        body = {
            'target_account_id': boss.pk, 'reason': '本人申请补发闭店凭证',
            'identity_verified_note': '已核验本人身份证与人脸一致',
            'client_request_id': 'history-grant-1',
        }
        self.assertEqual(self.finance_client.post(grant_url, body, format='json').status_code, 403)
        self.assertEqual(self.client.post(grant_url, {**body, 'expires_in_hours': 0}, format='json').status_code, 400)
        self.assertEqual(self.client.post(grant_url, {**body, 'expires_in_hours': 73}, format='json').status_code, 400)
        self.assertEqual(self.client.post(grant_url, {**body, 'expires_in_hours': True}, format='json').status_code, 400)
        self.assertEqual(self.client.post(
            grant_url, {k: v for k, v in body.items() if k != 'identity_verified_note'}, format='json',
        ).status_code, 400)
        self.assertEqual(self.client.post(
            grant_url, {**body, 'target_account_id': staff.pk}, format='json',
        ).status_code, 404)
        self.assertEqual(self.client.post(
            grant_url, {**body, 'target_account_id': 999999}, format='json',
        ).status_code, 404)

        created = self.client.post(grant_url, body, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        grant_data = created.data['data']
        self.assertEqual((grant_data['target_account_id'], grant_data['target_account_type']),
                         (boss.pk, 'BOSS'))
        self.assertFalse(grant_data['replayed'])
        self.assertEqual(
            grant_data['expires_at'], (self.now + timedelta(hours=24)).isoformat(),
        )
        replay = self.client.post(grant_url, body, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['id'], grant_data['id'])
        self.assertEqual(self.client.post(
            grant_url, {**body, 'reason': '同号不同原因'}, format='json',
        ).status_code, 409)
        provider_grant = self.client.post(grant_url, {
            'target_account_id': provider.pk, 'reason': '陪玩本人申请查阅',
            'identity_verified_note': '已核验本人手机号与证件',
            'client_request_id': 'history-grant-provider-1', 'expires_in_hours': 48,
        }, format='json')
        self.assertEqual(provider_grant.status_code, 201, provider_grant.content)
        self.assertEqual(provider_grant.data['data']['target_account_type'], 'PROVIDER')
        listed = self.finance_client.get(grant_url)
        self.assertEqual(listed.data['data']['total'], 2)

        # Self-service window is now closed. The earlier 24h grant has expired.
        self.now = window_end
        overview_closed = self.finance_client.get(
            self.closure_url(store, '/closure-history/overview'),
        )
        self.assertFalse(overview_closed.data['data']['within_self_service_window'])
        expired_records = self.finance_client.get(
            self.closure_url(store, f"/closure-history/grants/{grant_data['id']}/records"),
        )
        self.assertIn(expired_records.status_code, (403, 409), expired_records.content)
        self.assertEqual(expired_records.data['errorCode'], 'CLOSURE_HISTORY_GRANT_EXPIRED')

        active_grant = self.client.post(grant_url, {
            'target_account_id': boss.pk, 'reason': '届满后重新核验授权查阅',
            'identity_verified_note': '平台重新核验本人身份',
            'client_request_id': 'history-grant-post-window-1', 'expires_in_hours': 48,
        }, format='json')
        self.assertEqual(active_grant.status_code, 201, active_grant.content)
        active_id = active_grant.data['data']['id']
        records_url = self.closure_url(store, f'/closure-history/grants/{active_id}/records')
        records = self.finance_client.get(records_url + '?kind=orders')
        self.assertEqual(records.status_code, 200, records.content)
        self.assertEqual(
            [row['order_no'] for row in records.data['data']['orders']['items']],
            [boss_order.order_no],
        )
        self.assertFalse(FORBIDDEN_KEYS & _all_keys(records.data['data']))
        tx_records = self.finance_client.get(records_url + '?kind=transactions')
        self.assertEqual(tx_records.status_code, 200, tx_records.content)
        self.assertTrue(tx_records.data['data']['transactions']['items'])
        self.assertNotIn('SHOP_INCOME', tx_records.content.decode())
        card_records = self.finance_client.get(records_url + '?kind=cards')
        self.assertEqual(card_records.status_code, 200, card_records.content)
        self.assertEqual(len(card_records.data['data']['cards']['items']), 1)
        all_records = self.finance_client.get(records_url)
        self.assertEqual(set(all_records.data['data']) >= {
            'transactions', 'orders', 'cards', 'withdrawals',
        }, True)
        provider_post_grant = self.client.post(grant_url, {
            'target_account_id': provider.pk, 'reason': '届满后陪玩本人重新核验',
            'identity_verified_note': '平台重新核验陪玩本人身份',
            'client_request_id': 'history-grant-provider-post-1', 'expires_in_hours': 48,
        }, format='json')
        self.assertEqual(provider_post_grant.status_code, 201, provider_post_grant.content)
        provider_post_id = provider_post_grant.data['data']['id']
        provider_records = self.finance_client.get(
            self.closure_url(store, f'/closure-history/grants/{provider_post_id}/records')
            + '?kind=cards',
        )
        self.assertEqual(provider_records.status_code, 403, provider_records.content)
        provider_orders = self.finance_client.get(
            self.closure_url(store, f'/closure-history/grants/{provider_post_id}/records')
            + '?kind=orders',
        )
        self.assertEqual(provider_orders.status_code, 200, provider_orders.content)
        self.assertEqual(
            [row['order_no'] for row in provider_orders.data['data']['orders']['items']],
            [provider_order.order_no],
        )
        self.assertFalse(
            (FORBIDDEN_KEYS - {'provider_income'}) & _all_keys(provider_orders.data['data']),
        )
        self.assertEqual(provider_orders.data['data']['orders']['items'][0]['provider_income'], 7000)
        self.assertEqual(provider_grant.data['data']['id'] != provider_post_id, True)
        # Grant is scoped to the store.
        other_grant = self.finance_client.get(
            f'/api/admin/platform/store-management/{self.second.pk}/closure/closure-history/grants/{active_id}/records',
        )
        self.assertEqual(other_grant.status_code, 404)
        # Advance past the grant expiry.
        self.now = self.now + timedelta(hours=48)
        self.assertEqual(self.finance_client.get(records_url).status_code, 403)

        # Disposal approvals: never before 90 days, rejected when disputes unconfirmed.
        approval_url = self.closure_url(store, '/closure-history/disposal-approvals')
        approval_body = {
            'reason': '90 天自助期满后到期处置审批',
            'approval_note': '核对保留义务与未结争议后批准处置流程',
            'retention_check_note': '法定与业务保留期限义务已逐项核对',
            'proof_sha256': PROOF,
            'no_open_disputes_confirmed': True,
            'client_request_id': 'history-disposal-1',
        }
        self.now = window_end - timedelta(seconds=1)
        early = self.client.post(approval_url, approval_body, format='json')
        self.assertEqual(early.status_code, 409, early.content)
        self.assertEqual(early.data['errorCode'], 'CLOSURE_HISTORY_WINDOW_ACTIVE')
        self.assertFalse(StoreClosureDisposalApproval.objects.exists())
        self.now = window_end
        self.assertEqual(self.client.post(
            approval_url, {**approval_body, 'no_open_disputes_confirmed': False}, format='json',
        ).status_code, 409)
        self.assertEqual(self.client.post(
            approval_url, {**approval_body, 'proof_sha256': 'bad'}, format='json',
        ).status_code, 400)
        self.assertEqual(self.client.post(
            approval_url, {k: v for k, v in approval_body.items() if k != 'retention_check_note'},
            format='json',
        ).status_code, 400)
        self.assertEqual(self.finance_client.post(
            approval_url, approval_body, format='json',
        ).status_code, 403)

        with store_context(store):
            counts_before = {
                'orders': Order.objects.count(),
                'order_providers': OrderProvider.objects.count(),
                'transactions': Transaction.objects.count(),
                'wallets': Wallet.objects.count(),
                'cards': BossCard.objects.count(),
                'withdrawals': WithdrawRequest.objects.count(),
            }
        approved = self.client.post(approval_url, approval_body, format='json')
        self.assertEqual(approved.status_code, 201, approved.content)
        approval_data = approved.data['data']
        self.assertEqual(approval_data['finalized_at'], finalization.finalized_at.isoformat())
        self.assertEqual(approval_data['approved_at'], self.now.isoformat())
        self.assertIs(approval_data['no_open_disputes_confirmed'], True)
        self.assertRegex(approval_data['proof_sha256'], r'^[0-9a-f]{64}$')
        audit = PlatformAuditEvent.objects.get(action='closure_history.disposal_approved')
        self.assertEqual(audit.detail['client_request_id'], 'history-disposal-1')
        self.assertEqual(audit.detail['approved_at'], self.now.isoformat())
        self.assertFalse(audit.detail['business_data_deleted'])
        approved_replay = self.client.post(approval_url, approval_body, format='json')
        self.assertEqual(approved_replay.status_code, 200, approved_replay.content)
        self.assertTrue(approved_replay.data['data']['replayed'])
        self.assertEqual(self.client.post(
            approval_url, {**approval_body, 'reason': '同号不同内容'}, format='json',
        ).status_code, 409)
        self.assertEqual(self.client.post(
            approval_url, {**approval_body, 'client_request_id': 'history-disposal-2'}, format='json',
        ).status_code, 409)
        listing = self.finance_client.get(approval_url)
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.data['data']['total'], 1)
        with store_context(store):
            counts_after = {
                'orders': Order.objects.count(),
                'order_providers': OrderProvider.objects.count(),
                'transactions': Transaction.objects.count(),
                'wallets': Wallet.objects.count(),
                'cards': BossCard.objects.count(),
                'withdrawals': WithdrawRequest.objects.count(),
            }
        self.assertEqual(counts_after, counts_before)
        self.assertTrue(provider_order.pk and boss_order.pk)
