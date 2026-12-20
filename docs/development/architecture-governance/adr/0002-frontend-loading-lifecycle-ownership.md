# ADR 0002：前端异步加载生命周期所有权下沉（`useLoad` 自稳态设计）

日期：2026-12-11
状态：已采纳（`Ryuchen/xa-52-loading-lifecycle @ f13bd87c` 独立 QA PASS）
相关：[README.md](../README.md) · [分支验证](../README.md#audit-02) · [组合复核](../README.md#audit-03) · [ADR 0001](0001-governance-guardrails-and-dual-lineage.md)

## 背景

在真实浏览器对照验证（`msg_f65a40bfac28`）中，回放真实 Django 响应外壳时发现：`admin` 端个人资料（profile）与 `boss` 端订单列表（`OrdersPage`）在**治理前基线（`767fa744`）与当前治理候选变体上均出现无限重载循环（reload loops）**，而 `provider` 对照组表现正常。

根因对照清晰：
- `shared/hooks.ts` 与 `provider/lib/provider.ts` 内的 `useResource` 已经通过 ref 稳定化隔离了加载回调身份变化与请求竞态；
- 反观 `admin/src/components/business.tsx` 与 `boss/src/business/ui.tsx` 内的 `useLoad`，直接将调用方每次渲染创建的内联箭头回调（inline arrow callback）纳入 `useEffect` 依赖或未稳定化 `reload`/`setData` 返回值身份，同时 `boss` 侧 `reload()` 漏掉了 `setVersion` 触发、且 `OrdersPage` 未对 `visible` 列表做 memo 稳定化。每次状态更新触发重渲染 → 生成新回调身份 → 重新触发加载 → 再次状态更新，形成无限请求循环。

## 决策

**采纳方案 B**：将加载生命周期所有权（loading lifecycle ownership）收归 `admin/src/components/business.tsx` 与 `boss/src/business/ui.tsx` 的 `useLoad` Hook 内部（提交 `f13bd87c01671bace4ee77ab0d09b832100b9662`，6 个文件 `+1594/-62`）：

1. **Hook 内部自稳态（Ref-Stabilized Ownership）**：
   - 在 `useLoad` 内部对 `loader`、`scopeKey` 与返回的 `reload` / `setData` 函数引用进行 ref 稳定化，并通过 `useEffect` 提交 ref 同步（effect-committed ref sync），避免渲染期直接篡改 ref 造成并发渲染撕裂或触发 React lint 规则；
   - 仅当 `scopeKey`（门店/会话作用域）变化或显式调用 `reload()` 时触发新一轮请求，彻底切断因调用方内联函数身份变化导致的被动重复加载。
2. **世代序号与挂载守卫（Generation & Mount Guards）**：
   - 引入递增请求世代计数（generation counter）与挂载状态守卫，自动丢弃过期或卸载后的异步响应，避免旧请求回写覆盖新作用域数据或触发状态抖动。
3. **修复 `boss` 显式重刷与列表派生稳定性**：
   - 修复 `boss` 侧 `useLoad` 的 `reload()` 遗漏 `setVersion` 导致显式刷新失效的问题；
   - 在 `boss` 侧 `OrdersPage` 中使用 memo 稳定化 `visible` 派生物，防止列表筛选引用震荡。

### 独立 QA 实证（`msg_589c7af1548d` Section A）

- 新增 **7/7** 项覆盖 `admin`、`boss`、`shared+provider` 的生命周期专项测试，实测验证：有界读取次数（bounded reads）、渲染收敛完成、显式 `reload()` 触发、门店/会话切换重拉、错误态与错误文案保留、过期请求结果丢弃（stale-result rejection）；
- 全量前端门禁：**572/572** 前端单元测试通过、**398/398** ESLint 通过（全仓 `no-floating-promises = 0`）、**4/4** typecheck 通过、**3/3** 应用生产构建通过。

## 被否决的方案

| 方案 | 否决理由 |
| --- | --- |
| **方案 A**：在 100+ 调用方逐一用 `useCallback` 包裹内联箭头回调 | 1. 改动面分散到上百个页面/组件，遗漏任何一处或少写一个依赖数组都会重新引爆循环；<br>2. 把生命周期稳态责任推给每个业务调用方，后续新增页面仍易踩坑，且无法修复 `boss` `reload()` 漏掉 `setVersion` 与过期响应竞态问题；<br>3. 相比之下，`provider` / `shared` 的 `useResource` 已证明将稳态封装在 Hook 内部才是一劳永逸的正确边界。 |

## 后果

**好的方面**

- 调用方可以继续自然编写轻量内联加载回调，不再因函数身份抖动触发无限请求或重载死循环。
- `admin` 与 `boss` 端与 `shared/hooks.ts` / `provider/lib/provider.ts` 在生命周期防抖与过期响应丢弃语义上达成一致。
- 7 项跨端生命周期测试将该行为契约固化为回归守卫，且未引入任何 ESLint 基线回退（维持 `398/398`）。

**要接受的约束与未覆盖边界**

- 若调用方依赖除 `scopeKey` 之外的查询条件变化自动重拉，必须显式将该键纳入 `scopeKey` 或在事件处理器中调用 `reload()`，不能再依赖「渲染产生新匿名函数」这一隐式副作用触发请求。
- 本决策已在真实接口外壳单测与一次性导出合流预演中验证通过（`msg_589c7af1548d`），但**真实浏览器交互端到端复验与 Node 22 CI 环境**仍列为合入前待补边界。

## 一致性规则（评审用）

1. 新增或修改 `admin` / `boss` 的 `useLoad` 调用方时，若条件变化需重新加载数据，必须通过 `scopeKey` 或显式 `reload()` 表达，不得依赖回调函数引用变化触发 `useEffect`。
2. 严禁绕过 `useLoad` / `useResource` 的世代守卫自行在组件内用裸 `useEffect` + 未守护 `setState` 拼装同类异步加载逻辑。
3. 任何对 `admin/src/components/business.tsx` 或 `boss/src/business/ui.tsx` 中 `useLoad` 的修改，必须保持 `msg_589c7af1548d` 对应的 7 项跨端生命周期测试全部通过。
