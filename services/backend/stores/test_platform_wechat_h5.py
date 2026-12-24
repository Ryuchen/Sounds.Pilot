from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import WechatIdentity
from club_accounts.otp import encrypt_secret, hotp, recovery_hash
from stores.context import store_context
from stores.db import transaction
from stores.models import (
    AdminLoginHandoff, PlatformAccount, PlatformAuditEvent, PlatformOtpCredential, PlatformRoleGrant,
    PlatformWechatBindingIntent, PlatformWechatIdentity, Store,
)
from stores.tests_foundation import admin
from users.h5_login import identity_for

MANAGEMENT_HOST = 'admin.esports.club'
MANAGEMENT_ORIGIN = f'https://{MANAGEMENT_HOST}'
STORE_ORIGIN = 'https://xa.esports.club'
APPID = 'wx-platform-binding-test'
OPENID = 'synthetic-shared-wechat'
H5 = '/api/admin/auth/h5-login'
BINDING = '/api/admin/platform/auth/wechat/binding'
LOGIN = '/api/admin/platform/auth/login'
OTP_SECRET = 'JBSWY3DPEHPK3PXP'
RECOVERY_CODE = 'A1B2C3D4-E5F6A7B8'


@override_settings(
    ADMIN_STORE_HOST=MANAGEMENT_HOST, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_H5_APPID=APPID, WECHAT_H5_SECRET='synthetic-oauth-secret', WECHAT_H5_API_ORIGIN=MANAGEMENT_ORIGIN,
    WECHAT_H5_ALLOWED_ORIGINS=[MANAGEMENT_ORIGIN, STORE_ORIGIN],
)
class PlatformWechatH5BindingTests(TransactionTestCase):
    reset_sequences = True
    databases = {'default', 'store_a', 'store_b'}

    def setUp(self):
        now = timezone.now()
        self.first, _ = Store.objects.update_or_create(
            slug='shenglang',
            defaults={'name': '测试甲店', 'database_alias': 'store_a',
                      'status': Store.Status.ACTIVE, 'initialized_at': now},
        )
        self.second = Store.objects.create(slug='xinan', name='测试乙店', database_alias='store_b',
                                          status=Store.Status.ACTIVE, initialized_at=now)
        with store_context(self.first), transaction.atomic():
            self.first_staff = admin('same-name')
            identity_for(self.first_staff, {'openid': OPENID})
        with store_context(self.second), transaction.atomic():
            self.second_staff = admin('same-name')
            identity_for(self.second_staff, {'openid': 'synthetic-second-store'})
        self.actor = self.create_operator('same-name')
        self.other = self.create_operator('second-finance')
        self.client = APIClient(HTTP_HOST=MANAGEMENT_HOST)
        self.authorization = self.login(self.actor)
        provider = patch('users.h5_login._wechat_http_get', return_value={'openid': OPENID})
        self.exchange = provider.start()
        self.addCleanup(provider.stop)

    def create_operator(self, username):
        account = PlatformAccount(username=username)
        account.set_password('test-platform-password')
        account.save()
        PlatformRoleGrant.objects.create(account=account, role='FINANCE', scope_slug=self.first.slug)
        PlatformOtpCredential.objects.create(account=account, secret_ciphertext=encrypt_secret(OTP_SECRET),
                                             recovery_hashes=[recovery_hash(RECOVERY_CODE)])
        return account

    def login(self, account, *, recovery=False):
        data = {'username': account.username, 'password': 'test-platform-password'}
        draft = self.client.post(LOGIN, data, format='json', secure=True)
        self.assertEqual(draft.status_code, 200, draft.data)
        self.assertTrue(draft.data['data']['requiresOTP'])
        code = RECOVERY_CODE if recovery else hotp(OTP_SECRET, int(timezone.now().timestamp()) // 30)
        verified = self.client.post(LOGIN, {**data, 'otpChallenge': draft.data['data']['otpChallenge'],
                                            'otpCode': code}, format='json', secure=True)
        self.assertEqual(verified.status_code, 200, verified.data)
        return verified.data['data']

    def start_response(self, session, *, client=None, **data):
        headers = {'HTTP_AUTHORIZATION': f"Bearer {session['token']}"} if session else {}
        return (client or self.client).post(f'{H5}/start', {
            'purpose': 'platform_bind', 'return_origin': MANAGEMENT_ORIGIN, **data,
        }, format='json', secure=True, **headers)

    def start(self, session=None):
        response = self.start_response(session or self.authorization)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response.data['data']

    def callback(self, flow, *, client=None, code='synthetic-oauth-code'):
        query = parse_qs(urlsplit(flow['authorization_url']).query)
        return (client or self.client).get(
            f'{H5}/callback', {'state': query['state'][0], 'code': code}, secure=True)

    def status(self, flow, session, *, client=None, poll_token=None):
        headers = {'HTTP_AUTHORIZATION': f"Bearer {session['token']}"} if session else {}
        return (client or self.client).get(f'{H5}/status', {
            'ticket': flow['ticket'], 'poll_token': flow['poll_token'] if poll_token is None else poll_token,
        }, secure=True, **headers)

    def confirmed_store_handoff(self):
        response = self.start_response(None, purpose='login')
        self.assertEqual(response.status_code, 200, response.data)
        flow = response.data['data']
        self.assertContains(self.callback(flow), '微信授权已完成')
        return flow

    def test_platform_binding_preserves_store_identity_and_replays_original(self):
        self.assertEqual(self.first_staff.pk, self.second_staff.pk)
        store_flow = self.confirmed_store_handoff()
        self.exchange.reset_mock()
        header = {'HTTP_AUTHORIZATION': f"Bearer {self.authorization['token']}"}
        self.assertFalse(self.client.get(BINDING, secure=True, **header).data['data']['isWechatBound'])
        flow = self.start()
        self.assertIsNone(flow['store'])
        handoff = AdminLoginHandoff.objects.get(pk=flow['ticket'])
        self.assertIsNone(handoff.expected_account_id)
        self.assertEqual(handoff.platform_account_id, self.actor.pk)
        self.assertEqual(self.status(flow, self.authorization).data['data'], {'status': 'PENDING'})

        self.assertContains(self.callback(flow), '微信授权已完成')
        binding = PlatformWechatIdentity.objects.get(account=self.actor)
        self.assertEqual((binding.appid, binding.openid), (APPID, OPENID))
        self.assertEqual(parse_qs(urlsplit(self.exchange.call_args.args[0]).query)['code'], ['synthetic-oauth-code'])
        self.assertTrue(self.client.get(BINDING, secure=True, **header).data['data']['isWechatBound'])

        self.assertContains(self.callback(flow), '微信授权已完成')
        self.exchange.assert_called_once()
        expected = {'status': 'CONFIRMED', 'isWechatBound': True}
        self.assertEqual(self.status(flow, self.authorization).data['data'], expected)
        refreshed = self.client.post('/api/admin/platform/auth/refresh',
                                     {'refresh': self.authorization['refresh']}, format='json', secure=True)
        self.assertEqual(self.status(flow, refreshed.data['data']).data['data'], expected)
        self.assertEqual(self.start_response(self.authorization).status_code, 409)
        audit = PlatformAuditEvent.objects.get(action='auth.wechat_bound')
        self.assertEqual((audit.account_id, audit.detail['handoff_id']), (self.actor.pk, flow['ticket']))

        status = self.status(store_flow, None)
        self.assertEqual(status.status_code, 200, status.data)
        store_result = status.data['data']
        self.assertEqual(store_result['store']['slug'], self.first.slug)
        self.assertNotEqual(store_result['profile'].get('identity_type'), 'platform')
        with store_context(self.first):
            self.assertEqual(list(WechatIdentity.objects.values_list('account_id', 'openid')),
                             [(self.first_staff.pk, OPENID)])
        with store_context(self.second):
            self.assertEqual(list(WechatIdentity.objects.values_list('account_id', 'openid')),
                             [(self.second_staff.pk, 'synthetic-second-store')])
        self.assertEqual(PlatformWechatIdentity.objects.get(account=self.actor).version, binding.version)

    def test_status_is_bound_to_the_original_authenticated_session(self):
        store_flow = self.confirmed_store_handoff()
        flow = self.start()
        self.assertContains(self.callback(flow), '微信授权已完成')
        same_account = self.login(self.actor, recovery=True)
        other_account = self.login(self.other)
        store_session = self.status(store_flow, None).data['data']
        for session, status in ((None, 401), (same_account, 403), (other_account, 403), (store_session, 401)):
            with self.subTest(expected_status=status):
                blocked = self.status(flow, session)
                self.assertEqual(blocked.status_code, status, blocked.data)
        self.assertEqual(self.status(flow, self.authorization, poll_token='wrong').status_code, 403)
        self.assertEqual(self.start_response(None).status_code, 401)
        self.assertEqual(self.start_response(store_session).status_code, 401)
        self.assertEqual(PlatformWechatBindingIntent.objects.count(), 1)
        self.assertEqual(PlatformWechatIdentity.objects.count(), 1)

    def test_management_domain_and_store_hints_are_checked(self):
        shop_client = APIClient(HTTP_HOST='xa.esports.club')
        response = self.start_response(self.authorization, client=shop_client)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(self.start_response(self.authorization, return_origin=STORE_ORIGIN).status_code, 403)
        self.assertEqual(self.start_response(self.authorization, store_slug='xinan').status_code, 400)
        malformed = self.client.get(f'{H5}/status', {'ticket': 'invalid'}, secure=True)
        self.assertEqual(malformed.status_code, 400)
        with self.settings(WECHAT_H5_API_ORIGIN=STORE_ORIGIN):
            self.assertEqual(self.start_response(self.authorization).status_code, 503)
        self.assertFalse(PlatformWechatBindingIntent.objects.exists())

        flow = self.start()
        self.assertContains(self.callback(flow, client=shop_client), '微信授权未完成')
        self.assertEqual(self.status(flow, self.authorization, client=shop_client).status_code, 403)
        self.exchange.assert_not_called()
        self.assertFalse(PlatformWechatIdentity.objects.exists())

    def test_expired_ticket_and_changed_or_missing_configuration_fail_closed(self):
        with self.settings(WECHAT_H5_SECRET=''):
            self.assertEqual(self.start_response(self.authorization).status_code, 503)
        self.assertFalse(PlatformWechatBindingIntent.objects.exists())
        flow = self.start()
        with self.settings(WECHAT_H5_APPID='changed-appid'):
            self.assertContains(self.callback(flow), '微信授权未完成')
        AdminLoginHandoff.objects.filter(pk=flow['ticket']).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertContains(self.callback(flow), '微信授权未完成')
        self.assertEqual(self.status(flow, self.authorization).data['data'], {'status': 'EXPIRED'})
        self.exchange.assert_not_called()
        self.assertFalse(PlatformWechatIdentity.objects.exists())

    def test_credentials_or_platform_grant_revoked_after_start_block_callback(self):
        flow = self.start()
        PlatformRoleGrant.objects.filter(account=self.actor).update(is_active=False)
        self.assertContains(self.callback(flow), '平台账号或授权已变化')
        self.assertEqual(self.status(flow, self.authorization).status_code, 401)
        PlatformRoleGrant.objects.filter(account=self.actor).update(is_active=True)
        PlatformOtpCredential.objects.get(account=self.actor).delete()
        self.assertContains(self.callback(flow), '平台验证器绑定已变化')
        changed_flow = self.start(self.login(self.other))
        self.other.set_password('changed-test-password')
        self.other.save(update_fields=['password', 'security_version'])
        self.assertContains(self.callback(changed_flow), '平台账号或授权已变化')
        self.exchange.assert_not_called()
        self.assertFalse(PlatformWechatIdentity.objects.exists())

    def test_authority_is_rechecked_after_provider_exchange(self):
        flow = self.start()

        def revoke_during_exchange(_url):
            PlatformAccount.objects.filter(pk=self.actor.pk).update(is_active=False)
            return {'openid': OPENID}

        self.exchange.side_effect = revoke_during_exchange
        self.assertContains(self.callback(flow), '平台账号或授权已变化')
        self.assertFalse(PlatformWechatIdentity.objects.exists())
        self.assertIsNone(AdminLoginHandoff.objects.get(pk=flow['ticket']).confirmed_at)
        self.assertFalse(PlatformAuditEvent.objects.filter(action='auth.wechat_bound').exists())

    def test_two_tickets_cannot_overwrite_account_or_move_openid(self):
        first, same_account, other_account = self.start(), self.start(), self.start(self.login(self.other))
        self.assertContains(self.callback(first), '微信授权已完成')
        binding = PlatformWechatIdentity.objects.get(account=self.actor)
        self.exchange.return_value = {'openid': 'different-wechat'}
        self.assertContains(self.callback(same_account), '平台账号已有微信绑定')
        self.exchange.return_value = {'openid': OPENID}
        self.assertContains(self.callback(other_account), '平台账号或此微信已有绑定')
        self.assertEqual(PlatformWechatIdentity.objects.count(), 1)
        binding.refresh_from_db()
        self.assertEqual(binding.openid, OPENID)
        self.assertEqual(AdminLoginHandoff.objects.filter(confirmed_at__isnull=False).count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='auth.wechat_bound').count(), 1)
