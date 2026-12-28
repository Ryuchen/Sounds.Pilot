from django.test import SimpleTestCase

from common.mysql_test_domain import is_isolated_mysql_test_db


def mysql_cfg(**overrides):
    base = {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': 'test_pilot_test_release',
        'USER': 'pilot_test',
        'HOST': '127.0.0.1',
    }
    base.update(overrides)
    return base


class MysqlTestDomainTests(SimpleTestCase):
    def test_accepts_disposable_test_schemas_and_worker_clones(self):
        self.assertTrue(is_isolated_mysql_test_db(mysql_cfg()))
        self.assertTrue(is_isolated_mysql_test_db(mysql_cfg(NAME='test_pilot_test_probe_store_a_1', USER='pilot_test_docker', HOST='db')))
        self.assertTrue(is_isolated_mysql_test_db(mysql_cfg(HOST='localhost')))

    def test_rejects_dev_schemas_non_test_user_and_remote_hosts(self):
        for cfg in (
            mysql_cfg(NAME='pilot_test_docker_control'),
            mysql_cfg(NAME='pilot_test_docker_shenglang'),
            mysql_cfg(NAME='production_db'),
            mysql_cfg(NAME='test_other_prefix'),
            mysql_cfg(USER='root'),
            mysql_cfg(USER='pilot_dev'),
            mysql_cfg(HOST='10.0.0.8'),
            mysql_cfg(ENGINE='django.db.backends.sqlite3'),
        ):
            with self.subTest(cfg=cfg):
                self.assertFalse(is_isolated_mysql_test_db(cfg))
