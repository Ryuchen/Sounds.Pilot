"""架构基线守卫：历史遗留写法只许减少，不许新增。

第 6 轮把中间件与路由兜底的错误体统一到 `common.api_envelope`。视图里还有 1700 多处
手写的 `Response({'code': N, 'msg': ...})`——它们缺 `errorCode`、也不带 no-store。
一次性机械替换等于给 1700 个接口临时编业务码，收益低于风险；正确做法是让它只减不增：
基线按文件记下处数，新增一处即失败，改提示语不影响（提示语是文案，不是结构）。

收紧基线时手工把 `architecture_baseline.json` 里的数字改小或删掉整行，不要整体重写。
新增接口请直接用 `common.api_envelope.error_response(...)` / `fail(...)`。
"""
import ast
import json
import re
from functools import cache
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / 'architecture_baseline.json'
SKIP_PARTS = ('__pycache__', 'migrations', 'tests', 'static', 'media')


def _iter_modules():
    for path in sorted(BASE_DIR.rglob('*.py')):
        rel = path.relative_to(BASE_DIR)
        if any(part in SKIP_PARTS for part in rel.parts):
            continue
        if path.name.startswith('test_'):
            continue
        try:
            source = path.read_text(encoding='utf-8')
            tree = ast.parse(source)
        except SyntaxError:  # 非本应用管辖的文件不动它
            continue
        yield rel, source, tree


@cache
def _source_findings():
    """五项规则共用一次源码扫描。只保留计数和位置，逐文件释放语法树。"""
    counts, responses, helpers, tables, truthy = {}, [], [], [], []
    pattern = re.compile(r"in \{?'(1|true|True)',")
    for rel, source, tree in _iter_modules():
        name = str(rel)
        if name != 'common/booleans.py':
            tables.extend(f'{rel}:{n}' for n, line in enumerate(source.splitlines(), 1)
                          if pattern.search(line))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if node.name in ('_truthy', '_is_truthy') and name != 'common/params.py':
                    truthy.append(f'{rel}:{node.lineno}')
                if node.name in ('_response', '_error'):
                    body = [n for n in node.body if not isinstance(n, ast.Expr)]
                    if (len(body) == 1 and isinstance(body[0], ast.Return)
                            and isinstance(body[0].value, ast.Call) and len(body[0].value.args) <= 1):
                        helpers.append(f'{rel}:{node.lineno}')
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', '')
            if (called == 'JsonResponse' and rel.parts[0] != 'common'
                    and name != 'wallet/wechat_recharge_views.py'):
                responses.append(f'{rel}:{node.lineno}')
            if called not in ('Response', 'JsonResponse') or not node.args or not isinstance(node.args[0], ast.Dict):
                continue
            payload = node.args[0]
            keys = [k.value if isinstance(k, ast.Constant) else None for k in payload.keys]
            if 'code' in keys and 'msg' in keys:
                code = payload.values[keys.index('code')]
                if isinstance(code, ast.Constant) and isinstance(code.value, int) and 100 <= code.value < 600:
                    counts[name] = counts.get(name, 0) + 1
    return dict(counts=counts, responses=responses, helpers=helpers, tables=tables, truthy=truthy)


def tearDownModule():
    _source_findings.cache_clear()


