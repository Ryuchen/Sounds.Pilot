from django.test import SimpleTestCase

from common.sqlite_test_domain import is_isolated_sqlite_memory_name


class SqliteTestDomainNameTests(SimpleTestCase):
    def test_accepts_memory_and_matching_worker_uris(self):
        self.assertTrue(is_isolated_sqlite_memory_name(':memory:', alias='default'))
        self.assertTrue(is_isolated_sqlite_memory_name('file:memorydb_default?mode=memory&cache=shared', alias='default'))
        self.assertTrue(is_isolated_sqlite_memory_name('file:memorydb_default_1?mode=memory&cache=shared', alias='default'))
        self.assertTrue(is_isolated_sqlite_memory_name('file:memorydb_store_b_12?mode=memory&cache=shared', alias='store_b'))

    def test_rejects_files_cross_alias_and_malformed_uris(self):
        for name in (
            '/tmp/default_1.sqlite3', 'default_1.sqlite3', 'test.sqlite3',
            'file:memorydb_store_b_1?mode=memory&cache=shared',
            'file:memorydb_default_x?mode=memory&cache=shared',
            'file:memorydb_default_1?mode=memory&cache=private',
            'file:memorydb_default_1?mode=memory&cache=shared&extra=1',
            '', None,
        ):
            with self.subTest(name=name):
                self.assertFalse(is_isolated_sqlite_memory_name(name, alias='default'))
        self.assertFalse(is_isolated_sqlite_memory_name(':memory:', alias='store_new'))
        self.assertFalse(is_isolated_sqlite_memory_name(':memory:', alias='other'))


class _FakeConnection:
    def __init__(self, vendor, **settings_dict):
        self.vendor = vendor
        self.alias = settings_dict.pop('ALIAS', 'default')
        self.settings_dict = settings_dict


class IsolatedTestDatabaseTests(SimpleTestCase):
    def test_accepts_disposable_mysql_names_and_rejects_business_or_untrusted_endpoints(self):
        from common.sqlite_test_domain import is_isolated_test_database

        def conn(name, user='pilot_test', host='127.0.0.1'):
            return _FakeConnection('mysql', NAME=name, USER=user, HOST=host)

        self.assertTrue(is_isolated_test_database(conn('test_pilot_test_probe')))
        self.assertTrue(is_isolated_test_database(conn('test_pilot_test_probe_8', host='db')))
        for bad in (
            conn('pilot_test_probe'),
            conn('test_pilot_dev_probe'),
            conn('test_pilot_test_probe', user='pilot_dev'),
            conn('test_pilot_test_probe', host='10.0.0.9'),
        ):
            with self.subTest(bad=bad.settings_dict):
                self.assertFalse(is_isolated_test_database(bad))
        self.assertFalse(is_isolated_test_database(_FakeConnection('postgresql', NAME='test_pilot_test_probe')))
        self.assertTrue(is_isolated_test_database(_FakeConnection('sqlite', NAME=':memory:')))
