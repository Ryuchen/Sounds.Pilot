# CI 失败名单

[检查脚本](../../../../../scripts/check_test_baseline.py)比对完整套件日志和[当前名单](../../../../../scripts/known-failing-tests.txt)。新增失败阻断，名单不代表当前实测失败数。

仅凭完整运行中确认已修复的用例收紧名单。按脚本传入日志、退出码、`--write-baseline` 和 `--fixed-ids`，不得加入新失败。局部通过、跳过和未执行不能作为移除依据。门禁见[测试与发布](../../../10-测试发布与回滚.md#github-actions)。
