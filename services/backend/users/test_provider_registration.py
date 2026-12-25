from datetime import timedelta
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from club_accounts.models import ClubAccount, LegacyAccountMap, OtpCredential
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider, make_service
from users.models import EscortLevel, EscortProfile, ProviderRegistration
from users.provider_registration import decrypt_identity, validate_identity
from users.recruitment_models import RecruitmentPosition, RecruitmentPositionRule
from wallet.models import CashDepositTopup, Transaction, Wallet, get_platform_wallet


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], WECHAT_MOCK_LOGIN=False)
class ProviderRegistrationTests(APITestCase):
    url = '/api/provider-registration/'

    def setUp(self):
        self.folder = TemporaryDirectory(prefix='pilot-registration-')
        self.addCleanup(self.folder.cleanup)
        setting = override_settings(MEDIA_ROOT=self.folder.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.level = EscortLevel.objects.create(name='审核测试等级', commission_rate=20, sort_order=1)

    def picture(self, name='proof.png', color='#a2b5cc'):
        data = BytesIO()
        Image.new('RGB', (64, 40), color).save(data, 'PNG')
        return SimpleUploadedFile(name, data.getvalue(), content_type='image/png')

    def identity(self, sequence='001'):
        stem = '11010119900101' + sequence
        weights = (7,9,10,5,8,4,2,1,6,3,7,9,10,5,8,4,2)
        return stem + '10X98765432'[sum(int(n)*w for n,w in zip(stem, weights)) % 11]

    def payload(self, **changes):
        return {
            'username':'register_test', 'password':'test-password-only', 'phone':'13900001001',
            'real_name':'注册测试', 'id_number':self.identity(), 'display_name':'测试结单昵称',
            **{name:self.picture(name+'.png') for name in ('id_front','id_back','deposit_proof')},
            **changes,
        }

    def submit(self, **changes):
        response = self.client.post(self.url, self.payload(**changes), format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        return ProviderRegistration.objects.get(pk=response.data['data']['id'])

    def authenticate_admin(self, perms=None):
        user = make_console_user(perms=perms or ['registration:view','registration:audit'])
        account = get_or_create_account_for_legacy_user(user)
        from console.models import AdminMembership
        AdminMembership.objects.filter(user=user).update(account=account)
        token,_ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer '+token)
        return account

    def approve(self, row, **changes):
        return self.client.post(
            f'/api/admin/provider-registrations/{row.pk}/approve/',
            {'revision':row.revision,'level_id':self.level.pk,'identity_confirmed':True,
             'deposit_confirmed':True,'deposit_paid':40000,**changes},format='json',
        )

    def test_pending_is_encrypted_private_and_cannot_login(self):
        row = self.submit()
        self.assertNotIn(self.identity(), row.id_number_ciphertext)
        self.assertEqual(decrypt_identity(row.id_number_ciphertext), self.identity())
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        login = self.client.post('/api/users/account-login/',{'username':row.username,'password':'test-password-only'})
        self.assertNotEqual(login.data['code'],0)
        with override_settings(WECHAT_MOCK_LOGIN=True):
            self.assertNotEqual(self.client.post('/api/users/account-login/',{'username':row.username,'password':'test-password-only'}).data['code'],0)
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        status = self.client.post(self.url+'status/',{'username':row.username,'password':'test-password-only'})
        self.assertEqual(status.data['code'],0)
        self.assertFalse(any(k in status.data['data'] for k in ('id_number','password_hash','id_front_url','phone','real_name')))
        self.assertEqual(self.client.get('/media/'+row.id_front.name).status_code,404)

    def test_recruitment_submission_pins_rule_and_cannot_bypass_admission(self):
        operator = self.authenticate_admin()
        self.client.credentials()
        position = RecruitmentPosition.objects.create(code='game-coach')
        terms = {'title': '游戏教练', 'training_standard': '训练规则', 'assessment_standard': '考试规则',
                 'validity_days': 30, 'operator': operator}
        RecruitmentPositionRule.objects.create(position=position, version=1, accepting=True, **terms)
        fields = {'position_code': position.code, 'expected_position_version': '1',
                  'client_request_id': 'apply-for-game-coach'}
        rules = self.client.get(self.url+'rules/').data['data']['recruitment_positions']
        self.assertEqual(rules, [{'code': 'game-coach', 'title': '游戏教练', 'version': 1}])
        for changes in ({'position_code': 'other-store-role'}, {'expected_position_version': '2'}):
            rejected = self.client.post(self.url, self.payload(**(fields | changes)), format='multipart')
            self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertFalse(ProviderRegistration.objects.exists())
        created = self.client.post(self.url, self.payload(**fields), format='multipart')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['data']['recruitment'], {'position_code': 'game-coach', 'version': 1})
        row = ProviderRegistration.objects.get(pk=created.data['data']['id'])
        RecruitmentPositionRule.objects.create(position=position, version=2, accepting=False, **terms)
        from common.compliance import ComplianceUnavailable
        with patch('common.compliance.check_content', side_effect=ComplianceUnavailable()) as check:
            replay = self.client.post(self.url, self.payload(**fields), format='multipart')
        check.assert_not_called()
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(replay.json(), created.json())
        self.assertEqual(replay['Cache-Control'], 'no-store')
        for changes in ({'display_name': '另一姓名'}, {'password': 'somebody-else'},
                        {'id_front': self.picture('different.png', '#ccccaa')}, {'expected_position_version': '2'}):
            conflict = self.client.post(self.url, self.payload(**(fields | changes)), format='multipart')
            self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(ProviderRegistration.objects.count(), 1)
        self.assertEqual(self.client.get(self.url+'rules/').data['data']['recruitment_positions'], [])
        blocked = self.client.post(self.url, self.payload(**(fields | {'username': 'new_applicant',
            'phone': '13900001002', 'id_number': self.identity('002'), 'expected_position_version': '2'})), format='multipart')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        status = self.client.post(self.url+'status/', {'username': row.username, 'password': 'test-password-only'})
        self.assertEqual(status.data['data']['recruitment'], created.data['data']['recruitment'])
        rejected_status = self.client.post(self.url+'status/', {'username': row.username, 'password': 'another-password'})
        self.assertEqual(rejected_status.status_code, 400)
        self.authenticate_admin()
        self.assertEqual(self.approve(row).status_code, 409)
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        self.assertFalse(CashDepositTopup.objects.filter(source_registration=row).exists())
        row.refresh_from_db()
        self.assertEqual(row.status, ProviderRegistration.Status.PENDING)

    def test_recruitment_results_preserve_training_and_assessment_evidence(self):
        operator = self.authenticate_admin()
        self.client.credentials()
        position = RecruitmentPosition.objects.create(code='coach')
        rule = RecruitmentPositionRule.objects.create(position=position, version=1, title='游戏教练',
            training_standard='训练规则', assessment_standard='考核规则', validity_days=30,
            accepting=True, operator=operator)
        row = self.submit(position_code=position.code, expected_position_version=1, client_request_id='results-intake')
        earned_at = timezone.now()
        url = f'/api/admin/recruitment/applications/{row.pk}/results/'
        training = {'stage': 'TRAINING', 'passed': True, 'source_reference': 'training-record/314',
                    'revision': row.revision, 'occurred_at': earned_at.isoformat(), 'client_request_id': 'training-314'}
        assessment = {**training, 'stage': 'ASSESSMENT', 'source_reference': 'exam-record/890',
                      'client_request_id': 'exam-890'}

        self.authenticate_admin(['recruitment:view', 'registration:view'])
        self.assertEqual(self.client.post(url, training, format='json').status_code, 403)
        grader = self.authenticate_admin(['recruitment:view', 'registration:view', 'recruitment:assess'])
        self.assertEqual(self.client.post(url, assessment, format='json').status_code, 409)
        self.assertEqual(self.client.post(url, {**training, 'revision': 2}, format='json').status_code, 409)
        self.assertEqual(self.client.post(url, {
            **training, 'occurred_at': (earned_at + timedelta(days=1)).isoformat(),
        }, format='json').status_code, 400)

        first = self.client.post(url, training, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        replay = self.client.post(url, training, format='json')
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self.client.post(url, {**training, 'passed': False}, format='json').status_code, 409)
        tested = self.client.post(url, assessment, format='json')
        self.assertEqual(tested.status_code, 201, tested.data)
        self.assertEqual(tested.data['data']['training_result_id'], first.data['data']['id'])
        self.assertEqual(tested.data['data']['position_rule_id'], rule.pk)
        self.assertEqual(tested.data['data']['recorded_by_id'], grader.pk)
        self.assertEqual(tested.data['data']['valid_until'], (earned_at + timedelta(days=30)).isoformat())
        results = self.client.get(url).data['data']['list']
        self.assertEqual({item['source_reference'] for item in results}, {'training-record/314', 'exam-record/890'})
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        from console.models import AdminAuditLog
        self.assertEqual(AdminAuditLog.objects.filter(path=url, status_code=201).count(), 2)

        self.client.credentials()
        progress = self.client.post(self.url+'status/', {'username': row.username, 'password': 'test-password-only'})
        self.assertEqual(progress.data['data']['recruitment_progress']['training'], {'passed': True})
        self.assertTrue(progress.data['data']['recruitment_progress']['assessment']['passed'])
        self.assertNotIn('exam-record/890', str(progress.data))

        self.authenticate_admin()
        rejected = self.client.post(f'/api/admin/provider-registrations/{row.pk}/reject/', {
            'revision': row.revision, 'review_note': '请重新核对身份材料',
        }, format='json')
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.client.credentials()
        resubmitted = self.client.post(self.url+'resubmit/', self.payload(id_number=self.identity('002')),
                                       format='multipart')
        self.assertEqual(resubmitted.status_code, 200, resubmitted.data)
        progress = self.client.post(self.url+'status/', {'username': row.username, 'password': 'test-password-only'})
        self.assertEqual(progress.data['data']['recruitment_progress'], {'training': None, 'assessment': None})
        self.assertEqual(row.recruitment_results.count(), 2)

    def test_recruitment_admission_requires_current_evidence_and_creates_one_account_cycle(self):
        from console.models import AdminAuditLog
        assessor = self.authenticate_admin(['recruitment:view', 'registration:view', 'recruitment:assess'])
        self.client.credentials()
        position = RecruitmentPosition.objects.create(code='coach-admission')
        RecruitmentPositionRule.objects.create(position=position, version=1, title='游戏教练',
            training_standard='训练规则', assessment_standard='考核规则', validity_days=10,
            accepting=True, operator=assessor)
        application = self.submit(position_code=position.code, expected_position_version=1,
                                  client_request_id='admission-intake')
        url = f'/api/admin/provider-registrations/{application.pk}/admit/'
        body = {'revision': application.revision, 'level_id': self.level.pk, 'identity_confirmed': True,
                'deposit_confirmed': True, 'deposit_paid': application.deposit_required,
                'assessment_result_id': 1, 'client_request_id': 'admission-1'}
        self.authenticate_admin()
        self.assertEqual(self.client.post(url, body, format='json').status_code, 403)

        self.authenticate_admin(['recruitment:view', 'registration:view', 'recruitment:assess'])
        time = timezone.now()
        evidence_url = f'/api/admin/recruitment/applications/{application.pk}/results/'
        evidence = {'passed': True, 'revision': application.revision, 'occurred_at': time.isoformat()}
        trained = self.client.post(evidence_url, {**evidence, 'stage': 'TRAINING',
            'source_reference': 'training-actual-1', 'client_request_id': 'training-actual-1'}, format='json')
        self.assertEqual(trained.status_code, 201, trained.data)
        assessed = self.client.post(evidence_url, {**evidence, 'stage': 'ASSESSMENT',
            'source_reference': 'exam-actual-2', 'client_request_id': 'exam-actual-2'}, format='json')
        self.assertEqual(assessed.status_code, 201, assessed.data)
        body['assessment_result_id'] = assessed.data['data']['id']

        actor = self.authenticate_admin(['recruitment:view', 'registration:view', 'registration:audit', 'recruitment:admit'])
        with patch('console.recruitment_admission.timezone.now', return_value=time + timedelta(days=10)):
            expired = self.client.post(url, body, format='json')
        self.assertEqual(expired.status_code, 409, expired.data)
        self.assertFalse(ClubAccount.objects.filter(username=application.username).exists())
        self.assertFalse(CashDepositTopup.objects.filter(source_registration=application).exists())
        self.assertEqual(self.approve(application).status_code, 409)

        from stores.db import transaction
        with transaction.atomic():
            ClubAccount.objects.create_account(username='opened_in_review', password='test-password-only',
                account_type=ClubAccount.AccountType.PROVIDER, phone=application.phone)
            collision = self.client.post(url, body, format='json')
            self.assertEqual(collision.status_code, 409, collision.data)
            self.assertFalse(ClubAccount.objects.filter(username=application.username).exists())
            self.assertFalse(CashDepositTopup.objects.filter(source_registration=application).exists())
            transaction.set_rollback(True)

        accepted = self.client.post(url, body, format='json')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        account = ClubAccount.objects.get(username=application.username)
        self.assertEqual(accepted.data['data']['account_id'], account.pk)
        self.assertEqual(accepted.data['data']['business_cycle'], account.business_cycle)
        self.assertEqual(accepted.data['data']['admitted_by_id'], actor.pk)
        self.assertFalse(account.is_openid_bound)
        deposit = CashDepositTopup.objects.get(source_registration=application)
        self.assertEqual((deposit.account_id, deposit.account_business_cycle, deposit.amount),
                         (account.pk, account.business_cycle, application.deposit_required))
        self.assertEqual((deposit.platform_transaction.tx_type, deposit.platform_transaction.amount),
                         (Transaction.TxType.DEPOSIT_INCOME, deposit.amount))
        self.assertEqual(deposit.platform_transaction.balance_after - deposit.platform_transaction.balance_before,
                         deposit.amount)
        EscortLevel.objects.filter(pk=self.level.pk).update(is_active=False)
        with patch('console.recruitment_admission.timezone.now', return_value=time + timedelta(days=10)):
            replay = self.client.post(url, body, format='json')
        self.assertEqual(replay.json(), accepted.json())
        different = self.client.post(url, {**body, 'review_note': '改动原凭证'}, format='json')
        self.assertEqual(different.status_code, 409)
        self.assertEqual(AdminAuditLog.objects.filter(path=url, status_code=201).count(), 1)
        self.assertEqual(CashDepositTopup.objects.filter(source_registration=application).count(), 1)

        from orders.reservation_services import ReservationError, validate_reservation_provider_availability
        profile = EscortProfile.objects.get(account=account)
        profile.status = EscortProfile.Status.AVAILABLE
        profile.save(update_fields=['status'])
        with override_settings(PROVIDER_WECHAT_GATE_ENABLED=False):
            self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), '')
            validate_reservation_provider_availability(profile)
            directory_url = f'/api/users/escorts/{account.pk}/'
            self.assertTrue(self.client.get(directory_url).data['data']['can_order'])
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)
            profile.refresh_from_db()
            reason = '本店招聘录取凭证待核对，请完成当前周期录取'
            self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), reason)
            detail = self.client.get(directory_url).data['data']
            self.assertFalse(detail['can_order'])
            self.assertEqual(detail['order_unavailable_reason'], reason)
            with self.assertRaisesMessage(ReservationError, reason):
                validate_reservation_provider_availability(profile)
            self.assertEqual(profile.order_acceptance_error(reservation_confirmed_at=time,
                                                             require_current_schedule=False), '')

    def test_missing_corrupt_and_oversize_photos_and_invalid_identity_are_rejected(self):
        bad_identity = self.payload(id_number=self.identity()[:-1]+'A')
        missing = self.payload()
        del missing['id_back']
        corrupt = self.payload(id_front=SimpleUploadedFile('id.png',b'not-an-image',content_type='image/png'))
        too_large = self.picture()
        too_large.size = 5*1024*1024+1
        from users.provider_registration import validate_picture
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            validate_picture(too_large)
        jpeg = BytesIO()
        Image.new('RGB', (64, 40), '#a2b5cc').save(jpeg, 'JPEG')
        truncated = SimpleUploadedFile('truncated.jpg', jpeg.getvalue()[:-1], content_type='image/jpeg')
        with self.assertRaises(ValidationError):
            validate_picture(truncated)
        gif = BytesIO()
        Image.new('RGB', (64, 40), '#a2b5cc').save(gif, 'GIF')
        with self.assertRaises(ValidationError):
            validate_picture(SimpleUploadedFile('fake.png', gif.getvalue(), content_type='image/png'))
        for data in (bad_identity, missing, corrupt):
            response = self.client.post(self.url,data,format='multipart')
            self.assertEqual(response.status_code,400)
        self.assertFalse(ProviderRegistration.objects.exists())
        with self.assertRaises(ValidationError):
            validate_identity('110101209001010015')

    def test_duplicate_username_phone_and_identity_cannot_create_extra_accounts(self):
        self.submit()
        for data in (
            self.payload(username='REGISTER_TEST',phone='13900001002',id_number=self.identity('002')),
            self.payload(username='other_test',id_number=self.identity('003')),
            self.payload(username='other_test',phone='13900001003'),
        ):
            self.assertEqual(self.client.post(self.url,data,format='multipart').status_code,409)
        self.assertEqual(ProviderRegistration.objects.count(),1)

    def test_approval_is_atomic_idempotent_and_login_requires_sms_without_otp(self):
        row = self.submit()
        self.authenticate_admin()
        before = get_platform_wallet().balance
        self.assertEqual(self.approve(row).data['code'],0)
        row.refresh_from_db()
        self.assertEqual(self.approve(row).data['code'],0)
        account = ClubAccount.objects.get(username=row.username)
        self.assertTrue(account.check_password('test-password-only'))
        self.assertEqual(LegacyAccountMap.objects.filter(account=account).count(),1)
        profile = EscortProfile.objects.get(account=account)
        self.assertEqual((profile.display_name,profile.is_verified,profile.deposit_mode,profile.deposit_paid),
                         ('测试结单昵称',True,'CASH',40000))
        wallet = Wallet.objects.get(account=account)
        self.assertEqual((wallet.balance, wallet.total_recharge), (0, 0))
        self.assertEqual(get_platform_wallet().balance-before,40000)
        self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT_INCOME').count(),1)
        self.assertFalse(Transaction.objects.filter(tx_type__in=['TOPUP', 'DEPOSIT'],wallet__account=account).exists())
        receipt = CashDepositTopup.objects.get(source_registration=row)
        self.assertEqual((receipt.kind, receipt.amount, receipt.account_id), ('INITIAL', 40000, account.pk))
        self.assertEqual(receipt.platform_transaction.amount, 40000)
        from django.core.management import call_command
        report = StringIO()
        call_command('backfill_deposit_platform_income', stdout=report)
        self.assertIn('差额 [1]+[1a]-[2]：0', report.getvalue())
        self.assertIn('待回补金额 [1]+[1a]-[4]：0', report.getvalue())
        self.assertFalse(OtpCredential.objects.filter(account=account).exists())
        self.client.credentials()
        with override_settings(LOGIN_OTP_REQUIRED=True):
            with patch('users.password_login.send_verification_code'):
                response=self.client.post('/api/users/password-login/',{'audience':'provider',
                    'username':row.username,'password':'test-password-only'},format='json')
            self.assertTrue(response.data['data']['requiresSms'])
            self.assertNotIn('token',response.data['data'])

    def test_cash_approval_posts_original_receipt_in_store_wallet_unit(self):
        from console.deposit_clearance import refund_wait_state
        from site_messages.models import DepositEventNotice

        row = self.submit()
        actor = self.authenticate_admin()
        store_wallet = get_platform_wallet()
        store_wallet.coin_units_per_coin = 100
        store_wallet.save(update_fields=['coin_units_per_coin'])
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.approve(row, deposit_paid=40001)
            self.assertEqual(approved.data['code'], 0, approved.data)
        self.assertEqual(self.approve(row, deposit_paid=40001).data, approved.data)
        receipt = CashDepositTopup.objects.get(source_registration=row)
        wallet = Wallet.objects.get(account_id=receipt.account_id)
        self.assertEqual((row.deposit_required, receipt.amount, receipt.operator_id), (40000, 40001, actor.pk))
        self.assertEqual((wallet.balance, wallet.coin_units_per_coin), (0, 100))
        self.assertEqual(receipt.profile.deposit_paid_hundredths, 400010)
        self.assertEqual((receipt.platform_transaction.amount, receipt.platform_transaction.coin_units_per_coin), (400010, 100))
        self.assertEqual(get_platform_wallet().balance, 400010)
        self.assertEqual(DepositEventNotice.objects.get(topup=receipt).status, 'SENT')
        wait = refund_wait_state(receipt.profile, wallet)
        self.assertEqual((wait['status'], wait['cleared_at']), ('WAITING', receipt.created_at))

    def test_audit_requires_read_and_audit_permissions(self):
        row=self.submit()
        for permissions in (['registration:view'],['registration:audit'],['escort:edit']):
            self.authenticate_admin(permissions)
            self.assertEqual(self.approve(row).status_code,403)
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())

    def test_receipt_alone_never_confirms_payment_or_identity(self):
        row=self.submit()
        self.authenticate_admin()
        for changes in ({'identity_confirmed':False},{'deposit_confirmed':False},{'deposit_paid':19999}):
            self.assertEqual(self.approve(row,**changes).status_code,400)
        row.refresh_from_db()
        self.assertEqual(row.status,'PENDING')
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())

    def test_detail_only_exposes_documents_to_authorized_staff(self):
        row=self.submit()
        self.authenticate_admin(['registration:view'])
        listing=self.client.get('/api/admin/provider-registrations/').data['data']['list'][0]
        self.assertEqual(listing['id_number'],'')
        self.assertEqual(listing['id_front_url'],'')
        detail=self.client.get(f'/api/admin/provider-registrations/{row.pk}/').data['data']
        self.assertEqual(detail['id_number'],self.identity())
        ticket_path=detail['id_front_url'].replace('http://testserver','')
        image=self.client.get(ticket_path)
        self.assertEqual(image.status_code,200)
        if image.streaming:
            self.assertTrue(b''.join(image.streaming_content))
        self.authenticate_admin(['escort:view'])
        self.assertEqual(self.client.get(f'/api/admin/provider-registrations/{row.pk}/').status_code,403)
        from console.models import AdminMembership
        # The signed image rechecks the original reader's current permissions.
        original=ClubAccount.objects.filter(username__startswith='user').order_by('id').first()
        AdminMembership.objects.filter(account=original).update(is_active=False)
        self.assertEqual(self.client.get(ticket_path).status_code,404)

    def test_rejection_requires_reason_and_resubmit_invalidates_stale_review(self):
        row=self.submit()
        self.authenticate_admin()
        action=f'/api/admin/provider-registrations/{row.pk}/reject/'
        self.assertEqual(self.client.post(action,{'revision':1,'review_note':''}).status_code,400)
        self.assertEqual(self.client.post(action,{'revision':1,'review_note':'身份证照片不清晰'}).data['code'],0)
        self.client.credentials()
        result=self.client.post(self.url+'status/',{'username':row.username,'password':'test-password-only'})
        self.assertEqual(result.data['data']['review_note'],'身份证照片不清晰')
        with self.captureOnCommitCallbacks(execute=True):
            response=self.client.post(self.url+'resubmit/',self.payload(display_name='补充后昵称'),format='multipart')
        self.assertEqual(response.data['code'],0,response.data)
        row.refresh_from_db()
        self.assertEqual((row.status,row.revision,row.review_note),('PENDING',2,''))
        self.authenticate_admin()
        self.assertEqual(self.approve(row,revision=1).status_code,409)
        self.assertEqual(self.approve(row).data['code'],0)

    def test_approval_failure_rolls_back_account_wallet_and_deposit(self):
        row=self.submit()
        self.authenticate_admin()
        before=get_platform_wallet().balance
        with patch('console.provider_registration.EscortProfile.objects.create',side_effect=RuntimeError('test failure')):
            with self.assertRaises(RuntimeError):
                self.approve(row)
        row.refresh_from_db()
        self.assertEqual(row.status,'PENDING')
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        self.assertEqual(get_platform_wallet().balance,before)

    def test_cash_receipt_failure_rolls_back_registration_and_store_ledger(self):
        row = self.submit()
        self.authenticate_admin()
        before = get_platform_wallet().balance
        with patch('wallet.cash_deposit_models.CashDepositTopup.save', side_effect=RuntimeError('receipt failure')):
            with self.assertRaises(RuntimeError):
                self.approve(row)
        row.refresh_from_db()
        self.assertEqual(row.status, 'PENDING')
        self.assertFalse(ClubAccount.objects.filter(username=row.username).exists())
        self.assertFalse(CashDepositTopup.objects.filter(source_registration=row).exists())
        self.assertEqual(get_platform_wallet().balance, before)

    def test_password_protected_status_and_post_approval_resubmit_refused(self):
        row=self.submit()
        self.assertEqual(self.client.post(self.url+'status/',{'username':row.username,'password':'wrong-password'}).status_code,400)
        self.authenticate_admin()
        self.approve(row)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url+'resubmit/',self.payload(),format='multipart').status_code,409)

    def test_earnings_registration_needs_no_cash_receipt_or_cash_credit(self):
        data=self.payload(deposit_mode='EARNINGS')
        del data['deposit_proof']
        response=self.client.post(self.url,data,format='multipart')
        self.assertEqual(response.status_code,201,response.data)
        row=ProviderRegistration.objects.get(pk=response.data['data']['id'])
        self.assertEqual(row.deposit_required,80000)
        self.assertFalse(row.deposit_proof)
        self.authenticate_admin()
        self.assertEqual(self.approve(row,deposit_paid=20000).status_code,400)
        result=self.approve(row,deposit_paid=0,deposit_confirmed=False)
        self.assertEqual(result.status_code,200,result.data)
        row.refresh_from_db()
        profile=EscortProfile.objects.get(account=row.account)
        self.assertEqual((profile.deposit_mode,profile.deposit_required,profile.deposit_paid),('EARNINGS',80000,0))
        self.assertFalse(Transaction.objects.filter(wallet__account=row.account).exists())
        self.assertEqual(get_platform_wallet().balance,0)

    def test_registration_view_permission_can_read_grade_options(self):
        self.authenticate_admin(['registration:view'])
        response=self.client.get('/api/admin/options/escort-levels/')
        self.assertEqual(response.status_code,200,response.data)

    def test_registration_list_applies_status_and_search_after_real_review(self):
        cash = self.submit()
        earnings_data = self.payload(username='another_test', phone='13900001002', id_number=self.identity('002'),
                                     display_name='单抵测试', deposit_mode='EARNINGS')
        del earnings_data['deposit_proof']
        result = self.client.post(self.url, earnings_data, format='multipart')
        self.assertEqual(result.status_code, 201, result.data)
        other = ProviderRegistration.objects.get(pk=result.data['data']['id'])
        self.authenticate_admin()
        self.assertEqual(self.approve(cash).data['code'], 0)
        pending = self.client.get('/api/admin/provider-registrations/', {'status': 'PENDING'}).data['data']['list']
        self.assertEqual([row['id'] for row in pending], [other.id])
        approved = self.client.get('/api/admin/provider-registrations/', {'status': 'APPROVED', 'search': 'register_test'}).data['data']['list']
        self.assertEqual([row['id'] for row in approved], [cash.id])
        for keyword in ('another_test', '13900001002', '单抵测试', '注册测试'):
            result = self.client.get('/api/admin/provider-registrations/', {'status': 'PENDING', 'search': keyword})
            self.assertEqual([row['id'] for row in result.data['data']['list']], [other.id])
        self.assertEqual(self.client.get('/api/admin/provider-registrations/', {'status': 'INVALID'}).status_code, 400)

    def test_level_deletion_preview_matches_real_references_and_clears_them(self):
        row = self.submit()
        self.authenticate_admin(['registration:view', 'registration:audit', 'escort_level:view', 'escort_level:delete'])
        self.assertEqual(self.approve(row).data['code'], 0)
        service = make_service(required_level=self.level)
        lower = EscortLevel.objects.create(name='较低等级', commission_rate=30, sort_order=0)
        provider = make_provider(level=lower)
        self.assertFalse(provider.escort_profile.can_take_service(service))
        url = f'/api/admin/escort-levels/{self.level.pk}/deletion-impact/'
        impact = self.client.get(url)
        self.assertEqual(impact.data['data'], {'id': self.level.pk, 'name': self.level.name, 'providers': 1, 'services': 1, 'registrations': 1})
        self.assertEqual(self.client.delete(f'/api/admin/escort-levels/{self.level.pk}/').status_code, 200)
        row.refresh_from_db(); service.refresh_from_db()
        self.assertIsNone(row.level_id)
        self.assertIsNone(EscortProfile.objects.get(account=row.account).level_id)
        self.assertIsNone(service.required_level_id)
        self.assertTrue(provider.escort_profile.can_take_service(service))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_level_deletion_preview_requires_view_and_delete_permissions(self):
        url = f'/api/admin/escort-levels/{self.level.pk}/deletion-impact/'
        for permissions in (['escort_level:view'], ['escort_level:delete']):
            self.authenticate_admin(permissions)
            self.assertEqual(self.client.get(url).status_code, 403)


