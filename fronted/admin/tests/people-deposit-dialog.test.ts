import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { createServer, type Plugin } from "vite"
import { createDomFixture, DomElement, DomEvent, DomNode } from "../../shared/tests/dom-fixture.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/escorts",
    href: "http://admin.pilot.localhost/#/escorts",
  },
})

// Minimal test-only native <select> options shim so ReactDOM's updateOptions can render Pagination's <select>.
const originalOptionsDescriptor = Object.getOwnPropertyDescriptor(DomElement.prototype, "options")
function collectOptions(node: DomNode, out: DomElement[] = []): DomElement[] {
  for (const child of node.childNodes) {
    if (child instanceof DomElement) {
      if (child.tagName === "OPTION") out.push(child)
      collectOptions(child, out)
    }
  }
  return out
}
Object.defineProperty(DomElement.prototype, "options", {
  configurable: true,
  get(this: DomElement) {
    return collectOptions(this)
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const selectStubId = "\0test-ui-select-stub"
const dialogStubId = "\0test-ui-dialog-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-ui-wrapper-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) {
      return selectStubId
    }
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) {
      return dialogStubId
    }
    return null
  },
  load(id) {
    if (id === selectStubId) {
      return `
        import { createElement } from "react"
        export function Select({ children }) { return createElement("div", { "data-slot": "select" }, children) }
        export function SelectGroup({ children }) { return createElement("div", { "data-slot": "select-group" }, children) }
        export function SelectValue({ placeholder }) { return createElement("span", { "data-slot": "select-value" }, placeholder || "") }
        export function SelectTrigger({ children, ...props }) { return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children) }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectLabel({ children }) { return createElement("div", { "data-slot": "select-label" }, children) }
        export function SelectItem({ children, value }) { return createElement("div", { "data-slot": "select-item", "data-value": value }, children) }
        export function SelectSeparator() { return null }
        export function SelectScrollUpButton() { return null }
        export function SelectScrollDownButton() { return null }
      `
    }
    if (id === dialogStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const DialogCtx = createContext(null)
        export function Dialog({ open = false, onOpenChange, children }) {
          if (!open) return null
          return createElement(DialogCtx.Provider, { value: { onOpenChange } }, createElement("div", { "data-slot": "dialog" }, children))
        }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children, showCloseButton = true, closeDisabled = false }) {
          const ctx = useContext(DialogCtx)
          return createElement(
            "div",
            { "data-slot": "dialog-content", role: "dialog" },
            children,
            showCloseButton
              ? createElement("button", {
                  type: "button",
                  "aria-label": "关闭弹窗",
                  disabled: closeDisabled,
                  onClick: () => ctx?.onOpenChange?.(false),
                }, "关闭弹窗")
              : null,
          )
        }
        export function DialogHeader({ children }) { return createElement("div", { "data-slot": "dialog-header" }, children) }
        export function DialogFooter({ children }) { return createElement("div", { "data-slot": "dialog-footer" }, children) }
        export function DialogTitle({ children }) { return createElement("h2", { "data-slot": "dialog-title" }, children) }
        export function DialogDescription({ children }) { return createElement("p", { "data-slot": "dialog-description" }, children) }
      `
    }
    return null
  },
}

const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  plugins: [uiWrapperStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router", "sonner"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const peopleMod = await server.ssrLoadModule("/src/pages/People.tsx")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { toast } = await server.ssrLoadModule("sonner")

const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch
const originalToastSuccess = toast.success

after(async () => {
  await server.close()
  await fixture.teardown()
  if (originalOptionsDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "options")
  else Object.defineProperty(DomElement.prototype, "options", originalOptionsDescriptor)
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  toast.success = originalToastSuccess
  sharedMod.clearSession("admin")
})

function loginAdmin(permissions: string[]) {
  sharedMod.persistSession("admin", {
    store_slug: "shenglang",
    token: "tok-1",
    refresh: "ref-1",
    user: { id: 10, username: "admin1", role: "admin", permissions },
  })
}

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function nodeText(node: DomNode): string {
  return node.textContent.trim()
}

function findButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.tagName === "BUTTON" && nodeText(node).includes(label),
  )
  assert.ok(found, `missing button containing "${label}"\n${nodeText(root)}`)
  return found
}

function findOptionalButton(label: string, root: DomNode = doc.body): DomElement | undefined {
  return allElements(root).find(
    (node) => node.tagName === "BUTTON" && nodeText(node).includes(label),
  )
}

function findById(id: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.getAttribute("id") === id || (node as unknown as { id?: string }).id === id,
  )
  assert.ok(found, `missing element #${id}`)
  return found
}

