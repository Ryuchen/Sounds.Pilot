/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, type ReactNode } from "react"
import { createServer, type Plugin } from "vite"
import {
  createDomFixture,
  DomEvent,
  type DomElement,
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
    hash: "#/gifts",
    href: "http://sl.pilot.localhost/boss/#/gifts",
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

function styleWithSetProperty(): DomElement["style"] {
  const style: Record<string, string> = {}
  Object.defineProperty(style, "setProperty", {
    value(name: string, value: string) {
      style[name] = value
    },
  })
  return style
}
const createDomElement = fixture.document.createElement.bind(fixture.document)
fixture.document.createElement = (tagName: string) => {
  const element = createDomElement(tagName)
  element.style = styleWithSetProperty()
  return element
}
const createElementNS = fixture.document.createElementNS.bind(fixture.document)
fixture.document.createElementNS = (namespace: string, tagName: string) => {
  const element = createElementNS(namespace, tagName)
  element.style = styleWithSetProperty()
  return element
}

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const selectStubId = "\0test-boss-gift-select-stub"
const dialogStubId = "\0test-boss-gift-dialog-stub"
const uiStubPlugin: Plugin = {
  name: "test-boss-gift-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@pilot/shared/ui/select") return selectStubId
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx"))
      return dialogStubId
    return null
  },
  load(id) {
    if (id === selectStubId) {
      return `
        import { createElement } from "react"
        export function Select({ value, children }) {
          return createElement("div", { "data-slot": "select", "data-value": value ?? "" }, children)
        }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectItem({ value, children }) {
          return createElement("div", { "data-slot": "select-item", "data-value": value }, children)
        }
        export function SelectTrigger({ children, ...props }) {
          return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children)
        }
        export function SelectValue({ placeholder }) {
          return createElement("span", { "data-slot": "select-value" }, placeholder || "")
        }
      `
    }
    if (id === dialogStubId) {
      return `
        import { createElement } from "react"
        export function Dialog({ open = false, children }) { return open ? createElement("div", { "data-slot": "dialog" }, children) : null }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children }) { return createElement("div", { "data-slot": "dialog-content", role: "dialog" }, children) }
        export function DialogHeader({ children }) { return createElement("div", { "data-slot": "dialog-header" }, children) }
        export function DialogFooter({ children }) { return createElement("div", { "data-slot": "dialog-footer" }, children) }
        export function DialogTitle({ children }) { return createElement("h2", { "data-slot": "dialog-title" }, children) }
        export function DialogDescription({ children }) { return createElement("div", { "data-slot": "dialog-description" }, children) }
      `
    }
    return null
  },
}
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  plugins: [uiStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { H5OrderGate } = await server.ssrLoadModule("/src/business/h5-module.tsx")
const { GiftsPage, feedGiftReceiptScope } = await server.ssrLoadModule("/src/business/gifts.tsx")
const { ProviderFeed } = await server.ssrLoadModule("/src/business/provider-feed.tsx")
const { OrdersPage } = await server.ssrLoadModule("/src/business/orders.tsx")
const { HomePage, MinePage } = await server.ssrLoadModule("/src/business/account.tsx")
const { ServicePage, CompanionPage } = await server.ssrLoadModule("/src/business/commerce.tsx")

const originalFetch = globalThis.fetch
type Entitlement = {
  status: "NOT_PURCHASED" | "ACTIVE" | "SCHEDULED" | "EXPIRED" | "SUSPENDED"
  can_create_order: boolean
  can_customize: boolean
  starts_at?: string
  ends_at?: string
}
const activeEntitlement: Entitlement = {
  status: "ACTIVE", can_create_order: true, can_customize: true,
  starts_at: "2026-01-01T00:00:00Z", ends_at: "2099-01-01T00:00:00Z",
}
const unpurchasedEntitlement: Entitlement = {
  status: "NOT_PURCHASED", can_create_order: false, can_customize: false,
}
type FetchCall = { url: string; method: string; body: unknown }

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
function findLink(container: DomNode, label: string) {
  const found = allElements(container).find(
    (node) => node.tagName === "A" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing link "${label}"\n${container.textContent}`)
  return found
}
function findButton(container: DomNode, label: string) {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button "${label}"\n${container.textContent}`)
  return found
}
function hasLink(container: DomNode, label: string) {
  return allElements(container).some(
    (node) => node.tagName === "A" && node.textContent.trim() === label,
  )
}
function linksTo(container: DomNode, href: string) {
  return allElements(container).filter(
    (node) => node.tagName === "A" && node.getAttribute("href") === href,
  )
}
function jsonResponse(data: unknown) {
  return new Response(JSON.stringify({ code: 0, msg: "ok", data }), {
    status: 200,
    headers: { "content-type": "application/json" },
  })
}
function storeData(entitlement: Entitlement) {
  return {
    id: 1,
    slug: "shenglang",
    name: "声浪电竞",
    currency_name: "浪花",
    provider_name_prefix: "SL",
    status: "ACTIVE",
    is_active: true,
    boss_url: "/",
    provider_url: "/player/",
    admin_url: "/admin/",
    capabilities: ["SAAS_MODULES_V1"],
    boss_h5: { entitlement },
  }
}
function serviceData(overrides: Record<string, unknown> = {}) {
  return {
    id: 11,
    name: "无畏契约排位陪玩",
    catalog_family: "无畏契约排位陪玩",
    description: "真人陪玩上分服务",
    price: 1000,
    coin_units_per_coin: 10,
    price_unit: "局",
    game_category_name: "无畏契约",
    gameplay_name: "排位",
    provider_requirement: { label: "黄金及以上" },
    sales_count: 12,
    is_favorited: false,
    is_gift: false,
    is_addon: false,
    purchase_mode: "DIRECT",
    highlights: [],
    rules: "下单前请核对服务时间。",
    ...overrides,
  }
}
function providerData() {
  return {
    id: 21,
    nickname: "小浪",
    avatar: "",
    can_order: true,
    eligible_service_item_ids: [11],
    level_name: "钻石",
    gender: "FEMALE",
    city: "青岛",
    rank: "王牌",
    game_category_names: ["无畏契约"],
    voice_card_url: "",
    bio: "真实陪玩介绍",
    monthly_order_amount: 2000,
    coin_units_per_coin: 10,
    hasReferenceHourlyPrice: true,
    pricePerHour: 500,
    display_tags: [],
    namings: [],
    qualifications: [],
  }
}
function installFetch(
  store: Record<string, unknown>,
  handlers: Record<string, unknown | ((url: string) => unknown)> = {},
  fallback?: unknown,
) {
  const calls: FetchCall[] = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = init?.method || "GET"
    let body: unknown = undefined
    const rawBody = init?.body
    if (typeof rawBody === "string") {
      try { body = JSON.parse(rawBody) } catch { body = rawBody }
    }
    calls.push({ url, method, body })
    if (url.includes("/stores/current/")) return jsonResponse(store)
    for (const [fragment, value] of Object.entries(handlers)) {
      if (url.includes(fragment)) {
        return jsonResponse(typeof value === "function" ? (value as (url: string) => unknown)(url) : value)
      }
    }
    if (fallback !== undefined) return jsonResponse(fallback)
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }
  return calls
}
function bossToken(cycle = 1) {
  const encoded = Buffer.from(JSON.stringify({ business_cycle: cycle })).toString("base64")
  return `eyJhbGciOiJub25lIn0.${encoded}.sig`
}
function loginBoss(cycle?: number) {
  const token = cycle === undefined ? "boss-tok-gift" : bossToken(cycle)
  persistSession("boss", {
    token,
    refresh: "boss-ref-gift",
    user: { id: 101, role: "customer", nickname: "测试老板" },
  })
}
function intentKey(scope: string, userId = 101) {
  return `pilot:store:shenglang:pilot:boss:web:intent:${userId}:${scope}`
}
function seedIntent(scope: string, value: unknown) {
  localStorage.setItem(intentKey(scope), JSON.stringify(value))
}
function readIntentLocal(scope: string) {
  const raw = localStorage.getItem(intentKey(scope))
  return raw ? JSON.parse(raw) : null
}
function mountPage(path: string, page: ReactNode, ticks = 16) {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: [path] },
      createElement(StoreGate, { role: "boss" }, page),
    ),
    ticks,
  )
}
function gatedGifts() {
  return createElement(
    H5OrderGate,
    { recovery: createElement(GiftsPage) },
    createElement(GiftsPage),
  )
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(10)
}
function alertText(container: DomNode) {
  return allElements(container)
    .filter((node) => node.getAttribute("role") === "alert")
    .map((node) => node.textContent)
    .join("\n")
}

