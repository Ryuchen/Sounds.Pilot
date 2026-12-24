/// <reference types="node" />
import assert from "node:assert/strict"
import { afterEach, test } from "node:test"
import {
  clearSession,
  persistSession,
  updateProfile,
  type SessionUser,
} from "@pilot/shared"
import {
  OrderExportAuditError,
  buildPlatformOrderExportAuditSearch,
  buildStoreOrderExportAuditSearch,
  canReadPlatformOrderExportAudit,
  canReadStoreOrderExportAudit,
  loadPlatformOrderExportAudit,
  loadStoreOrderExportAudit,
  orderExportAuditResultText,
  orderExportAuditSummary,
  parseOrderExportAuditPage,
  parsePlatformOrderExportAuditSearch,
  parseStoreOrderExportAuditSearch,
  platformOrderExportAuditPath,
  platformOrderExportAuditScope,
  requestStoreOrderExportAudit,
  sameOrderExportAuditQuery,
  storeOrderExportAuditPath,
  storeOrderExportAuditScope,
  type OrderExportAuditPage,
  type StoreOrderExportAuditSession,
} from "./order-export-audit.ts"
import {
  clearPlatformSession,
  platformSession,
  savePlatformSession,
  type PlatformProfile,
} from "./platform-session.ts"

const exportId = "123e4567-e89b-42d3-a456-426614174000"
const savedSession = new Map<string, string>()
Object.assign(globalThis, {
  localStorage: {
    getItem: (key: string) => savedSession.get(key) ?? null,
    setItem: (key: string, value: string) => savedSession.set(key, value),
    removeItem: (key: string) => savedSession.delete(key),
  },
})

const originalFetch = globalThis.fetch
const originalLocation = Object.getOwnPropertyDescriptor(globalThis, "location")
const originalSessionStorage = Object.getOwnPropertyDescriptor(
  globalThis,
  "sessionStorage",
)

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  })

function auditRecord(overrides: Record<string, unknown> = {}) {
  return {
    store_slug: "shenglang",
    export_id: exportId,
    operator_account_id: "7",
    operator_business_cycle: 2,
    operator_name: "财务甲",
    status_code: 200,
    request_body: {
      action: "export",
      result: "SUCCESS",
      filters: { order_no_exact: "***" },
      filters_digest: "a".repeat(64),
      row_count: 1,
    },
    created_at: "2026-12-01T10:00:00+08:00",
    ...overrides,
  }
}

function auditPageData(overrides: Record<string, unknown> = {}) {
  return {
    list: [auditRecord()],
    total: 1,
    page: 1,
    page_size: 20,
    ...overrides,
  }
}

function auditPage(overrides: Record<string, unknown> = {}): OrderExportAuditPage {
  return parseOrderExportAuditPage(auditPageData(overrides))
}

function storeSession(
  overrides: Partial<StoreOrderExportAuditSession> = {},
): StoreOrderExportAuditSession {
  return {
    token: "access",
    refresh: async () => "renewed",
    assertActive: () => {},
    ...overrides,
  }
}

function platformProfile(): PlatformProfile {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    username: "auditor",
    nickname: "审计员",
    identity_type: "platform",
    grants: [{ role: "FINANCE", scope_slug: "*" }],
    capabilities: ["PLATFORM_ORDERS_V1"],
  }
}

function storeUser(
  overrides: Partial<SessionUser> = {},
): SessionUser {
  return {
    id: 7,
    permissions: ["order_export_audit:view"],
    roles: [{ code: "order_export_audit_finance" }],
    ...overrides,
  }
}

afterEach(() => {
  clearSession("admin")
  clearPlatformSession()
  savedSession.clear()
  globalThis.fetch = originalFetch
  if (originalLocation) {
    Object.defineProperty(globalThis, "location", originalLocation)
  } else {
    Reflect.deleteProperty(globalThis, "location")
  }
  if (originalSessionStorage) {
    Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage)
  } else {
    Reflect.deleteProperty(globalThis, "sessionStorage")
  }
})

