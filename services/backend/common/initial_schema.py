"""首版压平迁移专用的批量 schema 操作。

每个 app 的初始建表与循环外键补列各合并为一个迁移操作，避免 Django 默认逐操作
访问 ``project_state.apps`` 造成每次操作重渲染全量模型类（实测单次约 0.33s）。
行为与逐个执行 ``CreateModel`` / ``AddField`` 完全一致。
"""

from django.db.migrations.operations.base import Operation
from django.db.models import GeneratedField
from django.db.migrations.state import ModelState


class BulkCreateModels(Operation):
    reversible = False

    def __init__(self, items):
        self.items = list(items)

    def deconstruct(self):
        return (self.__class__.__name__, [self.items], {})

    def state_forwards(self, app_label, state):
        for name, fields, options, bases, managers in self.items:
            state.add_model(
                ModelState(app_label, name, list(fields), dict(options), tuple(bases), list(managers))
            )
        state.clear_delayed_apps_cache()

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        alias = schema_editor.connection.alias
        apps_registry = to_state.apps
        for name, _fields, _options, _bases, _managers in self.items:
            model = apps_registry.get_model(app_label, name)
            if not self.allow_migrate_model(alias, model):
                continue
            schema_editor.create_model(model)
            to_model_state = to_state.models[app_label, model._meta.model_name]
            if index_together := to_model_state.options.get('index_together'):
                schema_editor.alter_index_together(model, set(), index_together)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise NotImplementedError('Initial squashed schema operations are not reversible')


class BulkFinalizeSchema(Operation):
    """补入循环外键列及依赖这些列的约束和索引（每个 app 合并为一个操作）。"""

    reversible = False

    def __init__(self, items, constraints=(), indexes=()):
        self.items = list(items)
        self.constraints = list(constraints)
        self.indexes = list(indexes)

    def deconstruct(self):
        kwargs = {'items': self.items}
        if self.constraints:
            kwargs['constraints'] = self.constraints
        if self.indexes:
            kwargs['indexes'] = self.indexes
        return (self.__class__.__name__, [], kwargs)

    def state_forwards(self, app_label, state):
        for model_name, name, field in self.items:
            state.add_field(app_label, model_name.lower(), name, field, True)
        for model_name, constraint in self.constraints:
            state.add_constraint(app_label, model_name.lower(), constraint)
        for model_name, index in self.indexes:
            state.add_index(app_label, model_name.lower(), index)
        state.clear_delayed_apps_cache()

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        alias = schema_editor.connection.alias
        to_registry = to_state.apps
        from_registry = from_state.apps
        ordered_items = sorted(self.items, key=lambda item: isinstance(item[2], GeneratedField))
        for model_name, name, _field in ordered_items:
            to_model = to_registry.get_model(app_label, model_name)
            if not self.allow_migrate_model(alias, to_model):
                continue
            from_model = from_registry.get_model(app_label, model_name)
            schema_editor.add_field(from_model, to_model._meta.get_field(name))
        for model_name, constraint in self.constraints:
            model = to_registry.get_model(app_label, model_name)
            if self.allow_migrate_model(alias, model):
                schema_editor.add_constraint(model, constraint)
        for model_name, index in self.indexes:
            model = to_registry.get_model(app_label, model_name)
            if self.allow_migrate_model(alias, model):
                schema_editor.add_index(model, index)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise NotImplementedError('Initial squashed schema operations are not reversible')
