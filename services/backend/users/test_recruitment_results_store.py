from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.models import ProviderRegistration, RecruitmentPosition, RecruitmentResult
from wallet.models import IdempotencyKey
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['admin.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
@align_store_pks_case
class RecruitmentResultStoreTests(TestCase):
    databases = {'default', 'store_b'}

    def seed(self, store, validity_days):
        with store_context(store):
            staff = make_console_user(['registration:view', 'recruitment:view', 'recruitment:assess'])
            actor = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = actor
            staff.admin_membership.save(update_fields=['account'])
            position = RecruitmentPosition.objects.create(code='same-recruitment-role')
            rule = position.rules.create(
                version=1, title='同编号岗位测试', training_standard='训练要求', assessment_standard='考核要求',
                accepting=True, validity_days=validity_days, operator=actor,
            )
            application = ProviderRegistration.objects.create(
                username='same-candidate', phone='13900001001', id_number_hash='b' * 64, recruitment_rule=rule,
            )
            token, _ = issue_account_tokens(actor)
        return application, APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def test_staff_cannot_use_another_stores_training_even_when_application_numbers_match(self):
        first, second = resolve_store(), xinan_store()
        application, first_client = self.seed(first, 30)
        other, second_client = self.seed(second, 60)
        self.assertEqual((application.pk, application.recruitment_rule_id), (other.pk, other.recruitment_rule_id))
        url = f'/api/admin/recruitment/applications/{application.pk}/results/'
        at = timezone.now()
        training = {'stage': 'TRAINING', 'passed': True, 'revision': 1, 'source_reference': 'training-same',
                    'occurred_at': at.isoformat(), 'client_request_id': 'same-training-key'}
        assessment = {**training, 'stage': 'ASSESSMENT', 'source_reference': 'exam-same',
                      'client_request_id': 'same-assessment-key'}

        def post(client, payload, expected):
            response = client.post(url, payload, format='json')
            self.assertEqual(response.status_code, expected, response.data)
            return response

        first_training = post(first_client, training, 201)
        first_exam = post(first_client, assessment, 201)
        denied = post(second_client, assessment, 409)
        self.assertNotIn('data', denied.data)
        with store_context(second):
            self.assertFalse(RecruitmentResult.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=assessment['client_request_id']).exists())
            self.assertFalse(AdminAuditLog.objects.filter(resource='recruitment-result').exists())

        second_training = post(second_client, training, 201)
        second_exam = post(second_client, assessment, 201)
        for store, client, recorded_training, recorded_exam, days in (
            (first, first_client, first_training, first_exam, 30),
            (second, second_client, second_training, second_exam, 60),
        ):
            exam = recorded_exam.data['data']
            self.assertEqual(exam['training_result_id'], recorded_training.data['data']['id'])
            self.assertEqual(exam['valid_until'], (at + timedelta(days=days)).isoformat())
            self.assertEqual(post(client, assessment, 201).data, recorded_exam.data)
            with store_context(store):
                self.assertEqual(RecruitmentResult.objects.count(), 2)
                self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-result').count(), 2)
