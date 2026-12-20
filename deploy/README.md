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

## 移动仓库目录

仓库移动后，Colima 挂载和 Compose 容器可能还指向旧目录。先运行 `./deploy/dev.sh Status`。若提示项目属于另一工作目录，保留归属检查，按以下顺序核对。

1. 运行 `git rev-parse --show-toplevel`，用 `colima ssh --profile pilot-local -- mount` 核对宿主机目录。用 `docker --context colima-pilot-local ps -a --filter label=com.docker.compose.project=pilot-docker-local --format '{{.Names}} {{.Label "com.docker.compose.project.working_dir"}}'` 查旧容器。
2. 核对原 `.env`、控制库、两家店库、测试库和数据卷。确认没有其他使用者后，先备份配置、数据库、媒体和 Redis，验证可读性。无法确认归属时停止迁移。
3. 限定 `pilot-local` 实例，将仓库的可写挂载改到新根目录。保留原 Compose 项目名和卷，仅重建已核实的本项目容器，包含 `test` 配置里的 `db`。核对新容器的目录、原卷创建时间和各库表清单，禁止清库、删卷或重置 Colima。
4. 从新根目录运行 `./deploy/dev.sh Status`、`./deploy/dev.sh Up`、`./deploy/dev.sh Manage check` 和 `./deploy/dev.sh Verify --hmr`。确认三库独立、五个入口能访问且支持热更新。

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

## 回收构建缓存

在仓库根目录执行。第一条预览候选目录及 Docker 用量，第二条实际回收。Docker 显示的可回收总量包含未满 7 天的缓存，实际回收量看执行结果。

```sh
python3 deploy/clean-build-cache.py
python3 deploy/clean-build-cache.py --apply
```

- Vite 仅检查本机 `fronted` 及各工作区、`pilot-docker-local` 依赖卷中 `node_modules` 下的 `.vite` 和 `.vite-temp`。目录及内容 7 天未更新才回收。检测到本机 Vite、正在挂载的卷、符号链接或嵌套挂载时跳过对应范围。保留依赖包、构建交付物及数据卷。
- Docker 仅针对 `colima-pilot-local` 专用构建器，清理至少 168 小时未使用的 BuildKit 缓存，预留 4 GB。不会主动启动虚拟机、停止服务或清理其他 context。构建缓存按构建器管理，同一构建器不要混用其他项目。
- 本次测试的 Mac 已单独设置 Codex 每周一 04:30（上海时间）执行，使用本机固定副本并校验摘要。克隆仓库不会自动启用定时任务。更新维护脚本时需同步固定副本和任务中的 SHA-256。

## Kiri 对照测试

2026-12-12 在同一台 Apple Silicon Mac 上用 `02045c37` 做对照。日常继续使用 Colima。Kiri 热更新更快，容器空闲 CPU 更低，但未观察到内存节省，整套服务还需从空库复测。

| 项目（中位数） | 每组样本数 | A · Colima 0.10.3 | B · Kiri 0.3.2 |
| --- | ---: | ---: | ---: |
| Node 容器启动至退出 | 8 | 203.34 ms | 25.90 ms |
| 后台首页 HTML | 60 | 3.67 ms | 2.99 ms |
| Vite 热更新通知 | 15 | 706.00 ms | 403.00 ms |
| 后台 tsc + Vite 构建 | 3 | 24.54 s | 23.05 s |
| 空闲 CPU（单核） | 5 | 12.31 % | 7.63 % |
| 空闲内存工作集 | 5 | 2348.48 MiB | 2932.55 MiB |
| 空闲匿名内存 | 5 | 2270.36 MiB | 2303.07 MiB |

**怎样复测**　分别在 `colima-pilot-local` 和 `kiri` 指定 8 核、14 GiB。两份源码快照用不同的 Compose 项目、凭据、卷和回环端口（18181、18182）。从 A 导出 ARM64 镜像到 B，对比 6 个镜像的文件系统层，使用同一份不含 Vite 缓存的 Linux 依赖。不要把日常开发库挂进测试组。

- 预热后交替执行 `docker run --rm --network none --pull never node:22-bookworm-slim node --version`、读取网关后台 HTML 和容器内 `npm run build --workspace @xa/fronted-admin`。计时包含命令启动和退出。两边均用 Buildx 复制并导出锁文件核对内容。
- 按[浏览器探针](esports-local/verify-hmr.cjs)对五个入口各跑三轮。只触碰副本中 CSS 的修改时间，等待真实 WebSocket 更新帧，按 100 毫秒轮询。确认源码内容未变，未发起业务写入。HTML 耗时不含渲染和 API。
- 构建后连续取 5 个约 12 秒的空闲窗口。汇总各组 4 个 MySQL、2 个 Redis、3 个 Vite 和网关的 cgroup 数据。CPU 按单核 100% 计算，工作集取 `memory.current - inactive_file`。末次采样三端 Vite 工作集合计约 607 和 1155 MiB。A 所在虚拟机还运行原开发环境，Docker 版本也不同（29.5.2 和 27.5.1）。结果仅代表本次容器负载，无法推断整机功耗和内存差异。

**验收范围**　两组都通过 4 项 MySQL 并发测试（预约时钟、多人完成、充值凭证），单独重启测试 MySQL 后，实例标识、558 张表和 830 条迁移记录均保持不变。两组正常启动都在[首位管理员开户](../services/backend/stores/provisioning.py)中断。后续只单独启动网关验证前端，没有完成新店后端、Celery 和双店业务联调。修复开户后先复测整套启动，再评估切换。测试结束后回收两组临时资源，原开发环境保留。

## 许可与版权

本目录中由青岛声浪传媒有限公司依法享有权利的原创代码、文档与设计属于闭源专有内容，适用仓库根目录的 [LICENSE](../LICENSE)。除适用法律或另行书面授权允许外，不授予使用、复制、修改、部署或分发许可。

第三方组件、字体、图标及其他素材仍适用各自原有许可证和版权声明，参见[第三方说明](../THIRD_PARTY_NOTICES.md)。

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.
