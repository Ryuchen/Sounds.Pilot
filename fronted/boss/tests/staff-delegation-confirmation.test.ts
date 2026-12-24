/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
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
    hash: "#/chat?delegation=7",
    href: "http://sl.pilot.localhost/boss/#/chat?delegation=7",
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
    scrollTo() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  },
})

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

const { StoreGate, clearSession, persistSession, getStoreSlug } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { storeIntent, readIntent } = await server.ssrLoadModule("/src/business/ui.tsx")
const { StaffDelegation } = await server.ssrLoadModule("/src/business/staff-delegation.tsx")

const originalFetch = globalThis.fetch

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button: ${label}\n${container.textContent}`)
  return found
}

function candidateHeading(container: DomNode): string {
  return allElements(container).find(
    (node) => node.tagName === "STRONG" && node.className.split(/\s+/).includes("break-words"),
  )?.textContent ?? ""
}

function audioRows(container: DomNode): DomElement[] {
  return allElements(container).filter(
    (node) => node.className.split(/\s+/).includes("boss-delegation-audio-row"),
  )
}

function audioRowText(row: DomNode): string {
  return allElements(row).find((node) => node.tagName === "SPAN")?.textContent ?? ""
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}

function loginBoss(id = 101, token = "boss-tok-1") {
  persistSession("boss", {
    token,
    refresh: "boss-ref-1",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function envelope(data: unknown) {
  return new Response(JSON.stringify({ code: 0, msg: "ok", data }), {
    status: 200,
    headers: { "content-type": "application/json" },
  })
}

function failure(status: number, msg: string) {
  return new Response(JSON.stringify({ code: status, msg }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

function storeEnvelope() {
  return {
    id: 1,
    slug: "shenglang",
    name: "声浪电竞",
    currency_name: "浪花",
    status: "ACTIVE",
    is_active: true,
    boss_url: "/",
    provider_url: "/player/",
    admin_url: "/admin/",
  }
}

function delegationDetail(overrides: Record<string, unknown> = {}) {
  return {
    id: 7,
    status: "OPEN",
    service_id: 1,
    service: { name: "王者荣耀陪玩" },
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    order_id: null,
    session_id: 55,
    boss_id: 101,
    candidates: [{
      id: 31,
      ready: true,
      withdrawn: false,
      members: [{ account_id: 31, nickname: "陪玩甲", recording: null }],
    }],
    confirmation: null,
    ...overrides,
  }
}

function quoteResponse(overrides: Record<string, unknown> = {}) {
  return {
    amount: 100,
    original_amount: 100,
    boss_discount: 0,
    promo_discount: 0,
    coupon_discount: 0,
    gift_balance_amount: 0,
    compensation_balance_amount: 0,
    payment_method: "WALLET",
    quote_token: "quote-valid-1",
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    ...overrides,
  }
}

async function mountDelegation(id: number, sessionId = 55) {
  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/chat?delegation=" + id] },
      createElement(
        StoreGate,
        { role: "boss" },
        createElement(StaffDelegation, { view: String(id), sessionId }),
      ),
    ),
    8,
  )
  return container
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

test("到期委托立即失效并给出刷新或重新发起入口", async () => {
  loginBoss()
  const past = new Date(Date.now() - 1000).toISOString()
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/7/")) return envelope(delegationDetail({ expires_at: past }))
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(7)
  assert.match(container.textContent, /委托已超时/)
  assert.match(container.textContent, /已超时/)
  assert.match(container.textContent, /重新发起委托/)
  assert.ok(findButton(container, "刷新委托"))
  const actions = allElements(container)
    .filter((node) => node.tagName === "BUTTON" || node.tagName === "A")
    .map((node) => node.textContent.trim())
  assert.equal(actions.some((label) => label.includes("撤回委托")), false)
  assert.equal(actions.some((label) => label.includes("报价")), false)
  assert.equal(actions.some((label) => label.includes("确认此报价")), false)
})

test("载入失败仍保留原确认请求，按原参数核对并可回到已执行订单", async () => {
  loginBoss()
  const scope = "staff-delegation-confirm-7"
  const originalId = "delegation-confirm-original-1"
  storeIntent(scope, {
    id: originalId,
    path: "/orders/staff-auditions/7/confirm/",
    payload: { quote_token: "quote-old-1" },
    display: { candidateId: 31, summary: "陪玩甲 · 10 浪花" },
    attempted: true,
  })
  const confirmCalls: Array<{ url: string; body: Record<string, unknown> }> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/7/confirm/")) {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>
      confirmCalls.push({ url, body })
      return envelope({
        ...delegationDetail(),
        status: "EXECUTED",
        order_id: 900,
        confirmation: { id: 5, candidate_id: 31, quote: null },
      })
    }
    if (url.endsWith("/orders/staff-auditions/7/")) return failure(500, "读取失败")
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(7)
  assert.match(container.textContent, /原请求结果待核对/)
  assert.match(container.textContent, new RegExp(originalId))
  const retry = findButton(container, "重试原确认")
  assert.equal(retry.hasAttribute("disabled"), false)
  await click(retry)
  assert.equal(confirmCalls.length, 1)
  assert.equal(confirmCalls[0]?.body.quote_token, "quote-old-1")
  assert.equal(confirmCalls[0]?.body.client_request_id, originalId)
  assert.equal(readIntent(scope), null)
  assert.match(container.textContent, /原确认已派单/)
  const orderLink = allElements(container).find(
    (node) => node.tagName === "A" && node.textContent.includes("查看订单"),
  )
  assert.ok(orderLink)
  assert.match(orderLink.getAttribute("href") ?? "", /\/order-detail\?id=900/)
})

test("异步返回的旧报价不能覆盖已撤回候选或提供确认", async () => {
  loginBoss()
  let detailCalls = 0
  let resolveQuote: ((response: Response) => void) | null = null
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/8/quote/")) {
      return new Promise<Response>((resolvePromise) => {
        resolveQuote = resolvePromise
      })
    }
    if (url.endsWith("/orders/staff-auditions/8/")) {
      detailCalls += 1
      return envelope(delegationDetail({
        id: 8,
        candidates: [{
          id: 31,
          ready: true,
          withdrawn: detailCalls > 1,
          members: [{ account_id: 31, nickname: "陪玩甲", recording: null }],
        }],
      }))
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(8)
  await click(findButton(container, "获取报价"))
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
    await fixture.settle()
  })
  await fixture.flush(6)
  assert.ok(detailCalls >= 2)
  assert.match(container.textContent, /已撤回/)
  assert.ok(resolveQuote)
  const lateQuote = envelope(quoteResponse())
  await act(async () => {
    resolveQuote?.(lateQuote)
    await fixture.settle()
  })
  await fixture.flush(8)
  assert.doesNotMatch(container.textContent, /钱包应付/)
  assert.doesNotMatch(container.textContent, /确认此报价/)
  assert.match(container.textContent, /已撤回/)
})

test("委托信息载入失败时禁用新的报价、撤回和确认提交", async () => {
  loginBoss()
  let failDetail = false
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/9/quote/")) return envelope(quoteResponse())
    if (url.endsWith("/orders/staff-auditions/9/")) {
      if (failDetail) return failure(500, "读取失败")
      return envelope(delegationDetail({ id: 9 }))
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(9)
  await click(findButton(container, "获取报价"))
  assert.equal(findButton(container, "确认此报价").hasAttribute("disabled"), false)
  failDetail = true
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
    await fixture.settle()
  })
  await fixture.flush(6)
  assert.match(container.textContent, /读取失败/)
  assert.equal(findButton(container, "确认此报价").hasAttribute("disabled"), true)
  assert.equal(findButton(container, "撤回委托").hasAttribute("disabled"), true)
  assert.equal(findButton(container, "重新获取报价").hasAttribute("disabled"), true)
})

test("登录身份变化后隐藏旧身份请求并保留原待核对记录", async () => {
  loginBoss(101)
  const scope = "staff-delegation-confirm-7"
  const originalId = "delegation-confirm-identity-1"
  storeIntent(scope, {
    id: originalId,
    path: "/orders/staff-auditions/7/confirm/",
    payload: { quote_token: "quote-old-2" },
    display: { candidateId: 31, summary: "陪玩甲 · 10 浪花" },
    attempted: true,
  })
  const pendingKey = `pilot:store:${getStoreSlug()}:pilot:boss:web:intent:101:${scope}`
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/7/")) return envelope(delegationDetail())
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(7)
  assert.match(container.textContent, /原请求结果待核对/)
  await act(async () => {
    persistSession("boss", {
      token: "boss-tok-2",
      refresh: "boss-ref-2",
      user: { id: 102, role: "customer", nickname: "其他老板" },
    })
    await fixture.settle()
  })
  await fixture.flush(8)
  assert.doesNotMatch(container.textContent, /原请求结果待核对/)
  const actions = allElements(container)
    .filter((node) => node.tagName === "BUTTON")
    .map((node) => node.textContent.trim())
  assert.equal(actions.some((label) => ["撤回委托", "确认此报价", "重试原确认"].includes(label)), false)
  assert.match(fixture.localStorage?.getItem(pendingKey) ?? "", new RegExp(originalId))
})

test("空昵称成员用账号编号兜底并统一候选、录音行、试听和确认名称", async () => {
  loginBoss()
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/11/")) {
      return envelope(delegationDetail({
        id: 11,
        status: "CONFIRMED",
        confirmation: { id: 5, candidate_id: 31, quote: quoteResponse() },
        candidates: [{
          id: 31,
          ready: true,
          withdrawn: false,
          members: [{ account_id: 4, nickname: "   ", recording: { audio_url: "/media/private/a?ticket=a", title: "测试音" } }],
        }],
      }))
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(11)
  assert.equal(container.textContent.includes("SL-陪玩"), false)
  assert.equal(candidateHeading(container), "陪玩 #4")
  const rows = audioRows(container)
  assert.equal(rows.length, 1)
  const [firstRow] = rows
  assert.ok(firstRow)
  assert.equal(audioRowText(firstRow), "陪玩 #4 · 测试音")
  const listen = allElements(container).find(
    (node) => node.tagName === "BUTTON" && (node.getAttribute("aria-label") ?? "").startsWith("试听"),
  )
  assert.equal(listen?.getAttribute("aria-label"), "试听陪玩 #4的报名录音")
  const quote = findButton(container, "获取报价")
  assert.equal(quote.getAttribute("aria-label"), "获取陪玩 #4的报价")
  assert.match(container.textContent, /上次确认 陪玩 #4 · /)
})

test("多人成员录音标题为空不留分隔符且各自保留试听操作", async () => {
  loginBoss()
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return envelope(storeEnvelope())
    if (url.endsWith("/orders/staff-auditions/12/")) {
      return envelope(delegationDetail({
        id: 12,
        candidates: [{
          id: 32,
          ready: true,
          withdrawn: false,
          members: [
            { account_id: 4, nickname: "\t", recording: { audio_url: "/media/private/a?ticket=a", title: "测试音" } },
            { account_id: 5, nickname: " sl-小红 ", recording: { audio_url: "/media/private/b?ticket=b", title: "  " } },
          ],
        }],
      }))
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  const container = await mountDelegation(12)
  assert.equal(candidateHeading(container), "陪玩 #4、sl-小红")
  const rows = audioRows(container)
  assert.deepEqual(rows.map(audioRowText), ["陪玩 #4 · 测试音", "sl-小红"])
  const listenLabels = allElements(container)
    .filter((node) => node.tagName === "BUTTON" && (node.getAttribute("aria-label") ?? "").startsWith("试听"))
    .map((node) => node.getAttribute("aria-label"))
  assert.deepEqual(listenLabels, ["试听陪玩 #4的报名录音", "试听sl-小红的报名录音"])
  assert.equal(findButton(container, "获取报价").getAttribute("aria-label"), "获取陪玩 #4、sl-小红的报价")
  assert.equal(/sl-sl-/i.test(container.textContent), false)
})
