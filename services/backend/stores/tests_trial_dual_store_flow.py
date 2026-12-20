"""Dual-store Boss trial order and store-local visibility tests (Pilot #51).

Verifies per-store positive flow (password-login with SMS challenge,
stores/current, orders/quote, orders/create, orders list & detail) for both
`shenglang` (default / sl.esports.club) and `xinan` (store_b / xa.esports.club),
and bidirectional cross-store rejection (401 + zero state change) on read and
write endpoints.

Contract reference: docs/development/33-试用主流程最小接口契约.md (locked v2).
"""
import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.services import get_or_create_account_for_legacy_user
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.tests.factories import make_service, make_user
from wallet.models import IdempotencyKey, Transaction
from wallet.services import get_wallet

from .context import resolve_store, store_context
from .tests_hosts import xinan_store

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
class DualStoreBossTrialFlowTest(TestCase):
    """Positive dual-store Boss trial flow and bidirectional cross-store isolation."""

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

    @staticmethod
    def _envelope(response):
        if hasattr(response, 'data'):
            return response.data
        return json.loads(response.content)

    @staticmethod
    def _error_detail(body):
        return body.get('detail') or body.get('errors', {}).get('detail') or body.get('msg', '')

    def _seed_store(self, store, *, username, phone, password, service_name, price, balance):
        """Seed store-local boss account, synthetic wallet balance, provider, and service."""
        with store_context(store):
            ClubOperationConfig.objects.get_or_create(pk=1)
            buyer = make_user(username=username, password=password, phone=phone)
            account = get_or_create_account_for_legacy_user(buyer)
            wallet = get_wallet(account=account, user=buyer)
            wallet.balance = balance
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(
                account=account,
                kind='PREPAID',
                source_key=f'trial-{store.slug}-funds',
                remaining=balance,
            )
            service = make_service(name=service_name, price=price)
            return {
                'store': store,
                'host': STORE_HOSTS[store.slug],
                'username': username,
                'password': password,
                'phone': phone,
                'account': account,
                'service': service,
                'wallet': wallet,
                'price': price,
                'initial_balance': balance,
            }

    def _login_boss(self, seeded):
        """Authenticate via POST /api/users/password-login/ + captured SMS challenge."""
        anon = APIClient(
            HTTP_HOST=seeded['host'],
            HTTP_X_STORE_SLUG=seeded['store'].slug,
        )
        credentials = {
            'audience': 'boss',
            'username': seeded['username'],
            'password': seeded['password'],
        }
        with patch('users.password_login.send_verification_code') as send_sms:
            challenge_resp = anon.post('/api/users/password-login/', credentials, format='json')
            self.assertEqual(challenge_resp.status_code, 200, challenge_resp.content)
            self.assertEqual(challenge_resp.data['code'], 0)
            challenge = challenge_resp.data['data']
            self.assertTrue(challenge['requiresSms'])
            self.assertEqual(send_sms.call_count, 1)
            sent_phone, sms_code = send_sms.call_args.args[:2]
            self.assertEqual(sent_phone, seeded['phone'])

            login_resp = anon.post(
                '/api/users/password-login/',
                {
                    **credentials,
                    'smsChallenge': challenge['smsChallenge'],
                    'smsCode': sms_code,
                },
                format='json',
            )
        self.assertEqual(login_resp.status_code, 200, login_resp.content)
        self.assertEqual(login_resp.data['code'], 0)
        self.assertEqual(login_resp['X-Store-Slug'], seeded['store'].slug)
        token = login_resp.data['data']['token']
        self.assertEqual(AccessToken(token)['store_slug'], seeded['store'].slug)
        return token

    def _store_client(self, store, token):
        return APIClient(
            HTTP_HOST=STORE_HOSTS[store.slug],
            HTTP_X_STORE_SLUG=store.slug,
            HTTP_AUTHORIZATION='Bearer ' + token,
        )

    def test_dual_store_positive_boss_trial_flow(self):
        """Both stores complete login -> current -> quote -> create -> list -> detail independently."""
        sl = self._seed_store(
            self.shenglang,
            username='trial_boss_sl',
            phone='13800001001',
            password='TrialPass123!',
            service_name='声浪陪玩试单',
            price=1_000,
            balance=3_000,
        )
        xa = self._seed_store(
            self.xinan,
            username='trial_boss_xa',
            phone='13800002002',
            password='TrialPass456!',
            service_name='兴安陪玩试单',
            price=1_500,
            balance=4_000,
        )

        created_by_store = {}
        for seeded in (sl, xa):
            store = seeded['store']
            with self.subTest(store=store.slug):
                token = self._login_boss(seeded)
                client = self._store_client(store, token)

                current_resp = client.get('/api/stores/current/')
                self.assertEqual(current_resp.status_code, 200, current_resp.content)
                self.assertEqual(current_resp.data['code'], 0)
                self.assertEqual(current_resp.data['data']['slug'], store.slug)
                self.assertEqual(current_resp['X-Store-Slug'], store.slug)

                quote_payload = {
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'coin_units_per_coin': 10,
                }
                quote_resp = client.post('/api/orders/quote/', quote_payload, format='json')
                self.assertEqual(quote_resp.status_code, 200, quote_resp.content)
                self.assertEqual(quote_resp.get('Cache-Control'), 'no-store')
                self.assertEqual(quote_resp.get('Pragma'), 'no-cache')
                self.assertEqual(quote_resp.data['code'], 0)
                self.assertEqual(quote_resp.data['data']['amount'], seeded['price'])
                self.assertEqual(quote_resp.data['data']['wallet_balance'], seeded['initial_balance'])
                self.assertTrue(quote_resp.data['data']['balance_sufficient'])

                # Quote must not debit wallet or create orders.
                with store_context(store):
                    self.assertEqual(Order.objects.count(), 0)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 0)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'])

                create_resp = client.post(
                    '/api/orders/create/',
                    {
                        **quote_payload,
                        'client_request_id': f'trial-pos-{store.slug}',
                        'expected_amount': seeded['price'],
                    },
                    format='json',
                )
                self.assertEqual(create_resp.status_code, 200, create_resp.content)
                self.assertEqual(create_resp.data['code'], 0)
                created = create_resp.data['data']
                self.assertTrue(created['id'])
                self.assertTrue(created['order_no'])
                self.assertEqual(created['status'], Order.Status.PENDING)
                self.assertEqual(created['payment_status'], Order.PaymentStatus.PAID)
                created_by_store[store.slug] = {
                    'client': client,
                    'id': created['id'],
                    'order_no': created['order_no'],
                }

                list_resp = client.get('/api/orders/orders/')
                self.assertEqual(list_resp.status_code, 200, list_resp.content)
                self.assertEqual(list_resp.data['code'], 0)
                self.assertIsInstance(list_resp.data['data'], list)
                self.assertEqual(len(list_resp.data['data']), 1)
                self.assertEqual(list_resp.data['data'][0]['id'], created['id'])
                self.assertEqual(list_resp.data['data'][0]['order_no'], created['order_no'])
                self.assertEqual(list_resp.data['data'][0]['status'], Order.Status.PENDING)

                detail_resp = client.get(f"/api/orders/orders/{created['id']}/")
                self.assertEqual(detail_resp.status_code, 200, detail_resp.content)
                self.assertEqual(detail_resp.data['code'], 0)
                self.assertEqual(detail_resp.data['data']['id'], created['id'])
                self.assertEqual(detail_resp.data['data']['order_no'], created['order_no'])
                self.assertEqual(detail_resp.data['data']['status'], Order.Status.PENDING)

                with store_context(store):
                    self.assertEqual(Order.objects.count(), 1)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 1)
                    self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 1)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, seeded['initial_balance'] - seeded['price'])

        # Confirm neither store's list surfaces the other store's order_no.
        sl_list_text = json.dumps(created_by_store['shenglang']['client'].get('/api/orders/orders/').data)
        pilot_list_text = json.dumps(created_by_store['xinan']['client'].get('/api/orders/orders/').data)
        self.assertNotIn(created_by_store['xinan']['order_no'], sl_list_text)
        self.assertNotIn(created_by_store['shenglang']['order_no'], pilot_list_text)

    def test_bidirectional_cross_store_isolation_and_zero_state_change(self):
        """Cross-store reads and writes return 401 and leave target store state untouched."""
        sl = self._seed_store(
            self.shenglang,
            username='iso_boss_sl',
            phone='13900001001',
            password='IsoPass123!',
            service_name='声浪隔离服务',
            price=1_000,
            balance=3_000,
        )
        xa = self._seed_store(
            self.xinan,
            username='iso_boss_xa',
            phone='13900002002',
            password='IsoPass456!',
            service_name='兴安隔离服务',
            price=1_500,
            balance=4_000,
        )

        for seeded in (sl, xa):
            store = seeded['store']
            token = self._login_boss(seeded)
            seeded['token'] = token
            client = self._store_client(store, token)
            resp = client.post(
                '/api/orders/create/',
                {
                    'client_request_id': f'iso-seed-{store.slug}',
                    'service_id': seeded['service'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': seeded['price'],
                    'coin_units_per_coin': 10,
                },
                format='json',
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            seeded['order_id'] = resp.data['data']['id']
            seeded['order_no'] = resp.data['data']['order_no']
            seeded['expected_balance'] = seeded['initial_balance'] - seeded['price']

        for attacker, target in ((xa, sl), (sl, xa)):
            target_store = target['store']
            with self.subTest(attacker=attacker['store'].slug, target=target_store.slug):
                cross_client = self._store_client(target_store, attacker['token'])

                # Cross-store read: order list
                list_resp = cross_client.get('/api/orders/orders/')
                self.assertEqual(list_resp.status_code, 401, list_resp.content)
                list_body = self._envelope(list_resp)
                self.assertIn('门店', str(self._error_detail(list_body)))
                self.assertNotIn('data', list_body)
                self.assertNotIn(target['order_no'], list_resp.content.decode('utf-8'))

                # Cross-store read: order detail
                detail_resp = cross_client.get(f"/api/orders/orders/{target['order_id']}/")
                self.assertEqual(detail_resp.status_code, 401, detail_resp.content)
                detail_body = self._envelope(detail_resp)
                self.assertIn('门店', str(self._error_detail(detail_body)))
                self.assertNotIn('data', detail_body)
                self.assertNotIn(target['order_no'], detail_resp.content.decode('utf-8'))

                # Cross-store write: order cancel
                cancel_resp = cross_client.post(
                    f"/api/orders/orders/{target['order_id']}/cancel/",
                    {'reason': 'cross-store-cancel-attempt'},
                    format='json',
                )
                self.assertEqual(cancel_resp.status_code, 401, cancel_resp.content)
                self.assertIn('门店', str(self._error_detail(self._envelope(cancel_resp))))

                # Cross-store write: order create
                create_resp = cross_client.post(
                    '/api/orders/create/',
                    {
                        'client_request_id': f"cross-create-{attacker['store'].slug}-to-{target_store.slug}",
                        'service_id': target['service'].pk,
                        'dispatch_mode': 'BOSS_SELECT',
                        'expected_amount': target['price'],
                        'coin_units_per_coin': 10,
                    },
                    format='json',
                )
                self.assertEqual(create_resp.status_code, 401, create_resp.content)
                self.assertEqual(create_resp.get('Cache-Control'), 'no-store')
                self.assertEqual(create_resp.get('Pragma'), 'no-cache')
                self.assertEqual(create_resp.data['errorCode'], 'UNAUTHORIZED')
                self.assertIn('门店', str(self._error_detail(self._envelope(create_resp))))

        # Zero state change across both stores after all cross-store attempts.
        for seeded in (sl, xa):
            with store_context(seeded['store']):
                order = Order.objects.get(pk=seeded['order_id'])
                self.assertEqual(order.status, Order.Status.PENDING)
                self.assertEqual(Order.objects.count(), 1)
                self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 1)
                self.assertEqual(Transaction.objects.filter(tx_type='REFUND').count(), 0)
                self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 1)
                seeded['wallet'].refresh_from_db()
                self.assertEqual(seeded['wallet'].balance, seeded['expected_balance'])
