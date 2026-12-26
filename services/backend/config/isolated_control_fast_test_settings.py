"""Fast-check entry on MySQL: uses full migration chain (partial syncdb violates FK order)."""
from .isolated_control_test_settings import *  # noqa: F403

MIGRATION_MODULES = {}
