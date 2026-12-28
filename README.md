<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="brand/logo/pilot-horizontal-dark.svg">
  <img src="brand/logo/pilot-horizontal-light.svg" alt="Sounds.Pilot" width="355">
</picture>

<h1>领航 · 电竞陪玩门店运营管理系统</h1>

<p>一套多租户门店管理系统，覆盖建店授权、充值入账、派单履约、售后退款、分成结算、线下提现与门店工资核算。<br>三端围绕同一张订单协作，逐段记录履约与资金去向，按原凭证核对收支。</p>

<p>
  <img src="https://img.shields.io/badge/SoundWave-Pilot-1856D9?style=flat-square" alt="SoundWave Pilot">
  <img src="https://img.shields.io/badge/Backend-Django%206.0%20%2B%20DRF-235249?style=flat-square" alt="Backend Django 6.0 + DRF">
  <img src="https://img.shields.io/badge/Frontend-React%2019%20%2B%20TypeScript-007588?style=flat-square" alt="Frontend React 19 + TypeScript">
  <img src="https://img.shields.io/badge/License-Proprietary-414A63?style=flat-square" alt="License Proprietary">
</p>

<p><strong><a href="#boundary">系统定位</a> · <a href="#start">快速开始</a> · <a href="#workflow">核心业务闭环</a> · <a href="#stack">技术与仓库结构</a> · <a href="#test">开发与测试</a> · <a href="docs/README.md">产品规则文档</a> · <a href="LICENSE">许可</a></strong></p>

<img src="brand/workflow.svg" alt="Sounds.Pilot 订单换人后按服务分段核对交接示意" width="960">

</div>

**Sounds.Pilot（领航）** 是面向电竞陪玩门店的多租户运营管理系统。当前处于首版联调阶段，首版采用空库初始化，不接旧线上数据。系统按门店隔离数据库与访问入口：老板端给购买服务的客户使用，陪玩端给服务提供人员使用，运营后台按岗位处理派单、售后、审核与经营核算，平台侧管理门店目录、授权档位与 License。

---

<a id="boundary"></a>

## 系统定位与边界

本系统是门店的**业务与账务管理工具**，不是银行交易系统，也不是实名安全认证系统。在阅读和修改代码前，请先明确以下口径：

- **资金线下收付、系统登记核对**：日常充值和提现在线下完成收付后，由系统登记凭证、审核入账并核对流水。在线收款仅限**可选的公众号 H5 充值**。系统不设资金监管账户，不接银行清算、不接自动打款。第三方在线支付只记录渠道回执，不代替线下到账核对。
- **证件仅留档人工审核**：身份和证件材料只加密保存供人工查看审核，不接身份证核验、人脸识别、OCR、实名准入开关或银行卡验证。
- **陪玩强制绑定微信**：陪玩接单前必须绑定微信并获取首次微信头像（依赖公众号微信 H5 配置）。未配置公众号 H5 时，老板端下单与线下充值照常可用，但未绑定微信的新陪玩无法完成绑定和接单。
- **首版外部群渠道硬禁用**：KOOK 派单、企业微信群机器人派单与 KOOK 积分属于后续付费模块，首版服务端硬禁用启用与外发（返回 `409 FIRST_RELEASE_EXTERNAL_CHANNEL_DISABLED`），前端相关配置入口已下线。客服资料中的企业微信客服链接（`wecom_service_url`）只是给用户的咨询联系方式，不属于群机器人外发。

---

## 角色与工作界面

系统中的「老板」专指**购买陪玩服务的客户**。平台管理员与门店岗位分别授权，门店运营人员只能在获授权的门店范围内操作。

