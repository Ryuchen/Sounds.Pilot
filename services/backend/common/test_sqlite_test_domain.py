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
