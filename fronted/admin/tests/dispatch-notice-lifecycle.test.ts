import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { StrictMode, act, createElement, useState } from "react"
import { createServer } from "vite"
import { createDomFixture, DomEvent } from "../../shared/tests/dom-fixture.ts"

type MutationCallback = (records: unknown[]) => void

const observers = new Set<FakeMutationObserver>()

class FakeMutationObserver {
  callback: MutationCallback
  observed = false
  constructor(callback: MutationCallback) {
    this.callback = callback
  }
  observe() {
    this.observed = true
    observers.add(this)
  }
  disconnect() {
    this.observed = false
    observers.delete(this)
  }
  takeRecords() {
    return []
  }
}

class FakeWebSocket {
  static OPEN = 1
  static CLOSED = 3
  static instances: FakeWebSocket[] = []
  url: string
  readyState = FakeWebSocket.OPEN
  sent: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {
    this.readyState = FakeWebSocket.CLOSED
  }
  triggerOpen() {
    this.onopen?.()
  }
  triggerMessage(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) })
  }
}

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/dashboard",
    href: "http://admin.pilot.localhost/#/dashboard",
  },
  globals: {
    MutationObserver: FakeMutationObserver,
    WebSocket: FakeWebSocket,
  },
  onMutate: () => {
    for (const observer of Array.from(observers)) {
      if (observer.observed) observer.callback([])
    }
  },
})

const doc = fixture.document
const { flush, settle } = fixture

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router", "sonner"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const notificationsMod = await server.ssrLoadModule("/src/components/Notifications.tsx")
const { createStaffDispatchNotice } = await server.ssrLoadModule("/src/lib/staffDispatchNotice.ts")
const { MemoryRouter, useLocation, useNavigate } = await server.ssrLoadModule("react-router")
const { toast } = await server.ssrLoadModule("sonner")

const originalFetch = globalThis.fetch
const originalToastInfo = toast.info
const originalToastDismiss = toast.dismiss

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  toast.info = originalToastInfo
  toast.dismiss = originalToastDismiss
  sharedMod.clearSession("admin")
  observers.clear()
  FakeWebSocket.instances = []
})

function loginAdmin({
  id = 10,
  username = "admin1",
  token = "tok-1",
  storeSlug = "shenglang",
  permissions = ["order:view", "order:dispatch", "chat:view"],
}: {
  id?: number
  username?: string
  token?: string
  storeSlug?: string
  permissions?: string[]
} = {}) {
  sharedMod.persistSession("admin", {
    store_slug: storeSlug,
    token,
    refresh: "ref-1",
    user: { id, username, role: "admin", permissions },
  })
}

function setupToastSpy() {
  let seq = 1
  const shown: Array<{
    id: number
    title: unknown
    actionLabel?: string
    onClick?: () => void
    onDismiss?: () => void
    onAutoClose?: () => void
  }> = []
  const dismissed: unknown[] = []
  toast.info = ((title: unknown, options?: Record<string, unknown>) => {
    const id = seq++
    const action = options?.action as { label?: string; onClick?: () => void } | undefined
    shown.push({
      id,
      title,
      actionLabel: action?.label,
      onClick: action?.onClick,
      onDismiss: options?.onDismiss as (() => void) | undefined,
      onAutoClose: options?.onAutoClose as (() => void) | undefined,
    })
    return id
  }) as typeof toast.info
  toast.dismiss = ((id?: unknown) => {
    dismissed.push(id)
    const entry = shown.find((item) => item.id === id)
    entry?.onDismiss?.()
  }) as typeof toast.dismiss
  return { shown, dismissed }
}

function mountNotifications({ strict = false }: { strict?: boolean } = {}) {
  let bumpUi: (() => void) | null = null
  let navigateTo: ((to: string) => void) | null = null
  let currentPath = ""

  function Probe() {
    const navigate = useNavigate()
    const location = useLocation()
    const [tick, setTick] = useState(0)
    bumpUi = () => setTick((n) => n + 1)
    navigateTo = (to: string) => navigate(to)
    currentPath = `${location.pathname}${location.search}`
    return createElement(
      "div",
      { "data-tick": String(tick) },
      createElement(notificationsMod.default),
    )
  }

  const { container, render } = fixture.createMount()
  const tree = createElement(
    MemoryRouter,
    { initialEntries: ["/dashboard"] },
    createElement(Probe),
  )
  return {
    container,
    render: () => render(strict ? createElement(StrictMode, null, tree) : tree),
    bumpUi: async () => {
      await act(async () => {
        bumpUi?.()
      })
      await flush()
    },
    navigate: async (to: string) => {
      await act(async () => {
        navigateTo?.(to)
      })
      await flush()
    },
    getPath: () => currentPath,
    dispatchEntry: () => doc.querySelector(".admin-dispatch-entry"),
    dispatchCountText: () => doc.querySelector(".admin-dispatch-count")?.textContent ?? "",
  }
}

