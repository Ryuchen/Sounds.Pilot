"""Protect the scanner's production/test boundary and both dependency limits."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_backend_layering as guard
import check_canonical_digests
import check_canonical_envelope


class LayeringTests(unittest.TestCase):
    def test_imported_suffix_module_counts_without_test_fixtures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for app in ('orders', 'wallet', 'users'):
                (root / app).mkdir()
                (root / app / '__init__.py').touch()
            for name in ('test_views.py', 'tests/helpers.py', 'conftest.py', 'migrations/0001.py'):
                path = root / 'orders' / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('import users\n')
            module = root / 'orders' / 'imported_test.py'
            for scanner in (guard, check_canonical_digests, check_canonical_envelope):
                with self.subTest(scanner=scanner.__name__):
                    self.assertFalse(scanner.is_test_file(module))
                    self.assertTrue(scanner.is_test_file(module.with_name('test_views.py')))
            module.write_text('import wallet\ndef check():\n    import wallet\n')
            baseline = root / 'baseline.json'
            with (patch.object(guard, 'BACKEND', root), patch.object(guard, 'BASELINE', baseline),
                  contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())):
                current = guard.measure()
                self.assertEqual(current['top'], {'orders->wallet': 1})
                self.assertEqual(current['lazy'], {'orders->wallet': 1})
                baseline.write_text(json.dumps(current))
                self.assertEqual(guard.check(current), 0)
                for extra in ('import users\n', '    import wallet\n'):
                    with self.subTest(extra=extra):
                        module.write_text('import wallet\ndef check():\n    import wallet\n' + extra)
                        self.assertEqual(guard.check(guard.measure()), 1)
