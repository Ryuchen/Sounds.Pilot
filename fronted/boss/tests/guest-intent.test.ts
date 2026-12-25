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
    hash: "#/orders",
    href: "http://sl.pilot.localhost/boss/#/orders",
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

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  clearSession("boss")
})

function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-token",
    refresh: "boss-refresh",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

test("未登录访客读取意图返回 null，不伪造 blocked 凭证", () => {
  clearSession("boss")
  assert.equal(ui.readIntent("order"), null)
  assert.equal(ui.readIntent("cancel-order-1"), null)
})

test("已登录无凭证返回 null，合法凭证原样返回", () => {
  loginBoss()
  assert.equal(ui.readIntent("order"), null)
  const intent = { id: "order-request-1", path: "/orders/create/", payload: { service_id: 11 }, attempted: true }
  ui.storeIntent("order", intent)
  assert.deepEqual(ui.readIntent("order"), intent)
})

test("已登录用户遇到损坏 JSON 仍返回 blocked 凭证", () => {
  loginBoss()
  localStorage.setItem("pilot:store:shenglang:pilot:boss:web:intent:101:order", "{broken-json")
  assert.deepEqual(ui.readIntent("order"), { id: "", path: "", payload: {}, blocked: true })
})
