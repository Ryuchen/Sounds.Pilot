from unittest import skipUnless
from django.db import connection
from django.test import override_settings
from rest_framework.test import APITestCase
from common import integration_gates
from club_accounts.services import get_or_create_account_for_legacy_user
from orders.models import Order
from orders.tests import test_release_flow as flow
from orders.tests import test_segment_reports as segments
from orders.tests.factories import make_provider
from wallet.models import SystemConfig, Wallet


SEGMENT_TRANSFER = dict(
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True,
    SEGMENT_STANDARD_TRANSFER_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
)


class TransferredService:
    replacement = segments.SegmentReportsTest.replacement
    transfer = segments.SegmentReportsTest.transfer

    def start_transferred_service(self):
        from orders.models import OrderParticipationSegment
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'support:edit']
        role.save(update_fields=['permissions'])
        order, incoming, old = segments.SegmentReportsTest.prepare(self)
        old.refresh_from_db()
        self.assertTrue(old.completion_image)
        current = OrderParticipationSegment.objects.get(attribution__order=order, released_at__isnull=True)
        self.login(incoming)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/participation-start/',
            {'segment_id': current.pk, 'entry_image': flow.screenshot()}, format='multipart'))
        self.assertFalse(order.providers.filter(settled_at__isnull=False).exists())
        self.assertEqual(list(order.transactions.values_list('tx_type', flat=True)), ['PAY'])
        return order, incoming

    def open_transfer_case(self, order, incoming):
        self.login(self.admin)
        return self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [self.accounts[incoming.pk].pk],
            'reason': '老板联系后申请协商', 'client_request_id': 'transfer-hold',
        }, format='json'))


