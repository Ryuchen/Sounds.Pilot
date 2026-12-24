from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from club_accounts.models import OtpCredential, OtpLoginChallenge
from console.models import AdminAuditLog
from club_accounts.otp import (
    consume_bound_otp, decrypt_secret, encrypt_secret, hotp, matching_counter, otp_login_gate,
    recovery_hash,
)
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_provider

SETUP_URL = '/api/users/otp-setup/'


@override_settings(LOGIN_OTP_REQUIRED=True, WECHAT_MOCK_LOGIN=False, LEGACY_FORCE_AUTH_COMPAT=False)
class OtpReplaceTest(APITestCase):
    def setUp(self):
        self.user = make_provider()
        self.account = get_or_create_account_for_legacy_user(self.user)
        self.account.phone = '13800001111'
        self.account.is_phone_verified = True
        self.account.save(update_fields=['phone', 'is_phone_verified'])
        self.now = timezone.now()
        self.secret = 'JBSWY3DPEHPK3PXP'
        self.old_recovery_codes = [f'{0xA1000000 + i:08X}-{0xB2000000 + i:08X}' for i in range(8)]
        self.credential = OtpCredential.objects.create(
            account=self.account,
            secret_ciphertext=encrypt_secret(self.secret),
            recovery_hashes=[recovery_hash(code) for code in self.old_recovery_codes],
        )
        OtpCredential.objects.filter(pk=self.credential.pk).update(enabled_at=self.now - timedelta(minutes=11))
        self.credential.refresh_from_db()

    def post(self, data, account=None):
        token, _ = issue_account_tokens(account or self.account, auth_method='password_sms')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        with patch('club_accounts.otp.timezone.now', return_value=self.now):
            response = self.client.post(SETUP_URL, data, format='json')
        self.client.credentials()
        return response

    def replace_post(self, data):
        return self.post({'action': 'replace', **data})

    def code(self, secret):
        return hotp(secret, int(self.now.timestamp()) // 30)

    def wrong_code(self, secret):
        counter = int(self.now.timestamp()) // 30
        used = {hotp(secret, counter + offset) for offset in (-1, 0, 1)}
        for candidate in ('000000', '111111', '222222', '333333', '444444'):
            if candidate not in used:
                return candidate

    def start_replace(self, otp_code=None):
        return self.replace_post({'otpCode': self.code(self.secret) if otp_code is None else otp_code})

    def complete_replace(self):
        started = self.start_replace().data
        self.assertEqual(started['code'], 0, started)
        new_secret = started['data']['otpSecret']
        confirmed = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        }).data
        self.assertEqual(confirmed['code'], 0, confirmed)
        return new_secret, confirmed['data']['recoveryCodes'], started['data']

    def test_replace_requires_existing_credential(self):
        self.credential.delete()
        response = self.start_replace()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 400)
        self.assertEqual(response.data['errorCode'], 'OTP_REPLACE_NOT_BOUND')
        self.assertEqual(OtpCredential.objects.filter(account=self.account).count(), 0)
        self.assertEqual(OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace').count(), 0)

    def test_full_replace_issues_new_secret_and_invalidates_old_credentials(self):
        old_version = self.credential.version
        old_code = self.code(self.secret)
        new_secret, new_recovery_codes, payload = self.complete_replace()
        self.assertNotEqual(new_secret, self.secret)
        for key in ('requiresOTP', 'requiresOTPSetup', 'otpChallenge', 'expiresIn',
                    'otpSecret', 'otpUri', 'otpQr'):
            self.assertIn(key, payload)
        self.assertTrue(payload['requiresOTP'])
        self.assertTrue(payload['requiresOTPSetup'])
        self.assertEqual(payload['expiresIn'], 600)
        self.assertTrue(payload['otpUri'].startswith('otpauth://totp/'))
        self.assertTrue(payload['otpQr'].startswith('data:image/png;base64,'))
        self.assertEqual(len(new_recovery_codes), 8)
        self.assertTrue(set(new_recovery_codes).isdisjoint(self.old_recovery_codes))
        self.credential.refresh_from_db()
        self.assertEqual(decrypt_secret(self.credential.secret_ciphertext), new_secret)
        self.assertNotEqual(self.credential.version, old_version)
        self.assertEqual(self.credential.enabled_at, self.now)
        self.assertTrue(set(self.old_recovery_codes).isdisjoint(self.credential.recovery_hashes))
        self.assertTrue(set(self.credential.recovery_hashes) == {recovery_hash(c) for c in new_recovery_codes})
        with patch('club_accounts.otp.timezone.now', return_value=self.now):
            self.assertIsNone(matching_counter(new_secret, old_code))
            for old_code_value in (old_code, self.old_recovery_codes[0]):
                with self.assertRaisesMessage(ValueError, '动态验证码错误、已使用或已过期'):
                    consume_bound_otp(self.credential, old_code_value)
            self.credential.refresh_from_db()
            self.assertEqual(self.credential.last_counter, int(self.now.timestamp()) // 30)
            self.now += timedelta(seconds=30)
            challenge = otp_login_gate(self.account, {}, 'provider').data['data']['otpChallenge']
            result = otp_login_gate(
                self.account,
                {'otpChallenge': challenge, 'otpCode': self.code(new_secret)},
                'provider',
            )
        self.assertIsInstance(result, dict)
        self.assertTrue(result['otp_verified'])
        audit = AdminAuditLog.objects.get(
            resource='otp_replace', object_id=str(self.account.pk), status_code=200,
        )
        self.assertEqual(audit.request_body, {'event': 'replaced'})
        self.assertEqual(audit.path, SETUP_URL)
        self.assertEqual(audit.operator_account_id, self.account.pk)
        self.assertEqual(audit.operator_name, self.account.username)
        audit_text = str(audit.request_body)
        for sensitive in (new_secret, old_code, *new_recovery_codes):
            self.assertNotIn(sensitive, audit_text)

    def test_wrong_current_factor_rejected_without_changing_credential(self):
        before_cipher = self.credential.secret_ciphertext
        before_version = self.credential.version
        before_count = OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace').count()
        response = self.replace_post({'otpCode': self.wrong_code(self.secret)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 400)
        self.assertEqual(response.data['errorCode'], 'OTP_INVALID')
        self.credential.refresh_from_db()
        self.assertEqual(self.credential.secret_ciphertext, before_cipher)
        self.assertEqual(self.credential.version, before_version)
        self.assertEqual(self.credential.last_counter, -1)
        self.assertEqual(OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace').count(), before_count)

    def test_cooldown_blocks_immediate_replace_until_window_passes(self):
        new_secret, _, _ = self.complete_replace()
        self.now += timedelta(seconds=30)
        pending_before = OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace', consumed=False).count()
        blocked = self.replace_post({'otpCode': self.code(new_secret)})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.data['code'], 429)
        self.assertEqual(blocked.data['errorCode'], 'OTP_REPLACE_COOLDOWN')
        self.assertEqual(
            OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace', consumed=False).count(),
            pending_before,
        )
        self.assertEqual(decrypt_secret(OtpCredential.objects.get(pk=self.credential.pk).secret_ciphertext), new_secret)
        OtpCredential.objects.filter(pk=self.credential.pk).update(
            enabled_at=self.now - timedelta(minutes=10, seconds=1),
        )
        started = self.replace_post({'otpCode': self.code(new_secret)})
        self.assertEqual(started.data['code'], 0, started.data)
        self.assertNotEqual(started.data['data']['otpSecret'], new_secret)

    def test_stale_and_parallel_replace_challenges_cannot_override_credential(self):
        first = self.start_replace().data
        self.assertEqual(first['code'], 0, first)
        self.now += timedelta(seconds=30)
        second = self.start_replace().data
        self.assertEqual(second['code'], 0, second)
        stale_setup = OtpLoginChallenge.objects.create(
            account=self.account, scope='setup', password_fingerprint='x' * 64,
            secret_ciphertext=encrypt_secret('MFRGGZDFMZTWQ2LL'),
            expires_at=self.now + timedelta(minutes=10),
        )
        first_secret = first['data']['otpSecret']
        confirmed = self.replace_post({
            'otpChallenge': first['data']['otpChallenge'],
            'otpCode': self.code(first_secret),
        }).data
        self.assertEqual(confirmed['code'], 0, confirmed)
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), first_secret)
        new_version = credential.version
        stale_setup.refresh_from_db()
        self.assertTrue(stale_setup.consumed)
        second_secret = second['data']['otpSecret']
        stale = self.replace_post({
            'otpChallenge': second['data']['otpChallenge'],
            'otpCode': self.code(second_secret),
        }).data
        self.assertEqual(stale['code'], 400)
        self.assertEqual(stale['errorCode'], 'OTP_INVALID')
        self.assertEqual(stale['msg'], '换绑请求已失效，请重新发起换绑')
        credential.refresh_from_db()
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), first_secret)
        self.assertEqual(credential.version, new_version)

    def test_password_change_invalidates_pending_replace_without_overwriting(self):
        started = self.start_replace().data
        self.assertEqual(started['code'], 0, started)
        new_secret = started['data']['otpSecret']
        before_cipher = OtpCredential.objects.get(pk=self.credential.pk).secret_ciphertext
        self.account.set_password('another-password')
        self.account.save(update_fields=['password'])
        response = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        }).data
        self.assertEqual(response['code'], 400)
        self.assertEqual(response['msg'], '换绑状态已变化，请重新发起')
        self.assertTrue(OtpLoginChallenge.objects.get(pk=started['data']['otpChallenge']).consumed)
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(credential.secret_ciphertext, before_cipher)
        self.assertEqual(credential.version, self.credential.version)
        audit = AdminAuditLog.objects.get(
            resource='otp_replace', object_id=str(self.account.pk), status_code=400,
        )
        self.assertEqual(audit.request_body, {'event': 'fingerprint_mismatch'})
        self.assertEqual(audit.path, SETUP_URL)
        self.assertNotIn(new_secret, str(audit.request_body))

    def test_pending_replace_challenge_limit(self):
        for _ in range(5):
            response = self.start_replace().data
            self.assertEqual(response['code'], 0, response)
            self.now += timedelta(seconds=30)
        blocked = self.start_replace()
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.data['errorCode'], 'OTP_REPLACE_LIMIT')
        self.assertEqual(
            OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace', consumed=False).count(),
            5,
        )

    def test_expired_replace_challenge_rejected(self):
        started = self.start_replace().data
        self.assertEqual(started['code'], 0, started)
        new_secret = started['data']['otpSecret']
        self.now += timedelta(minutes=11)
        response = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        }).data
        self.assertEqual(response['code'], 400)
        self.assertEqual(response['msg'], '换绑请求已失效，请重新发起换绑')
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), self.secret)

    def test_confirm_attempt_limit_consumes_challenge_and_preserves_credential(self):
        started = self.start_replace().data
        self.assertEqual(started['code'], 0, started)
        new_secret = started['data']['otpSecret']
        wrong = self.wrong_code(new_secret)
        for _ in range(5):
            response = self.replace_post({
                'otpChallenge': started['data']['otpChallenge'],
                'otpCode': wrong,
            }).data
            self.assertEqual(response['code'], 400)
        challenge = OtpLoginChallenge.objects.get(pk=started['data']['otpChallenge'])
        self.assertEqual(challenge.attempts, 5)
        self.assertTrue(challenge.consumed)
        self.assertEqual(
            OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace', consumed=False).count(),
            0,
        )
        blocked = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        }).data
        self.assertEqual(blocked['code'], 400)
        self.assertEqual(blocked['msg'], '换绑请求已失效，请重新发起换绑')
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), self.secret)
        self.assertEqual(credential.version, self.credential.version)

    def test_replace_responses_disable_caching(self):
        start_response = self.start_replace()
        self.assertEqual(start_response.status_code, 200)
        self.assertEqual(start_response['Cache-Control'], 'no-store')
        self.assertEqual(start_response['Pragma'], 'no-cache')
        new_secret = start_response.data['data']['otpSecret']
        confirm_response = self.replace_post({
            'otpChallenge': start_response.data['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        })
        self.assertEqual(confirm_response.status_code, 200)
        self.assertEqual(confirm_response['Cache-Control'], 'no-store')
        self.assertEqual(confirm_response['Pragma'], 'no-cache')

    def test_other_account_challenge_is_rejected(self):
        other_user = make_provider()
        other = get_or_create_account_for_legacy_user(other_user)
        other.phone = '13800002222'
        other.is_phone_verified = True
        other.save(update_fields=['phone', 'is_phone_verified'])
        other_secret = 'KRSXG5CTMVRXEZLU'
        other_credential = OtpCredential.objects.create(
            account=other, secret_ciphertext=encrypt_secret(other_secret), recovery_hashes=[],
        )
        OtpCredential.objects.filter(pk=other_credential.pk).update(enabled_at=self.now - timedelta(minutes=11))
        started = self.post({'action': 'replace', 'otpCode': self.code(other_secret)}, account=other).data
        self.assertEqual(started['code'], 0, started)
        response = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(started['data']['otpSecret']),
        }).data
        self.assertEqual(response['code'], 400)
        self.assertEqual(response['msg'], '换绑请求无效，请重新发起换绑')
        other_challenge = OtpLoginChallenge.objects.get(pk=started['data']['otpChallenge'])
        self.assertFalse(other_challenge.consumed)
        self.assertEqual(other_challenge.attempts, 0)
        other_credential.refresh_from_db()
        self.assertEqual(decrypt_secret(other_credential.secret_ciphertext), other_secret)
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), self.secret)
        self.assertEqual(credential.version, self.credential.version)

    def test_setup_and_login_challenges_cannot_be_used_for_replace(self):
        setup_secret = 'MFRGGZDFMZTWQ2LL'
        setup_challenge = OtpLoginChallenge.objects.create(
            account=self.account, scope='setup', password_fingerprint='x' * 64,
            secret_ciphertext=encrypt_secret(setup_secret),
            expires_at=self.now + timedelta(minutes=10),
        )
        login_challenge = OtpLoginChallenge.objects.create(
            account=self.account, scope='provider', password_fingerprint='x' * 64,
            expires_at=self.now + timedelta(minutes=10),
        )
        for challenge, secret in ((setup_challenge, setup_secret), (login_challenge, self.secret)):
            response = self.replace_post({
                'otpChallenge': str(challenge.pk),
                'otpCode': self.code(secret),
            }).data
            self.assertEqual(response['code'], 400)
            self.assertEqual(response['msg'], '换绑请求无效，请重新发起换绑')
            challenge.refresh_from_db()
            self.assertFalse(challenge.consumed)
            self.assertEqual(challenge.attempts, 0)
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(credential.version, self.credential.version)
        self.assertEqual(decrypt_secret(credential.secret_ciphertext), self.secret)

    def test_recovery_code_can_authorize_replace(self):
        started = self.replace_post({'otpCode': self.old_recovery_codes[0]}).data
        self.assertEqual(started['code'], 0, started)
        credential = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(len(credential.recovery_hashes), 7)
        new_secret = started['data']['otpSecret']
        confirmed = self.replace_post({
            'otpChallenge': started['data']['otpChallenge'],
            'otpCode': self.code(new_secret),
        }).data
        self.assertEqual(confirmed['code'], 0, confirmed)
        credential.refresh_from_db()
        self.assertEqual(len(credential.recovery_hashes), 8)
        self.assertNotIn(recovery_hash(self.old_recovery_codes[0]), credential.recovery_hashes)

    def test_failure_after_consuming_factor_rolls_back_challenge_and_counter(self):
        before = OtpCredential.objects.get(pk=self.credential.pk)
        challenge_count = OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace').count()
        with patch('club_accounts.otp._totp_enrollment_payload', side_effect=RuntimeError('qr failed')):
            with self.assertRaises(RuntimeError):
                self.start_replace()
        after = OtpCredential.objects.get(pk=self.credential.pk)
        self.assertEqual(after.last_counter, before.last_counter)
        self.assertEqual(after.secret_ciphertext, before.secret_ciphertext)
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.enabled_at, before.enabled_at)
        self.assertEqual(
            OtpLoginChallenge.objects.filter(account=self.account, scope='otp_replace').count(),
            challenge_count,
        )

    def test_first_bind_without_action_still_works_and_rebind_is_rejected(self):
        self.credential.delete()
        first = self.post({}).data
        self.assertEqual(first['code'], 0, first)
        self.assertTrue(first['data']['requiresOTPSetup'])
        secret = first['data']['otpSecret']
        completed = self.post({
            'otpChallenge': first['data']['otpChallenge'],
            'otpCode': self.code(secret),
        }).data
        self.assertEqual(completed['code'], 0, completed)
        self.assertTrue(completed['data']['isOtpBound'])
        self.assertEqual(len(completed['data']['recoveryCodes']), 8)
        repeated = self.post({}).data
        self.assertEqual(repeated['code'], 400)
        self.assertEqual(repeated['msg'], '验证器已绑定，不能重复绑定')
