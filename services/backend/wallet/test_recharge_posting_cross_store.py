"""双店充值与下单隔离验收（C1/C4/D5b）。

C1 双店下单 happy path：两店各自下单 200 PAID，Transaction PAY、余额扣减、
   IdempotencyKey 只落在各自门店库。
C4 双店幂等独立：同一 client_request_id 分别提交两店，各店独立生成
   IdempotencyKey + Order，零跨店写入。
D5b 充值写入门控暂停后重放：充值成功后 admit_wallet_write 抛
   WalletBookWritePaused，同请求重放返回 200 code 0 data.replayed=True，
   RechargeRecord 仍为 1，余额不变。
"""
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from wallet.book_write_gate import WalletBookWritePaused
from wallet.models import IdempotencyKey, RechargeRecord, Transaction
from wallet.services import get_wallet

GATES = dict(
    LOGIN_OTP_REQUIRED=False,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_DATABASE_ALIASES=('store_b',),
    KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_RECHARGE_PROOF=True,
)

HOSTS = {'shenglang': 'sl.esports.club', 'xinan': 'xa.esports.club'}


def _seed_store(store, *, service_name):
    """建店：买家 BOSS 账号 + 钱包 + 充值批次 + 陪玩 + 服务 + 运营配置。"""
    with store_context(store):
        ClubOperationConfig.objects.get_or_create(pk=1)
        buyer = make_user()
        account = get_or_create_account_for_legacy_user(buyer)
        wallet = get_wallet(account=account, user=buyer)
        wallet.balance = 3_000
        wallet.save(update_fields=['balance'])
        PointFundingLot.objects.create(
            account=account, kind='PREPAID',
            source_key=f'c1-{store.slug}-funds', remaining=3_000,
        )
        player = make_provider(deposit_mode='CASH', deposit_paid=40_000)
        provider = get_or_create_account_for_legacy_user(player)
        profile = player.escort_profile
        profile.account = provider
        profile.save(update_fields=['account'])
        service = make_service(name=service_name, price=1_000)
        token = issue_account_tokens(account)[0]
        return account, service, provider, token


def _order_client(store, token):
    return APIClient(HTTP_HOST=HOSTS[store.slug],
                     HTTP_AUTHORIZATION='Bearer ' + token)


def _envelope(response):
    """admin host 返回 plain JsonResponse，无 .data。"""
    try:
        return response.data
    except AttributeError:
        import json
        return json.loads(response.content)


