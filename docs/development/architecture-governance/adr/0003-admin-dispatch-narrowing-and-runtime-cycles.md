# ADR 0003：管理端派单通知生命周期收窄策略与运行时循环依赖边界

日期：2026-12-11
状态：已采纳（`b99a2760`/`#52 e647`、`d2d13c81`/`#52 e656` 与 `4309c3b8`/`#52 e657` 均已通过独立 QA PASS）
相关：[README.md](../README.md) · [分支验证](../README.md#audit-02) · [组合复核](../README.md#audit-03) · [ADR 0002](0002-frontend-loading-lifecycle-ownership.md)

## 背景

在完成 `Slice 11C`（`admin/Orders.tsx`，`7abe1201`）与 `Slice 11D`（`provider/Orders.tsx`，`11b2ed8f`）后，真机浏览器对比与静态依赖审计暴露出两类局部结构问题：

1. **管理端派单计数轮询/重拉风波（`#52 e647`）**：在 `11b2ed8f` 上，真实 Chrome/Django 对比测出管理端在启动阶段发起 **2,792** 次、空闲阶段发起 **6,099** 次派单计数 `GET`（原生 WS 对照组亦达 `2,479 + 5,785` 次）。`Ryuchen/xa-52-admin-dispatch-notice @ b99a2760` 同时修改了 `Notifications.tsx` 与 `lib/auth.ts`（外加 `dispatch-notice-lifecycle.test.ts`），把请求压降至 **1 次启动 + 0 次空闲**；但需要确认是否必须保留 `lib/auth.ts` 改动。
2. **结账模块运行时循环依赖与非运行时类型回路（`#52 e648`）**：`boss/src/App.tsx` 与 `boss/src/business/commerce.tsx` 存在运行时模块环，同时 `admin` 存在 2 处仅返回类型引用的循环（`SearchableSelect/business` 与 `PlatformPassRepaymentActions/PlatformPassRepaymentRead`）。

## 决策

### (a) 采纳仅改动 `Notifications.tsx` 的最小收窄方案（基于调用方与真机实证）

- **实证依据（`msg_45138f16f33e` · `/tmp/xa-52-dispatch-qa.KhL00GPQ/` · `#52 e647`）**：
  - 独立 QA 在真实 Chrome/Django 上对比验证：`b99a2760` 与一次性仅改动 `Notifications.tsx` 的收窄变体均达到 **1 次启动 + 0 次空闲** 计数 `GET`，且在声浪（`shenglang`）与兴安（`xinan`）双店上共同通过 **9/9** 项用例、产出 **89/89** 条完全一致的 HTTP 记录；
  - 对全仓 **43 个生产文件**内 **74 处** `useAdminAuth()` 调用方审计确认：**0 处调用方依赖 `auth` 对象的引用相等性（reference equality）**。
- **决策**：正式采纳**仅修改 `Notifications.tsx`** 的收窄版本（提交 `4309c3b81130e0f21357ae1099774909555e17f2`，基于 `d2d13c81`），将 `lib/auth.ts` 保持/回退为与 `11b2ed8f` 逐字节一致，仅移除针对引用相等性的 2 条断言并保留其余全部 6 条行为生命周期检查。该收窄提交已通过 **独立 QA PASS**（`msg_c5f3758a612c`，`#52 e657`，`/tmp/xa-52-narrow-qa.FHsHZtDQ/`：`Notifications.tsx` 与浏览器验证的 `b99a2760` 逐字节一致、`4/4` typecheck、`396/396` lint、`592/592` 单测含 `6/6` 派单行为检查、`3/3` 构建通过）；测试中遗留未使用的 `authSnapshots`/`authMod` 探针排入后续测试 DOM-Shim 去重切片清理。

### (b) 区分「运行时 SCC 环」与「仅类型返回（type-only-return）环」

- **运行时循环消除（`Ryuchen/xa-52-boss-checkout-cycle @ d2d13c81`，`#52 e656` 独立 QA PASS；仅静态局限已由 `27072a2d` 取代）**：通过调整 `boss/src/App.tsx` 与 `boss/src/business/commerce.tsx` 边界并在 `shared/tests/runtime-dependency-cycles.test.ts` 加单向依赖守卫，`d2d13c81` 已获 **独立 QA PASS**（`msg_9160e94eeb1e`，`/tmp/xa-52-checkout-cycle-qa.CjzySeOz/`：343 文件 / 1,583 静态运行时边 / 0 运行时 SCC、变异证明通过、Chrome 158 + Django `45fad905` 冒烟 PASS）。该版本当时对 3 处字面量 `import()` 仅作单独扫描、不拦截未来动态环，这一**“仅静态边”局限作为 `d2d13c81` 历史实证予以保留，并已在 `27072a2d`（`msg_f29bc09e9377`）明确被取代（superseded）**：借助共享 `ts-module-graph.ts`，**页面边界守卫与工作区依赖守卫现双双拒止由可解析字符串字面量 `import()` 调用产生的运行时循环**，目前仅**计算型 / 非字面量动态 `import(expr)`** 仍处于静态图解析之外。
- **非运行时类型环单列台账**：`admin` 内的 `SearchableSelect/business` 与 `PlatformPassRepaymentActions/PlatformPassRepaymentRead` 属于 **type-only-return**（编译擦除后无运行时互相引用），在依赖台账中显式标注为**非运行时环**、单独评估，不贴「运行时环」标签，也不强行混入本轮运行期去环切片。

## 被否决的方案

| 方案 | 否决理由 |
| --- | --- |
| 保留 `b99a2760` 中对 `lib/auth.ts` 的连带修改 | 实测 `0/74` 调用方依赖 `auth` 引用相等，且纯 `Notifications.tsx` 变体已取得完全相同的 `1+0` 请求数与 `9/9` Chrome/Django / `89/89` HTTP 一致性；保留不必要的 `lib/auth.ts` 改动只会扩大审核面与耦合风险。 |
| 把 `admin` 2 处 type-only-return 循环强行按运行时 SCC 一并打散 | 两者无运行时加载闭环，混为一谈会模糊真实运行时循环与静态类型依赖的治理优先级。 |

## 后果与后续队列

- **证明状态**：`b99a2760`（`msg_45138f16f33e`）、`d2d13c81`（`msg_9160e94eeb1e`）、`4309c3b8`（`msg_c5f3758a612c`）、路由边界守卫精炼 `27072a2d`（`msg_f29bc09e9377`）与仅测试 DOM-Fixture 去重 `9dfa869e`（`msg_464941b8ed17`，已退役 `authSnapshots`/`authMod` 探针并刻意保留第 5 份 `boss/tests/addon-refund-proposals.test.ts`）均已完成独立 QA PASS，且 `a3cbeb7d + 4309c3b8` 已通过中期合成浏览器合流检查点（`#52 e664`；`#52 e666`/`e668`/`e684` 分别为独立的 People 失效基线、本地预检与 `a3cbeb7d` API 契约基线）。
- **活跃与后续队列**：当前正活跃推进基于 `9dfa869e` 的 People `CashDepositTopup` 弹窗连线修复（`xa-52-people-deposit-dialog`，`dispatch:ctx_2031957ce0ea`，与 People 拆分分离），其后推进按 `#52 e686` 核实边界并按耦合度排序的 `People.tsx` / `Operations.tsx` / `Catalog.tsx` / `boss/community.tsx`。
