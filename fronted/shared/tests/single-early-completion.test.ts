import assert from "node:assert/strict"
import test, { after, afterEach } from "node:test"
import { act, createElement, type ComponentProps } from "react"
import { createDomFixture, DomElement, DomEvent, DomNode } from "./dom-fixture.ts"

type RecordedRequest = { method: string; url: string; body: Record<string, unknown> | null }
type FakeRequest = {
  result?: unknown
  error?: unknown
  onsuccess?: (() => void) | null
  onerror?: (() => void) | null
  onupgradeneeded?: (() => void) | null
  onblocked?: (() => void) | null
}
type FakeRange = { includes(key: string): boolean }

function createFakeIndexedDB() {
  const stores = new Map<string, Map<string, unknown>>()
  let upgraded = false
  const factory = {
    open() {
      const request: FakeRequest = {}
      setTimeout(() => {
        const database = {
          createObjectStore(name: string) {
            if (!stores.has(name)) stores.set(name, new Map())
            return {}
          },
          transaction(name: string) {
            const map = stores.get(name) ?? new Map<string, unknown>()
            stores.set(name, map)
            let pending = 0
            let finished = false
            let transaction: {
              oncomplete?: (() => void) | null
              onabort?: (() => void) | null
              error?: unknown
              objectStore: () => unknown
            }
            const complete = () => {
              if (finished) return
              finished = true
              queueMicrotask(() => transaction.oncomplete?.())
            }
            const done = () => {
              pending -= 1
              if (pending === 0) complete()
            }
            const objectStore = {
              get(key: string) {
                const read: FakeRequest = {}
                pending += 1
                queueMicrotask(() => {
                  read.result = map.get(key)
                  read.onsuccess?.()
                  done()
                })
                return read
              },
              put(value: unknown, key: string) {
                const write: FakeRequest = {}
                pending += 1
                queueMicrotask(() => {
                  map.set(String(key), value)
                  write.onsuccess?.()
                  done()
                })
                return write
              },
              delete(key: string) {
                const remove: FakeRequest = {}
                pending += 1
                queueMicrotask(() => {
                  map.delete(String(key))
                  remove.onsuccess?.()
                  done()
                })
                return remove
              },
              openCursor(range: FakeRange) {
                const cursorRequest: FakeRequest = {}
                pending += 1
                const keys = [...map.keys()].filter(key => range.includes(key)).sort()
                let index = 0
                const step = () => {
                  if (index >= keys.length) {
                    cursorRequest.result = null
                    cursorRequest.onsuccess?.()
                    done()
                    return
                  }
                  const key = keys[index++] ?? ""
                  let continued = false
                  cursorRequest.result = {
                    key,
                    value: map.get(key),
                    continue: () => { continued = true },
                  }
                  cursorRequest.onsuccess?.()
                  if (continued) queueMicrotask(step)
                  else done()
                }
                queueMicrotask(step)
                return cursorRequest
              },
            }
            transaction = { objectStore: () => objectStore }
            return transaction
          },
          close() {},
        }
        request.result = database
        if (!upgraded) {
          upgraded = true
          request.onupgradeneeded?.()
        }
        request.onsuccess?.()
      }, 0)
      return request
    },
  }
  const keyRange = {
    bound(lower: string, upper: string, lowerOpen: boolean, upperOpen: boolean): FakeRange {
      return {
        includes(key: string) {
          const lowerOk = lowerOpen ? key > lower : key >= lower
          const upperOk = upperOpen ? key < upper : key <= upper
          return lowerOk && upperOk
        },
      }
    },
  }
  return {
    factory,
    keyRange,
    clear() {
      for (const store of stores.values()) store.clear()
    },
  }
}

const fakeIdb = createFakeIndexedDB()
const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/orders",
    href: "http://sl.pilot.localhost/boss/#/orders",
  },
  globals: { indexedDB: fakeIdb.factory, IDBKeyRange: fakeIdb.keyRange },
})

const {
  SingleEarlyCompletion,
  parseActualSeconds,
  parseHoursState,
  parseHoursSummary,
  parseRoundsInput,
  parseRoundsState,
  singleEarlyCompletionMode,
  formatDuration,
} = await import("../src/single-early-completion.tsx")
const { clearSession, persistSession } = await import("../src/session.ts")