class LegacyErrorBodyBaselineTest(unittest.TestCase):
    """新增 `{'code': N, 'msg': ...}` 会失败，删掉旧的会让基线变松（可手工收紧）。"""

    def test_no_new_legacy_error_bodies(self):
        baseline = json.loads(BASELINE.read_text(encoding='utf-8'))['legacy_error_bodies']
        grown = {}
        for rel, count in _source_findings()['counts'].items():
            allowed = baseline.get(rel, 0)
            if count > allowed:
                grown[rel] = {'baseline': allowed, 'now': count}
        self.assertEqual(
            grown, {},
            '这些文件新写入了旧式错误体，请改用 common.api_envelope.error_response/fail，'
            '并同步把 architecture_baseline.json 里的数字收紧。',
        )

    #: 微信 MP 服务器消息协议不是本仓库 API 外壳，保留 `{'code': 'FAIL', 'message': ...}`。
    def test_never_uses_django_jsonresponse_outside_common(self):
        offenders = _source_findings()['responses']
        self.assertEqual(
            offenders, [],
            '中间件/纯 Django 视图请用 common.api_envelope.django_error_response；'
            'DRF 视图请用 error_response/fail（JsonResponse 只有 common/health 例外）。',
        )

    def test_generic_envelope_helpers_are_gone(self):
        """第 3 轮删掉的 `_response(payload)` / `_error(status, msg)` 是纯外壳转发，不得再出现。

        仍保留的三处不是重复实现，而是「外壳 + 额外行为」，删掉会把行为散到调用方：
        `stores/platform_store_payroll.py::_response(data)` 加 no-store、
        `wallet/store_card_admin.py::_response(request, data)` 打业务审计标记、
        `users/provider_registration.py::_error(message, status, fields)` 带字段级错误。
        """
        offenders = _source_findings()['helpers']
        self.assertEqual(offenders, [], '纯外壳转发请直接用 common.api_envelope，不要再包一层。')


class BooleanParsingTest(unittest.TestCase):
    """开关写法只许在 `common/booleans.py` 定义，别处不再自建对照表。

    同一个开关，前端可能传 `1` / `'true'` / `'True'`；迁移前各视图各写一套判断，
    接受的写法互不相同（有的认 `yes`，有的只认 `'true'/'True'`）。现在统一走
    `common.params.truthy()` / `parse_flag()`，字面量在 `common/booleans.py`。
    """

    def test_no_local_boolean_token_tables(self):
        offenders = _source_findings()['tables']
        self.assertEqual(
            offenders, [],
            '开关写法请用 common.params.truthy()/parse_flag()，字面量在 common/booleans.py。',
        )

    def test_no_local_truthy_helper_definitions(self):
        offenders = _source_findings()['truthy']
        self.assertEqual(offenders, [], '本地 truthy 帮手请直接改用 common.params.truthy()。')


