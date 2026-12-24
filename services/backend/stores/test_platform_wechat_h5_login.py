from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.db import InterfaceError, close_old_connections, connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.otp import encrypt_secret, hotp
from stores.context import store_context
from stores.db import transaction
from stores.models import (
    AdminLoginHandoff, PlatformAccount, PlatformAuditEvent, PlatformOtpCredential, PlatformRoleGrant,
    PlatformWechatIdentity, Store,
)
from stores.tests_foundation import admin
from users.h5_login import identity_for

HOST = 'admin.esports.club'
ORIGIN = f'https://{HOST}'
APPID = 'wx-platform-quick-login-test'
PLATFORM_OPENID = 'synthetic-platform-wechat'
STORE_OPENID = 'synthetic-store-wechat'
PHONE = '13800001111'
PASSWORD = 'shared-test-password'
OTP_SECRET = 'JBSWY3DPEHPK3PXP'
H5 = '/api/admin/auth/h5-login'


@override_settings(
    ADMIN_STORE_HOST=HOST, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_H5_APPID=APPID, WECHAT_H5_SECRET='synthetic-oauth-secret', WECHAT_H5_API_ORIGIN=ORIGIN,
    WECHAT_H5_ALLOWED_ORIGINS=[ORIGIN],
)
class PlatformWechatH5LoginTests(TransactionTestCase):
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
        for store in (self.first, self.second):
            with store_context(store), transaction.atomic():
                staff = admin('same-name')
                staff.phone = PHONE
                staff.set_password(PASSWORD)
                staff.save(update_fields=['phone', 'password'])
                identity_for(staff, {'openid': STORE_OPENID if store == self.first else 'synthetic-second-store'})
        self.actor = PlatformAccount(username='same-name', phone=PHONE)
        self.actor.set_password(PASSWORD)
        self.actor.save()
        PlatformRoleGrant.objects.create(account=self.actor, role='FINANCE', scope_slug=self.first.slug)
        PlatformOtpCredential.objects.create(account=self.actor, secret_ciphertext=encrypt_secret(OTP_SECRET))
        self.client = APIClient(HTTP_HOST=HOST)
        provider = patch('users.h5_login._wechat_http_get', return_value={'openid': PLATFORM_OPENID})
        self.exchange = provider.start()
        self.addCleanup(provider.stop)

    def start(self, *, purpose='login', authorization=None):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {authorization}'} if authorization else {}
        response = self.client.post(f'{H5}/start', {'purpose': purpose, 'return_origin': ORIGIN},
                                    format='json', secure=True, **headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response.data['data']

    def callback(self, flow, *, client=None):
        state = parse_qs(urlsplit(flow['authorization_url']).query)['state'][0]
        return (client or self.client).get(f'{H5}/callback', {'state': state, 'code': 'synthetic-wx-code'}, secure=True)

    def status(self, flow, *, client=None, poll_token=None, **headers):
        return (client or self.client).get(f'{H5}/status', {
            'ticket': flow['ticket'], 'poll_token': flow['poll_token'] if poll_token is None else poll_token,
        }, secure=True, **headers)

    def available_binding(self, openid=PLATFORM_OPENID, appid=APPID):
        return PlatformWechatIdentity.objects.create(account=self.actor, appid=appid, openid=openid)

    def ready_login(self):
        flow = self.start()
        self.assertContains(self.callback(flow), '微信授权已完成')
        handoff = AdminLoginHandoff.objects.get(pk=flow['ticket'])
        self.assertEqual(handoff.platform_account_id, self.actor.pk)
        self.assertIsNone(handoff.confirmed_account_id)
        return flow

    def assert_no_login(self, response):
        self.assertNotIn('token', response.data.get('data', {}))
        self.assertNotIn('refresh', response.data.get('data', {}))
        self.assertFalse(PlatformAuditEvent.objects.filter(action='auth.wechat_login').exists())

    def test_existing_binding_issues_the_independent_platform_session_once(self):
        password = {'username': self.actor.username, 'password': PASSWORD}
        login = '/api/admin/platform/auth/login'
        challenge = self.client.post(login, password, format='json', secure=True).data['data']
        code = hotp(OTP_SECRET, int(timezone.now().timestamp()) // 30)
        verified = self.client.post(login, {**password, 'otpChallenge': challenge['otpChallenge'], 'otpCode': code},
                                    format='json', secure=True)
        binding_flow = self.start(purpose='platform_bind', authorization=verified.data['data']['token'])
        self.assertContains(self.callback(binding_flow), '微信授权已完成')
        original = PlatformWechatIdentity.objects.values().get(account=self.actor)

        flow = self.start()
        self.assertEqual(self.status(flow).data['data'], {'status': 'PENDING'})
        self.assertContains(self.callback(flow), '微信授权已完成')
        response = self.status(flow)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        session = response.data['data']
        self.assertEqual(session['status'], 'CONFIRMED')
        self.assertEqual(session['profile']['identity_type'], 'platform')
        self.assertEqual(session['profile']['grants'], [{'role': 'FINANCE', 'scope_slug': self.first.slug}])
        claims = AccessToken(session['token'])
        self.assertEqual(claims['token_kind'], 'platform_account')
        self.assertEqual(claims['platform_account_id'], str(self.actor.pk))
        self.assertEqual(claims['auth_method'], 'WECHAT')
        self.assertEqual(claims['wechat_version'], str(original['version']))
        self.assertNotIn('store_slug', claims)
        self.assertNotIn('store', session)
        headers = {'HTTP_AUTHORIZATION': f"Bearer {session['token']}"}
        self.assertEqual(self.client.get('/api/admin/platform/profile', secure=True, **headers).status_code, 200)
        self.assertIn(self.client.get('/api/admin/auth/profile', secure=True, **headers).status_code, (401, 403))
        with self.settings(WECHAT_H5_APPID=APPID.upper()):
            self.assertEqual(self.client.get('/api/admin/platform/profile', secure=True, **headers).status_code, 401)

        self.assertContains(self.callback(flow), '微信授权未完成')
        repeat = self.status(flow)
        self.assertEqual(repeat.status_code, 400, repeat.data)
        self.assertNotIn('token', repeat.data.get('data', {}))
        self.assertEqual(self.exchange.call_count, 2)
        audit = PlatformAuditEvent.objects.get(action='auth.wechat_login')
        self.assertEqual((audit.account_id, audit.detail['handoff_id']), (self.actor.pk, flow['ticket']))
        self.assertEqual(AdminLoginHandoff.objects.get(pk=flow['ticket']).poll_token_hash, '')
        self.assertEqual(PlatformWechatIdentity.objects.values().get(account=self.actor), original)

        PlatformWechatIdentity.objects.filter(account=self.actor).update(version=uuid4())
        self.assertEqual(self.client.get('/api/admin/platform/profile', secure=True, **headers).status_code, 401)
        self.assertEqual(self.client.post('/api/admin/platform/auth/refresh', {'refresh': session['refresh']},
                                          format='json', secure=True).status_code, 401)

    def test_same_phone_and_old_appid_never_turn_store_wechat_into_platform_login(self):
        binding = self.available_binding(openid=STORE_OPENID, appid='different-appid')
        self.exchange.return_value = {'openid': STORE_OPENID}
        flow = self.start()
        self.assertContains(self.callback(flow), '微信授权已完成')
        response = self.status(flow)
        self.assertEqual(response.status_code, 200, response.data)
        session = response.data['data']
        self.assertEqual(session['store_slug'], self.first.slug)
        claims = AccessToken(session['token'])
        self.assertEqual(claims['store_slug'], self.first.slug)
        self.assertNotIn('platform_account_id', claims)
        self.assertFalse(PlatformAuditEvent.objects.filter(action='auth.wechat_login').exists())
        self.assertEqual(PlatformWechatIdentity.objects.get(account=self.actor).pk, binding.pk)

    def test_only_the_exact_bound_wechat_can_authorize_the_challenge(self):
        binding = self.available_binding(openid=PLATFORM_OPENID.upper())
        flow = self.start()
        self.assertContains(self.callback(flow), '请先使用账号密码登录并绑定本人微信')
        result = self.status(flow)
        self.assertEqual(result.status_code, 403, result.data)
        self.assert_no_login(result)
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        self.exchange.return_value = {'openid': binding.openid}
        self.assertContains(self.callback(flow), '微信授权未完成')
        self.exchange.assert_called_once()
        self.assertFalse(AdminLoginHandoff.objects.filter(pk=flow['ticket'], platform_account__isnull=False).exists())
        self.assertEqual(PlatformWechatIdentity.objects.get(account=self.actor).version, binding.version)

    def test_ambiguity_follows_existing_password_identity_selection(self):
        self.available_binding(openid=STORE_OPENID)
        self.exchange.return_value = {'openid': STORE_OPENID}
        flow = self.start()
        self.assertContains(self.callback(flow), '请使用账号密码登录并选择身份')
        choice = self.status(flow)
        self.assertEqual(choice.status_code, 409, choice.data)
        self.assertEqual(choice.data['errorCode'], 'ADMIN_IDENTITY_AMBIGUOUS')
        self.assert_no_login(choice)
        self.assertContains(self.callback(flow), '微信授权未完成')
        self.exchange.assert_called_once()
        handoff = AdminLoginHandoff.objects.get(pk=flow['ticket'])
        self.assertIsNone(handoff.confirmed_at)
        self.assertIsNone(handoff.platform_account_id)

        password = {'username': self.actor.username, 'password': PASSWORD}
        endpoint = '/api/admin/auth/password-login'
        result = self.client.post(endpoint, password, format='json', secure=True)
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['errorCode'], 'ADMIN_IDENTITY_AMBIGUOUS')
        result = self.client.post(endpoint, {**password, 'identityKind': 'platform'}, format='json', secure=True)
        self.assertEqual(result.data['data']['identity_kind'], 'platform')

        PlatformRoleGrant.objects.filter(account=self.actor).update(is_active=False)
        with store_context(self.second), transaction.atomic():
            second = admin('another-staff')
            identity_for(second, {'openid': STORE_OPENID})
        store_flow = self.start()
        self.assertContains(self.callback(store_flow), '请使用“门店标识/账号”完成密码登录')
        choice = self.status(store_flow)
        self.assertEqual(choice.status_code, 409, choice.data)
        self.assertEqual(choice.data['errorCode'], 'ADMIN_STORE_AMBIGUOUS')
        self.assert_no_login(choice)

    def test_checks_origin_and_secret_before_signing(self):
        self.available_binding()
        bad_start = self.client.post(f'{H5}/start', {'return_origin': ORIGIN}, format='json',
                                     secure=True, HTTP_ORIGIN='https://xa.esports.club')
        self.assertEqual(bad_start.status_code, 403, bad_start.data)
        flow = self.start()
        wrong_host = APIClient(HTTP_HOST='xa.esports.club')
        self.assertEqual(self.status(flow, client=wrong_host).status_code, 403)
        self.assertEqual(self.status(flow, client=APIClient(HTTP_HOST=HOST + ':8443')).status_code, 403)
        self.assertEqual(self.status(flow, HTTP_ORIGIN=ORIGIN + ':8443').status_code, 403)
        self.assertContains(self.callback(flow, client=wrong_host), '微信授权未完成')
        with self.settings(WECHAT_H5_APPID='another-official-account'):
            self.assertContains(self.callback(flow), '微信授权未完成')
        self.exchange.assert_not_called()
        self.assertContains(self.callback(flow), '微信授权已完成')
        self.assertEqual(self.status(flow, client=wrong_host).status_code, 403)
        self.assertEqual(self.status(flow, poll_token='wrong-secret').status_code, 403)
        with self.settings(ADMIN_STORE_HOST='alternate-admin.test'):
            new_host = APIClient(HTTP_HOST='alternate-admin.test')
            self.assertEqual(self.status(flow, client=new_host).status_code, 403)
        self.assertEqual(self.status(flow).data['data']['status'], 'CONFIRMED')

    def test_in_flight_store_login_keeps_its_original_scope(self):
        with self.settings(PLATFORM_IDENTITY_ENABLED=False):
            response = self.client.post(f'{H5}/start', {'return_origin': ORIGIN}, format='json', secure=True)
        self.assertEqual(response.status_code, 200, response.data)
        flow = response.data['data']
        self.available_binding(openid=STORE_OPENID)
        self.exchange.return_value = {'openid': STORE_OPENID}
        self.assertContains(self.callback(flow), '微信授权已完成')
        session = self.status(flow).data['data']
        self.assertEqual(session['store_slug'], self.first.slug)
        self.assertNotIn('platform_account_id', AccessToken(session['token']))

    def test_rechecks_account_and_binding_after_confirming(self):
        binding = self.available_binding()
        expiry_flow = self.ready_login()
        AdminLoginHandoff.objects.filter(pk=expiry_flow['ticket']).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.status(expiry_flow).data['data'], {'status': 'EXPIRED'})

        binding_flow = self.ready_login()
        PlatformWechatIdentity.objects.filter(pk=binding.pk).update(version=uuid4())
        self.assert_no_login(self.status(binding_flow))

        account_flow = self.ready_login()
        self.actor.set_password('changed-test-password')
        self.actor.save(update_fields=['password', 'security_version'])
        self.assert_no_login(self.status(account_flow))

        grant_flow = self.ready_login()
        PlatformRoleGrant.objects.filter(account=self.actor).update(is_active=False)
        self.assert_no_login(self.status(grant_flow))
        self.assertEqual(PlatformWechatIdentity.objects.get(account=self.actor).pk, binding.pk)

    def test_unknown_store_availability_prevents_assuming_platform_is_unique(self):
        self.available_binding()
        Store.objects.create(slug='unmapped', name='待核门店', database_alias='unmapped',
                             status=Store.Status.ACTIVE, initialized_at=timezone.now())
        flow = self.start()
        self.assertContains(self.callback(flow), '门店登录服务暂不可用')
        self.assert_no_login(self.status(flow))

    def test_failed_control_write_leaves_the_confirmed_challenge_available(self):
        self.available_binding()
        flow = self.ready_login()

        def disconnected_audit(execute, sql, params, many, context):
            if sql.startswith('INSERT') and PlatformAuditEvent._meta.db_table in sql:
                raise InterfaceError('isolated audit write interrupted')
            return execute(sql, params, many, context)

        with connections['default'].execute_wrapper(disconnected_audit):
            response = self.status(flow)
        self.assertEqual(response.status_code, 503, response.data)
        self.assert_no_login(response)
        self.assertEqual(self.status(flow).data['data']['status'], 'CONFIRMED')
        self.assertEqual(PlatformAuditEvent.objects.filter(action='auth.wechat_login').count(), 1)

    def test_control_database_must_record_the_start_before_returning_a_ticket(self):
        def disconnected_handoff(execute, sql, params, many, context):
            if sql.startswith('INSERT') and AdminLoginHandoff._meta.db_table in sql:
                raise InterfaceError('isolated handoff write interrupted')
            return execute(sql, params, many, context)

        with connections['default'].execute_wrapper(disconnected_handoff):
            response = self.client.post(f'{H5}/start', {'return_origin': ORIGIN}, format='json', secure=True)
        self.assertEqual(response.status_code, 503, response.data)
        self.assertNotIn('data', response.data)
        self.assertFalse(AdminLoginHandoff.objects.exists())
        self.exchange.assert_not_called()

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_pollers_can_only_claim_one_session(self):
        self.available_binding()
        flow = self.ready_login()
        barrier = Barrier(2)

        def claim():
            close_old_connections()
            try:
                client = APIClient(HTTP_HOST=HOST)
                barrier.wait(timeout=10)
                result = self.status(flow, client=client)
                return result.status_code, 'token' in result.data.get('data', {})
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            self.assertCountEqual([future.result(timeout=30) for future in futures], [(200, True), (400, False)])
        self.assertEqual(PlatformAuditEvent.objects.filter(action='auth.wechat_login').count(), 1)