const originalFetch = globalThis.fetch

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
const nodeText = (node: DomNode) => node.textContent.trim()
function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(node => node.tagName === "BUTTON" && nodeText(node) === label)
  assert.ok(found, `missing button ${label}\n${nodeText(container)}`)
  return found
}
function findOptionalButton(container: DomNode, label: string): DomElement | undefined {
  return allElements(container).find(node => node.tagName === "BUTTON" && nodeText(node) === label)
}
function findForm(container: DomNode): DomElement {
  const found = allElements(container).find(node => node.tagName === "FORM")
  assert.ok(found, `missing form\n${nodeText(container)}`)
  return found
}
function inputs(container: DomNode): DomElement[] {
  return allElements(container).filter(node => node.tagName === "INPUT")
}
function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
}
function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find(name => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `missing React props for <${node.tagName}>`)
  return props
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}
async function changeInput(node: DomElement, value: string) {
  const props = reactProps(node)
  assert.equal(typeof props.onChange, "function", `missing onChange on <${node.tagName}>`)
  await act(async () => {
    ;(props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    await fixture.settle()
  })
  await fixture.flush(4)
}
async function submitForm(container: DomNode) {
  const form = findForm(container)
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}

function TestButton({ variant, ...props }: ComponentProps<"button"> & { variant?: "default" | "outline" | "ghost" }) {
  void variant
  return createElement("button", props)
}

function login(role: "boss" | "provider", id = role === "boss" ? 101 : 202) {
  persistSession(role, {
    token: `${role}-${id}-token`,
    refresh: `${role}-${id}-refresh`,
    user: { id, role: role === "boss" ? "customer" : "provider" },
  })
}

function jsonResponse(data: unknown, status = 200, message = "ok") {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: message, data: status < 400 ? data : null }), {
    status,
    headers: { "content-type": "application/json" },
  })
}
const ok = (data: unknown) => jsonResponse(data)
const fail = (status: number, message: string) => jsonResponse(null, status, message)
function parseBody(body: BodyInit | null | undefined): Record<string, unknown> | null {
  if (typeof body !== "string") return null
  const parsed: unknown = JSON.parse(body)
  assert.ok(parsed && typeof parsed === "object" && !Array.isArray(parsed))
  return parsed as Record<string, unknown>
}
function installFetch(handler: (request: RecordedRequest) => Response | Promise<Response>) {
  const requests: RecordedRequest[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request: RecordedRequest = {
      url: String(input),
      method: (init?.method || "GET").toUpperCase(),
      body: parseBody(init?.body),
    }
    requests.push(request)
    return handler(request)
  }) as typeof fetch
  return requests
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(yes => { resolve = yes })
  return { promise, resolve }
}

const roundFact = (party: "boss" | "provider", completed_rounds: number) => ({
  id: party === "boss" ? 11 : 12,
  account_id: party === "boss" ? 101 : 202,
  business_cycle: 1,
  completed_rounds,
  confirmed_at: "2026-12-10T10:00:00+08:00",
})
const hourFact = (party: "boss" | "provider", actual_seconds: number) => ({
  id: party === "boss" ? 21 : 22,
  account_id: party === "boss" ? 101 : 202,
  business_cycle: 1,
  actual_seconds,
  confirmed_at: "2026-12-10T10:00:00+08:00",
})
const roundsOrder = {
  id: 5,
  status: "IN_SERVICE",
  escort_mode: "SINGLE",
  payment_status: "PAID",
  quantity_unit: "局",
  game_rounds: 5,
  early_completion_hours: null,
  early_completion_rounds: { order_id: 5, state: "AWAITING_CONFIRMATIONS" },
}
const hoursOrder = {
  id: 6,
  status: "IN_SERVICE",
  escort_mode: "SINGLE",
  payment_status: "PAID",
  quantity_unit: "小时",
  game_rounds: 1,
  early_completion_hours: null as unknown,
}
function roundsState(overrides: Record<string, unknown> = {}) {
  return {
    order_id: 5,
    state: "AWAITING_CONFIRMATIONS",
    purchased_rounds: 5,
    agreed_rounds: null,
    boss_confirmation: null,
    provider_confirmation: null,
    ...overrides,
  }
}
function hoursState(overrides: Record<string, unknown> = {}) {
  return {
    order_id: 6,
    state: "AWAITING_CONFIRMATIONS",
    purchased_seconds: 7200,
    threshold_seconds: 2700,
    threshold_version: 1,
    boss_confirmation: null,
    provider_confirmation: null,
    agreed_seconds: null,
    billable_seconds: null,
    refund_amount: null,
    refund_coins: null,
    coin_units_per_coin: 100,
    ...overrides,
  }
}
function appliedHoursState(overrides: Record<string, unknown> = {}) {
  return hoursState({
    state: "APPLIED",
    boss_confirmation: hourFact("boss", 2699),
    provider_confirmation: hourFact("provider", 2699),
    agreed_seconds: 2699,
    billable_seconds: 1800,
    refund_amount: 500,
    refund_coins: 5,
    ...overrides,
  })
}
function appliedRoundsState(overrides: Record<string, unknown> = {}) {
  return roundsState({
    state: "APPLIED",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 3),
    agreed_rounds: 3,
    refund_id: 71,
    refund_amount: 4000,
    refund_coins: 40,
    coin_units_per_coin: 100,
    ...overrides,
  })
}

