"""Explicitly isolated broker for the real reservation worker/beat test."""
from .asgi_network_test_settings import *  # noqa: F403
from .test_isolation import require_loopback_redis_url, select_celery_beat_schedule

_broker = require_loopback_redis_url(
    'PILOT_RESERVATION_TEST_BROKER',
    'Reservation beat test requires a password-protected loopback Redis',
)
CELERY_BROKER_URL = _broker
CELERY_RESULT_BACKEND = None
# Preserve the actual production schedule while preventing unrelated jobs from
# touching even isolated test accounts during this focused acceptance.
CELERY_BEAT_SCHEDULE = select_celery_beat_schedule('expire-reservations')
