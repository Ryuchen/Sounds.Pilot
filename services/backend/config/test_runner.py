"""官方套件的门店上下文引导。

业务代码要求实体编号、媒体和令牌都有明确门店上下文。快速套件把 DRF 默认
测试 Host 绑定到部署固定的声浪入口，并在每个 Django 用例前确保控制库存在
该门店目录行；请求侧仍由中间件按 Host 自行解析门店。负路径用例用
``store_context(None)`` 显式退出上下文，不受引导影响。

``--parallel N`` 时每个 worker 进程使用独立的测试库克隆，由本模块的
worker 初始化与 RemoteTestRunner 注入同一门店引导；失败结果以纯字符串回传，
避免动态异常类或无 tblib 环境导致并行 pickle 崩溃。
"""
import unittest
import traceback

from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestResult, RemoteTestRunner
from django.test.runner import _init_worker as _django_init_worker
from django.utils import timezone

_PACKED_ERR = 'pilot-packed-err'
_SEED_SNAPSHOT = {}


def ensure_bootstrap_store():
    from stores.models import Store
    store, _ = Store.objects.using('default').get_or_create(
        slug='shenglang', defaults={'name': '声浪', 'entity_prefix': 'SL',
                                    'database_alias': 'default', 'status': Store.Status.ACTIVE,
                                    'initialized_at': timezone.now()})
    return store


def _topological_seed_models(models):
    remaining = list(models)
    ordered = []
    names = {m._meta.db_table for m in remaining}
    while remaining:
        progress = False
        for m in list(remaining):
            deps = {f.related_model._meta.db_table for f in m._meta.local_fields
                    if f.is_relation and f.related_model is not None and f.related_model._meta.db_table in names}
            placed = {x._meta.db_table for x in ordered}
            if deps <= placed:
                ordered.append(m)
                remaining.remove(m)
                progress = True
        if not progress:
            ordered.extend(remaining)
            break
    return ordered


def _capture_seed_snapshot():
    from django.apps import apps
    from django.db import connections
    skip_tables = {'django_migrations', 'django_content_type', 'auth_permission'}
    snapshot = {}
    for alias in connections:
        conn = connections[alias]
        try:
            if not str(conn.settings_dict.get('NAME', '')).startswith('test_'):
                continue
            with conn.cursor() as cursor:
                existing = set(conn.introspection.table_names(cursor))
        except Exception:
            continue
        models = [m for m in apps.get_models()
                  if m._meta.managed and not m._meta.proxy and not m._meta.auto_created
                  and m._meta.db_table in existing and m._meta.db_table not in skip_tables]
        entries = []
        for model in _topological_seed_models(models):
            rows = list(model._base_manager.using(alias).values()[:501])
            if rows and len(rows) <= 500:
                entries.append((model, rows))
        snapshot[alias] = entries
    return snapshot


def _restore_seed_rows(db_names):
    from django.db import connections, transaction as db_transaction
    for alias in db_names:
        if alias not in _SEED_SNAPSHOT or alias not in connections:
            continue
        conn = connections[alias]
        entries = _SEED_SNAPSHOT[alias]
        with db_transaction.atomic(using=conn.alias):
            with conn.cursor() as cursor:
                for model, _ in reversed(entries):
                    cursor.execute(f'DELETE FROM {conn.ops.quote_name(model._meta.db_table)}')
            for model, rows in entries:
                objs = [model(**row) for row in rows]
                model._base_manager.using(conn.alias).bulk_create(objs, batch_size=500)