const feedOriginal = {
  id: "feed-gift-original",
  path: "/club/provider-feed/publications/7/gifts/",
  payload: {
    published_version: 2,
    gift_service_id: 11,
    quantity: 1,
    expected_amount: 2100,
    coin_units_per_coin: 100,
    naming_title: "",
  },
  display: {
    name: "赠送给 SL-小浪",
    details: "心意礼物 × 1",
    amount: 2100,
    coin_units_per_coin: 100,
    provider_id: 2,
  },
}
const feedReceipt = {
  id: 301,
  order_no: "GIFT301",
  source_publication: { id: 7, published_version: 2 },
  gift_payment: { amount: 2100, coin_units_per_coin: 100 },
  amount: 210,
  provider: { id: 3, account_id: 2 },
  participants: [{ id: 2, nickname: "小浪" }],
}
const ordinaryOriginal = {
  id: "gift-original-55",
  path: "/orders/orders/55/tip/",
  payload: {
    items: [{ gift_service_id: 11, quantity: 1 }],
    provider_id: 2,
    expected_amount: 2100,
    naming_title: "",
  },
  display: {
    name: "赠送给 SL-小浪",
    details: "心意礼物 × 1",
    amount: 2100,
    coin_units_per_coin: 10,
    provider_id: 2,
  },
}
const directOriginal = {
  id: "gift-direct-88",
  path: "/orders/gifts/send/",
  payload: {
    items: [{ gift_service_id: 11, quantity: 1 }],
    provider_id: 2,
    expected_amount: 2100,
    naming_title: "",
  },
  display: {
    name: "赠送给 SL-小浪",
    details: "心意礼物 × 1",
    amount: 2100,
    coin_units_per_coin: 10,
    provider_id: 2,
  },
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

test("blocked gift receipt lookup stays read-only and recovers the original order", async () => {
  loginBoss(1)
  seedIntent(feedGiftReceiptScope(1, 301), feedOriginal)
  const calls = installFetch(storeData(unpurchasedEntitlement), {
    "/club/provider-feed/publications/7/gifts/receipt/": {
      status: "COMMITTED",
      fundResult: { code: 0, data: feedReceipt },
    },
  })
  const { container } = await mountPage("/gifts?receipt_order=301", gatedGifts())
  assert.match(container.textContent, /自主下单暂未开放/)
  assert.equal(hasLink(container, "送给 TA"), false)
  assert.equal(container.textContent.includes("挑选心意"), false)
  assert.equal(findLink(container, "查看礼物单").getAttribute("href"), "/orders?type=gift")
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)

  await click(findButton(container, "查询原动态赠礼回执"))
  const post = calls.find((call) => call.url.includes("/club/provider-feed/publications/7/gifts/receipt/"))
  assert.ok(post, "missing original receipt lookup")
  assert.equal(post.method, "POST")
  assert.deepEqual(post.body, {
    payload: feedOriginal.payload,
    client_request_id: feedOriginal.id,
  })
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)
  assert.match(container.textContent, /心意已送达/)
  assert.match(container.textContent, /GIFT301/)
})

