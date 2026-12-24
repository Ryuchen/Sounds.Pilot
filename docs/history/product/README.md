# 旧版产品与接口

旧版账号、钱包、结算和接口示例只供追溯。当前口径见[产品批复](../../prd/README.md)，跨端验收查[订单全流程](../../development/32-业务开发与验收清单.md)。

## 按事项查原始记录

<a id="api"></a>

### [领航（Pilot）接口文档](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/API.md)

<a id="prd"></a>

### [领航（Pilot）游戏陪玩点单系统 · 产品需求文档（PRD）](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/PRD.md)

<a id="prd_current"></a>

### [原三端需求与验收基线](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/PRD_CURRENT.md)

提交订单重新校验服务器报价；与用户确认的 `expected_amount` 不一致时返回价格变化，不扣款。订单保存成交金额、折扣、套餐与玩法快照，后续修改目录不能改写历史成交事实。相关实现：`orders/pricing.py`、`orders/serializers.py`、`orders/views.py`。

用户已确认：**微信、支付宝、银行卡各保存一个收款账户**。陪玩在钱包“管理账户”中绑定、修改或解绑，零余额也可管理；列表显示掩码，编辑和提交提现时展示完整资料供本人核对。仅本人可访问和修改，数据库约束同账号同方式只有一条。

<a id="prd_后台功能对齐分析"></a>

### [后端管理项目（Console）功能 ↔ PRD 文档 对齐分析报告](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/PRD_后台功能对齐分析.md)

<a id="prd_订单管理与陪玩结算"></a>

### [领航（Pilot）游戏陪玩平台 · 产品规格文档（订单管理与陪玩结算专项）](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/PRD_订单管理与陪玩结算.md)

<a id="product_documentation"></a>

### [兴安电竞游戏陪玩系统产品文档（代码现状版）](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/PRODUCT_DOCUMENTATION.md)

<a id="产品开发文档_兴安电竞陪玩平台"></a>

### [领航（Pilot）游戏陪玩平台 · 产品开发文档](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/product/产品开发文档_兴安电竞陪玩平台.md)
