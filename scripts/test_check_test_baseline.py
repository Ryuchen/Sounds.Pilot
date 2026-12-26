"""Regression tests for the CI gate, independent of the application database."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_test_baseline as guard


class BaselineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / 'suite.log'

    def check(self, text, code):
        self.log.write_text(text)
        return guard.parse_failures(self.log, code)

    def test_completed_success(self):
        self.assertEqual(self.check('Found 2 test(s).\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n', 0), set())

    def test_subtests_are_counted_before_deduplication(self):
        log = ('Found 1 test(s).\nFAIL: test_x (app.C.test_x) (store=1)\n'
               'ERROR: test_x (app.C.test_x) (store=2)\n'
               'Ran 1 test in 0.2s\n\nFAILED (failures=1, errors=1)\n')
        self.assertEqual(self.check(log, 1), {'app.C.test_x'})

    def test_parallel_worker_replayed_log_keeps_single_summary_and_verbose_ids(self):
        log = (
            'Found 3 test(s).\n'
            'test_a (app.C.test_a) ... ok\n'
            'test_b (app.C.test_b) ... skipped "mysql only"\n'
            'test_c (app.C.test_c) ... ERROR\n'
            '\n======================================================================\n'
            'ERROR: test_c (app.C.test_c)\n----------------------------------------------------------------------\n'
            'Traceback (most recent call last):\n'
            'RuntimeError: worker boom\n\n'
            'Ran 3 tests in 0.4s\n\nFAILED (errors=1, skipped=1)\n'
            "Destroying test database for alias 'default'...\n"
        )
        self.assertEqual(self.check(log, 1), {'app.C.test_c'})
        self.assertEqual(guard.verbose_results(log), {
            'app.C.test_a': 'ok', 'app.C.test_b': 'skipped', 'app.C.test_c': 'ERROR',
        })

    def test_incomplete_or_inconsistent_runs_block_ci(self):
        success = 'Found 1 test(s).\nRan 1 test in 0.1s\n\nOK\n'
        for log, code in [
            ('', 0), ('Traceback (most recent call last):\n', 1), (success, 137),
            (success + 'Traceback (most recent call last):\n', 1),
            (success + success, 0), (success.replace('Found 1', 'Found 2'), 0),
            (success.replace('OK', 'OK (skipped=1)'), 0),
            (success.replace('OK', 'FAILED (errors=1)'), 1),
            (success.replace('1 test', '0 tests'), 0),
        ]:
            with self.subTest(log=log, code=code), self.assertRaises(ValueError):
                self.check(log, code)

    def test_only_known_failures_can_pass(self):
        known = 'known.C.test_x'
        baseline = self.log.with_name('baseline.txt')
        baseline.write_text(known + '\n')
        for name, result in [(known, 0), ('new.C.test_regression', 1)]:
            self.log.write_text(f'Found 1 test(s).\nFAIL: test_x ({name})\n'
                                'Ran 1 test in 0.1s\n\nFAILED (failures=1)\n')
            args = ['guard', '--log', str(self.log), '--exit-code', '1']
            with patch.object(guard, 'BASELINE', baseline), contextlib.redirect_stdout(io.StringIO()):
                with patch('sys.argv', args):
                    self.assertEqual(guard.main(), result)
                with patch('sys.argv', [*args, '--write-baseline']):
                    self.assertEqual(guard.main(), result)
                self.assertEqual(baseline.read_text(), known + '\n')

    def test_write_needs_complete_inventory_and_confirmed_pass(self):
        names = {'app.C.test_ok', 'app.C.test_skip', 'app.C.test_open'}
        baseline = self.log.with_name('baseline.txt')
        confirmed = self.log.with_name('confirmed.txt')
        original = ''.join(name + '\n' for name in sorted(names))
        baseline.write_text(original)
        self.log.write_text(
            "Found 3 test(s).\ntest_ok (app.C.test_ok) ... ok\n"
            "test_skip (app.C.test_skip) ... skipped 'requires MySQL'\n"
            "test_open (app.C.test_open) ... ok\nRan 3 tests in 0.1s\n\nOK (skipped=1)\n")
        args = ['guard', '--log', str(self.log), '--exit-code', '0', '--write-baseline']
        with (patch.object(guard, 'BASELINE', baseline),
              contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())):
            with patch('sys.argv', args):
                self.assertEqual(guard.main(), 2)
            for inventory, name in [(names | {'app.C.test_missing'}, 'app.C.test_ok'),
                                    (names, 'app.C.test_skip'), (names, 'app.C.test_external')]:
                confirmed.write_text(name)
                with (patch.object(guard, 'discover_sqlite_ids', return_value=inventory),
                      patch('sys.argv', [*args, '--fixed-ids', str(confirmed)])):
                    self.assertEqual(guard.main(), 2)
                    self.assertEqual(baseline.read_text(), original)
            confirmed.write_text('app.C.test_ok')
            with (patch.object(guard, 'discover_sqlite_ids', return_value=names),
                  patch('sys.argv', [*args, '--fixed-ids', str(confirmed)])):
                self.assertEqual(guard.main(), 0)
                self.assertEqual(set(baseline.read_text().split()), names - {'app.C.test_ok'})

    def test_mysql_proof_removes_only_sqlite_skipped_and_mysql_ok_entries(self):
        original = {'app.C.test_ok', 'app.C.test_skip', 'app.C.test_unknown'}
        baseline = self.log.with_name('baseline.txt')
        confirmed = self.log.with_name('confirmed.txt')
        mysql_log = self.log.with_name('mysql.log')
        self.log.write_text(
            "Found 3 test(s).\ntest_ok (app.C.test_ok) ... ok\n"
            "test_skip (app.C.test_skip) ... skipped 'requires MySQL'\n"
            "test_unknown (app.C.test_unknown) ... \n"
            "Ran 3 tests in 0.2s\n\nOK (skipped=1)\n")
        mysql_ok_text = (
            'Found 1 test(s).\ntest_skip (app.C.test_skip) ... ok\n'
            'Ran 1 test in 0.1s\n\nOK\n')
        mysql_ok = ['--mysql-verified-log', str(mysql_log), '--mysql-verified-exit-code', '0']

        def run(ids, extra):
            baseline.write_text(''.join(f'{n}\n' for n in sorted(original)))
            confirmed.write_text(''.join(f'{n}\n' for n in ids))
            args = ['guard', '--log', str(self.log), '--exit-code', '0', '--write-baseline',
                    '--fixed-ids', str(confirmed), *extra]
            with (patch.object(guard, 'BASELINE', baseline),
                  patch.object(guard, 'discover_sqlite_ids', return_value=set(original)),
                  contextlib.redirect_stderr(io.StringIO()),
                  contextlib.redirect_stdout(io.StringIO()), patch('sys.argv', args)):
                return guard.main()

        mysql_log.write_text(mysql_ok_text)
        # Non-skipped unresolved (unknown) and out-of-baseline items are refused even with MySQL proof.
        self.assertEqual(run({'app.C.test_unknown'}, mysql_ok), 2)
        self.assertEqual(run({'app.C.test_external'}, mysql_ok), 2)
        # MySQL log skipped / missing entry / exit-code mismatch / missing exit code are refused.
        for mtext, extra in [
            ('Found 1 test(s).\ntest_skip (app.C.test_skip) ... skipped\nRan 1 test in 0.1s\n\nOK (skipped=1)\n', mysql_ok),
            ('Found 1 test(s).\nRan 1 test in 0.1s\n\nOK\n', mysql_ok),
            (mysql_ok_text, ['--mysql-verified-log', str(mysql_log), '--mysql-verified-exit-code', '1']),
            (mysql_ok_text, ['--mysql-verified-log', str(mysql_log)]),
        ]:
            mysql_log.write_text(mtext)
            self.assertEqual(run({'app.C.test_skip'}, extra), 2)

        # Valid MySQL ok proof removes only the SQLite-skipped entry.
        mysql_log.write_text(mysql_ok_text)
        self.assertEqual(run({'app.C.test_skip'}, mysql_ok), 0)
        self.assertEqual(set(baseline.read_text().split()), original - {'app.C.test_skip'})

    def test_verbose_results_distinguish_subtests_and_repeated_methods(self):
        log = ('test_x (app.C.test_x) ... \n  test_x (app.C.test_x) (store=1) ... FAIL\n'
               'test_x (app.C.test_x) ... FAIL\ntest_y (app.C.test_y)\n说明 ... 日志\nok\n')
        rows = guard.verbose_results(log)
        self.assertNotEqual(rows['app.C.test_x'], 'ok')
        self.assertEqual(rows['app.C.test_y'], 'ok')
        with self.assertRaises(ValueError):
            guard.verbose_results(log + 'test_y (app.C.test_y) ... ok\n')


if __name__ == '__main__':
    unittest.main()