def _staff_client(store):
    """建店员账号并返回 admin host APIClient。"""
    with store_context(store):
        staff = make_console_user(['wallet:recharge'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        token = issue_account_tokens(account)[0]
    return APIClient(HTTP_HOST='admin.esports.club',
                     HTTP_AUTHORIZATION='Bearer ' + token)


@override_settings(**GATES)
class CrossStoreRechargePostingTest(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.first = resolve_store()
        self.second = xinan_store()
        self.enterContext(patch('orders.views._schedule_auto_cancel'))
        self.enterContext(patch('orders.views.enqueue_kook_dispatch'))
        self.enterContext(patch('orders.views.enqueue_wecom_dispatch'))
        self.enterContext(patch('orders.views.notify_order_update'))
        self.enterContext(patch('orders.views._push_message_safe'))

    # ------------------------------------------------------------------ C1

    def test_c1_dual_store_order_create_happy_path(self):
        """两店各自下单 200 PAID，Transaction PAY、余额、IdempotencyKey 只在本店。"""
        for store, svc_name in ((self.first, 'c1-svc-sl'), (self.second, 'c1-svc-xa')):
            with self.subTest(store=store.slug), store_context(store):
                account, service, provider, token = _seed_store(store, service_name=svc_name)
                client = _order_client(store, token)
                response = client.post('/api/orders/create/', {
                    'client_request_id': f'c1-key-{store.slug}',
                    'service_id': service.pk,
                    'provider_id': provider.pk,
                    'expected_amount': 1_000,
                    'coin_units_per_coin': 10,
                }, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                body = response.data
                self.assertEqual(body['code'], 0)
                self.assertEqual(body['data']['payment_status'], 'PAID')
                # Transaction PAY 在本店
                txs = list(Transaction.objects.filter(tx_type='PAY')
                           .values_list('amount', 'balance_before', 'balance_after'))
                self.assertEqual(txs, [(-1_000, 3_000, 2_000)])
                # 余额扣减
                wallet = get_wallet(account=account)
                self.assertEqual(wallet.balance, 2_000)
                # IdempotencyKey 在本店
                self.assertTrue(
                    IdempotencyKey.objects.filter(request_id=f'c1-key-{store.slug}').exists())
                # Order 在本店（IdempotencyKey 已证明写入，Order 计数即可）
                self.assertEqual(Order.objects.count(), 1)

    # ------------------------------------------------------------------ C4

    def test_c4_dual_store_idempotency_independence(self):
        """同一 client_request_id 提交两店，各店独立生成 IdempotencyKey + Order。"""
        shared_key = 'c4-shared-key'
        for store, svc_name in ((self.first, 'c4-svc-sl'), (self.second, 'c4-svc-xa')):
            with self.subTest(store=store.slug), store_context(store):
                account, service, provider, token = _seed_store(store, service_name=svc_name)
                client = _order_client(store, token)
                response = client.post('/api/orders/create/', {
                    'client_request_id': shared_key,
                    'service_id': service.pk,
                    'provider_id': provider.pk,
                    'expected_amount': 1_000,
                    'coin_units_per_coin': 10,
                }, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                body = response.data
                self.assertEqual(body['code'], 0)
                self.assertEqual(body['data']['payment_status'], 'PAID')
                # 每店各有 1 条 IdempotencyKey
                self.assertEqual(
                    IdempotencyKey.objects.filter(request_id=shared_key).count(), 1)
                # 每店各有 1 条 Order
                self.assertEqual(Order.objects.count(), 1)
                # 每店各有 1 条 Transaction PAY
                self.assertEqual(
                    Transaction.objects.filter(tx_type='PAY').count(), 1)

    # ------------------------------------------------------------------ D5b

    def test_d5b_recharge_replay_after_write_gate_pause(self):
        """充值成功后门控暂停，同请求重放返回 200 replayed=True，记录不重复。"""
        media = self.enterContext(TemporaryDirectory(prefix='pilot-d5b-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))

        for store, amount in ((self.first, 12_000), (self.second, 24_000)):
            with self.subTest(store=store.slug), store_context(store):
                # 建买家 BOSS 账号
                buyer = get_or_create_account_for_legacy_user(make_user())
                buyer_id = buyer.pk
                # 建店员客户端
                client = _staff_client(store)
                # 第一次充值
                first = client.post('/api/admin/wallets/recharge/', {
                    'account_id': buyer_id,
                    'amount': amount,
                    'trade_no': f'd5b-{store.slug}',
                    'client_request_id': f'd5b-key-{store.slug}',
                    'proof_image': screenshot(),
                }, format='multipart')
                self.assertEqual(first.status_code, 200, first.content)
                first_body = _envelope(first)
                self.assertEqual(first_body['code'], 0)
                record_id = first_body['data']['record']
                # 余额已入账
                wallet = get_wallet(account_id=buyer_id)
                self.assertEqual(wallet.balance, amount)
                self.assertEqual(RechargeRecord.objects.count(), 1)

                # 门控暂停：admit_wallet_write 抛 WalletBookWritePaused
                with patch('console.views_wallet.admit_wallet_write',
                           side_effect=WalletBookWritePaused):
                    replay = client.post('/api/admin/wallets/recharge/', {
                        'account_id': buyer_id,
                        'amount': amount,
                        'trade_no': f'd5b-{store.slug}',
                        'client_request_id': f'd5b-key-{store.slug}',
                        'proof_image': screenshot(),
                    }, format='multipart')
                # 重放：200 code 0 replayed=True
                self.assertEqual(replay.status_code, 200, replay.content)
                replay_body = _envelope(replay)
                self.assertEqual(replay_body['code'], 0)
                self.assertTrue(replay_body['data']['replayed'])
                self.assertEqual(replay_body['data']['record'], record_id)
                # 记录不重复
                self.assertEqual(RechargeRecord.objects.count(), 1)
                # 余额不变
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, amount)