class TestIsolationSettingsTest(unittest.TestCase):
    """测试 settings 的 Channel/缓存口径只在 `config/test_isolation.py` 定义，并禁止新建零散 settings 模块。

    迁移前四五个 `*_test_settings.py` 各抄一份「内存 Channel + 门店 cache key」字典，
    漏抄一个键就会让某套测试偷偷连 Redis；`config/test_settings.py` 更是只覆盖了
    `CHANNEL_LAYERS`，把 `STORE_CHANNEL_LAYER` 留在生产 settings 的 Redis 后端上。
    """

    ALLOWED_ISOLATION = 'config/test_isolation.py'
    BANNED_LITERALS = (
        'channels.layers.InMemoryChannelLayer',
        'stores.cache.make_key',
        'stores.channels.StoreChannelLayer',
    )
    #: 既有 `*settings*.py` 棘轮清单（35 个 `config/` 文件 + 4 个 app 级文件），只许减不许增。
    #: 新测试请复用现有 settings + `@override_settings(...)` / `config.test_isolation` 构建器。
    ALLOWED_SETTINGS_FILES = frozenset({
        'config/asgi_network_test_settings.py',
        'config/asgi_redis_network_test_settings.py',
        'config/certificate_celery_test_settings.py',
        'config/certificate_mysql_test_settings.py',
        'config/container_test_settings.py',
        'config/docker_dev_settings.py',
        'config/fronted_acceptance_settings.py',
        'config/fronted_business_test_settings.py',
        'config/fronted_mysql_test_settings.py',
        'config/isolated_control_fast_test_settings.py',
        'config/isolated_control_test_settings.py',
        'config/license_quota_fast_test_settings.py',
        'config/migration_test_settings.py',
        'config/multitenant_mysql_test_settings.py',
        'config/multitenant_test_settings.py',
        'config/mysql_test_settings.py',
        'config/native_recharge_realtime_test_settings.py',
        'config/negotiated_refund_test_settings.py',
        'config/order_test_settings.py',
        'config/order_timeout_worker_test_settings.py',
        'config/ordinary_followup_mysql_test_settings.py',
        'config/platform_cutover_browser_settings.py',
        'config/platform_store_browser_settings.py',
        'config/provisioning_isolated_settings.py',
        'config/recharge_browser_settings.py',
        'config/reservation_beat_test_settings.py',
        'config/room_beat_test_settings.py',
        'config/settings.py',
        'config/settlement_beat_test_settings.py',
        'config/subsidy_beat_test_settings.py',
        'config/team_progress_realtime_test_settings.py',
        'config/test_mysql_test_settings_aliases.py',
        'config/test_settings.py',
        'config/timeout_worker_realtime_test_settings.py',
        'config/transport_test_settings.py',
        'chat/two_store_test_settings.py',
        'console/test_platform_payroll_mysql_settings.py',
        'engagement/broadcast_worker_redis_test_settings.py',
        'engagement/test_vip_coupon_settings.py',
    })
    MAX_CONFIG_SETTINGS_FILES = 35
    MAX_APP_SETTINGS_FILES = 4

    def _all_settings_files(self):
        for path in sorted(BASE_DIR.rglob('*settings*.py')):
            rel = path.relative_to(BASE_DIR)
            if any(part in ('__pycache__', 'migrations') for part in rel.parts):
                continue
            yield rel, path

    def _isolation_settings_files(self):
        for rel, path in self._all_settings_files():
            name = path.name
            if 'test' not in name or name == 'test_isolation.py':
                continue
            yield rel, path

    def test_no_new_ad_hoc_settings_files(self):
        discovered = {str(rel) for rel, _ in self._all_settings_files()}
        unexpected = sorted(discovered - self.ALLOWED_SETTINGS_FILES)
        self.assertEqual(
            unexpected, [],
            '禁止新增零散 *settings*.py 模块；请复用现有入口与 @override_settings / config.test_isolation。',
        )
        config_files = [rel for rel in discovered if rel.startswith('config/')]
        app_files = [rel for rel in discovered if not rel.startswith('config/')]
        self.assertLessEqual(len(config_files), self.MAX_CONFIG_SETTINGS_FILES)
        self.assertLessEqual(len(app_files), self.MAX_APP_SETTINGS_FILES)

    def test_isolation_literals_only_in_test_isolation(self):
        offenders = []
        for rel, path in self._all_settings_files():
            if str(rel) in (self.ALLOWED_ISOLATION, 'config/settings.py'):
                continue
            source = path.read_text(encoding='utf-8')
            for lineno, line in enumerate(source.splitlines(), 1):
                if any(literal in line for literal in self.BANNED_LITERALS):
                    offenders.append(f'{rel}:{lineno}')
        self.assertEqual(
            offenders, [],
            '测试隔离的 Channel/缓存口径请从 config.test_isolation 取，不要各抄一份。',
        )

    def test_store_channel_layer_is_not_derived_from_channel_layers(self):
        """`STORE_CHANNEL_LAYER = CHANNEL_LAYERS['default']` 在替换 CHANNEL_LAYERS 之前取值，
        会把生产 Redis 后端固化进门店层；测试 settings 必须显式给内存后端。"""
        offenders = []
        for rel, path in self._isolation_settings_files():
            for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                if 'STORE_CHANNEL_LAYER' in line and "CHANNEL_LAYERS['default']" in line.replace(' ', ''):
                    offenders.append(f'{rel}:{lineno}')
                elif 'STORE_CHANNEL_LAYER' in line and 'CHANNEL_LAYERS["default"]' in line:
                    offenders.append(f'{rel}:{lineno}')
        self.assertEqual(offenders, [], '门店层后端请显式指定（内存），不要从 CHANNEL_LAYERS 派生。')

    def test_shared_isolation_invariants_across_importable_test_settings(self):
        """所有无需外部服务的测试 settings 必须使用内存 Celery/Channel，且多店模式必须启用门店层包装。"""
        import importlib
        import os

        from config import settings as prod_settings

        single_or_four_alias = (
            'config.test_settings',
            'config.migration_test_settings',
            'config.mysql_test_settings',
            'config.container_test_settings',
            'config.order_test_settings',
        )
        multi_store_routed = (
            'config.multitenant_test_settings',
            'config.license_quota_fast_test_settings',
            'config.isolated_control_test_settings',
            'config.isolated_control_fast_test_settings',
            'chat.two_store_test_settings',
        )
        if os.environ.get('DJANGO_SETTINGS_MODULE') != 'console.test_platform_payroll_mysql_settings':
            multi_store_routed = (*multi_store_routed, 'console.test_platform_payroll_mysql_settings')

        for mod_name in single_or_four_alias:
            with self.subTest(module=mod_name):
                mod = importlib.import_module(mod_name)
                self.assertEqual(mod.CELERY_BROKER_URL, 'memory://')
                self.assertEqual(mod.CELERY_RESULT_BACKEND, 'cache+memory://')
                self.assertEqual(mod.STORE_CHANNEL_LAYER, {'BACKEND': 'channels.layers.InMemoryChannelLayer'})
                self.assertEqual(
                    mod.CHANNEL_LAYERS,
                    {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
                )
                if mod_name in ('config.container_test_settings', 'config.order_test_settings'):
                    self.assertEqual(
                        mod.CACHES['default']['BACKEND'],
                        'django.core.cache.backends.locmem.LocMemCache',
                    )
                    self.assertNotEqual(mod.MEDIA_ROOT, prod_settings.MEDIA_ROOT)

        for mod_name in multi_store_routed:
            with self.subTest(module=mod_name):
                mod = importlib.import_module(mod_name)
                self.assertEqual(mod.CELERY_BROKER_URL, 'memory://')
                self.assertEqual(mod.CELERY_RESULT_BACKEND, 'cache+memory://')
                self.assertEqual(mod.STORE_CHANNEL_LAYER, {'BACKEND': 'channels.layers.InMemoryChannelLayer'})
                self.assertEqual(
                    mod.CHANNEL_LAYERS,
                    {'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}},
                )
                self.assertIn('stores.router.StoreRouter', mod.DATABASE_ROUTERS)
                self.assertTrue(mod.STORE_DATABASE_ALIASES)
                self.assertEqual(
                    mod.CACHES['default']['BACKEND'],
                    'django.core.cache.backends.locmem.LocMemCache',
                )
                self.assertEqual(mod.CACHES['default'].get('KEY_FUNCTION'), 'stores.cache.make_key')

    def test_test_isolation_builders_enforce_contracts(self):
        import os
        from unittest.mock import patch

        from config import settings as prod_settings
        from config import test_isolation

        plain = test_isolation.plain_in_memory_isolation(cache_location='guard-check')
        self.assertEqual(plain['CELERY_BROKER_URL'], 'memory://')
        self.assertEqual(plain['CELERY_RESULT_BACKEND'], 'cache+memory://')
        self.assertEqual(plain['STORE_CHANNEL_LAYER'], {'BACKEND': 'channels.layers.InMemoryChannelLayer'})
        self.assertEqual(
            plain['CHANNEL_LAYERS'],
            {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
        )
        self.assertEqual(plain['CACHES']['default']['LOCATION'], 'guard-check')
        self.assertNotIn('KEY_FUNCTION', plain['CACHES']['default'])

        multi = test_isolation.store_isolation_settings(('store_a', 'store_b'))
        self.assertEqual(multi['STORE_DATABASE_ALIASES'], ('store_a', 'store_b'))
        self.assertEqual(multi['CHANNEL_LAYERS'], {'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}})
        self.assertEqual(multi['CACHES']['default']['KEY_FUNCTION'], 'stores.cache.make_key')
        self.assertFalse(multi['LEGACY_FORCE_AUTH_COMPAT'])
        self.assertFalse(multi['KOOK_ENABLED'])
        self.assertFalse(multi['WECOM_DISPATCH_ENABLED'])

        for bad_url in ('', 'http://127.0.0.1:6379/0', 'redis://:pw@10.0.0.1:6379/0', 'redis://127.0.0.1:6379/0'):
            with patch.dict(os.environ, {'PILOT_GUARD_REDIS_URL': bad_url}, clear=False):
                with self.assertRaises(RuntimeError):
                    test_isolation.require_loopback_redis_url('PILOT_GUARD_REDIS_URL', 'loopback required')
        good_url = 'redis://:secret@127.0.0.1:16379/0'
        with patch.dict(os.environ, {'PILOT_GUARD_REDIS_URL': good_url}, clear=False):
            self.assertEqual(
                test_isolation.require_loopback_redis_url('PILOT_GUARD_REDIS_URL', 'loopback required'),
                good_url,
            )

        selected = test_isolation.select_celery_beat_schedule('expire-reservations')
        self.assertEqual(list(selected), ['expire-reservations'])
        self.assertEqual(
            selected['expire-reservations'],
            prod_settings.CELERY_BEAT_SCHEDULE['expire-reservations'],
        )
        self.assertTrue(all(v is None for v in test_isolation.fast_migration_modules().values()))


class TestPrivateMediaRegistry(unittest.TestCase):
    """私有媒体的读取判定由文件所属 app 登记，`common` 只负责签发与提供文件。"""

    BUSINESS_APPS = (
        'orders', 'users', 'console', 'chat', 'wallet', 'engagement',
        'coupons', 'permissions', 'promotions', 'site_messages', 'support',
    )
    # 租户上下文与媒体根目录是每个媒体路径都要用的基础设施，不算业务判定。
    INFRA_MODULES = ('stores.context', 'stores.media')

    def test_every_private_field_label_has_a_reader(self):
        from common.media_access import registered_labels
        from common.private_media import PRIVATE_FIELDS
        missing = sorted(set(PRIVATE_FIELDS) - set(registered_labels()))
        self.assertEqual(missing, [], '这些私有媒体字段没有登记读取判定，任何人都看不到（fail closed）')

    def test_common_private_media_does_not_import_business_apps(self):
        """只查模块级导入：函数内的延迟导入不产生导入期耦合，允许保留。"""
        path = BASE_DIR / 'common' / 'private_media.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        offenders = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                head = node.module.split('.')[0]
                if node.module in self.INFRA_MODULES:
                    continue
                if head in self.BUSINESS_APPS:
                    offenders.append(f'common/private_media.py:{node.lineno} {node.module}')
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split('.')[0] in self.BUSINESS_APPS:
                        offenders.append(f'common/private_media.py:{node.lineno} {alias.name}')
        self.assertEqual(offenders, [], '读取判定请放到文件所属 app 的 media_access.py 并登记。')

    def test_readers_live_in_owning_app(self):
        """登记的每个模型，其判定函数必须来自同名 app 的 media_access。"""
        from common.media_access import _READERS
        offenders = [
            f'{label} -> {reader.__module__}'
            for label, reader in _READERS.items()
            if reader.__module__ != f'{label.split(".")[0]}.media_access'
        ]
        self.assertEqual(offenders, [], '判定函数必须放在所属 app 的 media_access.py 里。')


class TestConsoleViewsSplit(unittest.TestCase):
    """`console/views.py` 只做 re-export：类定义必须留在 `console/views_*.py`。"""

    LIMIT = 120
    MODULES = (
        'views_dashboard', 'views_people', 'views_wallet', 'views_catalog',
        'views_growth', 'views_engagement', 'views_orders',
    )

    def test_console_views_has_no_class_definitions(self):
        tree = ast.parse((BASE_DIR / 'console' / 'views.py').read_text(encoding='utf-8'))
        classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        self.assertEqual(classes, [], '后台视图类请放进对应 console/views_*.py，views.py 只保留 re-export。')

    def test_every_module_class_is_reexported(self):
        import importlib
        from console import views as facade
        missing = []
        for module in self.MODULES:
            mod = importlib.import_module(f'console.{module}')
            for name, value in vars(mod).items():
                if not isinstance(value, type) or value.__module__ != mod.__name__:
                    continue
                if getattr(facade, name, None) is not value:
                    missing.append(f'{module}.{name}')
        self.assertEqual(missing, [], '这些类没有在 console/views.py 重新导出，旧 import 路径会断。')

    def test_console_views_does_not_grow(self):
        path = BASE_DIR / 'console' / 'views.py'
        lines = len(path.read_text(encoding='utf-8').splitlines())
        self.assertLessEqual(lines, self.LIMIT,
                             f'console/views.py 已 {lines} 行，超过门面基线 {self.LIMIT} 行；新视图请按领域另开模块。')


class TestConsoleSerializersSplit(unittest.TestCase):
    """`console/serializers.py` 只做 re-export：序列化器定义必须留在 `console/serializers_*.py`。"""

    LIMIT = 120
    MODULES = (
        'serializers_orders', 'serializers_people', 'serializers_catalog',
        'serializers_wallet', 'serializers_growth', 'serializers_engagement',
    )

    def test_console_serializers_has_no_class_definitions(self):
        tree = ast.parse((BASE_DIR / 'console' / 'serializers.py').read_text(encoding='utf-8'))
        classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        self.assertEqual(classes, [], '序列化器请放进对应 console/serializers_*.py，serializers.py 只保留 re-export。')

    def test_every_serializer_is_reexported(self):
        import importlib
        from console import serializers as facade
        missing = []
        for module in self.MODULES:
            mod = importlib.import_module(f'console.{module}')
            for name, value in vars(mod).items():
                if not isinstance(value, type) or value.__module__ != mod.__name__:
                    continue
                if getattr(facade, name, None) is not value:
                    missing.append(f'{module}.{name}')
        self.assertEqual(missing, [], '这些序列化器没有在 console/serializers.py 重新导出，旧 import 路径会断。')

    def test_console_serializers_does_not_grow(self):
        path = BASE_DIR / 'console' / 'serializers.py'
        lines = len(path.read_text(encoding='utf-8').splitlines())
        self.assertLessEqual(lines, self.LIMIT,
                             f'console/serializers.py 已 {lines} 行，超过门面基线 {self.LIMIT} 行；新序列化器请按领域另开模块。')


class TestUsersViewsSplit(unittest.TestCase):
    """`users/views.py` 只做 re-export：视图定义必须留在 `users/views_*.py`。"""

    LIMIT = 120
    MODULES = ('views_auth', 'views_profile', 'views_escort', 'views_checkin')

    def _defined(self, module_name):
        import importlib
        mod = importlib.import_module(f'users.{module_name}')
        return {n: v for n, v in vars(mod).items()
                if getattr(v, '__module__', None) == mod.__name__
                and isinstance(v, (type,))}

    def test_users_views_has_no_class_definitions(self):
        tree = ast.parse((BASE_DIR / 'users' / 'views.py').read_text(encoding='utf-8'))
        classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        self.assertEqual(classes, [], '视图请放进对应 users/views_*.py，views.py 只保留 re-export。')

    def test_every_view_is_reexported(self):
        from users import views as facade
        missing = [f'{m}.{n}' for m in self.MODULES for n, v in self._defined(m).items()
                   if getattr(facade, n, None) is not v]
        self.assertEqual(missing, [], '这些视图没有在 users/views.py 重新导出，旧 import 路径会断。')

    def test_users_views_does_not_grow(self):
        path = BASE_DIR / 'users' / 'views.py'
        lines = len(path.read_text(encoding='utf-8').splitlines())
        self.assertLessEqual(lines, self.LIMIT,
                             f'users/views.py 已 {lines} 行，超过门面基线 {self.LIMIT} 行；新视图请按领域另开模块。')


class TestOrdersSerializersSplit(unittest.TestCase):
    """`orders/serializers.py` 只做 re-export：序列化器定义必须留在 `orders/serializers_*.py`。"""

    LIMIT = 120
    MODULES = ('serializers_catalog', 'serializers_orders', 'serializers_create', 'serializers_evaluations')

    def _defined(self, module_name):
        import importlib
        mod = importlib.import_module(f'orders.{module_name}')
        return {n: v for n, v in vars(mod).items()
                if getattr(v, '__module__', None) == mod.__name__ and isinstance(v, type)}

    def test_orders_serializers_has_no_class_definitions(self):
        tree = ast.parse((BASE_DIR / 'orders' / 'serializers.py').read_text(encoding='utf-8'))
        classes = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        self.assertEqual(classes, [], '序列化器请放进对应 orders/serializers_*.py，serializers.py 只保留 re-export。')

    def test_every_order_serializer_is_reexported(self):
        from orders import serializers as facade
        missing = [f'{m}.{n}' for m in self.MODULES for n, v in self._defined(m).items()
                   if getattr(facade, n, None) is not v]
        self.assertEqual(missing, [], '这些序列化器没有在 orders/serializers.py 重新导出，旧 import 路径会断。')

    def test_orders_serializers_does_not_grow(self):
        path = BASE_DIR / 'orders' / 'serializers.py'
        lines = len(path.read_text(encoding='utf-8').splitlines())
        self.assertLessEqual(lines, self.LIMIT,
                             f'orders/serializers.py 已 {lines} 行，超过门面基线 {self.LIMIT} 行；新序列化器请按用途另开模块。')


class TestViewModuleImports(unittest.TestCase):
    """视图模块的依赖在文件顶部；函数内 import 只许减少，不许增加（ADR 0008）。"""

    # 路径 → 函数内 import 的当前上限；提到顶部之后把数字往下改。
    CEILINGS = {
        'console/views.py': 0,
        'console/views_catalog.py': 0,
        'console/views_dashboard.py': 0,
        'console/views_engagement.py': 0,
        'console/views_growth.py': 0,
        'console/views_wallet.py': 0,
        'console/views_people.py': 0,
        'console/views_orders.py': 15,
        'users/views.py': 0,
        'users/views_auth.py': 0,
        'users/views_checkin.py': 0,
        'users/views_escort.py': 0,
        'users/views_profile.py': 0,
        'orders/views.py': 4,
    }

    def _count(self, relative):
        tree = ast.parse((BASE_DIR / relative).read_text(encoding='utf-8'))
        count = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                count += sum(1 for child in ast.walk(node)
                             if isinstance(child, (ast.Import, ast.ImportFrom)))
        return count

    def test_no_module_gains_function_level_imports(self):
        grown = []
        for relative, ceiling in self.CEILINGS.items():
            count = self._count(relative)
            if count > ceiling:
                grown.append(f'{relative}: {ceiling} → {count}')
        self.assertEqual(grown, [], '这些视图模块新增了函数内 import；依赖请写到文件顶部（见 ADR 0008）。')


class TestSiteMessagesNoticeDelivery(unittest.TestCase):
    """`site_messages/*_notice.py` 统一经由 `site_messages.delivery` 投递，不得回退到各自手写样板。"""

    def _notice_modules(self):
        notice_dir = BASE_DIR / 'site_messages'
        return sorted(notice_dir.glob('*_notice.py'))

    def test_notice_modules_exist_and_delegate_to_delivery(self):
        modules = self._notice_modules()
        self.assertGreaterEqual(len(modules), 39)
        missing_delivery_import = []
        raw_notifier_users = []
        direct_message_creators = []
        for path in modules:
            rel = path.relative_to(BASE_DIR)
            source = path.read_text(encoding='utf-8')
            tree = ast.parse(source)
            imports_delivery = False
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in ('delivery', 'site_messages.delivery'):
                    imports_delivery = True
                if isinstance(node, ast.ImportFrom) and node.module in ('notifier', 'site_messages.notifier'):
                    raw_notifier_users.append(f'{rel}:{node.lineno}')
                if isinstance(node, ast.Name) and node.id == 'notify_messages_after_commit':
                    raw_notifier_users.append(f'{rel}:{node.lineno}')
                if isinstance(node, ast.Call):
                    func = node.func
                    if (isinstance(func, ast.Attribute) and func.attr == 'create'
                            and isinstance(func.value, ast.Attribute) and func.value.attr == 'objects'
                            and isinstance(func.value.value, ast.Name) and func.value.value.id == 'Message'):
                        direct_message_creators.append(f'{rel}:{node.lineno}')
            if not imports_delivery:
                missing_delivery_import.append(str(rel))
        self.assertEqual(missing_delivery_import, [], '所有 *_notice.py 必须委托给 site_messages.delivery。')
        self.assertEqual(raw_notifier_users, [], '*_notice.py 不得直接导入或调用 notify_messages_after_commit。')
        self.assertEqual(direct_message_creators, [], '*_notice.py 不得直接调用 Message.objects.create，请走 delivery。')
