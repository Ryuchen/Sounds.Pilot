"""Regression cases for the Pilot local cache maintenance command."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / 'deploy/clean-build-cache.py'
spec = importlib.util.spec_from_file_location('pilot_cache', path)
cache = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cache)


class CacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.modules = self.root / 'fronted/admin/node_modules'
        self.vite = self.modules / '.vite'
        self.vite.mkdir(parents=True)
        self.dep = self.vite / 'old'
        self.dep.write_text('cache')
        self.past = time.time() - 9 * 86400
        self.age(self.dep, self.vite)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(cache, 'ROOT', self.root))

    def age(self, *files):
        for file in files:
            os.utime(file, (self.past, self.past))

    def test_preview_and_apply_only_expired_cache(self):
        package = self.modules / 'vite'
        package.mkdir()
        recent = self.modules / '.vite-temp'
        recent.mkdir()
        cache.clean_vite(self.modules, False)
        self.assertTrue(self.dep.exists())
        cache.clean_vite(self.modules, True)
        cache.clean_vite(self.modules, True)
        self.assertFalse(self.vite.exists())
        self.assertTrue(package.exists() and recent.exists())

    def test_recent_nested_file_keeps_cache(self):
        self.dep.touch()
        self.age(self.vite)
        cache.clean_vite(self.modules, True)
        self.assertTrue(self.dep.exists())

    def test_skip_symlinks(self):
        target = self.root / 'outside'
        target.write_text('keep')
        (self.vite / 'link').symlink_to(target)
        self.age(self.vite)
        cache.clean_vite(self.modules, True)
        self.assertTrue(self.dep.exists())
        self.assertEqual(target.read_text(), 'keep')

    def test_running_vite_keeps_host_cache(self):
        with patch.object(cache, 'run', return_value='node fronted/node_modules/.bin/vite'):
            cache.local_caches(True)
        self.assertTrue(self.dep.exists())

    def test_live_volume_is_not_mounted_for_cleanup(self):
        name = 'pilot-docker-local_admin_modules'
        attrs = [{'Driver': 'local', 'Labels': {'com.docker.compose.project': cache.PROJECT,
                                               'com.docker.compose.volume': 'admin_modules'}}]
        with patch.object(cache, 'docker', side_effect=[name, json.dumps(attrs), 'live-id']) as docker:
            cache.volume_caches(True)
        self.assertFalse(any(c.args[0] == 'run' for c in docker.call_args_list))

    def test_foreign_volume_is_refused(self):
        name = 'pilot-docker-local_admin_modules'
        attrs = [{'Driver': 'local', 'Labels': {'com.docker.compose.project': cache.PROJECT,
                                               'com.docker.compose.volume': 'media'}}]
        with patch.object(cache, 'docker', side_effect=[name, json.dumps(attrs)]):
            with self.assertRaises(ValueError):
                cache.volume_caches(True)
