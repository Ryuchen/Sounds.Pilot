"""Explicit primary-key alignment for cross-store isolation tests on MySQL."""

import threading
from contextlib import contextmanager
from functools import wraps
from unittest.mock import patch

from django.db import models

_BASE_PK = 100_000


def _make_save_base(original, state, lock):
    def save_base(instance, *args, **kwargs):
        pk_field = instance._meta.pk
        if (instance.pk is None and pk_field is not None
                and isinstance(pk_field, (models.IntegerField, models.BigIntegerField))
                and not instance._meta.auto_created and not instance._meta.proxy):
            alias = kwargs.get('using') or instance._state.db or 'default'
            store_key = alias
            table = instance._meta.db_table
            with lock:
                per_store = state.setdefault('per_store', {})
                idx_map = per_store.setdefault(store_key, {})
                n = idx_map.get(table, 0)
                candidate = _BASE_PK + n
                while True:
                    used_key = (alias, table, candidate)
                    if used_key in state['used']:
                        n += 1
                        candidate = _BASE_PK + n
                        continue
                    if used_key not in state['checked']:
                        if instance.__class__._base_manager.using(alias).filter(pk=candidate).exists():
                            n += 1
                            candidate = _BASE_PK + n
                            continue
                        state['checked'].add(used_key)
                    break
                idx_map[table] = n + 1
                state['used'].add((alias, table, candidate))
                instance.pk = candidate
                kwargs['force_insert'] = True
        return original(instance, *args, **kwargs)
    return save_base


@contextmanager
def _patch_save_base(state):
    lock = threading.RLock()
    original = models.Model.save_base
    with patch.object(models.Model, 'save_base', _make_save_base(original, state, lock)):
        yield


def align_store_pks_case(cls):
    orig_setup = cls.setUp

    def set_up(self, _orig=orig_setup):
        state = {'store_key': object(), 'next_idx': {}, 'used': set(), 'checked': set()}
        self.__dict__['_pk_align_state'] = state
        with _patch_save_base(state):
            return _orig(self)

    cls.setUp = set_up

    for name in list(dict.fromkeys(dir(cls))):
        if not name.startswith('test'):
            continue
        attr = getattr(cls, name, None)
        if not callable(attr) or getattr(attr, '_pk_align_wrapped', False):
            continue
        fn = attr.__func__ if isinstance(attr, staticmethod) else attr

        def make_wrapper(target):
            @wraps(target)
            def test_wrapper(self, *args, **kwargs):
                state = self.__dict__.get('_pk_align_state')
                if state is None:
                    return target(self, *args, **kwargs)
                with _patch_save_base(state):
                    return target(self, *args, **kwargs)
            test_wrapper._pk_align_wrapped = True
            return test_wrapper

        setattr(cls, name, make_wrapper(fn))
    return cls


def align_store_pks_method(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        state = {'per_store': {}, 'used': set(), 'checked': set()}
        with _patch_save_base(state):
            return func(self, *args, **kwargs)
    return wrapper
