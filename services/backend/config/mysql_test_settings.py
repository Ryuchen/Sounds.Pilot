"""Independent MySQL acceptance database, preserving real migrations and row locks.

Only explicitly named test databases are allowed. The four-alias layout mirrors
migration_test_settings.py so that tests/routing referencing store_a, store_b,
and store_new resolve under MySQL settings.
"""
import os

from django.core.exceptions import ImproperlyConfigured

from .migration_test_settings import *  # noqa: F403
from .test_isolation import mysql_test_databases

_database_name = os.environ.get('PILOT_TEST_MYSQL_DATABASE', 'pilot_test_release')
if not _database_name.startswith('pilot_test_') or not _database_name.replace('_', '').isalnum():
    raise ImproperlyConfigured('PILOT_TEST_MYSQL_DATABASE must be a test database name starting with pilot_test_')

# Four-alias layout: default (control), store_a, store_b, store_new.
# Each alias gets a distinct isolated test database name derived from the base name.
_schemas = {
    'default': _database_name,
    'store_a': f'{_database_name}_store_a',
    'store_b': f'{_database_name}_store_b',
    'store_new': f'{_database_name}_store_new',
}

DATABASES = mysql_test_databases(
    _schemas,
    user=os.environ.get('PILOT_TEST_MYSQL_USER', 'pilot_test'),
    password=os.environ.get('PILOT_TEST_MYSQL_PASSWORD', ''),
    host=os.environ.get('PILOT_TEST_MYSQL_HOST', '127.0.0.1'),
    port=os.environ.get('PILOT_TEST_MYSQL_PORT', '13306'),
)

DATABASE_ROUTERS = ['stores.router.StoreRouter']
STORE_DATABASE_ALIASES = ('store_a', 'store_b', 'store_new')
