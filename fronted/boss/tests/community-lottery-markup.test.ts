/// <reference types="node" />
import assert from "node:assert/strict"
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

const lotteryMotionKey = "pilot:boss:web:lottery-simple-motion"

interface MediaState {
  matches: boolean
  listeners: Set<() => void>
}

const mediaState: MediaState = {
  matches: false,
  listeners: new Set(),
}

function setSystemReducedMotion(matches: boolean, notify = false) {
  mediaState.matches = matches
  if (notify) {
    for (const listener of Array.from(mediaState.listeners)) listener()
  }
}

interface ScheduledTimer {
  id: number
  callback: () => void
  delay: number
}

const pendingTimers = new Map<number, ScheduledTimer>()
let nextTimerId = 1

function clearScheduledTimers() {
  pendingTimers.clear()
}

async function runNextAnimationTimer() {
  const next = Array.from(pendingTimers.values())[0]
  assert.ok(next, "expected a scheduled lottery animation timer")
  pendingTimers.delete(next.id)
  await act(async () => {
    next.callback()
    await fixture.settle()
  })
  await fixture.flush(4)
}

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/lottery",
    href: "http://sl.pilot.localhost/boss/#/lottery",
  },
  globals: {
    history: { state: null, replaceState() {} },
    navigator: { onLine: true },
    CustomEvent: DomEvent,
  },
  windowProps: {
    setTimeout(callback: () => void, delay = 0) {
      if (delay < 50) {
        return globalThis.setTimeout(callback, delay) as unknown as number
      }
      const id = nextTimerId++
      pendingTimers.set(id, { id, callback, delay })
      return id
    },
    clearTimeout(id: number) {
      if (pendingTimers.has(id)) {
        pendingTimers.delete(id)
        return
      }
      globalThis.clearTimeout(id)
    },
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    matchMedia: (query: string) => ({
      media: query,
      get matches() {
        return query.includes("prefers-reduced-motion") ? mediaState.matches : false
      },
      addEventListener(type: string, listener: () => void) {
        if (type === "change") mediaState.listeners.add(listener)
      },
      removeEventListener(type: string, listener: () => void) {
        if (type === "change") mediaState.listeners.delete(listener)
      },
    }),
  },
})

const dialogStubId = "\0test-boss-lottery-dialog-stub"
const uiWrapperStubPlugin: Plugin = {
  name: "test-boss-lottery-dialog-stub",
  enforce: "pre",
  resolveId(source) {
    if (
      source === "@/components/ui/dialog" ||
      source.endsWith("/components/ui/dialog") ||
      source.endsWith("/components/ui/dialog.tsx")
    ) {
      return dialogStubId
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
    return null
  },
}

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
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
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const communityModule = await server.ssrLoadModule("/src/business/community.tsx")
const { LotteryPage } = communityModule

const originalFetch = globalThis.fetch

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function classTokens(node: DomElement): string[] {
  return node.className
    .split(/\s+/)
    .map((token) => token.trim())
    .filter(Boolean)
}

function findByClassPrefix(container: DomNode, prefix: string): DomElement[] {
  return allElements(container).filter((node) =>
    classTokens(node).some((token) => token === prefix || token.startsWith(prefix)),
  )
}

function findButtonContaining(container: DomNode, fragment: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.includes(fragment),
  )
  assert.ok(found, `missing button containing "${fragment}"\n${container.textContent}`)
  return found
}

function findReduceMotionCheckbox(container: DomNode): DomElement {
  const found = allElements(container).find(
    (node) =>
      node.tagName === "INPUT" &&
      ((node as unknown as { name?: string }).name === "reduce_motion" ||
        node.getAttribute("name") === "reduce_motion"),
  )
  assert.ok(found, "missing reduce_motion checkbox")
  return found
}

function inputAutocomplete(node: DomElement): string | null {
  return (
    node.getAttribute("autoComplete") ??
    node.getAttribute("autocomplete") ??
    (node as unknown as { autocomplete?: string }).autocomplete ??
    null
  )
}

function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find((name) => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted element <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `mounted element <${node.tagName}> React props missing for ${key}`)
  return props
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(4)
}