void test("店内审计只对启用的超管或专用财务角色开放，不由导出权推导", () => {
  assert.equal(canReadStoreOrderExportAudit(null), false)
  assert.equal(
    canReadStoreOrderExportAudit({
      id: 1,
      is_superuser: true,
      permissions: [],
      roles: [{ code: "super_admin" }],
    }),
    true,
  )
  assert.equal(
    canReadStoreOrderExportAudit({
      id: 2,
      is_superuser: false,
      permissions: ["order_export_audit:view"],
      roles: [{ code: "super_admin" }],
    }),
    true,
  )
  assert.equal(canReadStoreOrderExportAudit(storeUser()), true)
  assert.equal(
    canReadStoreOrderExportAudit(storeUser({ permissions: [] })),
    false,
  )
  assert.equal(
    canReadStoreOrderExportAudit(
      storeUser({ permissions: ["order:export", "order:view"] }),
    ),
    false,
  )
  assert.equal(
    canReadStoreOrderExportAudit({
      id: 3,
      permissions: ["order_export_audit:view"],
      roles: [{ code: "finance" }],
    }),
    false,
  )
  assert.equal(
    canReadStoreOrderExportAudit(
      storeUser({ permissions: ["order:view", "order:export"] }),
    ),
    false,
  )
})

void test("平台导出审计仅全店范围 SUPER_ADMIN 或 FINANCE，且不依赖订单查看角色", () => {
  assert.equal(canReadPlatformOrderExportAudit(null), false)
  assert.equal(
    canReadPlatformOrderExportAudit({
      grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }],
    }),
    true,
  )
  assert.equal(
    canReadPlatformOrderExportAudit({
      grants: [{ role: "FINANCE", scope_slug: "*" }],
    }),
    true,
  )
  assert.equal(
    canReadPlatformOrderExportAudit({
      grants: [{ role: "FINANCE", scope_slug: "shenglang" }],
    }),
    false,
  )
  assert.equal(
    canReadPlatformOrderExportAudit({
      grants: [{ role: "SUPER_ADMIN", scope_slug: "shenglang" }],
    }),
    false,
  )
  assert.equal(
    canReadPlatformOrderExportAudit({
      grants: [{ role: "ORDER_VIEWER", scope_slug: "*" }],
    }),
    false,
  )
  assert.equal(
    canReadPlatformOrderExportAudit({ grants: [] }),
    false,
  )
})

void test("店内 URL 和请求严格拒绝门店筛选、未知参数和损坏条件", () => {
  assert.deepEqual(parseStoreOrderExportAuditSearch(""), {
    export_id: "",
    store_slug: "",
    page: 1,
  })
  assert.equal(
    buildStoreOrderExportAuditSearch({
      export_id: exportId,
      store_slug: "",
      page: 2,
    }),
    `page=2&page_size=20&export_id=${exportId}`,
  )
  assert.deepEqual(
    parseStoreOrderExportAuditSearch(
      buildStoreOrderExportAuditSearch({
        export_id: exportId,
        store_slug: "",
        page: 2,
      }),
    ),
    { export_id: exportId, store_slug: "", page: 2 },
  )
  assert.equal(
    storeOrderExportAuditPath(
      { export_id: exportId, store_slug: "" },
      2,
      20,
    ),
    `/api/admin/orders/export/audit/?page=2&page_size=20&export_id=${exportId}`,
  )
  for (const search of [
    "store_slug=xinan",
    "store=xinan",
    "keyword=abc",
    "page=0",
    "page=1&page=2",
    "page_size=50",
    "export_id=bad",
  ]) {
    assert.throws(
      () => parseStoreOrderExportAuditSearch(search),
      OrderExportAuditError,
    )
  }
  assert.throws(
    () =>
      buildStoreOrderExportAuditSearch({
        export_id: "",
        store_slug: "xinan",
        page: 1,
      }),
    OrderExportAuditError,
  )
  assert.throws(
    () =>
      storeOrderExportAuditPath(
        { export_id: "", store_slug: "xinan" },
        1,
        20,
      ),
    OrderExportAuditError,
  )
})

