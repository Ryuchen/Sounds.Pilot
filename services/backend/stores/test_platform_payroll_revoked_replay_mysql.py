from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from console.dictionary_models import BusinessDictionaryItem
from console.models import AdminAuditLog
from console.payroll_models import PayrollEventBarrier, PayrollRun, SalaryPlan
from orders.tests.factories import make_console_user
from stores.context import store_context
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreRegistryLock
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store


TEST_DATABASE_ALIASES = {'default', 'store_a', 'store_b'}
ISOLATED_MYSQL = (
    settings.ISOLATED_CONTROL_PLANE
    and TEST_DATABASE_ALIASES <= settings.DATABASES.keys()
    and all(connections[alias].vendor == 'mysql' for alias in TEST_DATABASE_ALIASES)
)


def platform_client(account):
    token, _ = issue_tokens(account, 'SMS', account.phone)
    return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)


@skipUnless(ISOLATED_MYSQL, 'Requires TestMulti with an isolated control schema and two MySQL tenant schemas')
@override_settings(ALLOWED_HOSTS=['admin.esports.club'], PLATFORM_IDENTITY_ENABLED=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
                   PAYROLL_REFUND_ACCOUNTING_ENABLED=True)
class PlatformPayrollRevokedReplayMySQLTests(TransactionTestCase):
    databases = TEST_DATABASE_ALIASES if ISOLATED_MYSQL else {'default'}

    def test_revoked_scope_cannot_replay_committed_payroll(self):
        schema_names = set()
        for alias in sorted(TEST_DATABASE_ALIASES):
            db = connections[alias]
            with db.cursor() as cursor:
                cursor.execute('SELECT DATABASE()')
                name = cursor.fetchone()[0]
            self.assertTrue(name.startswith('test_pilot_test_'), alias)
            self.assertEqual(name, db.settings_dict['TEST']['NAME'])
            schema_names.add(name)
            tables = db.introspection.table_names()
            if alias == 'default':
                self.assertIn(StoreRegistryLock._meta.db_table, tables)
                self.assertNotIn(PayrollRun._meta.db_table, tables)
            else:
                self.assertIn(PayrollRun._meta.db_table, tables)
                self.assertNotIn(StoreRegistryLock._meta.db_table, tables)
        self.assertEqual(len(schema_names), 3)

        shenglang = Store.objects.create(slug='shenglang', name='声浪测试店', database_alias='store_a',
                                         status=Store.Status.ACTIVE, initialized_at=timezone.now())
        xinan = xinan_store()
        owner = PlatformAccount.objects.create(username='payroll-replay-owner', phone='13800001111',
                                                is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=owner, role='SUPER_ADMIN', scope_slug='*')
        finance = PlatformAccount.objects.create(username='payroll-replay-finance', phone='13800002222',
                                                  is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=xinan.slug)
        original_client = platform_client(finance)

        with store_context(xinan):
            PayrollEventBarrier.objects.get_or_create(pk=1)
            position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='PAY_REPLAY', name='测试岗位')
            plan = SalaryPlan.objects.create(position=position, name='测试底薪', base_fen=2000)
            user = make_console_user([])
            employee = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = employee
            user.admin_membership.save(update_fields=['account'])

        base = '/api/admin/platform/store-payroll'
        assignments = original_client.post(f'{base}/{xinan.slug}/assignments', {
            'request_id': str(uuid4()), 'month': '2026-11', 'account': employee.pk,
            'plan': plan.pk, 'expected_plan_revision': plan.revision,
        }, format='json')
        self.assertEqual(assignments.status_code, 200, assignments.data)
        preview = original_client.get(f'{base}/{xinan.slug}/preview', {'month': '2026-11'})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertTrue(preview.data['data']['can_confirm'], preview.data)
        body = {'request_id': str(uuid4()), 'month': '2026-11', 'fingerprint': preview.data['data']['fingerprint']}
        url = f'{base}/{xinan.slug}/confirm'

        create_event = PlatformAuditEvent.objects.create

        def fail_completion(**values):
            if values['action'] == 'store_payroll.confirm_completed':
                raise DatabaseError('test interruption after tenant commit')
            return create_event(**values)

        with patch.object(PlatformAuditEvent.objects, 'create', side_effect=fail_completion):
            uncertain = original_client.post(url, body, format='json')
        self.assertEqual(uncertain.status_code, 503, uncertain.data)
        self.assertEqual(uncertain.data['errorCode'], 'PAYROLL_RESULT_UNCERTAIN')
        self.assertTrue(connections['store_b'].get_autocommit())

        platform_actions = PlatformAuditEvent.objects.filter(target_store_slug=xinan.slug,
            detail__operation_id=body['request_id']).values_list('action', flat=True)
        runs = PayrollRun.objects.filter(month='2026-11-01').values()
        audits = AdminAuditLog.objects.filter(resource='platform-store-payroll-confirm').values()
        with store_context(xinan):
            original_run = runs.get()
            original_audit = audits.get(object_id=str(original_run['id']))
        self.assertEqual(str(original_run['platform_request_id']), body['request_id'])
        self.assertEqual(original_run['confirmed_by_platform_id'], finance.pk)
        self.assertEqual(original_run['fingerprint'], body['fingerprint'])
        self.assertEqual(original_run['snapshot']['totals']['total_fen'], 2000)
        self.assertEqual(original_audit['request_body']['operation_id'], body['request_id'])
        self.assertEqual(original_audit['request_body']['request_hash'], original_run['platform_request_hash'])
        self.assertEqual(list(platform_actions), ['store_payroll.confirm_requested'])

        new_grants = [{'role': 'FINANCE', 'scope_slug': shenglang.slug}]
        changed = platform_client(owner).patch(f'/api/admin/platform/accounts/{finance.pk}', {
            'expected_updated_at': finance.updated_at.isoformat(), 'grants': new_grants,
        }, format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(changed.data['data']['grants'], new_grants)
        finance.refresh_from_db()
        shifted_client = platform_client(finance)
        allowed = shifted_client.get(f'{base}/{shenglang.slug}/preview', {'month': body['month']})
        self.assertEqual(allowed.status_code, 200, allowed.data)

        with (CaptureQueriesContext(connections['default']) as control_queries,
              CaptureQueriesContext(connections['store_a']) as shenglang_queries,
              CaptureQueriesContext(connections['store_b']) as xinan_queries):
            stale = original_client.post(url, body, format='json')
            forbidden = shifted_client.post(url, body, format='json')
        self.assertEqual(stale.status_code, 401, stale.data)
        self.assertEqual(forbidden.status_code, 404, forbidden.data)
        self.assertNotIn('data', stale.data)
        self.assertNotIn('data', forbidden.data)
        self.assertEqual(len(shenglang_queries), 0)
        self.assertEqual(len(xinan_queries), 0)
        locked_sql = [query['sql'] for query in control_queries if 'FOR UPDATE' in query['sql'].upper()]
        for model in (StoreRegistryLock, Store):
            self.assertTrue(any(f'`{model._meta.db_table}`' in sql for sql in locked_sql), model._meta.db_table)

        with store_context(xinan):
            self.assertEqual(runs.get(), original_run)
            self.assertEqual(audits.get(), original_audit)
        with store_context(shenglang):
            self.assertFalse(runs.exists())
            self.assertFalse(audits.exists())
        self.assertEqual(list(platform_actions.all()), ['store_payroll.confirm_requested'])
