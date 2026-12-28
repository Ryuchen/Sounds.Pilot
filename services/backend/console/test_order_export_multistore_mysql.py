import csv
import io
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, InterfaceError, connection, connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from console.models import AdminAuditLog, AdminMembership, AdminRole
from console.store_roles import ORDER_EXPORT_AUDIT_FINANCE, ORDER_EXPORT_AUDIT_VIEW
from orders.tests.factories import make_console_user, make_order, make_service, make_user
from stores.context import resolve_store, store_context
from stores.license_codes import _activate_after_verified_store_auth, issue
from stores.license_status import status_for_store
from stores.models import PlatformAccount, PlatformRoleGrant, Store, StoreOrderExportAudit
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from stores.tests_hosts import xinan_store


URL = '/api/admin/orders/export/'
STORE_AUDIT_URL = '/api/admin/orders/export/audit/'
PLATFORM_AUDIT_URL = '/api/admin/platform/orders/export/audit'


@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated store databases')
@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False,
                   LOGIN_OTP_REQUIRED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
                   PLATFORM_IDENTITY_ENABLED=True)
class StaffOrderExportStoreIsolationTest(APITransactionTestCase):
    databases = {'default', 'store_b'} & settings.DATABASES.keys()
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')
    reset_sequences = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if connection.vendor == 'mysql':
            for alias in cls.databases:
                require_disposable_mysql(connections[alias])

    def export_stores(self):
        if not settings.ISOLATED_CONTROL_PLANE:
            return resolve_store(), xinan_store()
        return [
            Store.objects.update_or_create(slug=slug, defaults={
                'name': name, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })[0]
            for slug, name, alias in (
                ('shenglang', '声浪电竞', 'store_a'), ('xinan', '兴安电竞', 'store_b'),
            )
        ]

    def create_store_export(self, store, label):
        with store_context(store):
            staff = make_console_user(['order:export', 'order:view'])
            account = get_or_create_account_for_legacy_user(staff)
            link_legacy_relations(staff, account)
            AdminMembership.objects.filter(user=staff).update(account=account)
            customer = make_user(username=f'export-customer-{label}')
            customer_account = get_or_create_account_for_legacy_user(customer)
            link_legacy_relations(customer, customer_account)
            order = make_order(customer, service=make_service(name=f'导出隔离服务-{label}'),
                               amount=1000, customer_account=customer_account,
                               remark=f'仅属于 {store.slug} 的导出记录')
            token, _ = issue_account_tokens(account)
        return token, order.order_no, order.pk, account.pk

    def client_for(self, token, **headers):
        client = APIClient(HTTP_HOST='admin.esports.club',
                           HTTP_AUTHORIZATION='Bearer ' + token, **headers)
        return client

    def audit_actor(self, store, code, permissions):
        with store_context(store):
            user = make_console_user([])
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            membership = AdminMembership.objects.get(user=user)
            membership.account = account
            membership.save(update_fields=['account'])
            role, _ = AdminRole.objects.get_or_create(code=code, defaults={
                'name': code, 'permissions': permissions,
            })
            membership.roles.set([role])
            token, _ = issue_account_tokens(account)
        return self.client_for(token), role

    def platform_actor(self, role, scope, *, phone):
        account = PlatformAccount.objects.create(username=f'{role}-{scope}', phone=phone,
                                                 is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=account, role=role, scope_slug=scope)
        return self.client_for(issue_tokens(account, 'SMS', account.phone)[0])

    def audit_ids(self, client, url, **filters):
        response = client.get(url, filters)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', response.content))
        self.assertEqual(response['Cache-Control'], 'no-store')
        return {(row['store_slug'], row['export_id']) for row in response.data['data']['list']}

    def test_audits_only_allow_authorized_store_roles_and_global_platform_roles(self):
        first, second = self.export_stores()
        exports = {}
        for store in (first, second):
            token, order_no, _, _ = self.create_store_export(store, 'roles')
            response = self.client_for(token).get(URL, {'order_no_exact': order_no})
            self.rows(response)
            exports[store.slug] = response['X-Export-Id']

        for store, other in ((first, second), (second, first)):
            with self.subTest(store=store.slug):
                own_audit = {(store.slug, exports[store.slug])}
                admin, _ = self.audit_actor(store, 'super_admin', ['audit:view', 'role:edit', 'admin:edit'])
                role_path = '/api/admin/roles/'
                finance_data = {'code': 'order_export_audit_finance', 'name': '订单导出审计（店内财务）',
                                'permissions': ['order_export_audit:view']}
                created = admin.post(role_path, finance_data, format='json')
                self.assertEqual(created.status_code, 201, created.data)
                role_id = created.data['data']['id']
                forbidden = admin.patch(f'{role_path}{role_id}/',
                                        {'permissions': ['order_export_audit:view', 'withdraw:audit']}, format='json')
                self.assertEqual(forbidden.status_code, 400, forbidden.data)
                assigned = admin.post('/api/admin/admins/', {
                    'username': 'export-audit-finance', 'password': 'Test-Audit-Finance!4321',
                    'phone': '10000000044', 'roles': [role_id],
                }, format='json')
                self.assertEqual(assigned.status_code, 201, assigned.data)
                with store_context(store):
                    finance_role = AdminRole.objects.get(pk=role_id)
                    account = ClubAccount.objects.get(username='export-audit-finance')
                    finance = self.client_for(issue_account_tokens(account)[0])
                    AdminAuditLog.objects.create(resource='order-export', object_id='previous-export', method='GET')
                staff, _ = self.audit_actor(store, 'audit_staff', ['audit:view', 'order:export'])
                self.assertEqual(self.audit_ids(admin, STORE_AUDIT_URL), own_audit)
                self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL), own_audit)
                self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=exports[other.slug]), set())
                self.assertEqual(finance.get(STORE_AUDIT_URL, {'store_slug': other.slug}).status_code, 400)
                self.assertEqual(finance.get(STORE_AUDIT_URL, HTTP_X_STORE_SLUG=other.slug).status_code, 400)
                self.assertEqual(staff.get(STORE_AUDIT_URL).status_code, 403)
                old_audits = staff.get('/api/admin/audit-logs/')
                self.assertEqual(old_audits.status_code, 200, old_audits.data)
                self.assertNotIn('previous-export', str(old_audits.data))
                self.assertEqual(admin.get(PLATFORM_AUDIT_URL).status_code, 401)
                with store_context(store):
                    finance_role.is_active = False
                    finance_role.save(update_fields=['is_active'])
                self.assertEqual(finance.get(STORE_AUDIT_URL).status_code, 403)

        platform = self.platform_actor(PlatformRoleGrant.Role.SUPER_ADMIN, '*', phone='10000000041')
        global_finance = self.platform_actor(PlatformRoleGrant.Role.FINANCE, '*', phone='10000000042')
        scoped_finance = self.platform_actor(PlatformRoleGrant.Role.FINANCE, first.slug, phone='10000000043')
        self.assertEqual(self.audit_ids(platform, PLATFORM_AUDIT_URL), set(exports.items()))
        self.assertEqual(self.audit_ids(global_finance, PLATFORM_AUDIT_URL, store_slug=second.slug),
                         {(second.slug, exports[second.slug])})
        self.assertEqual(scoped_finance.get(PLATFORM_AUDIT_URL).status_code, 403)
        self.assertEqual(platform.get(STORE_AUDIT_URL).status_code, 401)

    @override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True)
    def test_expired_license_retains_recent_store_audit_and_platform_history(self):
        first, second = self.export_stores()
        finance, _ = self.audit_actor(first, ORDER_EXPORT_AUDIT_FINANCE, [ORDER_EXPORT_AUDIT_VIEW])
        other_finance, _ = self.audit_actor(second, ORDER_EXPORT_AUDIT_FINANCE, [ORDER_EXPORT_AUDIT_VIEW])
        ordinary, _ = self.audit_actor(first, 'audit_staff', ['audit:view', 'order:export'])
        issuer = self.platform_actor(PlatformRoleGrant.Role.SUPER_ADMIN, '*', phone='10000000041')
        platform = self.platform_actor(PlatformRoleGrant.Role.FINANCE, '*', phone='10000000042')
        scoped = self.platform_actor(PlatformRoleGrant.Role.FINANCE, first.slug, phone='10000000043')
        issuer_token = AccessToken(issuer.defaults['HTTP_AUTHORIZATION'].removeprefix('Bearer '))
        license_code, code = issue(
            issuer_token, store_slug=first.slug, tier='PRO', kind='INITIAL',
            ends_at=timezone.now() + timedelta(days=20),
        )
        with store_context(first):
            owner = admin('export-audit-license-owner', super_admin=True)
        _activate_after_verified_store_auth(store=first, actor_id=owner.pk, code=code)
        self.assertEqual(license_code.contract.store_id, first.pk)
        now = timezone.now()

        token, order_no, _, _ = self.create_store_export(first, 'expiry')
        exporter = self.client_for(token)
        exported = []
        for when in (now + timedelta(seconds=1), now + timedelta(days=1, seconds=1)):
            with patch('django.utils.timezone.now', return_value=when):
                response = exporter.get(URL, {'order_no_exact': order_no})
            self.rows(response)
            exported.append(response['X-Export-Id'])
        outside, boundary = exported

        token, order_no, _, _ = self.create_store_export(second, 'expiry')
        other = self.client_for(token).get(URL, {'order_no_exact': order_no})
        self.rows(other)

        with patch('django.utils.timezone.now', return_value=now + timedelta(days=2)):
            self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL),
                             {(first.slug, outside), (first.slug, boundary)})

        read_at = now + timedelta(days=31, seconds=1)
        decision = status_for_store(first, now=read_at)
        self.assertEqual(decision['status'], 'EXPIRED')
        self.assertEqual(decision['feature_modes']['AUDIT_LOG_VIEW'], 'READ_ONLY')
        with patch('django.utils.timezone.now', return_value=read_at):
            self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL), {(first.slug, boundary)})
            self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=boundary),
                             {(first.slug, boundary)})
            self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=outside), set())
            self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=other['X-Export-Id']), set())
            self.assertEqual(finance.get(STORE_AUDIT_URL, {'store_slug': second.slug}).status_code, 400)
            self.assertEqual(ordinary.get(STORE_AUDIT_URL, {'export_id': boundary}).status_code, 403)
            self.assertEqual(other_finance.get(STORE_AUDIT_URL, {'export_id': boundary}).status_code, 403)
            self.assertEqual(self.audit_ids(platform, PLATFORM_AUDIT_URL, store_slug=first.slug),
                             {(first.slug, outside), (first.slug, boundary)})
            self.assertEqual(self.audit_ids(platform, PLATFORM_AUDIT_URL, export_id=outside),
                             {(first.slug, outside)})
            self.assertEqual(scoped.get(PLATFORM_AUDIT_URL, {'export_id': outside}).status_code, 403)
            self.assertEqual(platform.get(STORE_AUDIT_URL, {'export_id': boundary}).status_code, 401)

    def test_audit_reads_recheck_the_original_identity_after_loading_the_page(self):
        from .order_export_audit import OrderExportAuditView

        first, second = self.export_stores()
        exports = {}
        for store in (first, second):
            token, number, _, _ = self.create_store_export(store, 'await-audit')
            exported = self.client_for(token).get(URL, {'order_no_exact': number})
            self.rows(exported)
            exports[store.slug] = exported['X-Export-Id']
        finance, role = self.audit_actor(first, ORDER_EXPORT_AUDIT_FINANCE, [ORDER_EXPORT_AUDIT_VIEW])
        with store_context(first):
            account = AdminMembership.objects.get(roles=role).account
            account.phone = '10000000046'
            account.is_phone_verified = True
            account.save(update_fields=['phone', 'is_phone_verified'])
            sms_finance = self.client_for(issue_account_tokens(account, auth_method='password_sms')[0])
        platform = self.platform_actor(PlatformRoleGrant.Role.FINANCE, '*', phone='10000000042')
        platform_account = PlatformAccount.objects.get(phone='10000000042')
        global_grant = PlatformRoleGrant.objects.get(account=platform_account, scope_slug='*')
        PlatformRoleGrant.objects.create(account=platform_account, role='FINANCE', scope_slug=first.slug)
        audit_before = list(StoreOrderExportAudit.objects.order_by('pk').values())

        def disable_membership():
            with store_context(first):
                AdminMembership.objects.filter(roles=role).update(is_active=False)

        def narrow_scope():
            PlatformRoleGrant.objects.filter(pk=global_grant.pk).update(is_active=False)

        def change_store_phone():
            with store_context(first):
                ClubAccount.objects.filter(pk=account.pk).update(phone='10000000047')

        def change_verified_phone():
            PlatformAccount.objects.filter(pk=platform_account.pk).update(phone='10000000045')

        read_page = OrderExportAuditView.audit_page
        cases = (
            (finance, STORE_AUDIT_URL, disable_membership, {first.slug}),
            (sms_finance, STORE_AUDIT_URL, change_store_phone, {first.slug}),
            (platform, PLATFORM_AUDIT_URL, narrow_scope, set(exports)),
            (platform, PLATFORM_AUDIT_URL, change_verified_phone, set(exports)),
        )
        for client, url, revoke, slugs in cases:
            with self.subTest(revoke=revoke.__name__):
                PlatformRoleGrant.objects.filter(pk=global_grant.pk).update(is_active=True)
                with store_context(first):
                    AdminMembership.objects.filter(roles=role).update(is_active=True)

                def read_then_revoke(view, *args, **kwargs):
                    page = read_page(view, *args, **kwargs)
                    self.assertEqual({(row['store_slug'], row['export_id']) for row in page.data['data']['list']},
                                     {(slug, exports[slug]) for slug in slugs})
                    revoke()
                    return page

                with patch.object(OrderExportAuditView, 'audit_page', new=read_then_revoke):
                    response = client.get(url)
                self.assertEqual(response.status_code, 403, response.data)
                self.assertNotIn('data', response.data)
                self.assertEqual(response['Cache-Control'], 'no-store')

        with store_context(first):
            account.refresh_from_db()
            self.assertEqual(account.phone, '10000000047')
            self.assertTrue(AdminMembership.objects.filter(account=account, roles=role, is_active=True).exists())
            new_sms_finance = self.client_for(issue_account_tokens(account, auth_method='password_sms')[0])
        self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=exports[first.slug]),
                         {(first.slug, exports[first.slug])})
        self.assertEqual(self.audit_ids(new_sms_finance, STORE_AUDIT_URL, export_id=exports[first.slug]),
                         {(first.slug, exports[first.slug])})
        self.assertEqual(self.audit_ids(finance, STORE_AUDIT_URL, export_id=exports[second.slug]), set())
        self.assertEqual(list(StoreOrderExportAudit.objects.order_by('pk').values()), audit_before)

        # Audit access is separate from permission to download files.
        platform = self.platform_actor(PlatformRoleGrant.Role.SUPER_ADMIN, '*', phone='10000000041')
        for client, expected in ((finance, 403), (platform, 401)):
            response = client.get(URL, {'order_no_exact': 'audit-only'})
            self.assertEqual(response.status_code, expected, response.content)
            self.assertNotIn('Content-Disposition', response)
            self.assertNotIn('X-Export-Id', response)
        self.assertEqual(StoreOrderExportAudit.objects.filter(status_code=200).count(), 2)

    def test_audit_read_database_errors_return_unavailable_instead_of_an_empty_page(self):
        first, second = self.export_stores()
        exports = {}
        for store in (first, second):
            token, number, _, _ = self.create_store_export(store, 'audit-read-error')
            exported = self.client_for(token).get(URL, {'order_no_exact': number})
            self.rows(exported)
            exports[store.slug] = exported['X-Export-Id']
        finance, _ = self.audit_actor(first, ORDER_EXPORT_AUDIT_FINANCE, [ORDER_EXPORT_AUDIT_VIEW])
        platform = self.platform_actor(PlatformRoleGrant.Role.FINANCE, '*', phone='10000000042')
        audit_before = list(StoreOrderExportAudit.objects.order_by('pk').values())

        def assert_unavailable(response):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response['Cache-Control'], 'no-store')
            self.assertEqual(response.data['msg'], '订单导出审计暂不可用，请稍后重试')
            self.assertNotIn('data', response.data)

        for client, url, initial_permission, final_permission in (
            (finance, STORE_AUDIT_URL, 'console.order_export_audit.may_read_store_order_export_audit',
             'console.order_export_audit.account_for_claims'),
            (platform, PLATFORM_AUDIT_URL, 'console.order_export_audit.platform_may',
             'stores.platform_permissions.platform_may'),
        ):
            client.raise_request_exception = False
            query = {'page': 1, 'page_size': 1}
            before = client.get(url, query)
            self.assertEqual(before.status_code, 200, before.data)
            self.assertEqual(len(before.data['data']['list']), 1)
            for error in (DatabaseError, InterfaceError):
                for permission in (initial_permission, final_permission):
                    with self.subTest(url=url, error=error.__name__, permission=permission):
                        with patch(permission, side_effect=error('audit permission lookup')) as failed:
                            assert_unavailable(client.get(url, query))
                        failed.assert_called_once()

                for counting in (True, False):
                    def fail_page(execute, sql, params, many, context):
                        if StoreOrderExportAudit._meta.db_table in sql and ('COUNT(' in sql.upper()) == counting:
                            raise error('audit page lookup')
                        return execute(sql, params, many, context)

                    with (self.subTest(url=url, error=error.__name__, counting=counting),
                          connections['default'].execute_wrapper(fail_page)):
                        assert_unavailable(client.get(url, query))
            after = client.get(url, query)
            self.assertEqual((after.status_code, after.data), (200, before.data))

        for client, url, missing in (
            (finance, STORE_AUDIT_URL, exports[second.slug]),
            (platform, PLATFORM_AUDIT_URL, '00000000-0000-0000-0000-000000000000'),
        ):
            response = client.get(url, {'export_id': missing, 'page_size': 1})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data'], {'list': [], 'total': 0, 'page': 1, 'page_size': 1})
        self.assertEqual(list(StoreOrderExportAudit.objects.order_by('pk').values()), audit_before)

    def rows(self, response):
        self.assertEqual(response.status_code, 200, getattr(response, 'data', response.content))
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        return dict(zip(rows[9], rows[10])), rows

    def test_same_numeric_ids_and_store_hints_never_cross_export_boundaries(self):
        first, second = self.export_stores()
        first_token, first_no, first_id, first_account = self.create_store_export(first, 'first')
        second_token, second_no, second_id, second_account = self.create_store_export(second, 'second')
        self.assertEqual(first_id, second_id)
        self.assertNotEqual(first_no, second_no)

        exports = []
        for token, store, own_no, other_no, other_slug, account_id in (
            (first_token, first, first_no, second_no, second.slug, first_account),
            (second_token, second, second_no, first_no, first.slug, second_account),
        ):
            with self.subTest(store=store.slug):
                client = self.client_for(token)
                unfiltered = client.get(URL)
                _, unfiltered_rows = self.rows(unfiltered)
                self.assertEqual([dict(zip(unfiltered_rows[9], row))['订单号'] for row in unfiltered_rows[10:]], [own_no])
                self.assertNotIn(other_no.encode(), unfiltered.content)
                response = client.get(URL, {'order_no_exact': own_no})
                row, rows = self.rows(response)
                watermark = dict(rows[:8])
                self.assertEqual(row['订单号'], own_no)
                self.assertEqual(row['门店'], store.slug)
                self.assertEqual(watermark['门店'], f'{store.name}（{store.slug}）')
                self.assertNotIn(other_slug, watermark['门店'])
                self.assertIn(response['X-Export-Id'].encode(), response.content)
                audit = StoreOrderExportAudit.objects.get(export_id=response['X-Export-Id'])
                self.assertEqual(audit.store_id, store.pk)
                self.assertEqual(audit.operator_account_id, account_id)
                self.assertEqual(audit.operator_business_cycle, 1)
                self.assertEqual(audit.request_body['filters']['order_no_exact'], '***')

                wrong_header = client.get(URL, {'order_no_exact': own_no},
                                          HTTP_X_STORE_SLUG=other_slug)
                self.assertEqual(wrong_header.status_code, 400, getattr(wrong_header, 'data', wrong_header.content))
                wrong_query = client.get(URL + '?store=' + other_slug)
                self.assertEqual(wrong_query.status_code, 400, getattr(wrong_query, 'data', wrong_query.content))
                exports.append((audit.export_id, store.slug))

        self.assertEqual(len(set(exports)), 2)
        self.assertEqual(StoreOrderExportAudit.objects.filter(status_code=200).count(), 4)

    @skipUnless(connection.vendor == 'mysql', 'SHOW SESSION STATUS requires the registered MySQL test database')
    def test_read_only_export_does_not_write_any_store_business_table(self):
        for store, store_host in zip(self.export_stores(), ('sl.esports.club', 'xa.esports.club')):
            with self.subTest(store=store.slug):
                token, order_no, _, _ = self.create_store_export(store, 'read-only')
                before = business_write_counters(store)
                writes = []

                def observe_write(execute, sql, params, many, context):
                    statement = sql.split(maxsplit=3)
                    if statement and statement[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
                        writes.append(' '.join(statement[:3]))
                    return execute(sql, params, many, context)

                with connections[store.database_alias].execute_wrapper(observe_write):
                    client = self.client_for(token)
                    for host in ('admin.esports.club', store_host):
                        self.rows(client.get(URL, {'order_no_exact': order_no}, HTTP_HOST=host))
                # The export audit row lives in the control-plane directory table.
                # In the single-database fixture topology that table shares the
                # store connection, so every observed write must be that one.
                audit_writes = [row for row in writes if 'stores_storeorderexportaudit' in row]
                self.assertEqual(writes, audit_writes)
                after = business_write_counters(store)
                self.assertEqual(tuple(after[i] - before[i] for i in range(4)),
                                 (len(audit_writes), 0, 0, 0))


def business_write_counters(store):
    with store_context(store):
        alias = store.database_alias
        with connections[alias].cursor() as cursor:
            cursor.execute("SHOW SESSION STATUS LIKE 'Com_insert'")
            inserts = cursor.fetchone()[1]
            cursor.execute("SHOW SESSION STATUS LIKE 'Com_update'")
            updates = cursor.fetchone()[1]
            cursor.execute("SHOW SESSION STATUS LIKE 'Com_delete'")
            deletes = cursor.fetchone()[1]
            cursor.execute("SHOW SESSION STATUS LIKE 'Com_replace'")
            replaces = cursor.fetchone()[1]
        return tuple(int(value) for value in (inserts, updates, deletes, replaces))