function findCheckbox(root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) =>
      node.tagName === "INPUT" &&
      ((node as unknown as { type?: string }).type === "checkbox" || node.getAttribute("type") === "checkbox"),
  )
  assert.ok(found, "missing confirmation checkbox")
  return found
}

function findDialogForm(root: DomNode = doc.body): DomElement {
  const dialog = allElements(root).find((node) => node.getAttribute("data-slot") === "dialog-content")
  assert.ok(dialog, "missing open dialog content")
  const form = allElements(dialog).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
  return form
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
    await settle()
  })
  await flush(8)
}

async function triggerChange(node: DomElement, target: Record<string, unknown>) {
  const props = reactProps(node)
  assert.equal(typeof props.onChange, "function", `missing onChange on <${node.tagName}>`)
  await act(async () => {
    ;(props.onChange as (event: { target: Record<string, unknown> }) => void)({ target })
    await settle()
  })
  await flush(4)
}

async function submitDialogForm(root: DomNode = doc.body) {
  const form = findDialogForm(root)
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(8)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "error", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

function makeEscort(overrides: Record<string, unknown> = {}) {
  return {
    id: 42,
    escort_no: "E0042",
    username: "escort42",
    display_name: "声浪小鹿",
    gender: "FEMALE",
    gender_display: "女陪",
    level_name: "金牌",
    status: "AVAILABLE",
    is_verified: true,
    has_paid_deposit: true,
    deposit_paid: 5000,
    deposit_required: 20000,
    effective_deposit_required: 20000,
    deposit_mode: "CASH",
    game_category_names: ["无畏契约"],
    service_item_names: ["护航"],
    qualifications: [],
    pass_tier_display: "无通行证",
    active_pass_tier: null,
    rating_avg: 5.0,
    completed_order_count: 12,
    ...overrides,
  }
}

interface RecordedRequest {
  method: string
  url: string
  body: unknown
}

function installEscortApiMock(options: {
  escort?: Record<string, unknown>
  topupHistory?: Array<Record<string, unknown>>
  onPostTopup?: (body: unknown, attempt: number) => Promise<Response> | Response
} = {}) {
  const requests: RecordedRequest[] = []
  let postAttempt = 0
  const escort = options.escort ?? makeEscort()
  const topupHistory = options.topupHistory ?? [
    {
      id: 901,
      kind: "ADMIN_TOPUP",
      kind_label: "后台线下补差",
      amount: 5000,
      paid_before: 0,
      paid_after: 5000,
      target_snapshot: 20000,
      reason: "首笔现金押金",
      reference: "POS-0001",
      created_at: "2026-12-10T10:00:00+08:00",
      operator_name: "声浪超管",
      registration_id: null,
      proof_image_url: null,
    },
  ]

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push({ method, url, body: init?.body ?? null })

    if (method === "GET" && url.includes(`/admin/escorts/${escort.id}/deposit-topups/`)) {
      return jsonResponse(topupHistory)
    }
    if (method === "POST" && url.includes(`/admin/escorts/${escort.id}/deposit-topups/`)) {
      postAttempt += 1
      if (options.onPostTopup) {
        return options.onPostTopup(init?.body ?? null, postAttempt)
      }
      return jsonResponse({ id: 902, amount: 15000 })
    }
    if (method === "GET" && url.includes(`/admin/escorts/${escort.id}/`)) {
      return jsonResponse(escort)
    }
    if (method === "GET" && url.includes("/admin/escorts/")) {
      return jsonResponse({ list: [escort], total: 1, page: 1, page_size: 10, coin_units_per_coin: 10 })
    }
    if (method === "GET" && url.includes("/admin/qualification-options/")) {
      return jsonResponse({ kinds: [], platforms: [], security_levels: [], scopes: [] })
    }
    if (method === "GET" && url.includes("/admin/game-categories/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (method === "GET" && url.includes("/admin/users/")) {
      return jsonResponse({
        list: [{ id: 1, username: "boss1", nickname: "老板甲", is_active: true, can_login: true }],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  return {
    requests,
    historyGets: () => requests.filter((req) => req.method === "GET" && req.url.includes("/deposit-topups/")),
    writes: () => requests.filter((req) => !["GET", "HEAD", "OPTIONS"].includes(req.method)),
  }
}

test("authorized role: clicking 线下押金补差 in EscortDetail opens CashDepositTopup, loads bounded history GET, and closing performs zero writes", async () => {
  loginAdmin(["escort:view", "escort:deposit_topup"])
  const api = installEscortApiMock()

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/escorts"] }, createElement(peopleMod.EscortsPage)),
    8,
  )

  await click(findButton("查看档案"))
  assert.ok(nodeText(doc.body).includes("陪玩档案详情"))

  const topupBtn = findButton("线下押金补差")
  assert.equal(topupBtn.hasAttribute("disabled"), false)

  await click(topupBtn)

  const bodyText = nodeText(doc.body)
  assert.ok(bodyText.includes("登记线下现金押金补差"), "CashDepositTopup dialog must open under EscortsPage")
  assert.ok(!bodyText.includes("核对接单资格、资料与资金快照"), "EscortDetail dialog closes when switching to deposit-topup")
  assert.ok(bodyText.includes("当前已缴 ¥50.00，目标 ¥200.00"))
  assert.ok(bodyText.includes("后台线下补差 · ¥50.00"))
  assert.ok(bodyText.includes("首笔现金押金 · 凭据 POS-0001"))

  assert.equal(api.historyGets().length, 1, "must issue exactly one bounded history GET for the escort")
  assert.equal(api.writes().length, 0, "opening dialog must perform zero write requests")

  await click(findButton("返回"))
  assert.ok(!nodeText(doc.body).includes("登记线下现金押金补差"), "dialog should close cleanly on 返回")
  assert.equal(api.writes().length, 0, "closing without submitting must perform zero write requests")
})

test("view-only role and non-CASH mode keep 线下押金补差 hidden with zero deposit-topup requests", async () => {
  loginAdmin(["escort:view"])
  const viewOnlyApi = installEscortApiMock({ escort: makeEscort({ deposit_mode: "CASH" }) })

  const mount1 = await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/escorts"] }, createElement(peopleMod.EscortsPage)),
    8,
  )
  await click(findButton("查看档案"))
  assert.ok(nodeText(doc.body).includes("陪玩档案详情"))
  assert.equal(findOptionalButton("线下押金补差"), undefined, "view-only role must not see deposit topup button")
  assert.ok(!nodeText(doc.body).includes("登记线下现金押金补差"))
  assert.equal(viewOnlyApi.historyGets().length, 0)
  assert.equal(viewOnlyApi.writes().length, 0)
  await mount1.close()

  // Even with escort:deposit_topup permission, EARNINGS mode must remain gated out.
  loginAdmin(["escort:view", "escort:deposit_topup"])
  const earningsApi = installEscortApiMock({ escort: makeEscort({ deposit_mode: "EARNINGS" }) })
  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/escorts"] }, createElement(peopleMod.EscortsPage)),
    8,
  )
  await click(findButton("查看档案"))
  assert.equal(findOptionalButton("线下押金补差"), undefined, "EARNINGS deposit_mode must not show cash deposit topup button")
  assert.equal(earningsApi.historyGets().length, 0)
  assert.equal(earningsApi.writes().length, 0)
})

test("submission contract: enforces receipt/confirmation gates, submits multipart FormData with client_request_id, and locks uncertain 5xx results", async () => {
  loginAdmin(["escort:view", "escort:deposit_topup"])
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success

  // Part A: successful multipart submission with proof_image File + client_request_id
  const successApi = installEscortApiMock()
  const mount1 = await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/escorts"] }, createElement(peopleMod.EscortsPage)),
    8,
  )
  await click(findButton("查看档案"))
  await click(findButton("线下押金补差"))

  const submitBtn = findButton("确认")
  assert.equal(submitBtn.hasAttribute("disabled"), true, "submit must stay disabled before fields & confirmation")

  await triggerChange(findById("cash-deposit-amount"), { value: "150.00" })
  await triggerChange(findById("cash-deposit-reason"), { value: "  线下补齐现金押金  " })
  assert.equal(submitBtn.hasAttribute("disabled"), true, "must remain disabled without reference or proof image")

  const proofFile = new File(["png-bytes"], "receipt.png", { type: "image/png" })
  await triggerChange(findById("cash-deposit-proof"), { files: [proofFile] })
  assert.equal(submitBtn.hasAttribute("disabled"), true, "must remain disabled before confirmation checkbox")

  await triggerChange(findCheckbox(), { checked: true })
  assert.equal(submitBtn.hasAttribute("disabled"), false, "submit unlocks once amount, reason, proof, and confirmation are valid")

  await submitDialogForm()

  assert.equal(successApi.writes().length, 1)
  const submitted = successApi.writes()[0]
  assert.ok(submitted, "expected one recorded deposit-topup write request")
  assert.equal(submitted.method, "POST")
  assert.ok(submitted.url.endsWith("/admin/escorts/42/deposit-topups/"))
  assert.ok(submitted.body instanceof FormData, "submission payload must be multipart FormData")
  const formData = submitted.body as FormData
  assert.equal(formData.get("amount"), "15000")
  assert.equal(formData.get("reason"), "线下补齐现金押金")
  assert.equal(formData.get("reference"), "")
  const reqId = String(formData.get("client_request_id") || "")
  assert.match(reqId, /^cash-deposit_[0-9a-f-]{36}$/)
  assert.equal(formData.get("proof_image"), proofFile)
  assert.deepEqual(toasts, ["押金补差已登记"])
  await mount1.close()

  // Part B: 400 keeps dialog editable and reuses client_request_id; 500 marks result uncertain and blocks duplicate submit
  const capturedIds: string[] = []
  const errorApi = installEscortApiMock({
    onPostTopup: (body, attempt) => {
      assert.ok(body instanceof FormData)
      capturedIds.push(String((body as FormData).get("client_request_id") || ""))
      if (attempt === 1) {
        return new Response(JSON.stringify({ code: 400, msg: "凭据编号待补全" }), {
          status: 400,
          headers: { "content-type": "application/json" },
        })
      }
      return new Response(JSON.stringify({ code: 500, msg: "服务器繁忙" }), {
        status: 500,
        headers: { "content-type": "application/json" },
      })
    },
  })

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/escorts"] }, createElement(peopleMod.EscortsPage)),
    8,
  )
  await click(findButton("查看档案"))
  await click(findButton("线下押金补差"))

  await triggerChange(findById("cash-deposit-amount"), { value: "50.00" })
  await triggerChange(findById("cash-deposit-reference"), { value: "POS-20261211-02" })
  await triggerChange(findById("cash-deposit-reason"), { value: "线下补差" })
  await triggerChange(findCheckbox(), { checked: true })

  // Attempt 1 -> HTTP 400 (definite failure: keeps same client_request_id, does not lock as unknown)
  await submitDialogForm()
  assert.equal(errorApi.writes().length, 1)
  assert.ok(!nodeText(doc.body).includes("登记结果未确认"))
  assert.equal(findButton("确认").hasAttribute("disabled"), false)

  // Attempt 2 -> HTTP 500 (uncertain outcome: reuses same client_request_id, then locks submit)
  await submitDialogForm()
  assert.equal(errorApi.writes().length, 2)
  assert.equal(capturedIds[0], capturedIds[1], "retry in same dialog session must reuse identical client_request_id")
  assert.ok(
    nodeText(doc.body).includes("登记结果未确认，请关闭后重新查看补差记录，避免重复登记。"),
    "5xx error must display uncertain-result warning",
  )
  assert.equal(findButton("确认").hasAttribute("disabled"), true, "submit must lock after uncertain 5xx result")
})

test("UsersPage negative control: UsersPage does not expose or mount cash deposit topup", async () => {
  loginAdmin(["user:view", "user:edit", "escort:deposit_topup"])
  const api = installEscortApiMock()

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/users"] }, createElement(peopleMod.UsersPage)),
    8,
  )

  assert.equal(findOptionalButton("线下押金补差"), undefined)
  assert.ok(!nodeText(doc.body).includes("登记线下现金押金补差"))
  assert.equal(api.historyGets().length, 0)
  assert.equal(api.writes().length, 0)
})