void test("平台 URL 携带导出编号和门店筛选，请求只发送服务端支持的参数", () => {
  const query = {
    export_id: exportId,
    store_slug: "xinan",
    page: 3,
  }
  const search = buildPlatformOrderExportAuditSearch(query)
  assert.equal(
    search,
    `tab=audit&page=3&page_size=20&export_id=${exportId}&store_slug=xinan`,
  )
  assert.deepEqual(parsePlatformOrderExportAuditSearch(search), query)
  assert.equal(
    platformOrderExportAuditPath(query, 3, 20),
    `orders/export/audit?page=3&page_size=20&export_id=${exportId}&store_slug=xinan`,
  )
  assert.equal(sameOrderExportAuditQuery(query, { ...query }), true)
  assert.equal(sameOrderExportAuditQuery(query, { ...query, page: 1 }), false)
  for (const badSearch of [
    "tab=orders",
    "store=xinan",
    "page=0",
    "page_size=10",
    "store_slug=bad_slug",
    "export_id=bad",
    "page=1&page=2",
  ]) {
    assert.throws(
      () => parsePlatformOrderExportAuditSearch(badSearch),
      OrderExportAuditError,
    )
  }
})

void test("响应按白名单解析，拒绝额外敏感字段、重复编号和损坏分页", () => {
  const page = auditPage()
  assert.equal(page.rows.length, 1)
  const [row] = page.rows
  assert.ok(row)
  assert.equal(row.export_id, exportId)
  const summary = orderExportAuditSummary(row.request_body)
  assert.equal(summary.resultLabel, "导出成功")
  assert.deepEqual(summary.filters, [{ key: "order_no_exact", value: "***" }])
  assert.equal(summary.digest, "a".repeat(64))
  assert.equal(
    orderExportAuditResultText(row),
    "导出成功 · HTTP 200 · 记录 1 条",
  )
  const invalid = [
    { ...auditPageData(), list: [auditRecord({ customer_phone: "13800138000" })] },
    { ...auditPageData(), list: [auditRecord({ export_id: "bad" })] },
    {
      ...auditPageData(),
      list: [auditRecord(), auditRecord()],
      total: 2,
    },
    { ...auditPageData(), total: -1 },
    { ...auditPageData(), page: 0 },
    { ...auditPageData(), page_size: 0 },
    { ...auditPageData(), extra: true },
  ]
  for (const value of invalid) {
    assert.throws(
      () => parseOrderExportAuditPage(value),
      (error: unknown) =>
        error instanceof OrderExportAuditError && error.status === 502,
    )
  }
})

void test("店内请求不发送门店头或其他门店参数，401 只刷新一次并重试", async () => {
  const seen: Array<{ url: string; init?: RequestInit }> = []
  globalThis.fetch = (async (url, init) => {
    seen.push({ url: String(url), init })
    return seen.length === 1
      ? json({ code: 401, msg: "expired" }, 401)
      : json({ code: 0, data: auditPageData() })
  }) as typeof fetch
  let refreshes = 0
  const result = await requestStoreOrderExportAudit(
    { export_id: exportId, store_slug: "" },
    2,
    20,
    storeSession({
      refresh: async () => {
        refreshes += 1
        return " renewed "
      },
    }),
  )
  assert.equal(result.total, 1)
  assert.equal(refreshes, 1)
  assert.deepEqual(
    seen.map((item) => item.url),
    [
      `/api/admin/orders/export/audit/?page=2&page_size=20&export_id=${exportId}`,
      `/api/admin/orders/export/audit/?page=2&page_size=20&export_id=${exportId}`,
    ],
  )
  assert.equal(new Headers(seen[0]?.init?.headers).has("X-Store-Slug"), false)
  assert.equal(
    new Headers(seen[0]?.init?.headers).get("Authorization"),
    "Bearer access",
  )
  assert.equal(
    new Headers(seen[1]?.init?.headers).get("Authorization"),
    "Bearer renewed",
  )
  assert.equal(seen[0]?.init?.cache, "no-store")
})

void test("店内请求保留服务端错误信息，响应变化时丢弃迟到结果", async () => {
  globalThis.fetch = (async () =>
    json({ code: 403, msg: "无本店订单导出审计权限" }, 403)) as typeof fetch
  await assert.rejects(
    requestStoreOrderExportAudit(
      { export_id: "", store_slug: "" },
      1,
      20,
      storeSession(),
    ),
    (error: unknown) =>
      error instanceof OrderExportAuditError &&
      error.status === 403 &&
      error.message === "无本店订单导出审计权限",
  )
  let changed = false
  await assert.rejects(
    requestStoreOrderExportAudit(
      { export_id: "", store_slug: "" },
      1,
      20,
      storeSession({
        assertActive: () => {
          if (changed) {
            throw Object.assign(new Error("账号或登录状态已变化"), {
              code: "SESSION_CHANGED",
            })
          }
          changed = true
        },
      }),
    ),
    (error: unknown) =>
      error instanceof Error && "code" in error && error.code === "SESSION_CHANGED",
  )
})

