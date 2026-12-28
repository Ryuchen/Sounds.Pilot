# 上线对接凭证与配置清单

首版按[产品范围](../../development/29-首版范围和验收依赖.md#首版范围外)准备公众号微信 H5、短信和站内服务；KOOK、企业微信等付费集成渠道保持关闭（见第 2 节），不配置外发凭据；第 3 节部署凭据与第 4 节按部署方案选配的凭证（含公众号 H5 微信充值商户配置）属首版按需配置；第 5 节为交接顺序。生产值只存部署环境或 Secrets，前端只用公开标识和地址。

## 1. 当前发布方案必须准备

| 对接项 | 要准备的内容 | 项目配置位置 | 获取或准备方式 |
| --- | --- | --- | --- |
| 服务端签名 | Django Secret Key（随机密钥） | `DJANGO_SECRET_KEY` | 生成独立的高强度随机值；当前业务 JWT 默认也使用此签名配置，轮换需要考虑现有登录会话 |
| 应用数据库 | 库名、非 root 用户名、密码 | `MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`；托管方式另配 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_SSL_CA_FILE` | 数据库管理员创建应用账号并授权给项目库；内置库使用 remote + release，托管库单独使用 `deploy/compose/docker-compose.managed.yml` |
| 自建 MySQL 初始化 | root 密码 | `MYSQL_ROOT_PASSWORD` | 仅用于数据库初始化和运维，应用使用上面的非 root 密码；改环境变量不会自动修改已有库密码 |
| 正式访问地址 | API、后台、声浪和兴安的访问域名 | `PILOT_API_DOMAIN`、`PILOT_ADMIN_DOMAIN`、`PILOT_SL_DOMAIN`、`PILOT_XINAN_DOMAIN` | 准备域名、DNS 和服务器；使用 HTTPS/WSS |
| 老板和陪玩 H5 | 同源网关 | [共享请求](../../../fronted/shared/src/client.ts)和[实时连接](../../../fronted/shared/src/realtime.ts) | 核对本店域名下的 `/api/` 和 `/ws/orders/`。 |

正式模板为 [`deploy/release.env.example`](../../../deploy/release.env.example)，已列 `WECHAT_H5_APPID`、`WECHAT_H5_SECRET`、`WECHAT_H5_ALLOWED_ORIGINS`、`SMS_*` 和 `WECHAT_RECHARGE_CREDENTIALS_FILE`；旧 `WECHAT_APPID`/`WECHAT_SECRET` 已废弃（旧名称），代码读取 `WECHAT_H5_*`。微信访问、上传、下载与 socket 合法域名、隐私保护指引和真机授权也要在平台配置，不能用 Token 代替这些步骤。生产必须关闭 `WECHAT_MOCK_LOGIN`。

托管 MySQL 使用 [`deploy/managed.env.example`](../../../deploy/managed.env.example)，需要数据库平台签发的 CA 公钥证书，应用不需要数据库 root 密码或服务器证书私钥；启用方式见 [托管部署说明](../deployment/MANAGED_MYSQL_DEPLOYMENT.md)。

**无需手工准备的临时 Token：**微信 `access_token` 由服务端使用 AppID/AppSecret 获取；微信登录 `code`、手机号授权 `code` 由客户端授权流程取得；业务登录 access/refresh JWT 由领航（Pilot）服务端签发。不要把这些短期值当成永久配置填入 `.env`。

## 2. 渠道边界

首版只启用获准的公众号 H5、短信及站内通知。KOOK 和企业微信保持关闭，不配置外发凭据。首版要求服务端硬禁用外发；当前后端仍允许有权限角色在后台/API 启用 KOOK/企微并发送（`kook_dispatch.py:136-144`、`wecom_dispatch.py:50-74`、`integrations/kook_config.py:72-80`、`orders/dispatching.py:326-340`），需代码加固并补测试。规则本身保持关闭。

- 查看配置与编辑测试分权。已保存令牌不回显，留空保留原值，清除前关闭总开关。密钥轮换需核对旧密文读取和备份恢复。
- 区分服务器和文字频道编号，按顺序匹配第一条适用规则，未命中不发送。校验频道不能证明发送权限。
- 发送结果未知先核对，不因消息送达判定已派单。

## 3. 镜像构建与手动部署

以 [`.github/workflows/docker-publish.yml`](../../../.github/workflows/docker-publish.yml) 为准，镜像发布到 Docker Hub。远程部署仅在单独授权后手动触发 `workflow_dispatch`。

| GitHub Actions Secret 名称 | 内容 | 何时需要 |
| --- | --- | --- |
| `DOCKERHUB_USERNAME` | Docker Hub 账号/组织对应的登录用户名 | 推送镜像与服务器拉取私有镜像 |
| `DOCKERHUB_TOKEN` | Docker Hub 访问令牌，权限按镜像推送/拉取需要设置 | 自动镜像发布；服务器仅拉取时可另用受限凭证 |
| `DEPLOY_HOST` | 部署服务器地址 | 使用现有 SSH 部署阶段时 |
| `DEPLOY_USER` | 服务器部署账号 | 同上 |
| `DEPLOY_SSH_PRIVATE_KEY` | 与服务器已授权公钥配对的 SSH 私钥 | 同上；应使用独立部署密钥 |

工作流运行时的 `GITHUB_TOKEN` 由 GitHub 自动提供，不需要手动创建同名 Token。服务器拉取**私有源码仓库**还需要已配置好的只读 Deploy Key 或受限仓库凭证；当前脚本的 `git fetch` 依赖该访问能力。

另有非密钥仓库 Variable `PILOT_DATABASE_MODE`：`managed` 选择托管 MySQL；不设置或填 `embedded` 使用原内置数据库编排。它属于部署选项，不属于 Secret。

手动触发的 SSH 阶段要求 `/opt/pilot/.env.release`，默认使用 remote + release，GitHub 仓库 Variable `PILOT_DATABASE_MODE=managed` 时使用独立托管编排；只有 `.env.remote` 时明确停止。服务器先按 `RELEASE_READINESS.md` 准备正式配置、数据库账号及媒体持久卷，不能直接把旧开发环境文件改名视作已配置完成。镜像与服务器源码都固定到完整提交 SHA；Docker Hub Token 通过 SSH 标准输入交给 `docker login`，不拼入远程命令或写入项目环境文件。

## 4. 按部署方案选配的凭证

| 选配服务 | 可能需要的凭证 | 当前代码边界 |
| --- | --- | --- |
| 托管 Redis | 用户名/密码、TLS 地址、端口 | 缓存可配 `DJANGO_CACHE_URL`，Celery 可配 `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND`；Channels 当前使用 `REDIS_HOST` / `REDIS_PORT`，接密码或 TLS Redis 前需同步调整 Channels 配置；当前容器 Redis 仅在内部网络使用 |
| 对象存储 / CDN | 如 COS SecretId/SecretKey 或 S3 Access Key/Secret Key，以及 Bucket/Region/Endpoint | 当前使用文件系统媒体卷；只有 `DJANGO_MEDIA_BASE_URL` 不能开启对象存储上传，需要存储适配器后再配置凭证 |
| DNS 自动化 / 自带 TLS | DNS API Token，或证书及对应私钥 | 当前 Caddy 采用常规自动 HTTPS，通常不需要 DNS Token；自带证书或 DNS 验证方案另配 |
| 备份 / 监控 | 备份目标凭证、监控 DSN / 通知凭证 | 取决于选定服务；当前未绑定云服务商，不存在通用必填 Token |

人工客服收款和后台充值沿用收款凭证。公众号 H5 微信充值另用本店的商户凭据。

### 微信充值商户配置

由服务端环境变量 `WECHAT_RECHARGE_CREDENTIALS_FILE` 指向容器内只读的 JSON 文件。两份发布编排（`docker-compose.remote.yml` + `docker-compose.release.yml`、`docker-compose.managed.yml`）已将宿主机凭据目录 `WECHAT_RECHARGE_CREDENTIALS_HOST_DIR` 只读挂载到容器内 `/run/secrets/wechat-recharge`，并向全部后端进程转发 `WECHAT_RECHARGE_CREDENTIALS_FILE`；部署时把 JSON 与 `private_key_file`／`platform_key_files` 指向的 PEM 放在同一宿主机目录，变量填容器内路径（如 `/run/secrets/wechat-recharge/merchants.json`）。未配置时挂载为空目录且变量留空，后端按未配置处理。每个门店 slug 对应一组 `appid`、`mchid`、`serial`、`private_key_file`、`api_v3_key`、`platform_key_files`。`private_key_file` 与 `platform_key_files`（按微信支付公钥 ID 或证书序列号映射）都必须写**容器内绝对路径**（挂载目录下如 `/run/secrets/wechat-recharge/apiclient_key.pem`；写宿主机路径或相对文件名会在容器内找不到文件），且所有 JSON/PEM 放在同一被忽略的宿主机挂载目录内。配置 `enabled` 为 `true` 且 `appid` 与当前公众号 H5 登录配置一致时允许预下单。未配置的店沿用线下充值。

校验约束（`wallet/wechat_recharge_gateway.py`）：`mchid` 须匹配 `[0-9]{6,32}`，`appid` 须匹配 `wx[A-Za-z0-9_-]{1,30}`，同一 `mchid` 不得出现在配置文件中其他门店 slug 的配置项下；可选 `notify_host`（缺省取门店注册域名）须匹配小写 `[a-z0-9.-]+` 且按域名解析归属当前门店。以上任一不符统一报「本店微信收款配置待核对」；未配置文件或本店条目时报「本店微信收款尚未配置」。

回调使用本店注册域名上的 HTTPS 路径 `/api/wallet/wechat-recharges/notify/`，可用同店的 `notify_host` 指定回调域名。代理须把原始请求体和签名头传给 ASGI。上线验收须验证重复签名头经过代理后仍能被识别并拒绝。停开新支付可将 `enabled` 设为 `false`。保留原商户身份、验签与解密凭据及原回调域名，直到原预下单全部核对完毕。密钥文件及挂载参数按 M7 微信支付渠道验证要求登记。

## 5. 交接顺序

1. 核对服务器、域名、数据库和服务端密钥，填写私有配置。验证已授权渠道，未开通的渠道保持关闭。
2. 按授权范围设置镜像和 SSH 凭据。轮换后同步全部 Web、Worker 和相关任务，密钥不得进入源码、截图或前端变量。
3. 按[发布门禁](../deployment/RELEASE_READINESS.md)留存各渠道、登录与资金验收证据。令牌失效或机器人失权先修复配置，再查原发送结果，未知时不重发。
