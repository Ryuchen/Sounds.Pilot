"""Exercise an already-running old team order through actual report APIs."""
import json
import os
import shutil
import subprocess
from pathlib import Path

from django.test import override_settings
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.models import Order
from orders.tests.factories import make_provider
from orders.tests import test_release_flow as flow
from orders.tests.test_release_flow import screenshot
from wallet.models import ProviderReport, Transaction


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class LegacyTeamRunningWorkflowTest(APITransactionTestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def test_running_old_team_can_complete_both_reports_without_early_income(self):
        second = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        account = self.accounts[second.pk] = get_or_create_account_for_legacy_user(second)
        account.openid, account.is_openid_bound = 'legacy-team-member', True
        account.save(update_fields=['openid', 'is_openid_bound'])
        second.escort_profile.account = account
        second.escort_profile.save(update_fields=['account'])
        providers = [self.provider, second]
        self.service.billing_provider_count = self.service.fulfillment_provider_count = 2
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        ok = self.ok
        ok(self.recharge())
        self.login(self.boss)
        order_id = ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_ids': [self.accounts[user.pk].pk for user in providers],
            'support_contact_id': self.card.pk, 'client_request_id': 'legacy-running-team',
        }, format='json'))['id']
        # Persist the marker used by orders created before the workflow fix.
        Order.objects.filter(pk=order_id).update(requires_boss_selection=False)
        self.login(self.provider)
        # A provider may already have opened the report before staff checks the
        # historical order. Do not switch workflows over an existing draft.
        draft = ok(self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json'))
        self.login(self.admin)
        denied = self.client.post(f'/api/admin/orders/{order_id}/enable-team-evidence/', {'confirmed': True}, format='json').data
        self.assertEqual(denied['code'], 409, denied)
        self.assertIn('按原流程', denied['msg'])
        self.assertIn('双方分别补齐凭证', denied['msg'])
        self.assertFalse(Order.objects.get(pk=order_id).requires_boss_selection)
        self.login(self.provider)
        ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': screenshot()}, format='multipart'))
        self.assertEqual(Order.objects.get(pk=order_id).status, 'IN_SERVICE')
        detail = ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        node = shutil.which('node')
        if not node:
            self.fail('Node runtime required for provider presentation')
        repo = Path(settings.BASE_DIR).parent.parent
        presented = subprocess.run([node, '--test', '--test-name-pattern=real running legacy team response',
                                    str(repo / 'scripts/fronted-order-contracts.test.mjs')],
            env={**os.environ, 'PILOT_REAL_LEGACY_TEAM_ORDER': json.dumps(detail, cls=DjangoJSONEncoder)},
            text=True, encoding='utf-8', capture_output=True, timeout=30, cwd=repo)
        self.assertEqual(presented.returncode, 0, presented.stdout + presented.stderr)
        self.login(self.boss)
        boss_detail = ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        native = subprocess.run([node, str(repo / 'scripts/scenarios/native-legacy-team-progress.cjs')],
            input=json.dumps(boss_detail, cls=DjangoJSONEncoder), text=True, encoding='utf-8',
            capture_output=True, timeout=20, cwd=repo)
        self.assertEqual(native.returncode, 0, native.stdout + native.stderr)
        self.login(self.admin)
        denied = self.client.post(f'/api/admin/orders/{order_id}/enable-team-evidence/', {'confirmed': True}, format='json').data
        self.assertEqual(denied['code'], 409, denied)
        self.login(self.provider)
        ok(self.client.post(f'/api/orders/orders/{order_id}/complete/', {'completion_image': screenshot()}, format='multipart'))
        self.assertEqual(Order.objects.get(pk=order_id).status, 'COMPLETED')
        for index, provider in enumerate(providers):
            self.login(provider)
            report = ok(self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json'))
            if index == 0:
                self.assertEqual(report['id'], draft['id'])
            for kind in (('RESULT',) if index == 0 else ('ENTRY', 'COMPLETION', 'RESULT')):
                ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/", {'kind': kind, 'image': screenshot()}, format='multipart'))
            ok(self.client.post(f"/api/wallet/reports/{report['id']}/submit/", {}, format='json'))
            self.login(self.admin)
            ok(self.client.post(f"/api/admin/reports/{report['id']}/approve/", {}, format='json'))
        self.assertEqual(ProviderReport.objects.filter(order_id=order_id, status='APPROVED').count(), 2)
        self.assertIsNone(Order.objects.get(pk=order_id).settled_at)
        self.assertFalse(Transaction.objects.filter(order_id=order_id, tx_type='INCOME').exists())