from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from django.db import close_old_connections, connections
from django.test import skipUnlessDBFeature
from rest_framework.test import APIClient, APITransactionTestCase


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], WECHAT_MOCK_LOGIN=False)
@skipUnlessDBFeature('has_select_for_update')
class ConcurrentRegistrationApprovalTests(APITransactionTestCase):
    url = ProviderRegistrationTests.url
    setUp = ProviderRegistrationTests.setUp
    picture = ProviderRegistrationTests.picture
    identity = ProviderRegistrationTests.identity
    payload = ProviderRegistrationTests.payload
    submit = ProviderRegistrationTests.submit
    authenticate_admin = ProviderRegistrationTests.authenticate_admin

    def test_two_reviewers_create_only_one_account_and_one_cash_deposit(self):
        row = self.submit()
        self.authenticate_admin()
        token = self.client._credentials['HTTP_AUTHORIZATION']
        barrier = Barrier(2)
        url = f'/api/admin/provider-registrations/{row.pk}/approve/'
        payload = {'revision': row.revision, 'level_id': self.level.pk, 'identity_confirmed': True,
                   'deposit_confirmed': True, 'deposit_paid': row.deposit_required}
        def approve_once():
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION=token)
                barrier.wait(timeout=15)
                response = client.post(url,payload,format='json')
                return response.status_code,response.data
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(lambda _: approve_once(),range(2)))
        self.assertEqual([code for code,data in results],[200,200],results)
        self.assertEqual(ClubAccount.objects.filter(username=row.username).count(),1)
        self.assertEqual(EscortProfile.objects.filter(account__username=row.username).count(),1)
        self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT_INCOME').count(),1)
        self.assertEqual(get_platform_wallet().balance, row.deposit_required)
