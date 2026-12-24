import copy
from unittest.mock import patch

from django.db import DatabaseError
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.compliance import (
    BUILTIN_RULES_SHA256, BUILTIN_RULES_V1, USER_NICKNAME, rules_sha256,
)
from console.models import ContentComplianceReceipt
from orders.tests.factories import make_console_user, make_user
from stores.models import ComplianceRuleState, ComplianceRuleVersion


def publish_rules(version=2):
    rules = copy.deepcopy(list(BUILTIN_RULES_V1))
    row = ComplianceRuleVersion.objects.create(
        version=version, status=ComplianceRuleVersion.Status.PUBLISHED,
        rules=rules, rules_sha256=rules_sha256(rules),
    )
    ComplianceRuleState.objects.update_or_create(pk=1, defaults={'current_version': row})
    return row


def client_for(permissions):
    user = make_console_user(permissions)
    account = get_or_create_account_for_legacy_user(user)
    user.admin_membership.account = account
    user.admin_membership.save(update_fields=['account'])
    token, _ = issue_account_tokens(account)
    return APIClient(HTTP_AUTHORIZATION='Bearer ' + token), account


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class AdminBossNicknameComplianceTests(APITestCase):
    def setUp(self):
        self.rules = publish_rules()
        self.operator, self.operator_account = client_for(['user:view', 'user:edit'])
        self.client = self.operator
        self.boss_user = make_user(role='CUSTOMER', nickname='原始昵称')
        self.boss_account = get_or_create_account_for_legacy_user(self.boss_user)
        self.boss_account.nickname = '原始昵称'
        self.boss_account.save(update_fields=['nickname'])
        self.url = f'/api/admin/users/{self.boss_account.pk}/'

    def test_violating_nickname_is_rejected_without_change_or_receipt(self):
        for value in ('官方客服', '全网最佳'):
            with self.subTest(value=value):
                response = self.client.patch(self.url, {'nickname': value}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data['code'], 400)
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '原始昵称')
        self.boss_user.refresh_from_db()
        self.assertEqual(self.boss_user.nickname, '原始昵称')
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_clean_nickname_change_saves_and_records_receipt(self):
        response = self.client.patch(self.url, {'nickname': '合规新昵称'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '合规新昵称')
        self.boss_user.refresh_from_db()
        self.assertEqual(self.boss_user.nickname, '合规新昵称')
        receipt = ContentComplianceReceipt.objects.get(
            content_type='club_account', object_id=self.boss_account.pk, field_name=USER_NICKNAME,
        )
        self.assertEqual(receipt.rule_version, self.rules.version)
        self.assertEqual(receipt.rule_set_sha256, BUILTIN_RULES_SHA256)
        self.assertEqual(receipt.actor_account_id, self.operator_account.pk)
        self.assertEqual(receipt.actor_label, f'ACCOUNT:{self.operator_account.pk}')

    def test_unchanged_or_unrelated_edit_skips_validation_and_receipt(self):
        self.boss_account.nickname = '历史官方昵称'
        self.boss_account.save(update_fields=['nickname'])
        for payload in ({'nickname': '历史官方昵称'}, {'phone': '13900001234'}, {'boss_no': 'B-ADMIN-1'}):
            with self.subTest(payload=payload):
                response = self.client.patch(self.url, payload, format='json')
                self.assertEqual(response.status_code, 200, response.content)
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '历史官方昵称')
        self.assertEqual(self.boss_account.phone, '13900001234')
        self.assertEqual(self.boss_account.account_no, 'B-ADMIN-1')
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_role_without_edit_permission_is_still_rejected(self):
        viewer, viewer_account = client_for(['user:view'])
        response = viewer.patch(self.url, {'nickname': '合规新昵称'}, format='json')
        self.assertEqual(response.status_code, 403, response.content)
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '原始昵称')
        self.assertFalse(ContentComplianceReceipt.objects.exists())
        self.assertNotEqual(viewer_account.pk, self.operator_account.pk)

    def test_receipt_failure_rolls_back_nickname_change(self):
        with patch('common.compliance.record_content_receipt', side_effect=DatabaseError('receipt offline')):
            with self.assertRaises(DatabaseError):
                self.client.patch(self.url, {'nickname': '回滚新昵称'}, format='json')
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '原始昵称')
        self.boss_user.refresh_from_db()
        self.assertEqual(self.boss_user.nickname, '原始昵称')
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_rules_unavailable_returns_503_without_change(self):
        ComplianceRuleState.objects.filter(pk=1).update(current_version=None)
        response = self.client.patch(self.url, {'nickname': '合规新昵称'}, format='json')
        self.assertEqual(response.status_code, 503, response.content)
        self.boss_account.refresh_from_db()
        self.assertEqual(self.boss_account.nickname, '原始昵称')
        self.assertFalse(ContentComplianceReceipt.objects.exists())
