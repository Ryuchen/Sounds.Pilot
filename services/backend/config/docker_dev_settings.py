"""Local Compose only. HTTP, databases and test SMS stay inside the Pilot stack."""
from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403

STORE_HOST_BINDINGS = {'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan'}
ADMIN_STORE_HOST = 'admin.pilot.localhost'
PLATFORM_IDENTITY_ENABLED = True
MEDIA_BASE_URL = 'http://pilot.localhost:18080'
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = False
COMPLIANCE_ALLOW_BUILTIN_BOOTSTRAP = True

_expected = {
    'default': ('control-db', 'pilot_test_docker_control'),
    'tenant_shenglang': ('store-a-db', 'pilot_test_docker_shenglang'),
    'tenant_xinan': ('store-b-db', 'pilot_test_docker_xinan'),
}
if (DEBUG or not LOGIN_OTP_REQUIRED or not ISOLATED_CONTROL_PLANE
        or ALLOWED_HOSTS != [*STORE_HOST_BINDINGS, ADMIN_STORE_HOST]
        or {alias: (db['HOST'], db['NAME']) for alias, db in DATABASES.items()} != _expected
        or REDIS_HOST != 'redis' or str(REDIS_PORT) != '6379'
        or WECHAT_MOCK_LOGIN or KOOK_ENABLED or WECOM_DISPATCH_ENABLED):
    raise ImproperlyConfigured('本机 Docker 开发设置必须使用专用 Compose 资源。')
