<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="brand/logo/pilot-horizontal-dark.svg">
  <img src="brand/logo/pilot-horizontal-light.svg" alt="Sounds.Pilot" width="355">
</picture>

<h1>领航 · 电竞陪玩门店运营平台</h1>

<p>从客户预约到陪玩接单，再到门店核账，三端围绕同一张订单协作。<br>遇到换人、退款或到账争议，沿着服务记录就能找到该核对的凭证。</p>

<p>
  <img src="https://img.shields.io/badge/SoundWave-Pilot-1856D9?style=flat-square" alt="SoundWave Pilot">
  <img src="https://img.shields.io/badge/Web-React%20%2B%20TypeScript-007588?style=flat-square" alt="Web React + TypeScript">
  <img src="https://img.shields.io/badge/Backend-Django-235249?style=flat-square" alt="Backend Django">
  <img src="https://img.shields.io/badge/License-Proprietary-414A63?style=flat-square" alt="License Proprietary">
</p>

<p><strong><a href="#start">快速开始</a> · <a href="#order">订单示例</a> · <a href="#features">三端功能</a> · <a href="docs/README.md">开发文档</a> · <a href="docs/development/32-业务开发与验收清单.md">验收清单</a> · <a href="LICENSE">许可</a></strong></p>

<img src="brand/workflow.svg" alt="Sounds.Pilot · 订单换人后按服务分段核对交接，示例数据" width="960">

</div>

**Sounds.Pilot** 是声浪为电竞陪玩门店开发的多租户运营平台。目前处于首版联调阶段。

<a id="order"></a>

## 一张订单，中途换了人，月底怎么算？

假设客户预约了 90 分钟服务。阿澈完成前 35 分钟，小满接手剩余 55 分钟。客户看到的是一张订单，接单人和财务关心的却是各自负责的那一段。

| 谁在看 | 需要回答的问题 | 核对依据 |
| --- | --- | --- |
| 客户 | 换人后还有多久，遇到问题从哪里申请售后？ | 原订单、当前进度、售后记录 |
| 陪玩 | 哪一段由我完成，报单后应得多少？ | 本人接单、服务时段、报单记录 |
| 门店运营 | 交接时有没有漏记，后续退款涉及谁？ | 派单与转单记录、服务分段、售后决定 |
| 财务 | 哪些款项已经记账，哪些已经到账？ | 关联流水、付款结果、原始凭证 |

**服务结束、确认应付和实际到账是三个时间点。** 如果付款结果暂时未知，先保留冻结状态并查证回执。示例中的分钟数仅用于说明交接，结算需按门店规则核对。详见[跨端业务状态与资金时序](docs/prd/30-跨端业务状态与资金时序.md)。

<a id="start"></a>

## 快速开始

在 Apple Silicon Mac 上准备 Colima、Docker CLI、Compose 和 Buildx。首次启动前按[本机开发指南](deploy/README.md)检查插件、挂载目录和环境配置。以下命令从仓库根目录执行，使用专用的 `colima-pilot-local` 环境。

```bash
./deploy/dev.sh Up
./deploy/dev.sh Status
./deploy/dev.sh Verify --hmr
```

启动后打开[本机入口目录](http://pilot.localhost:18080/)。先确认三个端都能访问，再用隔离测试数据走一遍预约与接单。演练请使用已登记的测试账户和测试库，避开真实资金及消息接收人。

<a id="features"></a>

## 三个工作界面

| 入口 | 适合完成的任务 | 本机示例 |
| --- | --- | --- |
| 老板端 | 客户挑选服务、预约、下单、查看进度与申请售后 | [声浪](http://sl.pilot.localhost:18080/boss/) · [兴安](http://xa.pilot.localhost:18080/boss/) |
| 陪玩端 | 陪玩人员绑定身份、接单、报单并核对收益 | [声浪](http://sl.pilot.localhost:18080/player/) · [兴安](http://xa.pilot.localhost:18080/player/) |
| 运营后台 | 按岗位处理派单、售后、资金审核与经营核算 | [统一管理后台](http://admin.pilot.localhost:18080/) |

这里的「老板」指购买服务的客户。平台和门店分别管理权限，运营人员需要在获授权的门店范围内操作。

## 多店如何一起运营

- **先确认门店。** 平台控制库管理门店目录、域名与授权。每家门店拥有独立业务库。后端核对访问域名、身份和资源归属，检查范围覆盖接口、实时连接、文件、缓存及后台任务。
- **再核对凭证。** 人民币以分记录，1 元对应 10 店币。读取旧凭证时沿用原账本精度。金额计算使用整数，积分单独核算。见[金额与统计口径](docs/prd/29-订单金额与统计口径.md)。
- **重试要能识别。** 请求标识帮助区分重复提交与新的业务动作。店内写入在本店事务中完成，外部渠道结果单独核对。需要更正已入账记录时，用补偿流水保留来龙去脉。

## 开发与验证

| 改动位置 | 技术与职责 | 从哪里验证 |
| --- | --- | --- |
| [fronted](fronted/) | React、TypeScript 与三端共用组件 | `./deploy/dev.sh TestFrontend` |
| [services/backend](services/backend/) | Django、DRF、Channels、Celery | `./deploy/dev.sh Manage check` |
| [packages/money](packages/money/) | 账本单位与金额转换 | [业务验收清单](docs/development/32-业务开发与验收清单.md) |
| [deploy](deploy/README.md) | 本机容器、依赖和环境检查 | [测试与回滚](docs/development/10-测试发布与回滚.md) |

根目录使用 pnpm 9，`fronted/` 单独使用 npm 锁文件。日常改动从 `develop` 建立 `feature/*` 分支，经 PR 回到 `develop`。发布前从 `develop` 向 `main` 提交 PR。并发、跨店隔离和真实渠道另有验收条件。

## 交付进度与文档

- **了解产品**　从[产品需求](docs/prd/README.md)查看业务规则和三端分工。
- **接手开发**　先读[开发约定](AGENTS.md)，按需查[业务内核](docs/项目内核.md)、[仓库布局](docs/architecture/README.md#repository-layout)与[贡献指南](CONTRIBUTING.md)。
- **制作海报**　按[海报技能手册](.agents/README.md)准备素材、生成海报并核对文字。
- **核对交付**　对照[开发进度](docs/development/16-开发进度.md)、[剩余任务](docs/development/18-后端剩余任务盘点.md)及[变更日志](CHANGELOG.md)。当前功能说明不能替代生产验收。

## 许可

Copyright © 2026 青岛声浪传媒有限公司。All rights reserved.

Sounds.Pilot 采用[专有许可](LICENSE)，代码、文档及设计的使用范围以书面授权为准。第三方组件、字体和素材见[第三方声明](THIRD_PARTY_NOTICES.md)。
