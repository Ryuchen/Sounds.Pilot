# ADR 0001：架构治理快速守卫、字节兼容棘轮、零迁移深模块与双谱系隔离策略

日期：2026-12-11
状态：已采纳（约束 Pilot #52 本地候选谱系）
相关：[README.md](../README.md) · [初始审计](../README.md#audit-01) · [分支验证](../README.md#audit-02) · [旧轮次 ADR 0001](../../topics/architecture/decisions/0001-canonical-digest.md)

## 背景

在完成 Batch 1 只读全仓盘点（`4265b51d`）后，Pilot #52 进入按切片（Slice）收敛阶段。盘点暴露出五类需要同步明确工程取舍的问题：

1. **守卫位置错配**：`config/test_architecture_baseline.py` 虽然存在，却被埋在包含 `1,053` 条已知失败基线的慢套件里，未接入 `.github/workflows/ci.yml` 的快速 `backend` job；同理，`fronted/shared` 未纳入 `tsc --noEmit` 与 `eslint-baseline.mjs`。若不先把防回退守卫立起来，后续清理边改边漏。
2. **摘要守卫存在盲区且凭证字节高度敏感**：先前的正则守卫只捕获单行 `sha256(json.dumps(...))`，漏掉 **37 个生产文件**中的分步赋值写法；但全仓部分凭证/外部签名依赖特定历史字节形态（如 `DjangoJSONEncoder` 与腾讯云 TC3 线序），盲目改写会导致历史凭证静默失效。
3. **站内通知同构骨架泛滥但表结构受阻**：`site_messages/` 有 39 个 `*_notice.py` 重复着相同的事务加锁与提交后推送骨架，同时 `models.py` 存在 51 张同构表与 27 条定时恢复任务（D-02）。若直接并表需要不可逆迁移，而重构后只看总代码行数又可能造成对深模块价值的误判。
4. **跨端同构 UI 副本与 Tailwind 扫描风险**：三端有 8 个 UI 基础组件完全 SHA-256 同构（24 份文件），但直接迁往 `fronted/shared/src/ui/` 时，若构建配置未把共享源码目录纳入 Tailwind CSS 内容扫描，编译出的 CSS 会静默丢失工具类样式。
5. **前后端并行推进与合流边界**：为避免后端重构与前端重构互相阻塞，在 `4265b51d` 之上分别推进了后端与前端两条本地候选谱系；若混淆「单分支独立 QA 通过」与「合流联调通过」，或未经批准直接合并/推送，会引入跨端回归风险。

## 决策

### (a) 重构前先立快速阻断式 CI 与静态基线守卫（Slice 1 / Slice 2）

- 在 `.github/workflows/ci.yml` 的快速 `backend` job 中新增 `+4L` 阻断步骤直接运行 `config.test_architecture_baseline`（`81a171cf`，独立 QA 测得 23/23 用例 14.974s 通过），不等待 `1,053` 条已知失败基线清偿（D-06）。
- 前端先将 `fronted/shared` 纳入 `tsconfig.json`、`eslint.config.js` 与 `fronted/eslint-baseline.mjs` / `eslint-baseline.json` 覆盖（`3d5d0018`），先把 `shared` `no-explicit-any` 从 `20` 降至 `4`，再推进组件迁入 `shared`。

### (b) 采用 AST 数据流守卫与 6 处显式棘轮，保住历史凭证字节等价（Slice 5(BE)+6）

- 将 `scripts/check_canonical_digests.py` 从单行正则升级为 **AST 流分析守卫**，追踪 `json.dumps(...)` 流入 `sha256` / `salted_hmac` 的分步调用路径（`d79dd841`）。
- 对 **28 个模块中 40 处**拆行写法统一迁移至 `common.canonical_json`，并为每类历史写法配套字节等价单测；同时收敛 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 至 `wallet.money.LEGACY_COIN_UNITS`。
- 设立 **6 处显式例外棘轮**，专门锁定因 `DjangoJSONEncoder` 或腾讯云 TC3 线序要求而暂不可替的调用点，既防止静默换值，也禁止新增第 7 处例外。

### (c) `site_messages/delivery.py` 采用零迁移深模块提取并诚实核算 LOC（Slice 8）

- 严格遵守「先行为收敛、暂不触发库表迁移」边界，不提前并表（51 张同构通知表及 27 条恢复任务继续留在 D-02），抽取 `services/backend/site_messages/delivery.py`（`276L`）集中封装事务、加锁、`Message` 落库与 `notify_messages_after_commit` 推送，并在 39 个 `*_notice.py` 中移除 **39 份重复投递骨架**，配合 `38L` AST 守卫防止回退与 `289L` `test_delivery.py`（`50747124`）。
- **诚实核算代码量变化**：Batch 1 曾粗估可净削 `1,500–2,000 LOC`，但实测 42 个文件总计 `+2721/-1623`（**净计 `+1,098 LOC`**）。净增并非重复回流，而是源于独立的深模块实现（`276L`）、完整单测（`289L`）、AST 守卫（`38L`）以及 39 个通知文件调用显式入参的多行格式化。台账直接保留实测净增数据，不美化统计。

### (d) `fronted/shared/src/ui/` 单一事实源配 Tailwind `@source` 与构建产物校验（Slice 3）

- 仅收敛三端 SHA-256 逐字节一致的 **8 个基础组件**至 `fronted/shared/src/ui/`，删除三端 `24` 份重复文件并迁移 `56` 个调用方（86 个文件 `+201/-883`，**净减 `-682 LOC`**，`3be85ff6`）；有桌面密度差异的 14 个组件继续留待 D-08 确认，不强行合并。
- 在 `fronted/admin/src/index.css` 显式补充 `@source ../../shared/src`，在 `fronted/shared/tests/ui-dedup.test.ts` 新增 4 项去重守卫，并将构建验收标准从「Vite 不报错」升级为**直接校验三端产出的 CSS 包含全部 `121/121` 个 Tailwind 工具类**。

### (e) 保持前后端本地双谱系严格分离，受 Owner 合入门禁约束

- 自 `4265b51d` 起，后端候选谱系（`4265b51d → 81a171cf → 50747124 → d79dd841`）与前端候选谱系（`4265b51d → 3d5d0018 → 3be85ff6 → Slice 4+5(FE)`）分别在独立本地分支串行推进，治理文档槽位（`Ryuchen/xa-52-governance-docs`）仅操作 `docs/development/architecture-governance/**`。
- **明确区分证明边界**：各分支独立 QA 仅代表该谱系自身成立，**不构成合流（combined-branch）验证**。合并双谱系、补齐 MySQL 行锁/远端 CI/真实浏览器验证、以及 `git push` / PR / 部署均受 **Owner 合入门禁**约束，未经批准不得跨线合并或推送。

## 被否决的方案

| 方案 | 否决理由 |
| --- | --- |
| 等 `1,053` 条 `known-failing-tests` 清理完再把 `test_architecture_baseline` 设为 CI 阻断 | 等待周期过长，期间所有架构治理切片都处于无快速门禁保护的裸奔状态 |
| 修补单行正则或强制所有 `json.dumps` 改写为默认规范 JSON | 正则容易被多行赋值绕过；强改 `DjangoJSONEncoder` 与 TC3 线序会破坏线上协议或历史凭证字节兼容 |
| 在 Slice 8 中一并合并 51 张 `site_messages` 同构表 | 会引入大范围不可逆迁移与 47 个恢复开关回归，违背「零迁移安全切片」原则 |
| 在 Slice 3 中把 `boss`/`provider` 间同构但与 `admin` 不同的 14 个 UI 组件一并抽入 `shared` | 会模糊管理端桌面密度边界，且 C 端是否长期保持外观同构尚未经产品/前端确认（D-08） |
| 在本地未获批准且未完成全部 QA 时提前将前端谱系与后端谱系交叉合并或推送远端 | 会污染公共基线并掩盖单谱系 QA 与合流联测之间的验证鸿沟 |

## 后果

**好的方面**

- 前后端的防回退门禁（CI 架构基线、AST 摘要棘轮、`shared` 类型/lint 基线、`ui-dedup` 守卫、Tailwind 产物工具类校验）在重构期内即形成闭环。
- 各切片均保留精确的 Base SHA、Commit SHA、独立 QA 报告编号与未覆盖边界，回滚与逐片审计成本极低。
- `site_messages/delivery.py` 的真实净行数增量（`+1,098 LOC`）与 `Slice 3` 的真实净减（`-682 LOC`）均按事实记账，避免指标失真。

**要接受的约束**

- 合流前必须由 Owner 统一安排双谱系合并窗口，并在合流分支上补做 MySQL 行锁/并发（`TestMySQL`/`TestMulti`）、远端 GitHub Actions、Node 22 CI 与真实浏览器冒烟，不能直接把单谱系 QA 当作全仓发布依据。
- `scripts/check_canonical_digests.py` 中的 6 处显式例外必须视为只减不增的棘轮上限；任何新增例外均须修改守卫基线并说明协议兼容性依据。

## 一致性规则（评审用）

1. 任何新增 `*_notice.py` 必须复用 `site_messages/delivery.py`，不得重抄事务加锁与 `notify_messages_after_commit` 骨架（由 AST 守卫拦截）。
2. 任何生产代码新增 `json.dumps` 流入 `sha256` / `salted_hmac` 均须走 `common.canonical_json` 并附带字节等价验证；6 处棘轮例外禁止静默扩编。
3. 三端不得重新复制已收口的 8 个 `fronted/shared/src/ui/` 基础组件；新增跨端共享 UI 必须同步确认三端构建产物 CSS 类完整。
4. 治理台账（[分支验证](../README.md#audit-02)）更新时必须严格区分后端谱系与前端谱系、已验证项与未验证边界，不得在未执行合流测试前宣称合流通过。
