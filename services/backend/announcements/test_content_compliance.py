import copy

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import Client, TestCase, override_settings

from announcements.models import Announcement
from common.compliance import (
    ANNOUNCEMENT_CONTENT, ANNOUNCEMENT_TITLE, BUILTIN_RULES_SHA256, BUILTIN_RULES_V1, rules_sha256,
)
from console.models import ContentComplianceReceipt
from orders.tests.factories import make_superuser
from stores.models import ComplianceRuleState, ComplianceRuleVersion


def publish_rules(version=2):
    rules = copy.deepcopy(list(BUILTIN_RULES_V1))
    row = ComplianceRuleVersion.objects.create(
        version=version, status=ComplianceRuleVersion.Status.PUBLISHED,
        rules=rules, rules_sha256=rules_sha256(rules),
    )
    ComplianceRuleState.objects.update_or_create(pk=1, defaults={'current_version': row})
    return row


@override_settings(ALLOWED_HOSTS=['*'], STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class AnnouncementComplianceTests(TestCase):
    def setUp(self):
        self.rules = publish_rules()
        self.admin = make_superuser(password='admin-pass-2026')
        self.client = Client(HTTP_HOST='sl.esports.club')
        self.client.force_login(self.admin)
        self.add_url = '/admin/announcements/announcement/add/'
        self.list_url = '/admin/announcements/announcement/'

    def payload(self, **changes):
        return {
            'title': '合规公告标题', 'content': '<p>正常公告内容</p>',
            'is_pinned': '', 'is_active': 'on', 'sort_order': '0', **changes,
        }

    def test_full_clean_rejects_violating_title_and_content(self):
        with self.assertRaises(DjangoValidationError) as blocked:
            Announcement(title='最终解释权归本店', content='<p>正常内容</p>').full_clean()
        self.assertIn('title', blocked.exception.message_dict)
        with self.assertRaises(DjangoValidationError) as blocked:
            Announcement(title='正常标题', content='<p>本店可单方面变更服务内容</p>').full_clean()
        self.assertIn('content', blocked.exception.message_dict)
        Announcement(title='正常标题', content='<p>正常内容</p>').full_clean()

    def test_admin_add_rejects_field_violation_and_clean_save_records_receipts(self):
        rejected = self.client.post(self.add_url, self.payload(title='最终解释权归本店公告'))
        self.assertEqual(rejected.status_code, 200)
        self.assertFalse(Announcement.objects.exists())
        self.assertFalse(ContentComplianceReceipt.objects.exists())
        self.assertIn('title', rejected.context['adminform'].form.errors)
        rejected_content = self.client.post(self.add_url, self.payload(content='<p>本店保留一切解释权</p>'))
        self.assertEqual(rejected_content.status_code, 200)
        self.assertFalse(Announcement.objects.exists())
        self.assertIn('content', rejected_content.context['adminform'].form.errors)
        created = self.client.post(self.add_url, self.payload())
        self.assertEqual(created.status_code, 302, created.content)
        announcement = Announcement.objects.get(title='合规公告标题')
        receipts = ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=announcement.pk,
        )
        self.assertEqual(set(receipts.values_list('field_name', flat=True)),
                         {ANNOUNCEMENT_TITLE, ANNOUNCEMENT_CONTENT})
        for receipt in receipts:
            self.assertEqual(receipt.rule_version, self.rules.version)
            self.assertEqual(receipt.rule_set_sha256, BUILTIN_RULES_SHA256)
            self.assertEqual(receipt.actor_label, f'USER:{self.admin.pk}')

    def test_list_editable_bulk_save_rejects_legacy_violation_and_receipts_clean_rows(self):
        violating = Announcement.objects.create(
            title='最终解释权归本店', content='<p>历史违规内容</p>', is_pinned=False,
            is_active=True, sort_order=0,
        )
        rejected = self.client.post(self.list_url, {
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
            'form-MIN_NUM_FORMS': '0', 'form-MAX_NUM_FORMS': '1000',
            'form-0-id': str(violating.pk), 'form-0-is_pinned': '',
            'form-0-is_active': 'on', 'form-0-sort_order': '5', '_save': '保存',
        })
        self.assertEqual(rejected.status_code, 200)
        violating.refresh_from_db()
        self.assertEqual(violating.sort_order, 0)
        formset = rejected.context['cl'].formset
        self.assertIsNotNone(formset)
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.forms[0].non_field_errors())
        self.assertIn('价目表和服务规则不得保留单方解释权或单方变更权',
                      ' '.join(str(error) for error in formset.forms[0].non_field_errors()))
        self.assertFalse(ContentComplianceReceipt.objects.exists())
        violating.delete()

        clean = Announcement.objects.create(
            title='批量合规公告', content='<p>正常公告内容</p>', is_pinned=False,
            is_active=True, sort_order=0,
        )
        saved = self.client.post(self.list_url, {
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
            'form-MIN_NUM_FORMS': '0', 'form-MAX_NUM_FORMS': '1000',
            'form-0-id': str(clean.pk), 'form-0-is_pinned': 'on',
            'form-0-is_active': 'on', 'form-0-sort_order': '7', '_save': '保存',
        })
        self.assertEqual(saved.status_code, 302, saved.content)
        clean.refresh_from_db()
        self.assertEqual((clean.is_pinned, clean.sort_order), (True, 7))
        receipts = ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=clean.pk,
        )
        self.assertEqual(set(receipts.values_list('field_name', flat=True)),
                         {ANNOUNCEMENT_TITLE, ANNOUNCEMENT_CONTENT})
        self.assertEqual({receipt.rule_version for receipt in receipts}, {self.rules.version})
