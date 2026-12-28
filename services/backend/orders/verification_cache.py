"""Per-invocation cache for pure read-only verification, invalidated on writes."""

import re
from contextlib import contextmanager
from contextvars import ContextVar

from stores.context import current_database, current_store
from django.db import connections as django_connections

_CURRENT_RUN = ContextVar('order_pure_verification_run', default=None)
_SAVEPOINT_RE = re.compile(r'(?:RELEASE )?SAVEPOINT [`"]s[0-9]+_x[0-9]+[`"]')
_WRITE_TABLE_RE = re.compile(r'^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+[`"]?(\w+)', re.I)
_CACHE_NEUTRAL_TABLES = frozenset({'console_adminauditlog', 'site_messages_message'})


def _points_capability():
    from orders.points_business_access import _scope as points_scope
    return points_scope.get()


class VerificationRun:
    def __init__(self, connection, blocks, store):
        self.connection = connection
        self.alias = connection.alias
        self.blocks = blocks
        self.store = store
        self.capability = _points_capability()
        from django.conf import settings
        self.settings_token = id(settings._wrapped)
        self.cache = {}

    def active(self):
        from django.conf import settings
        return (self.connection.in_atomic_block and not self.connection.needs_rollback
                and current_store() == self.store
                and _points_capability() == self.capability
                and id(settings._wrapped) == self.settings_token)

    def invalidate_on_write(self, execute, sql, params, many, context):
        s = sql.lstrip(' (\t\r\n')
        prefix = s[:7]
        is_select = prefix[:6].upper() == 'SELECT' and prefix[6:].isspace()
        if not is_select and not _SAVEPOINT_RE.fullmatch(sql.strip()):
            m = _WRITE_TABLE_RE.match(s)
            if not (m and m.group(1).lower() in _CACHE_NEUTRAL_TABLES):
                self.cache.clear()
        return execute(sql, params, many, context)


@contextmanager
def verification_scope():
    current = _CURRENT_RUN.get()
    if current is not None and current.active():
        yield current
        return
    connection = django_connections[current_database()]
    if not hasattr(connection, 'execute_wrapper'):
        yield None
        return
    run = VerificationRun(connection, tuple(connection.atomic_blocks), current_store())
    token = _CURRENT_RUN.set(run)
    try:
        with connection.execute_wrapper(run.invalidate_on_write):
            yield run
    finally:
        _CURRENT_RUN.reset(token)


def with_verification_scope(func):
    from functools import wraps

    @wraps(func)
    def wrapper(*args, **kwargs):
        with verification_scope():
            return func(*args, **kwargs)
    return wrapper