async function mount(role: "boss" | "provider", order: Record<string, unknown>, onChanged = () => {}) {
  const view = await fixture.mount(
    createElement(SingleEarlyCompletion, { role, order, Button: TestButton, onChanged }),
    8,
  )
  return view
}

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
  clearSession("provider")
  fakeIdb.clear()
})
after(async () => {
  await fixture.teardown()
})

test("eligibility only admits paid single-provider round orders and server-validated hourly summaries", () => {
  assert.equal(singleEarlyCompletionMode(roundsOrder), "rounds")
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, escort_mode: "DOUBLE" }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, payment_status: "UNPAID" }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, payment_status: "PARTIALLY_REFUNDED" }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, game_rounds: 1 }), "rounds")
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, game_rounds: 0 }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, status: "COMPLETED", payment_status: "PAID" }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, status: "COMPLETED", payment_status: "PARTIALLY_REFUNDED" }), "rounds")
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, status: "COMPLETED", payment_status: "REFUNDED" }), "rounds")
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, quantity_unit: "份" }), null)
  assert.equal(singleEarlyCompletionMode({ ...roundsOrder, early_completion_rounds: null }), null)
  assert.equal(singleEarlyCompletionMode({
    id: 5, status: "IN_SERVICE", escort_mode: "SINGLE", payment_status: "PAID",
    quantity_unit: "局", game_rounds: 5, early_completion_hours: null,
  }), null)

  const hourly = hoursOrder
  assert.equal(singleEarlyCompletionMode({ ...hourly, early_completion_hours: hoursState() }), "hours")
  assert.equal(singleEarlyCompletionMode(hourly), null)
  assert.equal(singleEarlyCompletionMode({ ...hourly, escort_mode: "DOUBLE", early_completion_hours: hoursState() }), null)
  assert.equal(singleEarlyCompletionMode({ ...hourly, payment_status: "UNPAID", early_completion_hours: hoursState() }), null)
  assert.equal(singleEarlyCompletionMode({ ...hourly, early_completion_hours: { order_id: 6, state: "REVIEW" } }), "hours")
  assert.equal(singleEarlyCompletionMode({ ...hourly, early_completion_hours: { state: "UNKNOWN" } }), null)
  assert.equal(singleEarlyCompletionMode({ ...hourly, early_completion_hours: hoursState({ order_id: 99 }) }), null)
  assert.equal(singleEarlyCompletionMode({
    ...hourly, status: "COMPLETED", payment_status: "PARTIALLY_REFUNDED", early_completion_hours: appliedHoursState(),
  }), "hours")
  assert.equal(singleEarlyCompletionMode({ ...hourly, status: "CANCELLED", early_completion_hours: appliedHoursState() }), null)
  assert.equal(parseHoursSummary({ order_id: 6, state: "REVIEW" }, 6), "REVIEW")
  assert.equal(parseHoursSummary({ order_id: 6, state: "REVIEW" }, 7), "REVIEW")
  assert.equal(parseHoursSummary(null, 6), null)
})

test("round orders without a server summary stay hidden and send no requests", async () => {
  login("boss")
  const requests = installFetch(() => fail(404, "未开放"))
  const nullSummary = await mount("boss", { ...roundsOrder, early_completion_rounds: null })
  assert.equal(nodeText(nullSummary.container), "")
  await nullSummary.close()
  const missingSummary = await mount("boss", {
    id: 5, status: "IN_SERVICE", escort_mode: "SINGLE", payment_status: "PAID",
    quantity_unit: "局", game_rounds: 5, early_completion_hours: null,
  })
  assert.equal(nodeText(missingSummary.container), "")
  await missingSummary.close()
  assert.equal(requests.length, 0)
})

