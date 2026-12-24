import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, useState } from "react"
import { createServer } from "vite"
import {
  createDomFixture,
  type DomElement,
  DomEvent,
  type DomNode,
} from "../../shared/tests/dom-fixture.ts"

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

const loc = fixture.location!
const win = fixture.window as { dispatchEvent: (event: DomEvent) => boolean }

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { useLoad } = await server.ssrLoadModule("/src/business/ui.tsx")
const { OrdersPage } = await server.ssrLoadModule("/src/business/orders.tsx")

const originalFetch = globalThis.fetch
function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
function findButton(container: DomNode, label: string) {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button: ${label}\n${container.textContent}`)
  return found
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(3)
}

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

function loginBoss(id = 101, token = "boss-tok-1") {
  persistSession("boss", {
    token,
    refresh: "boss-ref-1",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function storeEnvelope(slug = "shenglang") {
  return {
    code: 0,
    msg: "ok",
    data: {
      id: slug === "shenglang" ? 1 : 2,
      slug,
      name: slug === "shenglang" ? "声浪电竞" : "兴安电竞",
      currency_name: slug === "shenglang" ? "浪花" : "店币",
      status: "ACTIVE",
      is_active: true,
      boss_url: "/",
      provider_url: "/player/",
      admin_url: "/admin/",
    },
  }
}

function orderRow(id: number, orderNo: string, status = "GRABBED") {
  return {
    id,
    order_no: orderNo,
    entity_no: orderNo,
    status,
    payment_status: "PAID",
    amount: 1000,
    coin_units_per_coin: 10,
    service_name_snapshot: "王者荣耀排位陪玩",
    game_category_name: "王者荣耀",
    provider_name_snapshot: "小浪",
    fulfillment: "1小时",
    created_at: "2026-12-11T02:00:00Z",
    allowed_actions: [],
  }
}

test("boss OrdersPage lifecycle: bounded initial read, render completion, explicit refresh, filter/store/session change, and error copy", async () => {
  loginBoss(101, "boss-tok-1")

  const orderRequests: string[] = []
  let failOrders = false
  let currentRows = [orderRow(1, "ORD-20261211-001", "GRABBED")]

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) {
      const slug = loc.hostname.startsWith("xa.") ? "xinan" : "shenglang"
      return new Response(JSON.stringify(storeEnvelope(slug)), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    if (url.includes("/orders/orders/")) {
      orderRequests.push(url)
      if (orderRequests.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      if (failOrders) {
        return new Response(JSON.stringify({ code: 500, msg: "订单列表加载异常" }), { status: 500 })
      }
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { results: currentRows, count: currentRows.length } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/orders"] },
      createElement(StoreGate, { role: "boss" }, createElement(OrdersPage)),
    ),
    3,
  )

  // 1. Bounded initial read & 2. Render completion
  assert.equal(orderRequests.length, 1, `expected 1 order list read, got ${orderRequests.length}`)
  assert.match(orderRequests[0], /\/orders\/orders\/\?status=all$/)
  assert.match(container.textContent, /ORD-20261211-001/)
  assert.match(container.textContent, /1 笔订单/)

  // Local client-only toggle (只看礼物单) must not trigger any backend re-fetch
  await click(findButton(container, "只看礼物单"))
  assert.equal(orderRequests.length, 1)
  assert.match(container.textContent, /0 笔订单/)
  await click(findButton(container, "只看礼物单 ✓"))
  assert.equal(orderRequests.length, 1)

  // 3. Explicit refresh (via boss:changed event, which invokes load.reload()) must re-fetch ONCE
  currentRows = [
    orderRow(1, "ORD-20261211-001", "GRABBED"),
    orderRow(2, "ORD-20261211-002", "IN_SERVICE"),
  ]
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
  })
  await fixture.flush(3)
  assert.equal(orderRequests.length, 2, `expected reload() to issue 1 refresh, got ${orderRequests.length}`)
  assert.match(container.textContent, /ORD-20261211-002/)
  assert.match(container.textContent, /2 笔订单/)

  // 4a. Query / filter tab change triggers 1 bounded fetch for the new status
  currentRows = [orderRow(3, "ORD-20261211-003", "PENDING")]
  await click(findButton(container, "待接单"))
  assert.equal(orderRequests.length, 3)
  assert.match(orderRequests[2], /\/orders\/orders\/\?status=pending$/)
  assert.match(container.textContent, /ORD-20261211-003/)

  // 4b. Session change triggers a fresh bounded fetch
  currentRows = [orderRow(4, "ORD-20261211-004", "PENDING")]
  await act(async () => {
    loginBoss(102, "boss-tok-2")
  })
  await fixture.flush(3)
  assert.equal(orderRequests.length, 4)
  assert.match(container.textContent, /ORD-20261211-004/)

  // 5. Error state surfaces existing copy and does not spin-retry infinitely; manual retry issues 1 fetch
  failOrders = true
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
  })
  await fixture.flush(3)
  assert.equal(orderRequests.length, 5)
  assert.match(container.textContent, /订单暂时没有加载成功/)
  assert.match(container.textContent, /订单列表加载异常/)

  failOrders = false
  currentRows = [orderRow(5, "ORD-20261211-005", "PENDING")]
  await click(findButton(container, "重新加载"))
  assert.equal(orderRequests.length, 6)
  assert.match(container.textContent, /ORD-20261211-005/)

  // OrderSyncBar manual refresh button also triggers exactly 1 refresh
  currentRows = [orderRow(6, "ORD-20261211-006", "PENDING")]
  await click(findButton(container, "刷新状态"))
  assert.equal(orderRequests.length, 7)
  assert.match(container.textContent, /ORD-20261211-006/)
})

test("boss useLoad hook: store slug and session revision changes invalidate scope and trigger one bounded read", async () => {
  loginBoss(201, "tok-a")
  let reads = 0
  let triggerReload: (() => void) | null = null
  let bumpTick: (() => void) | null = null

  function HookProbe() {
    const [tick, setTick] = useState(0)
    bumpTick = () => setTick((n) => n + 1)
    const state = useLoad(
      async () => {
        reads += 1
        return { read: reads, tickSeen: tick }
      },
      [],
      false,
    )
    triggerReload = state.reload
    if (state.loading) return createElement("p", null, "loading")
    if (state.error) return createElement("p", { role: "alert" }, state.error)
    return createElement("p", null, `ok:${state.data?.read}:${state.data?.tickSeen}`)
  }

  const { container } = await fixture.mount(createElement(HookProbe), 3)
  assert.equal(reads, 1)
  assert.equal(container.textContent, "ok:1:0")

  // Re-render with new inline loader must not loop
  await act(async () => {
    bumpTick?.()
  })
  await fixture.flush(3)
  assert.equal(reads, 1)

  // Manual reload() must re-fetch once and read latest closure
  await act(async () => {
    triggerReload?.()
  })
  await fixture.flush(3)
  assert.equal(reads, 2)
  assert.equal(container.textContent, "ok:2:1")

  // Store slug change + re-render triggers 1 fresh bounded read
  loc.hostname = "xa.pilot.localhost"
  loc.host = "xa.pilot.localhost"
  loc.origin = "http://xa.pilot.localhost"
  loc.href = "http://xa.pilot.localhost/boss/#/orders"
  await act(async () => {
    loginBoss(202, "tok-b")
  })
  await fixture.flush(3)
  assert.equal(reads, 3)
  assert.equal(container.textContent, "ok:3:1")
})

test("boss OrdersPage guest boundary: issues zero order reads and shows login prompt", async () => {
  clearSession("boss")
  let orderReads = 0
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) {
      return new Response(JSON.stringify(storeEnvelope("shenglang")), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    if (url.includes("/orders/orders/")) {
      orderReads += 1
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: { results: [], count: 0 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { GuestDataBoundary } = await server.ssrLoadModule("/src/business/ui.tsx")
  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/orders"] },
      createElement(
        StoreGate,
        { role: "boss" },
        createElement(GuestDataBoundary, null, createElement(OrdersPage)),
      ),
    ),
    3,
  )

  assert.equal(orderReads, 0)
  assert.match(container.textContent, /登录后查看具体数据/)
})

test("boss useLoad cancels stale in-flight responses when scope changes", async () => {
  loginBoss(301, "tok-c")
  const pending: Array<{ status: string; resolve: (value: string) => void }> = []
  let setStatusState: ((value: string) => void) | null = null

  function StaleBossProbe() {
    const [status, setStatus] = useState("all")
    setStatusState = setStatus
    const state = useLoad(
      () =>
        new Promise<string>((resolvePromise) => {
          pending.push({ status, resolve: resolvePromise })
        }),
      [status],
      false,
    )
    if (state.loading) return createElement("p", null, "loading")
    return createElement("p", null, `value:${state.data}`)
  }

  const { container } = await fixture.mount(createElement(StaleBossProbe), 3)
  assert.equal(pending.length, 1)
  assert.equal(pending[0].status, "all")

  await act(async () => {
    setStatusState?.("pending")
  })
  await fixture.flush(3)
  assert.equal(pending.length, 2)
  assert.equal(pending[1].status, "pending")

  await act(async () => {
    pending[1].resolve("fresh-pending")
  })
  await fixture.flush(3)
  assert.equal(container.textContent, "value:fresh-pending")

  await act(async () => {
    pending[0].resolve("stale-all")
  })
  await fixture.flush(3)
  assert.equal(container.textContent, "value:fresh-pending")
})