test("blocked receipt lookup keeps unresolved or mismatched records without creating gifts", async () => {
  loginBoss(1)
  seedIntent(feedGiftReceiptScope(1, 301), feedOriginal)
  let response: unknown = { status: "UNKNOWN" }
  const calls = installFetch(storeData(unpurchasedEntitlement), {
    "/club/provider-feed/publications/7/gifts/receipt/": () => response,
  })
  const { container } = await mountPage("/gifts?receipt_order=301", gatedGifts())
  await click(findButton(container, "查询原动态赠礼回执"))
  assert.match(alertText(container), /暂未查到本单的确定回执/)
  assert.ok(readIntentLocal(feedGiftReceiptScope(1, 301)))
  assert.equal(hasLink(container, "送给 TA"), false)

  response = {
    status: "COMMITTED",
    fundResult: {
      code: 0,
      data: { ...feedReceipt, gift_payment: { amount: 999, coin_units_per_coin: 100 } },
    },
  }
  await click(findButton(container, "查询原动态赠礼回执"))
  assert.match(alertText(container), /暂未查到本单的确定回执/)
  assert.ok(readIntentLocal(feedGiftReceiptScope(1, 301)))

  response = {
    status: "COMMITTED",
    fundResult: { code: 0, data: { ...feedReceipt, id: 302 } },
  }
  await click(findButton(container, "查询原动态赠礼回执"))
  assert.match(alertText(container), /赠礼回执与本单编号不匹配/)
  assert.ok(readIntentLocal(feedGiftReceiptScope(1, 301)))
  assert.equal(calls.every((call) => call.method === "GET" && call.url.includes("/stores/current/") || call.url.includes("/gifts/receipt/")), true)
})

