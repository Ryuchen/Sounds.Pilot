"""Simplified closure withdrawal rules: allowed before finalization, blocked by open refund freezes."""
from datetime import datetime, timezone as datetime_timezone
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from engagement.models import MemberProfile, PointFundingLot
from wallet.models import Transaction, Wallet

from .closure import read_platform_closure
from .closure_clock import CLOCK_SOURCE, ControlClockEvidence
from .context import resolve_store, store_context
from .models import (
    PlatformAccount, PlatformRoleGrant, Store, StoreClosureFinalization, StoreClosureWithdrawal,
)
from .platform_auth import issue_tokens


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class StoreClosureWithdrawalTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True

    def setUp(self):
        self.first = resolve_store()
        self.first.status = Store.Status.ACTIVE
        self.first.save(update_fields=['status', 'updated_at'])
        self.super = PlatformAccount.objects.create(
            username='withdraw-super', phone='13800008101', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.super, role='SUPER_ADMIN', scope_slug='*')
        self.finance = PlatformAccount.objects.create(
            username='withdraw-finance', phone='13800008102', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug='*')
        self.start_seq = 0
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)
        from django.utils import timezone as dj_timezone
        patcher = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            dj_timezone.now(), CLOCK_SOURCE, 'mysql-test:default',
        ))
        patcher.start()
        self.addCleanup(patcher.stop)

    def client_for(self, actor):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def url(self, suffix=''):
        return f'/api/admin/platform/store-management/{self.first.pk}/closure{suffix}'

    def start(self, client=None, notice_days=0, request_id=None):
        self.start_seq = getattr(self, 'start_seq', 0) + 1
        return (client or self.client_for(self.super)).post(self.url(), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': '停业测试',
            'client_request_id': request_id or f'w-start-{getattr(self, "start_seq", 0)}-{notice_days}', 'notice_days': notice_days,
        }, format='json')

    def withdraw(self, client=None, request_id='w-withdraw-1', reason='暂缓停业'):
        return (client or self.client_for(self.super)).post(self.url('/withdraw'), {
            'reason': reason, 'client_request_id': request_id,
        }, format='json')

    def test_withdraw_in_settlement_pending_restores_business_and_hides_notice(self):
        self.assertEqual(self.start().status_code, 201)
        self.assertEqual(read_platform_closure(self.first)['status'], 'SETTLEMENT_PENDING')
        done = self.withdraw()
        self.assertEqual(done.status_code, 201, done.content)
        self.assertEqual(read_platform_closure(self.first)['status'], 'WITHDRAWN')
        self.assertTrue(read_platform_closure(self.first)['new_activity_allowed'])
        public = APIClient(HTTP_HOST='sl.esports.club').get('/api/stores/closure/')
        self.assertEqual(public.data['data'], {'status': 'NOT_STARTED', 'announcement_visible': False})
        replay = self.withdraw()
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.data['data']['replayed'])
        conflict = self.withdraw(reason='不同撤回原因')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.assertEqual(StoreClosureWithdrawal.objects.count(), 1)
        again = self.start(request_id='w-after-withdraw')
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.data['errorCode'], 'CLOSURE_ALREADY_WITHDRAWN')

    def test_withdraw_in_notice_active_allowed_and_idempotent(self):
        self.assertEqual(self.start(notice_days=10).status_code, 201)
        self.assertEqual(read_platform_closure(self.first)['status'], 'NOTICE_ACTIVE')
        first = self.withdraw(request_id='w-notice-active')
        self.assertEqual(first.status_code, 201, first.content)
        row = StoreClosureWithdrawal.objects.get()
        row.reason = '篡改'
        with self.assertRaises(DjangoValidationError):
            row.save()
        other = self.withdraw(request_id='w-notice-active-2')
        self.assertEqual(other.status_code, 200)
        self.assertTrue(other.data['data']['already_withdrawn'])
        self.assertEqual(StoreClosureWithdrawal.objects.count(), 1)

    def test_open_refund_freeze_auto_released_on_withdraw(self):
        with store_context(self.first):
            boss = ClubAccount.objects.create_account(
                username='withdraw-boss', account_type='BOSS', account_no='PILOTW1001',
            )
            MemberProfile.objects.create(account=boss, points_balance=0)
            wallet, _ = Wallet.objects.get_or_create(account=boss)
            from wallet.models import RechargeRecord
            import hashlib
            rec = RechargeRecord.objects.create(
                account=boss, account_business_cycle=boss.business_cycle,
                amount=5000, gift_amount=0, trade_no='w-recharge-1',
                receipt_key=hashlib.sha256(b'w-recharge-1').hexdigest(),
                proof_image='recharges/w-proof.jpg',
                bonus_snapshot={'amount': 5000, 'gift_amount': 0, 'remaining': 5000, 'matches': [],
                                'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT'},
            )
            record_tx = Transaction.objects.create(
                wallet=wallet, tx_type='TOPUP', amount=5000, status='SUCCESS',
                balance_before=0, balance_after=5000,
            )
            rec.recharge_tx = record_tx
            rec.save(update_fields=['recharge_tx'])
            wallet.balance = 5000
            wallet.total_recharge = 5000
            wallet.save(update_fields=['balance', 'total_recharge'])
            PointFundingLot.objects.create(
                account=boss, source_key=f'recharge:{rec.pk}', kind='RECHARGE',
                remaining=5000, gift_remaining=0,
            )
        self.assertEqual(self.start().status_code, 201)
        prepared = self.client_for(self.super).post(
            f'/api/admin/platform/store-management/{self.first.pk}/closure/returns/prepare',
            {'account_id': boss.pk, 'business_cycle': boss.business_cycle,
             'expected_wallet_units': 5000, 'expected_principal_units': 5000,
             'client_request_id': 'w-freeze-prepare'},
            format='json',
        )
        with store_context(self.first):
            from wallet.closure_returns import closure_return_row
            debug_row = closure_return_row(boss)
        self.assertEqual(prepared.status_code, 201, f"{prepared.content} row={debug_row}")
        case_id = prepared.data['data']['case_id']
        done = self.withdraw()
        self.assertEqual(done.status_code, 201, done.content)
        with store_context(self.first):
            wallet = Wallet.objects.get(account=boss)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (5000, 0))
            from wallet.models import ClosureReturnCase
            self.assertEqual(ClosureReturnCase.objects.get(pk=case_id).status, 'RELEASED')
        self.assertEqual(read_platform_closure(self.first)['status'], 'WITHDRAWN')

    def test_withdraw_after_finalization_rejected_and_permissions_enforced(self):
        self.assertEqual(self.withdraw(client=self.client_for(self.finance)).status_code, 403)
        self.assertEqual(self.withdraw().status_code, 409)
        self.assertEqual(self.start().status_code, 201)
        self.assertEqual(self.withdraw(client=self.client_for(self.finance)).status_code, 403)
        with store_context(self.first):
            notice = self.first.closure_notice
        StoreClosureFinalization.objects.create(
            store=self.first, notice=notice, finalized_at=self.now,
            clock_source=CLOCK_SOURCE, clock_identity='mysql-test:default',
            snapshot_sha256='0' * 64, snapshot={}, client_request_id='wf-test',
            request_fingerprint='1' * 64, actor=self.super, reason='测试完成停业',
        )
        self.first.status = Store.Status.DISABLED
        self.first.save(update_fields=['status'])
        blocked = self.withdraw(request_id='w-after-final')
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.data['errorCode'], 'CLOSURE_ALREADY_FINALIZED')
