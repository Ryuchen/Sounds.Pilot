from common.fronted_test_support import ReactLiveHTTPTestCase, current_http, fronted_root
"""Provider status reacts to real staff assignment, rejection and own status changes."""
import json
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from club_accounts.tokens import issue_account_tokens
from orders.tests import test_release_flow as flow
from orders.tests.test_provider_vue_team_progress_http import isolated_realtime
from wallet.models import SystemConfig


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, REQUIRE_RECHARGE_PROOF=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class ProviderVueMineAssignmentStatusTest(ReactLiveHTTPTestCase):
    def setUp(self):
        flow.ReleaseFlowTest.setUp(self)
        from console.capacity_config import save_capacity
        from console.grab_config import save_grab_window
        save_grab_window(30, 0, lambda *args: None)
        save_capacity(3, 0, lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        self.enterContext(patch('orders.grab_single_flow.enqueue'))

    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def test_assignment_rejection_and_inflight_manual_status(self):
        root = fronted_root('provider')
        if not root:
            self.skipTest('requires current React source')
        self.ok(self.recharge())
        profile = self.provider.escort_profile
        profile.pass_tier = 'BLACK'
        profile.pass_expires_at = timezone.now() + timedelta(days=1)
        profile.wechat_avatar_verified_at = timezone.now()
        profile.save(update_fields=['pass_tier', 'pass_expires_at', 'wechat_avatar_verified_at'])
        provider_account = self.accounts[self.provider.pk]
        provider_account.openid = 'mine-status-provider-openid'
        provider_account.is_openid_bound = True
        provider_account.save(update_fields=['openid', 'is_openid_bound'])
        from console.grab_config import save_grab_window
        from orders.grab_config import current_rules
        from orders.grab_single_flow import resolve
        save_grab_window(1, current_rules()['version'], lambda *args: None)
        self.login(self.boss)
        orders = [self.ok(self.client.post('/api/orders/create/', {'service_id':self.service.pk,
            'dispatch_route':'STAFF', 'support_contact_id':self.card.pk,
            'client_request_id':f'mine-assignment-status-{index}'}, format='json')) for index in range(2)]
        time.sleep(1.05)
        for row in orders:
            self.assertEqual(resolve(row['id']), 'PARKED')
        repo = Path(settings.BASE_DIR).parent.parent
        with current_http(self, isolated_realtime) as (base, ws_base), \
                patch('club_accounts.provider_lifecycle.lock_provider_operations'):
            result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-mine-assignment-status-375.cjs')],
                input=json.dumps({'root':root, 'base':base, 'wsBase':ws_base, 'orders':[row['id'] for row in orders],
                    'id':self.accounts[self.provider.pk].pk, 'token':issue_account_tokens(self.accounts[self.provider.pk])[0],
                    'bossToken':issue_account_tokens(self.accounts[self.boss.pk])[0],
                    'staffToken':issue_account_tokens(self.accounts[self.admin.pk])[0],
                    'fixed':True}),
                text=True, encoding='utf-8', capture_output=True, cwd=repo, timeout=70)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())
