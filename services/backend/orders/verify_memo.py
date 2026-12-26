"""纯只读核验在单次外层调用期间的实例快照缓存；写入 SQL 即清空，异常不缓存，严格 with 配对。"""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps

from django.db import connections as django_connections

_SAVEPOINT_RE = re.compile(r'(?:RELEASE )?SAVEPOINT [`"]s[0-9]+_x[0-9]+[`"]')
_SCOPE = ContextVar('orders_pure_verify_memo_scope', default=None)
_PRIMITIVES = (int, float, str, bool, type(None))


def _value_sig(value):
    if isinstance(value, _PRIMITIVES):
        return value
    return repr(value)


def obj_key(obj):
    if obj is None:
        return None
    st = getattr(obj, '_state', None)
    if st is None:
        return (type(obj).__name__, id(obj), model_sig(obj))
    return (st.db or 'default', getattr(obj, 'pk', None), model_sig(obj))


def model_sig(obj):
    if obj is None:
        return None
    return tuple((k, _value_sig(v)) for k, v in sorted(obj.__dict__.items()) if not k.startswith('_'))


def _using_from(args):
    for obj in args:
        st = getattr(obj, '_state', None)
        if st is not None:
            return st.db or 'default'
    return 'default'


class _MemoScope:
    def __init__(self, connection):
        self.connection = connection
        self.cache = {}

    def invalidate_on_write(self, execute, sql, params, many, context):
        prefix = sql.lstrip(' (\t\r\n')[:7]
        if not (prefix[:6].upper() == 'SELECT' and prefix[6:].isspace() or _SAVEPOINT_RE.fullmatch(sql)):
            self.cache.clear()
        return execute(sql, params, many, context)


@contextmanager
def memo_scope(using=None):
    connection = django_connections[using or 'default']
    state = _SCOPE.get()
    if state is not None and state.connection is connection:
        yield state
        return
    state = _MemoScope(connection)
    token = _SCOPE.set(state)
    try:
        with connection.execute_wrapper(state.invalidate_on_write):
            yield state
    finally:
        _SCOPE.reset(token)


def scoped_call(func):
    """只打开共享作用域而不缓存本函数结果（用于外层聚合入口）。"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        with memo_scope(_using_from(args)):
            return func(*args, **kwargs)
    return wrapper


def memoized_result(func, keyfn, *, shallow_list=False):
    """在当前外层作用域内按参数与实例字段快照缓存结果；写入 SQL 会清空整个作用域缓存。"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        with memo_scope(_using_from(args)) as state:
            key = (func.__qualname__, keyfn(*args, **kwargs))
            if key in state.cache:
                cached = state.cache[key]
                return list(cached) if shallow_list and cached is not None else deepcopy(cached)
            result = func(*args, **kwargs)
            state.cache[key] = list(result) if shallow_list and result is not None else deepcopy(result)
            return result
    return wrapper


class VerifyMemoMiddleware:
    """外层 with 包裹整个请求，严格保证 execute_wrapper 后进先出退出。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with memo_scope():
            return self.get_response(request)
