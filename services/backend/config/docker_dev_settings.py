"""Local Compose only. HTTP, databases and test SMS stay inside the Pilot stack."""
from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403

STORE_HOST_BINDINGS = {'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan'}
ADMIN_STORE_HOST = 'admin.pilot.localhost'
PLATFORM_IDENTITY_ENABLED = True
MEDIA_BASE_URL = 'http://admin.pilot.localhost:18080'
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

# Web 与 Celery worker 都加载本设置：在此统一接入本机短信收件箱，
# 保证业务模块导入前 send_verification_code 已指向本机传输。
import local_sms  # noqa: E402
import users.sms_transport  # noqa: E402

users.sms_transport.send_verification_code = local_sms.send_local_sms

ORDER_PLATFORM_SERVICE_FEE_ENABLED = True
PAYROLL_REFUND_ACCOUNTING_ENABLED = True
PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED = True

STORE_FIRST_OPEN_ENABLED = True
PROVIDER_LIFECYCLE_INTEGRATION_ENABLED = True
GRAB_COMMITTED_OPENING_ENABLED = True
GRAB_SINGLE_WINDOW_ENABLED = True
GRAB_TEAM_WINDOW_ENABLED = True
REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED = True
GAME_COMMISSION_PAYMENT_ENABLED = True
STORE_CERTIFICATE_ENFORCEMENT_ENABLED = True
ORIGINAL_ATTRIBUTION_ENABLED = True
