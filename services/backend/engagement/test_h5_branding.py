"""Standard boss H5 branding through the real store and platform contracts."""

from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog, AdminMembership, AdminRole, ContentComplianceReceipt
from orders.tests.factories import make_user
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens

from .models import H5BrandChange


CURRENT = '/api/stores/current/'
MODULES = '/api/saas/modules/'
PUBLISH = MODULES + 'branding/'
CAPABILITY = 'BOSS_H5_BRANDING_V1'
RIGHTS = ('module:view', 'module:manage', 'engagement:edit')


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
)
class H5ModulesAPITestCase(TestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        self.now = timezone.now()
        self.end = self.now + timedelta(minutes=3)
        alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '合成声浪', 'entity_prefix': 'SL', 'database_alias': alias,
            'status': Store.Status.ACTIVE, 'initialized_at': self.now,
        })
        self.second = Store.objects.create(slug='xinan', name='合成兴安', entity_prefix='XA',
            database_alias='store_b', status=Store.Status.ACTIVE, initialized_at=self.now)
        actor = PlatformAccount.objects.create(username='qa-h5-brand-super', phone='13800008321', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        self.platform = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_tokens(actor, 'SMS', actor.phone)[0])
        self.staff = self.staff_client(self.first)
        self.public = APIClient(HTTP_HOST='sl.esports.club')

    def staff_client(self, store, permissions=RIGHTS):
        with store_context(store):
            user = make_user(role='ADMIN')
            account = get_or_create_account_for_legacy_user(user)
            role = AdminRole.objects.create(name=user.username, code=user.username, permissions=list(permissions))
            AdminMembership.objects.create(user=user, account=account).roles.add(role)
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def platform_path(self, store):
        return f'/api/admin/platform/saas/modules/{store.slug}'

    def open(self, store, key='initial', *, starts=None, ends=None):
        end = ends or self.end
        start = starts or end - timedelta(days=365)
        path = self.platform_path(store) + '/h5-contracts'
        quoted = self.ok(self.platform.post(path, {
            'client_request_id': 'qa-quote-' + key, 'contract_number': 'QA-BRAND-' + key, 'contract_version': 1,
            'amount_due_fen': 10_000, 'starts_at': start.isoformat(), 'ends_at': end.isoformat(),
        }, format='json'), 201)
        reference = f'qa-clearing:brand-{store.slug}-{key}'
        row = quoted['result']['contract']['id']
        payment = self.ok(self.platform.post(f'{path}/{row}/receipts', {
            'client_request_id': 'qa-cash-' + key, 'amount_fen': 10_000, 'received_at': self.now.isoformat(),
            'evidence_ref': reference, 'evidence_sha256': sha256(reference.encode()).hexdigest(),
        }, format='json'), 201)
        self.assertIsNotNone(payment['result']['authorization'])
        return payment

    def brand(self, name='声浪客户中心', **changes):
        return {'display_name': name, 'primary_color': '#325FA9', 'welcome': '欢迎预约本店服务',
                'support_label': '本店客服', 'density': 'compact', **changes}

    def body(self, key, version='0', **changes):
        return {'client_request_id': key, 'expected_version': version, 'branding': self.brand(**changes)}

    def receipt(self, client, key):
        return self.ok(client.get(f'{MODULES}receipts/{key}/'))


