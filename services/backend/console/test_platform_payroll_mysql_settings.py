"""Only the per-run loopback MySQL container is admitted by these test settings."""
import os
import re

from django.core.exceptions import ImproperlyConfigured

from config.migration_test_settings import *  # noqa: F403
from config.test_isolation import mysql_test_databases, store_isolation_settings

_run = os.environ.get('PILOT_PLATFORM_PAYROLL_MYSQL_RUN', '')
_port = os.environ.get('PILOT_PLATFORM_PAYROLL_MYSQL_PORT', '')
# 本文件是 settings 模块而非用例：仅当被真正用作 DJANGO_SETTINGS_MODULE 时才
# 强制随机隔离 MySQL；被测试发现器按 test_ 前缀顺带导入时不应抛错污染 census。
if os.environ.get('DJANGO_SETTINGS_MODULE') == 'console.test_platform_payroll_mysql_settings' and (
        os.environ.get('PILOT_PLATFORM_PAYROLL_MYSQL_ISOLATED') != '1'
        or not re.fullmatch(r'[0-9a-f]{12}', _run)
        or not _port.isdigit() or not 1024 <= int(_port) <= 65535):
    raise ImproperlyConfigured('平台工资测试仅允许随机隔离 MySQL')
DATABASES = mysql_test_databases(
    {'default': f'pilot_test_payroll_{_run}_a', 'store_b': f'pilot_test_payroll_{_run}_b'},
    user='pilot_test_payroll',
    password='payroll-isolated-user',
    host='127.0.0.1',
    port=_port,
)
globals().update(store_isolation_settings(('store_b',)))
