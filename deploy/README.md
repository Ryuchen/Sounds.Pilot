# 本机 Docker 开发与联调

从仓库根目录执行 `./deploy/dev.sh Up`。日常开发和联调使用同一台 Mac 上的 Docker Compose 项目 `pilot-docker-local`。后端、Celery worker/beat、三端 Vite、Nginx、MySQL、Redis 与测试运行器均在容器内。Mac 上的浏览器可直接访问回环入口。

## 首次准备

在 Apple Silicon Mac 上安装 Docker 客户端、Compose、Buildx 和 Colima。Homebrew 安装后将插件链接到 Docker CLI 的用户插件目录。

```sh
brew install colima docker docker-compose docker-buildx
mkdir -p ~/.docker/cli-plugins
ln -s "$(brew --prefix)/lib/docker/cli-plugins/docker-compose" ~/.docker/cli-plugins/docker-compose
ln -s "$(brew --prefix)/lib/docker/cli-plugins/docker-buildx" ~/.docker/cli-plugins/docker-buildx
./deploy/dev.sh Up
```

已有插件链接可以复用。脚本默认启动专用 Colima 配置 `pilot-local`，并使用 `colima-pilot-local` context。可用 `PILOT_DOCKER_CONTEXT` 指定已配置当前仓库挂载的本机 Docker context。首次启动拉取 ARM64 镜像、安装 Linux 依赖并执行完整迁移；配置未变时复用已有卷与凭据。

### 首次使用 Pilot 环境

按[项目标识切换说明](../docs/development/SPEC-Pilot标识统一.md)使用全新配置。已存在的本地 `deploy/docker-local/.env` 需将项目变量前缀替换为 `PILOT_`，保持原值和文件权限。新配置不会接管旧虚拟机、数据库或卷。上面的首次启动命令会初始化独立空库，请先核对环境归属。

### 排查虚拟机时钟回拨