async function toggleCheckbox(node: DomElement, checked: boolean) {
  const props = reactProps(node)
  assert.equal(typeof props.onChange, "function", "missing onChange handler on checkbox")
  await act(async () => {
    ;(props.onChange as (event: { target: { checked: boolean } }) => void)({
      target: { checked },
    })
    await fixture.settle()
  })
  await fixture.flush(4)
}

function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-tok-lottery",
    refresh: "boss-ref-lottery",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function installLotteryApiMock(options: {
  onDrawPost?: (body: Record<string, unknown>) => void
  drawCount?: number
} = {}) {
  const campaign = {
    id: 12,
    version: 3,
    name: "幸运转盘测试活动",
    enabled: true,
    point_cost: 100,
    ten_draw_cost: 900,
    daily_remaining: 20,
    description: "测试奖池规则",
    ten_guarantee: { enabled: true, available: true, min_non_points: 1 },
    pity: { enabled: true, count: 2, limit: 10, remaining: 8, target_name: "金色称号" },
    prizes: [
      { id: 1, name: "金色称号", rarity: "SSR", probability: 500, description: "稀有称号" },
      { id: 2, name: "银色体验券", rarity: "SR", probability: 2500, description: "优惠券" },
      { id: 3, name: "积分返还", rarity: "R", probability: 7000, description: "积分奖" },
    ],
  }

  let currentPoints = 2000

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) {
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
    if (method === "GET" && url.includes("/club/lottery/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: campaign }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/points/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { points: currentPoints } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "POST" && url.includes("/club/lottery/")) {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {}
      options.onDrawPost?.(body)
      const count = Number(body.count ?? options.drawCount ?? 1)
      currentPoints -= count === 10 ? 900 : 100
      const draws = Array.from({ length: count }, (_, idx) => ({
        id: 500 + idx,
        prize_id: idx === 0 ? 1 : 3,
        rarity: idx === 0 ? "SSR" : "R",
        is_pity: false,
        is_ten_guarantee: count === 10 && idx === 0,
        claim: {
          id: 900 + idx,
          name_snapshot: idx === 0 ? "金色称号" : `积分奖 #${idx + 1}`,
          status: idx === 0 ? "PENDING" : "COMPLETED",
          status_label: idx === 0 ? "待领取" : "已发放",
          kind_snapshot: "VIRTUAL",
        },
      }))
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            count,
            total_point_cost: count === 10 ? 900 : 100,
            points_balance: currentPoints,
            draws,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }
}

async function mountLottery() {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/lottery"] },
      createElement(StoreGate, { role: "boss" }, createElement(LotteryPage)),
    ),
    6,
  )
}

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  clearScheduledTimers()
  setSystemReducedMotion(false, false)
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

test("community.tsx preserves all 9 public community route exports consumed by boss App.tsx", () => {
  const expectedExports = [
    "MembershipPage",
    "CheckinPage",
    "AchievementsPage",
    "RankingsPage",
    "CouponsPage",
    "FavoritesPage",
    "PointsPage",
    "ClaimPage",
    "LotteryPage",
  ] as const

  for (const name of expectedExports) {
    assert.equal(
      typeof communityModule[name],
      "function",
      `expected community.tsx to export function ${name}`,
    )
  }
})

