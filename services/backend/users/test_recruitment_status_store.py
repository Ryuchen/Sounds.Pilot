"""Public progress is limited to the applicant and the requested store."""
from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.models import ProviderRegistration
from users.recruitment_models import RecruitmentPosition, RecruitmentResult
from common.test_pk_alignment import align_store_pks_method

SYNTHETIC_IDENTITY_HASH = '0123456789abcdef' * 4


@override_settings(STORE_DATABASE_ALIASES=('store_b',),
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class RecruitmentStatusStoreTests(TestCase):
    databases = {'default', 'store_b'}
    url = '/api/provider-registration/status/'
    username = 'same_recruit_test'

    def seed(self, store, password, *, accepted):
        with store_context(store):
            examiner = get_or_create_account_for_legacy_user(make_console_user(['recruitment:assess']))
            position = RecruitmentPosition.objects.create(code='pilot-coach')
            rule = position.rules.create(version=1, title='本店教练', accepting=True, validity_days=30,
                training_standard='训练', assessment_standard='考核', operator=examiner)
            row = ProviderRegistration.objects.create(
                username=self.username, password_hash=make_password(password), phone='13900001001',
                real_name='未公开测试姓名', id_number_ciphertext='private-synthetic-cipher',
                id_number_hash=SYNTHETIC_IDENTITY_HASH, id_number_last4='1234',
                id_front='private/test-front.png', id_back='private/test-back.png',
                display_name=store.name + '测试报名', recruitment_rule=rule, revision=2,
                status=ProviderRegistration.Status.APPROVED if accepted else ProviderRegistration.Status.PENDING,
            )
            earned = timezone.now()
            facts = {'application': row, 'position_rule': rule, 'identity_hash': row.id_number_hash,
                     'application_revision': row.revision if accepted else row.revision - 1,
                     'occurred_at': earned, 'recorded_by': examiner, 'passed': True}
            training = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.TRAINING,
                source_reference='private-training-source')
            RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.ASSESSMENT,
                training_result=training, valid_until=earned + timedelta(days=30),
                source_reference='private-assessment-source')
            return row.pk, earned + timedelta(days=30)

    @align_store_pks_method
    def test_owner_reads_only_current_store_and_current_application_revision(self):
        shenglang, xingan = resolve_store(), xinan_store()
        first_pk, expiry = self.seed(shenglang, 'test-shenglang-only', accepted=True)
        second_pk, _ = self.seed(xingan, 'test-xingan-only', accepted=False)
        self.assertEqual(first_pk, second_pk)
        shenglang_client = APIClient(HTTP_HOST='sl.esports.club')
        xingan_client = APIClient(HTTP_HOST='xa.esports.club')

        def status(client, password, username=self.username):
            return client.post(self.url, {'username': username, 'password': password}, format='json')

        cross = status(xingan_client, 'test-shenglang-only')
        missing = status(xingan_client, 'test-shenglang-only', 'absent_applicant')
        self.assertEqual(cross.status_code, 400, cross.data)
        self.assertEqual(cross.json(), missing.json())
        self.assertNotIn('data', cross.data)

        first = status(shenglang_client, 'test-shenglang-only')
        second = status(xingan_client, 'test-xingan-only')
        for response, store in ((first, shenglang), (second, xingan)):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            self.assertEqual(response.data['data']['display_name'], store.name + '测试报名')
            self.assertEqual(response.data['data']['recruitment'], {'position_code': 'pilot-coach', 'version': 1})
            for private in ('13900001001', '未公开测试姓名', 'private-synthetic', 'private/test-',
                            'private-training-source', 'private-assessment-source', 'password_hash',
                            SYNTHETIC_IDENTITY_HASH):
                self.assertNotIn(private, response.content.decode())
        self.assertEqual(first.data['data']['status'], ProviderRegistration.Status.APPROVED)
        self.assertEqual(first.data['data']['recruitment_progress'], {
            'training': {'passed': True}, 'assessment': {'passed': True, 'valid_until': expiry.isoformat()}})
        self.assertEqual(second.data['data']['status'], ProviderRegistration.Status.PENDING)
        self.assertEqual(second.data['data']['recruitment_progress'], {'training': None, 'assessment': None})

    def test_malformed_identity_hash_returns_no_results(self):
        draft = ProviderRegistration(id_number_hash='private-synthetic-hash')
        results = RecruitmentResult.for_current_application(draft)
        self.assertFalse(results.exists())
