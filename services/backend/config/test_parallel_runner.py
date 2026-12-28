import io
import pickle
import sys
import threading
import unittest
from unittest.mock import patch

from django.test import SimpleTestCase

from config.test_runner import (
    PackableRemoteTestResult, StoreContextRunner, StoreParallelTestSuite,
    StoreTextTestResult, _pack_err,
)


def make_result():
    return StoreTextTestResult(io.StringIO(), True, 0)


class ParallelRunnerSupportTests(SimpleTestCase):
    def test_pack_err_keeps_traceback_and_drops_unpicklable_exception_attrs(self):
        class LocalDynamicError(Exception):
            pass

        exc = LocalDynamicError('boom')
        exc.lock = threading.Lock()
        try:
            raise exc
        except LocalDynamicError:
            err = sys.exc_info()

        case = unittest.FunctionTestCase(None)
        packed = _pack_err(err)
        self.assertEqual(pickle.loads(pickle.dumps(packed)), packed)
        text = make_result()._exc_info_to_string(packed, case)
        self.assertIn('Traceback (most recent call last):', text)
        self.assertIn('LocalDynamicError: boom', text)

    def test_store_text_result_passes_normal_errors_to_default_formatter(self):
        case = unittest.FunctionTestCase(None)
        try:
            int('not-a-number')
        except ValueError:
            err = sys.exc_info()
        text = make_result()._exc_info_to_string(err, case)
        self.assertIn('ValueError:', text)

    def test_remote_result_events_are_picklable_without_tblib(self):
        result = PackableRemoteTestResult()
        case = unittest.FunctionTestCase(None)
        try:
            raise RuntimeError('worker failure')
        except RuntimeError:
            result.addError(case, sys.exc_info())
        payload = pickle.loads(pickle.dumps(result.events))
        self.assertEqual(payload[0][0], 'addError')
        self.assertIsInstance(payload[0][2], tuple)
        self.assertEqual(len(payload[0][2]), 4)

    def test_store_context_runner_uses_store_aware_parallel_hooks(self):
        runner = StoreContextRunner(verbosity=0)
        self.assertIs(runner.parallel_test_suite, StoreParallelTestSuite)
        self.assertIs(StoreParallelTestSuite.runner_class.resultclass, PackableRemoteTestResult)
        self.assertTrue(callable(StoreParallelTestSuite.init_worker))

    def test_status_line_is_written_in_single_stream_write(self):
        calls = []

        class Stream:
            def write(self, value):
                calls.append(value)

            def flush(self):
                pass

        from config.test_runner import StoreTextTestRunner
        runner = StoreTextTestRunner(stream=Stream(), verbosity=2)
        case = unittest.FunctionTestCase(lambda: None)
        result = runner.resultclass(runner.stream, False, 2)
        result.addSuccess(case)
        self.assertEqual(calls[-1], 'ok\n')

    def test_parallel_build_suite_splits_large_class_without_losing_tests(self):
        from unittest.mock import patch as mock_patch
        cases = []
        for i in range(60):
            name = f'test_chunk_item_{i:03d}'
            cls = type('ChunkTestCase', (unittest.TestCase,), {name: lambda self: None})
            cases.append(cls(name))
        runner = StoreContextRunner(verbosity=0, parallel=8)
        with mock_patch('config.test_runner.DiscoverRunner.build_suite', return_value=unittest.TestSuite(cases)):
            suite = runner.build_suite([])
        self.assertIsInstance(suite, StoreParallelTestSuite)
        self.assertEqual(runner.parallel, 8)
        self.assertGreater(len(suite.subsuites), 8)
        names = [t._testMethodName for sub in suite.subsuites for t in sub]
        self.assertEqual(len(names), 60)
        self.assertEqual(len(set(names)), 60)

    def test_parallel_worker_init_runs_store_hook_installation(self):
        import config.test_runner as mod
        with patch.object(mod, '_django_init_worker') as base_init, \
                patch.object(mod, 'install_store_bootstrap_hooks') as install_hooks:
            mod._store_parallel_init_worker('counter', 'settings')
            base_init.assert_called_once_with('counter', 'settings')
            install_hooks.assert_called_once_with()
