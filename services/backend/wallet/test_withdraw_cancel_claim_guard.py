"""客服认领初审后，陪玩本人不能再取消提现解冻。"""
from django.test import override_settings
from django.core.cache import cache
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider
from wallet.models import (IdempotencyKey, SystemConfig, WithdrawalRelease, WithdrawRequest)
from wallet.services import get_wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PLATFORM_IDENTITY_ENABLED=True,
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'withdraw-cancel-claim-guard'}})
class WithdrawCancelClaimGuardTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.provider = make_provider()
        self.admin = make_console_user(['withdraw:view', 'withdraw:audit'])
        self.account = get_or_create_account_for_legacy_user(self.provider)
        admin_account = get_or_create_account_for_legacy_user(self.admin)
        self.admin.admin_membership.account = admin_account
        self.admin.admin_membership.save(update_fields=['account'])
        self.provider.escort_profile.account = self.account
        self.provider.escort_profile.save(update_fields=['account'])
        self.wallet = get_wallet(user=self.provider, account=self.account)
        self.wallet.balance = 60000
        self.wallet.save(update_fields=['balance'])
        SystemConfig.objects.update_or_create(key='withdraw_tax_rate', defaults={'value': '2'})
        self.provider_client = self.client_for(self.account)
        self.staff_client = self.client_for(admin_account)
        self.manager = make_console_user(['withdraw:view', 'withdraw:release'])
        manager_account = get_or_create_account_for_legacy_user(self.manager)
        self.manager.admin_membership.account = manager_account
        self.manager.admin_membership.save(update_fields=['account'])
        self.manager_client = self.client_for(manager_account)

    @staticmethod
    def client_for(account):
        token, _ = issue_account_tokens(account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        return client

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data

    def apply(self, key):
        payee = self.ok(self.provider_client.put('/api/wallet/withdraw-accounts/WECHAT/', {
            'payee_account': f'guard-account-{key}', 'payee_name': '本地测试',
            'expected_id': 0, 'expected_version': 0}, format='json'))['data']
        created = self.ok(self.provider_client.post('/api/wallet/withdraw/', {
            'amount': 20000, 'withdrawal_account_id': payee['id'],
            'expected_payee_version': payee['version'], 'client_request_id': key}, format='json'))['data']['request']
        self.wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (40000, 20000))
        return created

    def current(self, withdraw_id):
        rows = self.ok(self.provider_client.get('/api/wallet/withdraw/'))['data']['requests']
        return next(row for row in rows if row['id'] == withdraw_id)

    def claim(self, withdraw_id):
        return self.ok(self.staff_client.post(f'/api/admin/withdrawals/{withdraw_id}/claim/'))['data']

    def cancel(self, withdraw_id, key):
        return self.provider_client.post(f'/api/wallet/withdraw/{withdraw_id}/cancel/',
                                         {'client_request_id': key}, format='json')

    def test_owner_cancels_before_any_claim(self):
        created = self.apply('guard-unclaimed')
        self.assertEqual((created['processing'], created['can_cancel']), (False, True))
        self.ok(self.cancel(created['id'], 'guard-cancel-unclaimed'))
        self.wallet.refresh_from_db()
        row = WithdrawRequest.objects.get(pk=created['id'])
        self.assertEqual((row.status, self.wallet.balance, self.wallet.frozen_amount), ('CANCELLED', 60000, 0))
        self.assertEqual(WithdrawalRelease.objects.filter(withdrawal=row).count(), 1)
        self.assertEqual(self.current(created['id'])['can_cancel'], False)

    def test_claimed_withdrawal_cannot_be_cancelled_by_the_owner(self):
        created = self.apply('guard-claimed')
        self.claim(created['id'])
        row = WithdrawRequest.objects.get(pk=created['id'])
        self.assertEqual(row.status, 'PENDING')
        self.assertTrue(row.claimed_by_account_id)
        listed = self.current(created['id'])
        self.assertEqual((listed['status'], listed['processing'], listed['can_cancel']), ('PENDING', True, False))

        response = self.cancel(created['id'], 'guard-cancel-claimed')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 409)
        self.assertIn('客服认领', response.data['msg'])

        row.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual((row.status, self.wallet.balance, self.wallet.frozen_amount), ('PENDING', 40000, 20000))
        self.assertFalse(WithdrawalRelease.objects.filter(withdrawal=row).exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id='guard-cancel-claimed').exists())

    def test_owner_can_cancel_again_after_staff_releases_the_claim(self):
        created = self.apply('guard-released')
        claim = self.claim(created['id'])
        self.ok(self.manager_client.post(f"/api/admin/withdrawals/{created['id']}/release-claim/", {
            'confirmed_unpaid': True, 'reason': '隔离验收已核实未打款',
            'expected_claimed_by_account': claim['claimed_by_account'],
            'expected_claimed_at': claim['claimed_at']}, format='json'))
        listed = self.current(created['id'])
        self.assertEqual((listed['processing'], listed['can_cancel']), (False, True))
        self.ok(self.cancel(created['id'], 'guard-cancel-released'))
        self.wallet.refresh_from_db()
        self.assertEqual((WithdrawRequest.objects.get(pk=created['id']).status,
                          self.wallet.balance, self.wallet.frozen_amount), ('CANCELLED', 60000, 0))

    def test_staff_rejection_after_claim_still_releases_the_freeze(self):
        created = self.apply('guard-staff-reject')
        claim = self.claim(created['id'])
        self.ok(self.staff_client.post(f"/api/admin/withdrawals/{created['id']}/reject/", {
            'audit_remark': '核实未打款，按未付取消', 'expected_claimed_at': claim['claimed_at']}, format='json'))
        row = WithdrawRequest.objects.get(pk=created['id'])
        self.wallet.refresh_from_db()
        self.assertEqual((row.status, self.wallet.balance, self.wallet.frozen_amount), ('REJECTED', 60000, 0))
        release = WithdrawalRelease.objects.get(withdrawal=row)
        self.assertEqual(release.actor_kind, 'STORE')
