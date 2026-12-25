"""Refund notifications for the real three-party transferred team flow."""
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.models import Order
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider
from site_messages.models import Message
from wallet.models import ProviderReport


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False, PRESTART_HANDOFF_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class RefundPartyNoticeTest(APITransactionTestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order
    finish = flow.ReleaseFlowTest.finish
    settle_after_window = flow.ReleaseFlowTest.settle_after_window

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       RECEIPT_USAGE_LEDGER_ENABLED=True, REFERRAL_REFUND_FUNDING_ENABLED=True,
                       RECEIPT_USAGE_LEDGER_INTERNAL_TESTING=True, RECEIPT_USAGE_ALLOCATIONS_INTERNAL_TESTING=True)
    def test_distinct_inviter_with_reversed_income_is_told_to_check_wallet(self):
        inviter = make_provider(display_name='推荐人')
        self.accounts[inviter.pk] = get_or_create_account_for_legacy_user(inviter)
        inviter.escort_profile.account = self.accounts[inviter.pk]
        inviter.escort_profile.save(update_fields=['account'])
        self.boss.inviter, self.boss.inviter_commission_rate = inviter, 50
        self.boss.save(update_fields=['inviter', 'inviter_commission_rate'])
        order = self.new_order()
        self.assertEqual((order.provider_income, order.inviter_commission), (8000, 1000))
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        self.settle_after_window()
        unfunded = self.client.get(f'/api/admin/orders/{order.pk}/refund-preview/', {'refund_amount': 2500})
        self.assertEqual((unfunded.status_code, unfunded.data.get('errorCode')),
                         (400, 'REFUND_REFERRAL_STORE_FUNDING_REQUIRED'))
        # 已发推荐佣金不追回（D43、D193、D195）：先由平台核实门店到账并预留补资，余额从门店补资承担。
        from rest_framework.test import APIClient
        from orders.models import ReferralRefundFunding
        from stores.context import current_store
        from stores.models import PlatformAccount, PlatformRoleGrant
        from stores.platform_auth import issue_tokens
        store = current_store()
        store.initialized_at = store.initialized_at or timezone.now()
        store.save(update_fields=['initialized_at'])
        finance = PlatformAccount(username='refund-notice-finance', phone='13800009998', is_phone_verified=True)
        finance.set_password('platform-password')
        finance.save()
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=store.slug)
        platform = APIClient(HTTP_HOST='admin.esports.club',
                             HTTP_AUTHORIZATION=f"Bearer {issue_tokens(finance, 'SMS', finance.phone)[0]}")

        def platform_ok(response):
            self.assertEqual((response.status_code, response.data.get('code')), (200, 0), response.data)
            return response.data['data']

        with patch('orders.referral_refund_funding.enabled', return_value=True), \
                patch('orders.referral_refund_funding.continuation_enabled', return_value=True), \
                patch('orders.points_checkout.require_isolated_checkout', return_value=None):
            prefix = f'/api/admin/platform/pass-refund-repayments/{store.slug}'
            claim = platform_ok(platform.post(f'{prefix}/register', {
                'request_id': str(uuid4()), 'external_reference': 'REFUND-NOTICE-FUND-01',
                'amount': 1000, 'received_at': timezone.now().isoformat(),
                'evidence': '隔离推荐佣金门店补资到账凭据',
            }, format='json'))
            claim_path = f"{prefix}/{claim['claim_id']}"
            platform_ok(platform.post(f'{claim_path}/verify', {'request_id': str(uuid4())}, format='json'))
            quote = platform_ok(platform.get(
                f'/api/admin/platform/referral-funding/{store.slug}/orders/{order.pk}/quote',
                {'refund_amount': 2500}))
            self.assertEqual(quote, {'order_id': order.pk, 'refund_amount': 2500,
                                     'amount': 250, 'requires_funding': True})
            funding = platform_ok(platform.post(f'{claim_path}/referral-refund-allocation', {
                'request_id': str(uuid4()), 'order_id': order.pk, 'amount': 250, 'refund_amount': 2500,
            }, format='json'))
            preview = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/refund-preview/', {'refund_amount': 2500}))
            self.assertEqual((preview['referral_store_funding'], preview['recovery_total']), (250, 2250))
            self.ok(self.client.post(f'/api/admin/orders/{order.pk}/refund/', {
                'reason': '隔离推荐分佣退款', 'refund_amount': 2500,
                'plan_token': preview['plan_token'], 'client_request_id': 'refund-inviter-notice',
            }, format='json'))
        allocation = ReferralRefundFunding.objects.get(pk=funding['allocation_id'])
        self.assertEqual((allocation.order_id, allocation.amount, allocation.target_refund_amount),
                         (order.pk, 250, 2500))
        self.assertIsNotNone(allocation.refund_id)
        self.login(self.provider)
        provider_notices = self.ok(self.client.get('/api/messages/'))['messages']
        self.assertEqual(len([row for row in provider_notices if row['title'] == '订单部分退款'
                              and row['related_order_id'] == order.pk]), 1)
        self.login(inviter)
        notices = self.ok(self.client.get('/api/messages/'))['messages']
        self.assertFalse([row for row in notices if row['title'] in ('订单部分退款', '订单已退款')])
        transactions = self.ok(self.client.get('/api/wallet/transactions/'))['transactions']
        referral_rows = [row for row in transactions if row['is_referral_income']]
        self.assertEqual(sum(row['amount'] for row in referral_rows), 1000)
        self.assertFalse(any(row['is_reversal'] and row['amount'] < 0 for row in transactions))

    def test_transferred_team_members_receive_committed_partial_refund_once(self):
        second = make_provider(display_name='留守陪玩', deposit_mode='EARNINGS')
        incoming = make_provider(display_name='转入陪玩', deposit_mode='EARNINGS')
        outsider = make_provider(display_name='无关陪玩', deposit_mode='EARNINGS')
        for provider in (second, incoming, outsider):
            account = self.accounts[provider.pk] = get_or_create_account_for_legacy_user(provider)
            provider.escort_profile.account = account
            provider.escort_profile.save(update_fields=['account'])
        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        self.ok(self.recharge())
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk,
            'provider_ids': [self.accounts[self.provider.pk].pk, self.accounts[second.pk].pk],
            'support_contact_id': self.card.pk, 'client_request_id': 'refund-notice-team-order',
        }, format='json'))['id']
        # 服务开始前换人：保留原付款与套餐规则，接替陪玩承接该席份额后再开工。
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/transfer/', {
            'transfers': [{'old_provider_id': self.accounts[self.provider.pk].pk,
                           'new_provider_id': self.accounts[incoming.pk].pk,
                           'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': 0}],
            'reason': '隔离转单退款通知验证',
        }, format='json'))
        for provider in (second, incoming):
            self.login(provider)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                     {'entry_image': flow.screenshot()}, format='multipart'))
        for provider in (second, incoming):
            self.login(provider)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                     {'completion_image': flow.screenshot()}, format='multipart'))
        for provider in (second, incoming):
            self.login(provider)
            report = self.ok(self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json'))
            if provider == incoming:
                self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/",
                                         {'kind': 'ENTRY', 'image': flow.screenshot()}, format='multipart'))
            self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/",
                                     {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
            self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/submit/"))
        self.login(self.admin)
        for report in ProviderReport.objects.filter(order_id=order_id):
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        self.settle_after_window()
        self.assertIsNotNone(Order.objects.get(pk=order_id).settled_at)
        preview = self.ok(self.client.get(f'/api/admin/orders/{order_id}/refund-preview/', {'refund_amount': 2500}))
        request = {'reason': '隔离部分退款', 'refund_amount': 2500,
                   'plan_token': preview['plan_token'], 'client_request_id': 'refund-notice-team-partial'}
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/refund/', request, format='json'))
        notices = Message.objects.filter(related_order_id=order_id, title='订单部分退款')
        expected = {self.accounts[user.pk].pk for user in (self.boss, second, incoming)}
        self.assertEqual(set(notices.values_list('recipient_account_id', flat=True)), expected)
        self.assertEqual(notices.count(), 3)
        self.assertFalse(notices.filter(recipient_account=self.accounts[outsider.pk]).exists())
        self.assertFalse(notices.filter(recipient_account=self.accounts[self.provider.pk]).exists())
        self.assertIn('250', notices.get(recipient_account=self.accounts[self.boss.pk]).preview)
        for notice in notices.exclude(recipient_account=self.accounts[self.boss.pk]):
            self.assertIn('收益变化请查看钱包流水', notice.preview)
        from orders.models import OrderRefund
        from wallet.services import get_wallet
        self.assertEqual([row.amount for row in OrderRefund.objects.filter(order_id=order_id).order_by('pk')], [2500])
        for user in (second, incoming):
            wallet = get_wallet(user=user, account=self.accounts[user.pk])
            profile = user.escort_profile
            profile.refresh_from_db()
            self.assertEqual((wallet.balance, profile.deposit_paid), (3200, 3800))
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/refund/', request, format='json'))
        self.assertEqual(notices.count(), 3)
        for user in (self.boss, second, incoming):
            self.login(user)
            self.assertEqual(self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['payment_status'],
                             'PARTIALLY_REFUNDED')
            rows = self.ok(self.client.get('/api/messages/'))['messages']
            self.assertEqual(len([row for row in rows if row['related_order_id'] == order_id
                                  and row['title'] == '订单部分退款']), 1)
        self.login(self.admin)
        preview = self.ok(self.client.get(f'/api/admin/orders/{order_id}/refund-preview/'))
        final_request = {'reason': '隔离剩余款项退款', 'plan_token': preview['plan_token'],
                         'client_request_id': 'refund-notice-team-final'}
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/refund/', final_request, format='json'))
        final_notices = Message.objects.filter(related_order_id=order_id, title='订单已退款')
        self.assertEqual(set(final_notices.values_list('recipient_account_id', flat=True)), expected)
        self.assertEqual(final_notices.count(), 3)
        self.assertIn('1750', final_notices.get(recipient_account=self.accounts[self.boss.pk]).preview)
        self.assertEqual([row.amount for row in OrderRefund.objects.filter(order_id=order_id).order_by('pk')],
                         [2500, 17500])
        for user in (second, incoming):
            wallet = get_wallet(user=user, account=self.accounts[user.pk])
            profile = user.escort_profile
            profile.refresh_from_db()
            self.assertEqual((wallet.balance, profile.deposit_paid), (0, 0))
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/refund/', final_request, format='json'))
        self.assertEqual(final_notices.count(), 3)