test("LotteryPage emits distinct boss-lottery-stage, is-spinning, and result-card state class tokens in standard motion mode", async () => {
  loginBoss()
  installLotteryApiMock()

  const { container } = await mountLottery()

  const stages = findByClassPrefix(container, "boss-lottery-stage")
  assert.equal(stages.length, 1, "expected exactly one lottery stage element")
  const stage = stages[0]!
  assert.deepEqual(classTokens(stage), ["boss-lottery-stage"])

  const wheel = allElements(stage).find((node) => classTokens(node).includes("boss-lottery-wheel"))
  assert.ok(wheel, "expected .boss-lottery-wheel inside stage")
  assert.equal(wheel.getAttribute("aria-hidden"), "true")

  const checkbox = findReduceMotionCheckbox(container)
  assert.equal(inputAutocomplete(checkbox), "off")
  assert.equal(Boolean((checkbox as unknown as { checked?: boolean }).checked), false)
  assert.equal(checkbox.hasAttribute("disabled"), false)

  // Start a 10-draw and confirm via dialog to enter summon phase.
  await click(findButtonContaining(container, "十连抽"))
  await click(findButtonContaining(container, "确认抽奖"))

  assert.deepEqual(
    classTokens(stage),
    ["boss-lottery-stage", "is-spinning"],
    `expected separate tokens during summon, got "${stage.className}"`,
  )
  const statusDuringSummon = allElements(stage).find((node) => node.getAttribute("role") === "status")
  assert.ok(statusDuringSummon, "expected live status during summon")
  assert.equal(statusDuringSummon.getAttribute("aria-live"), "polite")
  assert.match(statusDuringSummon.textContent, /正在揭晓奖品/)

  // Advance summon timer -> reveal phase with 1 of 10 cards revealed.
  await runNextAnimationTimer()

  const resultsWrapper = allElements(container).find((node) =>
    classTokens(node).includes("boss-lottery-results"),
  )
  assert.ok(resultsWrapper, "expected .boss-lottery-results container")
  assert.deepEqual(classTokens(resultsWrapper), ["boss-lottery-results"])

  const resultStatus = allElements(resultsWrapper).find(
    (node) => node.getAttribute("role") === "status",
  )
  assert.ok(resultStatus, "expected result count live region")
  assert.equal(resultStatus.getAttribute("aria-live"), "polite")
  assert.equal(resultStatus.getAttribute("aria-atomic"), "true")
  assert.match(resultStatus.textContent, /已揭晓 1 \/ 10 份奖品/)

  const cards = findByClassPrefix(resultsWrapper, "boss-lottery-result-card")
  assert.equal(cards.length, 10, "expected 10 result cards")
  assert.deepEqual(
    classTokens(cards[0]!),
    ["boss-lottery-result-card", "is-revealed"],
    `expected revealed card to emit separate tokens, got "${cards[0]!.className}"`,
  )
  assert.equal(cards[0]!.getAttribute("aria-label"), "第 1 份奖品")

  assert.deepEqual(
    classTokens(cards[1]!),
    ["boss-lottery-result-card", "is-concealed"],
    `expected concealed card to emit separate tokens, got "${cards[1]!.className}"`,
  )
  assert.equal(cards[1]!.getAttribute("aria-label"), "第 2 份奖品等待揭晓")

  // Skip reveal -> all cards become revealed with distinct tokens.
  await click(findButtonContaining(container, "跳过揭晓"))
  for (let i = 0; i < cards.length; i++) {
    assert.deepEqual(classTokens(cards[i]!), ["boss-lottery-result-card", "is-revealed"])
    assert.equal(cards[i]!.getAttribute("aria-label"), `第 ${i + 1} 份奖品`)
  }
})

test("LotteryPage toggles and persists stored reduced-motion preference with distinct class tokens", async () => {
  loginBoss()
  installLotteryApiMock()

  const { container } = await mountLottery()
  const stage = findByClassPrefix(container, "boss-lottery-stage")[0]!
  const checkbox = findReduceMotionCheckbox(container)

  assert.deepEqual(classTokens(stage), ["boss-lottery-stage"])
  assert.equal(fixture.localStorage?.getItem(lotteryMotionKey), null)

  await toggleCheckbox(checkbox, true)
  assert.equal(fixture.localStorage?.getItem(lotteryMotionKey), "true")
  assert.equal(Boolean((checkbox as unknown as { checked?: boolean }).checked), true)
  assert.deepEqual(
    classTokens(stage),
    ["boss-lottery-stage", "is-reduced"],
    `expected distinct reduced-motion tokens after toggle on, got "${stage.className}"`,
  )

  await toggleCheckbox(checkbox, false)
  assert.equal(fixture.localStorage?.getItem(lotteryMotionKey), "false")
  assert.equal(Boolean((checkbox as unknown as { checked?: boolean }).checked), false)
  assert.deepEqual(classTokens(stage), ["boss-lottery-stage"])

  // Pre-stored reduced motion preference initializes stage & results with distinct is-reduced tokens.
  await fixture.cleanup()
  loginBoss()
  fixture.localStorage?.setItem(lotteryMotionKey, "true")

  const remount = await mountLottery()
  const remountStage = findByClassPrefix(remount.container, "boss-lottery-stage")[0]!
  const remountCheckbox = findReduceMotionCheckbox(remount.container)
  assert.equal(Boolean((remountCheckbox as unknown as { checked?: boolean }).checked), true)
  assert.equal(remountCheckbox.hasAttribute("disabled"), false)
  assert.deepEqual(classTokens(remountStage), ["boss-lottery-stage", "is-reduced"])

  await click(findButtonContaining(remount.container, "抽一次"))
  await click(findButtonContaining(remount.container, "确认抽奖"))

  const resultsWrapper = allElements(remount.container).find((node) =>
    classTokens(node).includes("boss-lottery-results"),
  )
  assert.ok(resultsWrapper)
  assert.deepEqual(classTokens(resultsWrapper), ["boss-lottery-results", "is-reduced"])
  const cards = findByClassPrefix(resultsWrapper, "boss-lottery-result-card")
  assert.equal(cards.length, 1)
  assert.deepEqual(classTokens(cards[0]!), ["boss-lottery-result-card", "is-revealed"])
})

