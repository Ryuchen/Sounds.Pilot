from common.fronted_test_support import current_http, fronted_root
"""The outgoing and incoming providers read their handoff in current React controls."""
import json
import os
import shutil
import subprocess
from pathlib import Path
from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from rest_framework.test import APIClient
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider
from orders.tests.test_provider_vue_team_progress_http import isolated_realtime


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   SEGMENT_STANDARD_TRANSFER_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True,
                   REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True,
                   SERVICE_POINTS_CHECKOUT_TESTING=True, SERVICE_POINTS_ASSIGN_TESTING=True,
                   SERVICE_POINTS_REPORT_TESTING=True, SERVICE_POINTS_SETTLEMENT_TESTING=True,
                   SERVICE_ORDINARY_FUNDING_TESTING=True, SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING=True,
                   ORDINARY_COMPLETION_TRANSFER_INTERNAL_TESTING=True,
                   PRESTART_HANDOFF_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                   DEFAULT_PRINCIPAL_SERVICE_FUNDING_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                   PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True)
class ProviderVueTransferHTTPTest(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        flow.ReleaseFlowTest.setUp(self)

    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def exercise_transfer(self, settled, realtime=False, settlement_mode='REPORT_APPROVAL'):
        root = fronted_root('provider')
        if not root or not shutil.which('node'):
            self.skipTest('Requires the current React source and Node')
        teammate, incoming = (make_provider(display_name='留队陪玩', deposit_mode='EARNINGS'),
                              make_provider(display_name='转入陪玩', deposit_mode='EARNINGS'))
        for user in (teammate, incoming):
            self.accounts[user.pk] = get_or_create_account_for_legacy_user(user)
            user.escort_profile.account = self.accounts[user.pk]
            user.escort_profile.save(update_fields=['account'])
        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.purchase_mode = 'CONSULT'
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count', 'purchase_mode'])
        self.ok(self.recharge())
        self.login(self.boss)
        order = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'provider_ids': [self.accounts[self.provider.pk].pk, self.accounts[teammate.pk].pk],
            'client_request_id': 'vue-transfer-receipt'}, format='json'))
        for user in (self.provider, teammate):
            self.login(user)
            self.ok(self.client.post(f"/api/orders/orders/{order['id']}/start/", {'entry_image': flow.screenshot()}, format='multipart'))
        if not realtime:
            self.login(self.admin)
            self.ok(self.client.post(f"/api/admin/orders/{order['id']}/transfer/", {'transfers': [
                {'old_provider_id': self.accounts[self.provider.pk].pk, 'new_provider_id': self.accounts[incoming.pk].pk,
                 'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': 0,
                 'original_share': {'retained': 4000, 'transferred': 6000, 'agreement': '双方确认原价份额'}}],
                'reason': '隔离转单核对'}, format='json'))
        repo = Path(settings.BASE_DIR).parent.parent
        providers = [{'token': issue_account_tokens(self.accounts[user.pk])[0], 'id': self.accounts[user.pk].pk} for user in (self.provider, incoming, teammate)]
        def exercise(base, ws_base=None):
            if realtime:
                self.assertTrue(ws_base, 'Realtime contracts require PILOT_REACT_CONTRACT_REAL_NETWORK=1')
                self.assertNotEqual(base, ws_base, 'Use distinct real HTTP and WebSocket Daphne workers')
            result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-transfer-375.cjs')],
                input=json.dumps({'root': root, 'base': base, 'wsBase': ws_base, 'realtime': realtime,
                    'staffToken': issue_account_tokens(self.accounts[self.admin.pk])[0], 'orderId': order['id'],
                    'orderNo': order['order_no'], 'providers': providers, 'settled': settled}),
                text=True, encoding='utf-8', capture_output=True, timeout=60, cwd=repo)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())
        if realtime:
            with current_http(self, isolated_realtime, report_approval=not settled) as (base, ws_base): exercise(base, ws_base)
        else: exercise(self.live_server_url)
        for user in (self.boss, self.provider, teammate, incoming, self.admin):
            self.login(user)
            prefix = '/api/admin/orders/' if user == self.admin else '/api/orders/orders/'
            detail = self.ok(self.client.get(f"{prefix}{order['id']}/"))
            participants = ({row['provider'] for row in detail['providers'] if row['released_at'] is None}
                            if user == self.admin else {row['id'] for row in detail['participants']})
            self.assertEqual(participants, {self.accounts[teammate.pk].pk, self.accounts[incoming.pk].pk})
            if user in (self.provider, teammate, incoming):
                self.assertEqual(detail['my_assignment_released'], user == self.provider)
                self.assertEqual(detail['my_assignment_settled'], settled and user == self.provider)
        from orders.models import Order
        stored = Order.objects.get(pk=order['id'])
        self.assertEqual(stored.settlement_mode, settlement_mode)
        if not settled:
            self.assertFalse(stored.transactions.filter(tx_type='INCOME').exists())

    def test_report_approval_transfer(self):
        self.exercise_transfer(False)

    @override_settings(ORDER_SETTLEMENT_MODE='COMPLETION')
    def test_completion_mode_transfer(self):
        # 现行契约下 COMPLETION 转单仅在逐段报单及结算内部测试通道开放；
        # 转出陪玩的收益改为按逐段报单结算，转单当时不再立即入账或标记已结算。
        self.exercise_transfer(False, settlement_mode='COMPLETION')

    def test_realtime_transfer(self):
        if os.environ.get('PILOT_TEAM_PROGRESS_REALTIME') != '1':
            self.skipTest('Requires isolated Redis and two Daphne workers')
        self.exercise_transfer(False, realtime=True)