def install_store_bootstrap_hooks():
    from django.test import SimpleTestCase, TestCase, TransactionTestCase
    from django.db.backends.base.base import BaseDatabaseWrapper
    from common.mysql_test_support import install_thread_store_context_bridge
    from rest_framework.views import APIView
    if not getattr(APIView.dispatch, '_api_verification_scope_patched', False):
        from orders.verification_cache import verification_scope
        _orig_api_dispatch = APIView.dispatch

        def _api_dispatch_with_verification_scope(self, request, *args, **kwargs):
            with verification_scope():
                return _orig_api_dispatch(self, request, *args, **kwargs)
        _api_dispatch_with_verification_scope._api_verification_scope_patched = True
        APIView.dispatch = _api_dispatch_with_verification_scope

    if not getattr(BaseDatabaseWrapper.close_if_unusable_or_obsolete, '_test_atomic_close_guard', False):
        _orig_close_if = BaseDatabaseWrapper.close_if_unusable_or_obsolete

        def _close_if_outside_atomic(self):
            if self.in_atomic_block:
                return
            return _orig_close_if(self)
        _close_if_outside_atomic._test_atomic_close_guard = True
        BaseDatabaseWrapper.close_if_unusable_or_obsolete = _close_if_outside_atomic
    from common.test_legacy_bridge import install_api_view_bridge
    install_api_view_bridge()
    install_thread_store_context_bridge()
    for cls in (SimpleTestCase, TestCase):
        if getattr(cls._pre_setup, '_store_bootstrap', False):
            continue
        original = cls._pre_setup.__func__

        def _pre_setup_with_store(cls, _original=original):
            if getattr(cls, '_store_bootstrap_running', False):
                return _original(cls)
            cls._store_bootstrap_running = True
            try:
                _original(cls)
                if getattr(cls, 'databases', None):
                    from stores.context import current_store, store_context
                    store = ensure_bootstrap_store()
                    current = current_store()
                    if current is None or current.pk != store.pk or current.database_alias != store.database_alias:
                        cls.enterClassContext(store_context(store))
            finally:
                cls._store_bootstrap_running = False

        _pre_setup_with_store._store_bootstrap = True
        cls._pre_setup = classmethod(_pre_setup_with_store)

    if not getattr(TransactionTestCase._reset_sequences, '_fast_mysql_reset_patched', False):
        _orig_reset_sequences = TransactionTestCase._reset_sequences

        @staticmethod
        def _reset_sequences_fast(db_name):
            from django.db import connections
            conn = connections[db_name]
            if conn.vendor != 'mysql' or not conn.features.supports_sequence_reset:
                return _orig_reset_sequences(db_name)
            from django.apps import apps
            pk_columns = {m._meta.db_table: m._meta.pk.column for m in apps.get_models()
                          if m._meta.managed and m._meta.pk is not None}
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT TABLE_NAME, AUTO_INCREMENT FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA = DATABASE() AND AUTO_INCREMENT IS NOT NULL AND TABLE_TYPE = 'BASE TABLE'"
                )
                for table, auto_inc in cursor.fetchall():
                    if auto_inc == 1 or table not in pk_columns:
                        continue
                    cursor.execute(f'SELECT MAX({conn.ops.quote_name(pk_columns[table])}) FROM {conn.ops.quote_name(table)}')
                    target = (cursor.fetchone()[0] or 0) + 1
                    if auto_inc != target:
                        cursor.execute(f'ALTER TABLE {conn.ops.quote_name(table)} AUTO_INCREMENT = 1')
        _reset_sequences_fast._fast_mysql_reset_patched = True
        TransactionTestCase._reset_sequences = staticmethod(_reset_sequences_fast)

    if not getattr(TransactionTestCase._fixture_teardown, '_seed_restore_patched', False):
        original_teardown = TransactionTestCase._fixture_teardown

        def _fixture_teardown_with_seed_restore(self):
            try:
                return original_teardown(self)
            finally:
                if _SEED_SNAPSHOT:
                    _restore_seed_rows(self._databases_names(include_mirrors=False))

        _fixture_teardown_with_seed_restore._seed_restore_patched = True
        TransactionTestCase._fixture_teardown = _fixture_teardown_with_seed_restore


def _pack_err(err):
    if err is None:
        return None
    exc_type, exc, _ = err
    tb_text = ''.join(traceback.format_exception(*err))
    label = f'{getattr(exc_type, "__module__", "")}.{getattr(exc_type, "__qualname__", exc_type)}'
    return (_PACKED_ERR, label, str(exc), tb_text)


