"""识别一次性测试数据库（内存 SQLite 或隔离 MySQL 测试库，含 --parallel worker）。"""
import re

_PATTERNS = {
    'default': re.compile(r'^file:memorydb_default(?:_\d+)?\?mode=memory&cache=shared$'),
    'store_b': re.compile(r'^file:memorydb_store_b(?:_\d+)?\?mode=memory&cache=shared$'),
}


def is_isolated_sqlite_memory_name(name, *, alias='default'):
    """仅放行 :memory: 或指定别名的共享内存 URI，拒绝磁盘文件及其他别名库。"""
    if not isinstance(name, str):
        return False
    pattern = _PATTERNS.get(alias)
    if pattern is None:
        return False
    if name == ':memory:':
        return True
    return pattern.fullmatch(name) is not None


def is_isolated_test_database(connection):
    """放行内存 SQLite 测试连接或带 test_pilot_test_ 前缀的一次性 MySQL 测试库；拒绝业务库。"""
    if connection.vendor == 'sqlite':
        return is_isolated_sqlite_memory_name(connection.settings_dict.get('NAME'), alias=connection.alias)
    if connection.vendor != 'mysql':
        return False
    database = connection.settings_dict
    name, user = database.get('NAME'), database.get('USER')
    return (isinstance(name, str) and re.fullmatch(r'test_pilot_test_[A-Za-z0-9_]+', name) is not None
            and isinstance(user, str) and user.startswith('pilot_test')
            and database.get('HOST') in ('127.0.0.1', 'localhost', '::1', 'db'))
