# CI 失败名单

[检查脚本](../../../../../scripts/check_test_baseline.py)比对完整套件日志和[当前名单](../../../../../scripts/known-failing-tests.txt)。新增失败阻断，名单不代表当前实测失败数。2026-12-27 起完整套件在隔离 MySQL（`config.test_settings`）上执行，`known-failing-tests.txt` 已清零；下方 SQLite `--write-baseline` 与跳过项佐证分支仅为历史收紧工具保留，不再用于日常 CI。

仅凭完整运行中确认已修复的用例收紧名单。按脚本传入日志、退出码、`--write-baseline` 和 `--fixed-ids`，不得加入新失败。局部通过、跳过和未执行原则上不能作为移除依据。唯一例外：条目在完整 SQLite 全量 `-v 2` 日志中确为 `skipped`（因 `has_select_for_update` 或真实 MySQL 行锁／生命周期守卫跳过），且额外提供隔离 MySQL `-v 2` 日志与实际退出码（`--mysql-verified-log`、`--mysql-verified-exit-code`），该条目在 MySQL 日志汇总与退出码一致且状态明确为 `ok`（不得跳过、失败或缺失）；完整 SQLite 全量清单校验与名单外新失败为 0 的前置条件不变。门禁见[测试与发布](../../../10-测试发布与回滚.md#github-actions)。