@override_settings(ORDER_SETTLEMENT_MODE='COMPLETION', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False)
class NegotiatedTransferRefundTest(TransferredService, APITestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order

    def test_open_case_blocks_completion_and_transfer_for_legacy_settled_seat(self):
        from django.utils import timezone
        from orders.models import OrderProvider

        order = self.new_order()
        self.login(self.provider)
        url = f'/api/orders/orders/{order.pk}/'
        self.ok(self.client.post(url + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        # 历史席位状态仅用于验证阻断，不通过关闭的旧转单路径入账。
        now = timezone.now()
        current = order.providers.get()
        current.settlement_base //= 2
        current.provider_income //= 2
        current.save(update_fields=['settlement_base', 'provider_income'])
        OrderProvider.objects.create(order=order, provider=make_provider(), released_at=now, settled_at=now,
                                     settlement_base=current.settlement_base, provider_income=current.provider_income,
                                     commission_rate=current.commission_rate)
        self.login(self.boss)
        case = self.ok(self.client.post(url + 'aftersale/', {
            'reason': '核对历史席位', 'client_request_id': 'legacy-transfer-case',
        }, format='json'))
        self.login(self.provider)
        before = list(order.transactions.values_list('pk', flat=True))
        self.assertNotIn('COMPLETE', self.ok(self.client.get(url))['allowed_actions'])
        denied = self.client.post(url + 'complete/', {'completion_image': flow.screenshot()}, format='multipart')
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertIn('售后处理中', denied.data['msg'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'IN_SERVICE')
        self.assertIn('售后处理中', order.service_transfer_error())
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '继续服务'}, format='json'))
        self.assertEqual(order.service_transfer_error(), '')
        self.login(self.provider)
        self.assertIn('COMPLETE', self.ok(self.client.get(url))['allowed_actions'])

    def prepare_transfer(self):
        incoming = make_provider()
        self.accounts[incoming.pk] = get_or_create_account_for_legacy_user(incoming)
        incoming.escort_profile.account = self.accounts[incoming.pk]
        incoming.escort_profile.save(update_fields=['account'])
        order = self.new_order()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order.pk}/transfer/', {'transfers': [{
            'old_provider_id': self.accounts[self.provider.pk].pk, 'new_provider_id': self.accounts[incoming.pk].pk,
            'split_type': 'PERCENT', 'split_value': 40, 'penalty_amount': 0}], 'reason': '隔离转单'}, format='json'))
        for user in (self.provider, incoming):
            self.login(user)
            reports = self.ok(self.client.get('/api/wallet/reports/'))
            report = next((row for row in reports if row['order_id'] == order.pk), None)
            if not report:
                report = self.ok(self.client.post('/api/wallet/reports/', {'order_id': order.pk}, format='json'))
            for kind in ('ENTRY',):
                self.ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/",
                    {'kind': kind, 'image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        return order, incoming

    @integration_gates.segment_transfer
    def test_boss_aftersale_during_transfer_ends_with_negotiated_refund(self):
        order, incoming = self.prepare_transfer()
        self.login(self.boss)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertTrue(detail['can_aftersale'])
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '服务中协商终止', 'client_request_id': 'negotiated-boss-case',
        }, format='json'))
        self.assertEqual(case['status'], 'OPEN')
        self.login(self.admin)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocation = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or
                       row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '服务中协商退款',
                   'client_request_id': 'negotiated-boss-case-refund', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertTrue(preview['eligible'], preview)
        payload['plan_token'] = preview['plan_token']
        self.ok(self.client.post(base + 'negotiated-refund/', payload, format='json'))
        for user in (self.boss, self.provider, incoming, self.admin):
            self.login(user)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual((detail['status'], detail['payment_status'], detail['aftersale_status']),
                             ('CANCELLED', 'PARTIALLY_REFUNDED', 'PARTIALLY_REFUNDED'))
        self.login(self.boss)
        result = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/aftersale/'))
        self.assertEqual((result['status'], result['resolution']), ('PARTIALLY_REFUNDED', '服务中协商退款'))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 16000)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 2200)
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 1800)
        self.login(self.admin)
        self.ok(self.client.post(base + 'negotiated-refund/', payload, format='json'))
        self.assertEqual(order.refund_records.count(), 1)

    @override_settings(**SEGMENT_TRANSFER)
    def test_completion_waits_until_in_service_aftersale_is_resolved(self):
        order, incoming = self.start_transferred_service()
        case = self.open_transfer_case(order, incoming)
        self.login(incoming)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        result = self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                  {'completion_image': flow.screenshot()}, format='multipart')
        self.assertEqual(result.data['code'], 400, result.data)
        self.assertIn('售后处理中', result.data['msg'])
        self.assertNotIn('COMPLETE', detail['allowed_actions'])
        self.assertEqual(detail['completion_block_reason'], '售后处理中，暂不能结单，请等待客服处理')
        order.refresh_from_db()
        self.assertEqual(order.status, 'IN_SERVICE')
        self.assertIsNone(order.settled_at)
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'OPEN')
        self.login(self.provider)
        previous = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertNotIn('COMPLETE', previous['allowed_actions'])
        self.assertEqual(previous['completion_block_reason'], '')
        self.login(self.admin)
        denied = self.client.post(f'/api/admin/orders/{order.pk}/complete/', {}, format='json')
        self.assertEqual(denied.data['code'], 400, denied.data)
        self.assertIn('售后处理中', denied.data['msg'])
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                  {'resolution': '双方协商继续服务'}, format='json'))
        self.login(incoming)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIn('COMPLETE', detail['allowed_actions'])
        self.assertEqual(detail['completion_block_reason'], '')
        self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                  {'completion_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        self.assertIsNone(order.settled_at)
        self.assertEqual(list(order.transactions.values_list('tx_type', flat=True)), ['PAY'])

    @override_settings(**SEGMENT_TRANSFER)
    def test_previous_segment_case_does_not_block_replacement(self):
        from orders.models import AfterSale, OrderParticipationSegment
        order, incoming = self.start_transferred_service()
        previous = OrderParticipationSegment.objects.get(attribution__order=order, released_at__isnull=False)
        AfterSale.objects.create(order=order, account=self.accounts[self.boss.pk], reason='仅核对转出段',
                                 affected_provider_account_ids=[previous.provider_account_id],
                                 affected_segment_ids=[previous.pk])
        order.refresh_from_db()
        self.assertEqual(order.service_transfer_error(), '')
        self.login(incoming)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertIn('COMPLETE', detail['allowed_actions'])
        self.assertEqual(detail['completion_block_reason'], '')

    @override_settings(**SEGMENT_TRANSFER)
    def test_another_transfer_waits_until_aftersale_is_resolved(self):
        order, incoming = self.start_transferred_service()
        replacement = self.replacement('再次接手陪玩')
        account = self.accounts[replacement.pk]
        case = self.open_transfer_case(order, incoming)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        share = {'retained': 3000, 'transferred': 3000, 'agreement': '双方确认再次转单份额'}
        before = list(order.transactions.values_list('pk', flat=True))
        denied = self.transfer(order.pk, incoming, replacement, original_share=share)
        self.assertEqual(denied.data['code'], 400, denied.data)
        self.assertIn('售后处理中', denied.data['msg'])
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
        self.assertEqual(detail['service_action_block_reason'], '售后处理中，请先处理售后再结单或转单')
        self.assertFalse(order.providers.filter(provider_account=account).exists())
        self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                  {'resolution': '协商后继续服务'}, format='json'))
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(detail['service_action_block_reason'], '')
        self.ok(self.transfer(order.pk, incoming, replacement, original_share=share))
        self.assertTrue(order.providers.filter(provider_account=account, released_at__isnull=True).exists())
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)

    @integration_gates.segment_transfer
    def test_negotiated_partial_and_idempotency(self):
        order, incoming = self.prepare_transfer()
        self.login(self.provider)
        transferred = self.ok(self.client.get('/api/orders/orders/', {'status':'in_progress'}))
        row = next(row for row in transferred if row['id'] == order.pk)
        self.assertTrue(row['my_assignment_released'])
        self.assertEqual(row['my_assignment_departure'], 'TRANSFERRED')
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(detail['my_assignment_departure'], 'TRANSFERRED')
        self.login(self.admin)
        base = f'/api/admin/orders/{order.pk}/'
        options = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        amounts = {self.accounts[self.provider.pk].pk: 1000, self.accounts[incoming.pk].pk: 3000}
        allocation = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' else amounts[row['account_id']]} for row in options]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '履约协商', 'client_request_id': 'negotiated-1', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertTrue(preview['eligible'], preview)
        self.assertEqual(preview['recovery_total'], 1000)
        payload['plan_token'] = preview['plan_token']
        unreviewed = self.client.post(base + 'negotiated-refund/', dict(payload, reviewed=False), format='json')
        self.assertEqual(unreviewed.data['errorCode'], 'REFUND_REVIEW_REQUIRED')
        self.assertFalse(order.refund_records.exists())
        result = self.ok(self.client.post(base + 'negotiated-refund/', payload, format='json'))
        self.assertEqual((result['status'], result['payment_status'], result['refund_summary']['amount']), ('CANCELLED', 'PARTIALLY_REFUNDED', 5000))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 16000)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 2200)
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 1800)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        dashboard = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual(dashboard['income_review']['order_count'], 0)
        income = {row['escort_no']: row['value'] for row in dashboard['rank']['income']}
        self.assertEqual(income[self.provider.escort_profile.escort_no], 2200)
        self.assertEqual(income[incoming.escort_profile.escort_no], 1800)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual(refund.recovered_amount, 1000)
        recovery = refund.recovery_lines.get(source='INCOME')
        self.assertEqual((recovery.original_transaction.amount, recovery.reversal_transaction.amount), (3200, -1000))
        self.assertEqual(recovery.reversal_transaction.reversal_of_id, recovery.original_transaction_id)
        money = order.transactions.filter(status='SUCCESS', tx_type__in=['PAY', 'REFUND', 'INCOME', 'SHOP_INCOME'])
        self.assertEqual(sum(money.values_list('amount', flat=True)), 0)
        self.assertEqual(money.get(tx_type='SHOP_INCOME').amount, 1000)
        self.assertEqual(order.transactions.filter(tx_type='REFUND').count(), 1)
        self.ok(self.client.post(base + 'negotiated-refund/', payload, format='json'))
        self.assertEqual(order.transactions.filter(tx_type='REFUND').count(), 1)
        changed = dict(payload, allocations=[dict(item, amount=item['amount']+1) if item['key'] == 'platform' else item for item in allocation])
        self.assertEqual(self.client.post(base + 'negotiated-refund/', changed, format='json').data['errorCode'], 'REFUND_REQUEST_CONFLICT')
        for user in (self.boss, self.provider, incoming):
            self.login(user)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual((detail['status'], detail['refund_summary']['amount']), ('CANCELLED', 5000))
            summary = detail['refund_summary']
            if user != self.boss:
                burden = 1000 if user == self.provider else 3000
                retained = 2200 if user == self.provider else 1800
                self.assertEqual((summary['negotiated_provider_burden'], summary['negotiated_provider_retained']),
                                 (burden, retained))
                report = next(row for row in self.ok(self.client.get('/api/wallet/reports/')) if row['order_id'] == order.pk)
                self.assertEqual((report['refund_summary']['negotiated_provider_burden'],
                                  report['refund_summary']['negotiated_provider_retained']), (burden, retained))
            else:
                self.assertNotIn('negotiated_provider_burden', summary)

    @integration_gates.segment_transfer
    def test_shortfall_and_stale_plan_are_atomic(self):
        order, incoming = self.prepare_transfer()
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '协商处理履约', 'client_request_id': 'negotiated-shortfall-case',
        }, format='json'))
        self.login(self.admin)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocations = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocations, 'reason': '履约协商', 'client_request_id': 'negotiated-short', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        SystemConfig.objects.update_or_create(key='min_withdraw_amount', defaults={'value': '0'})
        self.login(self.provider)
        self.ok(self.client.post('/api/wallet/withdraw/', {'amount': 2700, 'payee_method': 'WECHAT',
            'payee_account': 'LOCAL_TEST_ONLY', 'payee_name': '隔离提现', 'client_request_id': 'negotiated-test-withdraw'}, format='json'))
        self.login(self.admin)
        wallet = Wallet.objects.get(user=self.provider)
        self.assertEqual((wallet.balance, wallet.frozen_amount), (500, 2700))
        before = list(order.transactions.values_list('pk', flat=True))
        result = self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json')
        self.assertEqual(result.data['errorCode'], 'REFUND_RECOVERY_INSUFFICIENT', result.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.refund_records.count()), ('IN_SERVICE', 'PAID', 0))
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'OPEN')
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertFalse(preview['eligible'])
        self.assertEqual(preview['shortfalls'][0]['shortfall'], 500)
        from wallet.models import WithdrawRequest
        role = self.admin.admin_membership.roles.first()
        role.permissions = list(set(role.permissions) | {'withdraw:audit'})
        role.save(update_fields=['permissions'])
        withdrawal = WithdrawRequest.objects.get(account=self.accounts[self.provider.pk], status='PENDING')
        claimed = self.ok(self.client.post(f'/api/admin/withdrawals/{withdrawal.pk}/claim/', {}, format='json'))
        self.ok(self.client.post(f'/api/admin/withdrawals/{withdrawal.pk}/reject/',
            {'audit_remark': '隔离测试退回', 'expected_claimed_at': claimed['claimed_at']}, format='json'))
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.login(self.provider)
        self.ok(self.client.post('/api/wallet/withdraw/', {'amount': 100, 'payee_method': 'WECHAT',
            'payee_account': 'LOCAL_TEST_ONLY', 'payee_name': '隔离提现', 'client_request_id': 'negotiated-stale-withdraw'}, format='json'))
        self.login(self.admin)
        result = self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json')
        self.assertEqual(result.data['errorCode'], 'REFUND_PLAN_CHANGED', result.data)
        self.assertFalse(order.refund_records.exists())

    @integration_gates.segment_transfer
    def test_negotiated_termination_without_completion_images(self):
        order, incoming = self.prepare_transfer()
        order.provider_reports.filter(provider=incoming).update(completion_image='')
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocations = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocations, 'reason': '履约协商', 'client_request_id': 'negotiated-evidence', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertFalse(order.provider_reports.exclude(completion_image='').exists())
        self.assertTrue(preview['eligible'])
        self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'PARTIALLY_REFUNDED'))
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 16000)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 2200)
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 1800)

    @skipUnless(connection.vendor == 'mysql', '普通转单协商的履约段范围须在隔离 MySQL 核验')
    def test_inviter_and_pending_income_follow_freeze_and_deposit_rules(self):
        self.check_transfer_referral(self.accounts[self.provider.pk])

    @skipUnless(connection.vendor == 'mysql', '普通转单协商的履约段范围须在隔离 MySQL 核验')
    def test_account_only_inviter_receives_retained_share_after_transfer_refund(self):
        from club_accounts.models import ClubAccount, LegacyAccountMap
        inviter = ClubAccount.objects.create_account(username='transfer-refund-inviter', account_type='BOSS')
        self.check_transfer_referral(inviter)
        self.assertFalse(LegacyAccountMap.objects.filter(account=inviter).exists())

    act = segments.SegmentReportsTest.act
    review = segments.SegmentReportsTest.review

    @override_settings(**SEGMENT_TRANSFER, BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       ORDINARY_TRANSFER_REFUND_MYSQL_ENABLED=True)
    def check_transfer_referral(self, inviter):
        from datetime import timedelta
        from django.utils import timezone
        from engagement.confirmation import process_order
        from orders.tests.test_segment_settlement_plan import SegmentSettlementPlanTest
        from stores.context import store_context, resolve_store
        self.enterContext(store_context(resolve_store()))
        buyer = self.accounts[self.boss.pk]
        buyer.inviter, buyer.inviter_commission_rate = inviter, 50
        buyer.save(update_fields=['inviter', 'inviter_commission_rate'])
        order, incoming = self.start_transferred_service()
        people = (self.provider, incoming)
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [self.accounts[user.pk].pk for user in people],
            'affected_segment_ids': list(order.original_attribution.segments.order_by('pk').values_list('pk', flat=True)),
            'reason': '双方同意终止', 'client_request_id': 'transfer-hold'}, format='json'))
        path = f"/api/admin/aftersales/{case['id']}/negotiation-"
        proposal = self.ok(self.client.post(path + 'proposal/', {
            'request_id': 'transfer-plan', 'expected_version': 0, 'refund_units': 5000,
            'provider_terms': [{'account_id': self.accounts[user.pk].pk, 'retained_units': amount}
                               for user, amount in zip(people, (1200, 1800))],
            'explanation': '按两段原价份额分担'}, format='json'))
        execution = {'proposal_id': proposal['id'], 'client_request_id': 'transfer-execute'}
        self.assertNotEqual(self.client.post(path + 'execution/', execution, format='json').data['code'], 0)
        self.assertFalse(order.refund_records.exists())
        for actor in (self.boss, *people):
            self.login(actor)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(path + 'execution/', execution, format='json'))
        self.assertEqual(order.refund_records.get().amount, 5000)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 16000)
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        for user in people:
            part = order.original_attribution.segments.get(provider_account=self.accounts[user.pk])
            if not part.completion_image:
                self.login(user)
                self.ok(self.client.post(f'/api/orders/orders/{order.pk}/participation-evidence/',
                    {'segment_id': part.pk, 'completion_image': flow.screenshot()}, format='multipart'))
            SegmentSettlementPlanTest.submit_and_approve(self, order, part, user)
        self.assertFalse(process_order(order.pk))
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        with flow.settlement_time(timezone.now() + timedelta(hours=73)):
            self.assertTrue(process_order(order.pk))
            self.assertFalse(process_order(order.pk))
        self.assertEqual(order.transactions.get(wallet__account=inviter, remark__startswith='推荐分佣').amount, 1000)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 1000)
        self.assertEqual(order.transactions.get(wallet__user=self.provider, remark__startswith='订单收入').amount, 1200)
        incoming.escort_profile.refresh_from_db()
        self.assertEqual(incoming.escort_profile.deposit_paid, 1080)
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 720)

    @integration_gates.segment_transfer
    def test_existing_frozen_and_deposit_income_are_recovered_by_source(self):
        from django.db import transaction
        from wallet.income import hold_provider_income
        order, incoming = self.prepare_transfer()
        SystemConfig.objects.update_or_create(key='club_income_rules_enabled', defaults={'value': '1'})
        with transaction.atomic():
            profile = type(self.provider.escort_profile).objects.select_for_update().get(user=self.provider)
            profile.deposit_mode = 'EARNINGS'
            profile.save(update_fields=['deposit_mode'])
            original = order.transactions.get(tx_type='INCOME', wallet__user=self.provider)
            hold_provider_income(original, profile=profile, hold_hours=72)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocation = [{'key': row['key'], 'amount': 500 if row['role'] == 'PLATFORM' else
                       3000 if row['account_id'] == self.accounts[self.provider.pk].pk else 1500} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '协商冻结收益',
                   'client_request_id': 'negotiated-held', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        recovery = next(row for row in preview['recoveries'] if row['account_id'] == self.accounts[self.provider.pk].pk)
        self.assertEqual((recovery['held_amount'], recovery['deposit_amount'], recovery['available_required']), (1280, 1720, 0))
        self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        profile.refresh_from_db()
        wallet = Wallet.objects.get(user=self.provider)
        self.assertEqual((wallet.balance, wallet.frozen_amount, profile.deposit_paid), (0, 0, 200))
        self.assertEqual(Wallet.objects.get(user=incoming).balance, 3300)
        refund = order.refund_records.get()
        self.assertEqual(refund.recovery_lines.filter(source='HOLD').count(), 1)
        self.assertEqual(refund.recovery_lines.filter(source='DEPOSIT').count(), 2)
        money = order.transactions.filter(status='SUCCESS', tx_type__in=['PAY', 'REFUND', 'INCOME', 'SHOP_INCOME'])
        self.assertEqual(sum(money.values_list('amount', flat=True)), 0)

    @integration_gates.segment_transfer
    def test_legacy_deposit_recovery_registers_auditable_deficit_when_enabled(self):
        from django.db import transaction
        from django.test import override_settings
        from unittest.mock import patch
        from orders.tests.factories import make_provider as make_deposit_provider
        from wallet.income import hold_provider_income
        from wallet.models import RefundDepositDeficit
        self.provider.escort_profile.deposit_paid = 40000
        self.provider.escort_profile.save(update_fields=['deposit_paid'])
        with patch('orders.tests.test_negotiated_transfer_refund.make_provider',
                   side_effect=lambda: make_deposit_provider(deposit_paid=40000)):
            order, incoming = self.prepare_transfer()
        SystemConfig.objects.update_or_create(key='club_income_rules_enabled', defaults={'value':'1'})
        with transaction.atomic():
            profile = type(self.provider.escort_profile).objects.select_for_update().get(user=self.provider)
            profile.deposit_mode = 'EARNINGS'; profile.deposit_paid = 0
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            original = order.transactions.get(tx_type='INCOME', wallet__user=self.provider)
            hold_provider_income(original, profile=profile, hold_hours=72)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocations = [{'key':row['key'], 'amount':500 if row['role'] == 'PLATFORM' else
                        3000 if row['account_id'] == self.accounts[self.provider.pk].pk else 1500} for row in rows]
        payload = {'refund_amount':5000, 'allocations':allocations, 'reason':'隔离测试押金扣减',
                   'client_request_id':'deficit-legacy', 'reviewed':True}
        with override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True):
            preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
            self.assertTrue(preview['eligible'], preview)
            self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        deficit = RefundDepositDeficit.objects.get(refund__order=order)
        self.assertEqual((deficit.amount, deficit.remaining, deficit.account_id),
                         (1720, 1720, self.accounts[self.provider.pk].pk))
        self.assertEqual((deficit.source_provider_transaction.amount, deficit.source_store_transaction.amount), (1720, -1720))

    @integration_gates.segment_transfer
    def test_team_zero_retained_coupon_points_and_vip(self):
        from coupons.models import Coupon, UserCoupon
        from engagement.models import ConsumptionConfirmation, MemberProfile, PointLedger
        from orders.tests.factories import make_boss_type
        teammate = make_provider(display_name='留队陪玩')
        incoming = make_provider(display_name='转入陪玩')
        inviter = make_provider(display_name='独立推荐人')
        for user in (teammate, incoming, inviter):
            self.accounts[user.pk] = get_or_create_account_for_legacy_user(user)
            user.escort_profile.account = self.accounts[user.pk]
            user.escort_profile.save(update_fields=['account'])
        vip = make_boss_type(discount_rate=100)
        boss_account = self.accounts[self.boss.pk]
        boss_account.inviter, boss_account.inviter_commission_rate, boss_account.boss_type = self.accounts[inviter.pk], 50, vip
        boss_account.save(update_fields=['inviter', 'inviter_commission_rate', 'boss_type'])
        self.boss.inviter, self.boss.inviter_commission_rate, self.boss.boss_type = inviter, 50, vip
        self.boss.save(update_fields=['inviter', 'inviter_commission_rate', 'boss_type'])
        self.service.billing_provider_count = 2
        self.service.save(update_fields=['billing_provider_count'])
        coupon = Coupon.objects.create(name='隔离协商券', discount_type='DIRECT', amount=1000)
        self.ok(self.recharge())
        self.login(self.boss)
        self.ok(self.client.post(f'/api/coupons/{coupon.pk}/claim/'))
        voucher = UserCoupon.objects.get(account=boss_account, coupon=coupon)
        created = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'provider_ids': [self.accounts[self.provider.pk].pk, self.accounts[teammate.pk].pk],
            'user_coupon_id': voucher.pk, 'client_request_id': 'negotiated-team-coupon'}, format='json'))
        order = Order.objects.get(pk=created['id'])
        self.assertEqual((order.amount, order.coupon_discount), (19000, 1000))
        for user in (self.provider, teammate):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order.pk}/transfer/', {'transfers': [{
            'old_provider_id': self.accounts[self.provider.pk].pk, 'new_provider_id': self.accounts[incoming.pk].pk,
            'split_type': 'PERCENT', 'split_value': 40, 'penalty_amount': 0}], 'reason': '隔离双陪转单'}, format='json'))
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '双陪服务中协商退款', 'client_request_id': 'negotiated-team-case',
        }, format='json'))
        for user in (teammate, incoming):
            self.login(user)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertNotIn('COMPLETE', detail['allowed_actions'])
            result = self.client.post(f'/api/orders/orders/{order.pk}/complete/',
                                      {'completion_image': flow.screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 400, result.data)
            self.assertIn('售后处理中', result.data['msg'])
        self.assertFalse(order.provider_reports.exclude(completion_image='').exists())
        self.login(self.admin)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        self.assertEqual(len(rows), 5)
        self.assertEqual({row['role'] for row in rows}, {'PROVIDER', 'INVITER', 'PLATFORM'})
        amounts = {self.accounts[self.provider.pk].pk: 'all', self.accounts[incoming.pk].pk: 'all',
                   self.accounts[teammate.pk].pk: 'none'}
        allocations = [{'key': row['key'], 'amount': (row['entitlement'] if amounts.get(row['account_id']) == 'all' else
            0 if amounts.get(row['account_id']) == 'none' else row['entitlement'] // 2)} for row in rows]
        refund_amount = sum(item['amount'] for item in allocations)
        self.assertEqual(refund_amount, 9500)
        profile = MemberProfile.objects.get(account=boss_account)
        points_before = profile.points_balance
        self.assertFalse(PointLedger.objects.filter(order=order).exists())
        self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
        self.assertEqual(sum(order.point_allocations.values_list('amount', flat=True)), order.amount)
        payload = {'refund_amount': refund_amount, 'allocations': allocations, 'reason': '双陪协商',
                   'client_request_id': 'negotiated-team-refund', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertTrue(preview['eligible'], preview)
        self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        order.refresh_from_db()
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'PARTIALLY_REFUNDED')
        voucher.refresh_from_db()
        profile.refresh_from_db()
        boss_account.refresh_from_db()
        self.assertEqual((order.status, voucher.status, profile.points_balance, boss_account.boss_type_id),
                         ('CANCELLED', 'USED', points_before, vip.pk))
        self.assertFalse(PointLedger.objects.filter(order=order).exists())
        self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
        self.assertEqual(sum(order.point_allocations.values_list('refunded_amount', flat=True)), refund_amount)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11500)
        self.assertEqual(Wallet.objects.get(user=inviter).balance, 950)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 950)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        dashboard = self.ok(self.client.get('/api/admin/dashboard/player'))
        self.assertEqual(dashboard['income_review']['order_count'], 0)
        income = {row['escort_no']: row['value'] for row in dashboard['rank']['income']}
        for user in (self.provider, incoming, teammate):
            self.assertEqual(income[user.escort_profile.escort_no], Wallet.objects.get(user=user).balance)
        for user in (self.provider, incoming):
            self.login(user)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(detail['refund_summary']['net_income'], 0)
            self.assertTrue(order.providers.get(provider=user).settled_at)
        self.login(teammate)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        own = next(row for row in rows if row['account_id'] == self.accounts[teammate.pk].pk)
        self.assertEqual(detail['refund_summary']['net_income'], own['entitlement'])
        money = order.transactions.filter(status='SUCCESS', tx_type__in=['PAY', 'REFUND', 'INCOME', 'SHOP_INCOME'])
        self.assertEqual(sum(money.values_list('amount', flat=True)), 0)

    @integration_gates.segment_transfer
    def test_full_refund_all_remainders_zero(self):
        order, incoming = self.prepare_transfer()
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '申请协商全额退款', 'client_request_id': 'negotiated-full-case',
        }, format='json'))
        self.login(self.admin)
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        payload = {'refund_amount': order.amount, 'allocations': [
            {'key': row['key'], 'amount': row['entitlement']} for row in rows],
            'reason': '协商全额终止', 'client_request_id': 'negotiated-all-zero', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertTrue(preview['eligible'])
        result = self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        self.assertEqual((result['status'], result['payment_status']), ('CANCELLED', 'REFUNDED'))
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'REFUNDED')
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 21000)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
        self.assertFalse(order.transactions.filter(wallet__user=incoming, tx_type='INCOME').exists())
        self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
        self.assertEqual(sum(order.point_allocations.values_list('refunded_amount', flat=True)), order.amount)
        self.assertFalse(order.point_allocations.filter(released=False).exists())
        self.assertTrue(all(row['retained'] == 0 for row in order.refund_records.get().negotiated_allocation))
        money = order.transactions.filter(status='SUCCESS', tx_type__in=['PAY', 'REFUND', 'INCOME', 'SHOP_INCOME'])
        self.assertEqual(sum(money.values_list('amount', flat=True)), 0)

    @integration_gates.segment_transfer
    def test_view_only_staff_cannot_access_negotiated_refund(self):
        from orders.tests.factories import make_console_user
        order, _ = self.prepare_transfer()
        viewer = make_console_user(['order:view'])
        self.accounts[viewer.pk] = get_or_create_account_for_legacy_user(viewer)
        viewer.admin_membership.account = self.accounts[viewer.pk]
        viewer.admin_membership.save(update_fields=['account'])
        self.login(viewer)
        base = f'/api/admin/orders/{order.pk}/'
        for method, path in ((self.client.get, 'negotiated-refund-options/'),
                             (self.client.post, 'negotiated-refund-preview/'),
                             (self.client.post, 'negotiated-refund/')):
            response = method(base + path, {}, format='json')
            self.assertIn(response.status_code, (403, 404), response.data)
        self.assertFalse(order.refund_records.exists())

    @integration_gates.segment_transfer
    def test_same_total_changed_allocation_invalidates_signed_plan(self):
        order, incoming = self.prepare_transfer()
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocation = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or
                       row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '协商分摊复核',
                   'client_request_id': 'negotiated-changed', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        changed = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' else
                    1100 if row['account_id'] == self.accounts[self.provider.pk].pk else 2900} for row in rows]
        before = list(order.transactions.values_list('pk', flat=True))
        result = self.client.post(base + 'negotiated-refund/',
            dict(payload, allocations=changed, plan_token=preview['plan_token']), format='json')
        self.assertEqual(result.data['errorCode'], 'REFUND_PLAN_CHANGED', result.data)
        self.assertFalse(order.refund_records.exists())
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)


