"""Use a private, expiring Docker-only SMS outbox with the real login flow."""
import os

if os.environ.get('DJANGO_SETTINGS_MODULE') != 'config.docker_dev_settings':
    raise RuntimeError('Local SMS transport requires the Pilot Docker development stack.')

from config.asgi import application  # noqa: E402,F401
