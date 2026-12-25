from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.compliance import ComplianceCheck
from console.models import ContentComplianceReceipt
from stores.context import resolve_store, store_context
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from stores.models import PlatformAccount, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store


@override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*'],
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class PlatformBusinessContentComplianceReceiptsTest(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.first = resolve_store()
        self.second = xinan_store()
        self.check_a = ComplianceCheck(1, 'a' * 64, '1' * 64, ('EXTREME_WORD_COMMON',), ())
        self.check_b1 = ComplianceCheck(1, 'a' * 64, '2' * 64, ('INTERPRETATION_001',), ())
        self.check_b2 = ComplianceCheck(1, 'a' * 64, '3' * 64, (), ())

        self.raw_a = '绝密原话内容甲不可外泄'
        self.raw_b1 = '绝密原话内容乙一不可外泄'
        self.raw_b2 = '绝密原话内容乙二不可外泄'
        with store_context(self.first):
            self.row_a = ContentComplianceReceipt.objects.create(
                content_type='chat_message', object_id=101, field_name='CHAT_MESSAGE_TEXT',
                content_sha256=self.check_a.content_sha256, rule_version=1, rule_set_sha256=self.check_a.digest,
                matched_rule_codes=list(self.check_a.matched_rule_codes),
            )
            ContentComplianceReceipt.objects.create(
                content_type='announcement', object_id=102, field_name='ANNOUNCEMENT_CONTENT',
                content_sha256='9' * 64, rule_version=1, rule_set_sha256='8' * 64,
            )
        with store_context(self.second):
            self.row_b1 = ContentComplianceReceipt.objects.create(
                content_type='chat_message', object_id=101, field_name='CHAT_MESSAGE_TEXT',
                content_sha256=self.check_b1.content_sha256, rule_version=1, rule_set_sha256=self.check_b1.digest,
                matched_rule_codes=list(self.check_b1.matched_rule_codes),
            )
            self.row_b2 = ContentComplianceReceipt.objects.create(
                content_type='club_account', object_id=202, field_name='USER_NICKNAME',
                content_sha256=self.check_b2.content_sha256, rule_version=1, rule_set_sha256=self.check_b2.digest,
            )

        self.global_admin = self.platform_client('global-compliance', '13800001001', role='SUPER_ADMIN', scope='*')
        self.scoped_admin = self.platform_client('scoped-compliance', '13800001002', role='SUPER_ADMIN', scope=self.second.slug)
        self.finance = self.platform_client('finance-compliance', '13800001003', role='FINANCE', scope='*')

    def platform_client(self, username, phone, *, role, scope):
        account = PlatformAccount(username=username, phone=phone, is_phone_verified=True)
        account.set_password('platform-password')
        account.save()
        PlatformRoleGrant.objects.create(account=account, role=role, scope_slug=scope)
        return APIClient(HTTP_HOST='admin.esports.club',
                         HTTP_AUTHORIZATION=f"Bearer {issue_tokens(account, 'SMS', account.phone)[0]}")

    def url(self, store):
        return f'/api/admin/platform/store-management/{store.pk}/business-content-compliance-receipts'

    def test_global_platform_reads_only_target_store_business_receipts_without_raw_text(self):
        response = self.global_admin.get(self.url(self.second))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.data['data']
        self.assertEqual((data['storeId'], data['storeSlug']), (self.second.pk, 'xinan'))
        self.assertEqual(data['count'], 2)
        shas = {row['contentSha256'] for row in data['results']}
        self.assertEqual(shas, {self.check_b1.content_sha256, self.check_b2.content_sha256})
        self.assertNotIn(self.check_a.content_sha256, shas)
        for secret in (self.raw_a, self.raw_b1, self.raw_b2):
            self.assertNotIn(secret, response.content.decode('utf-8'))

        first_a = self.global_admin.get(self.url(self.first))
        self.assertEqual(first_a.status_code, 200)
        self.assertEqual({row['contentSha256'] for row in first_a.data['data']['results']},
                         {self.check_a.content_sha256, '9' * 64})

        filtered = self.global_admin.get(self.url(self.second), {
            'content_type': 'chat_message', 'field_name': 'CHAT_MESSAGE_TEXT', 'object_id': self.row_b1.object_id,
        })
        self.assertEqual(filtered.status_code, 200, filtered.data)
        self.assertEqual([row['id'] for row in filtered.data['data']['results']], [self.row_b1.pk])
        self.assertIsNone(filtered.data['data']['next'])
        self.assertIn('page_size=', self.global_admin.get(self.url(self.second), {'page_size': 1}).data['data']['next'])

    def test_pagination_and_strict_query_validation(self):
        response = self.global_admin.get(self.url(self.second), {'page_size': 1, 'page': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((len(response.data['data']['results']), response.data['data']['count']), (1, 2))
        self.assertIsNotNone(response.data['data']['next'])
        self.assertIsNone(response.data['data']['previous'])

        for params in ({'field_name': 'NOT_A_FIELD'}, {'page': '0'}, {'page': 'abc'}, {'page_size': '101'},
                       {'page': ['1', '2']}, {'unknown': '1'}, {'object_id': '0'}, {'object_id': str(2**63)},
                       {'page_size': ['1', '2']}, {'content_type': 'x' * 33}):
            with self.subTest(params=params):
                bad = self.global_admin.get(self.url(self.second), params)
                self.assertEqual(bad.status_code, 400, bad.data)
                self.assertEqual(bad.data.get('errorCode'), 'VALIDATION_ERROR')

    def test_scope_permission_and_platform_identity_are_enforced(self):
        self.assertEqual(self.scoped_admin.get(self.url(self.second)).status_code, 200)
        denied_scope = self.scoped_admin.get(self.url(self.first))
        self.assertEqual(denied_scope.status_code, 403, denied_scope.data)
        self.assertEqual(denied_scope.data.get('errorCode'), 'PLATFORM_FORBIDDEN')

        self.assertEqual(self.finance.get(self.url(self.second)).status_code, 403)

        wrong_host = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=self.global_admin.defaults['HTTP_AUTHORIZATION'])
        self.assertEqual(wrong_host.get(self.url(self.second)).status_code, 403)

        anonymous = APIClient(HTTP_HOST='admin.esports.club')
        self.assertIn(anonymous.get(self.url(self.second)).status_code, (401, 403))

        missing = self.global_admin.get('/api/admin/platform/store-management/999999/business-content-compliance-receipts')
        self.assertEqual(missing.status_code, 404)

    def test_store_db_unready_or_unreadable_fails_closed_not_zero(self):
        with patch('stores.platform_compliance.Paginator') as paginator_cls:
            paginator_cls.return_value.page.side_effect = DatabaseError('store db offline')
            response = self.global_admin.get(self.url(self.second))
            self.assertEqual(response.status_code, 503, response.data)
            self.assertEqual(response.data.get('errorCode'), 'COMPLIANCE_RECEIPTS_UNAVAILABLE')

        with patch('stores.platform_compliance.store_connection_ready', return_value=False):
            response = self.global_admin.get(self.url(self.second))
            self.assertEqual(response.status_code, 409, response.data)

    def test_staff_token_store_hints_revocation_and_label_scrubbing(self):
        with store_context(self.first):
            staff_account = ClubAccount.objects.create_account(
                username='receipt-staff-denied', password='test-only', account_type='STAFF')
        staff_token = issue_account_tokens(staff_account)[0]
        staff_client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        staff_resp = staff_client.get(self.url(self.second))
        self.assertEqual(staff_resp.status_code, 401, staff_resp.data)
        self.assertIn('no-store', staff_resp['Cache-Control'])

        hint_header = APIClient(HTTP_HOST='admin.esports.club',
                                HTTP_AUTHORIZATION=self.global_admin.defaults['HTTP_AUTHORIZATION'],
                                HTTP_X_STORE_SLUG=self.second.slug)
        self.assertEqual(hint_header.get(self.url(self.second)).status_code, 400)
        self.assertEqual(self.global_admin.get(self.url(self.second) + f'?store={self.second.slug}').status_code, 400)

        with store_context(self.second):
            member_account = ClubAccount.objects.create_account(
                username='receipt-label-owner', password='test-only', account_type='BOSS')
            dirty = ContentComplianceReceipt.objects.create(
                content_type='club_account', object_id=303, field_name='USER_NICKNAME',
                content_sha256='7' * 64, rule_version=1, rule_set_sha256='8' * 64,
                actor_account_id=member_account.pk, actor_type='STORE_STAFF', actor_id='55',
                actor_label='不应外泄的昵称原文',
            )
        dirty_resp = self.global_admin.get(self.url(self.second), {'field_name': 'USER_NICKNAME', 'object_id': 303})
        self.assertEqual(dirty_resp.status_code, 200, dirty_resp.data)
        row = dirty_resp.data['data']['results'][0]
        self.assertEqual(row['actorLabel'], 'ACCOUNT:55')
        self.assertEqual(row['actorAccountId'], str(member_account.pk))
        self.assertNotIn('不应外泄的昵称原文', dirty_resp.content.decode('utf-8'))

        grant = PlatformRoleGrant.objects.filter(account__username='scoped-compliance').get()
        grant.is_active = False
        grant.save(update_fields=['is_active'])
        revoked = self.scoped_admin.get(self.url(self.second))
        self.assertIn(revoked.status_code, (401, 403), revoked.data)

    def test_control_db_and_router_errors_return_503_not_500(self):
        with patch('stores.platform_compliance.Store') as store_model:
            store_model.objects.filter.return_value.first.side_effect = DatabaseError('control offline')
            response = self.global_admin.get(self.url(self.second))
            self.assertEqual(response.status_code, 503, response.data)
            self.assertEqual(response.data.get('errorCode'), 'COMPLIANCE_RECEIPTS_UNAVAILABLE')
        with patch('stores.platform_compliance.Paginator') as paginator_cls:
            paginator_cls.return_value.page.side_effect = ValueError('router rejected cross-store access')
            response = self.global_admin.get(self.url(self.second))
            self.assertEqual(response.status_code, 503, response.data)
            self.assertEqual(response.data.get('errorCode'), 'COMPLIANCE_RECEIPTS_UNAVAILABLE')
