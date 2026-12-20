"""Disposable two-store database and registered Redis for the birthday worker test."""
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import redis

from config.test_isolation import fast_migration_modules
from config.transport_test_settings import *  # noqa: F403

MIGRATION_MODULES = fast_migration_modules()

_endpoint = urlparse(CELERY_BROKER_URL)  # noqa: F405
_pid = int(os.environ.get('PILOT_BIRTHDAY_TEST_REDIS_PID', '0'))
if _pid <= 0 or any(os.environ.get(name) for name in (
        'CELERY_BROKER_URL', 'CELERY_BROKER_READ_URL', 'CELERY_BROKER_WRITE_URL', 'CELERY_RESULT_BACKEND')):
    raise RuntimeError('Birthday worker test requires its own registered Redis process')
with redis.Redis.from_url(CELERY_BROKER_URL, socket_connect_timeout=1, socket_timeout=1) as _client:  # noqa: F405
    _server = _client.info('server')
if (_server['process_id'], _server['tcp_port']) != (_pid, _endpoint.port):
    raise RuntimeError('Birthday worker test Redis does not match the registered process')

_first_db = Path(DATABASES['default']['NAME'])  # noqa: F405
_second_db = _first_db.with_name(_first_db.stem + '-store-b.sqlite3')
if (not re.fullmatch(r'asgi-reservation-birthday-[0-9a-f]{32}\.sqlite3', _first_db.name)
        or _second_db.is_symlink()):
    raise RuntimeError('Birthday worker test requires dedicated database files')
DATABASES = {**DATABASES, 'store_b': {  # noqa: F405
    'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(_second_db), 'TEST': {'NAME': str(_second_db)},
}}
STORE_DATABASE_ALIASES = ('store_b',)
CELERY_RESULT_BACKEND = CELERY_BROKER_URL  # noqa: F405
CELERY_WORKER_ENABLE_REMOTE_CONTROL = False
if os.environ.get('PILOT_BIRTHDAY_TEST_MISSING_CHANNEL_LAYER') == '1':
    # Keep the broker serving jobs while the first worker has no notification layer.
    CHANNEL_LAYERS = {}
    CELERY_TASK_DEFAULT_QUEUE = 'birthday-failure'
else:
    CELERY_TASK_DEFAULT_QUEUE = 'birthday-recovery'
