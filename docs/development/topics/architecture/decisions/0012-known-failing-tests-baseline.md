# CI 失败名单

[检查脚本](../../../../../scripts/check_test_baseline.py)比对完整套件日志和[当前名单](../../../../../scripts/known-failing-tests.txt)。新增失败阻断，名单不代表当前实测失败数。2026-12-27 起完整套件在隔离 MySQL（`config.test_settings`）上执行，`known-failing-tests.txt` 已清零；下方 SQLite `--write-baseline` 与跳过项佐证分支仅为历史收紧工具保留，不再用于日常 CI。

仅凭完整运行中确认已修复的用例收紧名单。按脚本传入日志、退出码、`--write-baseline` 和 `--fixed-ids`，不得加入新失败。局部通过、跳过和未执行原则上不能作为移除依据。自 2026-12-27 起完整套件统一在一次性 MySQL 库执行（原 SQLite 全量口径废止）；脚本保留 `--mysql-verified-log` 历史兼容参数及原有严格校验（只接受完整日志与明确 `ok` 状态），当前基线为 0 条且完整运行须为 0 新失败。门禁见[测试与发布](../../../10-测试发布与回滚.md#github-actions)。
