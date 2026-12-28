from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_statements, require_disposable_mysql
from console.models import AdminAuditLog
from orders.tests.factories import make_console_user
from site_messages.models import DepositEventNotice
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from users.models import CustomUser, EscortLevel, ProviderRegistration, RecruitmentAdmission, RecruitmentPosition, RecruitmentPositionRule
from users.test_provider_registration import ProviderRegistrationTests
from wallet.book_write_gate import lock_wallet_book_gate
from wallet.models import CashDepositTopup, IdempotencyKey, Transaction, Wallet, WalletBookWriteGate, get_platform_wallet
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class ProviderOpeningCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    url = ProviderRegistrationTests.url
    picture = ProviderRegistrationTests.picture
    identity = ProviderRegistrationTests.identity
    payload = ProviderRegistrationTests.payload

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            MEDIA_ROOT=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))
        self.clients, self.levels, self.actors = {}, {}, {}
        for store, host in ((self.left, 'sl.esports.club'), (self.right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                user = make_console_user(['escort:edit', 'registration:view', 'registration:audit',
                                          'recruitment:view', 'recruitment:assess', 'recruitment:admit'])
                actor = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = actor
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(actor)
                self.clients[store.slug] = (APIClient(HTTP_HOST=host),
                                            APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}'))
                self.actors[store.slug] = actor
                self.levels[store.slug] = EscortLevel.objects.create(name='本店入驻审核等级', commission_rate=20, sort_order=1)

    def application(self, store, **fields):
        public, staff = self.clients[store.slug]
        result = public.post(self.url, self.payload(**fields), format='multipart')
        self.assertEqual(result.status_code, 201, result.data)
        row = ProviderRegistration.objects.get(pk=result.data['data']['id'])
        return row, staff, {
            'revision': row.revision, 'level_id': self.levels[store.slug].pk, 'identity_confirmed': True,
            'deposit_confirmed': True, 'deposit_paid': row.deposit_required + 1,
        }

    def assert_paused(self, response):
        self.assertEqual((response.status_code, response.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), response.data)

    def assert_opened_cash(self, row, body, units):
        receipt = CashDepositTopup.objects.get(source_registration=row)
        wallet = Wallet.objects.get(account_id=receipt.account_id)
        self.assertEqual((wallet.balance, wallet.coin_units_per_coin), (0, units))
        self.assertEqual((receipt.amount, receipt.platform_transaction.amount, receipt.platform_transaction.coin_units_per_coin),
                         (body['deposit_paid'], body['deposit_paid'] * (units // 10), units))
        self.assertEqual(DepositEventNotice.objects.filter(topup=receipt).count(), 1)
        return receipt

    def test_cash_approval_and_staff_opening_obey_only_the_current_store_pause(self):
        opening = {'username': 'direct_provider', 'password': 'isolated-password',
                   'display_name': '隔离后台开户', 'phone': '13900001040'}
        with store_context(self.left):
            row, staff, body = self.application(self.left)
            path = f'/api/admin/provider-registrations/{row.pk}/approve/'
            before = (Wallet.objects.count(), get_platform_wallet().balance)
            self.assertTrue(pause_wallet_writes('provider-open-pause'))
            self.assert_paused(staff.post(path, body, format='json'))
            self.assert_paused(staff.post('/api/admin/escorts/', opening, format='json'))
            self.assertFalse(ClubAccount.objects.filter(username__in=(row.username, opening['username'])).exists())
            self.assertFalse(CustomUser.objects.filter(username__in=(row.username, opening['username'])).exists())
            self.assertFalse(CashDepositTopup.objects.filter(source_registration=row).exists())
            self.assertFalse(DepositEventNotice.objects.exists())
            row.refresh_from_db()
            self.assertEqual(row.status, ProviderRegistration.Status.PENDING)
            self.assertEqual((Wallet.objects.count(), get_platform_wallet().balance), before)
            self.assertTrue(convert_live_wallets(pause_request_id='provider-open-pause')['changed'])

        with store_context(self.right):
            other, right_staff, other_body = self.application(self.right)
            other_path = f'/api/admin/provider-registrations/{other.pk}/approve/'
            original = right_staff.post(other_path, other_body, format='json')
            self.assertEqual(original.status_code, 200, original.data)
            old_receipt = self.assert_opened_cash(other, other_body, 10)
            self.assertEqual(right_staff.post('/api/admin/escorts/', opening, format='json').status_code, 201)
            self.assertEqual(Wallet.objects.get(account__username=opening['username']).coin_units_per_coin, 10)

        with store_context(self.left):
            self.assert_paused(staff.post(path, body, format='json'))
            self.assertTrue(resume_wallet_writes('provider-open-pause', expected_coin_units=100))
            accepted = staff.post(path, body, format='json')
            self.assertEqual(accepted.status_code, 200, accepted.data)
            receipt = self.assert_opened_cash(row, body, 100)
            opened = staff.post('/api/admin/escorts/', opening, format='json')
            self.assertEqual(opened.status_code, 201, opened.data)
            self.assertEqual(Wallet.objects.get(account__username=opening['username']).coin_units_per_coin, 100)
            self.assertEqual(get_platform_wallet().balance, body['deposit_paid'] * 10)
            self.assertTrue(pause_wallet_writes('provider-open-replay'))
            self.assertEqual(staff.post(path, body, format='json').data, accepted.data)
            self.assertEqual(AdminAuditLog.objects.filter(path=path, status_code=200).count(), 1)
            CashDepositTopup.objects.filter(pk=receipt.pk).update(account_business_cycle=2)
            Transaction.objects.filter(pk=receipt.platform_transaction_id).update(deposit_business_cycle=2)
            conflict = staff.post(path, body, format='json')
            self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                             (409, 'REGISTRATION_DEPOSIT_REVIEW'), conflict.data)
            self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT_INCOME').count(), 1)

        with store_context(self.right):
            self.assertTrue(pause_wallet_writes('provider-old-recovery'))
            self.assertTrue(convert_live_wallets(pause_request_id='provider-old-recovery')['changed'])
            self.assertEqual(right_staff.post(other_path, other_body, format='json').data, original.data)
            old_receipt.platform_transaction.refresh_from_db()
            self.assertEqual((old_receipt.platform_transaction.amount, old_receipt.platform_transaction.coin_units_per_coin),
                             (other_body['deposit_paid'], 10))

    def test_recruitment_admission_recovers_the_original_number_and_cash_posting(self):
        with store_context(self.left):
            position = RecruitmentPosition.objects.create(code='wallet-cutover-coach')
            RecruitmentPositionRule.objects.create(position=position, version=1, title='隔离招聘', training_standard='培训',
                assessment_standard='考核', validity_days=10, accepting=True, operator=self.actors[self.left.slug])
            row, staff, body = self.application(self.left, position_code=position.code, expected_position_version=1,
                                                client_request_id='wallet-cutover-coach-application')
            for stage in ('TRAINING', 'ASSESSMENT'):
                assessed = staff.post(f'/api/admin/recruitment/applications/{row.pk}/results/', {
                    'stage': stage, 'revision': row.revision, 'passed': True, 'occurred_at': timezone.now().isoformat(),
                    'source_reference': f'recruitment-{stage}', 'client_request_id': f'recruitment-{stage}',
                }, format='json')
                self.assertEqual(assessed.status_code, 201, assessed.data)
            body.update(assessment_result_id=assessed.data['data']['id'], client_request_id='wallet-cutover-admission')
            path = f'/api/admin/provider-registrations/{row.pk}/admit/'
            self.assertTrue(pause_wallet_writes('provider-admission-pause'))
            self.assertTrue(convert_live_wallets(pause_request_id='provider-admission-pause')['changed'])
            self.assert_paused(staff.post(path, body, format='json'))
            self.assertFalse(RecruitmentAdmission.objects.filter(application=row).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            self.assertTrue(resume_wallet_writes('provider-admission-pause', expected_coin_units=100))
            shop = get_platform_wallet()
            Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=10)
            mismatch = staff.post(path, body, format='json')
            self.assertEqual((mismatch.status_code, mismatch.data.get('errorCode')),
                             (409, 'REGISTRATION_DEPOSIT_REVIEW'), mismatch.data)
            self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
            self.assertFalse(CustomUser.objects.filter(username=row.username).exists())
            self.assertFalse(CashDepositTopup.objects.filter(source_registration=row).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
            admitted = staff.post(path, body, format='json')
            self.assertEqual(admitted.status_code, 201, admitted.data)
            receipt = self.assert_opened_cash(row, body, 100)
            self.assertTrue(pause_wallet_writes('provider-admission-replay'))
            EscortLevel.objects.filter(pk=body['level_id']).update(is_active=False)
            self.assertEqual(staff.post(path, body, format='json').data, admitted.data)
            self.assertEqual(staff.post(path, {**body, 'deposit_paid': body['deposit_paid'] + 1}, format='json').status_code, 409)
            CashDepositTopup.objects.filter(pk=receipt.pk).update(account_business_cycle=receipt.account_business_cycle + 1)
            conflict = staff.post(path, body, format='json')
            self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                             (409, 'REGISTRATION_DEPOSIT_REVIEW'), conflict.data)
            self.assertEqual(RecruitmentAdmission.objects.filter(application=row).count(), 1)

    def test_cash_approval_rechecks_permissions_after_waiting_for_the_store_gate(self):
        with store_context(self.left):
            row, staff, body = self.application(self.left)
            path = f'/api/admin/provider-registrations/{row.pk}/approve/'
            actor = self.actors[self.left.slug]

            def approve():
                close_old_connections()
                try:
                    return staff.post(path, body, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as worker:
                with transaction.atomic():
                    lock_wallet_book_gate(exclusive=True)
                    result = worker.submit(approve)
                    deadline = monotonic() + 10
                    while not mysql_locking_statements(connections[self.left.database_alias],
                            WalletBookWriteGate._meta.db_table, include_shared=True):
                        if result.done() or monotonic() >= deadline:
                            self.fail('开户审批未在本店钱包门闩上等待')
                        sleep(0.02)
                    actor.admin_membership.roles.clear()
                denied = result.result(timeout=10)
            self.assertEqual(denied.status_code, 403, denied.data)
            row.refresh_from_db()
            self.assertEqual(row.status, ProviderRegistration.Status.PENDING)
            self.assertFalse(CashDepositTopup.objects.filter(source_registration=row).exists())