test("rounds input accepts zero and rejects the purchased-round upper bound and non-integers", () => {
  assert.deepEqual(parseRoundsInput("0", 5), { ok: true, value: 0 })
  assert.deepEqual(parseRoundsInput("4", 5), { ok: true, value: 4 })
  assert.deepEqual(parseRoundsInput("0", 1), { ok: true, value: 0 })
  for (const raw of ["5", "6", "-1", "2.5", "", "1e2", "abc"]) {
    const result = parseRoundsInput(raw, 5)
    assert.equal(result.ok, false, raw)
  }
  assert.equal(parseRoundsInput("1", 1).ok, false)
  assert.equal(parseRoundsInput("0", 0).ok, false)
})

test("hour duration keeps raw integer seconds across thresholds and beyond the purchased hours", () => {
  assert.deepEqual(parseActualSeconds("", "44", "59"), { ok: true, value: 2699 })
  assert.deepEqual(parseActualSeconds("", "45", "0"), { ok: true, value: 2700 })
  assert.deepEqual(parseActualSeconds("1", "35", "0"), { ok: true, value: 5700 })
  assert.deepEqual(parseActualSeconds("2", "20", "0"), { ok: true, value: 8400 })
  assert.deepEqual(parseActualSeconds("", "", "1"), { ok: true, value: 1 })
  for (const fields of [
    ["", "", ""], ["0", "0", "0"], ["", "60", "0"], ["", "0", "60"],
    ["-1", "0", "0"], ["1.5", "0", "0"], ["", "1e2", "0"], ["596524", "0", "0"],
  ]) {
    const result = parseActualSeconds(fields[0] ?? "", fields[1] ?? "", fields[2] ?? "")
    assert.equal(result.ok, false, fields.join(":"))
  }
  assert.equal(formatDuration(2699), "44 分 59 秒")
  assert.equal(formatDuration(5700), "1 小时 35 分")
  assert.equal(formatDuration(8400), "2 小时 20 分")
})

test("state parsers verify order, actor bounds and waiting/report/disagreement/agreed/applied shapes", () => {
  const awaiting = parseRoundsState(roundsState(), 5)
  assert.ok(awaiting)
  assert.equal(awaiting.state, "AWAITING_CONFIRMATIONS")
  const waitingOther = parseRoundsState(roundsState({
    state: "AWAITING_OTHER_PARTY", provider_confirmation: roundFact("provider", 3),
  }), 5)
  assert.ok(waitingOther)
  assert.equal(waitingOther.provider_confirmation?.completed_rounds, 3)
  const disagreement = parseRoundsState(roundsState({
    state: "DISAGREEMENT",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 2),
  }), 5)
  assert.ok(disagreement)
  assert.equal(disagreement.boss_confirmation?.completed_rounds, 3)
  const agreed = parseRoundsState(roundsState({
    state: "AGREED",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 3),
    agreed_rounds: 3,
  }), 5)
  assert.ok(agreed)
  assert.equal(agreed.agreed_rounds, 3)
  const applied = parseRoundsState(appliedRoundsState(), 5)
  assert.ok(applied)
  assert.equal(applied.refund_amount, 4000)
  assert.equal(applied.coin_units_per_coin, 100)
  assert.equal(parseRoundsState(roundsState({
    state: "AGREED",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 3),
    agreed_rounds: 2,
  }), 5), null)
  assert.equal(parseRoundsState(roundsState({
    state: "AWAITING_CONFIRMATIONS", boss_confirmation: roundFact("boss", 3),
  }), 5), null)
  assert.equal(parseRoundsState(roundsState({
    state: "AWAITING_OTHER_PARTY", provider_confirmation: { ...roundFact("provider", 3), completed_rounds: 5 },
  }), 5), null)
  assert.equal(parseRoundsState(roundsState({
    state: "APPLIED",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 3),
    agreed_rounds: 3,
    refund_id: 71,
    refund_amount: 4000,
  }), 5), null)
  assert.equal(parseRoundsState(roundsState(), 5, 4), null)
  assert.equal(parseRoundsState(roundsState(), 6), null)

  const hoursAwaiting = parseHoursState(hoursState(), 6)
  assert.ok(hoursAwaiting)
  assert.equal(hoursAwaiting.state, "AWAITING_CONFIRMATIONS")
  const hoursDisagreement = parseHoursState(hoursState({
    state: "DISAGREEMENT",
    boss_confirmation: hourFact("boss", 2699),
    provider_confirmation: hourFact("provider", 2700),
  }), 6)
  assert.ok(hoursDisagreement)
  assert.equal(hoursDisagreement.boss_confirmation?.actual_seconds, 2699)
  assert.equal(hoursDisagreement.provider_confirmation?.actual_seconds, 2700)
  const hoursApplied = parseHoursState(appliedHoursState(), 6)
  assert.ok(hoursApplied)
  assert.equal(hoursApplied.state, "APPLIED")
  assert.equal(hoursApplied.refund_amount, 500)
  const overPurchased = parseHoursState(appliedHoursState({
    boss_confirmation: hourFact("boss", 8400),
    provider_confirmation: hourFact("provider", 8400),
    agreed_seconds: 8400,
    billable_seconds: 7200,
    refund_amount: 0,
    refund_coins: 0,
  }), 6)
  assert.ok(overPurchased)
  assert.equal(overPurchased.agreed_seconds, 8400)
  assert.equal(overPurchased.refund_amount, 0)
  assert.equal(parseHoursState(appliedHoursState({ refund_amount: 500 }), 6)?.state, "APPLIED")
  assert.equal(parseHoursState(hoursState({
    state: "AGREED",
    boss_confirmation: hourFact("boss", 2699),
    provider_confirmation: hourFact("provider", 2699),
    agreed_seconds: 2699,
    billable_seconds: 1800,
    refund_amount: 500,
    coin_units_per_coin: 10,
  }), 6), null)
  assert.equal(parseHoursState(hoursState({
    state: "AWAITING_CONFIRMATIONS", boss_confirmation: hourFact("boss", 2699),
  }), 6), null)
  assert.equal(parseHoursState(hoursState({
    state: "APPLIED",
    boss_confirmation: hourFact("boss", 2699),
    provider_confirmation: hourFact("provider", 2700),
    agreed_seconds: 2699,
    billable_seconds: 1800,
    refund_amount: 500,
  }), 6), null)
  assert.equal(parseHoursState(hoursState({
    state: "CLOSED_WITHOUT_AGREEMENT",
    boss_confirmation: hourFact("boss", 2699),
    provider_confirmation: hourFact("provider", 2699),
  }), 6), null)
})