Colima 0.10.3 配合 Lima 2.3.0 时，旧环境曾观测到容器墙钟反复回拨。若新环境复现，可在 `pilot-local` 虚拟机的 `/etc/systemd/system/lima-guestagent.service.d/60-pilot-clock.conf` 配置下列内容，限制 guest agent 写系统时钟。`systemd-timesyncd` 继续按 NTP 校时。[Lima 上游记录](https://github.com/lima-vm/lima/pull/5565)

```ini
[Service]
CapabilityBoundingSet=~CAP_SYS_TIME
```

更新虚拟机或重建配置后，用 `colima --profile pilot-local ssh -- sudo systemctl cat lima-guestagent.service` 核对覆盖文件，用 `colima --profile pilot-local ssh -- timedatectl show -p NTP -p NTPSynchronized` 核对同步状态。需要恢复 Lima 校时时，先把该文件改为 `.conf.disabled`，再在虚拟机内执行 `sudo systemctl daemon-reload` 和 `sudo systemctl restart lima-guestagent.service`。

## 五个本机入口

| 门店 | 老板端 | 陪玩端 |
| --- | --- | --- |
| 声浪电竞 | [老板端](http://sl.pilot.localhost:18080/boss/) | [陪玩端](http://sl.pilot.localhost:18080/player/) |
| 兴安电竞 | [老板端](http://xa.pilot.localhost:18080/boss/) | [陪玩端](http://xa.pilot.localhost:18080/player/) |

[入口目录](http://pilot.localhost:18080/) · [统一管理后台](http://admin.pilot.localhost:18080/)

网关发布到 `127.0.0.1:18080`，本机浏览器可解析这些 `.localhost` 名称。两家店按 Host 路由，后台登录之前保持中立。首次建店使用真实的建库归属确认、迁移和开业准备流程，两店初始状态为待配置。完成门店字典、开业自检和有效 License 后才进入营业。

初始化生成的口令保存在仅当前用户可读的 `deploy/docker-local/.env`。统一后台可用以下本机账号。短信验证码由原登录流程生成并校验，本机 Docker 专用传输仅把它放入 5 分钟有效且关闭持久化的 Redis 收件箱。调用 `./deploy/dev.sh Sms <测试手机号>` 查看当前验证码。

| 身份 | 登录账号 | 口令键 | 本机测试手机号 |
| --- | --- | --- | --- |
| 平台超管 | `pilot-local-platform` | `PILOT_PLATFORM_ADMIN_PASSWORD` | `10000000003` |
| 声浪店内超管 | `shenglang/shenglang-local-admin` | `PILOT_SHENGLANG_ADMIN_PASSWORD` | `10000000001` |
| 兴安店内超管 | `xinan/xinan-local-admin` | `PILOT_XINAN_ADMIN_PASSWORD` | `10000000002` |

## 日常命令

| 用途 | 命令 |
| --- | --- |
| 启动、查看状态、打开入口 | `./deploy/dev.sh Up` · `./deploy/dev.sh Status` · `./deploy/dev.sh Open` |
| 重启后端与 Celery、重载网关 | `./deploy/dev.sh RestartBackend` · `./deploy/dev.sh Reload` |
| 跨模块冒烟（按需） | `./deploy/dev.sh Test` |
| 两店订单和资金检查（复用隔离 MySQL） | `./deploy/dev.sh Test funds` |
| 本机联调，先确认五入口，再跑双店和三端回归 | `./deploy/dev.sh Test integration` |
| 五入口、控制库和两店库、Worker | `./deploy/dev.sh Verify` |
| 五入口 Playwright 与 Vite HMR | `./deploy/dev.sh Verify --hmr` |
| Django 和迁移一致性 | `./deploy/dev.sh Manage check` · `./deploy/dev.sh Manage makemigrations --check --dry-run` |
| 前端定向测试（相对 `fronted/`，可列多个文件） | `./deploy/dev.sh TestFrontend shared/tests/store-domains.test.ts admin/src/lib/order-export.test.ts` |
| 前端测试、类型检查、三端构建 | `./deploy/dev.sh TestFrontend` |
| 后端静态检查（未使用导入/变量、重复定义、未定义名） | `./deploy/dev.sh LintBackend` |
| SQLite 或完整迁移专项 | `./deploy/dev.sh TestSQLite [测试路径]` · `./deploy/dev.sh TestMigrations [测试路径]` |
| MySQL 单库与双店专项 | `./deploy/dev.sh TestMySQL [测试路径]` · `./deploy/dev.sh TestMulti [双店专项路径]` |
| 查日志、停止本项目 | `./deploy/dev.sh Logs [服务…]` · `./deploy/dev.sh Down` |

容器挂载仓库源码，前端修改由 Vite 自动重载。模型、迁移或依赖变更后运行 `Up`。用 `Down` 停止容器，保留 MySQL、Redis、媒体和依赖卷。首次浏览器验证额外拉取 Playwright 镜像，报告保存在 `deploy/docker-local/.runtime/hmr-results.json`。

开发用的控制库、声浪店库和兴安店库分别由 `control-db`、`store-a-db` 和 `store-b-db` 承载。MySQL 回归另用 `db`，测试账号只授予所需测试 schema 权限。Django 生成的 `test_pilot_test_…` 由测试运行器管理。同类 MySQL 回归串行复用专用库。单库入口默认执行预约数据库时钟，双店入口默认执行预约转单行锁专项。部分历史测试要求自己的独立数据库注册方式，应按对应专题的命令执行。测试进程使用独立的缓存、消息通道和媒体目录。

独立数据库容器可用于已登记的控制库或单店故障演练。当前 `Verify` 仅验证容器、域名和基础服务可用性。首版单列公众号微信 H5、短信及线下收付款的真实验收。KOOK 与企业微信集成在后续付费模块中单独排期。

**订单和资金日常检查**：用 `Test funds` 一次运行两条已选的用例，覆盖两店派单、重复请求、钱包精度切换后正常发钱，以及混合付款部分退款后保留应发金额。共用专用 Docker 测试库，在同一轮完成；每条用例仍重新准备自己的数据。不要把此命令当成真实 Celery、浏览器或发布验收。

**需要从空库检验时**：改数据库迁移、切分支导致迁移记录不一致或准备发布，按 [CI 的空 MySQL 检查](../.github/workflows/ci.yml) 和[逐店上线清单](../docs/development/10-测试发布与回滚.md#4-逐店上线)另起一次性数据库。不要清本机已有开发库或删掉日常保留的测试库。

日常回归、本机联调和发布验收按[项目测试清单](../docs/development/10-测试发布与回滚.md)执行。同一轮测试可把多个 Django 模块作为一个命令的参数，复用数据库初始化。测试之间需要不同设置或不同实际渠道时，分别留证。

[Windows/WSL 入口](esports-local/README.md)为历史环境记录。正式发布编排见 [compose](compose/README.md)，发布审批见[总体规划 M8](../docs/development/26-企业级总体规划.md#m8-生产就绪与灰度上线)。

## 许可与版权

本目录中由青岛声浪传媒有限公司依法享有权利的原创代码、文档与设计属于闭源专有内容，适用仓库根目录的 [LICENSE](../LICENSE)。除适用法律或另行书面授权允许外，不授予使用、复制、修改、部署或分发许可。

第三方组件、字体、图标及其他素材仍适用各自原有许可证和版权声明，参见[第三方说明](../THIRD_PARTY_NOTICES.md)。

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.
