from io import StringIO
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections as django_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common import integration_gates
from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership, AdminRole

from .context import current_database, current_store, resolve_store, store_context
from .db import connection, connections, transaction
from .models import Store, StorePlatformGrant
from .permissions import may_manage_stores
from .provisioning import adapt_initial_branding


def store_b():
    return Store.objects.create(slug='branch-b', name='第二门店', database_alias='store_b',
                                status=Store.Status.ACTIVE, initialized_at=timezone.now())


def admin(username='store-admin', *, super_admin=False):
    user = get_user_model().objects.create_user(username=username, password='test-password', role='ADMIN')
    account = get_or_create_account_for_legacy_user(user)
    if not account.phone:
        account.phone = f'139{account.pk:08d}'
        account.save(update_fields=['phone'])
    role = AdminRole.objects.create(code=f'foundation_{account.pk}', name=f'基础测试 {account.pk}',
                                    permissions=['dashboard:view'])
    membership = AdminMembership.objects.create(user=user, account=account)
    membership.roles.add(role)
    if super_admin:
        super_role, _ = AdminRole.objects.get_or_create(code='super_admin', defaults={
            'name': '平台测试超级管理员', 'permissions': ['dashboard:view'],
        })
        membership.roles.add(super_role)
    return account


class StoreContextTests(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.a = resolve_store()
        self.b = store_b()

    def test_nested_context_routes_and_cleans_up(self):
        original = current_store()
        with store_context(None):
            self.assertIsNone(current_store())
            with store_context(self.b):
                self.assertEqual(current_database(), 'store_b')
                with connection.cursor() as cursor:
                    self.assertIs(cursor.db, django_connections['store_b'])
                self.assertIs(connections['default'], django_connections['store_b'])
                with self.assertRaisesMessage(RuntimeError, '中止内层操作'):
                    with store_context(self.a):
                        self.assertEqual(current_database(), 'default')
                        raise RuntimeError('中止内层操作')
                self.assertIs(current_store(), self.b)
                self.assertEqual(current_database(), 'store_b')
            self.assertEqual(current_database(), 'default')
            self.assertIsNone(current_store())
        self.assertIs(current_store(), original)

    @override_settings(ISOLATED_CONTROL_PLANE=True)
    def test_tenant_database_apis_refuse_control_database(self):
        for store in (None, self.a):
            with self.subTest(store=store), store_context(store):
                for using in (None, 'default'):
                    with self.subTest(using=using):
                        with self.assertRaisesMessage(ValueError, '请先确定门店'):
                            with transaction.atomic(using=using):
                                pass
                        with self.assertRaisesMessage(ValueError, '请先确定门店'):
                            transaction.on_commit(lambda: self.fail('门店回调不得注册到平台库'), using=using)
                with self.assertRaisesMessage(ValueError, '请先确定门店'):
                    with connection.cursor():
                        pass
                with self.assertRaisesMessage(ValueError, '请先确定门店'):
                    connections['default']
                self.assertEqual(Store.objects.using('default').get(pk=self.b.pk).slug, self.b.slug)

    @override_settings(ISOLATED_CONTROL_PLANE=True)
    def test_tenant_transaction_and_callback_keep_the_selected_store(self):
        observed = []
        store_db = django_connections['store_b']
        control_db = django_connections['default']
        store_savepoints = len(store_db.savepoint_ids)
        control_savepoints = len(control_db.savepoint_ids)
        with self.captureOnCommitCallbacks(using='store_b', execute=True) as callbacks:
            with store_context(self.b), transaction.atomic():
                self.assertEqual(len(store_db.savepoint_ids), store_savepoints + 1)
                self.assertEqual(len(control_db.savepoint_ids), control_savepoints)
                transaction.on_commit(lambda: observed.append(current_store()))
                with self.assertRaisesMessage(RuntimeError, '取消回调'):
                    with transaction.atomic():
                        transaction.on_commit(lambda: self.fail('回滚后的门店回调不得执行'))
                        raise RuntimeError('取消回调')
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(observed, [self.b])

    def test_directory_always_lives_on_default_database(self):
        with store_context(self.b):
            self.assertEqual(Store.objects.count(), 2)
            self.b.name = '门店乙'
            self.b.save()
            self.assertEqual(self.b._state.db, 'default')
        self.assertEqual(Store.objects.get(pk=self.b.pk).name, '门店乙')
        self.assertNotIn('stores_store', django_connections['store_b'].introspection.table_names())
        with self.assertRaisesMessage(ValueError, '仅允许访问平台数据库'):
            Store.objects.using('store_b').count()

    def test_business_accounts_can_overlap_and_never_leak(self):
        a = ClubAccount.objects.create_account(username='shared-login', account_type='BOSS', nickname='店甲老板')
        with store_context(self.b):
            b = ClubAccount.objects.create_account(username='shared-login', account_type='BOSS', nickname='店乙老板')
            self.assertEqual(ClubAccount.objects.get(username='shared-login').nickname, '店乙老板')
            self.assertEqual(b._state.db, 'store_b')
            with self.assertRaisesMessage(ValueError, '禁止跨门店'):
                a.save()
        self.assertEqual(ClubAccount.objects.get(username='shared-login').nickname, '店甲老板')


class StoreMiddlewareTests(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.b = store_b()
        self.client = APIClient()

    @integration_gates.ordinary_settlement
    def test_current_store_and_public_directory_boundary(self):
        self.b.boss_url = 'https://boss.example.com/?campaign=x#/orders'
        self.b.save()
        response = self.client.get('/api/stores/current/', HTTP_X_STORE_SLUG=self.b.slug)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['name'], '第二门店')
        self.assertIn('store=branch-b#/orders', response.data['data']['boss_url'])
        self.assertFalse(response.data['data']['can_manage_stores'])
        self.assertNotIn('database_alias', response.data['data'])
        self.assertIsNone(current_store())
        self.assertEqual(self.client.get('/api/stores/current/').data['data']['slug'], 'shenglang')

    @integration_gates.ordinary_settlement
    def test_unknown_disabled_and_conflicting_store_fail_closed(self):
        self.assertEqual(self.client.get('/api/stores/current/?store=unknown').status_code, 404)
        self.assertEqual(self.client.get('/api/stores/current/?store=branch-b', HTTP_X_STORE_SLUG='shenglang').status_code, 400)
        self.assertEqual(self.client.get('/api/stores/current/?store=branch-b&store=shenglang').status_code, 400)
        self.b.status = Store.Status.DISABLED
        self.b.save()
        self.assertEqual(self.client.get('/api/stores/current/?store=branch-b').status_code, 403)
        self.assertIsNone(current_store())

    def test_platform_permission_is_not_a_tenant_admin_role(self):
        original = admin(super_admin=True)
        with store_context(self.b):
            branch_admin = admin(super_admin=True)
            self.assertFalse(may_manage_stores(branch_admin))
        token, _ = issue_account_tokens(original)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(self.client.get('/api/stores/manage/').status_code, 403)
        StorePlatformGrant.objects.create(account_id=original.pk)
        self.assertEqual(self.client.get('/api/stores/manage/').status_code, 200)
        self.assertTrue(self.client.get('/api/stores/current/').data['data']['can_manage_stores'])
        with store_context(self.b):
            self.assertFalse(may_manage_stores(branch_admin))

    @override_settings(STORE_DATABASE_ALIASES=('store_b',))
    @integration_gates.ordinary_settlement
    def test_store_registration_stays_unavailable_until_initialized(self):
        # Reserve the configured isolated DB through the real platform endpoint.
        self.b.delete()
        account = admin(super_admin=True)
        StorePlatformGrant.objects.create(account_id=account.pk)
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        response = self.client.post('/api/stores/manage/', {
            'slug': 'new-branch', 'name': '新门店', 'database_alias': 'store_b',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        store_id = response.data['data']['id']
        self.assertEqual(response.data['data']['status'], 'PROVISIONING')
        self.assertEqual(self.client.patch(f'/api/stores/manage/{store_id}/', {'status': 'ACTIVE'}, format='json').status_code, 400)
        self.client.credentials()
        self.assertEqual(self.client.get('/api/stores/current/?store=new-branch').status_code, 403)


class StoreInitialBrandingTests(TestCase):
    databases = {'default', 'store_b'}

    def test_first_initialization_changes_only_seed_display_and_never_money_or_codes(self):
        from console.dictionary_models import BusinessDictionaryItem
        from console.payroll_models import SalaryPlan
        from console.test_operating_workflow import seed_payroll_fixture
        seed_payroll_fixture()
        branch = store_b()
        branch.initialized_at = None
        branch.name = '南岸电竞'
        branch.save()
        original = BusinessDictionaryItem.objects.get(code='EXAMINER_SHENGLANG')
        with store_context(branch):
            seed_payroll_fixture()
            position = BusinessDictionaryItem.objects.get(code='EXAMINER_SHENGLANG')
            plan = SalaryPlan.objects.get(position=position)
            before = (plan.exam_fee_fen, plan.exam_commission_bps, plan.base_fen)
            customer = ClubAccount.objects.create_account(username='branding-sentinel', account_type='BOSS', nickname='声浪历史昵称')
        adapt_initial_branding(branch)
        original.refresh_from_db()
        self.assertEqual(original.name, '考官（声浪）')
        with store_context(branch):
            position.refresh_from_db()
            plan.refresh_from_db()
            customer.refresh_from_db()
            self.assertEqual(position.name, '考官（南岸电竞）')
            self.assertEqual(position.code, 'EXAMINER_SHENGLANG')
            self.assertEqual(plan.name, '考官（南岸电竞）薪资标准')
            self.assertEqual((plan.exam_fee_fen, plan.exam_commission_bps, plan.base_fen), before)
            self.assertEqual(customer.nickname, '声浪历史昵称')
            position.name = '门店自行维护的声浪称呼'
            position.save()
        branch.initialized_at = timezone.now()
        branch.save()
        adapt_initial_branding(branch)
        with store_context(branch):
            position.refresh_from_db()
            self.assertEqual(position.name, '门店自行维护的声浪称呼')

    def test_completed_store_reports_seed_rows_without_rewriting_them(self):
        from console.dictionary_models import BusinessDictionaryItem
        from console.test_operating_workflow import seed_payroll_fixture
        from stores.provisioning import unadapted_branding_rows
        seed_payroll_fixture()
        branch = store_b()
        original = BusinessDictionaryItem.objects.get(code='EXAMINER_SHENGLANG')
        with store_context(branch):
            seed_payroll_fixture()
            position = BusinessDictionaryItem.objects.get(code='EXAMINER_SHENGLANG')
            self.assertIn('声浪', position.name)
        pending = unadapted_branding_rows(branch)
        self.assertEqual([model for model, _fields in pending if model is BusinessDictionaryItem],
                         [BusinessDictionaryItem])
        with store_context(branch):
            position.refresh_from_db()
            self.assertIn('声浪', position.name)
        adapt_initial_branding(branch)
        with store_context(branch):
            position.refresh_from_db()
            self.assertIn('声浪', position.name)
        original.refresh_from_db()
        self.assertIn('声浪', original.name)

    @override_settings(STORE_DATABASE_ALIASES=('store_b',))
    def test_command_on_completed_store_keeps_prefixes_and_reports_seed_rows(self):
        from console.dictionary_models import BusinessDictionaryItem
        from console.test_operating_workflow import seed_payroll_fixture
        seed_payroll_fixture()
        branch = store_b()
        branch.entity_prefix, branch.provider_name_prefix = 'NA', 'NA'
        branch.save()
        with store_context(branch):
            seed_payroll_fixture()
            position = BusinessDictionaryItem.objects.get(code='EXAMINER_SHENGLANG')
            self.assertIn('声浪', position.name)
        output = StringIO()
        # 不带 --create-database 时，命令只重新核对已初始化门店：不重建数据库，
        # 不静默改写显示文案，也不重置编号前缀。
        call_command('provision_store', slug=branch.slug, name=branch.name, database='store_b',
                     stdout=output)
        branch.refresh_from_db()
        self.assertEqual(branch.name, '第二门店')
        self.assertEqual((branch.entity_prefix, branch.provider_name_prefix), ('NA', 'NA'))
        self.assertIn('已初始化', output.getvalue())
        self.assertIn('显示文案仍取自初始门店', output.getvalue())
        with store_context(branch):
            position.refresh_from_db()
            self.assertIn('声浪', position.name)


class StoreMaintenanceCommandTests(TestCase):
    databases = {'default', 'store_b'}

    @integration_gates.ordinary_settlement
    def test_real_maintenance_command_reads_only_selected_store(self):
        from wallet.models import Wallet
        branch = store_b()
        original = ClubAccount.objects.create_account(username='maintenance-original', account_type='BOSS')
        Wallet.objects.create(account=original, balance=10101)
        with store_context(branch):
            account = ClubAccount.objects.create_account(username='maintenance-branch', account_type='BOSS')
            Wallet.objects.create(account=account, balance=20202)
        output = StringIO()
        call_command('store_command', '--store', branch.slug, 'verify_business_account_relations', stdout=output)
        self.assertIn('钱包余额 20202', output.getvalue())
        self.assertNotIn('钱包余额 10101', output.getvalue())
        self.assertIsNone(current_store())

    def test_maintenance_rejects_platform_and_unadapted_builtin_commands(self):
        store_b()
        for name in ('migrate', 'flush', 'provision_store', 'grant_store_platform', 'createsuperuser', 'dumpdata', 'shell'):
            with self.subTest(command=name), self.assertRaises(CommandError):
                call_command('store_command', '--store', 'branch-b', name, stdout=StringIO())


class StoreTransactionTests(TransactionTestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.b = store_b()

    def test_selected_store_transaction_rolls_back_and_callbacks_do_not_run(self):
        called = []
        with store_context(self.b):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    ClubAccount.objects.create_account(username='rollback-only', account_type='BOSS')
                    transaction.on_commit(lambda: called.append(current_database()))
                    raise RuntimeError('abort')
            self.assertFalse(ClubAccount.objects.filter(username='rollback-only').exists())
            self.assertEqual(called, [])
            with transaction.atomic():
                ClubAccount.objects.create_account(username='committed', account_type='BOSS')
                transaction.on_commit(lambda: called.append(current_database()))
            self.assertEqual(called, ['store_b'])
        self.assertFalse(ClubAccount.objects.filter(username='committed').exists())

    def test_both_atomic_decorator_styles_resolve_store_at_invocation(self):
        @transaction.atomic
        def bare():
            self.assertTrue(django_connections[current_database()].in_atomic_block)
            return current_database()

        @transaction.atomic()
        def parentheses():
            self.assertTrue(django_connections[current_database()].in_atomic_block)
            return current_database()

        with store_context(self.b):
            self.assertEqual(bare(), 'store_b')
            self.assertEqual(parentheses(), 'store_b')
        self.assertEqual(bare(), 'default')


def _with_isolated_store_b(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._isolated_store_b_database():
            return method(self, *args, **kwargs)
    return wrapper


class StoreProvisionTests(TransactionTestCase):
    databases = {'default', 'store_b'}

    @contextmanager
    def _isolated_store_b_database(self):
        from django.conf import settings
        from django.db import connections
        from stores.provision_claim import MARKER
        from .provisioning import initialize_store as real_initialize_store

        connection = connections['store_b']
        if connection.vendor != 'mysql':
            yield
            return

        original_settings_name = settings.DATABASES['store_b']['NAME']
        original_conn_name = connection.settings_dict['NAME']
        temp_name = f'test_pilot_test_prov_{uuid.uuid4().hex[:10]}'
        clone_lock = threading.Lock()
        cloned_once = []

        def clone_template_ddl():
            with clone_lock:
                if cloned_once:
                    return
                from django.db import connections as db_connections
                with connections['default'].cursor() as cursor:
                    cursor.execute(
                        "SELECT TABLE_NAME FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'", [original_conn_name])
                    tables = [row[0] for row in cursor.fetchall() if row[0] != MARKER]

                def create_one(table):
                    worker_conn = db_connections.create_connection('default')
                    try:
                        with worker_conn.cursor() as cursor:
                            cursor.execute(f'CREATE TABLE IF NOT EXISTS `{temp_name}`.`{table}` LIKE `{original_conn_name}`.`{table}`')
                    finally:
                        worker_conn.close()

                with ThreadPoolExecutor(max_workers=12) as pool:
                    list(pool.map(create_one, tables))
                with connections['default'].cursor() as cursor:
                    cursor.execute(
                        f'INSERT IGNORE INTO `{temp_name}`.django_migrations (app, name, applied) '
                        f'SELECT app, name, applied FROM `{original_conn_name}`.django_migrations')
                cloned_once.append(True)

        def initialize_with_template_schema(*args, **kwargs):
            clone_template_ddl()
            return real_initialize_store(*args, **kwargs)

        settings.DATABASES['store_b']['NAME'] = temp_name
        connection.settings_dict['NAME'] = temp_name
        connection.close()
        try:
            with patch('stores.management.commands.provision_store.initialize_store',
                       side_effect=initialize_with_template_schema):
                yield
        finally:
            connection.close()
            settings.DATABASES['store_b']['NAME'] = original_settings_name
            connection.settings_dict['NAME'] = original_conn_name
            with connections['default'].cursor() as cursor:
                cursor.execute(f'DROP DATABASE IF EXISTS `{temp_name}`')

    def test_upgrade_preserves_disabled_store_and_leaves_uninitialized_registration_unavailable(self):
        branch = store_b()
        branch.status = Store.Status.DISABLED
        branch.save(update_fields=['status'])
        pending = Store.objects.create(slug='pending', name='尚未建库门店',
                                       database_alias='not_provisioned')
        call_command('migrate_stores', stdout=StringIO(), verbosity=0)
        branch.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(branch.status, Store.Status.DISABLED)
        self.assertEqual(pending.status, Store.Status.PROVISIONING)
        self.assertIsNone(pending.initialized_at)

    @override_settings(STORE_DATABASE_ALIASES=('store_b',))
    @_with_isolated_store_b
    def test_real_provision_creates_independent_staff_login_and_requires_separate_platform_grant(self):
        with patch.dict(os.environ, {'PILOT_TEST_STORE_ADMIN_PASSWORD': 'isolation-test-Passphrase-2026'}):
            call_command('provision_store', slug='provisioned-b', name='新建电竞门店', database='store_b',
                         admin_username='new-branch-admin', admin_phone='13800001111',
                         password_env='PILOT_TEST_STORE_ADMIN_PASSWORD', create_database=True, stdout=StringIO())
        branch = Store.objects.get(slug='provisioned-b')
        self.assertEqual(branch.status, Store.Status.CONFIGURING)
        self.assertIsNotNone(branch.initialized_at)
        self.assertFalse(ClubAccount.objects.filter(username='new-branch-admin').exists())
        client = APIClient(HTTP_HOST='admin.esports.club')
        credentials = {'username': 'new-branch-admin', 'password': 'isolation-test-Passphrase-2026'}
        with patch('users.password_login.send_verification_code') as sender:
            challenge = client.post('/api/admin/auth/login', credentials, format='json')
        self.assertTrue(challenge.data['data']['requiresSms'])
        response = client.post('/api/admin/auth/login', {**credentials,
            'smsChallenge': challenge.data['data']['smsChallenge'], 'smsCode': sender.call_args.args[1]},
            format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        token = response.data['data']['token']
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}', HTTP_HOST='admin.esports.club')
        self.assertEqual(client.get('/api/stores/manage/').status_code, 403)
        self.assertFalse(client.get('/api/stores/current/').data['data']['can_manage_stores'])

    @override_settings(STORE_DATABASE_ALIASES=('store_b',))
    @_with_isolated_store_b
    def test_new_store_without_staff_is_not_marked_open(self):
        with self.assertRaisesMessage(CommandError, '尚无可登录后台管理员'):
            call_command('provision_store', slug='no-staff-b', name='等待人员初始化',
                         database='store_b', create_database=True, stdout=StringIO())
        branch = Store.objects.get(slug='no-staff-b')
        self.assertEqual(branch.status, Store.Status.PROVISIONING)
        self.assertIsNone(branch.initialized_at)
