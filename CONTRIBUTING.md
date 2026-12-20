# 贡献指南

[开发边界](AGENTS.md) · [工程布局](docs/architecture/README.md#repository-layout) · [环境与命令](deploy/README.md) · [测试选择](docs/development/10-测试发布与回滚.md)

## 分支与合并

从 `develop` 建 `feature/<主题>`，通过 PR 合回 `develop`。Actions 全绿后才可由 `develop` 提 PR 到 `main`，禁止直接推送。分支保护与 CI 均须通过。

提交遵循 Conventional Commits。PR 写清行为变化、验收证据、未验项及风险。公共契约变更附确认，资金、权限和迁移附适用的复核与恢复依据。
