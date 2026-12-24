# 历史专项审计

按原测试版本核对当时可复现的问题。早期超额分账、零收益回落和钱包寻址风险见[逻辑排查](#2026-08-03-系统逻辑排查)。复验请对照[当前缺口](../../development/18-后端剩余任务盘点.md)。

## 按事项查原始记录

以下链接指向各次验收的原文，含复现条件、结果和未验范围。离线查证用 `git grep -n 关键词 5367bb26ee6d -- docs/history/audits`。

<a id="admin_function_audit"></a>

### [管理端功能核对](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/ADMIN_FUNCTION_AUDIT.md)




<a id="auth_session_audit_20260923"></a>

### [H5 登录会话隔离验收](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/AUTH_SESSION_AUDIT_20260923.md)




<a id="benefit_records_audit_20260923"></a>

### [收益明细与统计口径验收 · 2026-09-23](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/BENEFIT_RECORDS_AUDIT_20260923.md)




<a id="club_import_completion_audit_20261003"></a>

### [兴安电竞录入完成核对](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/CLUB_IMPORT_COMPLETION_AUDIT_20261003.md)




<a id="fund_recovery_audit_20260923"></a>

### [资金请求成功回执与重试恢复](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/FUND_RECOVERY_AUDIT_20260923.md)




<a id="live_authorization_audit_20260923"></a>

### [已建立实时连接的权限变更验收](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/LIVE_AUTHORIZATION_AUDIT_20260923.md)




<a id="order_flow_audit_20260922"></a>

### [老板端、陪玩端与管理端订单流程验收](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/ORDER_FLOW_AUDIT_20260922.md)

微信客服必填：管理后台“客服名片”的企业 ID `wecom_corp_id`、官方客服链接 `wecom_service_url`，并启用名片。微信/企微平台需建立客服账号并配置接待人员。二维码、微信号、头像和提示语可作备用。老板端通过客服链接打开企业微信侧接待；当前模式无需在领航（Pilot）保存客服 Secret、回调 Token 或 EncodingAESKey。
若要让领航（Pilot）后台直接收发企微客服消息，还需开发回调验签解密、消息同步、坐席与身份关联。这不是填写名片配置即可实现的功能。企微群机器人派单是另一项独立能力，其 Webhook 不得与客服链接混用。


<a id="private_media_audit_20260923"></a>

### [凭证图片与客服消息访问验收](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/PRIVATE_MEDIA_AUDIT_20260923.md)




<a id="provider_profile_audit_20260923"></a>

### [陪玩资料与老板选人联动核对 · 2026-09-23](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/PROVIDER_PROFILE_AUDIT_20260923.md)




<a id="realtime_recovery_audit_20260923"></a>

### [三端实时连接恢复验收](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/REALTIME_RECOVERY_AUDIT_20260923.md)




<a id="release_pipeline_audit_20260923"></a>

### [发布链路验收 · 2026-09-23](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/RELEASE_PIPELINE_AUDIT_20260923.md)




<a id="ux_audit_progress_20261029"></a>

### [三端体验检查进度](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/UX_AUDIT_PROGRESS_20261029.md)

核对报单筛选、工作台跳转与权限反馈。隔离接口、浏览器和替身测试分别留证。


<a id="vip_experience_logic_audit_20261006"></a>

### [VIP与体验单优惠券、升级逻辑核对 · 2026-10-06](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/VIP_EXPERIENCE_LOGIC_AUDIT_20261006.md)




<a id="wallet_review_audit_20260923"></a>

### [提现与评价联动验收 · 2026-09-23](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/WALLET_REVIEW_AUDIT_20260923.md)




<a id="withdrawal_accounts_audit_20260923"></a>

### [提现账户保存与申请隔离验收（2026-09-23）](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/WITHDRAWAL_ACCOUNTS_AUDIT_20260923.md)

## 2026-08-03 系统逻辑排查

静态审计的原始发现及复现依据见[审计原文](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/audits/系统逻辑排查报告.md)。排查时的优先级不表示当前仍有同一问题。

- P0-1 双陪订单超额分账，平台每单净亏
- P0-2 `provider_income or amount` 回落，抽成 100% 时陪玩拿走全款
- P0-3 钱包寻址维度不一致，触发唯一约束冲突 500
- P1-1 押金与提现税金凭空消失，全系统资金不守恒
- P1-2 `can_view` 权限开关完全没有生效
- P1-3 并发抢单可突破同时接单上限（写偏斜）
- P1-4 陪玩状态在多单场景下被错误重置为空闲
- P1-5 报单创建维度不一致，可能撞唯一约束 500
- P1-6 双陪订单副陪无法自助流转，报单金额展示错误
- P2-1 已完成订单没有正规退款通道
- P2-2 审核接口取钱包无异常保护
- P2-3 退款回退优惠券不校验有效期
- P2-4 人员编号生成方式在规模上升后不可靠
- P2-5 订单超时自动取消依赖 Celery，投递失败被静默吞掉
