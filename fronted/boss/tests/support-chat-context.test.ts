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
    hash: "#/support",
    href: "http://sl.pilot.localhost/boss/#/support",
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
const selectStubId = "\0test-boss-support-context-select-stub"
const selectStubPlugin: Plugin = {
  name: "test-boss-support-context-select-stub",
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

const { StoreGate, clearSession, persistSession, saveChatDraft } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { SupportPage, ChatPage } = await server.ssrLoadModule("/src/business/content.tsx")

const originalFetch = globalThis.fetch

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
function hasLink(container: DomNode, label: string) {
  return allElements(container).some(
    (node) => node.tagName === "A" && node.textContent.trim() === label,
  )
}
function findButton(container: DomNode, label: string) {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button "${label}"\n${container.textContent}`)
  return found
}
function textareaValue(container: DomNode) {
  const textarea = allElements(container).find((node) => node.tagName === "TEXTAREA")
  assert.ok(textarea, `missing textarea\n${container.textContent}`)
  return (textarea as unknown as { value?: string }).value || ""
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(3)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status === 200 ? 0 : status, msg: status === 200 ? "ok" : String(data), data: status === 200 ? data : null }), {
    status,
    headers: { "content-type": "application/json" },
  })
}
function installFetch(
  handlers: Record<string, unknown | (() => unknown)>,
) {
  const calls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    calls.push(url)
    if (url.includes("/stores/current/")) {
      return jsonResponse({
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
      })
    }
    for (const [fragment, value] of Object.entries(handlers)) {
      if (url.includes(fragment)) {
        const result = typeof value === "function" ? (value as () => unknown)() : value
        return result instanceof Response ? result : jsonResponse(result)
      }
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  return calls
}
function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-tok-support-context",
    refresh: "boss-ref-support-context",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}
function mountPage(path: string, page: ReactNode, ticks = 10) {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: [path] },
      createElement(StoreGate, { role: "boss" }, page),
    ),
    ticks,
  )
}
const supportCard = () => ({
  id: 3,
  name: "门店客服",
  company: "声浪电竞",
  avatar_url: "",
  wecom_service_url: "",
  customer_reference: "BOSS-001",
  order_no: "",
})
const serviceData = (overrides: Record<string, unknown> = {}) => ({
  id: 11,
  name: "无畏契约排位陪玩",
  price: 1000,
  coin_units_per_coin: 10,
  price_unit: "局",
  ...overrides,
})
const providerData = (overrides: Record<string, unknown> = {}) => ({
  id: 21,
  nickname: "小浪",
  can_order: true,
  eligible_service_item_ids: [11],
  ...overrides,
})
const chatSession = () => ({
  session: { id: 5 },
  messages: [],
  has_more: false,
  next_before_id: null,
})

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

test("support page shows verified package and provider, keeps context in chat, and hides empty WeCom noise", async () => {
  loginBoss()
  installFetch({
    "/support/contact-card/": supportCard(),
    "/orders/services/11/": serviceData(),
    "/users/escorts/21/": providerData(),
  })
  const { container } = await mountPage(
    "/support?service_id=11&provider_id=21",
    createElement(SupportPage),
  )
  const text = container.textContent
  assert.match(text, /本次咨询/)
  assert.match(text, /无畏契约排位陪玩/)
  assert.match(text, /SL-小浪/)
  assert.match(text, /复制咨询信息/)
  assert.equal(findLink(container, "个人中心").getAttribute("href"), "/mine")
  assert.equal(
    findLink(container, "进入平台会话").getAttribute("href"),
    "/chat?service_id=11&provider_id=21",
  )
  assert.doesNotMatch(text, /企业微信与平台会话均可咨询/)
  assert.doesNotMatch(text, /图片暂不可用/)
  assert.equal(hasLink(container, "打开微信客服"), false)
  assert.doesNotMatch(text, /1,000|1000/)
})

test("support page asks to reselect invalid provider or delisted service and still allows ordinary consultation", async () => {
  loginBoss()
  installFetch({
    "/support/contact-card/": supportCard(),
    "/orders/services/11/": serviceData(),
    "/users/escorts/21/": () => jsonResponse("陪玩资料暂不可查看", 404),
  })
  const invalidProvider = await mountPage(
    "/support?service_id=11&provider_id=21",
    createElement(SupportPage),
  )
  assert.match(invalidProvider.container.textContent, /所选陪玩已失效，请重新选择/)
  assert.match(invalidProvider.container.textContent, /无畏契约排位陪玩/)
  assert.doesNotMatch(invalidProvider.container.textContent, /小浪/)
  assert.equal(
    findLink(invalidProvider.container, "进入平台会话").getAttribute("href"),
    "/chat?service_id=11&provider_id=21",
  )
  await fixture.cleanup()
  loginBoss()

  const calls = installFetch({
    "/support/contact-card/": supportCard(),
    "/orders/services/11/": () => jsonResponse("服务不存在", 404),
  })
  const delisted = await mountPage(
    "/support?service_id=11&provider_id=21",
    createElement(SupportPage),
  )
  assert.match(delisted.container.textContent, /所选套餐已失效，请重新选择/)
  assert.match(delisted.container.textContent, /平台客服会话/)
  assert.equal(hasLink(delisted.container, "进入平台会话"), true)
  assert.equal(calls.some((url) => url.includes("/users/escorts/")), false)
})

test("support context failure can be retried without pretending the package is empty or verified", async () => {
  loginBoss()
  let failService = true
  installFetch({
    "/support/contact-card/": supportCard(),
    "/orders/services/11/": () => failService ? jsonResponse("服务暂时不可用", 500) : serviceData(),
    "/users/escorts/21/": providerData(),
  })
  const { container } = await mountPage(
    "/support?service_id=11&provider_id=21",
    createElement(SupportPage),
  )
  assert.match(container.textContent, /重试核对/)
  assert.doesNotMatch(container.textContent, /无畏契约排位陪玩|小浪/)
  failService = false
  await click(findButton(container, "重试核对"))
  assert.match(container.textContent, /无畏契约排位陪玩/)
  assert.match(container.textContent, /SL-小浪/)
})

test("chat quote fills editable draft only when empty and never sends or overwrites existing draft", async () => {
  loginBoss()
  const calls = installFetch({
    "/chat/session/": chatSession(),
    "/orders/services/11/": serviceData(),
    "/users/escorts/21/": providerData(),
  })
  const { container } = await mountPage(
    "/chat?service_id=11&provider_id=21",
    createElement(ChatPage),
  )
  await click(findButton(container, "引用套餐"))
  const quoted = textareaValue(container)
  assert.match(quoted, /我想咨询套餐：无畏契约排位陪玩/)
  assert.match(quoted, /指定陪玩：SL-小浪/)
  assert.doesNotMatch(quoted, /1,000|1000/)
  assert.equal(calls.some((url) => /\/chat\/(send|message)/.test(url)), false)
  await fixture.cleanup()
  loginBoss()
  saveChatDraft("boss", "", "已有草稿")
  installFetch({
    "/chat/session/": chatSession(),
    "/orders/services/11/": serviceData(),
    "/users/escorts/21/": providerData(),
  })
  const existing = await mountPage(
    "/chat?service_id=11&provider_id=21",
    createElement(ChatPage),
  )
  assert.equal(textareaValue(existing.container), "已有草稿")
  await click(findButton(existing.container, "引用套餐"))
  assert.equal(textareaValue(existing.container), "已有草稿")
})
