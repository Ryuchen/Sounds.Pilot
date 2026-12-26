"""Two-store MySQL isolation tests on disposable test schemas."""
import os

from config.test_isolation import mysql_test_databases, store_isolation_settings
from config.test_settings import *  # noqa: F403

_base = os.environ.get('PILOT_TEST_MYSQL_DATABASE', 'pilot_test_release')
DATABASES = mysql_test_databases(
    {'default': f'{_base}_chat2', 'store_b': f'{_base}_chat2_store_b'},
    user=os.environ.get('PILOT_TEST_MYSQL_USER', 'pilot_test'),
    password=os.environ.get('PILOT_TEST_MYSQL_PASSWORD', ''),
    host=os.environ.get('PILOT_TEST_MYSQL_HOST', '127.0.0.1'),
    port=os.environ.get('PILOT_TEST_MYSQL_PORT', '13306'),
)
globals().update(
    store_isolation_settings(
        ('store_b',),
        include_cache=False,
        disable_legacy_auth=False,
        eager_celery=None,
        disable_external_webhooks=False,
    )
)
