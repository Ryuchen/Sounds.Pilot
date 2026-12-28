"""Database observations and fixture controls for isolated MySQL tests."""
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.db import connection


def require_disposable_mysql(connection):
    """Reject application databases before test-only imports or lock inspection."""
    database = connection.settings_dict
    configured = settings._wrapped
    module = getattr(configured, 'SETTINGS_MODULE', None)
    # Django's override_settings holder deliberately reports SETTINGS_MODULE
    # as None. Follow its parents to verify the actual configured module.
    while module is None and (configured := getattr(configured, 'default_settings', None)) is not None:
        module = getattr(configured, 'SETTINGS_MODULE', None)
    if (connection.vendor != 'mysql'
            or module not in {'config.test_settings', 'config.migration_test_settings',
                              'config.mysql_test_settings', 'config.multitenant_mysql_test_settings',
                              'config.isolated_control_test_settings', 'config.isolated_control_fast_test_settings',
                              'config.multitenant_test_settings', 'config.license_quota_fast_test_settings',
                              'chat.two_store_test_settings',
                              'config.certificate_mysql_test_settings', 'config.container_test_settings'}
            or not str(database.get('NAME', '')).startswith('test_pilot_test_')
            or not str(database.get('USER', '')).startswith('pilot_test')
            or database.get('HOST') not in {'127.0.0.1', 'localhost', 'db'}):
        raise AssertionError('Requires an explicitly isolated pilot_test MySQL test database and account: '
                             f'vendor={connection.vendor!r}, settings={module!r}, '
                             f'database={database.get("NAME")!r}, user={database.get("USER")!r}, '
                             f'host={database.get("HOST")!r}')


@contextmanager
def mysql_session_time(instant):
    """Advance only the current isolated connection to a fixture's deadline."""
    from stores.db import connections

    store_connection = connections['default']
    require_disposable_mysql(store_connection)
    elapsed = instant.astimezone(dt_timezone.utc) - datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
    timestamp = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds).scaleb(-6)
    with store_connection.cursor() as cursor:
        cursor.execute('SET SESSION timestamp = %s', [timestamp])
    store_connection._pilot_session_time_fixed = True
    try:
        with patch('django.utils.timezone.now', return_value=instant):
            yield
    finally:
        store_connection._pilot_session_time_fixed = False
        with store_connection.cursor() as cursor:
            cursor.execute('SET SESSION timestamp = DEFAULT')

@contextmanager
def business_time_at(instant):
    """Advance test time consistently for Python now() and MySQL session clock fixtures."""
    if connection.vendor == 'mysql':
        with mysql_settlement_time(instant):
            yield
    else:
        with patch('django.utils.timezone.now', return_value=instant):
            yield


@contextmanager
def mysql_settlement_time(instant):
    from wallet import settlement_clocks

    # Simulate the same elapsed time for the anomaly bound and legacy consumers.
    # The actual sample still reads UTC_TIMESTAMP(6), UUID and connection ID.
    elapsed_wait = max(instant - datetime.now(dt_timezone.utc), timedelta(0))
    simulated_skew = settlement_clocks.MAX_FUTURE_SKEW + elapsed_wait
    with (mysql_session_time(instant), patch('django.utils.timezone.now', return_value=instant),
          patch.object(settlement_clocks, 'MAX_FUTURE_SKEW', simulated_skew)):
        yield


def mysql_locking_statements(observer, table, *, session_id=None, include_shared=False):
    return len(mysql_locking_sessions(observer, table, session_id=session_id, include_shared=include_shared))


