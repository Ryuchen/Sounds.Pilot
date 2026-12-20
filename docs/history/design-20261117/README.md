# 设计资料索引

版本：2026-11-17；状态：**索引**。本目录收纳设计参考、风格系统与各轮原型/视觉资料。当前设计标准以 [DESIGN_SYSTEM.md](../../DESIGN_SYSTEM.md)（十二项 SaaS 交互原则）、根目录 [DESIGN.md](../../../DESIGN.md) 与 [fronted/DESIGN.md](../../../fronted/DESIGN.md) 为准；本目录资料按 AGENTS.md 约定登记来源与采用点，不逐页覆盖品牌。

## 核心文档

| 文档 | 内容 |
| --- | --- |
| [REFERENCE-LIBRARY.md](REFERENCE-LIBRARY.md) | 正式设计参考库（含 VoltAgent/awesome-design-md 选用方式与已核对版本）；外部参考须记录来源、采用点、排除项与页面验收 |
| [FRONTEND_STYLE_SYSTEM.md](FRONTEND_STYLE_SYSTEM.md) | 前端风格系统整理（原 docs 根目录，2026-11-17 归档至本目录） |

## 原型与视觉资料（按轮次）

| 目录 | 内容 | 状态 |
| --- | --- | --- |
| [11 月 9 日原型](#ui-design-spec) | Apple 风格 UI 参考轮次 | 设计参考 |
| integration-20261013/ | 集成轮次设计资料 | 设计参考 |
| otp-login-20261006/ | OTP 登录设计资料 | 设计参考（登录规则以 AGENTS.md 2026-11-11 为准） |

（微信小程序相关内容已按用户 2026-11-17 决定删除：原 boss-native/、boss-controls/、boss-refinement/、boss-storefront/ 原生小程序设计预览目录已移除，git 历史可追溯。）

## 使用规则

1. 视觉方向基线为"澄海：任务优先"（现行记录 [design-demos/shenglang-web-prototype/app/direction-approved.md](../design-directions-20261117/shenglang-web-prototype-direction-approved.md)；原 huashu-20261101 目录已不在工作区）与 Blue Planet 六色＋奶白；本目录轮次资料不得覆盖已确认品牌。
2. 当前阶段优先真实功能，沿用现有界面；原型资料仅作后续界面工作参考，不作为验收依据。
3. 新增参考须先在 REFERENCE-LIBRARY 登记来源、采用点与排除项。

Copyright (c) 2026 青岛声浪传媒有限公司. All rights reserved.

## 早期原型

<a id="ui-design-spec"></a>

### [2026-11-09 三端原型规范](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/history/design-20261117/apple-ui-20261109/UI-DESIGN-SPEC.md)

原稿记录当时的页面数量、组件和状态对照。现行规则查[设计基线](../../DESIGN_SYSTEM.md)。

用户明确「下单、派单、报单不能少」。据此，以下闭环在**三档全开**，任何档位、配额用尽或许可异常都不得切断：

- Basic / Pro / Ultra 的老板与陪玩配额、订单不限、年费价格按用户指定原样呈现；订单数量三档均不限。

- 所有档位、配额、许可信息来自服务端；界面不硬编码阈值（用户指定的展示价格与配额定义除外）。
