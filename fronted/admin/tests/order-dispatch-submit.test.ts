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
    hash: "#/orders",
    href: "http://admin.pilot.localhost/#/orders",
  },
})
Object.assign(fixture.window, { setTimeout, clearTimeout })

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const selectStubId = "\0test-dispatch-ui-select-stub"
const dialogStubId = "\0test-dispatch-ui-dialog-stub"
const popoverStubId = "\0test-dispatch-ui-popover-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-dispatch-ui-wrapper-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) {
      return selectStubId
    }
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) {
      return dialogStubId
    }
    if (source === "@/components/ui/popover" || source.endsWith("/components/ui/popover") || source.endsWith("/components/ui/popover.tsx")) {
      return popoverStubId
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
    if (id === popoverStubId) {
      return `
        import { cloneElement, createContext, createElement, isValidElement, useContext } from "react"
        const PopoverCtx = createContext(null)
        export function Popover({ open = false, onOpenChange, children }) {
          return createElement(PopoverCtx.Provider, { value: { open, onOpenChange } }, createElement("div", { "data-slot": "popover" }, children))
        }
        export function PopoverTrigger({ asChild, children }) {
          const ctx = useContext(PopoverCtx)
          if (asChild && isValidElement(children)) {
            return cloneElement(children, { onClick: () => ctx?.onOpenChange?.(!ctx?.open) })
          }
          return createElement("button", { type: "button", onClick: () => ctx?.onOpenChange?.(!ctx?.open) }, children)
        }
        export function PopoverContent({ children }) {
          const ctx = useContext(PopoverCtx)
          if (!ctx?.open) return null
          return createElement("div", { "data-slot": "popover-content" }, children)
        }
        export function PopoverAnchor({ children }) { return children }
        export function PopoverHeader({ children }) { return createElement("div", null, children) }
        export function PopoverTitle({ children }) { return createElement("div", null, children) }
        export function PopoverDescription({ children }) { return createElement("p", null, children) }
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
const dispatchMod = await server.ssrLoadModule("/src/pages/OrderDispatch.tsx")
const reviewsMod = await server.ssrLoadModule("/src/lib/reviews.ts")
const { toast } = await server.ssrLoadModule("sonner")

const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch
const originalToastSuccess = toast.success

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  toast.success = originalToastSuccess
  sharedMod.clearSession("admin")
})

function loginAdmin() {
  sharedMod.persistSession("admin", {
    store_slug: "shenglang",
    token: "tok-1",
    refresh: "ref-1",
    user: { id: 10, username: "admin1", role: "admin", permissions: ["order:view", "order:dispatch"] },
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

function findByAriaLabel(label: string): DomElement {
  const found = allElements(doc.body).find(
    (node) => node.tagName === "BUTTON" && node.getAttribute("aria-label") === label,
  )
  assert.ok(found, `missing button aria-label="${label}"`)
  return found
}

function findById(id: string): DomElement {
  const found = allElements(doc.body).find((node) => node.getAttribute("id") === id)
  assert.ok(found, `missing element #${id}`)
  return found
}

function definitionValue(label: string): string {
  const term = allElements(doc.body).find(
    (node) => node.tagName === "DT" && nodeText(node) === label,
  )
  assert.ok(term, `missing summary field "${label}"`)
  const container = term.parentNode
  assert.ok(container, `missing summary container for "${label}"`)
  const value = allElements(container).find((node) => node.tagName === "DD")
  assert.ok(value, `missing summary value for "${label}"`)
  return nodeText(value)
}

function findCheckbox(): DomElement {
  const found = allElements(doc.body).find(
    (node) =>
      node.tagName === "INPUT" &&
      ((node as unknown as { type?: string }).type === "checkbox" || node.getAttribute("type") === "checkbox"),
  )
  assert.ok(found, "missing review checkbox")
  return found
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
}

function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find((name) => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted element <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `missing React props for ${key}`)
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

async function submitDialogForm() {
  const form = allElements(doc.body).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(10)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "error", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

interface RecordedRequest {
  method: string
  url: string
  body: unknown
}

function installDispatchApi(options: {
  onDispatch?: (body: unknown, attempt: number) => Response | Promise<Response>
} = {}) {
  const requests: RecordedRequest[] = []
  let dispatchAttempt = 0
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push({ method, url, body: init?.body ?? null })
    if (method === "GET" && url.includes("/admin/options/users/")) {
      return jsonResponse({
        list: [{ id: 1, nickname: "老板甲", username: "boss1" }],
        total: 1,
        page: 1,
        page_size: 50,
      })
    }
    if (method === "GET" && url.includes("/admin/options/service-items/")) {
      return jsonResponse({
        list: [{ id: 2, name: "护航陪玩", service_type: "GAME", fulfillment_provider_count: 1 }],
        total: 1,
        page: 1,
        page_size: 50,
      })
    }
    if (method === "GET" && url.includes("/admin/orders/dispatch-quote/")) {
      return jsonResponse({
        amount: 100,
        original_amount: 120,
        boss_discount: 20,
        promo_discount: 0,
        commission_type: "RATE",
        commission_rate: 20,
        account_fields: { fields: ["game_nickname"] },
        coin_units_per_coin: 10,
        funding_selection_enabled: false,
        discount_selection_enabled: false,
        balance_sufficient: true,
      })
    }
    if (method === "POST" && url.includes("/admin/orders/dispatch/")) {
      dispatchAttempt += 1
      if (options.onDispatch) return options.onDispatch(init?.body ?? null, dispatchAttempt)
      return jsonResponse({ id: 501, customer: 1, service_item: 2, amount: 100 })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch
  return requests
}

async function chooseOption(label: string, optionText: string) {
  await click(findByAriaLabel(label))
  const option = allElements(doc.body).find(
    (node) => node.tagName === "BUTTON" && node.getAttribute("role") === "option" && nodeText(node).includes(optionText),
  )
  assert.ok(option, `missing option "${optionText}" for ${label}`)
  await click(option)
}

async function fillDispatchForm() {
  await chooseOption("下单老板", "老板甲")
  await chooseOption("服务套餐", "护航陪玩")
  await click(findButton("读取最新报价与抽成"))
  assert.ok(nodeText(doc.body).includes("本次扣款"), "quote should load before entering account details")
  await triggerChange(findById("field-dispatch-game_nickname"), { value: " 声浪老板 " })
  await triggerChange(findCheckbox(), { checked: true })
}

function dispatchPosts(requests: RecordedRequest[]) {
  return requests.filter(
    (request) => request.method === "POST" && request.url.includes("/api/admin/orders/dispatch/"),
  )
}

function seedPendingDispatch(payload: Record<string, unknown>) {
  const key = reviewsMod.storeReviewKey("/admin/orders/dispatch/")
  localStorage.setItem(`pilot:store:shenglang:pilot:fronted:admin:review:10:${key}`, JSON.stringify({
    key,
    description: "订单派单",
    path: "/admin/orders/dispatch/",
    startedAt: "2026-11-30T09:30:00.000Z",
    requestId: payload.client_request_id,
    originalPayload: payload,
    storeSlug: "shenglang",
  }))
}

test("first dispatch submit sends capture POST with the generated payload before state commit", async () => {
  loginAdmin()
  const requests = installDispatchApi()
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success
  let saved = 0
  let closed = 0

  await fixture.mount(
    createElement(dispatchMod.default, {
      onClose: () => {
        closed += 1
      },
      onSaved: () => {
        saved += 1
      },
    }),
    8,
  )
  await fillDispatchForm()

  const submit = findButton("确认扣款并派单")
  assert.equal(isDisabled(submit), false, "submit should be enabled after quote, nickname and review checkbox")
  await submitDialogForm()

  const posts = dispatchPosts(requests)
  assert.equal(posts.length, 1, "first click must send exactly one dispatch POST")
  const body = JSON.parse(String(posts[0].body)) as Record<string, unknown>
  assert.equal(body.customer_id, 1)
  assert.equal(body.service_id, 2)
  assert.equal(body.game_rounds, 1)
  assert.equal(body.expected_amount, 100)
  assert.equal(body.escort_mode, "SINGLE")
  assert.equal(body.provider_gender, "ANY")
  assert.equal(body.game_nickname, "声浪老板")
  assert.equal(body.game_region, "")
  assert.equal(body.game_uid, "")
  assert.equal(body.remark, "")
  assert.match(String(body.client_request_id), /^dispatch_[0-9a-f-]{36}$/)
  assert.equal("boss_confirmation" in body, false)
  assert.equal("coin_units_per_coin" in body, false)
  assert.deepEqual(toasts, ["已扣款，订单等待系统分配"])
  assert.equal(saved, 1)
  assert.equal(closed, 1)
  assert.deepEqual(reviewsMod.pendingReviews(), [], "successful capture should clear its pending review")
})

test("unknown dispatch result resumes only the original payload after failure and reopen", async () => {
  loginAdmin()
  const requests = installDispatchApi({
    onDispatch: (_body, attempt) => {
      if (attempt === 1) return jsonResponse({ errorCode: "INTERNAL_ERROR" }, 500)
      return jsonResponse({ id: 502, customer: 1, service_item: 2, amount: 100 })
    },
  })
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success

  const first = await fixture.mount(
    createElement(dispatchMod.default, { onClose: () => {}, onSaved: () => {} }),
    8,
  )
  await fillDispatchForm()
  await submitDialogForm()

  const firstPosts = dispatchPosts(requests)
  assert.equal(firstPosts.length, 1)
  const originalBody = JSON.parse(String(firstPosts[0].body)) as Record<string, unknown>
  assert.ok(nodeText(doc.body).includes("提交结果未确认"), "uncertain result must stay visible")
  const resume = findButton("核对原扣款请求")
  assert.equal(isDisabled(resume), false, "resume should stay enabled for the stored original request")
  await first.close()
  const requestsBeforeReopen = requests.length

  await fixture.mount(
    createElement(dispatchMod.default, { onClose: () => {}, onSaved: () => {} }),
    8,
  )
  assert.ok(nodeText(doc.body).includes("提交结果未确认"), "reopened dialog must restore the pending review")
  assert.equal(requests.length, requestsBeforeReopen, "reopening unknown result must not read options or quote")
  assert.equal(definitionValue("老板账号编号"), String(originalBody.customer_id))
  assert.equal(definitionValue("服务编号"), String(originalBody.service_id))
  assert.equal(definitionValue("购买数量"), String(originalBody.game_rounds))
  assert.equal(definitionValue("预计扣款"), "10 浪花")
  assert.equal(definitionValue("请求编号"), String(originalBody.client_request_id))
  const reopenedText = nodeText(doc.body)
  assert.equal(reopenedText.includes("老板、服务与接单安排"), false, "unknown state must hide the dispatch form")
  assert.equal(reopenedText.includes("读取最新报价与抽成"), false, "unknown state must hide quote loading")
  assert.equal(reopenedText.includes("选择老板和服务后，读取最新报价。"), false)
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "INPUT" && node.getAttribute("type") === "checkbox"),
    false,
    "unknown state must hide the review checkbox",
  )
  const reopenedResume = findButton("核对原扣款请求")
  assert.equal(isDisabled(reopenedResume), false)
  await submitDialogForm()

  const posts = dispatchPosts(requests)
  assert.equal(posts.length, 2, "resume must not create a new request")
  const resumedBody = JSON.parse(String(posts[1].body)) as Record<string, unknown>
  assert.deepEqual(resumedBody, originalBody, "resume must send the original payload with the same client_request_id")
  assert.deepEqual(toasts, ["已扣款，订单等待系统分配"])
  assert.deepEqual(reviewsMod.pendingReviews(), [], "successful resume should clear the pending review")
})

test("restored summary formats the expected amount with the original coin units and hides unknown values", async () => {
  loginAdmin()
  const requestId = "dispatch_11111111-1111-4111-8111-111111111111"
  seedPendingDispatch({
    client_request_id: requestId,
    customer_id: 7,
    service_id: 9,
    game_rounds: 2,
    expected_amount: 1200,
    coin_units_per_coin: 100,
    remark: "不应显示的备注",
    boss_confirmation: "不应显示的确认记录",
  })
  const requests = installDispatchApi()
  await fixture.mount(
    createElement(dispatchMod.default, { onClose: () => {}, onSaved: () => {} }),
    8,
  )

  assert.equal(requests.length, 0, "unknown state must not read options or quote")
  assert.ok(nodeText(doc.body).includes("提交结果未确认"))
  assert.equal(definitionValue("老板账号编号"), "7")
  assert.equal(definitionValue("服务编号"), "9")
  assert.equal(definitionValue("购买数量"), "2")
  assert.equal(definitionValue("预计扣款"), "12 浪花")
  assert.equal(definitionValue("请求编号"), requestId)
  assert.equal(nodeText(doc.body).includes("不应显示"), false, "summary must not expose remarks or confirmations")
  assert.equal(isDisabled(findButton("核对原扣款请求")), false)

  await fixture.cleanup()
  loginAdmin()
  seedPendingDispatch({ client_request_id: requestId, customer_id: 7, service_id: 9, game_rounds: 2, expected_amount: "未知" })
  await fixture.mount(
    createElement(dispatchMod.default, { onClose: () => {}, onSaved: () => {} }),
    8,
  )
  assert.equal(definitionValue("预计扣款"), "—", "unknown expected amount must not be rendered as zero")
})