test("blocked pending feed gift only offers original receipt lookup and keeps unknown records", async () => {
  loginBoss(1)
  seedIntent("feed-gift:1", feedOriginal)
  const calls = installFetch(storeData(unpurchasedEntitlement), {
    "/club/provider-feed/publications/7/gifts/receipt/": { status: "UNKNOWN" },
  })
  const { container } = await mountPage("/gifts", gatedGifts())
  assert.ok(readIntentLocal("feed-gift:1"))
  assert.match(container.textContent, /原赠礼结果待核对/)
  assert.equal(container.textContent.includes("重试原请求"), false)
  assert.equal(container.textContent.includes("送给 TA"), false)
  assert.equal(container.textContent.includes("挑选心意"), false)
  assert.equal(findLink(container, "查看礼物单").getAttribute("href"), "/orders?type=gift")
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)

  await click(findButton(container, "核对原请求"))
  const post = calls.find((call) => call.url.includes("/club/provider-feed/publications/7/gifts/receipt/"))
  assert.ok(post, "missing feed gift receipt POST")
  assert.equal(post.method, "POST")
  assert.deepEqual(post.body, {
    payload: feedOriginal.payload,
    client_request_id: feedOriginal.id,
  })
  assert.match(alertText(container), /暂未查到确定结果/)
  assert.ok(readIntentLocal("feed-gift:1"))
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)
  assert.equal(container.textContent.includes("重试原请求"), false)
})

test("blocked pending ordinary gift uses the existing receipt path without asking for context", async () => {
  loginBoss(1)
  seedIntent("gift", ordinaryOriginal)
  const calls = installFetch(storeData(unpurchasedEntitlement), {
    "/orders/gifts/receipt/": {
      status: "COMMITTED",
      fundResult: {
        code: 0,
        data: {
          id: 401,
          order_no: "GIFT401",
          source_order: 55,
          amount: 2100,
          provider: { id: 3, account_id: 2 },
          participants: [{ id: 2, nickname: "小浪" }],
        },
      },
    },
  })
  const { container } = await mountPage("/gifts", gatedGifts())
  assert.equal(container.textContent.includes("重试原请求"), false)
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)

  await click(findButton(container, "核对原请求"))
  const post = calls.find((call) => call.url.includes("/orders/gifts/receipt/"))
  assert.ok(post, "missing ordinary gift receipt POST")
  assert.equal(post.method, "POST")
  assert.deepEqual(post.body, {
    path: ordinaryOriginal.path,
    payload: ordinaryOriginal.payload,
    client_request_id: ordinaryOriginal.id,
  })
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), false)
  assert.equal(readIntentLocal("gift"), null)
  assert.match(container.textContent, /心意已送达/)
  assert.match(container.textContent, /GIFT401/)
})

