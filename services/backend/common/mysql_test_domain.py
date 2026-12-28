"""识别一次性 MySQL 测试库，拒绝开发库与业务库。"""
import re

_TEST_NAME_RE = re.compile(r'^test_pilot_test_[A-Za-z0-9_]+$')
_ALLOWED_HOSTS = {'127.0.0.1', 'localhost', '::1', 'db'}


def is_isolated_mysql_test_db(settings_dict):
    """仅放行 test_pilot_test_ 前缀、专用测试账号且位于回环或测试服务名的 MySQL 库。"""
    if settings_dict.get('ENGINE') != 'django.db.backends.mysql':
        return False
    name = settings_dict.get('NAME')
    user = settings_dict.get('USER')
    host = settings_dict.get('HOST')
    return (
        isinstance(name, str)
        and _TEST_NAME_RE.fullmatch(name) is not None
        and isinstance(user, str)
        and user.startswith('pilot_test')
        and host in _ALLOWED_HOSTS
    )