test("component hides ineligible orders and server 404, and shows no write form on 409", async () => {
  login("boss")
  const requests: RecordedRequest[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    requests.push({ url: String(input), method: (init?.method || "GET").toUpperCase(), body: parseBody(init?.body) })
    return fail(404, "未开放")
  }) as typeof fetch
  for (const order of [
    { ...roundsOrder, escort_mode: "DOUBLE" },
    { ...roundsOrder, payment_status: "UNPAID" },
    { ...roundsOrder, quantity_unit: "份" },
    { ...roundsOrder, early_completion_rounds: null },
    { ...hoursOrder, early_completion_hours: null },
  ]) {
    const view = await mount("boss", order)
    assert.equal(nodeText(view.container), "")
    await view.close()
  }
  assert.equal(requests.length, 0)

  const notOpen = await mount("boss", roundsOrder)
  assert.equal(nodeText(notOpen.container), "")
  assert.equal(requests.length, 1)
  assert.equal(requests[0]?.method, "GET")
  await notOpen.close()

  const conflict = installFetch(request => {
    if (request.method === "GET") return fail(409, "当前仅支持已付款且正在履约的无优惠单陪局单")
    return ok(roundsState())
  })
  const blocked = await mount("boss", roundsOrder)
  const text = nodeText(blocked.container)
  assert.match(text, /提前完成暂不可用/)
  assert.match(text, /当前仅支持已付款且正在履约的无优惠单陪局单/)
  assert.equal(allElements(blocked.container).filter(node => node.tagName === "FORM").length, 0)
  assert.equal(inputs(blocked.container).length, 0)
  assert.equal(findOptionalButton(blocked.container, "核对确认"), undefined)
  assert.equal(findOptionalButton(blocked.container, "确认提交"), undefined)
  assert.equal(findButton(blocked.container, "刷新状态").hasAttribute("disabled"), false)
  assert.equal(conflict.filter(request => request.method === "POST").length, 0)
})

