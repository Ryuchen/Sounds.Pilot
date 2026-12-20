# 历史归档

仅供追溯。按原版本、门店和环境解读实录，现行业务查[产品批复](../prd/README.md)，进度查[开发 16](../development/16-开发进度.md)。旧切店、提现与财务流程已被取代。[Pilot 命名](../development/SPEC-Pilot标识统一.md)不证明环境已验收。

- [开发日志](dev-logs/16-开发进度-20261211.md) · [审计](audits/README.md) · [产品记录](product/README.md) · [界面复核](ui-reviews/README.md)
- [10 月验收文件](ops-fixtures-202610/)对应[运维记录](../ops/records/)。[旧 WSL 配置](ops-legacy/)仅供追溯。
- 旧源码链接固定到 Git 版本。未找到原件的材料保留原路径，包括[三端本机测试文件](../../fronted/verification-matrix.md#未收录的本机证据)、[12 张截图](ui-reviews/OCEAN_MILK_UI_20261028.md)、[报名记录源码与结算样稿](../ops/records/三端原型评审.md#2026-11-03-移动端模板核对)、[视觉方向](../ops/records/三端原型评审.md#shenglang-rebrand-prd-20261103)、[旧工作台样稿](../ops/records/三端原型评审.md#shenglang-rebrand-ux-draft-20261103)和[原型复核](../ops/records/售后与评价.md#round-01-order-prd-draft-20261103)。不能据此认定已复验。

原始版本固定在 `5367bb26ee6d`。链接需要仓库访问权限，本地也可用 `git show 5367bb26ee6d:<原路径>` 调阅。

## 旧入口与历史决定

以下为当时的批复。旧入口中涉及分工、工具、样式和排期的要求可查原文。当前工作按[开发约定](../../AGENTS.md)执行。

<a id="agents-20261117-before-restructure"></a>

### [AGENTS-20261117](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/AGENTS-20261117-before-restructure.md)

- 用户要求后续 License 的产品和技术细节按专业 SaaS 实践自主决策，不再逐项询问；既有明确确认的门店隔离、权益与资金规则继续执行。

- **薪资与经营核算（2026-11-04）**：按参考薪资表增加可配置的岗位底薪、绩效和提成、每日投流成本与统一运营字典。用户确认夜班按北京时间固定时段自动判定，起止时间在系统内配置；同时展示净订单消费/投流投产比与扣除业务成本、人员薪资、投流及其他已录成本的经营 ROI。声浪考官每次 50 元为抽成前金额，扣 30% 后实得 35 元。薪资与投流使用人民币金额，不能与浪花混用；人员薪资岗位与后台权限角色独立。

- 2026-11-03 用户明确：管理后台取消手机端适配，以 12.9 英寸 iPad Pro 横屏（约 1366 × 1024 CSS 逻辑视口）与桌面端为布局目标；保留平板触控操作空间。此变更不影响陪玩端 H5 和老板端的移动端适配。

<a id="design_system-20261013"></a>

### [DESIGN_SYSTEM-20261013](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/DESIGN_SYSTEM-20261013.md)

更新：2026-10-13。用户指定附件《中国传统色卡》蓝色色系，替代此前系统蓝、克莱因蓝与奶白配色。正式入口为老板端、陪玩 H5、Vue 管理后台。（微信小程序与 Taro 相关内容已按用户 2026-11-17 决定删除）

<a id="readme-before-cleanup-20261111"></a>

### [README-20261111](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/README-before-cleanup-20261111.md)

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.

（微信小程序相关内容已按用户 2026-11-17 决定删除，git 历史可追溯。）
