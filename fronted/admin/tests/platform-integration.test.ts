/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import {
  clearPlatformSession,
  platformSession,
  savePlatformSession,
  type PlatformProfile,
} from "../src/lib/platform-session.ts"

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const originalLocation = Object.getOwnPropertyDescriptor(globalThis, "location")
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage")

function profile(overrides: Partial<PlatformProfile> = {}): PlatformProfile {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    username: "reviewer",
    identity_type: "platform",
    grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }],
    capabilities: [],
    ...overrides,
  }
}

function installStorage() {
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: { hostname: "admin.esports.club", port: "", origin: "https://admin.esports.club" },
  })
  const values = new Map<string, string>()
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value) },
      removeItem: (key: string) => { values.delete(key) },
      get length() { return values.size },
      key: (index: number) => Array.from(values.keys())[index] ?? null,
    },
  })
  return values
}

afterEach(() => {
  if (originalLocation) Object.defineProperty(globalThis, "location", originalLocation)
  else Reflect.deleteProperty(globalThis, "location")
  if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage)
  else Reflect.deleteProperty(globalThis, "sessionStorage")
})

void test("平台会话保存和退出时清理旧会话待核对记录，不影响其他会话和全局界面状态", () => {
  const values = installStorage()
  savePlatformSession({ token: "access", refresh: "refresh", profile: profile() })
  const first = platformSession()
  assert.ok(first)
  const actor = first.profile.id
  const sessionId = first.sessionId
  const oldKeys = [
    `pilot:platform-withdrawal:pending:${actor}:${sessionId}`,
    `pilot:platform-store-payroll:pending:${actor}:${sessionId}`,
    `pilot:platform-salary-period:pending:${actor}:${sessionId}`,
    `pilot:platform-salary-payments:pending:${actor}:${sessionId}:account:2026-11`,
    `pilot:platform-aftersale-review:${actor}:${sessionId}:shenglang`,
    `pilot:fronted:platform:guarantee-closure:${actor}:${sessionId}:2`,
    `pilot:fronted:platform:h5-contract:${encodeURIComponent(actor)}:${encodeURIComponent(sessionId)}:shenglang`,
    `pilot:fronted:platform:closure-returns:${actor}:${sessionId}:2:scope`,
    `pilot:fronted:admin:h5-customization:shenglang:${encodeURIComponent(actor)}:${encodeURIComponent(sessionId)}`,
  ]
  for (const key of oldKeys) values.set(key, "pending")
  const preservedKeys = [
    "pilot:fronted:platform:sidebar:expanded",
    `pilot:platform-store-payroll:pending:${actor}:other-session`,
    `pilot:platform-salary-payments:pending:${actor}:other-session:account:2026-11`,
  ]
  for (const key of preservedKeys) values.set(key, "preserved")

  savePlatformSession({ token: "access-2", refresh: "refresh-2", profile: profile() })
  const second = platformSession()
  assert.ok(second)
  assert.notEqual(second.sessionId, sessionId)
  for (const key of oldKeys) assert.equal(values.has(key), false, key)
  for (const key of preservedKeys) assert.equal(values.get(key), "preserved", key)

  const secondId = second.sessionId
  const currentKeys = [
    `pilot:platform-store-payroll:pending:${actor}:${secondId}`,
    `pilot:platform-salary-period:pending:${actor}:${secondId}`,
    `pilot:platform-salary-payments:pending:${actor}:${secondId}:account:2026-11`,
  ]
  for (const key of currentKeys) values.set(key, "pending")
  clearPlatformSession()
  assert.equal(platformSession(), null)
  for (const key of currentKeys) assert.equal(values.has(key), false, key)
  for (const key of preservedKeys) assert.equal(values.get(key), "preserved", key)
})

void test("门店薪资两表不依赖超出桌面容器的固定最小宽度并保留长字换行与金额按钮不折行", () => {
  const source = readFileSync(
    resolve(rootDir, "src/components/PlatformStorePayroll.tsx"),
    "utf8",
  )
  assert.doesNotMatch(source, /min-w-\[1120px\]/)
  assert.equal(source.match(/min-w-\[960px\]/g)?.length, 2)
  assert.match(source, /whitespace-nowrap/)
  assert.match(source, /break-words/)
  assert.match(source, /max-w-56/)
})

void test("平台薪资与总账入口按全局权限挂载，页签按需渲染并区分服务费核对", () => {
  const source = readFileSync(resolve(rootDir, "src/pages/PlatformConsole.tsx"), "utf8")
  assert.match(source, /import \{ PlatformSalaryPeriod \} from "@\/components\/PlatformSalaryPeriod"/)
  assert.match(source, /import \{ PlatformSalaryPayments \} from "@\/components\/PlatformSalaryPayments"/)
  assert.match(source, /import \{ PlatformLedger \} from "@\/components\/PlatformLedger"/)
  assert.match(source, /path: "platform\/salary"/)
  assert.match(source, /path: "platform\/ledger"/)
  assert.match(source, /path="\/platform\/salary"/)
  assert.match(source, /path="\/platform\/ledger"/)
  assert.match(source, /salaryAccess \?/)
  assert.match(source, /ledgerAccess !== "none" \?/)
  assert.match(source, /月度核算/)
  assert.match(source, /发放与补发/)
  assert.match(source, /服务费核对/)
})
