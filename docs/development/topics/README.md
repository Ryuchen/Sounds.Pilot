# 专项核对入口

按改动选一个场景，先查表内源码或业务规则。进度查[开发 18](../18-后端剩余任务盘点.md)，签认查[开发 32](../32-业务开发与验收清单.md)。[架构与回归记录](architecture/README.md)单独维护。

每节的原始记录按当时的版本和开关解读。离线可在仓库根目录用 `git grep -n 关键词 5367bb26ee6d -- docs/development/topics` 检索。

<a id="domain-account-auth"></a>

## 登录与退店

[令牌](../../../services/backend/club_accounts/tokens.py) · [登录](../../../fronted/AUTHENTICATION.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/account-auth)

核对令牌来源、门店、账号和本次在籍周期。换绑、退店或重入后，旧票、验证码、私图和异步响应不得授予新身份权限。

<a id="domain-store-init"></a>

<a id="门店动态建库配置"></a>

## 门店初始化

[部署配置](../../../services/backend/config/settings.py) · [建店](../../../services/backend/stores/provisioning.py) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/store-init)

动态建库检查 `PILOT_DYNAMIC_STORE_DATABASE_TEMPLATE_ALIAS`、独立库和空库归属。重复执行核对原店身份与已完成步骤。初始化不能覆盖已有会员、字典和权益。开业前用本店配置验证报价、派单和接单。

<a id="domain-config-init"></a>

## 配置与版本

[门店字典](../../prd/12-系统字典与门店初始化.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/config-init)

游戏、技能、目录、活动和价格按本店关联。区分草稿、正式生效和原单快照。优惠与费用的试算版本失效时重新确认，禁止回写历史价格。

<a id="domain-license"></a>

<a id="license控制库故障边界"></a>

<a id="license账号名额并发计数"></a>

## License 与名额

[策略](../../../services/backend/stores/license_policy.py) · [快照](../../../services/backend/stores/license_snapshot.py) · [产品规则](../../prd/33-SaaS门店授权与License.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/license)

路由不可信时拒绝访问。可信路由下按本店签名快照验期限与宽限。营业店缺授权快照时保留老用户核心交易和既得权益，限制新增与不可核验的增值服务。平台财务必须在线核权。

按本店账号类别加锁，在籍人数与创建、退店、注销、重入同事务变更。核对并发占最后名额、降档超额、重试和退回名额。

<a id="domain-platform"></a>

## 平台与店库

[平台权限](../../prd/01-平台门店与权限.md) · [事务](../14-关键数据与事务方案.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/platform)

平台聚合先限授权门店。动作按平台身份、目标店、业务记录和权限重验。店库的资金与回执独立提交，控制库审计失败只能补记，不能重做资金动作。

<a id="domain-payment"></a>

## 收款与调账