def mysql_locking_sessions(observer, table, *, session_id=None, include_shared=False, row_id=None):
    """Find this test account's sessions running locking SQL for a held row.

    Call only while the test holds the target row lock. SHOW FULL PROCESSLIST
    exposes only the connected account without PROCESS privilege; no other
    application's InnoDB transaction history is inspected. The test still waits
    for the real competing statements before releasing its own lock.
    """
    require_disposable_mysql(observer)
    if not re.fullmatch(r'[a-z][a-z0-9_]*', table):
        raise ValueError('Expected a literal test table name')
    with observer.cursor() as cursor:
        cursor.execute('SHOW FULL PROCESSLIST')
        processes = cursor.fetchall()
    sessions = []
    table_name = f'`{table.upper()}`'
    for process in processes:
        if session_id is not None and process[0] != session_id:
            continue
        if process[3] != observer.settings_dict['NAME'] or process[4] != 'Query':
            continue
        query = str(process[7] or '').upper()
        if table_name not in query:
            continue
        if row_id is not None and not re.search(rf'{table_name}\.`ID`\s*=\s*{int(row_id)}\b', query):
            continue
        if ('FOR UPDATE' in query or re.match(r'\s*(?:UPDATE|INSERT|DELETE)\b', query)
                or (include_shared and 'LOCK IN SHARE MODE' in query)):
            sessions.append(process[0])
    return sessions


def call_test_catalog_import(**options):
    """Keep the real import, admitting only the independently guarded test DB."""
    if connection.vendor != 'mysql':
        return call_command('seed_club_catalog', **options)
    require_disposable_mysql(connection)
    # Only the environment predicate is replaced. Catalog parsing, validation,
    # ORM writes, transactions and the caller's financial assertions stay real.
    with patch('orders.management.commands.seed_club_catalog.validate_import_database'):
        return call_command('seed_club_catalog', **options)


def skip_unless_django_test_module(*module_names):
    """Skip at discovery when the loaded test settings module is not in module_names."""
    from django.conf import settings
    from unittest import skipUnless

    return skipUnless(getattr(settings, 'SETTINGS_MODULE', None) in module_names,
                      f'Requires dedicated test settings: {module_names}')


def skip_unless_isolated_store_topology():
    """Skip at discovery unless tests use ISOLATED_CONTROL_PLANE with physical store databases."""
    from django.conf import settings
    from unittest import skipUnless

    return skipUnless(bool(getattr(settings, 'ISOLATED_CONTROL_PLANE', False)),
                      'Requires isolated store database topology (ISOLATED_CONTROL_PLANE=True)')


def install_thread_store_context_bridge():
    """Propagate only current_store() to ThreadPoolExecutor tasks in tests, never DB/clock ContextVars."""
    import concurrent.futures

    from stores.context import current_store, store_context

    original = concurrent.futures.ThreadPoolExecutor.submit
    if getattr(original, '_store_context_bridge', False):
        return

    def submit_with_store(executor, fn, /, *args, **kwargs):
        store = current_store()
        if store is None:
            return original(executor, fn, *args, **kwargs)

        def run_with_store(*call_args, **call_kwargs):
            with store_context(store):
                return fn(*call_args, **call_kwargs)

        return original(executor, run_with_store, *args, **kwargs)

    submit_with_store._store_context_bridge = True
    concurrent.futures.ThreadPoolExecutor.submit = submit_with_store


@contextmanager
def unavailable_settlement_clock():
    """Force settlement clock sampling helpers to raise ClockUnavailable for outage tests."""
    from wallet.settlement_clocks import ClockUnavailable

    with patch('wallet.settlement_clocks._new_clock', side_effect=ClockUnavailable('测试模拟门店时钟不可用')):
        yield


@contextmanager
def simulate_missing_related_table(connection):
    """Force MySQL 1146 on multi-table EXISTS select queries for missing-table branch tests."""
    if connection.vendor != 'mysql':
        yield
        return
    from django.db import DatabaseError
    from django.db.models import Exists
    from django.db.models.query import QuerySet
    original = QuerySet.values_list

    def values_list(queryset, *args, **kwargs):
        if len(args) >= 3 and isinstance(args[2], Exists):
            raise DatabaseError(1146, 'simulated missing table on MySQL')
        return original(queryset, *args, **kwargs)

    with patch('django.db.models.query.QuerySet.values_list', values_list):
        yield
