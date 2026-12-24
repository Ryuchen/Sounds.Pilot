"""Two-store POST /api/orders/create/ idempotency & resolve tests (Pilot #51).

Verifies:
- Same client_request_id + same payload after success -> 409 FUND_ALREADY_PROCESSED
  with fundResult matching original receipt (no duplicate order or debit).
- Same client_request_id + different payload -> 409 REQUEST_ID_CONFLICT.
- POST /api/orders/create/resolve/:
  - unused key -> 200 SEALED, subsequent create -> 409 FUND_REQUEST_SEALED.
  - committed key -> 200 COMMITTED with original fundResult.
- Cross-store idempotency independence: identical client_request_id in
  shenglang and xinan succeeds independently without cross-store conflict.

Contract reference: docs/development/33-试用主流程最小接口契约.md (locked v2).
"""
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.tests.factories import make_service, make_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from wallet.models import IdempotencyKey, Transaction
from wallet.services import get_wallet

STORE_HOSTS = {
    'shenglang': 'sl.esports.club',
    'xinan': 'xa.esports.club',
}


@override_settings(
    LOGIN_OTP_REQUIRED=False,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_DATABASE_ALIASES=('store_b',),
    KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class TrialOrderCreateIdempotencyTwoStoreTest(TestCase):
    """Order creation idempotency replay/conflict/resolve across two isolated stores."""

    databases = {'default', 'store_b'}

    def setUp(self):
        self.shenglang = resolve_store()
        self.xinan = xinan_store()
        for name in (
            '_schedule_auto_cancel',
            'enqueue_kook_dispatch',
            'enqueue_wecom_dispatch',
            'notify_order_update',
            '_push_message_safe',
        ):
            self.enterContext(patch(f'orders.views.{name}'))

    def _seed_store(self, store, *, service_name, price=1_000, balance=5_000):
        with store_context(store):
            ClubOperationConfig.objects.get_or_create(pk=1)
            buyer = make_user(phone='13800008888' if store.slug == 'shenglang' else '13900008888')
            account = get_or_create_account_for_legacy_user(buyer)
            wallet = get_wallet(account=account, user=buyer)
            wallet.balance = balance
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(
                account=account,
                kind='PREPAID',
                source_key=f'idem-{store.slug}-funds',
                remaining=balance,
            )
            service = make_service(name=service_name, price=price)
            token = issue_account_tokens(account)[0]
            client = APIClient(
                HTTP_HOST=STORE_HOSTS[store.slug],
                HTTP_X_STORE_SLUG=store.slug,
                HTTP_AUTHORIZATION='Bearer ' + token,
            )
            return {
                'store': store,
                'account': account,
                'wallet': wallet,
                'service': service,
                'client': client,
                'price': price,
                'initial_balance': balance,
            }

    def test_create_replay_and_conflict_matrix_both_stores(self):
        """Replay returns 409 FUND_ALREADY_PROCESSED; payload mismatch returns 409 REQUEST_ID_CONFLICT."""
        for store, svc_name in ((self.shenglang, '幂等服务-声浪'), (self.xinan, '幂等服务-兴安')):
            with self.subTest(store=store.slug):
                seeded = self._seed_store(store, service_name=svc_name)
                client = seeded['client']
                payload = {
                    'client_request_id': f'idem-create-{store.slug}',
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': seeded['price'],
                    'coin_units_per_coin': 10,
                }

                first = client.post('/api/orders/create/', payload, format='json')
                self.assertEqual(first.status_code, 200, first.content)
                self.assertEqual(first.get('Cache-Control'), 'no-store')
                self.assertEqual(first.get('Pragma'), 'no-cache')
                self.assertEqual(first.data['code'], 0)
                self.assertEqual(first.data['data']['status'], Order.Status.PENDING)
                self.assertEqual(first.data['data']['payment_status'], Order.PaymentStatus.PAID)

                replay = client.post('/api/orders/create/', payload, format='json')
                self.assertEqual(replay.status_code, 409, replay.content)
                self.assertEqual(replay.data['code'], 409)
                self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED')
                self.assertEqual(replay.data['fundResult'], first.data)

                conflict = client.post(
                    '/api/orders/create/',
                    {**payload, 'remark': 'tampered-payload'},
                    format='json',
                )
                self.assertEqual(conflict.status_code, 409, conflict.content)
                self.assertEqual(conflict.data['code'], 409)
                self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')

                with store_context(store):
                    self.assertEqual(Order.objects.count(), 1)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 1)
                    self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 1)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'] - seeded['price'])

    def test_create_resolve_sealed_and_committed_both_stores(self):
        """Resolve seals unused key (blocking create with FUND_REQUEST_SEALED) and returns COMMITTED receipt."""
        for store, svc_name in ((self.shenglang, '核对服务-声浪'), (self.xinan, '核对服务-兴安')):
            with self.subTest(store=store.slug):
                seeded = self._seed_store(store, service_name=svc_name)
                client = seeded['client']

                # 1. Unused key -> SEALED -> subsequent create -> 409 FUND_REQUEST_SEALED
                sealed_id = f'resolve-unused-{store.slug}'
                sealed_payload = {
                    'client_request_id': sealed_id,
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': seeded['price'],
                    'coin_units_per_coin': 10,
                }
                seal_resp = client.post(
                    '/api/orders/create/resolve/',
                    {'client_request_id': sealed_id, 'payload': sealed_payload},
                    format='json',
                )
                self.assertEqual(seal_resp.status_code, 200, seal_resp.content)
                self.assertEqual(seal_resp.data['code'], 0)
                self.assertEqual(seal_resp.data['data'], {'status': 'SEALED'})

                blocked_create = client.post('/api/orders/create/', sealed_payload, format='json')
                self.assertEqual(blocked_create.status_code, 409, blocked_create.content)
                self.assertEqual(blocked_create.data['code'], 409)
                self.assertEqual(blocked_create.data['errorCode'], 'FUND_REQUEST_SEALED')

                # Mismatched payload on sealed key -> 409 REQUEST_ID_CONFLICT
                sealed_conflict = client.post(
                    '/api/orders/create/',
                    {**sealed_payload, 'remark': 'changed-after-seal'},
                    format='json',
                )
                self.assertEqual(sealed_conflict.status_code, 409, sealed_conflict.content)
                self.assertEqual(sealed_conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')

                with store_context(store):
                    self.assertEqual(Order.objects.count(), 0)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 0)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'])

                # 2. Committed key -> COMMITTED with original fundResult
                committed_id = f'resolve-committed-{store.slug}'
                committed_payload = {
                    'client_request_id': committed_id,
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': seeded['price'],
                    'coin_units_per_coin': 10,
                }
                created = client.post('/api/orders/create/', committed_payload, format='json')
                self.assertEqual(created.status_code, 200, created.content)
                self.assertEqual(created.data['code'], 0)

                resolved = client.post(
                    '/api/orders/create/resolve/',
                    {'client_request_id': committed_id, 'payload': committed_payload},
                    format='json',
                )
                self.assertEqual(resolved.status_code, 200, resolved.content)
                self.assertEqual(resolved.get('Cache-Control'), 'no-store')
                self.assertEqual(resolved.get('Pragma'), 'no-cache')
                self.assertEqual(resolved.data['code'], 0)
                self.assertEqual(resolved.data['data']['status'], 'COMMITTED')
                self.assertEqual(resolved.data['data']['fundResult'], created.data)

                with store_context(store):
                    self.assertEqual(Order.objects.count(), 1)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 1)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'] - seeded['price'])

    def test_cross_store_idempotency_independence(self):
        """Using the same client_request_id in shenglang and xinan succeeds independently."""
        shared_request_id = 'trial-shared-client-request-id'
        receipts = {}

        for store, svc_name in ((self.shenglang, '共享单号-声浪'), (self.xinan, '共享单号-兴安')):
            with self.subTest(store=store.slug):
                seeded = self._seed_store(store, service_name=svc_name)
                payload = {
                    'client_request_id': shared_request_id,
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': seeded['price'],
                    'coin_units_per_coin': 10,
                }
                create_resp = seeded['client'].post('/api/orders/create/', payload, format='json')
                self.assertEqual(create_resp.status_code, 200, create_resp.content)
                self.assertEqual(create_resp.data['code'], 0)
                self.assertEqual(create_resp.data['data']['status'], Order.Status.PENDING)
                self.assertEqual(create_resp.data['data']['payment_status'], Order.PaymentStatus.PAID)
                self.assertEqual(create_resp['X-Store-Slug'], store.slug)

                resolve_resp = seeded['client'].post(
                    '/api/orders/create/resolve/',
                    {'client_request_id': shared_request_id, 'payload': payload},
                    format='json',
                )
                self.assertEqual(resolve_resp.status_code, 200, resolve_resp.content)
                self.assertEqual(resolve_resp.data['data']['status'], 'COMMITTED')
                self.assertEqual(resolve_resp.data['data']['fundResult'], create_resp.data)
                receipts[store.slug] = create_resp.data['data']['order_no']

                with store_context(store):
                    self.assertEqual(
                        IdempotencyKey.objects.filter(
                            request_id=shared_request_id,
                            scope='order.create',
                        ).count(),
                        1,
                    )
                    self.assertEqual(Order.objects.count(), 1)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 1)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'] - seeded['price'])

        self.assertNotEqual(receipts['shenglang'], receipts['xinan'])
