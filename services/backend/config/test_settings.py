import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403
from .test_isolation import (
    in_memory_celery_settings,
    in_memory_channel_backend,
    in_memory_channel_layers,
    mysql_test_databases,
)


# 显式钉死安全基线相关配置，避免测试环境被 config.checks 的生产 fail-fast 打死：
# 无论宿主机 / CI 是否导出了 DJANGO_DEBUG=0，测试都以「本地零配置」语义运行。
DEBUG = True
COMPLIANCE_ALLOW_BUILTIN_BOOTSTRAP = True
ISOLATED_CONTROL_PLANE = False
SECRET_KEY = 'pilot-test-only-secret-key-not-for-production-use'
ALLOWED_HOSTS = ['*']

# 测试全请求共享纯只读核验局部缓存（严格 with 后进先出）；生产不挂全局中间件，仅保留外层调用内局部复用。
_middleware_list = list(MIDDLEWARE)  # noqa: F405
if 'orders.verify_memo.VerifyMemoMiddleware' not in _middleware_list:
    _middleware_list.insert(_middleware_list.index('stores.middleware.StoreMiddleware') + 1,
                            'orders.verify_memo.VerifyMemoMiddleware')
MIDDLEWARE = _middleware_list

# 官方套件由 StoreContextRunner 建立声浪目录行与夹具侧门店上下文；
# DRF 默认测试 Host 与本机回环地址绑定到同一部署固定入口。
TEST_RUNNER = 'config.test_runner.StoreContextRunner'
STORE_HOST_BINDINGS = {'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
                       'testserver': 'shenglang', 'localhost': 'shenglang',
                       '127.0.0.1': 'shenglang'}

# 测试统一运行在一次性 MySQL 库（与生产同引擎、事务隔离和行锁语义）；禁止连开发库。
# 连接时 Django 使用 TEST.NAME（test_pilot_test_ 前缀库），完整迁移链建库一次后用 --keepdb 复用。
_test_db_name = os.environ.get('PILOT_TEST_MYSQL_DATABASE', 'pilot_test_release')
if not _test_db_name.startswith('pilot_test_') or not _test_db_name.replace('_', '').isalnum():
    raise ImproperlyConfigured('PILOT_TEST_MYSQL_DATABASE must be a test database name starting with pilot_test_')
_test_schemas = {
    'default': _test_db_name,
    'store_a': f'{_test_db_name}_store_a',
    'store_b': f'{_test_db_name}_store_b',
    'store_new': f'{_test_db_name}_store_new',
}
DATABASES = mysql_test_databases(
    _test_schemas,
    user=os.environ.get('PILOT_TEST_MYSQL_USER', 'pilot_test'),
    password=os.environ.get('PILOT_TEST_MYSQL_PASSWORD', ''),
    host=os.environ.get('PILOT_TEST_MYSQL_HOST', '127.0.0.1'),
    port=os.environ.get('PILOT_TEST_MYSQL_PORT', '13306'),
)
STORE_DATABASE_ALIASES = ('store_a', 'store_b', 'store_new')
# 单测不连 Redis：默认层与门店层都用内存，否则 STORE_CHANNEL_LAYER 会继承
# 生产 settings 的 Redis 后端，任何打开门店 Channel 的用例都会去连 Redis。
STORE_CHANNEL_LAYER = in_memory_channel_backend()
CHANNEL_LAYERS = in_memory_channel_layers()
globals().update(in_memory_celery_settings())
LICENSE_NOTICE_DISPATCH_ENABLED = False
LICENSE_ACCOUNT_ADMISSION_ENABLED = False
LICENSE_BENEFIT_ENFORCEMENT_ENABLED = False
# Historical checkout fixtures predate the separate H5 contract. Its integration
# suite enables admission and opens the contract through the platform API.
H5_ORDER_ENTITLEMENT_ENABLED = False
STORE_CERTIFICATE_ENFORCEMENT_ENABLED = False
LICENSE_SNAPSHOT_CACHE_ENABLED = False

# 限流默认关闭：历史用例存在同一测试内高频登录/下单，开启会误伤。
# 需要验证 429 的用例请用 @override_settings(REST_FRAMEWORK={...}) 单点打开
# 对应 scope 的速率，而不是在这里放开全局限流。
REST_FRAMEWORK = {
    **REST_FRAMEWORK,  # noqa: F405
    'DEFAULT_THROTTLE_RATES': {
        'login': None,
        'order_write': None,
        'checkin': None,
        'wallet_write': None,
        'network_report': '6/min',
    },
}

# 测试统一在 MySQL 执行完整迁移链（部分 syncdb 会因外键依赖顺序失败且缺种子数据）；
# 首次建库较慢，常规回归用 --keepdb 复用已建测试库。
MIGRATION_MODULES = {}

# Most historical API tests use DRF's force_authenticate(CustomUser).  Keep
# that fixture style working while production accepts business-account JWTs
# only; the permission layer lazily mirrors and links the fixture account.
LEGACY_FORCE_AUTH_COMPAT = True
REQUIRE_ORDER_EVIDENCE_IMAGES = False
REQUIRE_RECHARGE_PROOF = False
# 历史回归场景继续验证已上线旧订单的完成结算口径；新链路用例显式启用审核结算。
ORDER_SETTLEMENT_MODE = 'COMPLETION'

LOGIN_OTP_REQUIRED = False
# Existing historical fixtures predate the mandatory WeChat gate. Dedicated
# acceptance tests explicitly enable it and exercise real eligibility logic.
PROVIDER_WECHAT_GATE_ENABLED = False
# SQLite is never a production clock. This explicit test-only seam preserves
# controllable reservation time fixtures; production MySQL always samples DB time.
RESERVATION_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY = True
# Settlement tests explicitly opt into the same isolated SQLite seam. Production
# still accepts only the current store MySQL clock and rejects raw datetimes.
SETTLEMENT_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY = True

# 新流量场景在专项测试中显式启用。
ORDER_TRAFFIC_ENABLED = False
