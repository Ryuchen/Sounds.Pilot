# 领航（Pilot）

多租户电竞陪玩 SaaS。老板下单付款，陪玩接单并报单，门店派单、处理售后并核清账目。平台管理门店、域名和授权，各店独立使用 MySQL 业务库。

**首版开发中**　[当前进度](docs/development/16-开发进度.md) · [剩余任务](docs/development/18-后端剩余任务盘点.md) · [验收](docs/development/32-业务开发与验收清单.md)

## 开始开发

1. 从 [AGENTS.md](AGENTS.md) 开始。已知目标时直接定位代码和测试，需要业务背景时查[业务内核](docs/项目内核.md)。
2. 需要本机联调时从根目录运行 `./deploy/dev.sh Status` 核对环境。首次启动与联调见[本机指南](deploy/README.md)。
3. 按[影响范围选测](docs/development/10-测试发布与回滚.md#如何选择最小必要测试集合)，按[贡献指南](CONTRIBUTING.md)提交。

[项目文档](docs/README.md) · [工程布局](docs/architecture/README.md#repository-layout) · [三端](fronted/README.md) · [发布条件](docs/ops/deployment/RELEASE_READINESS.md)

## 许可


本项目为闭源专有软件，项目原创代码、文档和设计的使用以 [LICENSE](LICENSE) 及相关书面授权为准。第三方组件和素材适用各自的许可与版权声明，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

Copyright © 2026 青岛声浪传媒有限公司。All rights reserved.