[回执差异](../33-试用主流程最小接口契约.md#未验证项与待对齐) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/payment)

收款凭证与请求号分别去重。核对原老板、渠道流水、图片、金额单位、本金、赠送和待审记录，恢复原回执时不再发放。

<a id="domain-membership"></a>

<a id="club_engagement_implementation"></a>

<a id="qualification_coupon_fix_20261006"></a>

<a id="vip_experience_automation_20261006"></a>

<a id="礼物不计推荐佣金"></a>

## 会员、赠礼与推荐

[会员权益](../../prd/13-活动会员与优惠.md) · [活动交付](../../prd/16-签到抽奖权益与其他功能.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/membership)

按本店实销核对升级、体验资格、券适用范围与退款。[推荐佣金](../../prd/29-订单金额与统计口径.md#推荐佣金)另核。多款礼物逐项核对接收人、实得和冲回，保留原始支付关联。

<a id="domain-points"></a>

<a id="refund-history"></a>

## 积分订单与授权

[积分补资](../03-定价钱包与积分.md#补资与恢复) · [金额](../../prd/29-订单金额与统计口径.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/points)

按实际扣款流水时点核对会员、倍率和生日规则。授权未知不得直接发放或当作拒绝，复核原店、原账号周期、原付款与授权凭证。按原积分抵扣与店币支付分别冲回。

### 积分订单的加购接替与退款

按订单、加购原付款和实际接替顺序复算。三方确认要核对原责任人、接替人、报价和版本。拒绝后重提须保留旧决定，不能把等待确认当作已接替。

| 核对阶段 | 验收依据 |
| --- | --- |
| 付款与接替 | 按付款发生时的负责人和实际份额逐笔回放。同单多笔加购可处于不同状态，不能覆盖其他付款。 |
| 退款与分摊 | 区分主单与加购、已付与未结、首次及多轮协商。试算、确认与执行对应同一份额方案，退款回原来源，核对钱包、押金和积分。 |
| 到账与结算 | 逐人逐段核对实际服务结束时点、资金版本、补资用途和 RELEASE。核对同店锁序与并发重放，不能重复释放或支付。 |

原记录包含多次扩大和收窄适用范围。已付人员、接替尚未确认、转单后多轮退款及多笔加购交错须逐组合举证，不能据受控分支推断全部已接通。

[逐场景的开发记录和未验范围](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/points/积分接替退款本轮进度.md) · [当前状态](../18-后端剩余任务盘点.md) · [验收流程](../32-业务开发与验收清单.md)

<a id="domain-grab"></a>

<a id="group_dispatch"></a>

## 抢单与派单

[准入](../../../services/backend/orders/grab_admission.py) · [窗口](../04-抢单预约与履约.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/grab)

同一席位并发确认、取消和到期只能有一个有效结果。检查邀请、搭档退出、空位释放和重入。站内派单与后置的外部群派单分别验收。

<a id="domain-reservation"></a>

## 预约与换人

[预约](../../../services/backend/orders/reservation_views.py) · [履约时序](../../prd/30-跨端业务状态与资金时序.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/reservation)

核对预约确认、换人、档期占用、到期和转单的先后。双陪按席核对，失败不应丢失原有占档、重复扣款或留下无主的空位。

<a id="domain-fulfillment"></a>

## 履约与注销

[履约](../04-抢单预约与履约.md) · [房间](../08-房间加购与历史切换.md) · [注销与生命周期验证](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/fulfillment/陪玩注销后端准备.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/fulfillment)

按席位和服务段核对改派、转入抽成、异议和结单凭证。注销与购卡、转单竞争时重验原周期。注销先提交则拒绝旧周期写入，保留原付款与占档。原请求重放不能重复回收名额。

<a id="domain-order-combos"></a>

<a id="business_closure"></a>

## 主单与加购

[加购付款](../../../services/backend/orders/addon_payment.py) · [接替](../../../services/backend/orders/addon_handover.py) · [结算](../../../services/backend/orders/addon_settlement.py) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/order-combos)

加购以每笔付款为单位核对报价、三方决定、接替和退款。重建当时的负责人、实际份额及资金来源。检查多次转单、多人部分退、主单先退与加购先退，不能用最新状态替代原票。

### 混合付款的再次协商与补资

首次退款的本金、赠送和赔付按当时真实退回构成核对。再次协商按最新有效资金版本计算整单缺口，不能改写首次快照或沿用无退款试算。核清每笔实际到账、用途分配和 RELEASE，再按各陪玩的报单、等待期和结算状态判断能否入账。

按首次退款与首次补资两个时点分组，分别核对之前和之后发生的加购付款、加购退款、转单、零额协商与重新分配。重点验同一到账分批使用、首次补资前转单退款和后续追加退款。原记录中明确未运行的测试与迁移仍需隔离联调。

[逐场景的开发记录和未验范围](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/order-combos/普通混合付款二次协商补资与到账历史.md) · [当前状态](../18-后端剩余任务盘点.md) · [验收流程](../32-业务开发与验收清单.md)

<a id="domain-refund-aftersale"></a>

## 评价与售后

[退款](../../../services/backend/orders/refunds.py) · [售后与结算](../05-售后结算押金与提现.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/refund-aftersale)

分别核对低星评价、创建或重开售后、受影响席位和通知范围。退款按原付款恢复，逐项核对已发收益、推荐佣金、积分、赠送及权益，不因售后结案重复发放。

<a id="domain-deposit"></a>

## 押金与提现

[初审](../../../services/backend/console/withdraw_initial.py) · [终审](../../../services/backend/stores/platform_withdrawals.py) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/deposit)

退款缺口先补，剩余收益再按订单比例抵押金。退押金须核对预约、加购、售后、待结收益和冻结。提现审批与外部付款分开，付款未知时保留冻结。

<a id="domain-payroll"></a>

<a id="工资加购付款归期"></a>

## 工资与跨月归属

[加购补发](../../../services/backend/console/payroll_late_addon.py) · [工资与经营](../../prd/06-积分薪资经营.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/payroll)

加购绩效和迟核补发以 `OrderAddonPayment.paid_at` 对应的本店月份归属，不能用稍后写入的扣款流水时间代替。退款按实际发生月处理，已确认工资保留原快照与调整依据。

<a id="domain-notification"></a>

<a id="客服提交通知"></a>

## 咨询与通知

[通知权限](../../prd/15-咨询消息与通知.md) · [事件受众](../13-三端模块与事件契约.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/notification)

服务中转单按状态日志和席位事件核对老板、原席、接替席和留队席的周期。补发重验来源、接收人和权限，按事件去重。旧消息、私图与会话不得对重入账号或已撤权客服开放。

<a id="domain-kook"></a>

## KOOK 后续付费集成

[审批记录](../../prd/39-SaaS缺口整改审批单.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/kook)

区分在线区间、账号绑定、授权和积分到账。授权未知、重绑、跨周期、补发与重复消息分别核对。历史接入记录不作为首版开通依据。

<a id="domain-misc"></a>

## 早期原型与业务范围

[业务内核](../../项目内核.md) · [逐页矩阵](../../prd/08-页面接口追踪.md) · [原始记录](https://github.com/Ryuchen/Sounds.Pilot/tree/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/misc)

旧原型、菜单清单和试单计划仅用于解释历史差异。是否具备真实业务能力看服务端、调用方和实际回执。

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.
