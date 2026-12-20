"""Opt-in settings for two local ASGI test processes sharing isolated Redis."""
import os

from .asgi_network_test_settings import *  # noqa: F403
from .test_isolation import redis_channel_layers

_redis_url = os.environ.get('PILOT_ASGI_TEST_REDIS_URL')
_prefix = os.environ.get('PILOT_ASGI_TEST_REDIS_PREFIX')
if not _redis_url or not _prefix or not _prefix.startswith('pilot_asgi_test_'):
    raise RuntimeError('Isolated ASGI Redis URL and prefix are required')
if os.environ.get('PILOT_ASGI_TEST_MEDIA_ROOT'):
    MEDIA_ROOT = os.environ['PILOT_ASGI_TEST_MEDIA_ROOT']
CHANNEL_LAYERS = redis_channel_layers(_redis_url, prefix=_prefix)
if os.environ.get('PILOT_TEAM_REPORT_APPROVAL') == '1':
    ORDER_SETTLEMENT_MODE = 'REPORT_APPROVAL'
    REQUIRE_ORDER_EVIDENCE_IMAGES = True
