import re
import secrets
import string
import threading
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import IntegrityError, OperationalError, ProgrammingError, transaction

from .models import EntityNumber

ALPHABET = string.ascii_uppercase + string.digits
CACHE = threading.local()
_pending = ContextVar('pending_entity_numbers', default=None)
INTERNAL_APPS = {
    'admin', 'auth', 'contenttypes', 'sessions', 'messages', 'staticfiles',
    'rest_framework', 'rest_framework_simplejwt', 'channels', 'stores', 'identifiers',
    'django_migrations',
}


def entity_prefix_for(store=None):
    if store is None:
        from stores.context import current_store
        store = current_store()
    if store is None:
        raise ValueError('生成业务编号需要明确的门店上下文')
    configured = str(getattr(store, 'entity_prefix', '') or '').strip().upper()
    if re.fullmatch(r'[A-Z0-9]{2,4}', configured):
        return configured
    slug = str(getattr(store, 'slug', '') or '')
    fallback = {'shenglang': 'SL', 'xinan': 'XA'}.get(slug)
    if fallback:
        return fallback
    return re.sub(r'[^A-Z0-9]', '', slug.upper())[:2].ljust(2, 'X')


def numbered_model(model):
    return (
        getattr(model, '_meta', None) is not None
        and model._meta.app_label not in INTERNAL_APPS
        and model._meta.managed
        and model._meta.pk is not None
    )


def entity_key(instance):
    return instance._meta.label_lower, str(instance.pk)


def entity_alias(instance):
    return instance._state.db or 'default'


def cache_store():
    if not hasattr(CACHE, 'values'):
        CACHE.values = {}
    return CACHE.values


def _new_code(prefix):
    return prefix + ''.join(secrets.choice(ALPHABET) for _ in range(10))


@contextmanager
def batch_entity_numbers(connection):
    """同一店库写入结束时批量发号。保存点回滚的对象不能留下孤立编号。"""
    using = connection.alias
    if not connection.in_atomic_block:
        raise RuntimeError('批量编号须在业务事务中完成')
    pending = {}
    token = _pending.set((connection, pending))
    try:
        yield
        if not connection.needs_rollback:
            _flush_numbers(using)
    finally:
        _pending.reset(token)
        for model, objects in pending.items():
            for pk in objects:
                cache_store().pop((using, model._meta.label_lower, str(pk)), None)


def queue_entity_number(instance, using):
    batch = _pending.get()
    if not batch or batch[0] is not transaction.get_connection(using):
        return False
    batch[1].setdefault(type(instance), {})[instance.pk] = (instance, entity_prefix_for())
    return True


def insert_numbered(rows, key, **scope):
    """在当前分批发号事务中插入新行。MySQL 不返回批量自增键，按业务唯一键回读。"""
    if not rows:
        return
    batch = _pending.get()
    model = type(rows[0])
    if (not batch or not batch[0].in_atomic_block or not numbered_model(model)
            or any(type(row) is not model or row.pk is not None or row._state.db != batch[0].alias for row in rows)):
        raise ValueError('批量写入须为本店事务内的同类新记录')
    using = batch[0].alias
    by_key = {getattr(row, key): row for row in rows}
    if None in by_key or len(rows) != len(by_key):
        raise ValueError('批量写入缺少唯一业务键')
    manager = model._base_manager.using(using)
    manager.bulk_create(rows)
    persisted = manager.filter(**scope, **{key + '__in': list(by_key)})
    for saved in persisted:
        row = by_key.pop(getattr(saved, key), None)
        if row is None or any(getattr(row, field.attname) != getattr(saved, field.attname)
                              for field in model._meta.concrete_fields if not field.primary_key):
            raise ValueError('批量写入与原始凭证不一致')
        row.pk = saved.pk
        if not queue_entity_number(row, using):
            raise RuntimeError('批量写入未登记业务编号')
    if by_key:
        raise ValueError('批量写入缺少回执')


