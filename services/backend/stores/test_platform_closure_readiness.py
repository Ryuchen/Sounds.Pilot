"""Simplified closure checklist endpoint and non-cash auto-clear eligibility."""
import hashlib

from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from engagement.models import MemberProfile, PointFundingLot
from stores.context import resolve_store, store_context
from stores.models import (
    PlatformAccount, PlatformRoleGrant, Store, StoreClosureFinalization,
)
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store
from wallet.models import RechargeRecord, Transaction, Wallet


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan', 'testserver': 'shenglang',
    },
)
class SimplifiedClosureReadinessTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True

    def setUp(self):
        self.first = resolve_store()
        self.first.status = Store.Status.ACTIVE
        self.first.save(update_fields=['status', 'updated_at'])
        self.second = xinan_store()
        self.super = PlatformAccount.objects.create(
            username='simple-ready-super', phone='13800008201', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.super, role='SUPER_ADMIN', scope_slug='*')
        self.finance = PlatformAccount.objects.create(
            username='simple-ready-finance', phone='13800008202', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug='*')
        self.viewer = PlatformAccount.objects.create(
            username='simple-ready-viewer', phone='13800008203', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.viewer, role='ORDER_VIEWER', scope_slug='*')
        self.scoped_other = PlatformAccount.objects.create(
            username='simple-ready-other', phone='13800008204', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.scoped_other, role='FINANCE', scope_slug=self.second.slug)
        self.client = self.client_for(self.super)
        self.seq = 0

    def client_for(self, actor, host='admin.esports.club'):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def url(self, store=None, suffix='/settlement-readiness'):
        return f'/api/admin/platform/store-management/{(store or self.first).pk}/closure{suffix}'

    def boss_with_balance(self, store, principal=0, gift=0, pk=None):
        with store_context(store):
            account = ClubAccount.objects.create_account(
                id=pk, username=f'ready-boss-{self.seq}', account_type='BOSS',
                account_no=f'PILOTR{self.seq:06d}',
            )
            MemberProfile.objects.get_or_create(account=account, defaults={'points_balance': 0})
            Wallet.objects.get_or_create(account=account)
            self.seq += 1
            if principal or gift:
                self.credit_recharge(account, principal, gift)
            return account

    def credit_recharge(self, account, amount, gift):
        wallet, _ = Wallet.objects.get_or_create(account=account)
        self.seq += 1
        trade_no = f'ready-recharge-{self.seq}'
        record = RechargeRecord.objects.create(
            account=account, account_business_cycle=account.business_cycle,
            amount=amount, gift_amount=gift, trade_no=trade_no,
            receipt_key=hashlib.sha256(trade_no.encode()).hexdigest(),
            proof_image='recharges/ready-proof.jpg',
            bonus_snapshot={'amount': amount, 'gift_amount': gift, 'remaining': 0 if gift else amount,
                            'matches': ([{'id': 1, 'amount': amount, 'gift_amount': gift,
                                          'count': 1, 'gift_total': gift}] if gift else []),
                            'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT'},
        )
        recharge_tx = Transaction.objects.create(
            wallet=wallet, tx_type='TOPUP', amount=amount, status='SUCCESS',
            balance_before=wallet.balance, balance_after=wallet.balance + amount,
        ) if amount else None
        gift_tx = Transaction.objects.create(
            wallet=wallet, tx_type='GIFT', amount=gift, status='SUCCESS',
            balance_before=wallet.balance + amount, balance_after=wallet.balance + amount + gift,
        ) if gift else None
        record.recharge_tx, record.gift_tx = recharge_tx, gift_tx
        record.save(update_fields=['recharge_tx', 'gift_tx'])
        wallet.balance += amount + gift
        wallet.total_recharge += amount
        wallet.total_gift += gift
        wallet.save(update_fields=['balance', 'total_recharge', 'total_gift'])
        return PointFundingLot.objects.create(
            account=account, source_key=f'recharge:{record.pk}', kind='RECHARGE',
            remaining=amount + gift, gift_remaining=gift,
        )

    def test_permissions_host_scope_and_query_param_guard(self):
        self.boss_with_balance(self.first)
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(self.url()).status_code, 401)
        self.assertEqual(self.client_for(self.finance).get(self.url()).status_code, 200)
        self.assertEqual(self.client_for(self.viewer).get(self.url()).status_code, 403)
        self.assertEqual(self.client_for(self.scoped_other).get(self.url()).status_code, 403)
        self.assertEqual(self.client_for(self.super, host='sl.esports.club').get(self.url()).status_code, 403)
        self.assertIn(self.client.get(self.url(self.second) + '?store=xinan').status_code, (400, 403))
        self.assertEqual(self.client.get(self.url(self.second)).status_code, 200)

    def test_zero_balance_store_is_clear_and_no_store_is_not_required_first(self):
        self.boss_with_balance(self.first)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.data['data']
        self.assertTrue(data['can_finalize'], data)
        self.assertEqual(data['status'], 'CLEAR')
        self.assertEqual(data['total_blockers'], 0)
        self.assertEqual(data['noncash']['pending_accounts'], 0)
        # Checklist endpoint also works before closure starts as a preflight preview.
        self.assertEqual(self.client.get(self.url(self.second)).status_code, 200)

    def test_noncash_balance_reported_but_not_blocking_while_principal_blocks(self):
        with store_context(self.first):
            boss = ClubAccount.objects.create_account(
                username='nc-boss', account_type='BOSS', account_no='PILOTNC01',
            )
            MemberProfile.objects.get_or_create(account=boss, defaults={'points_balance': 0})
            self.credit_recharge(boss, 1000, 300)
        self.start_closure()
        data = self.client.get(self.url()).data['data']
        self.assertFalse(data['can_finalize'])
        self.assertEqual(data['noncash']['accounts_with_gift_or_compensation'], 1)
        self.assertEqual(next(i for i in data['items'] if i['code'] == 'PRINCIPAL_REFUNDS')['count'], 1)

        paid = self.client.post(self.url(suffix='/refunds/confirm-offline'), {
            'account_id': boss.pk, 'external_reference': 'BANK-READY-NC-1',
            'client_request_id': 'ready-nc-refund-1',
        }, format='json')
        self.assertEqual(paid.status_code, 200, paid.content)
        after = self.client.get(self.url()).data['data']
        self.assertTrue(after['can_finalize'], after)
        self.assertEqual(after['noncash']['accounts_with_gift_or_compensation'], 1)

    def start_closure(self):
        response = self.client.post(self.url(suffix=''), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': '就绪检查停业',
            'client_request_id': f'ready-start-{self.first.slug}',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def test_open_order_blocks_finalize_and_removed_routes_return_404(self):
        with store_context(self.first):
            from orders.models import Order, ServiceItem
            boss = ClubAccount.objects.create_account(
                username='order-block-boss', account_type='BOSS', account_no='PILOTOB01',
            )
            MemberProfile.objects.get_or_create(account=boss, defaults={'points_balance': 0})
            Wallet.objects.get_or_create(account=boss)
            service = ServiceItem.objects.create(name='闭店阻断测试服务', price=1000)
            order = Order.objects.create(
                customer_account=boss, service=service, amount=1000, original_amount=1000,
                order_no='READY-BLOCK-ORDER-1', status=Order.Status.PENDING,
            )
        self.start_closure()
        blocked = self.client.get(self.url()).data['data']
        self.assertFalse(blocked['can_finalize'])
        self.assertGreaterEqual(next(i for i in blocked['items'] if i['code'] == 'ORDERS_RESERVATIONS')['count'], 1)
        rejected = self.client.post(self.url(suffix='/finalize'), {
            'reason': '不应放行', 'client_request_id': 'ready-block-finalize',
        }, format='json')
        self.assertEqual(rejected.status_code, 409, rejected.content)
        self.assertEqual(rejected.data['errorCode'], 'CLOSURE_NOT_READY')
        with store_context(self.first):
            Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        cleared = self.client.get(self.url()).data['data']
        self.assertTrue(cleared['can_finalize'], cleared)
        for retired in ('/closure/asset-disposals/dispose', '/closure/closure-history/grants', '/closure/closure-history/overview'):
            self.assertEqual(self.client.get(
                f'/api/admin/platform/store-management/{self.first.pk}{retired}',
            ).status_code, 404, retired)

    def test_finalized_store_returns_finalized_and_not_can_finalize(self):
        self.boss_with_balance(self.first)
        self.start_closure()
        done = self.client.post(self.url(suffix='/finalize'), {
            'reason': '结清完成', 'client_request_id': 'ready-final-1',
        }, format='json')
        self.assertEqual(done.status_code, 201, done.content)
        self.assertEqual(done.data['data']['status'], 'FINALIZED')
        self.assertNotIn('self_service_expires_at', done.data['data'])
        data = self.client.get(self.url()).data['data']
        self.assertEqual(data['status'], 'FINALIZED')
        self.assertFalse(data['can_finalize'])
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, Store.Status.DISABLED)
        self.assertEqual(StoreClosureFinalization.objects.filter(store=self.first).count(), 1)
