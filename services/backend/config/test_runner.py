"""官方套件的门店上下文引导。

业务代码要求实体编号、媒体和令牌都有明确门店上下文。快速套件把 DRF 默认
测试 Host 绑定到部署固定的声浪入口，并在每个 Django 用例前确保控制库存在
该门店目录行；请求侧仍由中间件按 Host 自行解析门店。负路径用例用
``store_context(None)`` 显式退出上下文，不受引导影响。

``--parallel N`` 时每个 worker 进程使用独立的内存测试库克隆，由本模块的
worker 初始化与 RemoteTestRunner 注入同一门店引导；失败结果以纯字符串回传，
避免动态异常类或无 tblib 环境导致并行 pickle 崩溃。
"""
import unittest
import traceback

from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestResult, RemoteTestRunner
from django.test.runner import _init_worker as _django_init_worker
from django.utils import timezone

_PACKED_ERR = 'pilot-packed-err'


def ensure_bootstrap_store():
    from stores.models import Store
    store, _ = Store.objects.using('default').get_or_create(
        slug='shenglang', defaults={'name': '声浪', 'entity_prefix': 'SL',
                                    'database_alias': 'default', 'status': Store.Status.ACTIVE,
                                    'initialized_at': timezone.now()})
    return store


def install_store_bootstrap_hooks():
    from django.test import SimpleTestCase, TestCase
    for cls in (SimpleTestCase, TestCase):
        if getattr(cls._pre_setup, '_store_bootstrap', False):
            continue
        original = cls._pre_setup.__func__

        def _pre_setup_with_store(cls, _original=original):
            if getattr(cls, 'databases', None):
                from stores.context import current_store, store_context
                store = ensure_bootstrap_store()
                current = current_store()
                if current is not None and current.slug == store.slug and current.pk != store.pk:
                    cls.enterClassContext(store_context(store))
            _original(cls)

        _pre_setup_with_store._store_bootstrap = True
        cls._pre_setup = classmethod(_pre_setup_with_store)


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


class StoreWorkerRemoteTestRunner(RemoteTestRunner):
    resultclass = PackableRemoteTestResult

    def run(self, test):
        from django.db import connection
        has_store_table = getattr(self, '_has_store_table', None)
        if has_store_table is None:
            has_store_table = self._has_store_table = (
                'stores_store' in connection.introspection.table_names()
            )
        if not has_store_table:
            return super().run(test)
        from stores.context import store_context
        store = ensure_bootstrap_store()
        with store_context(store):
            return super().run(test)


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
        chunk_size = max(8, min(32, len(all_tests) // (parallel * 8)))
        subsuites, current, current_cls = [], [], None
        for test in all_tests:
            cls = type(test)
            if current and (len(current) >= chunk_size or (cls is not current_cls and len(current) >= 4)):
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
        old_config = super().setup_databases(**kwargs)
        self._bootstrap_store = ensure_bootstrap_store() if old_config else None
        return old_config

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        install_store_bootstrap_hooks()

    def run_suite(self, suite, **kwargs):
        from stores.context import store_context
        with store_context(self._bootstrap_store):
            return super().run_suite(suite, **kwargs)
