"""验证隔离配置和路由规则。这里只读取 MySQL 配置，不建立连接。"""
from django.apps import apps
from django.conf import settings
from django.db import connections
from django.test import SimpleTestCase, override_settings

from config import migration_test_settings, mysql_test_settings, test_settings
from stores.router import StoreRouter

ALIASES = ('default', 'store_a', 'store_b', 'store_new')
# Django 建库时会原地把 NAME 改为测试库名。发现用例时只记录库名，不保存凭据。
MYSQL_NAMES = {
    alias: (db['NAME'], db['TEST']['NAME'])
    for alias, db in mysql_test_settings.DATABASES.items()
}


class TestSettingsAliasCompletenessTests(SimpleTestCase):
    def test_alias_layout_and_router(self):
        for module in (test_settings, migration_test_settings, mysql_test_settings):
            with self.subTest(module=module.__name__):
                self.assertEqual(set(module.DATABASES), set(ALIASES))
                self.assertIn('stores.router.StoreRouter', module.DATABASE_ROUTERS)
                expected = ALIASES[1:] if module.DATABASES['default']['ENGINE'] == 'django.db.backends.mysql' else ()
                self.assertEqual(module.STORE_DATABASE_ALIASES, expected)
        self.assertEqual(set(settings.DATABASES), set(ALIASES))
        self.assertIn('stores.router.StoreRouter', settings.DATABASE_ROUTERS)
        expected = ALIASES[1:] if connections['default'].vendor == 'mysql' else ()
        self.assertEqual(settings.STORE_DATABASE_ALIASES, expected)

    def test_mysql_schema_and_derived_names(self):
        base = MYSQL_NAMES['default'][0]
        self.assertTrue(base.startswith('pilot_test_'))
        for alias in ALIASES:
            with self.subTest(alias=alias):
                name = base if alias == 'default' else f'{base}_{alias}'
                self.assertEqual(MYSQL_NAMES[alias], (name, f'test_{name}'))

    def test_connection_resolves_for_each_alias(self):
        """Each alias in DATABASES has a resolvable connection."""
        for alias in ALIASES:
            with self.subTest(alias=alias):
                conn = connections[alias]
                self.assertIsNotNone(conn)
                self.assertEqual(conn.alias, alias)


class TestStoreRouterRoutingTests(SimpleTestCase):
    """StoreRouter routes stores app to default and tenant apps to current store."""

    def test_stores_app_routes_to_default(self):
        """Store model always routes to 'default' alias."""
        router = StoreRouter()
        store_model = apps.get_model('stores', 'Store')
        self.assertEqual(router.db_for_read(store_model), 'default')
        self.assertEqual(router.db_for_write(store_model), 'default')

    def test_tenant_app_routes_to_current_database(self):
        """Tenant app model routes to current_database() (default when no store context)."""
        router = StoreRouter()
        # Pick a tenant app model (e.g., Order from orders app)
        order_model = apps.get_model('orders', 'Order')
        # Without store context, current_database() returns 'default'
        self.assertEqual(router.db_for_read(order_model), 'default')
        self.assertEqual(router.db_for_write(order_model), 'default')

    def test_isolated_control_plane_blocks_tenant_app_on_default(self):
        """With ISOLATED_CONTROL_PLANE=True, tenant app on 'default' raises ValueError."""
        router = StoreRouter()
        order_model = apps.get_model('orders', 'Order')
        with override_settings(ISOLATED_CONTROL_PLANE=True):
            with self.assertRaises(ValueError) as ctx:
                router.db_for_read(order_model)
            self.assertIn('平台控制库不能访问门店业务数据', str(ctx.exception))

    def test_migration_routing_by_app_and_alias(self):
        router = StoreRouter()
        for alias in ALIASES:
            with self.subTest(alias=alias, app='stores'):
                self.assertIs(router.allow_migrate(alias, 'stores'), alias == 'default')
            for app in ('orders', 'wallet', 'users', 'support'):
                with self.subTest(alias=alias, app=app):
                    self.assertTrue(router.allow_migrate(alias, app))
