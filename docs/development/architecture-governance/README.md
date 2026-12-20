# 架构治理 #52 归档

2026-12-12 按 `develop@e752f9e8` 核对。旧任务 #52 记录工程治理。首版业务与下一轮安排见[开发 16](../16-开发进度.md)和[开发 18](../18-后端剩余任务盘点.md)。

## 合入与验收

后端 `a1f288b8` 和前端 `185db504` 已进入 develop。历史契约夹具覆盖 28/33，另外 5 项需按业务决定核对。远端 CI、真实渠道、MySQL 并发和 M7 均需按相应版本单独留证。

已合入的代表性改动包括架构检查 `81a171cf`、消息投递 `50747124`、测试配置 `ba8a2961`、后台订单 `7abe1201`、陪玩订单 `5bd8b7ab` 和老板社区 `5027cf43`。后续以现有检查结果和具体失败为依据，避免重发旧清单中的拆分任务。

[早期依赖地图](../topics/architecture/README.md) · [当前架构](../../architecture/README.md) · [回归核查](../topics/architecture/回归测试核查-20261216.md)

[治理边界](adr/0001-governance-guardrails-and-dual-lineage.md) · [前端加载状态](adr/0002-frontend-loading-lifecycle-ownership.md) · [后台派单类型与循环依赖](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md)

<a id="audit-01"></a>

## [初始审计与依赖](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/architecture-governance/01-baseline-inventory-and-task-pool.md)

基线 `767fa744` 的文件规模、依赖图和 D-01 至 D-09 为当时观察。改动前复核真实调用方。

<a id="audit-02"></a>

## [分支验证](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/architecture-governance/02-progress-and-lineage.md)

逐项核对改动范围、执行命令、独立 QA 和排除项。架构守卫、通知投递、隔离测试配置及三端拆分分别记录。

| 核对项 | 回执 |
| --- | --- |
| Slice 1 — CI 快速架构守卫门禁 | msg_4e79f3914fb1 |
| Slice 8 — `site_messages/delivery.py` 通知投递深模块提取（零迁移） | msg_555a9c050b07、msg_b6e854a2f8cb |
| Slice 5(BE)+6 — `COIN_UNIT` 收口与 AST 规范摘要守卫 | msg_0794def5d477 |
| Slice 12 — `config/*settings*.py` 测试配置继承链收口（后端谱系末端） | msg_a0124cf61795、msg_6f731fcc4e06 |
| 契约夹具补齐 #1 — `PILOT_TRANSFERRED_ORDER_JSON` 实库夹具生成 | msg_7d5571040447 |
| 契约夹具补齐 #2 — `recording_id` 夹具生产者更新（后端已通过独立 QA 末端） | msg_970bf03364f8 |
| MySQL 测试夹具可重复性修复（`a3cbeb7d`） | msg_8990735a7967 |
| ASGI 聊天网络测试驱动收口（`a1f288b8`） | msg_9861a972e804 |
| Slice 2 — `fronted/shared` 纳入 TypeScript 与 ESLint 基线覆盖 | msg_0ed5818cae3a |
| Slice 3 — 8 个同构 UI 基础组件收敛至 `fronted/shared/src/ui/` | msg_fb68563a3f67 |
| Slice 4+5(FE) — `admin` 核心类型收紧、`@pilot/money` 常量与单实例客户端 | msg_9e7f08cc6e98 |
| Slice 7 — `boss`/`provider` 双份加购退款范围与提议组件收敛 | msg_6941b929d6bb |
| Slice 10A — `boss` + `provider` `no-floating-promises` 清零 | msg_fe3c394f1934 |
| Slice 9 — 订单状态单一权威收口至 `shared/order-lifecycle.ts` | msg_1f25a38c7c10 |
| Slice 11A — 拆分 `admin/src/pages/Support.tsx` | msg_85265e9673aa |
| Slice 10B — `admin` `no-floating-promises` 全量清零（全仓前端清零） | msg_919cd0bc31e3 |
| Slice 11B — 拆分 `admin/src/pages/Financials.tsx` | msg_9f5538e9c680 |
| `loading-lifecycle` — `useLoad` 自稳态修复 | msg_589c7af1548d |
| Slice 11C — 拆分 `admin/src/pages/Orders.tsx` | msg_2a737794dbf0 |
| Slice 11D — 拆分 `provider/src/pages/Orders.tsx` | msg_ad38ba07ee0e |
| 管理端派单计数生命周期修复（`b99a2760`）与最小收窄决策（`#52 e647`） | msg_45138f16f33e |
| Boss 结账运行时循环消除（`d2d13c81`） | msg_9160e94eeb1e、msg_f29bc09e9377 |
| 管理端 `Notifications.tsx` 最小收窄（`4309c3b8`） | msg_c5f3758a612c |
| 稳定路由边界页面守卫精炼（`27072a2d`） | msg_f29bc09e9377 |
| 仅测试 DOM-Fixture 去重（`9dfa869e`） | msg_464941b8ed17 |
| People `CashDepositTopup` 弹窗连线修复（`7ca00d05`） | msg_2491e6797f81 |
| P1 `People.tsx` 边界拆分（`271d2331`） | msg_f7e87769a9c4、msg_5e06516a7c03、msg_a1935216a396 |
| P2 预拆分 `ClaimsPage` 筛选预填（`d09360eb`） | msg_6dcfbe2df2a8 |
| P2 `Operations.tsx` 边界拆分（`0ff70ecd`） | msg_96b51fe64bff |
| 成员设置 `#operation-birthday` 草稿窄修（`0605aa5d`） | msg_9799f5ff0603、msg_7843b466d9ec、msg_8c8de7366d1a、msg_77bc24115129、msg_c0ce3d80f788 |
| P3 `Catalog.tsx` 保持行为不变拆分（`3e696363`）与玩法筛选修复（`579dee96`），以及 Boss lottery class-token markup fix（`8c30c0b3`） | msg_62e341b64e45、msg_1745b7fd72ef、msg_1c83e706a7ab、msg_ff260b9bfb94、msg_7d5571040447、msg_970bf03364f8 |

<a id="audit-03"></a>

## [组合版本复核](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/architecture-governance/03-remaining-scope-and-combined-validation-plan.md)

核对公共基线、前后端提交和路径交集，在隔离副本验证。单分支通过不证明组合版本通过。

- `a1f288b8 + 0605aa5d`（`msg_7843b466d9ec` / `#52 e843`）
- `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`）与独立预绑定补充（`#52 e768`）
- `a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`，替代 `msg_e53cfa2c291c` 的阶段回执 `msg_e71355af1ad4`）

补充回执包括 msg_4f33fc589051、msg_a05993953849、msg_c7f239ebd430、msg_eafe9491bb32、msg_f65a40bfac28。
