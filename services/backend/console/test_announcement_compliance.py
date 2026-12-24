import copy
from unittest.mock import patch

from django.db import DatabaseError
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from announcements.models import Announcement
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.compliance import (
    ANNOUNCEMENT_CONTENT, ANNOUNCEMENT_TITLE, BUILTIN_RULES_SHA256, BUILTIN_RULES_V1, rules_sha256,
)
from console.models import ContentComplianceReceipt
from orders.tests.factories import make_console_user
from stores.models import ComplianceRuleState, ComplianceRuleVersion


def publish_rules(version=2):
    rules = copy.deepcopy(list(BUILTIN_RULES_V1))
    row = ComplianceRuleVersion.objects.create(
        version=version, status=ComplianceRuleVersion.Status.PUBLISHED,
        rules=rules, rules_sha256=rules_sha256(rules),
    )
    ComplianceRuleState.objects.update_or_create(pk=1, defaults={'current_version': row})
    return row


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class AdminAnnouncementComplianceTests(APITestCase):
    def setUp(self):
        self.rules = publish_rules()
        user = make_console_user(['announcement:view', 'announcement:edit', 'announcement:delete'])
        self.account = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = self.account
        user.admin_membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(self.account)
        self.client = APIClient(HTTP_AUTHORIZATION='Bearer ' + token)

    def test_api_post_rejects_violations_without_write_or_receipt(self):
        for payload in (
            {'title': '最终解释权归本店', 'content': '<p>正常内容</p>'},
            {'title': '正常公告', 'content': '<p>本店可单方面变更服务内容</p>'},
        ):
            with self.subTest(payload=payload):
                response = self.client.post('/api/admin/announcements/', payload, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data['code'], 400)
        self.assertFalse(Announcement.objects.exists())
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_api_post_clean_records_receipts_with_published_rule_version(self):
        response = self.client.post('/api/admin/announcements/', {
            'title': '合规公告标题', 'content': '<p>正常公告正文</p>',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        announcement = Announcement.objects.get(title='合规公告标题')
        receipts = ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=announcement.pk,
        )
        self.assertEqual(set(receipts.values_list('field_name', flat=True)),
                         {ANNOUNCEMENT_TITLE, ANNOUNCEMENT_CONTENT})
        for receipt in receipts:
            self.assertEqual(receipt.rule_version, self.rules.version)
            self.assertEqual(receipt.rule_set_sha256, BUILTIN_RULES_SHA256)
            self.assertEqual(receipt.actor_account_id, self.account.pk)
            self.assertEqual(receipt.actor_label, f'ACCOUNT:{self.account.pk}')

    def test_api_patch_unrelated_field_skips_historical_content_and_receipts(self):
        legacy = Announcement.objects.create(
            title='最终解释权归本店', content='<p>本店可单方面变更服务内容</p>',
            is_pinned=False, is_active=True, sort_order=0,
        )
        for payload in ({'is_pinned': True}, {'title': '最终解释权归本店'}):
            with self.subTest(payload=payload):
                response = self.client.patch(
                    f'/api/admin/announcements/{legacy.pk}/', payload, format='json',
                )
                self.assertEqual(response.status_code, 200, response.content)
        legacy.refresh_from_db()
        self.assertTrue(legacy.is_pinned)
        self.assertEqual(legacy.title, '最终解释权归本店')
        self.assertFalse(ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=legacy.pk,
        ).exists())
        clean = Announcement.objects.create(title='合规旧公告', content='<p>正常内容</p>')
        response = self.client.patch(
            f'/api/admin/announcements/{clean.pk}/', {'sort_order': 5}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        clean.refresh_from_db()
        self.assertEqual(clean.sort_order, 5)
        self.assertFalse(ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=clean.pk,
        ).exists())

    def test_api_patch_changed_violating_field_is_rejected_and_clean_change_receipts(self):
        announcement = Announcement.objects.create(title='合规标题', content='<p>正常内容</p>')
        for payload in ({'title': '本店保留最终解释权'}, {'content': '<p>以本店解释为准</p>'}):
            with self.subTest(payload=payload):
                rejected = self.client.patch(
                    f'/api/admin/announcements/{announcement.pk}/', payload, format='json',
                )
                self.assertEqual(rejected.status_code, 400, rejected.content)
                self.assertEqual(rejected.data['code'], 400)
        announcement.refresh_from_db()
        self.assertEqual(announcement.title, '合规标题')
        self.assertEqual(announcement.content, '<p>正常内容</p>')
        self.assertFalse(ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=announcement.pk,
        ).exists())
        changed = self.client.patch(
            f'/api/admin/announcements/{announcement.pk}/', {'title': '新的合规标题'}, format='json',
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        announcement.refresh_from_db()
        self.assertEqual(announcement.title, '新的合规标题')
        receipts = ContentComplianceReceipt.objects.filter(
            content_type='announcement', object_id=announcement.pk,
        )
        self.assertEqual(list(receipts.values_list('field_name', flat=True)), [ANNOUNCEMENT_TITLE])
        self.assertEqual(receipts.get().rule_version, self.rules.version)
        self.assertEqual(receipts.get().rule_set_sha256, BUILTIN_RULES_SHA256)

    def test_api_receipt_failure_rolls_back_saved_announcement(self):
        announcement = Announcement.objects.create(title='回滚标题', content='<p>原内容</p>')
        with patch('common.compliance.record_content_receipt', side_effect=DatabaseError('receipt offline')):
            with self.assertRaises(DatabaseError):
                self.client.patch(
                    f'/api/admin/announcements/{announcement.pk}/', {'title': '新标题'}, format='json',
                )
        announcement.refresh_from_db()
        self.assertEqual(announcement.title, '回滚标题')
        self.assertFalse(ContentComplianceReceipt.objects.exists())
