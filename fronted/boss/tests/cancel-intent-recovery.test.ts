import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createServer } from "vite"
import { createDomFixture, DomEvent } from "../../shared/tests/dom-fixture.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/order-detail",
    href: "http://sl.pilot.localhost/boss/#/order-detail",
  },
  globals: {
    history: { state: null, replaceState() {} },
    navigator: { onLine: true },
    CustomEvent: DomEvent,
  },
  windowProps: {
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const ui = await server.ssrLoadModule("/src/business/ui.tsx")
const orders = await server.ssrLoadModule("/src/business/orders.tsx")

const scope = "cancel-order-1"
const original = {
  id: "cancel-1",
  path: "/orders/orders/1/cancel/",
  payload: { reason: "临时有事" },
  attempted: true,
}

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  clearSession("boss")
})

function loginBoss() {
  persistSession("boss", {
    token: "boss-token",
    refresh: "boss-refresh",
    user: { id: 101, role: "customer", nickname: "测试老板" },
  })
}

test("确定性 400/403 拒绝清除取消意图并可重新发起", () => {
  loginBoss()
  ui.storeIntent(scope, original)
  assert.equal(orders.clearRejectedCancelIntent(scope, original.id, { status: 400 }), true)
  assert.equal(ui.readIntent(scope), null)
  const retry = { ...original, id: "cancel-2", payload: { reason: "重新发起" } }
  ui.storeIntent(scope, retry)
  assert.equal(ui.readIntent(scope)?.id, "cancel-2")
  assert.equal(orders.clearRejectedCancelIntent(scope, retry.id, { status: 403 }), true)
  assert.equal(ui.readIntent(scope), null)
})

test("5xx、网络失败、409 与回执校验失败保留原取消意图", () => {
  loginBoss()
  for (const error of [{ status: 500 }, { status: 0 }, new Error("网络异常"), { status: 409 }, new Error("取消退款回执待核对")]) {
    ui.storeIntent(scope, original)
    assert.equal(orders.cancelErrorIsDefiniteRejection(error), false)
    assert.equal(orders.clearRejectedCancelIntent(scope, original.id, error), false)
    assert.equal(ui.readIntent(scope)?.id, original.id)
  }
})

test("手动放弃仅清除本地核对记录", () => {
  loginBoss()
  ui.storeIntent(scope, original)
  orders.abandonCancelIntent(scope)
  assert.equal(ui.readIntent(scope), null)
})
