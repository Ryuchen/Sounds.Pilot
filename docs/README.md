# 领航（Pilot）

改一个动作，读对应规则、调用方和验收条件。实现进度查[功能状态](development/18-后端剩余任务盘点.md)，规则和验收场景不代表功能已上线。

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

## 开发与验收

[按编号找规则](development/README.md#按任务定位) · [接口](development/接口.md) · [页面](prd/页面.md) · [验收流程](development/32-业务开发与验收清单.md) · [选测](development/10-测试发布与回滚.md) · [发布](ops/README.md) · [设计](DESIGN_SYSTEM.md)