test("Notifications issues bounded initial counter GETs and zero extra reads across idle re-renders, route transitions, sound toggles, token refresh, and non-permission profile updates", async () => {
  loginAdmin()
  setupToastSpy()
  const listCalls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/admin/orders/")) {
      listCalls.push(url)
      if (listCalls.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { list: [], total: 0, staff_queue_needs_review: false } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const harness = mountNotifications()
  await harness.render()
  assert.equal(listCalls.length, 1, `expected exactly 1 initial counter GET, got ${listCalls.length}`)
  assert.equal(harness.dispatchCountText(), "0")
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "idle")

  // Unrelated parent re-renders must trigger 0 counter GETs.
  await harness.bumpUi()
  await harness.bumpUi()
  await harness.bumpUi()
  assert.equal(listCalls.length, 1)

  // Sound toggle re-renders must trigger 0 counter GETs.
  const soundBtn = doc.querySelector('[title="订单提示音"]')
  assert.ok(soundBtn)
  await act(async () => {
    soundBtn.dispatchEvent(new DomEvent("click", { bubbles: true }))
  })
  await flush()
  assert.equal(listCalls.length, 1)

  // Route changes (which recreate HashRouter navigate identity) must trigger 0 counter GETs.
  await harness.navigate("/orders")
  await harness.navigate("/settings")
  await harness.navigate("/dashboard")
  assert.equal(listCalls.length, 1)

  // Access token refresh and non-permission profile edits must trigger 0 counter GETs.
  const revision = sharedMod.getSession("admin").revision
  await act(async () => {
    sharedMod.updateAccessToken("admin", "tok-refreshed", revision)
    sharedMod.updateProfile("admin", { nickname: "稳定客服" })
  })
  await flush()
  assert.equal(listCalls.length, 1)
})

test("Notifications remains bounded under React StrictMode without entering a counter GET loop", async () => {
  loginAdmin()
  setupToastSpy()
  const listCalls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/admin/orders/")) {
      listCalls.push(url)
      if (listCalls.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            list: [{ id: 101, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }],
            total: 3,
            staff_queue_needs_review: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const harness = mountNotifications({ strict: true })
  await harness.render()
  // StrictMode simulates mount -> cleanup -> remount once (2 listPending + 1 retrieve = 3 total order calls), never 900+.
  const pendingCalls = listCalls.filter((url) => url.includes("actionable_staff=1"))
  assert.ok(pendingCalls.length <= 2, `expected <= 2 StrictMode counter GETs, got ${pendingCalls.length}`)
  assert.equal(harness.dispatchCountText(), "3")
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "pending")

  await harness.bumpUi()
  await harness.navigate("/orders")
  assert.equal(listCalls.filter((url) => url.includes("actionable_staff=1")).length, pendingCalls.length)
})

