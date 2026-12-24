# 架构治理历史依据

[现行架构](../../../architecture/README.md) · [各轮证据](#rounds) · [合入与组合验证](../../architecture-governance/README.md) · [回归核查](回归测试核查-20261216.md)

以下为早期依赖实测和决策依据。旧任务编号仅用于追溯，按目标版本核对调用方和测试后再判断是否需改动。

当时仍需核对的事项包括通知投递与表结构（A-06、A-07）、测试配置（A-08）、订单三类实现（A-10）和 60 处业务码与 HTTP 状态差异（A-15）。后续批复优先，改动对外契约须确认。

## 当时的依赖与重复实现

按「影响面 × 可安全改动程度」排序。每项都有量化基线，收口后基线随之下降。

### 4.1 跨 app 依赖无方向（最严重）

实测（已排除测试文件）：

| 指标 | 数值 |
| --- | --- |
| app 数 | 18 |
| 顶层跨 app import | 2348 |
| 函数体内（延迟）跨 app import | 4662 |
| 合计 | 7010 |

18 个 app 之间几乎两两互相引用。典型双向依赖：`orders ↔ wallet`（顶层 752 / 136，延迟 988 / 435）、`orders ↔ stores`（633 / 80）、`console ↔ orders`（297 / 138）、`engagement ↔ orders`（241 / 156）。

延迟 import 有 4662 处，是绕开循环依赖的补救手段。`console/views.py` 一个文件里就有 422 处函数体内 import，说明它把各领域逻辑直接摊在自己身上。

**守卫**：`scripts/check_backend_layering.py` 已建立基线（`scripts/backend-layering-baseline.json`），CI 拦新增依赖边。

### 4.2 基础层混入了上层职责

`common/` 名义是基础层，实际内容混杂：

- `common/media.py` 顶层 import `stores.context`、`stores.hosts`
- `common/private_media.py` 顶层 import `club_accounts`（4 个模块）、`stores`（2 个模块 infra）
  ——第 10 轮后不再模块级 import 其他业务 app；读取判定改由 app 登记（见第 10 轮记录）
- `common/` 里还有 5 个 `test_*.py` 测试文件，位置与 `*/tests/` 约定不一致

即 `common` 不是 L0，而是「共享 + 鉴权 + 媒体」的混合体。

### 4.3 视图层承担业务判定

| 文件 | 行数 | 类 / 方法 |
| --- | --- | --- |
| `console/views.py` | 55 | 0 个类：只做 re-export（第 12 轮改成门面） |
| `console/views_orders.py` | 2804 | `OrderViewSet` |
| `console/views_wallet.py` | 1497 | 8 个类（钱包、报单、流水、提现） |
| `console/views_people.py` | 1168 | 8 个类（账号、陪玩、封禁、评价、角色、审计） |
| `console/views_engagement.py` | 707 | 4 个类（试音、消息、会话） |
| `console/views_growth.py` | 456 | 8 个类（券、公告、横幅、成就、签到） |
| `console/views_catalog.py` | 296 | 7 个类（服务项目与配置字典） |
| `console/views_dashboard.py` | 279 | 2 个类（首页汇总） |
| `console/serializers.py` | 66 | 0 个类：只做 re-export（第 13 轮改成门面） |
| `orders/views.py` | 3177 | — |
| `users/views.py` | 2039 | — |
| `wallet/views.py` | 1452 | — |

`console/OrderViewSet` 的 2700 行里同时有状态机、资金核对、转单、加购、售后等多条业务线，违反 Locality of Change。
第 11-12 轮按领域切到 7 个 `console/views_*.py`，`console/views.py` 只剩 55 行 re-export，守卫保证不再长回来。

### 4.4 摘要/指纹计算曾有 67 份平行实现（A-02 已收口）

**收口前**：全后端 78 个 `digest` / `fingerprint` 定义，归一化后 67 种写法，106 处直接手写 `hashlib.sha256(json.dumps(...))`，跨 100 个文件。

**收口后**：结构化摘要只有一处实现 `services/backend/common/canonical_json.py`，对外两个入口：

| 入口 | 用途 |
| --- | --- |
| `canonical_json(payload, ...)` | 返回规范 JSON 文本（需要文本而非摘要时用） |
| `digest(payload, ...)` | 规范 JSON 的 sha256 十六进制摘要（生产代码默认入口） |

`wallet/adjustment_receipts.py`、`orders/precise_prestart_handoff.py`、`orders/reservation_clock.py` 三处算的是「意图指纹」，用 `digest(payload, sorted_keys=False, ascii_safe=False)`——不排序、中文直出，故意不走默认形式。

关键字与 `json.dumps` 的对应关系（**默认值不同，改写时务必对照**）：

| `digest()` 关键字 | 默认 | 等价的 `json.dumps` 写法 |
| --- | --- | --- |
| `sorted_keys` | `True` | `sort_keys=True`（注意 `json.dumps` 自身默认是 `False`） |
| `ascii_safe` | `True` | `ensure_ascii=True`（默认）；`False` 对应 `ensure_ascii=False` |
| `compact` | `True` | `separators=(',', ':')`（默认）；`False` 对应 `json.dumps` 缺省分隔符 `(', ', ': ')` |
| `stringify_unknown` | `False` | `default=str` |
| `allow_nan` | `True` | `allow_nan=True`（默认）；`False` 对应 `allow_nan=False` |

**字节兼容由测试钉死**：`services/backend/common/test_canonical_json.py` 对纯 ASCII、含中文、嵌套字典、列表、Decimal、NaN 等 payload，逐条比对「本模块输出」与「原来那行手写 json.dumps 输出」。改这个模块的任何默认值都会让测试失败，这就是历史凭证仍能复算的依据。

**残余（有意保留，不算偏离）**：

- `common/canonical_json.py` 自身与其等价性测试：唯一实现与参照物。
- 3 个测试文件里仍有字面量 `sha256(json.dumps(...))`：它们要独立于被测实现，才能发现口径漂移。
- 14 处非 `json.dumps` 机制（文件哈希、`salted_hmac` OTP、DER 公钥哈希、流式哈希、f-string 拼接）：语义不同，**不合并**。

**守卫**：`scripts/check_canonical_digests.py` 扫描非测试、非迁移代码，发现新的手写结构化摘要即失败。

### 4.5 通知投递：39 个文件 + 30 余张同构表

`site_messages/` 有 39 个 `*_notice.py`，全部含 `deliver()`、39/39 用 `select_for_update`、39/39 用 `transaction.atomic`、39/39 建 `Message`、39/39 调 `notify_messages_after_commit`。骨架相同、provenance 校验不同。

`site_messages/models.py` 有 54 个模型，其中大量是结构相同的 `<事件>NoticeDelivery`：

```python
<source> = models.OneToOneField(<某条提交记录>, ...)
message = models.OneToOneField(Message, null=True, blank=True)
skipped_reason = models.CharField(max_length=100, blank=True, default='')
created_at = models.DateTimeField(auto_now_add=True)
```

每加一个通知事件就加一张表和一个文件，是累积式增长。

### 4.6 测试配置文件增殖

`config/` 下 33 个 `*_settings*.py`，多数只有几行：`from .<另一个>_settings import *` 加一两处覆盖，形成继承链（如 `isolated_control_fast_test_settings` → `isolated_control_test_settings` → …）。

`DJANGO_SETTINGS_MODULE` 取值被 20 余个 `config.*settings` 模块分散引用，新增一个测试场景就要新增一个文件。

**第 9 轮已收口其中一类重复**：隔离测试用的 Channel 层与缓存字典现在只在
`config/test_isolation.py` 定义，10 个 settings 模块改为取用（见 7.9）。文件数量本身
（33 个）**未变**，仍是待确认项：合并测试场景需要先定「哪些场景必须独立成 settings」。

### 4.7 三轨业务实现（暂不动）

`orders/` 约 400 个文件，分 `ordinary_*`（83 个 / 13936 行）、`points_*`（155 个 / 38425 行）、`precise_*`（20 个 / 7485 行）。同名后缀有 8 组（`post_refund_transfer`、`prestart_release`、`transfer_followup_*` 等）。

**初步判定不是重复实现**：抽样比对函数名重合 0–2 个，行数与逻辑差异大，对应普通店币、积分、精准折扣三种真实支付形态。合并会违反「不合并语义不同的概念」。**列为待确认项，不主动合并**。

### 4.8 A-13 评估结论：不改

初查以为有 4 套图片 URL 拼接，实际读代码后是 9 个**一行包装**，全都已经转调 `common`（或既有）的 `build_media_url(request, field)`：

- `chat/serializers.py:46`、`banners/serializers.py:17` 的 `get_image_url`
- `users/views.py:1145`、`wallet/serializers.py:168`、`console/serializers.py:1575` 的 `_file_url`
- `console/serializers.py:367` 的 `_abs_url`

它们只差参数形态（有的从 `self.context` 取 request，有的显式传）。按 Deletion Test：删掉包装层，`build_media_url` 的调用会散回十几个调用点，复杂性从「一个短名字」扩散成「每处都要拼 request」，这不划算。**结论：保留，不视为技术债。** 唯一仍要盯的是别再有第二条实现（比如某处自己拼 `settings.MEDIA_URL`），这条已经由「为什么不走 `build_media_url`」的评审口径覆盖。

### 4.9 平台后台准入另一处（A-16，第 4 轮已收口）

「本域独立授权平台超管 + 某权限」的判定在 6 个文件里各写了一遍，被拒时的 403 响应也有三种拼法。见第 4 轮记录。

### 4.10 领域异常构造（A-14 余项，第 5 轮已收口）

18 个域内异常的 `__init__` 是同一段复制：`super().__init__(message)` + 存 `status`/`code`。见第 5 轮记录与 [ADR 0003](decisions/0003-domain-errors.md)。

## 决策记录

每个收口掉的「唯一权威实现」配一份 ADR，写清背景、决策、被否决的方案和一致性规则，避免后人重新长出一套平行实现。

| 编号 | 主题 | 状态 |
| --- | --- | --- |
| [0001](decisions/0001-canonical-digest.md) | 结构化摘要只走 `common/canonical_json` | 已采纳 |
| [0002](decisions/0002-api-envelope.md) | JSON 响应外壳只走 `common/api_envelope` | 已采纳 |
| [0003](decisions/0003-domain-errors.md) | 领域异常只保留一份构造（`common/errors.DomainError`） | 已采纳 |
| [0013](decisions/0013-legacy-error-envelope-migration.md) | 旧错误体迁移：状态码与业务码一致，缺省码按 HTTP 状态 | 已采纳 |

### 第 7 轮盘点与批复

需要先定口径才能动，不擅自开工。2026-12-09 用户已就第 2、3、4 项拍板，记录如下。

1. **A-0 三份订单快照解析器**：第 7 轮记录写的是 `orders/fee_engine.py`、`console/settlement_rules.py`、
   `wallet/closure_statements.py`，但当前代码里查不到这三个文件（全库搜索与提交历史都没有）。
   先重新定位到现在的实现，再谈是否归一；归一是财务口径，仍待确认。
2. **遗留的 `{'code': N, 'msg': ...}` 错误体**：**用户已定：迁移**，迁移时把发现的错误（
   含 `code` 与 HTTP 状态不一致等）一并修掉，不只为凑格式做机械替换。**2026-12-09 已完成**：
   2047 处旧错误体全部迁移，守卫基线清零，口径见 [ADR 0013](decisions/0013-legacy-error-envelope-migration.md)。
3. **疑似零调用函数**（`orders/ordinary_transfer_referral_refund.py::required_for_refund`、
   `users/login_sessions.py::session_for`）：**用户已定：留存**。两者是需要保留的契约，暂不接线、不删。
4. **`common/` 依赖业务应用、应用间依赖环**（守卫基线：18 个应用、127 条依赖边、97 处函数内延迟导入）：
   **用户已定：保留现状，不整改**。守卫只拦新增，不再申报专项。
5. **全量用例数比基线多出的一批用例**：已查清。对照基线提交 `11627421`，当前分支新增
   74 个 `def test_`、删除 1 个，净增 73；全量收集从 7388 涨到 7461，增长全部来自本轮治理
   主动加的用例（守卫用例、`common/test_api_envelope.py`、CI 装配与响应外壳用例等），
   不是重复收集，也不需要用户决定。

已完成轮次（每轮独立 commit、逐 app 对比基线；本轮次的正文见上文各节）：

| 提交 | 内容 |
| --- | --- |
| `01236ad6` | 规范摘要（106 处 → `common/canonical_json.py`）+ JSON 响应外壳收口 |
| `9d2cb1e6` | 平台后台准入判定收口（6 个文件 → `stores/platform_permissions.py`） |
| `dd3988d3` | 领域异常统一 `DomainError` + 修掉 4 个真实回归 |
| `f7941761` | 中间件/路由兜底错误体统一走 `api_envelope` |
| `7f5732c8` | `fail` 归一 + 旧错误体只减不增基线守卫 |
| `749a0927` | 旧错误体迁移：7 个小应用（announcements、audition、chat、club_accounts、common、coupons、engagement、site_messages、support），114 处 |
| `7fc649c8` | 旧错误体迁移：users、wallet（281 处），顺带修掉 HTTP 200 配 body 4xx |
| `c8a093ae` | 旧错误体迁移：stores（334 处） |
| `4e463e56` | 旧错误体迁移：console（482 处），DRF 统一异常处理默认带 errorCode |
| 本批 | 旧错误体迁移：orders（635 处）+ 已带 errorCode 的 61 处漏 status 外壳 |
| `ae9e346f` | 开关写法收口（`common/booleans` + `common/params`）+ 薪酬闸门三层兜底合并 |
| `cc3f4e96` | 记账本节的盘点与待确认项 |
| `95dffb3c` | 轮次索引补记 |
| `04c43a01` | 测试隔离配置收口（12 个 settings 模块 → `config/test_isolation.py`） |
| `27cc7bba` | 索引补第 8、9 轮提交号 |
| `6624b0d8` | 视图模块函数内 import 上提（六个模块清零）+ ADR 0008 + 守卫 |
| `7050309e` | `console/views_orders.py` 函数内 import 258→15 |
| `a9065fb4` | `orders/views.py` 函数内 import 273→4 |
| `de17bb49` | `console/views_people.py` 函数内 import 47→0 |
| `de17bb49` 之后 | `orders/serializers.py` 按用途拆 4 模块 + ADR 0009 + 守卫（3 项） |
| `de17bb49` 之后 | 分层守卫改按依赖关系判断（ADR 0010）：拆文件不再误报新增耦合 |
| `de17bb49` 之后 | 响应外壳守卫基线改按 app 聚合（ADR 0011），拆文件不再误报回退 |
| `de17bb49` 之后 | 全量用例按已知失败基线判门禁（ADR 0012），新失败才阻断 |

<a id="rounds"></a>

## 分轮验收依据

行号对应[固定版本](https://github.com/Ryuchen/Sounds.Pilot/blob/5367bb26ee6d919f8478a3a5a5c8f71fa1306a32/docs/development/topics/architecture/rounds-log.md)。本地可用 `git show 5367bb26ee6d:docs/development/topics/architecture/rounds-log.md` 查看全文。

| 已执行专项 | 原始行号 |
| --- | --- |
| 第 1 轮：跨 app 依赖基线（A-01） | 7–14 |
| 第 2 轮：canonical 摘要收口（A-02、A-11） | 15–44 |
| 第 3 轮：JSON 响应外壳归一（A-12） | 45–69 |
| 第 4 轮：平台后台准入收口（A-16） | 70–90 |
| 第 5 轮：领域异常构造收口（A-14 余项） | 91–171 |
| 第 6 轮：错误外壳收尾（`{'code', 'msg'}` 手写体清零） | 172–194 |
| 第 7 轮：`fail` 归一 + 防回归基线 | 195–224 |
| 第 8 轮：开关口径归一（A-17） | 225–267 |
| 第 9 轮：测试隔离配置收口（A-18） | 268–325 |
| 第 10 轮：私有媒体读取判定按 app 登记（4.2 的媒体部分） | 326–363 |
| 第 11 轮：`console/views.py` 切出订单视图（4.3 的第一刀） | 364–403 |
| 第 12 轮：`console/views.py` 剩余 37 个类按领域拆完 | 404–450 |
| 第 13 轮：`console/serializers.py` 按领域拆开，与视图模块同构 | 451–491 |
| 第 14 轮：`users/views.py` 按领域拆成 4 个模块 | 492–530 |
| 第 15 轮：视图模块的依赖提到顶部，函数内 import 从 571 处降到 305 处 | 531–589 |
| 第 16 轮：`console/views_orders.py` 的函数内 import 从 258 处降到 15 处 | 590–633 |
| 第 17 轮：`orders/views.py` 的函数内 import 从 273 处降到 4 处 | 634–659 |
| 第 18 轮：`console/views_people.py` 的函数内 import 清零 | 660–668 |
| 第 17 轮的补记：视图 import 上提会「吃掉」按源模块打的桩 | 669–679 |
| 第 20 轮：`orders/views.py` 暂不拆，并把剩余池子清点一遍 | 680–713 |
| 第 19 轮：`orders/serializers.py` 按用途拆成四个模块 | 714–736 |
| 第 21 轮：旧错误体 2047 处清零，状态码与业务码一致 | 737–767 |
