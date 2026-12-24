# 三端账号与登录

老板端、陪玩工作台和管理后台共用 `ClubAccount` 业务账号。账号、角色、门店、订单、钱包和权限仍由后端决定，微信身份按渠道和门店核验。区分[老板注册](../docs/prd/门店.md#身份与权限)、[陪玩绑定](../docs/prd/履约.md#接单资格)和[后台身份消歧](../docs/prd/门店.md)，不得跨店合并账号或自动提权。

## 登录方式

### 账号密码与二次验证

- 老板和陪玩使用 [password-login](../services/backend/users/urls.py)，`POST /api/users/password-login/` 分别传 `audience=boss`、`audience=provider`。店内后台用 [`/api/admin/auth/password-login`](../services/backend/console/urls.py)，平台身份单独授权。
- 未绑定 OTP 时使用已验证手机号接收短信。已绑定时默认验证动态口令，可切换短信。验证码只存摘要，验有效期、冷却、错误次数和改密失效。改手机号清除旧验证状态。
- [老板注册与找回](../docs/prd/门店.md#身份与权限)分别核验本店手机号与账号归属。普通浏览器从[登录页](boss/src/business/login.tsx)进入注册，按本店手机号收取短信。更换号码后重新验证。注册结果不明时，先用原账号登录核对，不能重复注册。
- 找回密码从本店登录页进入。已绑验证器的老板还须动态口令或未用恢复码。成功后本店旧会话失效，使用新密码重新登录。详见[找回密码接口](../docs/development/接口.md#找回密码)。
- [后台登录](../docs/prd/门店.md#身份与权限)前不选店，多身份先消歧，换身份重登。员工未绑微信也可用密码完成验证，绑定后才能使用微信快捷登录。[陪玩接单资格](../docs/prd/履约.md#接单资格)另验。

### 微信授权

- 老板端和陪玩端使用 `/api/users/h5-login/start|callback|status/`。
- 管理后台使用 `/api/admin/auth/h5-login/start|callback|status`。
- 网页只获得短期登录票和微信官方授权地址。回调完成后，业务 JWT 只返回给持有私密 `poll_token` 的原页面。
- H5 和未来微信开放平台的 `openid` 分开保存为 `WechatIdentity`；同一账号可有多个渠道身份，微信返回 `unionid` 时一并保存。
- 陪玩和后台账号不会因 H5 授权自动创建。仅老板端登录用途（`audience=boss`、`purpose=login`）且该微信尚未绑定本渠道 H5 身份时，授权通过后才会自动创建老板账号（仍需满足门店钱包写入门禁等条件）；手机号验证和密码设置按后续安全流程完成。

首版统一按公众号 H5 网页授权验收：链接进入与扫码打开授权链接走同一套 `/h5-login/` 流程（与 [PRD D09](../docs/prd/门店.md#身份与权限)、[T25](../docs/prd/验收场景.md#验收03) 一致）；微信开放平台扫码登录不在首版验收范围。未配置的渠道不能显示授权成功，隔离回调不能证明真实微信内能力可用。

## 配置

公众号网页授权使用独立配置，不能与开放平台凭据混用：

- `WECHAT_H5_APPID`
- `WECHAT_H5_SECRET`
- `WECHAT_H5_ALLOWED_ORIGINS`：允许完成授权后返回的网页来源，多个来源用英文逗号分隔。
- `WECHAT_H5_APPID`／`WECHAT_H5_SECRET` 缺省时，代码回退读取 `WECHAT_OFFICIAL_APPID`／`WECHAT_OFFICIAL_SECRET`（不读取旧名 `WECHAT_APPID`／`WECHAT_SECRET`）。
- `settings.WECHAT_H5_API_ORIGIN`：微信回调接口的公网 HTTPS 来源。注意 `users/h5_login.py` 读取的是 Django `settings.WECHAT_H5_API_ORIGIN`，而当前 `config/settings.py` 尚未从同名环境变量注入该设置——仅在环境中导出 `WECHAT_H5_API_ORIGIN` 不会生效，需代码补齐 settings 映射或在部署设置中显式覆盖。

本机隔离环境的私有凭据只写入 `.tools/fronted-acceptance/runtime.private.json`，不进入前端、源码、镜像或 Git。生产凭据必须由部署环境独立注入。

短信继续使用 `SMS_SECRET_ID`、`SMS_SECRET_KEY`、`SMS_APP_ID`、`SMS_TEMPLATE_ID`、`SMS_SIGN_NAME` 和可选 `SMS_REGION`。

## 既有隔离验收边界

后端测试执行真实视图、模型、数据库、微信身份和 JWT，仅隔离微信换码与短信发送两个外部依赖。浏览器验收使用真实密码和页面表单，测试驱动只完成隔离 H5 回调，不注入业务令牌。

这些结果不代表微信公众平台回调域名、真实微信客户端、真实短信送达或公网 HTTPS 已完成。上线前仍需配置公众号网页授权域名、合法回调地址、正式短信模板，并在微信内做一次真机验证。
