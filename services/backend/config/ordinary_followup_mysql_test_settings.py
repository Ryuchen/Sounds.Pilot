"""Only the randomly named, network-isolated MySQL test container may be used."""
import os
import re

from django.core.exceptions import ImproperlyConfigured

from .migration_test_settings import *  # noqa: F403
from .test_isolation import mysql_test_databases, store_isolation_settings

_run_id = os.environ.get('PILOT_FOLLOWUP_MYSQL_RUN_ID', '')
_hostname = f'pilot-followup-mysql-{_run_id}'
if (os.environ.get('PILOT_FOLLOWUP_MYSQL_ISOLATED') != '1' or not re.fullmatch(r'[0-9a-f]{12}', _run_id)
        or os.environ.get('PILOT_FOLLOWUP_MYSQL_HOST') != _hostname):
    raise ImproperlyConfigured('追加售后 MySQL 验证只允许随机命名的隔离测试容器')

DATABASES = mysql_test_databases(
    {'default': f'pilot_test_followup_{_run_id}_a', 'store_b': f'pilot_test_followup_{_run_id}_b'},
    user='root',
    password='',
    host=_hostname,
    port='3306',
)
globals().update(store_isolation_settings(('store_b',)))
