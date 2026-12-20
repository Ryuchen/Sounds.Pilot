"""Opt-in isolated Redis broker for a real order-timeout worker test."""
from .asgi_network_test_settings import *  # noqa: F403
from .test_isolation import require_loopback_redis_url

_broker = require_loopback_redis_url(
    'PILOT_ORDER_TIMEOUT_TEST_BROKER',
    'Order timeout test requires a password-protected loopback Redis',
)
CELERY_BROKER_URL = _broker
CELERY_RESULT_BACKEND = None
CELERY_TASK_ALWAYS_EAGER = False