test("rounds flow leaves input blank, rejects the upper bound, and submits zero only after explicit review", async () => {
  login("boss")
  let changed = 0
  let current = roundsState({
    state: "AWAITING_OTHER_PARTY",
    provider_confirmation: roundFact("provider", 3),
  })
  const requests = installFetch(request => {
    if (request.method === "GET") return ok(current)
    const body = request.body
    assert.ok(body)
    const completed = body.completed_rounds
    assert.equal(typeof completed, "number")
    current = roundsState({
      state: "DISAGREEMENT",
      boss_confirmation: roundFact("boss", Number(completed)),
      provider_confirmation: roundFact("provider", 3),
    })
    return ok(current)
  })
  const view = await mount("boss", roundsOrder, () => { changed += 1 })
  const text = nodeText(view.container)
  assert.match(text, /另一方已确认，等待本人确认/)
  assert.match(text, /陪玩（另一方）：已确认 3 局/)
  const firstInput = inputs(view.container)[0]
  assert.ok(firstInput)
  assert.equal(reactProps(firstInput).value, "")
  await changeInput(firstInput, "5")
  assert.equal(isDisabled(findButton(view.container, "核对确认")), true)
  const secondInput = inputs(view.container)[0]
  assert.ok(secondInput)
  await changeInput(secondInput, "0")
  assert.equal(isDisabled(findButton(view.container, "核对确认")), false)
  await submitForm(view.container)
  assert.equal(requests.filter(request => request.method === "POST").length, 0)
  assert.match(nodeText(view.container), /请核对：实际完成 0 局/)
  await click(findButton(view.container, "确认提交"))
  const posts = requests.filter(request => request.method === "POST")
  assert.equal(posts.length, 1)
  assert.equal(posts[0]?.body?.completed_rounds, 0)
  assert.equal(typeof posts[0]?.body?.client_request_id, "string")
  assert.ok(String(posts[0]?.body?.client_request_id).length > 0)
  assert.ok(changed >= 1)
  const finalText = nodeText(view.container)
  assert.match(finalText, /双方填报不一致，请核对后重新确认/)
  assert.match(finalText, /老板（本人）：已确认 0 局/)
  assert.equal(findOptionalButton(view.container, "确认提交"), undefined)
})

test("hour flow submits raw seconds and separates AGREED from APPLIED while hiding provider amounts", async () => {
  login("boss")
  let current = hoursState()
  const requests = installFetch(request => {
    if (request.method === "GET") return ok(current)
    const body = request.body
    assert.ok(body)
    const actual = Number(body.actual_seconds)
    current = hoursState({
      state: "AGREED",
      boss_confirmation: hourFact("boss", actual),
      provider_confirmation: hourFact("provider", actual),
      agreed_seconds: actual,
      billable_seconds: 1800,
      refund_amount: 500,
      refund_coins: 5,
    })
    return ok(current)
  })
  const order = { ...hoursOrder, early_completion_hours: hoursState() }
  const view = await mount("boss", order)
  const fields = inputs(view.container)
  assert.equal(fields.length, 3)
  assert.ok(fields[0] && fields[1] && fields[2])
  assert.equal(reactProps(fields[0]).value, "")
  const hoursField = inputs(view.container)[0]
  assert.ok(hoursField)
  await changeInput(hoursField, "")
  const minutesField = inputs(view.container)[1]
  assert.ok(minutesField)
  await changeInput(minutesField, "44")
  const secondsField = inputs(view.container)[2]
  assert.ok(secondsField)
  await changeInput(secondsField, "59")
  await submitForm(view.container)
  assert.match(nodeText(view.container), /请核对：实际服务 44 分 59 秒/)
  await click(findButton(view.container, "确认提交"))
  const posts = requests.filter(request => request.method === "POST")
  assert.equal(posts.length, 1)
  assert.equal(posts[0]?.body?.actual_seconds, 2699)
  assert.equal(typeof posts[0]?.body?.client_request_id, "string")
  const agreedText = nodeText(view.container)
  assert.match(agreedText, /双方已达成一致，尚未入账/)
  assert.match(agreedText, /实际服务 44 分 59 秒，按 30 分计费/)
  assert.match(agreedText, /待入账退差 5 浪花/)
  assert.doesNotMatch(agreedText, /提前完成已入账/)
  assert.equal(findOptionalButton(view.container, "核对确认"), undefined)

  await fixture.cleanup()
  login("provider", 202)
  installFetch(() => ok(appliedHoursState()))
  const providerView = await mount("provider", {
    ...hoursOrder, status: "COMPLETED", payment_status: "PARTIALLY_REFUNDED",
    early_completion_hours: appliedHoursState(),
  })
  const providerText = nodeText(providerView.container)
  assert.match(providerText, /提前完成已入账/)
  assert.match(providerText, /老板（另一方）：已确认 44 分 59 秒/)
  assert.doesNotMatch(providerText, /浪花/)
  assert.doesNotMatch(providerText, /退回原付款钱包/)
  assert.doesNotMatch(providerText, /待入账退差/)
  assert.equal(allElements(providerView.container).filter(node => node.tagName === "FORM").length, 0)
})

