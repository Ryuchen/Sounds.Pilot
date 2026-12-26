"""识别 Django 测试套件（含 --parallel worker）使用的纯内存 SQLite 连接名。"""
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