test("permission loss clears notice state and stops counter reads; permission gain starts a bounded scan", async () => {
  loginAdmin()
  const spy = setupToastSpy()
  const listCalls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/admin/orders/12/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { id: 12, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("actionable_staff=1")) {
      listCalls.push(url)
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            list: [{ id: 12, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }],
            total: 2,
            staff_queue_needs_review: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const harness = mountNotifications()
  await harness.render()
  assert.equal(listCalls.length, 1)
  assert.equal(harness.dispatchCountText(), "2")
  assert.equal(spy.shown.length, 1)
  const firstToastId = spy.shown[0].id

  // Lose dispatch permission: resets controller, closes toast, stops polling/reconciling.
  await act(async () => {
    sharedMod.updateProfile("admin", { permissions: ["order:view", "chat:view"] })
  })
  await flush()
  assert.equal(harness.dispatchEntry(), null)
  assert.ok(spy.dismissed.includes(firstToastId))
  assert.equal(listCalls.length, 1)

  const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
  await act(async () => {
    ws?.triggerOpen()
    ws?.triggerMessage({ type: "reconnected" })
    ws?.triggerMessage({
      type: "order_status_update",
      data: { id: 13, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
  })
  await flush()
  assert.equal(listCalls.length, 1)

  // Regain dispatch permission: starts one bounded scan.
  await act(async () => {
    sharedMod.updateProfile("admin", { permissions: ["order:view", "order:dispatch", "chat:view"] })
  })
  await flush()
  assert.equal(listCalls.length, 2)
  assert.equal(harness.dispatchCountText(), "2")
  assert.equal(spy.shown.length, 2)
})

test("store and account changes invalidate stale in-flight responses and trigger a fresh bounded scan", async () => {
  loginAdmin({ id: 10, username: "sl_staff", token: "tok-sl", storeSlug: "shenglang" })
  const spy = setupToastSpy()
  const pendingLists: Array<{ url: string; resolve: (res: Response) => void }> = []
  const pendingRetrieves: Array<{ url: string; resolve: (res: Response) => void }> = []
  const retrieveCalls: string[] = []

  globalThis.fetch = (input) => {
    const url = String(input)
    if (url.includes("/admin/orders/88/")) {
      retrieveCalls.push(url)
      return Promise.resolve(
        new Response(
          JSON.stringify({
            code: 0,
            msg: "ok",
            data: { id: 88, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      )
    }
    if (url.includes("/admin/orders/77/")) {
      retrieveCalls.push(url)
      return new Promise<Response>((resolvePromise) => {
        pendingRetrieves.push({ url, resolve: resolvePromise })
      })
    }
    if (url.includes("actionable_staff=1")) {
      return new Promise<Response>((resolvePromise) => {
        pendingLists.push({ url, resolve: resolvePromise })
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const harness = mountNotifications()
  await harness.render()
  assert.equal(pendingLists.length, 1)
  assert.equal(harness.dispatchCountText(), "—")

  // Switch account on the same store while initial request is still in-flight.
  await act(async () => {
    loginAdmin({ id: 20, username: "sl_staff_2", token: "tok-sl-2", storeSlug: "shenglang" })
  })
  await flush()
  assert.equal(pendingLists.length, 2)

  // Resolve newer account first, then resolve older stale account response.
  await act(async () => {
    pendingLists[1].resolve(
      new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            list: [{ id: 88, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }],
            total: 4,
            staff_queue_needs_review: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    )
  })
  await flush()
  assert.equal(harness.dispatchCountText(), "4")
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "pending")
  assert.equal(retrieveCalls.length, 1)
  assert.equal(spy.shown.length, 1)

  await act(async () => {
    pendingLists[0].resolve(
      new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            list: [{ id: 11, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }],
            total: 99,
            staff_queue_needs_review: true,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    )
  })
  await flush()
  assert.equal(harness.dispatchCountText(), "4")
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "pending")
  assert.equal(retrieveCalls.length, 1)
  assert.equal(pendingLists.length, 2)

  // Also verify an in-flight order retrieve cannot show a notice after switching to another store.
  await act(async () => {
    toast.dismiss(spy.shown[0].id)
    const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
    ws?.triggerOpen()
    ws?.triggerMessage({
      type: "order_status_update",
      data: { id: 77, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
  })
  await flush()
  assert.equal(pendingRetrieves.length, 1)

  await act(async () => {
    loginAdmin({ id: 30, username: "pilot_staff", token: "tok-xa", storeSlug: "xinan" })
  })
  await flush()
  assert.equal(pendingLists.length, 3)

  await act(async () => {
    pendingLists[2].resolve(
      new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { list: [], total: 0, staff_queue_needs_review: false },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    )
    pendingRetrieves[0].resolve(
      new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { id: 77, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    )
  })
  await flush()
  assert.equal(harness.dispatchCountText(), "0")
  assert.equal(spy.shown.length, 1, "stale retrieve from previous store must not surface a toast")
})

test("realtime reconnect, coalesced events, dialog suppression, review/error states, and notice navigation stay intact", async () => {
  loginAdmin()
  const spy = setupToastSpy()
  let mode: "empty" | "review" | "error" | "pending" = "empty"
  const listCalls: string[] = []
  const retrieveIds: number[] = []

  globalThis.fetch = async (input) => {
    const url = String(input)
    const match = url.match(/\/admin\/orders\/(\d+)\//)
    if (match) {
      const id = Number(match[1])
      retrieveIds.push(id)
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { id, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("actionable_staff=1")) {
      listCalls.push(url)
      if (mode === "error") {
        return new Response(JSON.stringify({ code: 500, msg: "读取失败" }), { status: 500 })
      }
      if (mode === "review") {
        return new Response(
          JSON.stringify({
            code: 0,
            msg: "ok",
            data: { list: [], total: 0, staff_queue_needs_review: true },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        )
      }
      if (mode === "pending") {
        return new Response(
          JSON.stringify({
            code: 0,
            msg: "ok",
            data: {
              list: [{ id: 501, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }],
              total: 2,
              staff_queue_needs_review: false,
            },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        )
      }
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { list: [], total: 0, staff_queue_needs_review: false },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const harness = mountNotifications()
  await harness.render()
  assert.equal(listCalls.length, 1)
  assert.equal(harness.dispatchCountText(), "0")
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "idle")

  // Realtime connect + reconnect event triggers bounded reconcile.
  const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
  assert.ok(ws)
  mode = "review"
  await act(async () => {
    ws.triggerOpen()
    ws.triggerMessage({ type: "reconnected" })
  })
  await flush()
  assert.equal(listCalls.length, 2)
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "review")
  assert.match(harness.dispatchEntry()?.textContent || "", /待核对/)

  // Burst of order_status_update events coalesces to 1 notice toast & 1 retrieve.
  mode = "pending"
  await act(async () => {
    ws.triggerMessage({
      type: "order_status_update",
      data: { id: 501, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
    ws.triggerMessage({
      type: "order_status_update",
      data: { id: 502, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
    ws.triggerMessage({
      type: "order_status_update",
      data: { id: 503, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
  })
  await flush()
  assert.deepEqual(retrieveIds, [501])
  assert.equal(spy.shown.length, 1)
  assert.equal(spy.shown[0].actionLabel, "查看待派")

  // Notice action navigates to actionable staff orders.
  await act(async () => {
    spy.shown[0].onClick?.()
  })
  await flush()
  assert.equal(harness.getPath(), "/orders?actionable_staff=1")

  // Wait for the 500ms queue invalidation timer to settle once.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 560))
  })
  await flush()
  assert.equal(listCalls.length, 3)
  assert.equal(harness.dispatchCountText(), "2")

  // Dialog suppression: open dialog suppresses toast, closing dialog triggers deferred reconcile + notice.
  await act(async () => {
    toast.dismiss(spy.shown[0].id)
  })
  const dialog = doc.createElement("div")
  dialog.setAttribute("role", "dialog")
  dialog.setAttribute("data-state", "open")
  await act(async () => {
    doc.body.appendChild(dialog)
  })
  await flush()
  await act(async () => {
    ws.triggerMessage({
      type: "order_status_update",
      data: { id: 601, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" },
    })
  })
  await flush()
  assert.equal(spy.shown.length, 1, "dialog open must suppress dispatch notice toast")

  await act(async () => {
    dialog.style.display = "none"
    dialog.setAttribute("data-state", "closed")
    dialog.remove()
  })
  await flush()
  assert.equal(spy.shown.length, 2, "closing dialog must surface deferred dispatch notice")

  // Header button click also navigates to actionable staff orders.
  await harness.navigate("/dashboard")
  const entryBtn = harness.dispatchEntry()
  assert.ok(entryBtn)
  await act(async () => {
    entryBtn.dispatchEvent(new DomEvent("click", { bubbles: true }))
  })
  await flush()
  assert.equal(harness.getPath(), "/orders?actionable_staff=1")

  // Error state renders 待读取 and review state, and backoff schedules retry without spinning.
  mode = "error"
  await act(async () => {
    ws.triggerMessage({ type: "reconnected" })
  })
  await flush()
  assert.equal(harness.dispatchEntry()?.getAttribute("data-queue-state"), "review")
  assert.equal(harness.dispatchCountText(), "待读取")
})

test("createStaffDispatchNotice error backoff uses bounded exponential delays without tight-looping", async () => {
  const scheduled: Array<{ callback: () => void; delay: number }> = []
  let calls = 0
  let shouldFail = true
  const states: Array<{ status: string; count: number | null }> = []
  const controller = createStaffDispatchNotice({
    session: () => 1,
    allowed: () => true,
    retrieve: async () => ({ id: 1, dispatch_route: "STAFF", status: "PENDING", payment_status: "PAID" }),
    listPending: async () => {
      calls += 1
      if (shouldFail) throw new Error("network down")
      return { list: [], total: 0, staff_queue_needs_review: false }
    },
    queue: (status, count) => states.push({ status, count }),
    show: () => ({ close() {} }),
    open: () => {},
    schedule: (callback, delay) => {
      scheduled.push({ callback, delay })
      return scheduled.length as unknown as ReturnType<typeof setTimeout>
    },
    cancel: () => {},
  })

  await controller.reconcile()
  assert.equal(calls, 1)
  assert.deepEqual(scheduled.map((s) => s.delay), [3000])
  assert.deepEqual(states[states.length - 1], { status: "error", count: null })

  scheduled[0].callback()
  await settle()
  assert.equal(calls, 2)
  assert.deepEqual(scheduled.map((s) => s.delay), [3000, 6000])

  shouldFail = false
  scheduled[1].callback()
  await settle()
  assert.equal(calls, 3)
  assert.deepEqual(states[states.length - 1], { status: "ready", count: 0 })
  controller.reset()
})
