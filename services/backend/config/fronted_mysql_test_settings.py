"""Real MySQL regression DB, with no shared cache, notifications, tasks or media."""
from .fronted_acceptance_settings import *  # noqa: F403
from .test_isolation import isolated_temp_media_root, plain_in_memory_isolation

globals().update(plain_in_memory_isolation(include_store_channel=False))
MEDIA_ROOT = isolated_temp_media_root('pilot-fronted-mysql-test-')
