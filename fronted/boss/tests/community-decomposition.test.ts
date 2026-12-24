/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { createServer, type Plugin } from "vite"
import {
  createDomFixture,
  DomElement,
  DomEvent,
  type DomNode,
} from "../../shared/tests/dom-fixture.ts"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"
import { importsNamedSymbolFrom } from "../../shared/tests/ts-module-graph.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/points",
    href: "http://sl.pilot.localhost/boss/#/points",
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
    matchMedia: () => ({
      matches: false,
      addEventListener() {},
      removeEventListener() {},
    }),
  },
})

const dialogStubId = "\0test-boss-community-dialog-stub"
const selectStubId = "\0test-boss-community-select-stub"
const uiWrapperStubPlugin: Plugin = {
  name: "test-boss-community-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (
      source === "@/components/ui/dialog" ||
      source.endsWith("/components/ui/dialog") ||
      source.endsWith("/components/ui/dialog.tsx")
    ) {
      return dialogStubId
    }
    if (source === "@pilot/shared/ui/select") {
      return selectStubId
    }
    return null
  },
  load(id) {
    if (id === dialogStubId) {
      return `
        import { createElement } from "react"
        export function Dialog({ open = false, children }) {
          if (!open) return null
          return createElement("div", { "data-slot": "dialog" }, children)
        }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children }) {
          return createElement("div", { "data-slot": "dialog-content", role: "dialog" }, children)
        }
        export function DialogHeader({ children }) { return createElement("div", { "data-slot": "dialog-header" }, children) }
        export function DialogFooter({ children }) { return createElement("div", { "data-slot": "dialog-footer" }, children) }
        export function DialogTitle({ children }) { return createElement("h2", { "data-slot": "dialog-title" }, children) }
        export function DialogDescription({ children }) { return createElement("div", { "data-slot": "dialog-description" }, children) }
      `
    }
    if (id === selectStubId) {
      return `
        import { createElement } from "react"
        export function Select({ value, children }) {
          return createElement("div", { "data-slot": "select", "data-value": value ?? "" }, children)
        }
        export function SelectGroup({ children }) { return createElement("div", { "data-slot": "select-group" }, children) }
        export function SelectValue({ placeholder }) { return createElement("span", { "data-slot": "select-value" }, placeholder || "") }
        export function SelectTrigger({ children, ...props }) {
          return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children)
        }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectLabel({ children }) { return createElement("div", { "data-slot": "select-label" }, children) }
        export function SelectItem({ value, children }) { return createElement("div", { "data-slot": "select-item", "data-value": value }, children) }
        export function SelectSeparator() { return null }
        export function SelectScrollUpButton() { return null }
        export function SelectScrollDownButton() { return null }
      `
    }
    return null
  },
}

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const businessDir = resolve(rootDir, "src/business")
const communityDir = resolve(businessDir, "community")

const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  plugins: [uiWrapperStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter, Route, Routes, useLocation } = await server.ssrLoadModule("react-router")
const communityMod = await server.ssrLoadModule("/src/business/community.tsx")

