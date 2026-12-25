"""Paid service income follows a claimed and released withdrawal to its receipt."""

from django.test import override_settings, skipUnlessDBFeature
from datetime import timedelta
from rest_framework.test import APITransactionTestCase, APIClient

from common import integration_gates
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Order
from orders.tests.factories import make_console_user
from orders.tests import test_release_flow as flow
from wallet.models import SystemConfig, Transaction, Wallet, WithdrawRequest


@integration_gates.ordinary_settlement
@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
                   PLATFORM_IDENTITY_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class OrderIncomeWithdrawalJourneyTest(APITransactionTestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    finish = flow.ReleaseFlowTest.finish

    def zero_service_clocks(self):
        import json
        SystemConfig.objects.update_or_create(key='settlement_clock_rules', defaults={
            'value': json.dumps({'aftersale_hours': 0, 'income_freeze_hours': 0, 'version': 1})})

    def platform_finance_client(self):
        from stores.models import PlatformAccount, PlatformRoleGrant
        from stores.platform_auth import issue_tokens
        actor = PlatformAccount.objects.create(username=f'withdraw-fin-{self._testMethodName[:20]}',
                                               phone='13800009911', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role=PlatformRoleGrant.Role.FINANCE, scope_slug='*')
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def finish_platform_payout(self, finance, slug, request_id, reference):
        row = WithdrawRequest.objects.get(pk=request_id)
        app = finance.post(f'/api/admin/platform/withdrawals/{slug}/{request_id}/approve',
                           {'client_request_id': f'{reference}-approve'}, format='json')
        self.assertEqual((app.status_code, app.data.get('code'), app.data.get('data', {}).get('status')),
                         (200, 0, 'PLATFORM_APPROVED'), app.data)
        row.refresh_from_db()
        paid_at = (row.platform_reviewed_at + timedelta(microseconds=1000)).isoformat()
        paid = finance.post(f'/api/admin/platform/withdrawals/{slug}/{request_id}/paid',
                            {'client_request_id': f'{reference}-paid', 'payout_reference': reference,
                             'paid_amount_fen': row.payout_fen, 'paid_at': paid_at}, format='json')
        self.assertEqual((paid.status_code, paid.data.get('code'), paid.data.get('data', {}).get('status')),
                         (200, 0, 'PAID'), paid.data)
        return row

    @skipUnlessDBFeature('has_select_for_update')
    def test_real_order_income_then_two_staff_compete_for_withdrawal(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import close_old_connections
        from engagement.tasks import confirm_due_consumption

        self.service.price = 30000
        self.service.save(update_fields=['price'])
        self.zero_service_clocks()
        self.login(self.admin)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {'account_id':self.accounts[self.boss.pk].pk,
            'amount':50000, 'gift_amount':0, 'trade_no':'claim-race-real-order', 'proof_image':flow.screenshot(),
            'client_request_id':'claim-race-real-funding'}, format='multipart'))
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {'service_id':self.service.pk,
            'provider_id':self.accounts[self.provider.pk].pk, 'client_request_id':'claim-race-real-order'}, format='json'))
        order = Order.objects.get(pk=data['id'])
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind':'RESULT', 'image':flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        confirm_due_consumption()
        order.refresh_from_db()
        if order.settled_at is None:
            self.fail('0 小时快照下订单报单审核后仍未结算')
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 24000)
        self.login(self.provider)
        payee = self.ok(self.client.put('/api/wallet/withdraw-accounts/WECHAT/', {
            'payee_account':'ISOLATED-ORDER-RACE', 'payee_name':'隔离测试', 'expected_id':0, 'expected_version':0,
        }, format='json'))
        request = self.ok(self.client.post('/api/wallet/withdraw/', {'amount':20000,
            'withdrawal_account_id':payee['id'], 'expected_payee_version':payee['version'],
            'client_request_id':'claim-race-real-withdraw'}, format='json'))['request']
        accounts = []
        for _ in range(2):
            user = make_console_user(['withdraw:view', 'withdraw:audit'])
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            accounts.append(account)
        barrier = Barrier(2)
        claim_tokens = {account.pk: issue_account_tokens(account)[0] for account in accounts}
        http_host = self.client.defaults.get('HTTP_HOST', 'testserver')
        def claim(account):
            close_old_connections()
            try:
                client = APIClient(HTTP_HOST=http_host)
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + claim_tokens[account.pk])
                barrier.wait(timeout=10)
                response = client.post(f"/api/admin/withdrawals/{request['id']}/claim/")
                return account, response.status_code
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(claim, accounts))
        self.assertEqual(sorted(status for _, status in claims), [200, 409])
        winner = next(account for account, status in claims if status == 200)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(winner)[0])
        claim_data = self.ok(client.get(f"/api/admin/withdrawals/{request['id']}/"))
        self.ok(client.post(f"/api/admin/withdrawals/{request['id']}/approve/", {
            'expected_claimed_at': claim_data['claimed_at']}, format='json'))
        self.assertEqual(WithdrawRequest.objects.get(pk=request['id']).status, 'STORE_APPROVED')
        from stores.context import resolve_store
        slug = resolve_store().slug
        finance = self.platform_finance_client()
        self.finish_platform_payout(finance, slug, request['id'], 'ISOLATED-REAL-ORDER-RACE')
        self.assertEqual(WithdrawRequest.objects.get(pk=request['id']).status, 'PAID')
        wallet = Wallet.objects.get(account=self.accounts[self.provider.pk])
        self.assertEqual((wallet.balance, wallet.frozen_amount), (4000, 0))
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='WITHDRAW', status='SUCCESS').count(), 1)

    def test_service_income_claim_release_and_payout(self):
        self.run_journey(club_rules=False)

    def test_deposit_and_frozen_service_income_before_withdrawal(self):
        self.run_journey(club_rules=True)

    def run_journey(self, *, club_rules):
        self.service.price = 30000
        self.service.save(update_fields=['price'])
        SystemConfig.objects.update_or_create(key='withdraw_tax_rate', defaults={'value': '2'})
        if club_rules:
            SystemConfig.objects.update_or_create(key='club_income_rules_enabled', defaults={'value': '1'})
            profile = self.provider.escort_profile
            profile.account = self.accounts[self.provider.pk]
            profile.deposit_mode = 'EARNINGS'
            profile.deposit_business_cycle = self.accounts[self.provider.pk].business_cycle
            profile.save(update_fields=['account', 'deposit_mode', 'deposit_business_cycle'])
            initial_deposit_paid = profile.deposit_paid
        self.zero_service_clocks()
        self.login(self.admin)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.accounts[self.boss.pk].pk, 'amount': 50000, 'gift_amount': 0,
            'trade_no': 'order-income-withdraw-receipt', 'proof_image': flow.screenshot(),
            'client_request_id': 'order-income-withdraw-recharge',
        }, format='multipart'))
        self.login(self.boss)
        created = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'order-income-withdraw-order',
        }, format='json'))
        order = Order.objects.get(pk=created['id'])
        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'player_dashboard:view']
        role.save(update_fields=['permissions'])
        from engagement.tasks import confirm_due_consumption
        confirm_due_consumption()
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        if club_rules:
            from wallet.models import IncomeHold
            from wallet.tasks import release_due_provider_income
            profile = self.provider.escort_profile
            profile.refresh_from_db()
            # 当前 service_settlement 固定 hold_hours=0：单抵在结算时扣押金部分，余款直接入可用，不再二次冻结。
            self.assertFalse(IncomeHold.objects.filter(income_transaction__order=order).exists())
            self.assertEqual(profile.deposit_paid, initial_deposit_paid + 14400)
            wallet = Wallet.objects.get(user=self.provider)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (9600, 0))
            secondary = self.ok(self.client.get('/api/admin/dashboard/player'))['secondary']
            self.assertEqual(secondary['total_deposit'], initial_deposit_paid + 14400)
            self.assertEqual(release_due_provider_income(), 0)
            self.assertEqual(Wallet.objects.get(user=self.provider).balance, 9600)
        else:
            self.assertEqual(Wallet.objects.get(user=self.provider).balance, 24000)
        settled_balance = Wallet.objects.get(user=self.provider).balance
        self.assertEqual(confirm_due_consumption(), 0)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, settled_balance)

        self.login(self.provider)
        payee = self.ok(self.client.put('/api/wallet/withdraw-accounts/WECHAT/', {
            'payee_account': 'ISOLATED-ACCOUNT', 'payee_name': '隔离测试', 'expected_id': 0, 'expected_version': 0,
        }, format='json'))
        amount = 6000 if club_rules else 20000
        actual = 5880 if club_rules else 19600
        requested = self.ok(self.client.post('/api/wallet/withdraw/', {'amount': amount,
            'withdrawal_account_id': payee['id'], 'expected_payee_version': payee['version'],
            'client_request_id': 'order-income-withdraw-request'}, format='json'))['request']
        request_id = requested['id']
        self.assertEqual((requested['status'], requested['processing'], requested['actual_amount']), ('PENDING', False, actual))
        remaining = 3600 if club_rules else 4000
        self.assertEqual((Wallet.objects.get(user=self.provider).balance, Wallet.objects.get(user=self.provider).frozen_amount), (remaining, amount))

        first_user = make_console_user(['withdraw:view', 'withdraw:audit'])
        manager_user = make_console_user(['withdraw:view', 'withdraw:release'])
        staff = []
        for user in (first_user, manager_user):
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            staff.append(client)
        first, manager = staff
        first_claim = self.ok(first.post(f'/api/admin/withdrawals/{request_id}/claim/'))
        self.assertTrue(next(row for row in self.ok(self.client.get('/api/wallet/withdraw/'))['requests'] if row['id'] == request_id)['processing'])
        self.ok(manager.post(f'/api/admin/withdrawals/{request_id}/release-claim/', {
            'confirmed_unpaid': True, 'reason': '已核实未打款',
            'expected_claimed_by_account': first_claim['claimed_by_account'], 'expected_claimed_at': first_claim['claimed_at'],
        }, format='json'))
        self.assertFalse(next(row for row in self.ok(self.client.get('/api/wallet/withdraw/'))['requests'] if row['id'] == request_id)['processing'])
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'withdraw:view', 'withdraw:audit', 'dashboard:view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        claim = self.ok(self.client.post(f'/api/admin/withdrawals/{request_id}/claim/'))
        self.ok(self.client.post(f'/api/admin/withdrawals/{request_id}/approve/', {
            'expected_claimed_at': claim['claimed_at'],
        }, format='json'))
        from stores.context import resolve_store
        slug = resolve_store().slug
        finance = self.platform_finance_client()
        self.finish_platform_payout(finance, slug, request_id, 'ISOLATED-OFFLINE-PAYOUT')
        dashboard = self.ok(self.client.get('/api/admin/dashboard/stats'))
        self.assertEqual(dashboard['pending_withdraw_total'], 0)
        if club_rules:
            secondary = self.ok(self.client.get('/api/admin/dashboard/player'))['secondary']
            self.assertEqual((secondary['total_deposit'], secondary['total_wallet'], secondary['frozen_amount'], secondary['settled_salary']),
                             (initial_deposit_paid + 14400, remaining, 0, amount))
        self.login(self.provider)
        receipt = next(row for row in self.ok(self.client.get('/api/wallet/withdraw/'))['requests'] if row['id'] == request_id)
        self.assertEqual((receipt['status'], receipt['actual_amount'], receipt['payout_reference']),
                         ('PAID', actual, 'ISOLATED-OFFLINE-PAYOUT'))
        wallet = Wallet.objects.get(user=self.provider)
        self.assertEqual((wallet.balance, wallet.frozen_amount), (remaining, 0))