class H5BrandingTests(H5ModulesAPITestCase):
    def test_requires_existing_publish_permission_and_exact_standard_fields(self):
        first = self.ok(self.staff.get(MODULES))
        self.assertEqual((first['version'], first['h5']['can_customize']), ('0', False))
        self.assertNotIn('SAVE_BRANDING', first['allowed_actions'])
        self.assertEqual(self.staff.post(PUBLISH, self.body('qa-unpaid'), format='json').status_code, 403)
        self.open(self.first)
        for rights in [('module:view',), ('module:view', 'module:manage'), ('module:view', 'engagement:edit')]:
            reader = self.staff_client(self.first, rights)
            self.assertNotIn('SAVE_BRANDING', self.ok(reader.get(MODULES))['allowed_actions'])
            self.assertEqual(reader.post(PUBLISH, self.body('qa-permission-denied'), format='json').status_code, 403)

        for branding in [self.brand(css='body{}'), self.brand(welcome='<b>您好</b>'), self.brand(density='auto'),
                         self.brand(primary_color='#123'), self.brand(support_label='全网最低')]:
            response = self.staff.post(PUBLISH, {**self.body('qa-invalid'), 'branding': branding}, format='json')
            self.assertEqual(response.status_code, 400, response.content)
        self.assertNotIn('branding', self.ok(self.public.get(CURRENT))['boss_h5'])
        self.assertEqual(self.receipt(self.staff, 'qa-invalid')['status'], 'NOT_FOUND')

        body = self.body('qa-brand-v1', primary_color='#b22234')
        module = self.ok(self.staff.post(PUBLISH, body, format='json'))
        self.assertEqual(module['version'], '1')
        self.assertEqual(module['allowed_actions'], ['SAVE_BRANDING'])
        current = self.ok(self.public.get(CURRENT))
        self.assertIn(CAPABILITY, current['capabilities'])
        self.assertIn('SAAS_MODULES_V1', current['capabilities'])
        self.assertEqual(current['boss_h5']['branding'], self.brand(primary_color='#B22234'))
        self.assertEqual(set(current['boss_h5']), {'entitlement', 'branding'})
        with store_context(self.first):
            row = H5BrandChange.objects.get(version=1)
            audit = AdminAuditLog.objects.get(resource='h5-brand-publish')
            self.assertEqual(audit.object_id, str(row.pk))
            self.assertNotIn(body['branding']['welcome'], str(audit.request_body))
            self.assertCountEqual(ContentComplianceReceipt.objects.filter(content_type='h5_branding', object_id=row.pk)
                .values_list('pk', flat=True), audit.request_body['compliance_receipt_ids'])
            self.assertEqual(len(audit.request_body['compliance_receipt_ids']), 3)

    def test_store_scope_platform_access_and_shared_receipt_route(self):
        first_cash = self.open(self.first)
        self.open(self.second)
        other_path = self.platform_path(self.second)
        other_public = APIClient(HTTP_HOST='xa.esports.club')
        wrong = self.staff.post(PUBLISH + '?store=xinan', self.body('qa-wrong-store'), format='json')
        self.assertEqual(wrong.status_code, 400)
        wrong = self.staff.post(PUBLISH, self.body('qa-wrong-host'), format='json', HTTP_HOST='xa.esports.club')
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(self.staff.post(other_path + '/branding', self.body('qa-store-as-platform'), format='json').status_code, 401)

        conflict = self.platform.post(self.platform_path(self.first) + '/branding', self.body('qa-cash-initial'), format='json')
        self.assertEqual((conflict.status_code, conflict.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        self.assertEqual(self.ok(self.platform.get(self.platform_path(self.first) + '/receipts/qa-cash-initial')), first_cash)

        body = self.body('qa-platform-published', name='兴安客户中心')
        published = self.ok(self.platform.post(other_path + '/branding', body, format='json'))
        self.assertEqual((published['store_slug'], published['version']), ('xinan', '1'))
        readback = self.ok(self.platform.get(other_path))
        self.assertEqual((readback['version'], readback['branding'], readback['allowed_actions']),
                         ('1', body['branding'], ['SAVE_BRANDING']))
        saved = self.ok(self.platform.get(other_path + '/receipts/qa-platform-published'))
        self.assertEqual((saved['status'], saved['result']['branding']), ('APPLIED', body['branding']))
        other_store = self.ok(self.staff_client(self.second).get(MODULES))
        self.assertEqual(other_store['branding'], body['branding'])
        self.assertEqual(self.ok(other_public.get(CURRENT))['boss_h5']['branding'], body['branding'])
        self.assertNotIn('branding', self.ok(self.public.get(CURRENT))['boss_h5'])
        self.assertEqual(self.ok(self.platform.get(self.platform_path(self.first) + '/receipts/qa-platform-published'))['status'], 'NOT_FOUND')
        with store_context(self.second):
            audit = AdminAuditLog.objects.get(resource='h5-brand-publish')
            self.assertTrue(audit.operator_name.startswith('PLATFORM_ACCOUNT:'))
            self.assertIsNone(audit.operator_account_id)

    def test_old_version_rejection_and_original_receipt_preserve_new_version(self):
        self.open(self.first)
        first = self.body('qa-brand-original')
        self.ok(self.staff.post(PUBLISH, first, format='json'))
        receipt = self.receipt(self.staff, first['client_request_id'])
        second = self.body('qa-brand-next', '1', name='声浪服务中心')
        self.assertEqual(self.ok(self.staff.post(PUBLISH, second, format='json'))['version'], '2')
        stale = self.body('qa-brand-stale', '1', name='已过时的配置')
        conflict = self.staff.post(PUBLISH, stale, format='json')
        self.assertEqual((conflict.status_code, conflict.data['errorCode']), (409, 'H5_BRAND_VERSION_CONFLICT'))
        self.assertEqual(self.receipt(self.staff, stale['client_request_id'])['status'], 'REJECTED')
        altered = self.staff.post(PUBLISH, self.body(first['client_request_id'], name='尝试覆盖'), format='json')
        self.assertEqual((altered.status_code, altered.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        self.assertEqual(self.ok(self.staff.post(PUBLISH, first, format='json'))['version'], '2')
        self.assertEqual(self.receipt(self.staff, first['client_request_id']), receipt)
        self.assertEqual(receipt['result']['version'], '1')
        self.assertEqual(self.ok(self.public.get(CURRENT))['boss_h5']['branding'], second['branding'])
        with store_context(self.first):
            self.assertEqual(H5BrandChange.objects.filter(version__isnull=False).count(), 2)
            self.assertEqual(AdminAuditLog.objects.filter(resource='h5-brand-publish').count(), 2)

    def test_expiry_and_renewal_keep_the_last_published_brand(self):
        self.open(self.first)
        body = self.body('qa-brand-before-renewal')
        self.ok(self.staff.post(PUBLISH, body, format='json'))
        receipt = self.receipt(self.staff, body['client_request_id'])
        with patch('django.utils.timezone.now', return_value=self.end):
            revoked = self.ok(self.staff.get(MODULES))
            self.assertEqual(revoked['h5']['status'], 'EXPIRED')
            self.assertNotIn('SAVE_BRANDING', revoked['allowed_actions'])
            self.assertEqual(revoked['branding'], body['branding'])
            refused = self.staff.post(PUBLISH, self.body('qa-expired', '1'), format='json')
            self.assertEqual((refused.status_code, refused.data['errorCode']), (403, 'H5_BRAND_NOT_ALLOWED'))
            self.assertEqual(self.ok(self.public.get(CURRENT))['boss_h5']['branding'], body['branding'])
            self.assertEqual(self.receipt(self.staff, body['client_request_id']), receipt)
            self.open(self.first, 'renewal', starts=self.end, ends=self.end + timedelta(days=365))
            resumed = self.ok(self.staff.get(MODULES))
            self.assertEqual((resumed['h5']['status'], resumed['version'], resumed['branding']), ('ACTIVE', '1', body['branding']))
            replacement = self.body('qa-brand-after-renewal', '1', name='续期客户中心')
            self.assertEqual(self.ok(self.staff.post(PUBLISH, replacement, format='json'))['version'], '2')
        self.assertEqual(self.ok(self.public.get(CURRENT))['boss_h5']['branding'], replacement['branding'])
        self.assertEqual(self.receipt(self.staff, body['client_request_id']), receipt)

    def test_control_sql_failure_preserves_existing_brand_and_store_receipt(self):
        if not settings.ISOLATED_CONTROL_PLANE:
            self.skipTest('requires physically separated control and store aliases')
        self.open(self.first)
        body = self.body('qa-brand-offline-original')
        self.ok(self.staff.post(PUBLISH, body, format='json'))
        receipt = self.receipt(self.staff, body['client_request_id'])
        with self.captureOnCommitCallbacks(using='default', execute=True):
            resolve_store(self.first.slug)

        def disconnected(_execute, _sql, _params, _many, _context):
            raise DatabaseError('synthetic control SQL outage')

        new = self.body('qa-brand-offline-write', '1', name='故障期间候选配置')
        with connections['default'].execute_wrapper(disconnected):
            denied = self.staff.post(PUBLISH, new, format='json')
            self.assertEqual((denied.status_code, denied.data['errorCode']), (503, 'H5_ENTITLEMENT_UNAVAILABLE'))
            public = self.ok(self.public.get(CURRENT))
            self.assertEqual(public['boss_h5'], {'entitlement': None, 'errorCode': 'H5_ENTITLEMENT_UNAVAILABLE',
                                                 'branding': body['branding']})
            self.assertIn(CAPABILITY, public['capabilities'])
            self.assertEqual(self.receipt(self.staff, body['client_request_id']), receipt)
            unknown = self.staff.get(f"{MODULES}receipts/{new['client_request_id']}/")
            self.assertEqual((unknown.status_code, unknown.data['errorCode']), (503, 'H5_MODULE_UNAVAILABLE'))
        self.assertEqual(self.ok(self.staff.post(PUBLISH, new, format='json'))['version'], '2')

    def test_failed_publication_audit_does_not_replace_published_snapshot(self):
        self.open(self.first)
        initial = self.body('qa-brand-before-audit-failure')
        self.ok(self.staff.post(PUBLISH, initial, format='json'))
        failed = self.body('qa-brand-during-audit-failure', '1', name='未提交品牌')
        with patch.object(AdminAuditLog.objects, 'create', side_effect=DatabaseError('synthetic audit SQL error')):
            response = self.staff.post(PUBLISH, failed, format='json')
        self.assertEqual((response.status_code, response.data['errorCode']), (503, 'H5_BRAND_UNAVAILABLE'))
        self.assertEqual(self.receipt(self.staff, failed['client_request_id'])['status'], 'NOT_FOUND')
        self.assertEqual(self.ok(self.public.get(CURRENT))['boss_h5']['branding'], initial['branding'])
        with store_context(self.first):
            self.assertEqual(H5BrandChange.objects.count(), 1)
            self.assertEqual(ContentComplianceReceipt.objects.filter(content_type='h5_branding').count(), 3)
