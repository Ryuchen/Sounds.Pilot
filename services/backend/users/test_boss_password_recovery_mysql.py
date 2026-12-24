import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from users.test_boss_password_recovery import BACKUP, NEW, OLD, RESET, Challenge, RecoveryApi, enroll


logger = logging.getLogger('pilot.users.boss_password_recovery.lock_test')


@skipUnless(connections[RecoveryApi.store_alias].vendor == 'mysql', 'requires registered MySQL with real row locks')
@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class BossRecoveryLockTests(RecoveryApi, TransactionTestCase):
    def setUp(self):
        require_disposable_mysql(connections[self.store_alias])
        super().setUp()

    def submit(self, nonce, code, password=NEW, otp=None):
        close_old_connections()
        try:
            response = APIClient(HTTP_HOST='sl.esports.club').post(RESET, {
                'smsChallenge': nonce, 'smsCode': code, 'password': password, 'otpCode': otp,
            }, format='json')
            return response.status_code
        finally:
            connections.close_all()

    def wait_on(self, model, number):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            sessions = mysql_locking_sessions(connections[self.store_alias], model._meta.db_table)
            if len(set(sessions)) == number:
                logger.info('Observed MySQL lock wait: table=%s connections=%s',
                            model._meta.db_table, sorted(sessions))
                return
            sleep(0.02)
        self.fail(f'Expected {number} blocked connections on {model._meta.db_table}')

    def test_two_submissions_wait_on_same_challenge_and_only_one_password_commits(self):
        credential = enroll(self.account)
        nonce, code = self.sms()
        passwords = ('race-password-first', 'race-password-second')
        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic(using=self.store_alias):
                Challenge.objects.select_for_update().get(nonce=nonce)
                pending = [pool.submit(self.submit, nonce, code, password, BACKUP) for password in passwords]
                self.wait_on(Challenge, 2)
            results = [job.result(timeout=15) for job in pending]
        self.assertCountEqual(results, [200, 400])
        self.account.refresh_from_db()
        credential.refresh_from_db()
        row = Challenge.objects.get(nonce=nonce)
        self.assertEqual((row.consumed, row.attempts, self.account.boss_session_generation), (True, 1, 1))
        self.assertTrue(self.account.check_password(passwords[results.index(200)]))
        self.assertFalse(self.account.check_password(passwords[results.index(400)]))
        self.assertEqual(credential.recovery_hashes, [])
        logger.info('Concurrent confirmations returned %s; generation=%s attempts=%s',
                    results, self.account.boss_session_generation, row.attempts)

    def test_waiting_confirmation_rereads_membership_password_and_factor(self):
        for change in ('cycle', 'password', 'factor'):
            with self.subTest(change=change):
                Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
                nonce, code = self.sms()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with transaction.atomic(using=self.store_alias):
                        owner = ClubAccount.objects.select_for_update().get(pk=self.account.pk)
                        pending = pool.submit(self.submit, nonce, code, NEW, BACKUP)
                        self.wait_on(ClubAccount, 1)
                        if change == 'cycle':
                            ClubAccount.objects.filter(pk=owner.pk).update(business_cycle=owner.business_cycle+1)
                        elif change == 'password':
                            owner.set_password('independently-changed')
                            owner.save(update_fields=['password'])
                        else:
                            enroll(owner)
                    self.assertEqual(pending.result(timeout=15), 400)
                owner.refresh_from_db()
                self.assertFalse(owner.check_password(NEW))
                self.assertEqual(owner.boss_session_generation, 0)
                self.assertFalse(Challenge.objects.get(nonce=nonce).consumed)

    def test_expiry_while_waiting_for_account_lock_prevents_reset(self):
        nonce, code = self.sms()
        before_wait = timezone.now()
        expired = Event()
        with patch('users.boss_password_recovery.timezone') as clock, ThreadPoolExecutor(max_workers=1) as pool:
            clock.now.side_effect = lambda: before_wait + (timedelta(minutes=5) if expired.is_set() else timedelta())
            with transaction.atomic(using=self.store_alias):
                ClubAccount.objects.select_for_update().get(pk=self.account.pk)
                pending = pool.submit(self.submit, nonce, code)
                self.wait_on(ClubAccount, 1)
                expired.set()
            self.assertEqual(pending.result(timeout=15), 400)
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password(OLD))
        self.assertFalse(Challenge.objects.get(nonce=nonce).consumed)