test("order gift receipt lookup keeps the original request unless source, recipient and fields match", async () => {
  loginBoss(1)
  seedIntent("gift", ordinaryOriginal)
  const receipt = {
    id: 401,
    order_no: "GIFT401",
    source_order: 55,
    amount: 2100,
    provider: { id: 3, account_id: 2 },
    participants: [{ id: 2, nickname: "小浪" }],
  }
  const missingSource: Record<string, unknown> = { ...receipt }
  delete missingSource.source_order
  const missingProvider: Record<string, unknown> = { ...receipt }
  delete missingProvider.provider
  const badReceipts: Record<string, unknown>[] = [
    { ...receipt, source_order: 56 },
    missingSource,
    { ...receipt, provider: { id: 3, account_id: 9 }, participants: [{ id: 9, nickname: "其他" }] },
    missingProvider,
    { ...receipt, participants: undefined },
    { ...receipt, source_publication: { id: 7, published_version: 2 } },
  ]
  let response: unknown = { status: "COMMITTED", fundResult: { code: 0, data: receipt } }
  const calls = installFetch(storeData(unpurchasedEntitlement), {
    "/orders/gifts/receipt/": () => response,
  })
  const { container } = await mountPage("/gifts", gatedGifts())
  for (const bad of badReceipts) {
    response = { status: "COMMITTED", fundResult: { code: 0, data: bad } }
    await click(findButton(container, "核对原请求"))
    assert.match(alertText(container), /暂未查到确定结果/)
    assert.ok(readIntentLocal("gift"))
    assert.equal(container.textContent.includes("心意已送达"), false)
  }
  response = { status: "COMMITTED", fundResult: { code: 0, data: receipt } }
  await click(findButton(container, "核对原请求"))
  assert.equal(readIntentLocal("gift"), null)
  assert.match(container.textContent, /心意已送达/)
  assert.match(container.textContent, /GIFT401/)
  assert.equal(
    calls.every((call) =>
      call.method === "GET" && call.url.includes("/stores/current/") ||
      call.method === "POST" && call.url.includes("/orders/gifts/receipt/")
    ),
    true,
  )
})

test("direct gift path verifies matching basket receipts and rejects cross-path receipts", async () => {
  loginBoss(1)
  seedIntent("gift", directOriginal)
  const badReceipts: Record<string, unknown>[] = [
    {
      id: 401, order_no: "GIFT401", source_order: null, amount: 2100,
      provider: { id: 3, account_id: 2 }, participants: [{ id: 2, nickname: "小浪" }],
      source_publication: { id: 7, published_version: 2 },
    },
    {
      id: 401, order_no: "GIFT401", source_order: 55, amount: 2100,
      provider: { id: 3, account_id: 2 }, participants: [{ id: 2, nickname: "小浪" }],
    },
  ]
  const basketReceipt = {
    orders: [{
      id: 501, order_no: "GIFT501", source_order: null, amount: 2100,
      provider: { id: 3, account_id: 2 }, participants: [{ id: 2, nickname: "小浪" }],
    }],
    amount: 2100,
    quantity: 1,
    naming_days: 0,
  }
  let response: unknown = { status: "COMMITTED", fundResult: { code: 0, data: badReceipts[0] } }
  installFetch(storeData(unpurchasedEntitlement), {
    "/orders/gifts/receipt/": () => response,
  })
  const { container } = await mountPage("/gifts", gatedGifts())
  for (const bad of badReceipts) {
    response = { status: "COMMITTED", fundResult: { code: 0, data: bad } }
    await click(findButton(container, "核对原请求"))
    assert.match(alertText(container), /暂未查到确定结果/)
    assert.ok(readIntentLocal("gift"))
  }
  response = { status: "COMMITTED", fundResult: { code: 0, data: basketReceipt } }
  await click(findButton(container, "核对原请求"))
  assert.equal(readIntentLocal("gift"), null)
  assert.match(container.textContent, /心意已送达/)
  assert.match(container.textContent, /已生成 1 笔礼物单/)
})

test("blocked gift recovery treats zero amount or incomplete intents as incomplete", async () => {
  const invalidIntents = [
    {
      ...feedOriginal,
      payload: { ...feedOriginal.payload, expected_amount: 0 },
      display: { ...feedOriginal.display, amount: 0 },
    },
    {
      ...feedOriginal,
      payload: { ...feedOriginal.payload, gift_service_id: 0 },
    },
    {
      ...feedOriginal,
      display: { ...feedOriginal.display, provider_id: undefined },
    },
    {
      ...ordinaryOriginal,
      payload: { ...ordinaryOriginal.payload, items: [] },
    },
  ]
  for (const invalid of invalidIntents) {
    await fixture.cleanup()
    loginBoss(1)
    const scope = invalid.path.startsWith("/club/") ? "feed-gift:1" : "gift"
    seedIntent(scope, invalid)
    const calls = installFetch(storeData(unpurchasedEntitlement), {})
    const { container } = await mountPage("/gifts", gatedGifts())
    assert.match(alertText(container), /原赠礼凭证不完整或暂不可读取/)
    assert.equal(
      allElements(container).some(
        (node) => node.tagName === "BUTTON" && node.textContent.includes("核对原请求"),
      ),
      false,
    )
    assert.ok(readIntentLocal(scope))
    assert.equal(
      calls.some((call) => call.url.includes("/gifts/receipt/") || call.url.includes("/gifts/context/")),
      false,
    )
  }
})

