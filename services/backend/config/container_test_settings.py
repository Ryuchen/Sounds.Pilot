"""Real MySQL regression tests alongside the running local Compose application.

Test database IDs can overlap the application's IDs. Never deliver test tasks
or notifications to the application's Redis worker and WebSocket consumers.
The deployed HTTP smoke and queue checks use normal config.settings separately.
"""
from .mysql_test_settings import *  # noqa: F403
from .test_isolation import isolated_temp_media_root, plain_in_memory_isolation

globals().update(plain_in_memory_isolation())

# The web container also mounts the application's media volume. Test uploads
# belong to this test process and must never share that persistent directory.
MEDIA_ROOT = isolated_temp_media_root('pilot-container-test-media-')
