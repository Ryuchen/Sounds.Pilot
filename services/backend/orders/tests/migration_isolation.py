"""Run historical migrations on an isolated MySQL database without rewinding the suite DB."""

from copy import deepcopy

from django.core.management.color import no_style
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.executor import MigrationExecutor

_INITIALIZED_DBS = set()


class IsolatedMigrationDatabaseMixin:
    def run(self, result=None):
        from unittest import TestResult

        from django.conf import settings

        if not getattr(settings, 'RUN_HISTORICAL_MIGRATION_TESTS', False):
            target = result if result is not None else TestResult()
            target.startTest(self)
            try:
                target.addSkip(self, ('历史迁移重放测试只在开启 RUN_HISTORICAL_MIGRATION_TESTS 的迁移配置档执行',))
            finally:
                target.stopTest(self)
            return target
        return super().run(result)

    def setUp(self):
        super().setUp()
        original = connections[DEFAULT_DB_ALIAS]
        if original.vendor != 'mysql':
            raise RuntimeError('历史迁移测试统一在隔离 MySQL 数据库执行')
        mig_name = f"{original.settings_dict['NAME']}_mig"[:64]
        config = deepcopy(original.settings_dict)
        config['NAME'] = mig_name
        if isinstance(config.get('TEST'), dict):
            config['TEST']['NAME'] = mig_name
        isolated = type(original)(config, DEFAULT_DB_ALIAS)

        def restore_database():
            setattr(connections._connections, DEFAULT_DB_ALIAS, original)
            isolated.close()

        self.addCleanup(restore_database)
        with original.cursor() as cursor:
            cursor.execute(f'CREATE DATABASE IF NOT EXISTS `{mig_name}` CHARACTER SET utf8mb4')
        setattr(connections._connections, DEFAULT_DB_ALIAS, isolated)

        key = (mig_name, config.get('HOST'), str(config.get('PORT')))
        executor = MigrationExecutor(isolated)
        if key not in _INITIALIZED_DBS:
            executor.migrate(executor.loader.graph.leaf_nodes())
            _INITIALIZED_DBS.add(key)
            return

        with isolated.cursor() as cursor:
            tables = isolated.introspection.table_names(cursor)
        if tables:
            statements = isolated.ops.sql_flush(no_style(), tables, reset_sequences=False)
            with isolated.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        executor.migrate(executor.loader.graph.leaf_nodes())