test("closed ordering cannot start a new gift from a gift link", async () => {
  loginBoss(1)
  const calls = installFetch(storeData(unpurchasedEntitlement), {})
  const { container } = await mountPage("/gifts?order_id=55&provider_id=2", gatedGifts())
  assert.match(container.textContent, /自主下单暂未开放/)
  assert.equal(container.textContent.includes("送给 TA"), false)
  assert.equal(container.textContent.includes("挑选心意"), false)
  assert.equal(
    calls.some((call) =>
      call.method === "POST" ||
      call.url.includes("/orders/gifts/context/") ||
      call.url.includes("/gifts/send/") ||
      call.url.includes("/tip/")
    ),
    false,
  )
})

test("active gift page keeps the catalog and send entry", async () => {
  loginBoss(1)
  const calls = installFetch(storeData(activeEntitlement), {
    "/orders/gifts/context/": {
      gifts: [{
        id: 11, name: "心意礼物", price: 100, unit_price: 100,
        gift_naming_days: 0, service_category_name: "常规礼物",
      }],
      recipients: [{ id: 2, nickname: "小浪" }],
      balance: 10000,
      prepaid_balance: 10000,
      wallet_active: true,
      coin_units_per_coin: 10,
      max_quantity: 10,
      gifting_available: true,
    },
  })
  const { container } = await mountPage("/gifts", gatedGifts())
  assert.equal(container.textContent.includes("自主下单暂未开放"), false)
  assert.match(container.textContent, /把心意，送给 TA/)
  assert.match(container.textContent, /挑选心意/)
  findButton(container, "送给 TA")
  assert.equal(calls.some((call) => call.url.includes("/orders/gifts/context/")), true)
})

test("blocked home and mine hide new gift entries but keep historical order entry", async () => {
  loginBoss(1)
  installFetch(storeData(unpurchasedEntitlement), { "/users/checkin/": null }, [])
  const home = await mountPage("/home", createElement(HomePage), 20)
  assert.equal(linksTo(home.container, "/gifts").length, 0)
  assert.equal(hasLink(home.container, "心意礼物"), false)
  assert.equal(hasLink(home.container, "把欣赏，送给 TA"), false)
  assert.ok(linksTo(home.container, "/checkin").length > 0)
  await fixture.cleanup()

  loginBoss(1)
  installFetch(storeData(unpurchasedEntitlement), {
    "/users/me/": { id: 101, nickname: "测试老板", avatar: "", isWechatBound: true },
    "/wallet/info/": { balance: 100, coin_units_per_coin: 10 },
    "/orders/stats/": {},
    "/club/me/": { vip: null, boss_type: null, display_tags: [], points: 0 },
  }, [])
  const mine = await mountPage("/mine", createElement(MinePage), 20)
  assert.equal(linksTo(mine.container, "/gifts").length, 0)
  assert.equal(findLink(mine.container, "礼物单").getAttribute("href"), "/orders?type=gift")

  await fixture.cleanup()
  loginBoss(1)
  installFetch(storeData(activeEntitlement), { "/users/checkin/": null }, [])
  const activeHome = await mountPage("/home", createElement(HomePage), 20)
  assert.ok(linksTo(activeHome.container, "/gifts").length > 0)
  assert.equal(hasLink(activeHome.container, "心意礼物"), true)
})

