import io
import os
import tempfile
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderProvider
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from stores.db import connection
from support.models import SupportContactCard
from wallet.models import ProviderReport, RechargeRecord, Transaction, Wallet
from wallet.services import get_wallet


def screenshot():
    output = io.BytesIO()
    Image.new('RGB', (4, 4), 'white').save(output, format='PNG')
    return SimpleUploadedFile('evidence.png', output.getvalue(), content_type='image/png')


def settlement_time(instant):
    if connection.vendor == 'mysql':
        from common.mysql_test_support import mysql_settlement_time
        return mysql_settlement_time(instant)
    return patch('django.utils.timezone.now', return_value=instant)


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False)
class ReleaseFlowTest(APITestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.settings_override = override_settings(MEDIA_ROOT=self.media.name)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.boss = make_user()
        self.provider = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        self.admin = make_console_user(['wallet:recharge', 'report:view', 'report:audit', 'order:dispatch', 'order:view', 'order:refund', 'order:settle'])
        self.accounts = {user.pk: get_or_create_account_for_legacy_user(user) for user in (self.boss, self.provider, self.admin)}
        provider_account = self.accounts[self.provider.pk]
        provider_account.openid = 'release-flow-provider'
        provider_account.is_openid_bound = True
        provider_account.save(update_fields=['openid', 'is_openid_bound'])
        membership = self.admin.admin_membership
        membership.account = self.accounts[self.admin.pk]
        membership.save(update_fields=['account'])
        profile = self.provider.escort_profile
        profile.account = self.accounts[self.provider.pk]
        profile.save(update_fields=['account'])
        self.service = make_service(price=10000, commission_rate=20)
        self.card = SupportContactCard.objects.create(name='负责客服', staff_account=self.accounts[self.admin.pk],
            wecom_corp_id='wwtest', wecom_service_url='https://work.weixin.qq.com/kfid/kf-test')
        from engagement.models import ClubOperationConfig, RechargePackage
        ClubOperationConfig.objects.get_or_create(pk=1)
        RechargePackage.objects.create(amount=20000, gift_amount=1000, active=True)

    def login(self, user):
        token, _ = issue_account_tokens(self.accounts[user.pk])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data.get('data')

    def recharge(self, trade_no='receipt-1', request_id='recharge-1', account=None, *, gift_amount=1000):
        self.login(self.admin)
        return self.client.post('/api/admin/wallets/recharge/', {
            'account_id': (account or self.accounts[self.boss.pk]).pk,
            'amount': 20000, 'gift_amount': gift_amount, 'trade_no': trade_no,
            'proof_image': screenshot(), 'client_request_id': request_id,
        }, format='multipart')

    def new_order(self):
        get_wallet(account=self.accounts[self.provider.pk], user=self.provider)
        self.ok(self.recharge())
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'order-1',
        }))
        return Order.objects.get(pk=data['id'])

    def finish(self, order):
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        return ProviderReport.objects.get(order=order, provider=self.provider)

    def settle_after_window(self):
        from engagement.confirmation import process_order

        with settlement_time(timezone.now() + timedelta(hours=73)):
            for pk in Order.objects.filter(status='COMPLETED',payment_status='PAID').values_list('pk',flat=True):
                process_order(pk)

    def test_manual_receipt_to_order_to_report_to_wallet(self):
        from engagement.confirmation import aftersale_deadline, process_order

        order = self.new_order()
        report = self.finish(order)
        self.assertEqual(report.status, 'DRAFT')
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {'commission_rate': 0}))
        report.refresh_from_db()
        self.assertEqual(report.commission_rate, 20)
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        order.refresh_from_db()
        deadline = max(aftersale_deadline(order), order.consumption_ready_at)
        with settlement_time(deadline - timedelta(seconds=1)):
            self.assertFalse(process_order(order.pk))
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        with settlement_time(deadline):
            self.assertTrue(process_order(order.pk))
            self.assertFalse(process_order(order.pk))
        order.refresh_from_db()
        self.assertEqual(order.settled_at, deadline)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
        entries = Transaction.objects.filter(order=order)
        self.assertEqual(list(entries.filter(tx_type='INCOME').values_list('amount', flat=True)), [8000])
        self.assertEqual(list(entries.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True)), [2000])
        self.assertEqual(sum(entries.values_list('amount', flat=True)), 0)
        repeated = self.client.post(f'/api/admin/reports/{report.pk}/approve/')
        self.assertNotEqual(repeated.data['code'], 0)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)

    def test_receipt_and_request_replay_cannot_credit_again(self):
        response = self.recharge()
        self.assertEqual(response.get('Cache-Control'), 'no-store')
        self.assertEqual(response.get('Pragma'), 'no-cache')
        original = self.ok(response)
        recovered = self.ok(self.recharge(request_id='different-request'))
        self.assertTrue(recovered['replayed'])
        self.assertEqual(recovered['record'], original['record'])
        self.assertEqual(self.recharge(trade_no='different-receipt').data['code'], 409)
        self.assertEqual(self.recharge(account=self.accounts[self.provider.pk], request_id='other-boss').data['code'], 409)
        fresh = self.recharge(account=self.accounts[self.provider.pk], request_id='new-other-boss', trade_no='new-receipt')
        self.assertEqual(fresh.data['code'], 403, fresh.data)
        self.assertEqual(RechargeRecord.objects.count(), 1)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 21000)

    def test_no_direct_topup_and_no_unverified_receipt(self):
        get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
        self.login(self.boss)
        self.assertNotEqual(self.client.post('/api/wallet/topup/', {'amount': 10000}).data['code'], 0)
        self.login(self.admin)
        self.assertNotEqual(self.client.post('/api/admin/wallets/recharge/', {'account_id': self.accounts[self.boss.pk].pk, 'amount': 10000}).data['code'], 0)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 0)

    def test_missing_result_evidence_cannot_submit_or_approve(self):
        report = self.finish(self.new_order())
        self.assertEqual(self.client.post(f'/api/wallet/reports/{report.pk}/submit/').data['code'], 400)
        ProviderReport.objects.filter(pk=report.pk).update(status='PENDING')
        self.login(self.admin)
        self.assertEqual(self.client.post(f'/api/admin/reports/{report.pk}/approve/').data['code'], 400)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)

    def test_order_customer_service_uses_assigned_card_and_own_identity(self):
        order = self.new_order()
        SupportContactCard.objects.create(name='默认客服', sort_order=0)
        data = self.ok(self.client.get('/api/support/contact-card/', {'order_id': order.pk}))
        self.assertEqual(data['id'], self.card.pk)
        self.assertEqual(data['customer_reference'], self.accounts[self.boss.pk].account_no)
        self.login(self.provider)
        self.assertEqual(self.client.get('/api/support/contact-card/', {'order_id': order.pk}).data['code'], 404)

    def test_rejected_report_can_be_corrected_and_resubmitted(self):
        order = self.new_order()
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        first_submission = self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.assertEqual(first_submission['status'], 'PENDING')
        report.refresh_from_db()
        order.refresh_from_db()
        first_submitted_at = report.submitted_at
        self.assertEqual(order.report_ready_at, first_submitted_at)
        self.assertEqual(order.consumption_ready_at, first_submitted_at + timedelta(hours=72))
        self.login(self.boss)
        boss_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(parse_datetime(boss_order['consumption_ready_at']), order.consumption_ready_at)

        self.login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.ok(self.client.post(f'/api/admin/reports/{report.pk}/reject/', {'audit_remark': '结单截图不清晰'}))
        self.assertEqual(rejected['status'], 'REJECTED')
        self.assertEqual(rejected['auditor'], self.admin.pk)
        self.assertIsNotNone(rejected['audited_at'])
        from site_messages.models import Message
        notice = Message.objects.get(recipient_account=self.accounts[self.provider.pk], related_order_id=order.pk, title='报单审核未通过')
        self.assertIn('结单截图不清晰', notice.detail)
        order.refresh_from_db()
        self.assertIsNone(order.report_ready_at)
        self.assertIsNone(order.consumption_ready_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.login(self.boss)
        boss_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIsNone(boss_order['consumption_ready_at'])

        self.login(self.provider)
        provider_reports = self.ok(self.client.get('/api/wallet/reports/'))
        provider_report = next(row for row in provider_reports if row['id'] == report.pk)
        self.assertEqual(provider_report['status'], 'REJECTED')
        self.assertEqual(provider_report['audit_remark'], '结单截图不清晰')
        self.assertEqual(parse_datetime(provider_report['submitted_at']), first_submitted_at)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'COMPLETION', 'image': screenshot()}, format='multipart'))
        resubmitted = self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.assertEqual(resubmitted['status'], 'PENDING')
        self.assertEqual(resubmitted['audit_remark'], '')
        report.refresh_from_db()
        order.refresh_from_db()
        self.assertGreater(report.submitted_at, first_submitted_at)
        self.assertEqual(order.report_ready_at, report.submitted_at)
        self.assertEqual(order.consumption_ready_at, report.submitted_at + timedelta(hours=72))
        self.login(self.boss)
        boss_order = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(parse_datetime(boss_order['consumption_ready_at']), order.consumption_ready_at)

        self.login(self.admin)
        pending = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
        self.assertEqual(pending['status'], 'PENDING')
        self.assertIsNone(pending['auditor'])
        self.assertFalse(pending['auditor_name'])
        self.assertIsNone(pending['audited_at'])
        notice.refresh_from_db()
        self.assertIn('结单截图不清晰', notice.detail)
        approved = self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        self.assertEqual(approved['auditor'], self.admin.pk)
        self.assertIsNotNone(approved['audited_at'])
        self.settle_after_window()
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)

    def test_open_aftersale_blocks_confirmation_after_report_clock_until_resolved(self):
        from datetime import timedelta
        from django.utils import timezone
        from engagement.confirmation import process_order

        order = self.new_order()
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        self.login(self.boss)
        opened = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {'reason': '服务问题请核对'}, format='json'))
        with settlement_time(timezone.now() + timedelta(hours=73)):
            self.assertFalse(process_order(order.pk))
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(detail['aftersale_status'], 'OPEN')
            self.assertIsNotNone(detail['consumption_ready_at'])
            self.assertIsNone(detail['consumption_confirmed_at'])
            self.assertIsNone(detail['settled_at'])
            self.login(self.admin)
            self.ok(self.client.post(f"/api/admin/aftersales/{opened['id']}/resolve/", {'resolution': '已沟通确认'}, format='json'))
            self.assertTrue(process_order(order.pk))
            self.login(self.boss)
            resolved = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(resolved['aftersale_status'], 'RESOLVED')
            self.assertIsNotNone(resolved['consumption_confirmed_at'])

    def test_unpaid_order_never_offers_or_accepts_provider_evidence(self):
        order = self.new_order()
        self.login(self.provider)
        url = f'/api/orders/orders/{order.pk}/'
        for state, action, field in (('GRABBED', 'start', 'entry_image'), ('IN_SERVICE', 'complete', 'completion_image')):
            with self.subTest(action=action):
                Order.objects.filter(pk=order.pk).update(status=state, payment_status='UNPAID')
                detail = self.ok(self.client.get(url))
                result = self.client.post(url + action + '/', {field: screenshot()}, format='multipart')
                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn('未支付', result.data['msg'])
                self.assertNotIn(action.upper(), detail['allowed_actions'])
                self.assertFalse(detail['can_operate'])
                self.login(self.admin)
                denied = self.client.post(f'/api/admin/orders/{order.pk}/{action}/', {}, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
                self.assertIn('未支付', denied.data['msg'])
                self.login(self.provider)
                order.refresh_from_db()
                self.assertEqual(order.status, state)
                self.assertFalse(order.provider_reports.exists())

    def test_invalid_start_and_completion_images_do_not_advance_order(self):
        get_wallet(account=self.accounts[self.boss.pk], user=self.boss)

        def fake_image():
            return SimpleUploadedFile('evidence.png', b'not an image', content_type='image/png')

        self.login(self.admin)
        response = self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.accounts[self.boss.pk].pk, 'amount': 10000,
            'trade_no': 'invalid-proof', 'proof_image': fake_image(),
            'client_request_id': 'invalid-proof-request',
        }, format='multipart')
        self.assertEqual(response.data['code'], 400)
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 0)
        order = self.new_order()
        self.login(self.provider)
        response = self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': fake_image()}, format='multipart')
        self.assertEqual(response.data['code'], 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.GRABBED)
        self.assertFalse(ProviderReport.objects.filter(order=order).exists())
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        report = ProviderReport.objects.get(order=order)
        response = self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': fake_image()}, format='multipart')
        self.assertEqual(response.data['code'], 400)
        self.assertFalse(report.result_images.exists())
        response = self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': fake_image()}, format='multipart')
        self.assertEqual(response.data['code'], 400)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.IN_SERVICE)
        self.assertFalse(ProviderReport.objects.get(order=order).completion_image)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)

    def prepare_transfer(self):
        second = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        account = get_or_create_account_for_legacy_user(second)
        account.openid = f'release-flow-transfer-{account.pk}'
        account.is_openid_bound = True
        account.save(update_fields=['openid', 'is_openid_bound'])
        self.accounts[second.pk] = account
        profile = second.escort_profile
        profile.account = account
        profile.save(update_fields=['account'])
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        return order, second

    def transfer(self, order, old, new):
        self.login(self.admin)
        return self.client.post(f'/api/admin/orders/{order.pk}/transfer/', {'transfers': [{
            'old_provider_id': self.accounts[old.pk].pk, 'new_provider_id': self.accounts[new.pk].pk,
            'split_type': 'PERCENT', 'split_value': 50, 'penalty': 0,
        }]}, format='json')

    @skipUnless(os.environ.get('PILOT_RELEASE_TRANSFER_FORMAL') == '1',
                '默认转单正式链未贯通（18-盘点转单分段收敛），抽成快照守卫保持关闭；最终联调启用')
    def test_returning_provider_can_transfer_again_and_settles_accumulated_share_once(self):
        from orders.services import count_active_orders
        order, second = self.prepare_transfer()
        self.ok(self.transfer(order, self.provider, second))
        self.ok(self.transfer(order, second, self.provider))
        returned = OrderProvider.objects.get(order=order, provider=self.provider)
        self.assertIsNone(returned.released_at)
        self.assertEqual(count_active_orders(self.accounts[self.provider.pk]), 1)
        self.assertEqual(count_active_orders(self.accounts[second.pk]), 0)
        self.ok(self.transfer(order, self.provider, second))
        self.login(second)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        for user in (self.provider, second):
            self.login(user)
            report = ProviderReport.objects.get(order=order, provider=user)
            for kind in ('ENTRY', 'COMPLETION', 'RESULT'):
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': kind, 'image': screenshot()}, format='multipart'))
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
            self.settle_after_window()
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 3000)
        self.assertEqual(Wallet.objects.get(user=second).balance, 5000)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)

    @override_settings(ORDER_SETTLEMENT_MODE='COMPLETION')
    @skipUnless(os.environ.get('PILOT_RELEASE_TRANSFER_FORMAL') == '1',
                '默认转单正式链未贯通（18-盘点转单分段收敛），抽成快照守卫保持关闭；最终联调启用')
    def test_legacy_paid_transfer_cannot_reuse_an_already_settled_provider_row(self):
        order, second = self.prepare_transfer()
        self.ok(self.transfer(order, self.provider, second))
        response = self.transfer(order, second, self.provider)
        self.assertEqual(response.data['code'], 400)
        order.refresh_from_db()
        self.assertEqual(order.provider_id, second.pk)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 4000)
        self.assertEqual(Wallet.objects.get(user=second).balance, 0)
        self.assertIsNone(OrderProvider.objects.get(order=order, provider=second).released_at)

    @skipUnless(os.environ.get('PILOT_RELEASE_DESIGNATED_DISPATCH') == '1',
                '客服指定派单旅程已被抢单池取代（18-盘点客服安排抢单）；双陪逐人报单释放留最终联调')
    def test_double_dispatch_releases_each_after_own_report_is_ready(self):
        # The direct staff-dispatch entry remains a legacy path; the two
        # providers' earnings must be independently releasable after review.
        self.service.price = 5000
        self.service.billing_provider_count = 2
        self.service.fulfillment_provider_count = 2
        self.service.save(update_fields=['price', 'billing_provider_count', 'fulfillment_provider_count'])
        second = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        second_account = get_or_create_account_for_legacy_user(second)
        second_account.openid = f'release-flow-double-{second_account.pk}'
        second_account.is_openid_bound = True
        second_account.save(update_fields=['openid', 'is_openid_bound'])
        self.accounts[second.pk] = second_account
        profile = second.escort_profile
        profile.account = second_account
        profile.save(update_fields=['account'])
        self.ok(self.recharge())
        dispatch_request = {
            'customer_id': self.accounts[self.boss.pk].pk, 'service_id': self.service.pk,
            'client_request_id': 'double-dispatch-1',
            'escort_mode': 'DOUBLE', 'providers': [
                {'provider_id': self.accounts[self.provider.pk].pk},
                {'provider_id': second_account.pk},
            ],
        }
        data = self.ok(self.client.post('/api/admin/orders/dispatch/', dispatch_request, format='json'))
        self.assertEqual(self.client.post('/api/admin/orders/dispatch/', dispatch_request, format='json').data['code'], 409)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)
        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.get(pk=data['id'])
        for user in (self.provider, second):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        for user in (self.provider, second):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        for user in (self.provider, second):
            self.login(user)
            report = self.ok(self.client.post('/api/wallet/reports/', {'order_id': order.pk}))
            self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/", {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/submit/"))
            self.login(self.admin)
            self.ok(self.client.post(f"/api/admin/reports/{report['id']}/approve/"))
            self.settle_after_window()
            if user.pk == self.provider.pk:
                self.assertEqual(Wallet.objects.get(user=self.provider).balance, 4000)
                self.assertEqual(Wallet.objects.get(user=second).balance, 0)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 4000)
        self.assertEqual(Wallet.objects.get(user=second).balance, 4000)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)

    def test_zero_base_double_member_can_report_and_does_not_block_settlement(self):
        second = make_provider()
        account = get_or_create_account_for_legacy_user(second)
        self.accounts[second.pk] = account
        profile = second.escort_profile
        profile.account = account
        profile.save(update_fields=['account'])
        get_wallet(account=account, user=second)
        self.service.price = 1
        self.service.save(update_fields=['price'])
        self.ok(self.recharge())
        # Preserve an already-paid historical total-price DOUBLE order. New
        # double packages now require per-person price x 2, but historical
        # odd/zero shares must still fulfill and settle without being rewritten.
        from orders.tests.factories import make_order
        order = make_order(self.boss, service=self.service, provider=self.provider,
            customer_account=self.accounts[self.boss.pk], provider_account=self.accounts[self.provider.pk],
            amount=1, original_amount=1, provider_income=1, shop_income=0,
            commission_rate=0, escort_mode='DOUBLE', status='GRABBED',
            settlement_mode='REPORT_APPROVAL', required_provider_count=None)
        Order.objects.filter(pk=order.pk).update(required_provider_count=None)
        for user, member_account, base in [(self.provider,self.accounts[self.provider.pk],1),(second,account,0)]:
            OrderProvider.objects.create(order=order, provider=user, provider_account=member_account,
                settlement_base=base, provider_income=base, commission_rate=0)
        boss_wallet = Wallet.objects.get(user=self.boss)
        before = boss_wallet.balance
        boss_wallet.balance -= 1
        boss_wallet.save(update_fields=['balance'])
        Transaction.objects.create(wallet=boss_wallet, order=order, tx_type='PAY', amount=-1,
            balance_before=before, balance_after=boss_wallet.balance)
        self.finish(order)
        self.assertEqual(list(order.providers.order_by('id').values_list('settlement_base', flat=True)), [1, 0])
        self.assertEqual(ProviderReport.objects.filter(order=order).count(), 2)
        for user in (self.provider, second):
            self.login(user)
            report = ProviderReport.objects.get(order=order, provider=user)
            for kind in ('ENTRY', 'COMPLETION', 'RESULT'):
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {
                    'kind': kind, 'image': screenshot(),
                }, format='multipart'))
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
            self.settle_after_window()
            if user == self.provider:
                order.refresh_from_db()
                self.assertIsNone(order.settled_at)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 1)
        self.assertEqual(Wallet.objects.get(user=second).balance, 0)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)

    def test_recharge_rollback_allows_same_request_after_database_failure(self):
        get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
        with patch('console.views_orders.Transaction.objects.create', side_effect=RuntimeError('simulated ledger failure')):
            with self.assertRaises(RuntimeError):
                self.recharge()
        self.assertEqual(RechargeRecord.objects.count(), 0)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 0)
        self.ok(self.recharge())
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 21000)

    def test_report_result_images_can_only_be_removed_by_owner_before_review(self):
        report = self.finish(self.new_order())
        data = self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        image_id = data['result_images'][0]['id']
        path = f'/api/wallet/reports/{report.pk}/images/{image_id}/'
        self.login(self.boss)
        self.assertNotEqual(self.client.delete(path).data['code'], 0)
        self.assertEqual(report.result_images.count(), 1)
        self.login(self.provider)
        self.ok(self.client.delete(path))
        self.assertEqual(report.result_images.count(), 0)
        self.assertEqual(self.client.post(f'/api/wallet/reports/{report.pk}/submit/').data['code'], 400)
        data = self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.assertEqual(self.client.delete(f"/api/wallet/reports/{report.pk}/images/{data['result_images'][0]['id']}/").data['code'], 400)
        self.assertEqual(report.result_images.count(), 1)

    def test_refund_after_service_before_audit_prevents_later_settlement(self):
        order = self.new_order()
        report = self.finish(order)
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order.pk}/refund/', {'reason': '客服确认终止服务'}))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 21000)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.login(self.provider)
        self.assertEqual(self.client.post(f'/api/wallet/reports/{report.pk}/submit/').data['code'], 400)
        self.login(self.admin)
        self.assertNotEqual(self.client.post(f'/api/admin/orders/{order.pk}/refund/', {'reason': '重复退款'}).data['code'], 0)

    @skipUnless(os.environ.get('PILOT_RELEASE_TRANSFER_FORMAL') == '1',
                '默认转单正式链未贯通（18-盘点转单分段收敛），抽成快照守卫保持关闭；最终联调启用')
    def test_transfer_defers_old_and_new_provider_income_until_audit(self):
        from orders.services import count_active_orders
        second = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        account = get_or_create_account_for_legacy_user(second)
        account.openid = f'release-flow-transfer-{account.pk}'
        account.is_openid_bound = True
        account.save(update_fields=['openid', 'is_openid_bound'])
        self.accounts[second.pk] = account
        profile = second.escort_profile
        profile.account = account
        profile.save(update_fields=['account'])
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order.pk}/transfer/', {'transfers': [{
            'old_provider_id': self.accounts[self.provider.pk].pk, 'new_provider_id': account.pk,
            'split_type': 'PERCENT', 'split_value': 50, 'penalty': 0,
        }]}, format='json'))
        self.assertEqual(count_active_orders(self.accounts[self.provider.pk]), 0)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.login(self.provider)
        stats = self.ok(self.client.get('/api/users/provider-stats/'))
        self.assertEqual(stats['active_orders'], 0)
        self.login(second)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        for user in (self.provider, second):
            self.login(user)
            report = ProviderReport.objects.get(provider=user, order=order)
            for kind in ('ENTRY', 'COMPLETION', 'RESULT'):
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': kind, 'image': screenshot()}, format='multipart'))
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
            self.settle_after_window()
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 4000)
        self.assertEqual(Wallet.objects.get(user=second).balance, 4000)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)