const originalFetch = globalThis.fetch

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function findExactButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing exact button "${label}"\n${container.textContent}`)
  return found
}

function findButton(container: DomNode, fragment: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.includes(fragment),
  )
  assert.ok(found, `missing button containing "${fragment}"\n${container.textContent}`)
  return found
}

function findButtonOptional(container: DomNode, fragment: string): DomElement | undefined {
  return allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.includes(fragment),
  )
}

function findByClass(container: DomNode, className: string): DomElement | undefined {
  return allElements(container).find((node) =>
    (node.getAttribute("class") || "").split(/\s+/).includes(className),
  )
}

function findCalendarDay(container: DomNode, month: number, day: number): DomElement {
  const label = `${month} 月 ${day} 日，`
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && (node.getAttribute("aria-label") || "").startsWith(label),
  )
  assert.ok(found, `missing calendar day ${month}/${day}\n${container.textContent}`)
  return found
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(4)
}

function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-tok-community",
    refresh: "boss-ref-community",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function storeResponse() {
  return new Response(
    JSON.stringify({
      code: 0,
      msg: "ok",
      data: {
        id: 1,
        slug: "shenglang",
        name: "声浪电竞",
        currency_name: "浪花",
        status: "ACTIVE",
        is_active: true,
        boss_url: "/",
        provider_url: "/player/",
        admin_url: "/admin/",
      },
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  )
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

test("community.tsx stays a thin facade (<30 LOC) with isolated community/* submodules (<500 LOC) and 0 runtime cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(businessDir, "community.tsx"),
    privateSubdir: communityDir,
    maxFacadeLoc: 30,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: [
      "MembershipPage",
      "CheckinPage",
      "AchievementsPage",
      "RankingsPage",
      "CouponsPage",
      "FavoritesPage",
      "PointsPage",
      "ClaimPage",
      "LotteryPage",
    ],
  })
  assert.ok(result.privateFiles.length > 0)
})

test("community.tsx preserves all 9 callable public exports and App.tsx route wiring", () => {
  const expectedRoutes = [
    ["MembershipPage", "/membership"],
    ["CheckinPage", "/checkin"],
    ["AchievementsPage", "/achievements"],
    ["RankingsPage", "/rankings"],
    ["CouponsPage", "/coupons"],
    ["FavoritesPage", "/favorites"],
    ["PointsPage", "/points"],
    ["ClaimPage", "/reward-claim"],
    ["LotteryPage", "/lottery"],
  ] as const

  const appFile = resolve(rootDir, "src/App.tsx")
  const appSource = readFileSync(appFile, "utf8")

  for (const [name, routePath] of expectedRoutes) {
    assert.equal(typeof communityMod[name], "function", `${name} must be exported as a function`)
    assert.equal(
      importsNamedSymbolFrom(appFile, appSource, "./business/community", name),
      true,
      `App.tsx must import ${name} from ./business/community`,
    )
    assert.match(
      appSource,
      new RegExp(`path="${routePath}"[\\s\\S]{0,120}?<${name}\\s*/>`),
      `App.tsx must wire route ${routePath} to <${name} />`,
    )
  }

  assert.deepEqual(
    Object.keys(communityMod).sort(),
    expectedRoutes.map(([name]) => name).sort(),
  )
})

test("PointsPage preserves redemption and receipt recovery after response loss (one claim, one debit, one stock decrement)", async () => {
  loginBoss(101)

  let pointsBalance = 500
  let rewardStock = 2
  const claimsByRequestId = new Map<string, Record<string, unknown>>()
  const redeemRequests: Array<Record<string, unknown>> = []
  let simulateFirstResponseLoss = true

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/club/points/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { points: pointsBalance, list: [], next: null } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/rewards/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: [
            {
              id: 7,
              name: "限定鼠标垫",
              kind: "PHYSICAL",
              description: "门店定制周边",
              point_cost: 100,
              stock: rewardStock,
            },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/claims/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { items: Array.from(claimsByRequestId.values()), next: null },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/kook-binding/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { enabled: false, bound: false } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "POST" && url.includes("/club/redeem/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      redeemRequests.push(body)
      const reqId = String(body.client_request_id || "")
      let claim = claimsByRequestId.get(reqId)
      if (!claim) {
        pointsBalance -= 100
        rewardStock -= 1
        claim = {
          id: 88,
          name_snapshot: "限定鼠标垫",
          kind_snapshot: "PHYSICAL",
          source: "REDEMPTION",
          status: "PENDING",
          status_label: "待填写资料",
          created_at: "2026-12-11T10:00:00Z",
        }
        claimsByRequestId.set(reqId, claim)
      }
      if (simulateFirstResponseLoss) {
        simulateFirstResponseLoss = false
        return new Response(
          JSON.stringify({ code: 502, msg: "网关超时" }),
          { status: 502, headers: { "content-type": "application/json" } },
        )
      }
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: claim }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  function PointsHarness() {
    const loc = useLocation()
    return createElement(
      "div",
      null,
      createElement("div", { "data-route": "true" }, loc.pathname + loc.search),
      createElement(communityMod.PointsPage),
    )
  }

  async function mountPoints() {
    return fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/points"] },
        createElement(
          StoreGate,
          { role: "boss" },
          createElement(
            Routes,
            null,
            createElement(Route, { path: "/points", element: createElement(PointsHarness) }),
            createElement(Route, { path: "/reward-claim", element: createElement(PointsHarness) }),
          ),
        ),
      ),
      6,
    )
  }

  const firstMount = await mountPoints()
  assert.match(firstMount.container.textContent, /500/)
  assert.match(firstMount.container.textContent, /剩余 2 份/)

  await click(findExactButton(firstMount.container, "兑换"))
  await click(findExactButton(firstMount.container, "确认兑换"))

  const intentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:redemption"
  const savedRaw = fixture.localStorage?.getItem(intentKey)
  assert.ok(savedRaw, "redemption intent must remain persisted after response loss")
  const savedIntent = JSON.parse(savedRaw) as { id: string; attempted?: boolean }
  assert.equal(savedIntent.attempted, true)
  assert.equal(claimsByRequestId.size, 1)
  assert.equal(pointsBalance, 400)
  assert.equal(rewardStock, 1)
  assert.match(firstMount.container.textContent, /上次操作结果待核对/)

  // Reload / remount PointsPage while pending intent persists in localStorage.
  await firstMount.close()
  const secondMount = await mountPoints()
  assert.match(secondMount.container.textContent, /上次操作结果待核对/)
  assert.match(secondMount.container.textContent, /400/)
  assert.match(secondMount.container.textContent, /剩余 1 份/)
  const redeemBtn = findExactButton(secondMount.container, "兑换")
  assert.equal(redeemBtn.hasAttribute("disabled"), true, "new redemption must stay locked while pending intent exists")

  await click(findButton(secondMount.container, "重试原请求"))

  assert.equal(redeemRequests.length, 2)
  assert.equal(redeemRequests[0]!.client_request_id, savedIntent.id)
  assert.equal(redeemRequests[1]!.client_request_id, savedIntent.id)
  assert.equal(claimsByRequestId.size, 1, "idempotent replay must leave exactly one claim")
  assert.equal(pointsBalance, 400, "idempotent replay must debit points exactly once")
  assert.equal(rewardStock, 1, "idempotent replay must decrement stock exactly once")
  assert.equal(fixture.localStorage?.getItem(intentKey), null)
  assert.match(secondMount.container.textContent, /\/reward-claim\?id=88/)
})

test("CheckinPage hydrates reload recovery without changing request or receipt contracts", async () => {
  loginBoss(101)

  const postedCheckins: Array<Record<string, unknown>> = []
  const rewardedRequestIds = new Set<string>()
  let todayChecked = false
  let nextMode: "lose_response" | "succeed" | "date_changed" = "lose_response"

  const baseCalendar = () => ({
    account_business_cycle: 1,
    year: 2026,
    month: 12,
    today: 11,
    days_in_month: 31,
    checked_days: todayChecked ? [9, 11] : [9],
    makeup_available_days: [10],
    checked_count: todayChecked ? 2 : 1,
    continuous_days: todayChecked ? 2 : 1,
    makeup_cards: 1,
    max_makeup_cards: 3,
    daily_spend_required: 1000,
    makeup_card_spend_required: 2000,
    today_spend: 1200,
    today_eligible: true,
    today_checked: todayChecked,
    coin_units_per_coin: 10,
    rewards: [{ seq: 3, name: "3天礼", amount: 50 }],
    full_attendance_reward: null,
    full_attendance: false,
  })

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: baseCalendar() }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      postedCheckins.push(body)
      if (nextMode === "lose_response") {
        nextMode = "succeed"
        return new Response(
          JSON.stringify({ code: 502, msg: "签到结果暂未返回" }),
          { status: 502, headers: { "content-type": "application/json" } },
        )
      }
      if (nextMode === "date_changed") {
        return new Response(
          JSON.stringify({ code: 409, msg: "签到日期已切换", errorCode: "CHECKIN_DATE_CHANGED" }),
          { status: 409, headers: { "content-type": "application/json" } },
        )
      }
      todayChecked = true
      rewardedRequestIds.add(String(body.client_request_id))
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            checkin_date: "2026-12-11",
            account_business_cycle: 1,
            is_makeup: false,
            record_id: 701,
            reward_amount: 50,
            coin_units_per_coin: 10,
            full_attendance_awarded: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  async function mountCheckin() {
    return fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/checkin"] },
        createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
      ),
      6,
    )
  }

  const checkinMount = await mountCheckin()
  await click(findButton(checkinMount.container, "立即签到"))

  const checkinIntentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:1"
  const storedRaw = fixture.localStorage?.getItem(checkinIntentKey)
  assert.ok(storedRaw, "checkin intent must remain stored after response loss")
  const stored = JSON.parse(storedRaw) as { id: string; attempted?: boolean; payload: Record<string, unknown> }
  assert.equal(stored.attempted, true)
  assert.equal(stored.payload.expected_date, "2026-12-11")
  assert.equal(stored.payload.account_business_cycle, 1)
  assert.match(checkinMount.container.textContent, /2026-12-11 的签到结果待核对/)

  await click(findButton(checkinMount.container, "按原请求核对"))
  assert.equal(postedCheckins.length, 2)
  assert.equal(postedCheckins[0]!.client_request_id, stored.id)
  assert.equal(postedCheckins[1]!.client_request_id, stored.id)
  assert.equal(rewardedRequestIds.size, 1, "idempotent retry must produce one reward")
  assert.equal(fixture.localStorage?.getItem(checkinIntentKey), null)
  assert.match(checkinMount.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)

  await fixture.cleanup()
  loginBoss(101)
  todayChecked = true
  nextMode = "succeed"
  postedCheckins.length = 0
  rewardedRequestIds.clear()
  const reloadRaw = JSON.stringify({
    id: "checkin-reload-recovery-1",
    path: "/users/checkin/",
    attempted: true,
    payload: { expected_date: "2026-12-11", account_business_cycle: 1 },
  })
  fixture.localStorage?.setItem(checkinIntentKey, reloadRaw)

  const reloadMount = await mountCheckin()
  assert.match(reloadMount.container.textContent, /今日已签到/, "committed calendar must already be visible")
  assert.match(reloadMount.container.textContent, /2026-12-11 的签到结果待核对/)
  assert.match(reloadMount.container.textContent, /原请求 checkin-reload-recovery-1/)
  assert.ok(findButtonOptional(reloadMount.container, "按原请求核对"))
  assert.equal(postedCheckins.length, 0, "mount hydration must not issue a POST")

  await click(findButton(reloadMount.container, "按原请求核对"))
  assert.deepEqual(postedCheckins, [{
    expected_date: "2026-12-11",
    account_business_cycle: 1,
    client_request_id: "checkin-reload-recovery-1",
  }], "reload retry must preserve the exact request key and payload")
  assert.equal(rewardedRequestIds.size, 1, "reload retry must recover one reward")
  assert.equal(fixture.localStorage?.getItem(checkinIntentKey), null)
  assert.match(reloadMount.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)

  await fixture.cleanup()
  loginBoss(101)
  todayChecked = false
  nextMode = "date_changed"
  postedCheckins.length = 0
  fixture.localStorage?.setItem(checkinIntentKey, JSON.stringify({
    id: "checkin-date-changed-1",
    path: "/users/checkin/",
    attempted: true,
    payload: { expected_date: "2026-11-30", account_business_cycle: 1 },
  }))
  const dateChangedMount = await mountCheckin()
  await click(findButton(dateChangedMount.container, "按原请求核对"))
  assert.equal(postedCheckins.length, 1)
  assert.equal(postedCheckins[0]!.client_request_id, "checkin-date-changed-1")
  assert.equal(fixture.localStorage?.getItem(checkinIntentKey), null)
  assert.match(dateChangedMount.container.textContent, /签到日期已切换/)
})

test("CheckinPage recovers same-cycle ordinary and makeup receipts across date boundaries", async (t) => {
  const intentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:1"
  const postedCheckins: Array<Record<string, unknown>> = []
  const rewardedRequestIds = new Set<string>()
  const checkinFetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: 11,
        days_in_month: 31,
        checked_days: [9, 10],
        makeup_available_days: [],
        checked_count: 2,
        continuous_days: 2,
        makeup_cards: 1,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 1200,
        today_eligible: true,
        today_checked: false,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      postedCheckins.push(body)
      rewardedRequestIds.add(String(body.client_request_id))
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        checkin_date: body.expected_date,
        account_business_cycle: 1,
        is_makeup: body.day !== undefined,
        record_id: 701,
        reward_amount: 50,
        coin_units_per_coin: 10,
        full_attendance_awarded: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  async function recover(id: string, payload: Record<string, unknown>) {
    await fixture.cleanup()
    globalThis.fetch = checkinFetch
    loginBoss(101)
    postedCheckins.length = 0
    rewardedRequestIds.clear()
    fixture.localStorage?.setItem(intentKey, JSON.stringify({
      id,
      path: "/users/checkin/",
      attempted: true,
      payload,
    }))
    const mounted = await fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/checkin"] },
        createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
      ),
      6,
    )
    assert.match(mounted.container.textContent, new RegExp(`${payload.expected_date} 的签到结果待核对`))
    assert.equal(findButton(mounted.container, "立即签到").hasAttribute("disabled"), true, "same-cycle pending receipt must lock new writes")
    await click(findButton(mounted.container, "按原请求核对"))
    assert.deepEqual(postedCheckins, [{ ...payload, client_request_id: id }])
    assert.equal(rewardedRequestIds.size, 1, "replayed receipt must produce one reward")
    assert.equal(fixture.localStorage?.getItem(intentKey), null)
    assert.match(mounted.container.textContent, new RegExp(`${payload.expected_date} ${payload.day ? "补签" : "签到"}已登记，获得 5 浪花。`))
  }

  await t.test("ordinary same-ID replay after midnight", async () => {
    await recover("checkin-after-midnight", { expected_date: "2026-12-10", account_business_cycle: 1 })
  })
  await t.test("makeup same-ID replay after month rollover", async () => {
    await recover("checkin-makeup-next-month", { expected_date: "2026-11-30", account_business_cycle: 1, day: 30 })
  })
})

test("CheckinPage mounted hydration isolates store/account/business-cycle seeds", async () => {
  const currentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:1"
  const postedCheckins: Array<Record<string, unknown>> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: 11,
        days_in_month: 31,
        checked_days: [9],
        makeup_available_days: [10],
        checked_count: 1,
        continuous_days: 1,
        makeup_cards: 1,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 1200,
        today_eligible: true,
        today_checked: false,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      postedCheckins.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>)
      throw new Error("scope isolation mount must not submit a check-in")
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  const seeds = [
    { name: "current store/account/business cycle", key: currentKey, visible: true },
    { name: "other store", key: "pilot:store:xinan:pilot:boss:web:intent:101:checkin:1", visible: false },
    { name: "other account", key: "pilot:store:shenglang:pilot:boss:web:intent:202:checkin:1", visible: false },
    { name: "other business cycle", key: "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:2", visible: false },
  ]

  for (const [index, seed] of seeds.entries()) {
    await fixture.cleanup()
    loginBoss(101)
    const raw = JSON.stringify({
      id: `checkin-scope-seed-${index}`,
      path: "/users/checkin/",
      attempted: true,
      payload: { expected_date: "2026-12-11", account_business_cycle: seed.key.endsWith(":2") ? 2 : 1 },
    })
    fixture.localStorage?.setItem(seed.key, raw)
    const mounted = await fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/checkin"] },
        createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
      ),
      6,
    )
    const retry = findButtonOptional(mounted.container, "按原请求核对")
    assert.equal(!!retry, seed.visible, seed.name)
    if (seed.visible) assert.match(mounted.container.textContent, new RegExp(`原请求 checkin-scope-seed-${index}`))
    else {
      assert.doesNotMatch(mounted.container.textContent, /签到结果待核对/, seed.name)
      assert.equal(findButton(mounted.container, "立即签到").hasAttribute("disabled"), false, `${seed.name} must not block the current scope`)
    }
    assert.equal(fixture.localStorage?.getItem(seed.key), raw, `${seed.name} credential must remain untouched`)
  }
  assert.equal(postedCheckins.length, 0)
})

test("CheckinPage shows missed days as plain unsigned days when no makeup card is available", async () => {
  loginBoss(101)
  const postedCheckins: Array<Record<string, unknown>> = []
  const missedDays = [2, 4, 6, 8, 10, 12, 14, 16, 18, 20]

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: 21,
        days_in_month: 31,
        checked_days: [1, 3, 5, 7, 9, 11, 13, 15, 17, 19],
        makeup_available_days: missedDays,
        checked_count: 10,
        continuous_days: 1,
        makeup_cards: 0,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 0,
        today_eligible: false,
        today_checked: false,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      postedCheckins.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>)
      throw new Error("missed days without makeup cards must not submit")
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/checkin"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
    ),
    6,
  )

  const heading = findByClass(container, "boss-checkin-calendar-heading")
  assert.ok(heading, "calendar heading must render")
  assert.match(heading.textContent, /暂无可用补签卡/)
  assert.doesNotMatch(heading.textContent, /标有「补签」的日期可点击/)
  assert.match(container.textContent, /当日消费满 200 浪花可获得补签卡，最多持有 3 张。/)
  assert.match(container.textContent, /未达标/)
  assert.match(container.textContent, /再消费 .* 浪花可签到/)
  assert.match(container.textContent, /每日签到/)
  assert.doesNotMatch(container.textContent, /每一天，都有回响/)
  assert.doesNotMatch(container.textContent, /每日回响/)

  for (const day of missedDays) {
    const button = findCalendarDay(container, 12, day)
    assert.equal(button.hasAttribute("disabled"), true, `missed day ${day} must be disabled without makeup cards`)
    assert.equal((button.getAttribute("class") || "").split(/\s+/).includes("makeup"), false, `missed day ${day} must not use makeup styling`)
    assert.doesNotMatch(button.textContent, /补签/)
    assert.equal(button.getAttribute("aria-label"), `12 月 ${day} 日，未签到`)
  }

  const checkedDay = findCalendarDay(container, 12, 19)
  assert.equal(checkedDay.getAttribute("aria-label"), "12 月 19 日，已签到")
  assert.match(checkedDay.textContent, /已签/)
  const today = findCalendarDay(container, 12, 21)
  assert.equal(today.getAttribute("aria-label"), "12 月 21 日，今天")
  assert.match(today.textContent, /今天/)
  const future = findCalendarDay(container, 12, 22)
  assert.equal(future.hasAttribute("disabled"), true)
  assert.equal(future.getAttribute("aria-label"), "12 月 22 日，未到日期")

  await click(findCalendarDay(container, 12, 2))
  assert.equal(
    allElements(container).find((node) => node.getAttribute("data-slot") === "dialog"),
    undefined,
    "missing makeup card must not open the makeup dialog",
  )
  assert.equal(postedCheckins.length, 0)
})

test("CheckinPage offers makeup only with positive cards and keeps server available days after use", async () => {
  loginBoss(101)
  const postedCheckins: Array<Record<string, unknown>> = []
  let makeupCards = 1
  let availableDays = [2, 4]
  let checkedDays = [1, 3]

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: 21,
        days_in_month: 31,
        checked_days: checkedDays,
        makeup_available_days: availableDays,
        checked_count: checkedDays.length,
        continuous_days: 1,
        makeup_cards: makeupCards,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 1200,
        today_eligible: true,
        today_checked: false,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      postedCheckins.push(body)
      makeupCards -= 1
      const day = Number(body.day)
      availableDays = availableDays.filter((item) => item !== day)
      checkedDays = [...checkedDays, day]
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        checkin_date: body.expected_date,
        account_business_cycle: 1,
        is_makeup: true,
        record_id: 711,
        reward_amount: 50,
        coin_units_per_coin: 10,
        full_attendance_awarded: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/checkin"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
    ),
    6,
  )

  const heading = findByClass(container, "boss-checkin-calendar-heading")
  assert.ok(heading, "calendar heading must render")
  assert.match(heading.textContent, /标有「补签」的日期可点击/)
  const day2 = findCalendarDay(container, 12, 2)
  assert.equal(day2.hasAttribute("disabled"), false)
  assert.equal((day2.getAttribute("class") || "").split(/\s+/).includes("makeup"), true)
  assert.match(day2.textContent, /补签/)
  assert.equal(day2.getAttribute("aria-label"), "12 月 2 日，可补签")
  const day5 = findCalendarDay(container, 12, 5)
  assert.equal(day5.hasAttribute("disabled"), true, "server-unavailable missed day stays disabled")
  assert.equal(day5.getAttribute("aria-label"), "12 月 5 日，不可补签")

  await click(day2)
  const dialogTitle = allElements(container).find((node) => node.getAttribute("data-slot") === "dialog-title")
  assert.match(dialogTitle?.textContent || "", /补签 12 月 2 日/)
  await click(findButton(container, "确认补签"))

  assert.equal(postedCheckins.length, 1)
  assert.equal(postedCheckins[0]!.expected_date, "2026-12-02")
  assert.equal(postedCheckins[0]!.account_business_cycle, 1)
  assert.equal(postedCheckins[0]!.day, 2)
  assert.equal(typeof postedCheckins[0]!.client_request_id, "string")
  assert.match(container.textContent, /2026-12-02 补签已登记，获得 5 浪花。/)

  const headingAfter = findByClass(container, "boss-checkin-calendar-heading")
  assert.ok(headingAfter, "calendar heading must remain rendered after reload")
  assert.match(headingAfter.textContent, /暂无可用补签卡/)
  const day4 = findCalendarDay(container, 12, 4)
  assert.equal(day4.hasAttribute("disabled"), true)
  assert.equal((day4.getAttribute("class") || "").split(/\s+/).includes("makeup"), false)
  assert.doesNotMatch(day4.textContent, /补签/)
  assert.equal(day4.getAttribute("aria-label"), "12 月 4 日，未签到")
  assert.equal(findCalendarDay(container, 12, 2).getAttribute("aria-label"), "12 月 2 日，已签到")
})

test("CheckinPage accepts an original receipt when the calendar crosses midnight in flight", async () => {
  loginBoss(101)
  const postedCheckins: Array<Record<string, unknown>> = []
  let businessDay = 11
  let calendarReads = 0
  let releaseOriginal!: () => void
  const originalResponse = new Promise<Response>((resolve) => {
    releaseOriginal = () => resolve(new Response(JSON.stringify({
      code: 0,
      msg: "ok",
      data: {
        checkin_date: "2026-12-11",
        account_business_cycle: 1,
        is_makeup: false,
        record_id: 701,
        reward_amount: 50,
        coin_units_per_coin: 10,
        full_attendance_awarded: false,
      },
    }), { status: 200, headers: { "content-type": "application/json" } }))
  })

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      calendarReads += 1
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: businessDay,
        days_in_month: 31,
        checked_days: [],
        makeup_available_days: [],
        checked_count: 0,
        continuous_days: 0,
        makeup_cards: 0,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 1200,
        today_eligible: true,
        today_checked: false,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      postedCheckins.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>)
      return originalResponse
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  const mounted = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/checkin"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
    ),
    6,
  )
  await click(findButton(mounted.container, "立即签到"))
  assert.equal(postedCheckins.length, 1)
  const intentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:1"
  const storedRaw = fixture.localStorage?.getItem(intentKey)
  assert.ok(storedRaw)
  const originalId = (JSON.parse(storedRaw) as { id: string }).id

  businessDay = 12
  await act(async () => {
    window.dispatchEvent(new DomEvent("boss:changed"))
    await fixture.settle()
  })
  await fixture.flush(4)
  assert.ok(calendarReads >= 2, "calendar must advance while the original POST is in flight")
  assert.match(mounted.container.textContent, /正在提交签到/)

  await act(async () => {
    releaseOriginal()
    await originalResponse
    await new Promise(resolve => setTimeout(resolve, 20))
    await fixture.settle()
  })
  await fixture.flush(4)

  assert.deepEqual(postedCheckins, [{
    expected_date: "2026-12-11",
    account_business_cycle: 1,
    client_request_id: originalId,
  }])
  assert.equal(fixture.localStorage?.getItem(intentKey), null, "valid original receipt must clear its pending credential after midnight")
  assert.match(mounted.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)
  assert.doesNotMatch(mounted.container.textContent, /2026-12-11 的签到结果待核对/)
})

test("CheckinPage ignores delayed old-account success without clearing new credentials or feedback", async () => {
  loginBoss(101)
  const postedCheckins: Array<Record<string, unknown>> = []
  let account = 101
  let newAccountChecked = false
  let releaseOld!: () => void
  const oldResponse = new Promise<Response>((resolve) => {
    releaseOld = () => resolve(new Response(JSON.stringify({
      code: 0,
      msg: "ok",
      data: {
        checkin_date: "2026-12-11",
        account_business_cycle: 1,
        is_makeup: false,
        record_id: 701,
        reward_amount: 90,
        coin_units_per_coin: 10,
        full_attendance_awarded: false,
      },
    }), { status: 200, headers: { "content-type": "application/json" } }))
  })

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        account_business_cycle: 1,
        year: 2026,
        month: 12,
        today: 11,
        days_in_month: 31,
        checked_days: account === 202 && newAccountChecked ? [11] : [],
        makeup_available_days: [],
        checked_count: account === 202 && newAccountChecked ? 1 : 0,
        continuous_days: account === 202 && newAccountChecked ? 1 : 0,
        makeup_cards: 0,
        max_makeup_cards: 3,
        daily_spend_required: 1000,
        makeup_card_spend_required: 2000,
        today_spend: 1200,
        today_eligible: true,
        today_checked: account === 202 && newAccountChecked,
        coin_units_per_coin: 10,
        rewards: [],
        full_attendance_reward: null,
        full_attendance: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      postedCheckins.push(body)
      if (body.client_request_id === postedCheckins[0]?.client_request_id && account === 101) return oldResponse
      newAccountChecked = true
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: {
        checkin_date: "2026-12-11",
        account_business_cycle: 1,
        is_makeup: false,
        record_id: 702,
        reward_amount: 50,
        coin_units_per_coin: 10,
        full_attendance_awarded: false,
      } }), { status: 200, headers: { "content-type": "application/json" } })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  async function mountCheckin() {
    return fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/checkin"] },
        createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
      ),
      6,
    )
  }

  const oldMount = await mountCheckin()
  await click(findButton(oldMount.container, "立即签到"))
  assert.equal(postedCheckins.length, 1)
  const oldKey = "pilot:store:shenglang:pilot:boss:web:intent:101:checkin:1"
  const oldRaw = fixture.localStorage?.getItem(oldKey)
  assert.ok(oldRaw)
  await oldMount.close()

  account = 202
  loginBoss(202)
  const newMount = await mountCheckin()
  await click(findButton(newMount.container, "立即签到"))
  assert.match(newMount.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)
  assert.equal(postedCheckins.length, 2)

  const newKey = "pilot:store:shenglang:pilot:boss:web:intent:202:checkin:1"
  const newPendingRaw = JSON.stringify({
    id: "new-account-pending",
    path: "/users/checkin/",
    attempted: true,
    payload: { expected_date: "2026-12-11", account_business_cycle: 1 },
  })
  fixture.localStorage?.setItem(newKey, newPendingRaw)
  await act(async () => {
    releaseOld()
    await oldResponse
    await new Promise(resolve => setTimeout(resolve, 20))
    await fixture.settle()
  })
  await fixture.flush(4)

  assert.equal(fixture.localStorage?.getItem(newKey), newPendingRaw, "old success must not clear the new account credential")
  assert.equal(fixture.localStorage?.getItem(oldKey), oldRaw, "old account credential remains available for original receipt recovery")
  assert.match(newMount.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)
  assert.doesNotMatch(newMount.container.textContent, /获得 9 浪花。/)
})

test("Remaining community pages render cleanly through community.tsx exports", async () => {
  loginBoss(101)

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return storeResponse()
    if (url.includes("/club/me/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            vip: { id: 1, name: "VIP1", level: 1, discount_rate: 95 },
            tiers: [{ id: 1, name: "VIP1", discount_rate: 95, benefits: {} }],
            tags: [],
            selected_tags: [],
            consumption_amount: 10000,
            pending_consumption_amount: 0,
            birthday: null,
            birthday_public: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/users/achievements/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: [{ id: 1, code: "FIRST_ORDER", title: "初来乍到", description: "完成首单", current: 1, target: 1, unlocked: true, metric: "count" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/orders/rankings/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { consume_rank: [], order_rank: [] },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/coupons/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: [] }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/orders/favorites/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: [] }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/club/claims/55/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            id: 55,
            name_snapshot: "测试权益",
            kind_snapshot: "VIRTUAL",
            status: "PENDING",
            status_label: "待填写",
            details: {},
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const cases = [
    ["/membership", communityMod.MembershipPage, /我的会员/],
    ["/achievements", communityMod.AchievementsPage, /我的成就/],
    ["/rankings", communityMod.RankingsPage, /一起见证高光时刻/],
    ["/coupons", communityMod.CouponsPage, /优惠券/],
    ["/favorites", communityMod.FavoritesPage, /我的收藏/],
    ["/reward-claim?id=55", communityMod.ClaimPage, /测试权益/],
  ] as const

  for (const [entry, Component, expected] of cases) {
    await fixture.cleanup()
    loginBoss(101)
    const { container } = await fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: [entry] },
        createElement(StoreGate, { role: "boss" }, createElement(Component)),
      ),
      6,
    )
    assert.match(container.textContent, expected)
  }
})

test("AchievementsPage uses the factual business description without a marketing tagline", async () => {
  loginBoss(101)
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return storeResponse()
    if (url.includes("/users/achievements/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: [{ id: 1, code: "FIRST_ORDER", title: "初来乍到", description: "完成首单", current: 1, target: 1, unlocked: true, metric: "count" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/achievements"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.AchievementsPage)),
    ),
    6,
  )

  assert.match(container.textContent, /我的成就/)
  assert.doesNotMatch(container.textContent, /每一次并肩，都值得被记住/)
  assert.match(container.textContent, /查看成就目标、当前进度和已经取得的俱乐部印记。/)
})

test("MembershipPage shows an unranked customer without invented materials or discount", async () => {
  loginBoss(101)
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return storeResponse()
    if (url.includes("/club/me/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            vip: null,
            boss_type: { id: 1, name: "散客", discount_rate: 100 },
            next_vip: null,
            tiers: [],
            tags: [{ key: "tag:1", title: "初来乍到", expires_at: null }],
            selected_tags: [],
            consumption_amount: 0,
            pending_consumption_amount: 0,
            birthday: null,
            birthday_public: true,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/membership"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.MembershipPage)),
    ),
    6,
  )
  const text = container.textContent
  assert.match(text, /散客/)
  assert.match(text, /暂无会员等级/)
  assert.match(text, /暂无会员折扣/)
  assert.match(text, /累计确认实销¥0\.00/)
  assert.match(text, /待确认实销¥0\.00/)
  assert.doesNotMatch(text, /亚克力/)
  assert.doesNotMatch(text, /10\s*折/)
  assert.doesNotMatch(text, /等级待配置|会员等级暂未配置|暂无可升级等级/)

  const summary = findByClass(container, "boss-member-summary")
  assert.ok(summary, "membership summary card must render")
  const summaryClass = summary.getAttribute("class") || ""
  assert.match(summaryClass, /boss-member-plain/)
  assert.doesNotMatch(summaryClass, /vip-level-/)
  assert.equal(findByClass(container, "boss-member-growth"), undefined)
  assert.equal(findByClass(container, "boss-member-tier"), undefined)

  const links = allElements(container)
    .filter((node) => node.tagName === "A")
    .map((node) => ({
      href: node.getAttribute("href") || "",
      text: node.textContent.trim(),
    }))
  for (const [label, href] of [
    ["预存福利", "/club-content?kind=RIGHTS&from=membership"],
    ["我的优惠券", "/coupons?tab=mine"],
    ["会员权益记录", "/points?tab=claims"],
    ["查看成就", "/achievements"],
  ] as const) {
    assert.ok(
      links.some((link) => link.text === label && link.href === href),
      `expected preserved link ${label} -> ${href}`,
    )
  }
  assert.match(text, /展示标签/)
  assert.match(text, /初来乍到/)
  assert.match(text, /生日设置/)
})

test("MembershipPage keeps configured VIP identity and shows actual benefits", async () => {
  loginBoss(101)
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return storeResponse()
    if (url.includes("/club/me/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            vip: {
              id: 3,
              name: "黄金会员",
              level: 3,
              discount_rate: 94,
              consumption_threshold: 10000,
              benefits: {},
            },
            boss_type: { id: 3, name: "黄金会员", discount_rate: 94 },
            next_vip: {
              id: 4,
              name: "铂金会员",
              level: 4,
              discount_rate: 92,
              consumption_threshold: 20000,
              benefits: {},
            },
            tiers: [
              {
                id: 3,
                name: "黄金会员",
                level: 3,
                discount_rate: 94,
                consumption_threshold: 10000,
                benefits: {
                  优先派单: "享有",
                  陪玩赠送: ["技术小时陪 ×2", "王者小时陪 ×2"],
                  _issuance_template_level: 3,
                  issuance: {
                    companion_quantity: 2,
                    companion_variant: "王者",
                    safety_box: true,
                    birthday: true,
                    birthday_discount: 90,
                    birthday_reward_quantity: 1,
                    highlighted: true,
                  },
                },
              },
              {
                id: 4,
                name: "铂金会员",
                level: 4,
                discount_rate: 92,
                consumption_threshold: 20000,
                benefits: {},
              },
            ],
            tags: [],
            selected_tags: [],
            consumption_amount: 15000,
            pending_consumption_amount: 5000,
            birthday: null,
            birthday_public: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { container } = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/membership"] },
      createElement(StoreGate, { role: "boss" }, createElement(communityMod.MembershipPage)),
    ),
    6,
  )
  const text = container.textContent
  assert.match(text, /黄金会员/)
  assert.match(text, /下单 9\.4 折/)
  assert.match(text, /成长中/)
  assert.match(text, /下一等级/)
  assert.match(text, /铂金会员/)
  assert.match(text, /升级还差¥50\.00/)
  assert.match(text, /累计确认实销¥150\.00/)
  assert.match(text, /待确认实销¥50\.00/)
  assert.match(text, /当前等级已生效/)
  assert.match(text, /当前等级折扣/)
  assert.match(text, /优先派单/)
  assert.match(text, /享有/)
  assert.match(text, /技术小时陪 ×2、王者小时陪 ×2/)
  assert.match(text, /陪玩赠券 2 张（王者）/)
  assert.match(text, /赛季安全箱/)
  assert.match(text, /生日折扣 9 折/)
  assert.match(text, /生日礼物 1 份/)
  assert.match(text, /高亮标签/)
  assert.doesNotMatch(text, /亚克力/)
  assert.doesNotMatch(text, /\[object Object\]/)
  assert.doesNotMatch(text, /_issuance_template_level/)

  const summary = findByClass(container, "boss-member-summary")
  assert.ok(summary, "membership summary card must render")
  const summaryClass = summary.getAttribute("class") || ""
  assert.match(summaryClass, /vip-level-3/)
  assert.doesNotMatch(summaryClass, /boss-member-plain/)
})