test("blocked companion and gift service hide new-gift entries while active stores keep them", async () => {
  loginBoss(1)
  installFetch(storeData(unpurchasedEntitlement), {
    "/users/escorts/21/": providerData(),
    "/orders/services/11/": serviceData(),
  })
  const blockedCompanion = await mountPage(
    "/companion-detail?id=21&service_id=11",
    createElement(CompanionPage),
  )
  assert.equal(hasLink(blockedCompanion.container, "送礼物"), false)
  assert.equal(
    allElements(blockedCompanion.container).some(
      (node) => node.tagName === "A" && (node.getAttribute("href") || "").includes("/gifts"),
    ),
    false,
  )
  assert.equal(findLink(blockedCompanion.container, "联系客服安排").getAttribute("href"), "/support?service_id=11&provider_id=21")
  await fixture.cleanup()

  loginBoss(1)
  installFetch(storeData(unpurchasedEntitlement), {
    "/orders/services/11/evaluations/": { list: [], total: 0 },
    "/orders/services/11/": serviceData({ is_gift: true }),
  })
  const blockedService = await mountPage("/service?id=11", createElement(ServicePage))
  assert.equal(hasLink(blockedService.container, "前往赠礼"), false)
  await fixture.cleanup()

  loginBoss(1)
  installFetch(storeData(activeEntitlement), {
    "/users/escorts/21/": providerData(),
    "/orders/services/11/": serviceData(),
  })
  const activeCompanion = await mountPage(
    "/companion-detail?id=21&service_id=11",
    createElement(CompanionPage),
  )
  assert.equal(findLink(activeCompanion.container, "送礼物").getAttribute("href"), "/gifts?provider_id=21")

  await fixture.cleanup()
  loginBoss(1)
  installFetch(storeData(activeEntitlement), {
    "/orders/services/11/evaluations/": { list: [], total: 0 },
    "/orders/services/11/": serviceData({ is_gift: true }),
  })
  const activeService = await mountPage("/service?id=11", createElement(ServicePage))
  assert.equal(findLink(activeService.container, "前往赠礼").getAttribute("href"), "/gifts")
})

test("provider feed hides only the new gift entry and filters evaluation orders by author account id", async () => {
  const publication = {
    id: 7,
    text: "本店公开动态",
    published_at: "2026-01-01T00:00:00Z",
    published_version: 3,
    author: { id: 2, nickname: "小浪" },
  }
  const orders = [
    {
      id: 101, order_no: "O101", service_name_snapshot: "作者单陪",
      participants: [{ id: 2, nickname: "小浪" }],
      provider: { id: 3, account_id: 2, nickname: "小浪" },
    },
    {
      id: 102, order_no: "O102", service_name_snapshot: "作者多人",
      participants: [{ id: 2, nickname: "小浪" }, { id: 9, nickname: "其他" }],
      provider: { id: 9, account_id: 9, nickname: "其他" },
    },
    {
      id: 103, order_no: "O103", service_name_snapshot: "旧ID他人",
      participants: [{ id: 9, nickname: "其他" }],
      provider: { id: 2, account_id: 9, nickname: "其他" },
    },
    {
      id: 104, order_no: "O104", service_name_snapshot: "其他作者",
      participants: [{ id: 9, nickname: "其他" }],
      provider: { id: 9, account_id: 9, nickname: "其他" },
    },
    {
      id: 105, order_no: "O105", service_name_snapshot: "作者礼物",
      is_gift_snapshot: true,
      service: { name: "作者礼物", is_gift: true },
      participants: [{ id: 2, nickname: "小浪" }],
      provider: { id: 3, account_id: 2, nickname: "小浪" },
    },
    {
      id: 106, order_no: "O106", service_name_snapshot: "账号回退",
      participants: [],
      provider: { id: 3, account_id: 2, nickname: "小浪" },
    },
  ]
  const handlers = {
    "/club/provider-feed/publications/7/evaluations/": { list: [], next_before_id: null },
    "/club/provider-feed/publications/7/": publication,
    "/orders/orders/?status=completed": orders,
  }
  loginBoss(1)
  installFetch(storeData(unpurchasedEntitlement), handlers)
  const blocked = await mountPage(
    "/messages?tab=providers",
    createElement(ProviderFeed, { publicationId: "7", serviceOrderId: null }),
    24,
  )
  assert.match(blocked.container.textContent, /本店公开动态/)
  assert.equal(hasLink(blocked.container, "送礼物"), false)
  assert.equal(hasLink(blocked.container, "核对赠礼"), false)
  const values = allElements(blocked.container)
    .filter((node) => node.getAttribute("data-slot") === "select-item")
    .map((node) => node.getAttribute("data-value"))
  assert.ok(values.includes("101"), "single author order missing")
  assert.ok(values.includes("102"), "multi-participant author order missing")
  assert.ok(values.includes("106"), "provider.account_id fallback missing")
  assert.equal(values.includes("103"), false, "legacy provider.id must not match")
  assert.equal(values.includes("104"), false, "other author order must be hidden")
  assert.equal(values.includes("105"), false, "gift order must be hidden")
  assert.equal(blocked.container.textContent.includes("旧ID他人"), false)
  assert.equal(blocked.container.textContent.includes("其他作者"), false)
  assert.equal(blocked.container.textContent.includes("作者礼物"), false)
  await fixture.cleanup()

  loginBoss(1)
  installFetch(storeData(activeEntitlement), handlers)
  const active = await mountPage(
    "/messages?tab=providers",
    createElement(ProviderFeed, { publicationId: "7", serviceOrderId: null }),
    24,
  )
  const gift = findLink(active.container, "送礼物").getAttribute("href") || ""
  assert.match(gift, /publication_id=7/)
  assert.match(gift, /provider_id=2/)
  assert.equal(hasLink(active.container, "核对赠礼"), false)
})

