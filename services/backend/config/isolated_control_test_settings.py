"""Three disposable MySQL databases: independent control and two store schemas."""
import os

from .migration_test_settings import *  # noqa: F403
from .test_isolation import mysql_test_databases, store_isolation_settings

_base = os.environ.get('PILOT_TEST_MYSQL_DATABASE', 'pilot_test_release')
DATABASES = mysql_test_databases(
    {'default': f'{_base}_ctl', 'store_a': f'{_base}_ctl_store_a', 'store_b': f'{_base}_ctl_store_b'},
    user=os.environ.get('PILOT_TEST_MYSQL_USER', 'pilot_test'),
    password=os.environ.get('PILOT_TEST_MYSQL_PASSWORD', ''),
    host=os.environ.get('PILOT_TEST_MYSQL_HOST', '127.0.0.1'),
    port=os.environ.get('PILOT_TEST_MYSQL_PORT', '13306'),
)
globals().update(store_isolation_settings(('store_a', 'store_b')))
ISOLATED_CONTROL_PLANE = True