void test("店内会话绑定权限和门店范围，撤销审计权限后不再展示", async () => {
  let calls = 0
  globalThis.fetch = (async () => {
    calls += 1
    return json({ code: 0, data: auditPageData() })
  }) as typeof fetch
  persistSession("admin", {
    token: "access",
    user: storeUser({ permissions: ["order:view", "order:export"] }),
  })
  await assert.rejects(
    loadStoreOrderExportAudit({ export_id: "", store_slug: "" }, 1, 20),
    (error: unknown) =>
      error instanceof OrderExportAuditError && error.status === 403,
  )
  assert.equal(calls, 0)

  persistSession("admin", {
    token: "access",
    user: storeUser(),
  })
  const first = await loadStoreOrderExportAudit(
    { export_id: exportId, store_slug: "" },
    1,
    20,
  )
  assert.equal(first.total, 1)
  assert.equal(calls, 1)
  updateProfile("admin", {
    permissions: ["order:export"],
    roles: [{ code: "order_export_audit_finance" }],
  })
  await assert.rejects(
    loadStoreOrderExportAudit({ export_id: "", store_slug: "" }, 1, 20),
    (error: unknown) =>
      error instanceof OrderExportAuditError && error.status === 403,
  )
  assert.equal(calls, 1)
})

void test("平台请求使用独立平台会话，不带门店路由头", async () => {
  const values = new Map<string, string>()
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: {
      hostname: "admin.esports.club",
      port: "",
      origin: "https://admin.esports.club",
    },
  })
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => {
        values.set(key, value)
      },
      removeItem: (key: string) => {
        values.delete(key)
      },
    },
  })
  savePlatformSession({
    token: "platform-access",
    refresh: "platform-refresh",
    profile: platformProfile(),
  })
  let sent: { url: string; init?: RequestInit } | undefined
  globalThis.fetch = (async (url, init) => {
    sent = { url: String(url), init }
    return json({ code: 0, data: auditPageData() })
  }) as typeof fetch
  const page = await loadPlatformOrderExportAudit(
    { export_id: "", store_slug: "xinan" },
    2,
    20,
  )
  assert.equal(page.total, 1)
  assert.equal(
    sent?.url,
    "/api/admin/platform/orders/export/audit?page=2&page_size=20&store_slug=xinan",
  )
  assert.equal(new Headers(sent?.init?.headers).has("X-Store-Slug"), false)
  assert.equal(
    new Headers(sent?.init?.headers).get("Authorization"),
    "Bearer platform-access",
  )
  assert.equal(platformSession()?.profile.username, "auditor")

  savePlatformSession({
    token: "scoped",
    refresh: "scoped-refresh",
    profile: {
      ...platformProfile(),
      grants: [{ role: "FINANCE", scope_slug: "shenglang" }],
    },
  })
  let calls = 0
  globalThis.fetch = (async () => {
    calls += 1
    return json({ code: 0, data: auditPageData() })
  }) as typeof fetch
  await assert.rejects(
    loadPlatformOrderExportAudit({ export_id: "", store_slug: "" }, 1, 20),
    (error: unknown) =>
      error instanceof OrderExportAuditError && error.status === 403,
  )
  assert.equal(calls, 0)
})

void test("会话与身份范围变化会改变读取作用域", () => {
  const user = storeUser()
  assert.notEqual(
    storeOrderExportAuditScope(user, "session-a", 1, "shenglang"),
    storeOrderExportAuditScope(user, "session-b", 1, "shenglang"),
  )
  assert.notEqual(
    storeOrderExportAuditScope(user, "session-a", 1, "shenglang"),
    storeOrderExportAuditScope(user, "session-a", 1, "xinan"),
  )
  assert.notEqual(
    storeOrderExportAuditScope(user, "session-a", 1, "shenglang"),
    storeOrderExportAuditScope(
      storeUser({ permissions: ["order_export_audit:view", "audit:view"] }),
      "session-a",
      1,
      "shenglang",
    ),
  )
  assert.notEqual(
    platformOrderExportAuditScope(platformProfile(), "session-a"),
    platformOrderExportAuditScope(
      { ...platformProfile(), grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }] },
      "session-a",
    ),
  )
})
