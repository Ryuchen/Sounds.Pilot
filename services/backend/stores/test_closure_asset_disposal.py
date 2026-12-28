"""One-click non-cash cleanup endpoint and automatic cleanup during finalization."""
import hashlib

from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from engagement.models import MemberBenefitGrant, MemberProfile, PointFundingLot, PointLedger
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens
from users.models import BossType
from wallet.closure_asset_models import StoreClosureAssetDisposal, StoreClosureBenefitGrantDisposal
from wallet.models import RechargeRecord, Transaction, Wallet


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan', 'testserver': 'shenglang',
    },
)
class NonCashCleanupTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True

    def setUp(self):
        self.store = resolve_store()
        self.store.status = Store.Status.ACTIVE
        self.store.save(update_fields=['status', 'updated_at'])
        self.actor = PlatformAccount.objects.create(
            username='noncash-super', phone='13800008301', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=self.actor, role='SUPER_ADMIN', scope_slug='*')
        token, _ = issue_tokens(self.actor, 'SMS', self.actor.phone)
        self.client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def url(self, suffix):
        return f'/api/admin/platform/store-management/{self.store.pk}/closure{suffix}'

    def boss_with_gift_and_points(self, principal=0, gift=300, points=400):
        with store_context(self.store):
            boss = ClubAccount.objects.create_account(
                username='nc-clean-boss', account_type='BOSS', account_no='PILOTNC99',
            )
            MemberProfile.objects.get_or_create(account=boss, defaults={'points_balance': 0})
            wallet, _ = Wallet.objects.get_or_create(account=boss)
            record = RechargeRecord.objects.create(
                account=boss, account_business_cycle=boss.business_cycle,
                amount=principal, gift_amount=gift, trade_no='nc-clean-recharge-1',
                receipt_key=hashlib.sha256(b'nc-clean-recharge-1').hexdigest(),
                proof_image='recharges/nc-proof.jpg',
                bonus_snapshot={'amount': principal, 'gift_amount': gift,
                                'remaining': 0 if gift else principal,
                                'matches': ([{'id': 1, 'amount': principal, 'gift_amount': gift,
                                              'count': 1, 'gift_total': gift}] if gift else []),
                                'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT'},
            )
            before = wallet.balance
            tx = Transaction.objects.create(
                wallet=wallet, tx_type='TOPUP', amount=principal, status='SUCCESS',
                balance_before=before, balance_after=before + principal,
            )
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
            profile = MemberProfile.objects.get(account=boss)
            if points:
                from engagement.services import change_points
                change_points(profile, points, f'nc-init-points-{boss.pk}', 'CLOSURE_ASSET_DISPOSAL', '测试初始积分发放')
            return boss

    def start_closure(self):
        resp = self.client.post(self.url(''), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': '非现金清理测试',
            'client_request_id': 'noncash-start-1',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_clear_noncash_endpoint_requires_closure_and_is_idempotent(self):
        boss = self.boss_with_gift_and_points(principal=200, gift=300, points=400)
        outside = self.client.post(self.url('/clear-noncash'), {
            'reason': '清理非现金', 'client_request_id': 'nc-outside',
        }, format='json')
        self.assertEqual(outside.status_code, 409, outside.content)
        self.assertEqual(outside.data['errorCode'], 'CLOSURE_NOT_IN_CLOSURE')
        self.start_closure()
        first = self.client.post(self.url('/clear-noncash'), {
            'reason': '清理非现金', 'client_request_id': 'nc-run-1',
        }, format='json')
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.data['data']['accounts_cleared'], 1)
        with store_context(self.store):
            wallet = Wallet.objects.get(account=boss)
            self.assertEqual(wallet.balance, 200)
            self.assertEqual(MemberProfile.objects.get(account=boss).points_balance, 0)
            lot = PointFundingLot.objects.get(account=boss)
            self.assertEqual((lot.remaining, lot.gift_remaining), (200, 0))
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='ADJUST').count(), 1)
            self.assertTrue(PointLedger.objects.filter(account=boss).exists())
            disposals = StoreClosureAssetDisposal.objects.count()
        second = self.client.post(self.url('/clear-noncash'), {
            'reason': '重复清理', 'client_request_id': 'nc-run-2',
        }, format='json')
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.data['data']['accounts_cleared'], 0)
        with store_context(self.store):
            self.assertEqual(StoreClosureAssetDisposal.objects.count(), disposals)

    def test_benefit_grants_written_off_automatically_and_in_finalize(self):
        boss = self.boss_with_gift_and_points(principal=1000, gift=200, points=0)
        with store_context(self.store):
            boss_type = BossType.objects.create(name='非现金测试会员', discount_rate=100)
            from engagement.models import VipTier
            tier = VipTier.objects.create(
                boss_type=boss_type, level=77, recharge_threshold=1000, benefits={},
            )
            MemberBenefitGrant.objects.create(
                account=boss, tier=tier, event_key='nc-grant-event-1', name='赠礼权益', kind='GIFT', quantity=1,
            )
        self.start_closure()
        # Refund principal in one step, leaving only non-cash balances and the benefit grant.
        paid = self.client.post(self.url('/refunds/confirm-offline'), {
            'account_id': boss.pk, 'external_reference': 'BANK-NC-GRANT-1',
            'client_request_id': 'nc-principal-pay',
        }, format='json')
        self.assertEqual(paid.status_code, 200, paid.content)
        done = self.client.post(self.url('/finalize'), {
            'reason': '完成停业并自动清理非现金', 'client_request_id': 'nc-auto-finalize',
        }, format='json')
        self.assertEqual(done.status_code, 201, done.content)
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(account=boss).balance, 0)
            disposal = StoreClosureBenefitGrantDisposal.objects.get()
            self.assertEqual(disposal.action, 'WRITE_OFF')
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.DISABLED)
