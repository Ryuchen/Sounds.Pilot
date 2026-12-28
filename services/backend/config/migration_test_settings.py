"""从空 MySQL 测试库执行压平后的初始迁移链（不加 --keepdb 时全量跑迁移）。"""
from .test_settings import *  # noqa: F403

MIGRATION_MODULES = {}