from django.test import LiveServerTestCase
from rest_framework.test import APIClient


@override_settings(ORDER_SETTLEMENT_MODE='COMPLETION', REQUIRE_ORDER_EVIDENCE_IMAGES=True, LEGACY_FORCE_AUTH_COMPAT=False)
class NegotiatedRefundAdminBrowserTest(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        flow.ReleaseFlowTest.setUp(self)

    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    new_order = flow.ReleaseFlowTest.new_order
    prepare_transfer = NegotiatedTransferRefundTest.prepare_transfer

    @integration_gates.segment_transfer
    def test_admin_shortfall_shows_review_and_blocks_submit(self):
        order, _ = self.prepare_transfer()
        SystemConfig.objects.update_or_create(key='min_withdraw_amount', defaults={'value': '0'})
        self.login(self.provider)
        self.ok(self.client.post('/api/wallet/withdraw/', {'amount': 2700, 'payee_method': 'WECHAT',
            'payee_account': 'LOCAL_TEST_ONLY', 'payee_name': '隔离提现', 'client_request_id': 'negotiated-ui-withdraw'}, format='json'))
        self.login(self.admin)
        wallet = Wallet.objects.get(user=self.provider)
        self.assertEqual((wallet.balance, wallet.frozen_amount), (500, 2700))
        before = list(order.transactions.values_list('pk', flat=True))
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocation = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or
                       row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '隔离场景履约协商',
                   'client_request_id': 'negotiated-ui-shortfall', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertFalse(preview['eligible'])
        self.assertEqual(preview['shortfalls'][0]['shortfall'], 500)
        result = self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json')
        self.assertEqual(result.data['errorCode'], 'REFUND_RECOVERY_INSUFFICIENT', result.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.refund_records.count()), ('IN_SERVICE', 'PAID', 0))
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)

    @integration_gates.segment_transfer
    def test_admin_page_submission_and_three_roles(self):
        order, incoming = self.prepare_transfer()
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '服务中请求协商退款', 'client_request_id': 'admin-ticket-negotiation',
        }, format='json'))
        self.login(self.admin)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(detail['service_action_block_reason'], '售后处理中，请先处理售后再结单或转单')
        base = f'/api/admin/orders/{order.pk}/'
        rows = self.ok(self.client.get(base + 'negotiated-refund-options/'))
        allocation = [{'key': row['key'], 'amount': 1000 if row['role'] == 'PLATFORM' or
                       row['account_id'] == self.accounts[self.provider.pk].pk else 3000} for row in rows]
        payload = {'refund_amount': 5000, 'allocations': allocation, 'reason': '隔离场景履约协商',
                   'client_request_id': 'admin-ticket-negotiation-refund', 'reviewed': True}
        preview = self.ok(self.client.post(base + 'negotiated-refund-preview/', payload, format='json'))
        self.assertTrue(preview['eligible'], preview)
        self.ok(self.client.post(base + 'negotiated-refund/', dict(payload, plan_token=preview['plan_token']), format='json'))
        self.assertEqual(order.aftersales.get(pk=case['id']).status, 'PARTIALLY_REFUNDED')
        for user in (self.boss, self.provider, incoming):
            self.login(user)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual((detail['status'], detail['payment_status'], detail['refund_summary']['amount']),
                             ('CANCELLED', 'PARTIALLY_REFUNDED', 5000))
        for user, burden, retained in ((self.provider, 1000, 2200), (incoming, 3000, 1800)):
            self.login(user)
            summary = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['refund_summary']
            self.assertEqual((summary['negotiated_provider_burden'], summary['negotiated_provider_retained']),
                             (burden, retained))

