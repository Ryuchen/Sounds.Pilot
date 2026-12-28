# 领航（Pilot）

改一个动作，读对应规则、调用方和验收条件。实现进度查[功能状态](development/18-功能状态与验收要求.md)，规则和验收场景不代表功能已上线。

| 要回答的问题 | 规则 | 代码 | 验收 |
| --- | --- | --- | --- |
| 老板买什么、扣哪笔款 | [交易](prd/交易.md#报价与支付) · [充值](prd/交易.md#充值) | [定价](../services/backend/orders/pricing.py) | [付款](prd/验收场景.md#验收05) |
| 谁能接、何时开始 | [履约](prd/履约.md) · [预约](prd/履约.md#预约) · [抢单](prd/履约.md#抢单) | [派单](../services/backend/orders/views.py) | [预约抢单](prd/验收场景.md#验收06) · [试音代派](prd/验收场景.md#验收07) |
| 加购由谁完成 | [付款](prd/交易.md#服务中加购) · [转单与房间](prd/履约.md#转单与房间) | [房间](../services/backend/orders/rooms.py) | [逐段履约](prd/验收场景.md#验收08) |
| 服务何时终止、退给谁 | [售后](prd/交易.md#售后) · [退款与承担](prd/资金.md#退款与承担) | [退款](../services/backend/orders/aftersale.py) | [协商](prd/验收场景.md#验收09) · [免单](prd/验收场景.md#验收10) · [提前完成](prd/验收场景.md#验收11) |
| 谁应收多少、是否到账 | [时钟](prd/履约.md#结算时钟) · [资金](prd/资金.md) · [提现](prd/资金.md#提现) | [分类账](../services/backend/orders/fund_ledger.py) | [结算](prd/验收场景.md#验收12) · [押金提现](prd/验收场景.md#验收13) |

结清前核对每项服务已交付或终止、异议与等待已办妥、每笔原付款和调整均能复算。缺凭证就列明缺项。陪玩到账与提现分别核对。[逐笔对账](development/README.md#资金写入)

## 门店与授权

[身份与权限](prd/门店.md) · [授权](prd/授权.md) · [配置](prd/配置.md) · [会员与经营](prd/经营.md) · [店存卡](prd/店存卡.md) · [咨询](prd/门店.md#咨询与通知)

定位：本系统是门店业务与账务管理工具，不是银行交易系统或安全认证系统。资金均在线下收付后由系统登记核对凭证（可选在线收款仅公众号 H5 充值），不设资金监管账户、不接银行清算或自动打款；证件材料仅加密留档供人工审核，不做身份证核验、人脸、OCR、实名准入或银行卡验证。

## 开发与验收

[按编号找规则](development/README.md#按任务定位) · [接口](development/接口.md) · [页面](prd/页面.md) · [验收流程](development/32-业务开发与验收清单.md) · [选测](development/10-测试发布与回滚.md) · [发布](ops/README.md) · [设计](DESIGN_SYSTEM.md)

## 目录

按文件查文档时用本表。业务动作仍以上面各节为准。

| 路径 | 内容 |
| --- | --- |
| [README.md](README.md) | 业务动作入口和本目录 |
| [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) | 三端界面与设计标准 |
| [check.py](check.py) | 规则、功能、页面、验收编号核对 |
| [prd/README.md](prd/README.md) | 产品规则目录 |
| [prd/交易.md](prd/交易.md) | 充值、报价支付、加购、售后、提前完成 |
| [prd/履约.md](prd/履约.md) | 接单、预约、抢单、试音、转单、结算时钟 |
| [prd/店存卡.md](prd/店存卡.md) | 开卡、消费、退卡与承诺权益 |
| [prd/授权.md](prd/授权.md) | 门店 License 与功能准入 |
| [prd/经营.md](prd/经营.md) | 会员、积分、统计、薪资与运营内容 |
| [prd/资金.md](prd/资金.md) | 计费、分成、退款、押金与提现 |
| [prd/配置.md](prd/配置.md) | 开店与版本化配置项 |
| [prd/门店.md](prd/门店.md) | 门店隔离、身份权限、咨询与闭店 |
| [prd/页面.md](prd/页面.md) | 三端页面读取、动作与边界 |
| [prd/验收场景.md](prd/验收场景.md) | 验收流程与 T/Q 场景 |
| [development/README.md](development/README.md) | 开发入口、定位与资金写入 |
| [development/接口.md](development/接口.md) | 专项接口与事件 |
| [development/10-测试发布与回滚.md](development/10-测试发布与回滚.md) | 选测、CI、上线与回滚 |
| [development/18-功能状态与验收要求.md](development/18-功能状态与验收要求.md) | 功能 01–55 状态与验收要求 |
| [development/26-首版里程碑门禁与业务依赖.md](development/26-首版里程碑门禁与业务依赖.md) | 首版里程碑与开发发布门禁 |
| [development/29-首版范围和验收依赖.md](development/29-首版范围和验收依赖.md) | 首版范围、验收依赖与范围外 |
| [development/32-业务开发与验收清单.md](development/32-业务开发与验收清单.md) | 业务组、主验收流程与编号归属 |
| [development/33-试用主流程最小接口契约.md](development/33-试用主流程最小接口契约.md) | 试用主流程最小接口契约 |
| [development/页面动作对照.md](development/页面动作对照.md) | 页面动作、前端入口与接口路由只读索引 |
| [development/topics/README.md](development/topics/README.md) | 开发专题目录 |
| [development/topics/architecture/decisions/README.md](development/topics/architecture/decisions/README.md) | 架构决策目录 |
| [development/topics/architecture/decisions/0012-known-failing-tests-baseline.md](development/topics/architecture/decisions/0012-known-failing-tests-baseline.md) | CI 失败名单 |
| [ops/README.md](ops/README.md) | 运维入口 |
| [ops/deployment/README.md](ops/deployment/README.md) | 部署说明目录 |
| [ops/deployment/RELEASE_READINESS.md](ops/deployment/RELEASE_READINESS.md) | 发布门禁、容量与恢复 |
| [ops/deployment/MANAGED_MYSQL_DEPLOYMENT.md](ops/deployment/MANAGED_MYSQL_DEPLOYMENT.md) | 托管 MySQL 部署 |
| [ops/integrations/README.md](ops/integrations/README.md) | 外部接入目录 |
| [ops/integrations/INTEGRATION_CREDENTIALS.md](ops/integrations/INTEGRATION_CREDENTIALS.md) | 上线对接凭证与配置位置 |
| [licenses/README.md](licenses/README.md) | 许可文件目录 |
| [licenses/shadcn-vue/README.md](licenses/shadcn-vue/README.md) | shadcn-vue 许可说明 |
| [licenses/shadcn-vue/LICENSE](licenses/shadcn-vue/LICENSE) | 适配包许可说明 |
| [licenses/shadcn-vue/UPSTREAM-LICENSE](licenses/shadcn-vue/UPSTREAM-LICENSE) | 上游 MIT 许可原文 |
