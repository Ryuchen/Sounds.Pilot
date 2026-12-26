from common.fronted_test_support import fronted_root
"""The pool UI faces a real response reset after a committed grab."""
import json
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.grab_single_flow import resolve
from orders.models import Order, OrderProvider
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider
from wallet.models import SystemConfig


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   PRESTART_HANDOFF_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class ProviderVueGrabRetryHTTPTest(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        flow.ReleaseFlowTest.setUp(self)
        from console.capacity_config import save_capacity
        from console.grab_config import save_grab_window
        save_grab_window(1, 0, lambda *args: None)
        save_capacity(100, 0, lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        self.enterContext(patch('orders.grab_single_flow.enqueue'))

    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def exercise(self, changed=False):
        root = fronted_root('provider')
        if not root:
            self.skipTest('requires current React source')
        profile = self.provider.escort_profile
        profile.pass_tier = 'BLACK'
        profile.pass_expires_at = timezone.now() + timedelta(days=1)
        profile.save(update_fields=['pass_tier', 'pass_expires_at'])
        other = make_provider(display_name='重新接单陪玩', deposit_paid=40000,
                              wechat_avatar_legacy_exempt=True)
        self.accounts[other.pk] = get_or_create_account_for_legacy_user(other)
        other_account = self.accounts[other.pk]
        other_account.openid = f'grab-retry-other-{other_account.pk}'
        other_account.is_openid_bound = True
        other_account.save(update_fields=['openid', 'is_openid_bound'])
        other_profile = other.escort_profile
        other_profile.account = other_account
        other_profile.pass_tier = 'BLACK'
        other_profile.pass_expires_at = timezone.now() + timedelta(days=1)
        other_profile.deposit_business_cycle = other_account.business_cycle
        other_profile.save(update_fields=['account', 'pass_tier', 'pass_expires_at', 'deposit_business_cycle'])
        self.ok(self.recharge())
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'dispatch_route': 'PUBLIC', 'dispatch_mode': 'AUTO_GRAB', 'client_request_id': 'grab-reset-test'}, format='json'))
        Order.objects.filter(pk=data['id']).update(pool_entered_at=timezone.now()-timedelta(hours=1))
        time.sleep(1.05)
        self.assertEqual(resolve(data['id']), 'PARKED')
        repo = Path(settings.BASE_DIR).parent.parent
        with patch('club_accounts.provider_lifecycle.lock_provider_operations'):
            result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-grab-retry-375.cjs')],
                input=json.dumps({'root': root, 'base': self.live_server_url, 'orderId': data['id'],
                    'orderNo': data['order_no'], 'id': self.accounts[self.provider.pk].pk,
                    'token': issue_account_tokens(self.accounts[self.provider.pk])[0],
                    'bossToken': issue_account_tokens(self.accounts[self.boss.pk])[0],
                    'staffToken': issue_account_tokens(self.accounts[self.admin.pk])[0],
                    'otherToken': issue_account_tokens(self.accounts[other.pk])[0],
                    'otherAccountId': other_account.pk, 'changed': changed,
                    'fixed': True}),
                text=True, encoding='utf-8', capture_output=True, timeout=45, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())
        order = Order.objects.get(pk=data['id'])
        self.assertEqual((order.status, order.provider_account_id), ('GRABBED', self.accounts[(other if changed else self.provider).pk].pk))
        self.login(self.provider)
        current = self.ok(self.client.get('/api/orders/orders/', {'status':'grabbed'}))
        self.assertEqual(any(row['id'] == order.pk for row in current), not changed)
        if changed:
            history = self.ok(self.client.get('/api/orders/orders/', {'status':'all'}))
            row = next(row for row in history if row['id'] == order.pk)
            self.assertTrue(row['my_assignment_released'])
            self.assertEqual(row['my_assignment_departure'], 'UNKNOWN')
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(detail['my_assignment_departure'], 'UNKNOWN')

    def test_grab_response_reset(self):
        self.exercise()

    def test_delayed_replay_after_reassignment(self):
        self.exercise(changed=True)

    def test_history_pages_and_search_with_real_orders(self):
        root = fronted_root('provider')
        if not root:
            self.skipTest('requires current React source')
        from orders.models import OrderStatusLog
        for index in range(11):
            self.ok(self.recharge(trade_no=f'history-receipt-{index}', request_id=f'history-funding-{index}'))
        ids = []
        provider_account = self.accounts[self.provider.pk]
        for index in range(21):
            self.login(self.boss)
            order = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
                'dispatch_route': 'PUBLIC', 'dispatch_mode': 'BOSS_SELECT',
                'provider_ids': [provider_account.pk],
                'client_request_id': f'history-page-{index}'}, format='json'))
            # 自行拒单接口已按 D64 停用；按旧版退回待接单池的历史记录还原历史页展示。
            now = timezone.now()
            OrderProvider.objects.filter(order_id=order['id']).update(
                released_at=now, settlement_base=0, provider_income=0, commission_fixed=0)
            Order.objects.filter(pk=order['id']).update(
                status=Order.Status.PENDING, provider=None, provider_account=None,
                provider_name_snapshot='', grabbed_at=None, reject_count=1,
                auto_cancel_at=now + timedelta(minutes=30))
            OrderStatusLog.objects.create(order_id=order['id'], action=OrderStatusLog.Action.REJECT,
                operator_account=provider_account, from_status=Order.Status.GRABBED,
                to_status=Order.Status.PENDING, reason='隔离档期调整')
            ids.append(order)
        repo = Path(settings.BASE_DIR).parent.parent
        result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-history-pages-live.cjs')],
            input=json.dumps({'root': root, 'base': self.live_server_url, 'oldest': ids[0]['order_no'],
                'latest': ids[-1]['order_no'], 'id': self.accounts[self.provider.pk].pk,
                'token': issue_account_tokens(self.accounts[self.provider.pk])[0]}),
            text=True, encoding='utf-8', capture_output=True, timeout=45, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
