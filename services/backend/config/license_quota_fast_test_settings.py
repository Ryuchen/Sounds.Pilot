"""Quota regression on two MySQL databases; uses full migration chain (--keepdb reuses)."""
from .multitenant_test_settings import *  # noqa: F403

MIGRATION_MODULES = {}
