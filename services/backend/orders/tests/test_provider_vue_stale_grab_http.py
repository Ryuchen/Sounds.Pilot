from common.fronted_test_support import current_http, fronted_root
"""Two providers compete while the current React workbench has a stale read."""
import json
import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointFundingLot
from orders.grab_single_flow import resolve
from orders.models import Order
from orders.tests.factories import make_provider, make_service, make_user, make_wallet
from wallet.models import SystemConfig, Transaction


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class ProviderVueStaleGrabHTTPTest(LiveServerTestCase):
    def setUp(self):
        from console.capacity_config import save_capacity
        from console.grab_config import save_grab_window
        from engagement.services import config as membership_config
        membership_config()
        save_grab_window(1, 0, lambda *args: None)
        save_capacity(3, 0, lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        self.enterContext(patch('orders.grab_single_flow.enqueue'))

    def exercise(self, lost_response, *, hold_pool=False, sound=False, realtime=False):
        root = fronted_root('provider')
        if not root:
            self.skipTest('requires current React source')
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.create(account=boss_account, source_key='vue-stale-grab-principal',
            kind=PointFundingLot.Kind.PREPAID, remaining=50000)
        accounts = []
        for _ in range(2):
            provider = make_provider(deposit_mode='EARNINGS', deposit_paid=80000, pass_tier='BLACK',
                                     pass_expires_at=timezone.now()+timedelta(days=1),
                                     wechat_avatar_verified_at=timezone.now())
            account = get_or_create_account_for_legacy_user(provider)
            account.openid = f'vue-stale-grab-{account.pk}'
            account.is_openid_bound = True
            account.save(update_fields=['openid', 'is_openid_bound'])
            link_legacy_relations(provider, account)
            provider.escort_profile.account = account
            provider.escort_profile.save(update_fields=['account'])
            accounts.append(account)
        service = make_service(price=10000, billing_provider_count=1)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        result = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': 'PUBLIC',
            'dispatch_mode': 'AUTO_GRAB', 'client_request_id': 'vue-stale-grab-live'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        order = Order.objects.get(pk=result.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now()-timedelta(hours=1))
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'PARKED')
        repo = Path(settings.BASE_DIR).parent.parent
        def run(base, ws_base=None):
            if realtime:
                self.assertTrue(ws_base, 'Realtime contracts require PILOT_REACT_CONTRACT_REAL_NETWORK=1')
                self.assertNotEqual(base, ws_base, 'Use distinct real HTTP and WebSocket Daphne workers')
            with patch('club_accounts.provider_lifecycle.lock_provider_operations'):
                result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-stale-grab-375.cjs')], input=json.dumps({
                    'root': root, 'base': base, 'wsBase': ws_base, 'orderId': order.pk, 'orderNo': order.order_no,
                    'id': accounts[0].pk, 'token': issue_account_tokens(accounts[0])[0],
                    'otherToken': issue_account_tokens(accounts[1])[0], 'lostResponse': lost_response,
                    'holdPool': hold_pool, 'sound': sound, 'bossToken': issue_account_tokens(boss_account)[0],
                    'serviceId': service.pk}),
                    text=True, encoding='utf-8', capture_output=True, timeout=45, cwd=repo)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())
        if realtime:
            from orders.tests.test_provider_vue_team_progress_http import isolated_realtime
            with current_http(self, isolated_realtime) as (base, ws_base):
                run(base, ws_base)
        else:
            run(self.live_server_url)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id),
                         ('PENDING', None) if sound else ('GRABBED', accounts[0 if lost_response else 1].pk))
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        detail = client.get(f'/api/orders/orders/{order.pk}/')
        self.assertEqual((detail.data['code'], detail.data['data']['status']), (0, 'PENDING' if sound else 'GRABBED'))
        if sound:
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 20000)

    def test_competing_grab_updates_stale_workbench(self):
        self.exercise(False)

    def test_lost_grab_response_remains_uncertain_and_refreshes(self):
        self.exercise(True)

    def test_preexisting_inflight_pool_snapshot(self):
        self.exercise(False, hold_pool=True)

    def test_pool_sound_and_mute_after_new_orders(self):
        self.exercise(False, sound=True)

    def test_realtime_pool_sound_and_mute_after_new_orders(self):
        if os.environ.get('PILOT_STALE_GRAB_REALTIME') != '1':
            self.skipTest('requires isolated Redis and Daphne workers')
        self.exercise(False, sound=True, realtime=True)
