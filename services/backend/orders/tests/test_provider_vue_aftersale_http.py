from common.fronted_test_support import fronted_root
"""The active Vue provider page shows actual aftersale and refund outcomes."""
import json
import shutil
import subprocess
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from orders.tests import test_provider_aftersale_status as flow
from orders.tests.test_release_flow import settlement_time
from wallet.models import Transaction, Wallet
from engagement.confirmation import process_order


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class ProviderVueAfterSaleHTTPTest(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        flow.ProviderAfterSaleStatusTest.setUp(self)

    login = flow.ProviderAfterSaleStatusTest.login
    ok = flow.ProviderAfterSaleStatusTest.ok
    prepare = flow.ProviderAfterSaleStatusTest.prepare
    open_aftersale = flow.ProviderAfterSaleStatusTest.open_aftersale

    def _fund_referral_refund(self, order_id, refund_amount):
        from orders.models import ReferralRefundFunding
        from stores.context import current_store
        from stores.models import PlatformAccount, PlatformRoleGrant
        from stores.platform_auth import issue_tokens
        store = current_store()
        store.initialized_at = store.initialized_at or timezone.now()
        store.save(update_fields=['initialized_at'])
        finance = PlatformAccount(username=f'aftersale-finance-{uuid4().hex[:12]}', phone='13800009997',
                                  is_phone_verified=True)
        finance.set_password('platform-password')
        finance.save()
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=store.slug)
        platform = APIClient(HTTP_HOST='admin.esports.club',
                             HTTP_AUTHORIZATION=f"Bearer {issue_tokens(finance, 'SMS', finance.phone)[0]}")

        def platform_ok(response):
            self.assertEqual((response.status_code, response.data.get('code')), (200, 0), response.data)
            return response.data['data']

        prefix = f'/api/admin/platform/pass-refund-repayments/{store.slug}'
        claim = platform_ok(platform.post(f'{prefix}/register', {
            'request_id': str(uuid4()), 'external_reference': f'AFTERSALE-REFUND-FUND-{uuid4().hex[:8]}',
            'amount': 1000, 'received_at': timezone.now().isoformat(),
            'evidence': '隔离推荐佣金门店补资到账凭据',
        }, format='json'))
        claim_path = f"{prefix}/{claim['claim_id']}"
        platform_ok(platform.post(f'{claim_path}/verify', {'request_id': str(uuid4())}, format='json'))
        quote = platform_ok(platform.get(
            f'/api/admin/platform/referral-funding/{store.slug}/orders/{order_id}/quote',
            {'refund_amount': refund_amount}))
        self.assertEqual(quote['amount'], 250)
        funding = platform_ok(platform.post(f'{claim_path}/referral-refund-allocation', {
            'request_id': str(uuid4()), 'order_id': order_id, 'amount': quote['amount'],
            'refund_amount': refund_amount,
        }, format='json'))
        return ReferralRefundFunding.objects.get(pk=funding['allocation_id'])

    def exercise_receipt(self, partial, ambiguous=False):
        root = fronted_root('provider')
        if not root or not shutil.which('node'):
            self.skipTest('Requires the current React source and Node')
        if ambiguous:
            self.boss.inviter = self.provider
            self.boss.inviter_commission_rate = 50
            self.boss.save(update_fields=['inviter', 'inviter_commission_rate'])
        order_id, report_id = self.prepare()
        if partial:
            with settlement_time(timezone.now() + timedelta(hours=73)):
                self.assertTrue(process_order(order_id))
        case_id = self.open_aftersale(order_id)
        role = self.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'order:refund']
        role.save(update_fields=['permissions'])
        self.login(self.boss)
        order = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        repo = Path(settings.BASE_DIR).parent.parent
        allocation = None
        with ExitStack() as funding_scope:
            if ambiguous:
                funding_scope.enter_context(override_settings(
                    PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                    RECEIPT_USAGE_LEDGER_ENABLED=True, REFERRAL_REFUND_FUNDING_ENABLED=True,
                    RECEIPT_USAGE_LEDGER_INTERNAL_TESTING=True, RECEIPT_USAGE_ALLOCATIONS_INTERNAL_TESTING=True))
                funding_scope.enter_context(patch('orders.referral_refund_funding.enabled', return_value=True))
                funding_scope.enter_context(patch('orders.referral_refund_funding.continuation_enabled', return_value=True))
                funding_scope.enter_context(patch('orders.points_checkout.require_isolated_checkout', return_value=None))
                allocation = self._fund_referral_refund(order_id, 2500)
            result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-aftersale-375.cjs')],
                input=json.dumps({'root': root, 'base': self.live_server_url, 'token': self.tokens[self.provider.pk],
                    'id': self.accounts[self.provider.pk].pk, 'bossToken': self.tokens[self.boss.pk],
                    'staffToken': self.tokens[self.staff.pk], 'orderId': order_id, 'orderNo': order['order_no'], 'caseId': case_id, 'partial': partial}),
                text=True, encoding='utf-8', capture_output=True, timeout=60, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 42500 if partial else 50000)
        # 已发推荐佣金不追回（D43、D193、D195）：同钱包保留 1000 推荐收入，
        # 只从服务收益追回 2000，退款中佣金份额由已核实的门店补资承担。
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 7000 if ambiguous else 6000 if partial else 0)
        if ambiguous:
            allocation.refresh_from_db()
            self.assertEqual((allocation.amount, allocation.target_refund_amount), (250, 2500))
            self.assertIsNotNone(allocation.refund_id)
            referral_tx = Transaction.objects.get(order_id=order_id, wallet__user=self.provider,
                                                  remark__startswith='推荐分佣：')
            self.assertFalse(referral_tx.reversals.exists())
        self.login(self.provider)
        provider_order = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        summary = provider_order['refund_summary']
        self.assertEqual((summary['amount'], summary['remaining_amount']), (2500, 7500) if partial else (10000, 0))
        self.assertEqual((summary['recovered_amount'], summary['net_income']), (2000, 6000) if partial else (0, 0))
        own = Transaction.objects.filter(order_id=order_id, wallet__user=self.provider, status='SUCCESS', tx_type__in=['INCOME','GIFT']).select_related('reversal_of')
        self.assertEqual(sum(row.amount for row in own if not (row.reversal_of or row).remark.startswith('推荐分佣：')), summary['net_income'])
        self.assertEqual(bool(provider_order['settled_at']), partial)
        for user,path in ((self.boss,f'/api/orders/orders/{order_id}/'),(self.staff,f'/api/admin/orders/{order_id}/')):
            self.login(user)
            self.assertEqual(self.ok(self.client.get(path))['refund_summary']['amount'],summary['amount'])
        if ambiguous:
            self.login(self.provider)
            Transaction.objects.filter(order_id=order_id, remark__startswith='推荐分佣：').update(remark='历史收入')
            summary = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['refund_summary']
            self.assertTrue(summary['income_breakdown_unavailable'])
            self.assertIsNone(summary['net_income']); self.assertIsNone(summary['recovered_amount'])
            result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-aftersale-375.cjs')],
                input=json.dumps({'root':root,'base':self.live_server_url,'token':self.tokens[self.provider.pk],
                    'id':self.accounts[self.provider.pk].pk,'orderId':order_id,'orderNo':order['order_no'],'ambiguous':True}),
                text=True,encoding='utf-8',capture_output=True,timeout=45,cwd=repo)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_unsettled_full_refund(self):
        self.exercise_receipt(False)

    def test_settled_partial_refund(self):
        self.exercise_receipt(True)

    def test_ambiguous_legacy_income_is_not_presented_as_a_split(self):
        self.exercise_receipt(True, ambiguous=True)

    def test_in_service_remains_estimated(self):
        root = fronted_root('provider')
        if not root or not shutil.which('node'):
            self.skipTest('Requires the current React source and Node')
        self.login(self.boss)
        order = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'provider_id': self.accounts[self.provider.pk].pk, 'client_request_id': 'vue-service-receipt'}, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f"/api/orders/orders/{order['id']}/start/", {'entry_image': flow.image()}, format='multipart'))
        repo = Path(settings.BASE_DIR).parent.parent
        result = subprocess.run(['node', str(repo / 'scripts/scenarios/provider-vue-aftersale-375.cjs')],
            input=json.dumps({'root': root, 'base': self.live_server_url, 'token': self.tokens[self.provider.pk],
                'id': self.accounts[self.provider.pk].pk, 'orderId': order['id'], 'orderNo': order['order_no'], 'inProgress': True}),
            text=True, encoding='utf-8', capture_output=True, timeout=45, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