test("pending gift recovery entry is reachable from orders and publication detail for active and blocked H5", async () => {
  const publication = {
    id: 7,
    text: "本店公开动态",
    published_at: "2026-01-01T00:00:00Z",
    published_version: 3,
    author: { id: 2, nickname: "小浪" },
  }
  const feedHandlers = {
    "/club/provider-feed/publications/7/evaluations/": { list: [], next_before_id: null },
    "/club/provider-feed/publications/7/": publication,
    "/orders/orders/?status=completed": [],
  }
  for (const [label, entitlement] of [
    ["blocked", unpurchasedEntitlement],
    ["active", activeEntitlement],
  ] as const) {
    await fixture.cleanup()
    loginBoss(1)
    installFetch(storeData(entitlement), feedHandlers)
    const emptyDetail = await mountPage(
      "/messages?tab=providers",
      createElement(ProviderFeed, { publicationId: "7", serviceOrderId: null }),
      24,
    )
    assert.equal(hasLink(emptyDetail.container, "核对赠礼"), false, `${label} detail without pending gift`)

    await fixture.cleanup()
    loginBoss(1)
    installFetch(storeData(entitlement), { "/orders/orders/": [] })
    const emptyOrders = await mountPage("/orders", createElement(OrdersPage), 24)
    assert.equal(hasLink(emptyOrders.container, "核对赠礼"), false, `${label} orders without pending gift`)

    await fixture.cleanup()
    loginBoss(1)
    seedIntent("feed-gift:1", feedOriginal)
    installFetch(storeData(entitlement), feedHandlers)
    const detail = await mountPage(
      "/messages?tab=providers",
      createElement(ProviderFeed, { publicationId: "7", serviceOrderId: null }),
      24,
    )
    assert.equal(findLink(detail.container, "核对赠礼").getAttribute("href"), "/gifts")
    assert.equal(hasLink(detail.container, "送礼物"), label === "active")
    assert.equal(detail.container.textContent.includes("心意礼物"), false)

    await fixture.cleanup()
    loginBoss(1)
    seedIntent("feed-gift:1", feedOriginal)
    installFetch(storeData(entitlement), { "/orders/orders/": [] })
    const orders = await mountPage("/orders", createElement(OrdersPage), 24)
    assert.equal(findLink(orders.container, "核对赠礼").getAttribute("href"), "/gifts")
    assert.equal(orders.container.textContent.includes("SL-小浪"), false)
    assert.equal(orders.container.textContent.includes("心意礼物"), false)
  }

  await fixture.cleanup()
  loginBoss(1)
  localStorage.setItem(intentKey("feed-gift:1"), "{broken-secret")
  installFetch(storeData(unpurchasedEntitlement), { "/orders/orders/": [] })
  const damagedOrders = await mountPage("/orders", createElement(OrdersPage), 24)
  assert.equal(findLink(damagedOrders.container, "核对赠礼").getAttribute("href"), "/gifts")
  assert.equal(damagedOrders.container.textContent.includes("broken-secret"), false)

  await fixture.cleanup()
  loginBoss(1)
  localStorage.setItem(intentKey("feed-gift:1"), "{broken-secret")
  installFetch(storeData(unpurchasedEntitlement), feedHandlers)
  const damagedDetail = await mountPage(
    "/messages?tab=providers",
    createElement(ProviderFeed, { publicationId: "7", serviceOrderId: null }),
    24,
  )
  assert.equal(findLink(damagedDetail.container, "核对赠礼").getAttribute("href"), "/gifts")
  assert.equal(damagedDetail.container.textContent.includes("broken-secret"), false)
})
