"""An accepted grab remains verifiable when its HTTP response is lost."""
import json
import os
import shutil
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
from wallet.models import SystemConfig, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class ProviderGrabResponseLostTest(LiveServerTestCase):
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

    def test_real_grab_with_lost_response_refreshes_pool(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the provider page')
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.create(account=boss_account, source_key='provider-grab-lost-principal',
            kind=PointFundingLot.Kind.PREPAID, remaining=50000)
        provider = make_provider(deposit_mode='EARNINGS', deposit_paid=80000, pass_tier='BLACK',
                                 pass_expires_at=timezone.now() + timedelta(days=1),
                                 wechat_avatar_verified_at=timezone.now())
        provider_account = get_or_create_account_for_legacy_user(provider)
        provider_account.openid = 'provider-grab-lost-openid'
        provider_account.is_openid_bound = True
        provider_account.save(update_fields=['openid', 'is_openid_bound'])
        link_legacy_relations(provider, provider_account)
        provider.escort_profile.account = provider_account
        provider.escort_profile.save(update_fields=['account'])
        service = make_service(price=10000, billing_provider_count=1)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        result = client.post('/api/orders/create/', {
            'service_id': service.pk, 'dispatch_route': 'PUBLIC', 'dispatch_mode': 'AUTO_GRAB',
            'client_request_id': 'provider-grab-lost-response',
        }, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        order = Order.objects.get(pk=result.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))
        time.sleep(1.05)
        self.assertEqual(resolve(order.pk), 'PARKED')
        repo = Path(settings.BASE_DIR).parent.parent
        env = {**os.environ, 'PILOT_PROVIDER_GRAB_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'providerToken': issue_account_tokens(provider_account)[0],
            'orderId': order.pk, 'orderNo': order.order_no,
        })}
        with patch('club_accounts.provider_lifecycle.lock_provider_operations'):
            result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-order-contracts.test.mjs')],
                                    env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', provider_account.pk))
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 40000)
