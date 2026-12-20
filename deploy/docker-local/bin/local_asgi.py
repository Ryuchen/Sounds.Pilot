"""Use a private, expiring Docker-only SMS outbox with the real login flow."""
from datetime import datetime, timezone
import json
import os

from redis import Redis
from redis.exceptions import RedisError

if os.environ.get('DJANGO_SETTINGS_MODULE') != 'config.docker_dev_settings':
    raise RuntimeError('Local SMS transport requires the Pilot Docker development stack.')

from users import sms_transport


def send_local_sms(phone, code):
    try:
        with Redis(host='sms-outbox',
                   socket_connect_timeout=2, socket_timeout=2) as outbox:
            outbox.setex(f'pilot:sms:{phone}', 300, json.dumps({
                'transport': 'local-only',
                'code': code,
                'created_at': datetime.now(timezone.utc).isoformat(),
            }))
    except RedisError:
        raise sms_transport.SmsUnavailable('本机短信收件箱暂时不可用') from None


sms_transport.send_verification_code = send_local_sms

from config.asgi import application  # noqa: E402,F401