test("LotteryPage applies distinct is-reduced tokens and disables checkbox under system prefers-reduced-motion", async () => {
  loginBoss()
  installLotteryApiMock()
  setSystemReducedMotion(true, false)

  const { container } = await mountLottery()
  const stage = findByClassPrefix(container, "boss-lottery-stage")[0]!
  const checkbox = findReduceMotionCheckbox(container)

  assert.equal(Boolean((checkbox as unknown as { checked?: boolean }).checked), true)
  assert.equal(checkbox.hasAttribute("disabled"), true)
  assert.match(container.textContent, /已跟随系统的减少动态效果设置/)
  assert.deepEqual(
    classTokens(stage),
    ["boss-lottery-stage", "is-reduced"],
    `expected distinct tokens under initial system reduced motion, got "${stage.className}"`,
  )

  // Dynamic system media change from false -> true also updates class tokens cleanly.
  await fixture.cleanup()
  loginBoss()
  setSystemReducedMotion(false, false)

  const dynamicMount = await mountLottery()
  const dynamicStage = findByClassPrefix(dynamicMount.container, "boss-lottery-stage")[0]!
  const dynamicCheckbox = findReduceMotionCheckbox(dynamicMount.container)
  assert.deepEqual(classTokens(dynamicStage), ["boss-lottery-stage"])
  assert.equal(dynamicCheckbox.hasAttribute("disabled"), false)

  await act(async () => {
    setSystemReducedMotion(true, true)
    await fixture.settle()
  })
  await fixture.flush(4)

  assert.equal(Boolean((dynamicCheckbox as unknown as { checked?: boolean }).checked), true)
  assert.equal(dynamicCheckbox.hasAttribute("disabled"), true)
  assert.deepEqual(classTokens(dynamicStage), ["boss-lottery-stage", "is-reduced"])
})

test("LotteryPage preserves receipt recovery flow for pending lottery intent", async () => {
  loginBoss(101)
  const postedBodies: Array<Record<string, unknown>> = []
  installLotteryApiMock({
    onDrawPost(body) {
      postedBodies.push(body)
    },
  })

  const intentKey = "pilot:store:shenglang:pilot:boss:web:intent:101:lottery"
  fixture.localStorage?.setItem(
    intentKey,
    JSON.stringify({
      id: "lottery-req-recovery-1",
      path: "/club/lottery/",
      attempted: true,
      display: { name: "幸运转盘测试活动 · 1 次抽奖", point_cost: 100 },
      payload: { campaign_id: 12, version: 3, count: 1 },
    }),
  )

  const { container } = await mountLottery()
  assert.match(container.textContent, /上次操作结果待核对/)

  const singleDrawBtn = findButtonContaining(container, "抽一次")
  assert.equal(singleDrawBtn.hasAttribute("disabled"), true)

  const retryBtn = findButtonContaining(container, "重试原请求")
  await click(retryBtn)

  assert.equal(postedBodies.length, 1)
  assert.equal(postedBodies[0]!.client_request_id, "lottery-req-recovery-1")
  assert.equal(fixture.localStorage?.getItem(intentKey), null)

  await runNextAnimationTimer()
  await runNextAnimationTimer()

  const cards = findByClassPrefix(container, "boss-lottery-result-card")
  assert.equal(cards.length, 1)
  assert.deepEqual(classTokens(cards[0]!), ["boss-lottery-result-card", "is-revealed"])
})