class PackableRemoteTestResult(RemoteTestResult):
    def addError(self, test, err):
        super().addError(test, _pack_err(err))

    def addFailure(self, test, err):
        super().addFailure(test, _pack_err(err))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, _pack_err(err) if err is not None else None)

    def check_subtest_picklable(self, test, subtest):
        return None

    def addSubTest(self, test, subtest, err):
        if err is None:
            return
        is_failure = issubclass(err[0], getattr(test, 'failureException', AssertionError))
        packed = _pack_err(err)
        self.events.append(('addFailure' if is_failure else 'addError', self.test_index, packed))


def _reset_dirty_connections():
    from django.db import connections
    for conn in connections.all():
        if conn.needs_rollback or conn.in_atomic_block or conn.closed_in_transaction:
            try:
                conn.close()
            except Exception:
                pass
            if conn.connection is not None:
                try:
                    conn._close()
                except Exception:
                    pass
            conn.connection = None
            conn.in_atomic_block = False
            conn.atomic_blocks = []
            conn.needs_rollback = False
            conn.closed_in_transaction = False
            conn.run_on_commit = []





class StoreWorkerRemoteTestRunner(RemoteTestRunner):
    resultclass = PackableRemoteTestResult

    def run(self, test):
        from stores.context import store_context
        _reset_dirty_connections()
        try:
            store = ensure_bootstrap_store()
            with store_context(store):
                return super().run(test)
        finally:
            _reset_dirty_connections()


def _store_parallel_init_worker(*args, **kwargs):
    _django_init_worker(*args, **kwargs)
    install_store_bootstrap_hooks()


class StoreParallelTestSuite(ParallelTestSuite):
    init_worker = _store_parallel_init_worker
    runner_class = StoreWorkerRemoteTestRunner


class StoreTextTestResult(unittest.TextTestResult):
    def _exc_info_to_string(self, err, test):
        if isinstance(err, tuple) and len(err) == 4 and err[0] == _PACKED_ERR:
            return err[3]
        return super()._exc_info_to_string(err, test)


class _SingleWriteWriteln:
    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, attr):
        if attr == 'stream':
            raise AttributeError(attr)
        return getattr(self.stream, attr)

    def write(self, arg):
        return self.stream.write(arg)

    def writeln(self, arg=None):
        self.stream.write(f'{arg}\n' if arg else '\n')


class StoreTextTestRunner(unittest.TextTestRunner):
    resultclass = StoreTextTestResult

    def __init__(self, stream=None, **kwargs):
        super().__init__(stream=stream, **kwargs)
        self.stream = _SingleWriteWriteln(self.stream.stream)


class StoreContextRunner(DiscoverRunner):
    parallel_test_suite = StoreParallelTestSuite
    test_runner = StoreTextTestRunner

    def build_suite(self, test_labels=None, **kwargs):
        parallel = self.parallel
        if not parallel or parallel <= 1:
            return super().build_suite(test_labels, **kwargs)
        self.parallel = 0
        try:
            suite = super().build_suite(test_labels, **kwargs)
        finally:
            self.parallel = parallel
        all_tests = list(suite)
        chunk_size = max(2, min(4, len(all_tests) // (parallel * 40)))
        subsuites, current, current_cls = [], [], None
        for test in all_tests:
            cls = type(test)
            if current and (len(current) >= chunk_size or (cls is not current_cls and len(current) >= 2)):
                subsuites.append(self.test_suite(current))
                current = []
            current.append(test)
            current_cls = cls
        if current:
            subsuites.append(self.test_suite(current))
        self.parallel = min(parallel, len(subsuites))
        if self.parallel <= 1:
            return suite
        return self.parallel_test_suite(subsuites, self.parallel, self.failfast, self.debug_mode, self.buffer)

    def setup_databases(self, **kwargs):
        global _SEED_SNAPSHOT
        old_config = super().setup_databases(**kwargs)
        self._bootstrap_store = ensure_bootstrap_store() if old_config else None
        _SEED_SNAPSHOT = _capture_seed_snapshot() if old_config else {}
        return old_config

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        install_store_bootstrap_hooks()

    def run_suite(self, suite, **kwargs):
        from stores.context import store_context
        with store_context(self._bootstrap_store):
            return super().run_suite(suite, **kwargs)
