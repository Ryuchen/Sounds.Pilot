/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement, type ReactNode } from "react"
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
    hash: "#/service",
    href: "http://sl.pilot.localhost/boss/#/service",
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
const selectStubId = "\0test-boss-h5-order-select-stub"
const selectStubPlugin: Plugin = {
  name: "test-boss-h5-order-select-stub",
  enforce: "pre",
  resolveId(source) {
    return source === "@pilot/shared/ui/select" ? selectStubId : null
  },
  load(id) {
    if (id !== selectStubId) return null
    return `
      import { createElement } from "react"
      export function Select({ value, children }) {
        return createElement("div", { "data-slot": "select", "data-value": value ?? "" }, children)
      }
      export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
      export function SelectItem({ value, children }) { return createElement("div", { "data-slot": "select-item", "data-value": value }, children) }
      export function SelectTrigger({ children, ...props }) { return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children) }
      export function SelectValue({ placeholder }) { return createElement("span", { "data-slot": "select-value" }, placeholder || "") }
    `
  },
}
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  plugins: [selectStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { h5OrderGateBlocks, H5OrderGate } = await server.ssrLoadModule("/src/business/h5-module.tsx")
const { ServicePage, CompanionsPage, CompanionPage } = await server.ssrLoadModule("/src/business/commerce.tsx")

const originalFetch = globalThis.fetch

type Entitlement = {
  status: "NOT_PURCHASED" | "ACTIVE" | "SCHEDULED" | "EXPIRED" | "SUSPENDED"
  can_create_order: boolean
  can_customize: boolean
  starts_at?: string
  ends_at?: string
}

const activeEntitlement: Entitlement = {
  status: "ACTIVE",
  can_create_order: true,
  can_customize: true,
  starts_at: "2026-01-01T00:00:00Z",
  ends_at: "2099-01-01T00:00:00Z",
}
const unpurchasedEntitlement: Entitlement = {
  status: "NOT_PURCHASED",
  can_create_order: false,
  can_customize: false,
}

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

function jsonResponse(data: unknown) {
  return new Response(JSON.stringify({ code: 0, msg: "ok", data }), {
    status: 200,
    headers: { "content-type": "application/json" },
  })
}
function storeData(
  entitlement: Entitlement | null,
  options: { capabilities?: string[]; boss_h5?: unknown } = {},
) {
  const data: Record<string, unknown> = {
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
    boss_h5: options.boss_h5 !== undefined ? options.boss_h5 : { entitlement },
  }
  if (options.capabilities !== undefined) data.capabilities = options.capabilities
  return data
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
function providerData(overrides: Record<string, unknown> = {}) {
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
    ...overrides,
  }
}
function installFetch(
  store: Record<string, unknown>,
  handlers: Record<string, unknown | ((url: string) => unknown)>,
) {
  const calls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    calls.push(url)
    if (url.includes("/stores/current/")) return jsonResponse(store)
    for (const [fragment, value] of Object.entries(handlers)) {
      if (url.includes(fragment)) {
        return jsonResponse(typeof value === "function" ? (value as (url: string) => unknown)(url) : value)
      }
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  return calls
}
function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-tok-h5-entry",
    refresh: "boss-ref-h5-entry",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}
function mountPage(path: string, page: ReactNode, ticks = 6) {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: [path] },
      createElement(StoreGate, { role: "boss" }, page),
    ),
    ticks,
  )
}
function serviceHandlers(service = serviceData()) {
  return {
    "/orders/services/11/evaluations/": { list: [], total: 0 },
    "/orders/services/11/": service,
  }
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

test("new-order gate reuses H5OrderGate admission and never treats unknown as active", () => {
  assert.equal(h5OrderGateBlocks({ capabilities: [], boss_h5: { entitlement: activeEntitlement } }, true), false)
  assert.equal(h5OrderGateBlocks({ capabilities: [], boss_h5: { entitlement: activeEntitlement } }, false), false)
  for (const status of ["NOT_PURCHASED", "SCHEDULED", "EXPIRED", "SUSPENDED"] as const) {
    assert.equal(
      h5OrderGateBlocks({ capabilities: [], boss_h5: { entitlement: { status, can_create_order: false, can_customize: false } } }, true),
      true,
      status,
    )
  }
  assert.equal(h5OrderGateBlocks({ capabilities: [], boss_h5: { entitlement: null } }, true), true)
  assert.equal(h5OrderGateBlocks({ capabilities: [], boss_h5: { entitlement: null } }, false), false)
  assert.equal(h5OrderGateBlocks({ capabilities: ["SAAS_MODULES_V1"], boss_h5: { entitlement: null } }, false), true)
  assert.equal(h5OrderGateBlocks({ capabilities: ["SAAS_MODULES_V1"] }, false), true)
  assert.equal(h5OrderGateBlocks({ capabilities: [] }, true), false)
})

test("service detail replaces new-order buttons with support context for an unpurchased store", async () => {
  loginBoss()
  installFetch(storeData(unpurchasedEntitlement), serviceHandlers())
  const { container } = await mountPage("/service?id=11", createElement(ServicePage))
  const text = container.textContent
  assert.match(text, /无畏契约排位陪玩/)
  assert.match(text, /服务评价/)
  assert.match(text, /该套餐暂无公开评价/)
  assert.match(text, /收藏/)
  const support = findLink(container, "联系客服安排")
  assert.equal(support.getAttribute("href"), "/support?service_id=11")
  assert.equal(hasLink(container, "挑选陪玩"), false)
  assert.equal(hasLink(container, "确认服务"), false)
  assert.doesNotMatch(text, /服务亮点待补充|当前套餐暂无附加项目|服务如何开始/)
})

test("service detail keeps the original entries for an active store and omits empty cards", async () => {
  loginBoss()
  installFetch(
    storeData(activeEntitlement),
    serviceHandlers(serviceData({ highlights: ["全程真人陪玩"] })),
  )
  const { container } = await mountPage("/service?id=11", createElement(ServicePage))
  assert.match(container.textContent, /全程真人陪玩/)
  assert.equal(findLink(container, "挑选陪玩").getAttribute("href"), "/companion-picker?service_id=11")
  assert.equal(findLink(container, "确认服务").getAttribute("href"), "/checkout?service_id=11")
  assert.equal(hasLink(container, "联系客服安排"), false)
  assert.doesNotMatch(container.textContent, /服务亮点待补充|当前套餐暂无附加项目/)
})

test("service detail blocks order entry when entitlement is unknown and never shows it as active", async () => {
  loginBoss()
  installFetch(
    storeData(null, { boss_h5: { entitlement: null, errorCode: "H5_ENTITLEMENT_UNAVAILABLE" } }),
    serviceHandlers(),
  )
  const { container } = await mountPage("/service?id=11", createElement(ServicePage))
  assert.equal(findLink(container, "联系客服安排").getAttribute("href"), "/support?service_id=11")
  assert.equal(hasLink(container, "挑选陪玩"), false)
  assert.equal(hasLink(container, "确认服务"), false)
  assert.doesNotMatch(container.textContent, /已开通|已购/)
})

test("companion picker shows support with service context and preserves details for an unpurchased store", async () => {
  loginBoss()
  installFetch(storeData(unpurchasedEntitlement), {
    "/users/escorts/": [providerData()],
    "/orders/game-categories/": [],
    "/orders/services/11/": serviceData(),
  })
  const { container } = await mountPage(
    "/companion-picker?service_id=11",
    createElement(CompanionsPage, { picker: true }),
  )
  assert.match(container.textContent, /小浪/)
  assert.equal(findLink(container, "联系客服安排").getAttribute("href"), "/support?service_id=11")
  const detail = findLink(container, "查看详情")
  assert.match(detail.getAttribute("href") || "", /\/companion-detail\?id=21&service_id=11/)
  assert.equal(
    allElements(container).some(
      (node) =>
        node.tagName === "BUTTON" &&
        ["确认选择并下单", "不指定陪玩，继续"].includes(node.textContent.trim()),
    ),
    false,
  )
})

test("companion picker keeps the original action for an active store", async () => {
  loginBoss()
  installFetch(storeData(activeEntitlement), {
    "/users/escorts/": [providerData()],
    "/orders/game-categories/": [],
    "/orders/services/11/": serviceData(),
  })
  const { container } = await mountPage(
    "/companion-picker?service_id=11",
    createElement(CompanionsPage, { picker: true }),
  )
  findButton(container, "不指定陪玩，继续")
  assert.equal(hasLink(container, "联系客服安排"), false)
  assert.ok(findLink(container, "查看详情").getAttribute("href"))
})

test("companion directory service context routes dispatch entry to support when ordering is unavailable", async () => {
  loginBoss()
  installFetch(storeData(unpurchasedEntitlement), {
    "/users/escorts/": [providerData()],
    "/orders/game-categories/": [],
    "/orders/services/11/": serviceData(),
  })
  const { container } = await mountPage(
    "/companions?service_id=11",
    createElement(CompanionsPage),
  )
  assert.equal(findLink(container, "联系客服安排").getAttribute("href"), "/support?service_id=11")
  assert.equal(hasLink(container, "交给平台派单"), false)
  assert.match(container.textContent, /小浪/)
  assert.equal(
    allElements(container).some(
      (node) =>
        node.tagName === "A" &&
        (node.getAttribute("href") || "").includes("/companion-detail?id=21"),
    ),
    true,
  )
})

test("companion detail uses support instead of the checkout action and preserves gift/return paths", async () => {
  loginBoss()
  installFetch(storeData(unpurchasedEntitlement), {
    "/users/escorts/21/": providerData(),
    "/orders/services/11/": serviceData(),
  })
  const { container } = await mountPage(
    "/companion-detail?id=21&service_id=11",
    createElement(CompanionPage),
  )
  assert.match(container.textContent, /小浪/)
  assert.equal(
    findLink(container, "联系客服安排").getAttribute("href"),
    "/support?service_id=11&provider_id=21",
  )
  assert.equal(findLink(container, "送礼物").getAttribute("href"), "/gifts?provider_id=21")
  assert.equal(hasLink(container, "选择 TA 的服务"), false)
  await fixture.cleanup()
  loginBoss()

  const fromPicker = await mountPage(
    "/companion-detail?id=21&service_id=11&from_picker=1&selected_provider_ids=21",
    createElement(CompanionPage),
  )
  findLink(fromPicker.container, "返回挑选列表")
  assert.equal(hasLink(fromPicker.container, "联系客服安排"), false)
  assert.equal(hasLink(fromPicker.container, "选择 TA"), false)
})

test("companion detail keeps the checkout action for an active store", async () => {
  loginBoss()
  installFetch(storeData(activeEntitlement), {
    "/users/escorts/21/": providerData(),
    "/orders/services/11/": serviceData(),
  })
  const { container } = await mountPage(
    "/companion-detail?id=21&service_id=11",
    createElement(CompanionPage),
  )
  const select = findLink(container, "选择 TA 的服务")
  assert.match(select.getAttribute("href") || "", /^\/checkout\?service_id=11/)
  assert.equal(hasLink(container, "联系客服安排"), false)
})

test("manual checkout protection and historical receipt recovery remain unchanged", async () => {
  loginBoss()
  installFetch(storeData(unpurchasedEntitlement), {})
  const { container } = await mountPage(
    "/checkout",
    createElement(
      H5OrderGate,
      { checkout: true, recovery: createElement("p", null, "原请求待核对") },
      createElement("p", null, "确认下单内容"),
    ),
  )
  const text = container.textContent
  assert.match(text, /自主下单暂未开放/)
  assert.match(text, /原请求待核对/)
  assert.doesNotMatch(text, /确认下单内容/)
  assert.equal(findLink(container, "联系客服").getAttribute("href"), "/support")
  assert.equal(findLink(container, "查看我的订单").getAttribute("href"), "/orders")
  await fixture.cleanup()
  loginBoss()

  installFetch(storeData(activeEntitlement), {})
  const active = await mountPage(
    "/checkout",
    createElement(
      H5OrderGate,
      { checkout: true, recovery: createElement("p", null, "原请求待核对") },
      createElement("p", null, "确认下单内容"),
    ),
  )
  assert.match(active.container.textContent, /确认下单内容/)
  assert.doesNotMatch(active.container.textContent, /自主下单暂未开放/)
})