test("agreed and applied states are read-only, complete orders only read APPLIED, and provider sees no amount", async () => {
  login("boss")
  installFetch(() => ok(roundsState({
    state: "AGREED",
    boss_confirmation: roundFact("boss", 3),
    provider_confirmation: roundFact("provider", 3),
    agreed_rounds: 3,
  })))
  const agreed = await mount("boss", roundsOrder)
  const agreedText = nodeText(agreed.container)
  assert.match(agreedText, /双方已达成一致，尚未入账/)
  assert.match(agreedText, /双方确认完成 3 局/)
  assert.doesNotMatch(agreedText, /浪花/)
  assert.equal(allElements(agreed.container).filter(node => node.tagName === "FORM").length, 0)
  assert.equal(inputs(agreed.container).length, 0)
  await agreed.close()

  installFetch(() => ok(appliedRoundsState()))
  const applied = await mount("boss", {
    ...roundsOrder, status: "COMPLETED", payment_status: "PARTIALLY_REFUNDED",
  })
  const appliedText = nodeText(applied.container)
  assert.match(appliedText, /提前完成已入账/)
  assert.match(appliedText, /已退回原付款钱包 40 浪花/)
  assert.equal(allElements(applied.container).filter(node => node.tagName === "FORM").length, 0)
  await applied.close()

  await fixture.cleanup()
  login("provider", 202)
  installFetch(() => ok(appliedRoundsState()))
  const provider = await mount("provider", {
    ...roundsOrder, status: "COMPLETED", payment_status: "PARTIALLY_REFUNDED",
  })
  const providerText = nodeText(provider.container)
  assert.match(providerText, /提前完成已入账/)
  assert.doesNotMatch(providerText, /浪花/)
  assert.doesNotMatch(providerText, /退回原付款钱包/)
  assert.equal(allElements(provider.container).filter(node => node.tagName === "FORM").length, 0)
})

test("unknown network result keeps the original request, checks state first, then retries the same id and payload", async () => {
  login("boss")
  let current: Record<string, unknown> = roundsState()
  let failFirstPost = true
  const requests = installFetch(request => {
    if (request.method === "GET") return ok(current)
    if (failFirstPost) {
      failFirstPost = false
      throw new TypeError("network dropped")
    }
    const body = request.body
    assert.ok(body)
    current = roundsState({
      state: "AWAITING_OTHER_PARTY",
      boss_confirmation: roundFact("boss", Number(body.completed_rounds)),
    })
    return ok(current)
  })
  const view = await mount("boss", roundsOrder)
  const input = inputs(view.container)[0]
  assert.ok(input)
  await changeInput(input, "3")
  await submitForm(view.container)
  await click(findButton(view.container, "确认提交"))
  const failedPost = requests.find(request => request.method === "POST")
  assert.ok(failedPost)
  assert.equal(failedPost.body?.completed_rounds, 3)
  const originalId = failedPost.body?.client_request_id
  assert.equal(typeof originalId, "string")
  const pendingText = nodeText(view.container)
  assert.match(pendingText, /原确认请求待核对：已完成 3 局/)
  assert.equal(findOptionalButton(view.container, "核对确认"), undefined)
  assert.equal(requests.filter(request => request.method === "POST").length, 1)

  await click(findButton(view.container, "按原号核对确认"))
  const posts = requests.filter(request => request.method === "POST")
  assert.equal(posts.length, 2)
  assert.equal(posts[1]?.body?.client_request_id, originalId)
  assert.equal(posts[1]?.body?.completed_rounds, 3)
  const finalText = nodeText(view.container)
  assert.match(finalText, /本人已确认，等待另一方确认/)
  assert.match(finalText, /本人确认已记录/)
  assert.doesNotMatch(finalText, /原确认请求待核对/)
  assert.equal(findOptionalButton(view.container, "按原号核对确认"), undefined)
})