def _flush_numbers(using):
    from django.db.models import CharField, Exists, OuterRef, Value
    from django.db.models.functions import Cast

    # 内层保存点可能回滚提前读取的编号，只为仍存在且未发号的业务行补号。
    batch = _pending.get()
    if not batch or not batch[1] or batch[0] is not transaction.get_connection(using):
        return
    pending = batch[1]
    queries = []
    for index, (model, objects) in enumerate(pending.items()):
        issued = EntityNumber.objects.using(using).filter(entity_type=model._meta.label_lower,
            entity_id=Cast(OuterRef('pk'), CharField(max_length=64)))
        queries.append(model._base_manager.using(using).filter(~Exists(issued), pk__in=objects)
            .order_by().values_list(Value(index), Cast('pk', CharField(max_length=64))))
    # 不同表的主键可同号。保留来源表和原主键类型，不为保存点回滚的行发号。
    models = list(pending)
    rows, sources = [], []
    for index, value in queries[0].union(*queries[1:], all=True):
        model = models[index]
        pk = model._meta.pk.to_python(value)
        instance, prefix = pending[model][pk]
        sources.append((instance, prefix))
        rows.append(EntityNumber(entity_type=model._meta.label_lower, entity_id=str(pk), code=_new_code(prefix)))
    if rows:
        try:
            with transaction.atomic(using=using):
                EntityNumber.objects.using(using).bulk_create(rows)
        except IntegrityError:
            # 已存在的编号沿用原值，随机码碰撞仍按原规则重试。
            for instance, prefix in sources:
                ensure_entity_number(instance, using=using, prefix=prefix)
        for row in rows:
            cache_store().pop((using, row.entity_type, row.entity_id), None)


def prime_entity_numbers(instances, using=None):
    groups = {}
    for instance in instances:
        if instance is None or getattr(instance, 'pk', None) is None or not numbered_model(instance.__class__):
            continue
        alias = using or entity_alias(instance)
        label, entity_id = entity_key(instance)
        groups.setdefault((alias, label), set()).add(entity_id)
    cache = cache_store()
    for (alias, label), entity_ids in groups.items():
        _flush_numbers(alias)
        entity_ids = {eid for eid in entity_ids if (alias, label, eid) not in cache}
        if not entity_ids:
            continue
        rows = dict(EntityNumber.objects.using(alias).filter(
            entity_type=label, entity_id__in=entity_ids,
        ).values_list('entity_id', 'code'))
        for entity_id in entity_ids:
            cache[(alias, label, entity_id)] = rows.get(entity_id, '')


def get_entity_number(instance):
    if instance is None or getattr(instance, 'pk', None) is None:
        return ''
    alias = entity_alias(instance)
    label, entity_id = entity_key(instance)
    key = (alias, label, entity_id)
    _flush_numbers(alias)
    cached = cache_store().get(key)
    if cached is not None:
        return cached
    code = EntityNumber.objects.using(alias).filter(
        entity_type=label, entity_id=entity_id,
    ).values_list('code', flat=True).first() or ''
    cache_store()[key] = code
    return code


def ensure_entity_number(instance, using=None, prefix=None):
    if instance is None or getattr(instance, 'pk', None) is None or not numbered_model(instance.__class__):
        return ''
    alias = using or entity_alias(instance)
    label, entity_id = entity_key(instance)
    manager = EntityNumber.objects.using(alias)
    existing = manager.filter(entity_type=label, entity_id=entity_id).first()
    if existing:
        cache_store()[(alias, label, entity_id)] = existing.code
        return existing.code
    prefix = prefix or entity_prefix_for()
    try:
        for _ in range(32):
            code = _new_code(prefix)
            try:
                with transaction.atomic(using=alias):
                    row = manager.create(code=code, entity_type=label, entity_id=entity_id)
                cache_store()[(alias, label, entity_id)] = row.code
                return row.code
            except IntegrityError:
                existing = manager.filter(entity_type=label, entity_id=entity_id).first()
                if existing:
                    cache_store()[(alias, label, entity_id)] = existing.code
                    return existing.code
        raise RuntimeError('暂时无法生成唯一实体编号，请重试')
    except (OperationalError, ProgrammingError) as exc:
        # Historical business migrations may save models before this new table exists.
        if 'identifiers_entitynumber' in str(exc):
            return ''
        raise


def entity_ids_for_code(value, entity_type, exact=False):
    """Resolve new public codes without removing legacy identifier lookups."""
    normalized = str(value or '').strip().upper()
    if not normalized:
        return []
    manager = EntityNumber.objects.filter(entity_type=entity_type)
    rows = manager.filter(code=normalized) if exact else manager.filter(code__icontains=normalized)
    return list(rows.values_list('entity_id', flat=True))


def normalize_entity_numbers(prefix, using):
    """Repair pre-migration codes whose prefix or suffix no longer matches the store."""
    manager = EntityNumber.objects.using(using)
    repaired = 0
    for row in manager.all().iterator():
        if re.fullmatch(re.escape(prefix) + r'[A-Z0-9]{10}', row.code):
            continue
        for _ in range(32):
            candidate = prefix + ''.join(secrets.choice(ALPHABET) for _ in range(10))
            try:
                with transaction.atomic(using=using):
                    row.code = candidate
                    row.save(update_fields=['code'])
                repaired += 1
                break
            except IntegrityError:
                continue
        else:
            raise RuntimeError('无法修复历史实体编号，请重试')
    return repaired