| 界面 | 使用对象与主要职责 | 本机示例入口 |
| --- | --- | --- |
| 老板端 | 客户挑选服务、预约/下单、查看进度、确认与申请售后、线下/可选 H5 充值 | [声浪老板端](http://sl.pilot.localhost:18080/boss/) · [兴安老板端](http://xa.pilot.localhost:18080/boss/) |
| 陪玩端 | 陪玩绑定微信、维护接单状态、抢单/接单、履约上报、报单与收益查看 | [声浪陪玩端](http://sl.pilot.localhost:18080/player/) · [兴安陪玩端](http://xa.pilot.localhost:18080/player/) |
| 运营后台 | 门店岗位处理派单、房间履约、售后、充值/退款审核、工资绩效与配置 | [统一管理后台](http://admin.pilot.localhost:18080/) |
| 平台侧 | 平台超管与平台财务维护门店目录、License 档位与授权、跨店只读订单核对 | 统一管理后台内的平台授权与门店管理入口 |

入口汇总页：[http://pilot.localhost:18080/](http://pilot.localhost:18080/)。两家示例门店按域名（Host）路由到各自独立业务库。

---

<a id="workflow"></a>

## 核心业务闭环与功能组成

主流程是**一条可核对的账务与履约链**：

> 建店初始化与开业自检 → License 激活与开业 → 线下充值登记/审核入账 → 客户下单（余额/店存卡/可选 H5 充值来源）→ 派单、抢单或预约 → 履约计时、转单接替、服务加购 → 完工报单与审核评价 → 售后退款/免单/赔付 → 分成结算与平台服务费计提 → 收益提现审核（线下打款登记）与门店工资绩效结算

| 模块组 | 已包含的主要能力 | 规则入口 |
| --- | --- | --- |
| 门店、权限与授权 | 一店一库与域名/令牌/文件/缓存/任务隔离；平台角色与门店岗位权限；License 档位（BASIC / PRO / ULTRA）、激活/续期/升降档、配额与增值功能拦截；证照材料留档审核；简化后的三步闭店流程 | [门店](docs/prd/门店.md) · [授权](docs/prd/授权.md) |
| 充值、钱包与店存卡 | 线下凭证充值与赠送审批入账；本金/赠送/赔付等分类账本；可选公众号 H5 充值；店存卡开卡/续充、折扣与受限本金、按规则退卡（首版支持开工前全退等受控路径） | [交易](docs/prd/交易.md) · [店存卡](docs/prd/店存卡.md) · [资金](docs/prd/资金.md) |
| 下单与派单 | 自助下单、客服代下、指定陪玩；公开抢单池（单/组队窗口、准入排序）、预约占档与改派、试音代派；通行证与可见延迟配置；客服直接指定下单改派收口 | [交易](docs/prd/交易.md) · [履约](docs/prd/履约.md) |
| 履约、转单与加购 | 房间创建与确认计时、房间异议暂停/恢复；按时长或按局提前完成；转单与接替（每席次数限制、按段分摊）；服务中加购报价、付款与负责人交接；报单凭证、审核与评价 | [履约](docs/prd/履约.md) · [交易](docs/prd/交易.md) |
| 售后、退款与赔付 | 取消与协商退款；按原付款构成比例冲回本金/赠送/积分；结算后收益追回与限制；免单审批；赠单登记与追缴；退款缺口保护 | [交易](docs/prd/交易.md) · [资金](docs/prd/资金.md) |
| 分成、结算与平台费用 | 比例/固定分成与转单分摊、收益冻结期释放、跨期退款冲回；门店承担与补资登记；平台原价服务费计提与跨月冲回 | [资金](docs/prd/资金.md) |
| 提现、工资与经营核算 | 提现申请冻结 → 初审 → 平台财务终审 → 线下打款登记与错额核对；工资方案、派单与夜班提成、绩效、月度确认快照、跨月退款结转；ROI 与经营成本核算 | [资金](docs/prd/资金.md) · [经营](docs/prd/经营.md) |
| 会员与经营玩法 | VIP 等级与折扣成长、月券/通用券；积分商城、转盘抽奖、签到补签全勤、生日倍率；喜报播报、成就榜单、邀请奖励、关注门店、动态/评论/打赏审核、招聘培训与考试、通行证等（按配置开关和 License 增值授权启用） | [经营](docs/prd/经营.md) · [配置](docs/prd/配置.md) |
| 消息、内容与平台工具 | 站内消息与客服会话（领取/转交/卡片）、WebSocket 实时通知；公众号 H5 价目表/须知/介绍页与发布撤回；CSV 导出与导出审计；SaaS 模块购买申请与品牌配置、私人定制走线下合同 | [配置](docs/prd/配置.md) · [页面](docs/prd/页面.md) |

### 多店与资金基本原则

- **一店一库**：平台控制库管理门店目录、域名与授权，每家门店拥有独立业务库。域名、令牌、对象文件、缓存和后台任务都限定在本店范围，禁止跨店复制客户或资金。
- **金额禁浮点**：人民币按分、店币按整数最小账务单位计算，**1 元 = 10 店币**。逐笔保留原付款单位与换算快照，按原单位复算。
- **按序加锁与幂等**：本店写入在本地事务中完成，按固定顺序加锁、重算、幂等入账并写 outbox。外部请求带 `client_request_id` 去重，超时先核对结果再决定是否重试，已入账错误只做补偿或前向冲正。

---

<a id="stack"></a>

## 技术栈与仓库结构

| 层级 | 技术选型 |
| --- | --- |
| 后端 | Python 3.13、Django 6.0、Django REST Framework、Channels（WebSocket）、Celery、MySQL 8（`pymysql`）、Redis、SimpleJWT |
| 前端 | React 19、TypeScript 5.9、Vite 6、Tailwind CSS 4、shadcn 组件体系（三端各自响应式适配） |
| 测试与检查 | Django `unittest`（统一跑隔离 MySQL）、`node:test`、Playwright（端到端/HMR 验收）、`ruff`（后端静态门禁） |
| 本机运行环境 | Colima + Docker Compose（项目名 `pilot-docker-local`，Docker context `colima-pilot-local`） |
| 包管理 | 根目录 pnpm 9（`engines.node >= 22.12.0`），`fronted/` 使用 npm workspaces 与独立锁文件 |

| 目录 | 内容说明 |
| --- | --- |
| [fronted/](fronted/) | 三端前端 monorepo：`admin`（运营后台）、`boss`（老板端）、`provider`（陪玩端）、`shared`（共享组件、金额与域名工具） |
| [services/backend/](services/backend/) | Django 后端服务：`stores`（门店/License/目录）、`club_accounts`、`users`、`orders`、`wallet`、`engagement`（会员/积分/营销）、`console`（后台配置/工资/ROI/权限）、`chat`、`site_messages`、`integrations`（微信支付/外部渠道封装）、`common` 等业务与支撑 app |
| [packages/money/](packages/money/) | 共享金额与单位转换逻辑及自检 |
| [deploy/](deploy/) | 本机 Docker Compose、镜像、Caddy 网关配置与统一入口脚本 `deploy/dev.sh` |
| [scripts/](scripts/) | 业务联调脚本、架构/摘要/基线检查脚本与 Playwright 浏览器验收脚本 |
| [docs/](docs/) | PRD 规则文档、接口与页面索引、验收场景、开发与发布规范、运维说明 |
| [brand/](brand/) · [.agents/skills/](.agents/skills/) | 品牌 Logo 与流程示意图、电竞海报制作 Skill |

---

<a id="start"></a>

## 快速开始（本机 Docker 开发）

在 Apple Silicon Mac 上安装 Docker CLI、Compose、Buildx 与 Colima，并链接好 Compose/Buildx 插件（完整步骤见 [deploy/README.md](deploy/README.md)）：

```bash
brew install colima docker docker-compose docker-buildx
mkdir -p ~/.docker/cli-plugins
ln -s "$(brew --prefix)/lib/docker/cli-plugins/docker-compose" ~/.docker/cli-plugins/docker-compose
ln -s "$(brew --prefix)/lib/docker/cli-plugins/docker-buildx" ~/.docker/cli-plugins/docker-buildx
```

从仓库根目录启动并检查：

```bash
./deploy/dev.sh Up
./deploy/dev.sh Status
./deploy/dev.sh Verify --hmr
```

1. 启动后访问 [入口目录](http://pilot.localhost:18080/)、[统一管理后台](http://admin.pilot.localhost:18080/) 和两店老板端/陪玩端链接。首次启动会初始化空库，两店初始为待配置状态，需按开业准备配置字典、完成开业自检并激活有效 License 后才营业。
2. 初始账号口令保存在仅当前用户可读的 `deploy/docker-local/.env`（平台超管、声浪/兴安店内超管三个账号，详见 [deploy/README.md 的本机账号表](deploy/README.md#五个本机入口)）。
3. 本机 Docker 环境短信验证码不对外发送，写入短期内存 Redis 收件箱，用 `./deploy/dev.sh Sms <测试手机号>` 查看。

日常运维命令：

```bash
./deploy/dev.sh Status            # 查看容器与归属
./deploy/dev.sh RestartBackend    # 重启后端与 Celery
./deploy/dev.sh Reload            # 重载网关
./deploy/dev.sh Logs              # 查看日志
./deploy/dev.sh Down              # 停止本项目容器（保留数据库卷，不重置 Colima）
```

---

<a id="test"></a>

## 开发与验证命令

后端改动默认以 `services/backend/` 为主，统一通过根目录 `./deploy/dev.sh` 在隔离 Docker 环境执行。**测试严禁使用 SQLite，全部使用隔离 MySQL**（库名带 `test_pilot_test_` 前缀，测试账号只授予测试库权限）。开发库运行在独立的 `control-db` / `store-a-db` / `store-b-db` 容器上，任何测试或清理都不得清空、重建开发库或触碰共享 Redis。

| 目的 | 命令 |
| --- | --- |
| Django 系统检查 | `./deploy/dev.sh Manage check` |
| 迁移与模型一致性 | `./deploy/dev.sh Manage makemigrations --check --dry-run` |
| 后端静态检查（`ruff`） | `./deploy/dev.sh LintBackend` |
| MySQL 常规回归（可传多个模块） | `./deploy/dev.sh TestUnit <测试模块>` |
| 全新库初始迁移链验证（非 keepdb） | `./deploy/dev.sh TestMigrations <测试模块>` |
| 单库 / 双店并发专项 | `./deploy/dev.sh TestMySQL` · `./deploy/dev.sh TestMulti` |
| 独立控制面与物理店库隔离 | `./deploy/dev.sh TestIsolated <测试模块>` |
| 日常跨模块冒烟 / 订单资金精选检查 | `./deploy/dev.sh Test` · `./deploy/dev.sh Test funds` |
| 前端类型检查、单测、构建 | `pnpm run typecheck` · `npm --prefix fronted test` · `./deploy/dev.sh TestFrontend` |
| 前端 lint（基线门禁） | `npm --prefix fronted run lint` |
| 文档规则、编号与本地链接检查 | `python3 docs/check.py` 与 `git diff --check` |

测试选型原则：按改动影响面选最小必要测试集合，资金、并发和跨店用例在 MySQL 下串行跑同一专用库（`TestUnit` 默认 `--keepdb` 复用测试库）。改模型或迁移后执行 `./deploy/dev.sh Up` 更新容器。完整测试说明见 [测试发布与回滚](docs/development/10-测试发布与回滚.md)。

---

## 迁移与数据约定

- **首版空库初始化**：不接旧线上数据库或旧线上接口。历史迁移链已压平为各 app 的初始迁移和按 app 划分的初始种子迁移（共 31 个自有迁移文件），新建门店和新建测试库直接从当前模型建表并写入初始种子。
- **模型变更流程**：修改模型后生成对应增量迁移，保持 `./deploy/dev.sh Manage makemigrations --check --dry-run` 通过；压平迁移文件本身只用于全新空库正向建库，不支持反向回滚到 `zero`。
- **迁移保护**：清库、删卷、删除分支、强推、生产部署等不可逆操作必须先取得明确授权。不删除或重置他人的本地开发数据。

---

## 分支、提交与协作规范

1. 从 `develop` 切出 `feature/<主题>` 分支，完成后向 `develop` 提 PR，通过快速检查与复核后合入。
2. 仅在从 `develop` 向 `main` 提交 PR 时跑完整回归，**禁止直接推送 `main`**；日常开发也不要在未授权时直接推送 `develop`。
3. 提交信息遵循 [Conventional Commits](CONTRIBUTING.md#分支与合并)。
4. 业务规则变更同步修改 `docs/prd/` 对应 PRD 和验收编号；页面/权限/接口改动同步相关索引，保证 `python3 docs/check.py` 通过。
5. 代码与协作约定以根目录 [AGENTS.md](AGENTS.md) 和 [CONTRIBUTING.md](CONTRIBUTING.md) 为准；前端设计遵循 [fronted/DESIGN.md](fronted/DESIGN.md) 和 [DESIGN_SYSTEM.md](docs/DESIGN_SYSTEM.md)。

## 文档导航

- **产品规则总索引**：[docs/README.md](docs/README.md) —— 按动作查交易、履约、资金、授权、店存卡、配置与经营规则。
- **接口与页面索引**：[接口.md](docs/development/接口.md) · [页面动作对照.md](docs/development/页面动作对照.md) · [页面.md](docs/prd/页面.md) · [配置.md](docs/prd/配置.md) · [验收场景.md](docs/prd/验收场景.md)。
- **进度与验收**：[功能状态与验收要求](docs/development/18-功能状态与验收要求.md) · [业务开发与验收清单](docs/development/32-业务开发与验收清单.md) · [首版范围与验收依赖](docs/development/29-首版范围和验收依赖.md)。
- **本机与运维**：[本机开发指南](deploy/README.md) · [部署编排说明](deploy/compose/README.md) · [首版里程碑与业务依赖](docs/development/26-首版里程碑门禁与业务依赖.md)。
- **电竞海报制作**：使用仓库自带的 `.agents/skills/esports-club-posters` 技能或参考 [.agents/README.md](.agents/README.md)。

---

## 许可与版权声明

Copyright © 2026 青岛声浪传媒有限公司。All rights reserved.

Sounds.Pilot（领航）采用[闭源专有许可](LICENSE)。`package.json` 中的 `UNLICENSED` 仅为保留权利标记，**不代表本软件使用 The Unlicense 或进入公有领域**。代码、文档、设计的使用、复制与部署须取得著作权人事先书面授权。第三方组件、字体和素材的使用说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
