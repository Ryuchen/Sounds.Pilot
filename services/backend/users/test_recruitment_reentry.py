from datetime import timedelta
from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from club_accounts.models import ClubAccount
from console.models import AdminMembership
from console.recruitment_admission import PERMISSIONS as ADMISSION_PERMISSIONS
from engagement.models import RetirementAudit
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.models import ProviderRegistration, RecruitmentAdmission, RecruitmentPosition, RecruitmentResult
from users.recruitment_reentry import review_prior_recruitment
from common.test_pk_alignment import align_store_pks_case


REVIEW_FACTS = {'identity_hash': 'b' * 64, 'position_code': 'reentry-coach', 'application_revision': 1}


@align_store_pks_case
class RecruitmentReentryTests(TestCase):
    databases = {'default', 'store_b'}

    def seed(self, store):
        with store_context(store):
            examiner = ClubAccount.objects.create_account(username='reentry-examiner', account_type='STAFF')
            staff = make_console_user(ADMISSION_PERMISSIONS)
            AdminMembership.objects.filter(user=staff).update(account=examiner)
            account = ClubAccount.objects.create_account(username='reentry-provider', account_type='PROVIDER')
            position = RecruitmentPosition.objects.create(code='reentry-coach')
            rule = position.rules.create(version=1, title='教练', accepting=True, validity_days=30,
                training_standard='训练要求', assessment_standard='考核要求', operator=examiner)
            application = ProviderRegistration.objects.create(
                username='reentry-applicant', phone='13900001001', account=account, id_number_hash='b' * 64,
                status=ProviderRegistration.Status.APPROVED, recruitment_rule=rule,
            )
            earned = timezone.now()
            facts = {'application': application, 'position_rule': rule, 'identity_hash': application.id_number_hash,
                     'application_revision': 1, 'occurred_at': earned, 'recorded_by': examiner, 'passed': True}
            training = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.TRAINING,
                source_reference='synthetic-training')
            assessment = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.ASSESSMENT,
                source_reference='synthetic-assessment', training_result=training, valid_until=earned + timedelta(days=30))
            admitted_at = timezone.now()
            application.reviewer = examiner
            application.reviewed_at = admitted_at
            application.save(update_fields=['reviewer', 'reviewed_at'])
            RecruitmentAdmission.objects.create(
                application=application, account=account, business_cycle=account.business_cycle,
                assessment_result=assessment, admitted_by=examiner, admitted_at=admitted_at,
            )
            self.persist_retirement(account, examiner)
            return account, examiner, rule, assessment

    @staticmethod
    def persist_retirement(account, examiner):
        RetirementAudit.objects.create(account=account, business_cycle=account.business_cycle,
            operator=examiner, reason='合成退役凭证')
        ClubAccount.objects.filter(pk=account.pk).update(
            license_membership_active=False, business_cycle=account.business_cycle + 1,
        )
        account.refresh_from_db()

    def test_denies_unverified_revocation_and_other_store_without_writes_or_disclosure(self):
        first, second = resolve_store(), xinan_store()
        account, examiner, rule, assessment = self.seed(first)
        other, other_examiner, _, _ = self.seed(second)
        self.assertEqual(account.pk, other.pk)
        self.assertEqual(examiner.pk, other_examiner.pk)
        args = {**REVIEW_FACTS, 'operator': examiner}
        with store_context(second), self.assertNumQueries(0, using=second.database_alias):
            self.assertEqual(review_prior_recruitment(account, operator=other_examiner, **REVIEW_FACTS),
                             'store_mismatch')
            self.assertEqual(review_prior_recruitment(other, **args), 'store_mismatch')
        with store_context(first):
            no_admission = ClubAccount.objects.create_account(username='no-admission', account_type='PROVIDER')
            self.assertEqual(review_prior_recruitment(no_admission, **args), 'account_cycle_unavailable')
            ClubAccount.objects.filter(pk=no_admission.pk).update(license_membership_active=False, business_cycle=2)
            no_admission.refresh_from_db()
            self.assertEqual(review_prior_recruitment(no_admission, **args), 'retirement_missing')
            RetirementAudit.objects.create(account=no_admission, business_cycle=1,
                operator=examiner, reason='无录取凭证的退役')
            self.assertEqual(review_prior_recruitment(no_admission, **args), 'evidence_missing')
        with store_context(first), CaptureQueriesContext(connections[first.database_alias]) as captured:
            self.assertEqual(review_prior_recruitment(account, **args), 'revocation_unverified')
            with patch('users.recruitment_reentry.timezone.now', return_value=assessment.valid_until):
                self.assertEqual(review_prior_recruitment(account, **args), 'evidence_expired')
            self.assertEqual(review_prior_recruitment(account, **{**args, 'identity_hash': 'c' * 64}),
                             'identity_or_revision_mismatch')
            self.assertEqual(review_prior_recruitment(account, **{**args, 'identity_hash': '未核实'}),
                             'identity_or_revision_mismatch')
            self.assertEqual(review_prior_recruitment(account, **{**args, 'application_revision': 2}),
                             'identity_or_revision_mismatch')
            self.assertEqual(review_prior_recruitment(account, **{**args, 'position_code': 'other-role'}),
                             'position_mismatch')
        self.assertTrue(captured.captured_queries)
        self.assertTrue(all(query['sql'].lstrip().upper().startswith('SELECT') for query in captured))
        with store_context(first):
            rule.position.rules.create(
                version=2, title=rule.title, accepting=True, validity_days=30, operator=rule.operator,
                training_standard=rule.training_standard, assessment_standard='现在另有考核要求',
            )
            self.assertEqual(review_prior_recruitment(account, **args), 'standards_changed')

    def test_staff_permission_and_cycles_are_read_fresh(self):
        store = resolve_store()
        account, examiner, _, _ = self.seed(store)
        args = {**REVIEW_FACTS, 'operator': examiner}
        with store_context(store):
            self.assertEqual(review_prior_recruitment(account, **args), 'revocation_unverified')
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)
            self.assertEqual(review_prior_recruitment(account, **args), 'account_cycle_unavailable')
            account.refresh_from_db()
            self.assertEqual(review_prior_recruitment(account, **args), 'retirement_missing')

            ClubAccount.objects.filter(pk=examiner.pk).update(business_cycle=examiner.business_cycle + 1)
            self.assertEqual(review_prior_recruitment(account, **args), 'permission_denied')
            examiner.refresh_from_db()
            role = examiner.admin_membership.roles.get()
            role.permissions.remove('recruitment:admit')
            role.save(update_fields=['permissions'])
            with CaptureQueriesContext(connections[store.database_alias]) as captured:
                self.assertEqual(review_prior_recruitment(account, **args), 'permission_denied')
            for model in (RetirementAudit, RecruitmentAdmission, RecruitmentResult, ProviderRegistration):
                self.assertFalse(any(model._meta.db_table in query['sql'] for query in captured))

    def test_partial_or_late_original_evidence_is_rejected(self):
        store = resolve_store()
        account, examiner, _, assessment = self.seed(store)
        args = {**REVIEW_FACTS, 'operator': examiner}
        with store_context(store):
            self.assertEqual(review_prior_recruitment(account, **args), 'revocation_unverified')
            applications = ProviderRegistration.objects.filter(pk=assessment.application_id)
            applications.update(reviewer=None)
            self.assertEqual(review_prior_recruitment(account, **args), 'evidence_mismatch')
            applications.update(reviewer=examiner)

            training = RecruitmentResult.objects.filter(pk=assessment.training_result_id)
            source_reference = assessment.training_result.source_reference
            training.update(source_reference='')
            self.assertEqual(review_prior_recruitment(account, **args), 'evidence_mismatch')
            training.update(source_reference=source_reference)

            late_recorded_at = assessment.application.reviewed_at + timedelta(seconds=1)
            RecruitmentResult.objects.filter(pk=assessment.pk).update(recorded_at=late_recorded_at)
            self.assertEqual(review_prior_recruitment(account, **args), 'evidence_mismatch')
