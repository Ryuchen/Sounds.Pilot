from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap, WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_statements, require_disposable_mysql
from console.models import AdminMembership, AdminRole
from orders.tests.factories import make_console_user
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from users.models import BossRegistrationChallenge, CustomUser, PasswordLoginChallenge, WebLoginSession
from wallet.book_write_gate import lock_wallet_book_gate
from wallet.models import Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
                   DEBUG=True, WECHAT_H5_APPID='wx-isolated-test', WECHAT_H5_SECRET='isolated-only',
                   WECHAT_H5_ALLOWED_ORIGINS=['http://sl.esports.club', 'http://xa.esports.club'])
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class AccountOpeningCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        hosts = ('sl.esports.club', 'xa.esports.club')
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=hosts))
        self.clients = {}
        for store, host in zip((self.left, self.right), hosts, strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                user = make_console_user(['admin:edit', 'user:retire', 'wallet:adjust'])
                actor = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = actor
                user.admin_membership.save(update_fields=['account'])
                role = AdminRole.objects.create(code='opening-test-role', name='隔离客服角色', permissions=['user:view'])
                operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
                self.clients[store.slug] = (APIClient(HTTP_HOST=host), operator, role)

    def sms(self, client):
        codes = []
        with patch('users.boss_registration.send_verification_code', side_effect=lambda _phone, code: codes.append(code)):
            response = client.post('/api/users/boss-registration/sms/', {'phone': '13800001111'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(codes), 1)
        return {'smsChallenge': response.data['data']['smsChallenge'], 'smsCode': codes[0], 'username': 'cutover-boss',
                'password': 'isolated-test-password'}

    def assert_opened(self, username, units):
        account = ClubAccount.objects.get(username=username)
        mapping = LegacyAccountMap.objects.get(account=account)
        wallet = Wallet.objects.get(user_id=mapping.legacy_user_id)
        self.assertEqual((wallet.account_id, wallet.coin_units_per_coin, wallet.balance), (account.pk, units, 0))
        return account

    def assert_paused(self, response):
        self.assertEqual((response.status_code, response.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'))

    def test_sms_and_staff_openings_wait_for_the_local_book_without_consuming_the_challenge(self):
        register = '/api/users/boss-registration/'
        admins = '/api/admin/admins/'
        left, left_staff, role = self.clients[self.left.slug]
        right, right_staff, other_role = self.clients[self.right.slug]
        staff = {'username': 'cutover-staff', 'password': 'isolated-staff-password', 'phone': '13800002222', 'roles': [role.pk]}
        with store_context(self.left):
            body = self.sms(left)
            before = Wallet.objects.count()
            self.assertTrue(pause_wallet_writes('account-openings-pause'))
            self.assert_paused(left.post(register, body, format='json'))
            self.assert_paused(left_staff.post(admins, staff, format='json'))
            challenge = BossRegistrationChallenge.objects.get(nonce=body['smsChallenge'])
            self.assertEqual((challenge.consumed, challenge.attempts), (False, 0))
            self.assertFalse(ClubAccount.objects.filter(username__in=(body['username'], staff['username'])).exists())
            self.assertFalse(CustomUser.objects.filter(username__in=(body['username'], staff['username'])).exists())
            self.assertEqual(Wallet.objects.count(), before)
            self.assertTrue(convert_live_wallets(pause_request_id='account-openings-pause')['changed'])
            self.assert_paused(left.post(register, body, format='json'))

        with store_context(self.right):
            other_body = self.sms(right)
            self.assertNotEqual(right.post(register, body, format='json').status_code, 201)
            result = right.post(register, other_body, format='json')
            self.assertEqual(result.status_code, 201)
            result = right_staff.post(admins, {**staff, 'roles': [other_role.pk]}, format='json')
            self.assertEqual(result.status_code, 201, result.data)
            self.assert_opened(body['username'], 10)
            account = self.assert_opened(staff['username'], 10)
            self.assertTrue(AdminMembership.objects.filter(account=account).exists())

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('account-openings-pause', expected_coin_units=100))
            result = left.post(register, body, format='json')
            self.assertEqual(result.status_code, 201)
            result = left_staff.post(admins, staff, format='json')
            self.assertEqual(result.status_code, 201, result.data)
            self.assert_opened(body['username'], 100)
            account = self.assert_opened(staff['username'], 100)
            self.assertTrue(AdminMembership.objects.filter(account=account).exists())
            challenge.refresh_from_db()
            self.assertEqual((challenge.consumed, challenge.attempts), (True, 0))
            self.assertEqual(left.post(register, body, format='json').data['errorCode'], 'SMS_CODE_EXPIRED')
            self.assertEqual(Wallet.objects.count(), before + 2)

    def test_password_login_binds_only_the_existing_wallet_and_waits_for_the_store_book(self):
        left, _, _ = self.clients[self.left.slug]
        right, _, _ = self.clients[self.right.slug]
        path = '/api/users/password-login/'
        body = {'audience': 'boss', 'username': 'legacy-opening', 'password': 'legacy-opening-password'}
        originals = {}
        for store in (self.left, self.right):
            with store_context(store):
                user = CustomUser.objects.create_user(username=body['username'], password=body['password'],
                                                      phone='13800001112', role=CustomUser.Role.CUSTOMER)
                originals[store.slug] = Wallet.objects.get(user=user)

        with patch('users.password_login.send_verification_code') as sms:
            with store_context(self.left):
                wallet = originals[self.left.slug]
                before = Wallet.objects.count()
                wrong_audience = left.post(path, {**body, 'audience': 'provider'}, format='json')
                self.assertEqual(wrong_audience.data['code'], 400, wrong_audience.data)
                self.assertFalse(LegacyAccountMap.objects.filter(legacy_user_id=wallet.user_id).exists())
                self.assertTrue(pause_wallet_writes('legacy-opening-pause'))
                self.assert_paused(left.post(path, body, format='json'))
                self.assertFalse(LegacyAccountMap.objects.filter(legacy_user_id=wallet.user_id).exists())
                self.assertFalse(PasswordLoginChallenge.objects.exists())
                self.assertEqual(Wallet.objects.count(), before)
                sms.assert_not_called()
                self.assertTrue(convert_live_wallets(pause_request_id='legacy-opening-pause')['changed'])

            with store_context(self.right):
                started = right.post(path, body, format='json')
                self.assertTrue(started.data['data']['requiresSms'], started.data)
                account = self.assert_opened(body['username'], 10)
                self.assertEqual(Wallet.objects.get(account=account).pk, originals[self.right.slug].pk)

            with store_context(self.left):
                self.assertTrue(resume_wallet_writes('legacy-opening-pause', expected_coin_units=100))
                started = left.post(path, body, format='json')
                self.assertTrue(started.data['data']['requiresSms'], started.data)
                account = self.assert_opened(body['username'], 100)
                self.assertEqual(Wallet.objects.get(account=account).pk, wallet.pk)
                self.assertEqual(Wallet.objects.count(), before)
                self.assertTrue(pause_wallet_writes('existing-login-pause'))
                confirmed = left.post(path, {**body, 'smsChallenge': started.data['data']['smsChallenge'],
                    'smsCode': sms.call_args.args[1]}, format='json')
                self.assertIn('token', confirmed.data['data'], confirmed.data)
                self.assertTrue(resume_wallet_writes('existing-login-pause', expected_coin_units=100))
                account.set_password('current-account-password')
                account.save(update_fields=['password'])
                denied = left.post(path, body, format='json')
                self.assertEqual(denied.data['code'], 400, denied.data)
                self.assertEqual(sms.call_count, 2)

    def h5_flow(self, client):
        result = client.post('/api/users/h5-login/start/', {'audience': 'boss',
            'return_origin': 'http://' + client.defaults['HTTP_HOST']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['data']

    def h5_callback(self, client, flow, identity):
        state = parse_qs(urlsplit(flow['authorization_url']).query)['state'][0]
        with patch('users.h5_login.exchange_code', return_value={'openid': identity, 'unionid': ''}):
            return client.get('/api/users/h5-login/callback/', {'code': 'isolated-channel-code', 'state': state})

    def h5_status(self, client, flow):
        return client.get('/api/users/h5-login/status/', {'ticket': flow['ticket'], 'poll_token': flow['poll_token']}).data['data']

    def test_h5_waits_only_for_new_boss_and_does_not_publish_a_failed_login_ticket(self):
        left, _, _ = self.clients[self.left.slug]
        right, _, _ = self.clients[self.right.slug]
        with store_context(self.left):
            flow = self.h5_flow(left)
            original = self.h5_flow(left)
            bound = self.h5_callback(left, original, 'isolated-bound-boss')
            self.assertEqual(bound.status_code, 200)
            self.assertIn('微信授权已完成'.encode(), bound.content)
            account = WechatIdentity.objects.get(openid='isolated-bound-boss').account
            self.assertTrue(pause_wallet_writes('h5-opening-pause'))
            before = Wallet.objects.count()
            denied = self.h5_callback(left, flow, 'isolated-new-boss')
            self.assertEqual(denied.status_code, 503)
            self.assertIn('门店钱包正在切换记账单位'.encode(), denied.content)
            pending = WebLoginSession.objects.get(ticket=flow['ticket'])
            self.assertIsNone(pending.confirmed_account_id)
            self.assertEqual(self.h5_status(left, flow), {'status': 'PENDING'})
            self.assertEqual(self.h5_status(left, original)['userInfo']['id'], str(account.pk))
            self.assertEqual(Wallet.objects.count(), before)
            self.assertFalse(WechatIdentity.objects.filter(openid='isolated-new-boss').exists())
            again = self.h5_callback(left, self.h5_flow(left), 'isolated-bound-boss')
            self.assertEqual(again.status_code, 200)
            self.assertIn('微信授权已完成'.encode(), again.content)
            self.assertEqual(Wallet.objects.count(), before)
            self.assertTrue(convert_live_wallets(pause_request_id='h5-opening-pause')['changed'])

        with store_context(self.right):
            response = self.h5_callback(right, self.h5_flow(right), 'isolated-new-boss')
            self.assertEqual(response.status_code, 200)
            identity = WechatIdentity.objects.get(openid='isolated-new-boss')
            self.assert_opened(identity.account.username, 10)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('h5-opening-pause', expected_coin_units=100))
            confirmed = self.h5_callback(left, self.h5_flow(left), 'isolated-new-boss')
            self.assertEqual(confirmed.status_code, 200)
            identity = WechatIdentity.objects.get(openid='isolated-new-boss')
            self.assert_opened(identity.account.username, 100)
            pending.refresh_from_db()
            self.assertIsNone(pending.confirmed_account_id)
            self.assertEqual(Wallet.objects.count(), before + 1)

    def test_staff_opening_rechecks_the_operator_after_waiting_for_the_wallet_gate(self):
        with store_context(self.left):
            _, staff, role = self.clients[self.left.slug]
            operator = AdminMembership.objects.get()
            before = Wallet.objects.count()
            body = {'username': 'opening-after-revocation', 'password': 'isolated-staff-password',
                    'phone': '13800002222', 'roles': [role.pk]}

            def create():
                close_old_connections()
                try:
                    return staff.post('/api/admin/admins/', body, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as worker:
                with transaction.atomic():
                    lock_wallet_book_gate(exclusive=True)
                    result = worker.submit(create)
                    deadline = monotonic() + 10
                    while not mysql_locking_statements(connections[self.left.database_alias],
                            WalletBookWriteGate._meta.db_table, include_shared=True):
                        if result.done() or monotonic() >= deadline:
                            self.fail('客服开户未等待本店钱包门禁')
                        sleep(0.02)
                    operator.roles.clear()
                denied = result.result(timeout=10)
            self.assertEqual(denied.status_code, 403, denied.data)
            self.assertFalse(ClubAccount.objects.filter(username=body['username']).exists())
            self.assertEqual(Wallet.objects.count(), before)

    def test_confirmed_h5_boss_ticket_expires_at_retirement_but_fresh_authorization_can_rejoin(self):
        left, staff, _ = self.clients[self.left.slug]
        with store_context(self.left):
            original = self.h5_flow(left)
            opened = self.h5_callback(left, original, 'isolated-retiring-boss')
            self.assertIn('微信授权已完成'.encode(), opened.content)
            account = WechatIdentity.objects.get(openid='isolated-retiring-boss').account
            cycle = account.business_cycle
            self.assertEqual(WebLoginSession.objects.get(ticket=original['ticket']).expected_business_cycle, cycle)
            legacy = self.h5_flow(left)
            self.h5_callback(left, legacy, 'isolated-retiring-boss')
            WebLoginSession.objects.filter(ticket=legacy['ticket']).update(expected_business_cycle=None)
            self.assertEqual(self.h5_status(left, legacy)['status'], 'CONFIRMED')
            path = f'/api/admin/users/{account.pk}/'
            preview = staff.get(path + 'retire-preview/')
            self.assertTrue(preview.data['data']['can_retire'])
            retired = staff.post(path + 'retire/', {'confirm': True, 'reason': '隔离测试老板主动退店',
                'confirmation_token': preview.data['data']['confirmation_token']}, format='json')
            self.assertEqual(retired.data['data']['business_cycle'], cycle + 1)
            self.assertEqual(self.h5_status(left, original)['status'], 'EXPIRED')
            self.assertEqual(self.h5_status(left, legacy)['status'], 'EXPIRED')
            account.refresh_from_db()
            self.assertFalse(account.license_membership_active)
            fresh = self.h5_flow(left)
            authorized = self.h5_callback(left, fresh, 'isolated-retiring-boss')
            self.assertIn('微信授权已完成'.encode(), authorized.content)
            self.assertEqual(self.h5_status(left, fresh)['userInfo']['id'], str(account.pk))
            account.refresh_from_db()
            self.assertTrue(account.license_membership_active)
            self.assertEqual(account.business_cycle, cycle + 1)
            self.assertEqual(self.h5_status(left, original)['status'], 'EXPIRED')
            self.assertEqual(self.h5_status(left, legacy)['status'], 'EXPIRED')

    def test_retirement_uses_read_only_preview_and_preserves_old_confirmation_across_cutover(self):
        from engagement.models import MemberProfile, PointFundingLot, PointLedger, RetirementAudit
        from wallet.models import Transaction
        from wallet.services import get_wallet

        def create_boss(name):
            return ClubAccount.objects.create_account(username=name, password='isolated-test', account_type='BOSS')

        def retirement_path(account):
            return f'/api/admin/users/{account.pk}/'

        def intent(preview):
            return {'confirm': True, 'reason': '隔离测试老板主动退店',
                    'confirmation_token': preview['confirmation_token']}

        def preview(staff, account):
            response = staff.get(retirement_path(account) + 'retire-preview/')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['data']

        _, staff, _ = self.clients[self.left.slug]
        with store_context(self.left):
            boss = create_boss('cutover-retiring-boss')
            wallet = get_wallet(account=boss)
            MemberProfile.objects.create(account=boss, points_balance=-17)
            old = preview(staff, boss)
            self.assertTrue(old['can_retire'])
            self.assertEqual(wallet.coin_units_per_coin, 10)
            missing = create_boss('cutover-unopened-boss')
            self.assertTrue(pause_wallet_writes('boss-retirement-pause'))
            paused = staff.post(retirement_path(boss) + 'retire/', intent(old), format='json')
            self.assert_paused(paused)
            self.assertEqual(preview(staff, boss)['facts'], old['facts'])
            blocked = staff.get(retirement_path(missing) + 'retire-preview/')
            self.assertEqual(blocked.data.get('errorCode'), 'WALLET_BOOK_READ_UNAVAILABLE')
            self.assertFalse(Wallet.objects.filter(account=missing).exists())
            self.assertFalse(MemberProfile.objects.filter(account=missing).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='boss-retirement-pause')['changed'])
            self.assertEqual(preview(staff, boss)['coin_units_per_coin'], 100)
            self.assert_paused(staff.post(retirement_path(boss) + 'retire/', intent(old), format='json'))
            self.assertEqual(MemberProfile.objects.get(account=boss).points_balance, -17)
            self.assertFalse(RetirementAudit.objects.filter(account=boss).exists())

        with store_context(self.right):
            _, other_staff, _ = self.clients[self.right.slug]
            other = create_boss('cutover-retiring-boss')
            other_preview = preview(other_staff, other)
            self.assertEqual(other_preview['coin_units_per_coin'], 10)
            result = other_staff.post(retirement_path(other) + 'retire/', intent(other_preview), format='json')
            self.assertEqual(result.data['code'], 0, result.data)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('boss-retirement-pause', expected_coin_units=100))
            wallet.refresh_from_db()
            self.assertEqual(wallet.coin_units_per_coin, 100)
            adjustments = {'amount': 9, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                           'remark': '隔离测试退店前赠送', 'client_request_id': 'retirement-tail-credit'}
            wallet_path = f'/api/admin/wallets/{wallet.pk}/adjust/'
            credit = staff.post(wallet_path, adjustments, format='json')
            self.assertEqual(credit.data['code'], 0, credit.data)
            has_tail = preview(staff, boss)
            self.assertFalse(has_tail['can_retire'])
            self.assertEqual(has_tail['facts']['wallet_balance'], 9)
            changed = staff.post(retirement_path(boss) + 'retire/', intent(old), format='json')
            self.assertEqual(changed.status_code, 400)
            self.assertFalse(RetirementAudit.objects.filter(account=boss).exists())
            debit = staff.post(wallet_path, {**adjustments, 'amount': -9, 'remark': '隔离测试退店前收回赠送',
                                           'client_request_id': 'retirement-tail-debit'}, format='json')
            self.assertEqual(debit.data['code'], 0, debit.data)
            result = staff.post(retirement_path(boss) + 'retire/', intent(old), format='json')
            self.assertEqual(result.data['data']['business_cycle'], boss.business_cycle + 1, result.data)
            audit = RetirementAudit.objects.get(account=boss)
            self.assertEqual(audit.snapshot, old['facts'])
            self.assertEqual(PointFundingLot.objects.get(account=boss).remaining, 0)
            rows = Transaction.objects.filter(wallet=wallet).order_by('pk').values_list('amount', 'coin_units_per_coin')
            self.assertEqual(list(rows), [(9, 100), (-9, 100)])
            self.assertEqual(PointLedger.objects.get(account=boss, kind='RETIREMENT').amount, 17)

    def test_retirement_rechecks_the_operator_after_waiting_for_the_wallet_gate(self):
        from engagement.models import RetirementAudit

        with store_context(self.left):
            _, staff, _ = self.clients[self.left.slug]
            boss = ClubAccount.objects.create_account(username='retirement-stale-permission',
                                                       password='isolated-test', account_type='BOSS')
            operator = AdminMembership.objects.get()
            endpoint = f'/api/admin/users/{boss.pk}/'
            preview = staff.get(endpoint + 'retire-preview/')
            body = {'confirm': True, 'reason': '隔离测试退店权限变化',
                    'confirmation_token': preview.data['data']['confirmation_token']}

            def submit():
                close_old_connections()
                try:
                    return staff.post(endpoint + 'retire/', body, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as worker:
                with transaction.atomic():
                    lock_wallet_book_gate(exclusive=True)
                    result = worker.submit(submit)
                    deadline = monotonic() + 10
                    while not mysql_locking_statements(connections[self.left.database_alias],
                            WalletBookWriteGate._meta.db_table, include_shared=True):
                        if result.done() or monotonic() >= deadline:
                            self.fail('老板退店未等待本店钱包门禁')
                        sleep(0.02)
                    operator.roles.clear()
                denied = result.result(timeout=10)
            self.assertEqual(denied.status_code, 403, denied.data)
            boss.refresh_from_db()
            self.assertTrue(boss.license_membership_active)
            self.assertFalse(RetirementAudit.objects.filter(account=boss).exists())