test("recovery reads the server first and clears the pending request without posting again when already recorded", async () => {
  login("provider", 202)
  let current: Record<string, unknown> = roundsState()
  let firstPost = true
  const requests = installFetch(request => {
    if (request.method === "GET") return ok(current)
    if (firstPost) {
      firstPost = false
      throw new TypeError("reply lost")
    }
    return ok(current)
  })
  const view = await mount("provider", roundsOrder)
  const input = inputs(view.container)[0]
  assert.ok(input)
  await changeInput(input, "3")
  await submitForm(view.container)
  await click(findButton(view.container, "确认提交"))
  assert.equal(requests.filter(request => request.method === "POST").length, 1)
  assert.match(nodeText(view.container), /原确认请求待核对：已完成 3 局/)
  current = roundsState({
    state: "AWAITING_OTHER_PARTY",
    provider_confirmation: roundFact("provider", 3),
  })
  await click(findButton(view.container, "按原号核对确认"))
  assert.equal(requests.filter(request => request.method === "POST").length, 1)
  const text = nodeText(view.container)
  assert.match(text, /已核对原确认记录/)
  assert.match(text, /陪玩（本人）：已确认 3 局/)
  assert.doesNotMatch(text, /原确认请求待核对/)
})

test("a server rejection keeps the entered duration without leaving a pending request", async () => {
  login("boss")
  installFetch(request => {
    if (request.method === "POST") return fail(400, "实际时长不能超过从本人入队起已过的秒数")
    return ok(hoursState())
  })
  const view = await mount("boss", { ...hoursOrder, early_completion_hours: hoursState() })
  const first = inputs(view.container)[1]
  const second = inputs(view.container)[2]
  assert.ok(first && second)
  await changeInput(first, "44")
  await changeInput(second, "59")
  await submitForm(view.container)
  await click(findButton(view.container, "确认提交"))
  const text = nodeText(view.container)
  assert.match(text, /实际时长不能超过从本人入队起已过的秒数/)
  assert.doesNotMatch(text, /原确认请求待核对/)
  assert.equal(findOptionalButton(view.container, "按原号核对确认"), undefined)
  const fields = inputs(view.container)
  assert.equal(fields.length, 3)
  const [hours, minutes, seconds] = fields
  assert.ok(hours && minutes && seconds)
  assert.equal(reactProps(hours).value, "")
  assert.equal(reactProps(minutes).value, "44")
  assert.equal(reactProps(seconds).value, "59")
})

test("double click submits one request", async () => {
  login("boss")
  let current = roundsState()
  const gate = deferred<Response>()
  const requests = installFetch(request => {
    if (request.method === "GET") return ok(current)
    return gate.promise
  })
  const view = await mount("boss", roundsOrder)
  const input = inputs(view.container)[0]
  assert.ok(input)
  await changeInput(input, "3")
  await submitForm(view.container)
  const confirm = findButton(view.container, "确认提交")
  await act(async () => {
    confirm.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    confirm.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(6)
  const posts = requests.filter(request => request.method === "POST")
  assert.equal(posts.length, 1)
  assert.equal(posts[0]?.body?.completed_rounds, 3)
  const accepted = roundsState({
    state: "AWAITING_OTHER_PARTY",
    boss_confirmation: roundFact("boss", 3),
  })
  current = accepted
  gate.resolve(ok(accepted))
  await fixture.flush(8)
  assert.match(nodeText(view.container), /本人已确认，等待另一方确认/)
})

test("pending requests stay isolated by account and order", async () => {
  login("boss")
  installFetch(request => {
    if (request.method === "POST") throw new TypeError("lost")
    return ok(roundsState())
  })
  const view = await mount("boss", roundsOrder)
  const failInput = inputs(view.container)[0]
  assert.ok(failInput)
  await changeInput(failInput, "2")
  await submitForm(view.container)
  await click(findButton(view.container, "确认提交"))
  assert.match(nodeText(view.container), /原确认请求待核对：已完成 2 局/)
  await view.close()

  login("boss", 102)
  installFetch(() => ok(roundsState()))
  const otherAccount = await mount("boss", roundsOrder)
  assert.doesNotMatch(nodeText(otherAccount.container), /原确认请求待核对/)
  assert.ok(inputs(otherAccount.container).length > 0)
  await otherAccount.close()

  login("boss", 101)
  installFetch(() => ok({ ...roundsState(), order_id: 7 }))
  const otherOrder = await mount("boss", { ...roundsOrder, id: 7 })
  assert.doesNotMatch(nodeText(otherOrder.container), /原确认请求待核对/)
  assert.ok(inputs(otherOrder.container).length > 0)
})
