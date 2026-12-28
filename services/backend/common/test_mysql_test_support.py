from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from common.mysql_test_support import (
    install_thread_store_context_bridge,
    skip_unless_django_test_module,
    skip_unless_isolated_store_topology,
)


class TopologyGuardDecoratorTests(SimpleTestCase):
    def test_django_test_module_guard_skips_other_modules_only(self):
        with override_settings(SETTINGS_MODULE='config.test_settings'):
            dec = skip_unless_django_test_module('config.ordinary_followup_mysql_test_settings')
            self.assertTrue(getattr(dec(type('_CaseA', (), {})), '__unittest_skip__', False))
        with override_settings(SETTINGS_MODULE='config.ordinary_followup_mysql_test_settings'):
            dec = skip_unless_django_test_module('config.ordinary_followup_mysql_test_settings')
            self.assertFalse(getattr(dec(type('_CaseB', (), {})), '__unittest_skip__', False))

    def test_isolated_store_topology_guard_follows_flag(self):
        with override_settings(ISOLATED_CONTROL_PLANE=False):
            self.assertTrue(getattr(skip_unless_isolated_store_topology()(type('_CaseC', (), {})), '__unittest_skip__', False))
        with override_settings(ISOLATED_CONTROL_PLANE=True):
            self.assertFalse(getattr(skip_unless_isolated_store_topology()(type('_CaseD', (), {})), '__unittest_skip__', False))


class ThreadStoreContextBridgeTests(SimpleTestCase):
    def test_propagates_only_store_context_and_restores_on_exit(self):
        from stores.context import current_store, store_context

        store = SimpleNamespace(pk=1, slug='shenglang', database_alias='default')
        original_submit = ThreadPoolExecutor.submit
        self.addCleanup(setattr, ThreadPoolExecutor, 'submit', original_submit)
        install_thread_store_context_bridge()

        with store_context(None):
            with store_context(store):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    seen = pool.submit(lambda: current_store()).result()
            self.assertIs(seen, store)
            self.assertIsNone(current_store())
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertIsNone(pool.submit(lambda: current_store()).result())
