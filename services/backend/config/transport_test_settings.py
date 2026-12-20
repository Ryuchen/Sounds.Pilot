"""Opt-in real Redis/worker transport checks against a disposable SQLite file."""
import os

from .asgi_network_test_settings import *  # noqa: F403
from .test_isolation import require_loopback_redis_url, store_redis_channel_layers

_redis_url = require_loopback_redis_url(
    'PILOT_REPAIR_TRANSPORT_REDIS_URL',
    'Transport checks require a password-protected disposable loopback Redis and test prefix',
)
_prefix = os.environ.get('PILOT_REPAIR_TRANSPORT_PREFIX', '')
if not _prefix.startswith('pilot_repair_transport_'):
    raise RuntimeError('Transport checks require a password-protected disposable loopback Redis and test prefix')

CELERY_BROKER_URL = _redis_url
CELERY_RESULT_BACKEND = None
CELERY_TASK_ALWAYS_EAGER = False
CELERY_BEAT_SCHEDULE = {}
CHANNEL_LAYERS = store_redis_channel_layers(_redis_url, prefix=_prefix)
KOOK_ENABLED = False
WECOM_DISPATCH_ENABLED = False
WECHAT_APPID = ''
WECHAT_SECRET = ''
