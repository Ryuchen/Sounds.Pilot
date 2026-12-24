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
    hash: "#/broadcasts",
    href: "http://admin.pilot.localhost/#/broadcasts",
  },
})
Object.assign(fixture.window, { setTimeout, clearTimeout })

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
const selectStubId = "\0test-feed-ui-select-stub"
const dialogStubId = "\0test-feed-ui-dialog-stub"
const popoverStubId = "\0test-feed-ui-popover-stub"
const switchStubId = "\0test-feed-ui-switch-stub"
const alertDialogStubId = "\0test-feed-ui-alert-dialog-stub"

const uiStubPlugin: Plugin = {
  name: "test-provider-feed-moderation-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) return selectStubId
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) return dialogStubId
    if (source === "@/components/ui/popover" || source.endsWith("/components/ui/popover") || source.endsWith("/components/ui/popover.tsx")) return popoverStubId
    if (source === "@/components/ui/switch" || source.endsWith("/components/ui/switch") || source.endsWith("/components/ui/switch.tsx")) return switchStubId
    if (source === "@/components/ui/alert-dialog" || source.endsWith("/components/ui/alert-dialog") || source.endsWith("/components/ui/alert-dialog.tsx")) return alertDialogStubId
    return null
  },
  load(id) {
    if (id === selectStubId) {
      return `import { createElement } from "react"
        export function Select({ children }) { return createElement("div", { "data-slot": "select" }, children) }
        export function SelectGroup({ children }) { return createElement("div", null, children) }
        export function SelectValue({ placeholder }) { return createElement("span", null, placeholder || "") }
        export function SelectTrigger({ children, ...props }) { return createElement("button", { type: "button", ...props }, children) }
        export function SelectContent({ children }) { return createElement("div", null, children) }
        export function SelectLabel({ children }) { return createElement("div", null, children) }
        export function SelectItem({ children, value }) { return createElement("div", { "data-value": value }, children) }
        export function SelectSeparator() { return null }
        export function SelectScrollUpButton() { return null }
        export function SelectScrollDownButton() { return null }`
    }
    if (id === dialogStubId) {
      return `import { createContext, createElement, useContext } from "react"
        const Ctx = createContext(null)
        export function Dialog({ open = false, onOpenChange, children }) {
          if (!open) return null
          return createElement(Ctx.Provider, { value: { onOpenChange } }, createElement("div", { "data-slot": "dialog" }, children))
        }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children, showCloseButton = true, closeDisabled = false }) {
          const ctx = useContext(Ctx)
          return createElement("div", { "data-slot": "dialog-content", role: "dialog" }, children,
            showCloseButton ? createElement("button", { type: "button", "aria-label": "关闭弹窗", disabled: closeDisabled,
              onClick: () => ctx?.onOpenChange?.(false) }, "关闭弹窗") : null)
        }
        export function DialogHeader({ children }) { return createElement("div", { "data-slot": "dialog-header" }, children) }
        export function DialogFooter({ children }) { return createElement("div", { "data-slot": "dialog-footer" }, children) }
        export function DialogTitle({ children }) { return createElement("h2", { "data-slot": "dialog-title" }, children) }
        export function DialogDescription({ children }) { return createElement("p", { "data-slot": "dialog-description" }, children) }`
    }
    if (id === popoverStubId) {
      return `import { cloneElement, createContext, createElement, isValidElement, useContext } from "react"
        const Ctx = createContext(null)
        export function Popover({ open = false, onOpenChange, children }) {
          return createElement(Ctx.Provider, { value: { open, onOpenChange } }, createElement("div", { "data-slot": "popover" }, children))
        }
        export function PopoverTrigger({ asChild, children }) {
          const ctx = useContext(Ctx)
          if (asChild && isValidElement(children)) return cloneElement(children, { onClick: () => ctx?.onOpenChange?.(!ctx?.open) })
          return createElement("button", { type: "button", onClick: () => ctx?.onOpenChange?.(!ctx?.open) }, children)
        }
        export function PopoverContent({ children }) { const ctx = useContext(Ctx); return ctx?.open ? createElement("div", { "data-slot": "popover-content" }, children) : null }
        export function PopoverAnchor({ children }) { return children }
        export function PopoverHeader({ children }) { return createElement("div", null, children) }
        export function PopoverTitle({ children }) { return createElement("div", null, children) }
        export function PopoverDescription({ children }) { return createElement("p", null, children) }`
    }
    if (id === switchStubId) {
      return `import { createElement } from "react"
        export function Switch({ id, name, checked = false, disabled = false, onCheckedChange, "aria-label": ariaLabel }) {
          return createElement("button", { id, name, type: "button", role: "switch", "aria-label": ariaLabel || name,
            "aria-checked": Boolean(checked), disabled, onClick: () => { if (!disabled) onCheckedChange?.(!checked) } })
        }`
    }
    if (id === alertDialogStubId) {
      return `import { createContext, createElement, useContext } from "react"
        const Ctx = createContext(null)
        export function AlertDialog({ open = false, onOpenChange, children }) {
          if (!open) return null
          return createElement(Ctx.Provider, { value: { onOpenChange } }, createElement("div", { "data-slot": "alert-dialog" }, children))
        }
        export function AlertDialogTrigger({ children }) { return children }
        export function AlertDialogPortal({ children }) { return children }
        export function AlertDialogOverlay() { return null }
        export function AlertDialogContent({ children }) { return createElement("div", { "data-slot": "alert-dialog-content", role: "alertdialog" }, children) }
        export function AlertDialogHeader({ children }) { return createElement("div", { "data-slot": "alert-dialog-header" }, children) }
        export function AlertDialogFooter({ children }) { return createElement("div", { "data-slot": "alert-dialog-footer" }, children) }
        export function AlertDialogMedia({ children }) { return createElement("div", { "data-slot": "alert-dialog-media" }, children) }
        export function AlertDialogTitle({ children }) { return createElement("h2", { "data-slot": "alert-dialog-title" }, children) }
        export function AlertDialogDescription({ children }) { return createElement("p", { "data-slot": "alert-dialog-description" }, children) }
        export function AlertDialogAction({ children, onClick, ...props }) {
          const ctx = useContext(Ctx)
          return createElement("button", { type: "button", ...props, onClick: (event) => { onClick?.(event); ctx?.onOpenChange?.(false) } }, children)
        }
        export function AlertDialogCancel({ children, onClick, ...props }) {
          const ctx = useContext(Ctx)
          return createElement("button", { type: "button", ...props, onClick: (event) => { onClick?.(event); ctx?.onOpenChange?.(false) } }, children)
        }`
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
  ssr: { noExternal: ["@pilot/shared", "react-router", "sonner"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const moderationMod = await server.ssrLoadModule("/src/components/ProviderFeedModeration.tsx")
const { MemoryRouter } = await server.ssrLoadModule("react-router")

const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
  if (originalOptionsDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "options")
  else Object.defineProperty(DomElement.prototype, "options", originalOptionsDescriptor)
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  sharedMod.clearSession("admin")
})

function loginAdmin({
  id = 10,
  username = "admin1",
  storeSlug = "shenglang",
  permissions = [],
  roles,
}: {
  id?: number
  username?: string
  storeSlug?: string
  permissions?: string[]
  roles?: Array<{ code?: string }>
} = {}) {
  const user: Record<string, unknown> = { id, username, role: "admin", permissions }
  if (roles !== undefined) user.roles = roles
  sharedMod.persistSession("admin", {
    store_slug: storeSlug,
    token: `tok-${id}`,
    refresh: `ref-${id}`,
    user,
  })
}

function renderModeration() {
  return createElement(MemoryRouter, { initialEntries: ["/broadcasts"] }, createElement(moderationMod.ProviderFeedModeration))
}

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function nodeText(node: DomNode): string {
  return node.textContent.trim()
}

function findExactButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => node.tagName === "BUTTON" && nodeText(node) === label)
  assert.ok(found, `missing exact button "${label}"\n${nodeText(root)}`)
  return found
}

function findOptionalExactButton(label: string, root: DomNode = doc.body): DomElement | undefined {
  return allElements(root).find((node) => node.tagName === "BUTTON" && nodeText(node) === label)
}

function findById(id: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => node.getAttribute("id") === id)
  assert.ok(found, `missing element #${id}`)
  return found
}

function findDialog(): DomElement {
  const found = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")
  assert.ok(found, `missing dialog\n${nodeText(doc.body)}`)
  return found
}

function findOptionalDialog(): DomElement | undefined {
  return allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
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
  await flush(6)
}

async function submitForm(form: DomElement) {
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(8)
}

async function submitDialogForm(dialog: DomNode = doc.body) {
  const form = allElements(dialog).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
  await submitForm(form)
}

function jsonResponse(data: unknown, status = 200, msg = status < 400 ? "ok" : "error") {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg, data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

function requestBody(init?: RequestInit): Record<string, unknown> | null {
  if (!init?.body || typeof init.body !== "string") return null
  return JSON.parse(init.body) as Record<string, unknown>
}

function storageDump(): string {
  const storage = fixture.localStorage
  if (!storage) return ""
  const entries: string[] = []
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index)
    if (key) entries.push(`${key}=${storage.getItem(key) ?? ""}`)
  }
  return entries.join("\n")
}

test("queue selection, compact header, table empty state, and role-based grant form visibility", async () => {
  let failList = false
  const requests: string[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push(`${method} ${url}`)
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      if (failList) return jsonResponse(null, 500, "读取失败")
      return jsonResponse({ list: [{ id: 4, text: "审核正文", draft_version: 2 }], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/publications/")) {
      return jsonResponse({ list: [], next_before_id: null })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  const mount = await fixture.mount(renderModeration(), 8)
  const header = allElements(doc.body).find((node) => node.tagName === "HEADER")
  assert.ok(header, "feed moderation must render a compact header")
  assert.ok(nodeText(header).includes("陪玩动态"))
  assert.equal(nodeText(header).includes("刷新"), true)
  const reviewButton = findExactButton("动态审核", header)
  const publicationButton = findExactButton("已发布动态", header)
  assert.equal(reviewButton.getAttribute("aria-pressed"), "true")
  assert.equal(reviewButton.getAttribute("data-variant"), "secondary")
  assert.equal(publicationButton.getAttribute("aria-pressed"), "false")
  assert.equal(publicationButton.getAttribute("data-variant"), "ghost")
  assert.ok(allElements(doc.body).some((node) => node.tagName === "TABLE"), "feed list must render a table")
  assert.ok(nodeText(doc.body).includes("审核正文"))
  assert.equal(nodeText(doc.body).includes("管理员工授权"), false, "reviewer without super_admin role must not see grant management")
  assert.equal(allElements(doc.body).some((node) => node.getAttribute("data-slot") === "card"), false, "outer card wrapper must be removed")

  await click(publicationButton)
  assert.equal(publicationButton.getAttribute("aria-pressed"), "true")
  assert.equal(publicationButton.getAttribute("data-variant"), "secondary")
  assert.equal(reviewButton.getAttribute("aria-pressed"), "false")
  assert.ok(nodeText(doc.body).includes("本页暂无已发布动态记录"))
  assert.ok(requests.some((line) => line.includes("/api/admin/provider-feed/publications/")))
  await mount.close()

  failList = true
  loginAdmin({ roles: undefined })
  const uncertainMount = await fixture.mount(renderModeration(), 8)
  assert.ok(nodeText(doc.body).includes("读取失败"))
  assert.equal(nodeText(doc.body).includes("管理员工授权"), true, "unknown role information must keep grant lookup available")
  failList = false
  await click(findExactButton("重试"))
  assert.ok(nodeText(doc.body).includes("审核正文"), "retry must reload the queue")
  await uncertainMount.close()

  loginAdmin({ roles: [{ code: "super_admin" }] })
  await fixture.mount(renderModeration(), 8)
  assert.equal(nodeText(doc.body).includes("管理员工授权"), true)
})

test("grant lookup validates staff ID, confirms real account/type/version, and keeps same-account receipt", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  const requests: string[] = []
  let grant4Active = false
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push(`${method} ${url}`)
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/grants/4/")) {
      return jsonResponse({ account_id: 4, account_no: "PILOT000004", version: grant4Active ? 2 : 1, is_active: grant4Active })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluation-grants/4/")) {
      return jsonResponse({ account_id: 4, account_no: "PILOT000004", version: 3, is_active: true })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/grants/4/grant/")) {
      writes.push({ url, body: requestBody(init) })
      grant4Active = true
      return jsonResponse({ account_id: 4, account_no: "PILOT000004", version: 2, is_active: true })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "super_admin" }] })
  await fixture.mount(renderModeration(), 8)
  const input = findById("provider-feed-grant-account")
  const form = findById("provider-feed-grant-form")
  const checkButton = findExactButton("核对授权")
  assert.equal(isDisabled(checkButton), true)

  await triggerChange(input, { value: "0" })
  assert.equal(isDisabled(findExactButton("核对授权")), true, "invalid staff ID must keep lookup disabled")
  assert.ok(nodeText(doc.body).includes("请输入有效的正整数员工 ID。"))
  await triggerChange(input, { value: "99999999999999999999" })
  assert.equal(isDisabled(findExactButton("核对授权")), true, "out-of-range staff ID must keep lookup disabled")
  assert.equal(requests.some((line) => line.includes("/provider-feed/grants/")), false)

  await triggerChange(input, { value: "4" })
  assert.equal(isDisabled(findExactButton("核对授权")), false)
  await submitForm(form)
  assert.equal(requests.some((line) => line.includes("/api/admin/provider-feed/grants/4/")), true)
  assert.ok(nodeText(doc.body).includes("动态审核、发布和下架"))
  assert.ok(nodeText(doc.body).includes("PILOT000004"))
  assert.ok(nodeText(doc.body).includes("ID 4"))
  assert.ok(nodeText(doc.body).includes("授权版本 1"))

  await click(findExactButton("授予权限"))
  let dialog = findDialog()
  const dialogText = nodeText(dialog)
  assert.ok(dialogText.includes("员工账号"))
  assert.ok(dialogText.includes("PILOT000004"))
  assert.ok(dialogText.includes("员工 ID"))
  assert.ok(dialogText.includes("4"))
  assert.ok(dialogText.includes("动态审核、发布和下架"))
  assert.ok(dialogText.includes("授权版本"))
  assert.ok(dialogText.includes("1"))
  assert.equal(dialogText.includes("请核对记录 #"), false)
  await submitDialogForm(dialog)
  assert.equal(writes.length, 1)
  assert.equal(writes[0]?.body?.expected_version, 1)
  const clientRequestId = String(writes[0]?.body?.client_request_id ?? "")
  assert.match(clientRequestId, /^feed_/)
  assert.equal(findOptionalDialog(), undefined)
  assert.ok(nodeText(doc.body).includes("操作回执（成功）"))
  assert.ok(nodeText(doc.body).includes(clientRequestId))
  assert.ok(nodeText(doc.body).includes("授权版本 2"))
  assert.ok(nodeText(doc.body).includes("已授权"))

  // 切换账号后旧授权结果不可用于当前账号。
  await triggerChange(findById("provider-feed-grant-account"), { value: "5" })
  assert.equal(findOptionalExactButton("撤销授权"), undefined)
  assert.equal(findOptionalExactButton("授予权限"), undefined)
  await triggerChange(findById("provider-feed-grant-account"), { value: "4" })
  await submitForm(findById("provider-feed-grant-form"))
  await click(findExactButton("撤销授权"))
  dialog = findDialog()
  assert.ok(nodeText(dialog).includes("动态审核、发布和下架"))
  await triggerChange(findById("provider-feed-grant-queue"), { value: "evaluation-grants" })
  assert.equal(findOptionalDialog(), undefined, "changing grant category must discard stale prepared dialog")
  assert.equal(writes.length, 1, "discarded stale dialog must not write")

  await triggerChange(findById("provider-feed-grant-account"), { value: "4" })
  await submitForm(findById("provider-feed-grant-form"))
  assert.ok(nodeText(doc.body).includes("评价审核和下架"))
  assert.ok(nodeText(doc.body).includes("授权版本 3"))
  await click(findExactButton("撤销授权"))
  dialog = findDialog()
  assert.ok(nodeText(dialog).includes("评价审核和下架"))
  assert.ok(nodeText(dialog).includes("PILOT000004"))
})

test("stale grant lookup response cannot populate a newer account", async () => {
  let releaseOldGrant: ((response: Response) => void) | undefined
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/grants/7/")) {
      return await new Promise<Response>((resolveFetch) => { releaseOldGrant = resolveFetch })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/grants/4/")) {
      return jsonResponse({ account_id: 4, account_no: "PILOT000004", version: 1, is_active: false })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "super_admin" }] })
  await fixture.mount(renderModeration(), 8)
  const input = findById("provider-feed-grant-account")
  await triggerChange(input, { value: "7" })
  await submitForm(findById("provider-feed-grant-form"))
  assert.ok(releaseOldGrant, "stale lookup must be in flight")
  await triggerChange(findById("provider-feed-grant-account"), { value: "4" })
  await submitForm(findById("provider-feed-grant-form"))
  assert.ok(nodeText(doc.body).includes("PILOT000004"))
  await act(async () => {
    releaseOldGrant?.(jsonResponse({ account_id: 7, account_no: "PILOT000007", version: 1, is_active: false }))
    await settle()
  })
  await flush(6)
  assert.equal(nodeText(doc.body).includes("PILOT000007"), false, "aborted stale grant response must be ignored")
  assert.ok(nodeText(doc.body).includes("PILOT000004"))
})

test("moderation confirmation shows target/version/body, keeps original request id on unknown, and distinguishes 403", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  let rejectAttempts = 0
  let listReads = 0
  let failNextList = false
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/4/")) {
      return jsonResponse({ id: 4, text: "动态正文", draft_version: 2, moderation: { status: "PENDING_REVIEW" } })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      listReads += 1
      if (failNextList) {
        failNextList = false
        return jsonResponse(null, 500, "列表读取失败")
      }
      return jsonResponse({ list: [{ id: 4, text: "动态正文", draft_version: 2 }], next_before_id: null })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/review-requests/4/reject/")) {
      rejectAttempts += 1
      writes.push({ url, body: requestBody(init) })
      if (rejectAttempts === 1) throw new TypeError("network down")
      return jsonResponse({ status: "REJECTED", decision_id: 12, review_id: 4, draft_version: 2, reason: "内容违规" })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/review-requests/4/approve/")) {
      writes.push({ url, body: requestBody(init) })
      return jsonResponse(null, 403, "未获本店动态审核、发布和下架授权")
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  await click(findExactButton("核对"))
  assert.ok(nodeText(doc.body).includes("动态正文"))
  await click(findExactButton("驳回"))
  let dialog = findDialog()
  const dialogText = nodeText(dialog)
  assert.ok(dialogText.includes("动态审核 #4"))
  assert.ok(dialogText.includes("稿件版本 2"))
  assert.ok(dialogText.includes("动态正文"))
  assert.equal(dialogText.includes("请核对记录 #"), false)
  assert.ok(dialogText.includes("驳回后不会发布，请核对以下信息并填写原因。"))
  assert.equal(findExactButton("驳回", dialog).getAttribute("data-variant"), "destructive")
  assert.equal(isDisabled(findExactButton("驳回", dialog)), true, "reject requires a reason")
  const reasonInput = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(reasonInput, "missing reason input")
  await triggerChange(reasonInput, { value: "内容违规" })
  await submitDialogForm(dialog)

  assert.equal(writes.length, 1, "first reject request failed on the network")
  dialog = findDialog()
  const failedText = nodeText(dialog)
  assert.equal(failedText.includes("操作结果未知"), false, "network failure must not repeat an unknown-result heading")
  assert.ok(failedText.includes("网络中断，操作结果尚未确认。"))
  assert.ok(failedText.includes("请核对记录后按原号重试"))
  assert.ok(failedText.includes("feed_"))
  assert.equal(findExactButton("按原号重试", dialog).getAttribute("data-variant"), "destructive")
  const preservedReason = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(preservedReason)
  assert.equal((preservedReason as unknown as { value?: string }).value, "内容违规")
  const originalRequestId = String(writes[0]?.body?.client_request_id ?? "")
  assert.ok(nodeText(dialog).includes(originalRequestId))
  assert.equal(storageDump().includes("动态正文"), false, "draft body must not be persisted")
  assert.equal(storageDump().includes("内容违规"), false, "reason input must not be persisted")

  await click(findExactButton("关闭弹窗", dialog))
  assert.equal(findOptionalDialog(), undefined)
  assert.ok(nodeText(doc.body).includes(originalRequestId))
  await click(findExactButton("按原号重试"))
  dialog = findDialog()
  failNextList = true
  await submitDialogForm(dialog)

  assert.equal(writes.length, 2)
  assert.deepEqual(writes[1]?.body, writes[0]?.body, "retry must reuse the original request id and payload")
  assert.equal(findOptionalDialog(), undefined)
  assert.ok(nodeText(doc.body).includes("操作回执（成功）"))
  assert.ok(nodeText(doc.body).includes(originalRequestId))
  assert.ok(nodeText(doc.body).includes("状态：已驳回"))
  assert.ok(nodeText(doc.body).includes("审核决定 #12"))

  // 成功回执在后续刷新失败时仍保留。
  assert.ok(nodeText(doc.body).includes("列表读取失败"))
  assert.ok(nodeText(doc.body).includes("操作回执（成功）"))
  assert.ok(nodeText(doc.body).includes(originalRequestId))
  await click(findExactButton("重试"))
  assert.equal(nodeText(doc.body).includes("列表读取失败"), false)

  // 403 与未知结果分开提示，且不再提供原号重试。
  await click(findExactButton("核对"))
  await click(findExactButton("审核通过"))
  dialog = findDialog()
  assert.ok(nodeText(dialog).includes("审核通过后仍需单独发布；请核对以下信息后确认。"))
  assert.equal(nodeText(dialog).includes("无需单独发布"), false)
  await submitDialogForm(dialog)
  assert.equal(writes.length, 3)
  assert.ok(nodeText(doc.body).includes("无权限执行该操作（403）"))
  assert.equal(nodeText(doc.body).includes("操作结果未知"), false)
  dialog = findDialog()
  assert.equal(isDisabled(findExactButton("审核通过", dialog)), true, "403 must lock the refused dialog")
  assert.equal(findOptionalExactButton("按原号重试", dialog), undefined)
  assert.ok(listReads >= 2)
})

test("publish, publication takedown, and evaluation takedown confirmations show category, version, and body", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  let publicationDetailReady = false
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/4/")) {
      return jsonResponse({
        id: 4, text: "待发布正文", draft_version: 2,
        moderation: { status: "APPROVED", decision_id: 7, draft_version: 2 },
        publication: publicationDetailReady ? { id: 5, approval_id: 7, status: "PUBLISHED", approval: { decision_id: 7 } } : null,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({
        list: [{ id: 4, text: "待发布正文", draft_version: 2 }],
        next_before_id: null,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/publications/")) {
      return jsonResponse({
        list: [{ id: 5, review_id: 4, published_version: 2, approval: { decision_id: 7 } }],
        next_before_id: null,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/9/")) {
      return jsonResponse({
        id: 9, content: "评价正文", publication_id: 5, published_version: 2,
        status: "APPROVED", approval_id: 11,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/")) {
      return jsonResponse({
        list: [{ id: 9, content: "评价正文", publication_id: 5, published_version: 2, status: "APPROVED", approval_id: 11 }],
        next_before_id: null,
      })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/publications/5/withdraw/")) {
      writes.push({ url, body: requestBody(init) })
      return jsonResponse({ status: "TAKEN_DOWN", publication_id: 5, published_version: 2, decision_id: 9 })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)

  // Dynamic review detail exposes publish as a separate action from approval.
  await click(findExactButton("核对"))
  assert.equal(findOptionalExactButton("审核通过"), undefined)
  assert.equal(findOptionalExactButton("下架动态") === undefined, true, "review queue does not withdraw publications")
  await click(findExactButton("发布动态"))
  let dialog = findDialog()
  assert.ok(nodeText(dialog).includes("发布与审核分开记录"))
  assert.ok(nodeText(dialog).includes("动态审核 #4"))
  assert.ok(nodeText(dialog).includes("稿件版本 2"))
  assert.ok(nodeText(dialog).includes("待发布正文"))
  assert.ok(nodeText(dialog).includes("审核凭证"))
  assert.ok(nodeText(dialog).includes("#7"))
  await click(findExactButton("返回", dialog))

  // Publication queue loads review detail to verify body before takedown.
  publicationDetailReady = true
  await click(findExactButton("已发布动态"))
  await click(findExactButton("核对"))
  assert.ok(nodeText(doc.body).includes("已发布动态 #5"))
  assert.ok(nodeText(doc.body).includes("待发布正文"))
  await click(findExactButton("下架动态"))
  dialog = findDialog()
  assert.ok(nodeText(dialog).includes("已发布动态 #5"))
  assert.ok(nodeText(dialog).includes("发布版本 2"))
  assert.ok(nodeText(dialog).includes("待发布正文"))
  assert.ok(nodeText(dialog).includes("下架后动态前台不再展示，请核对以下信息并填写原因。"))
  assert.equal(findExactButton("下架动态", dialog).getAttribute("data-variant"), "destructive")
  const publicationReason = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(publicationReason)
  await triggerChange(publicationReason, { value: "违规下架" })
  await submitDialogForm(dialog)
  assert.equal(writes.length, 1)
  assert.ok(writes[0]?.url.includes("/api/admin/provider-feed/publications/5/withdraw/"))
  assert.equal(writes[0]?.body?.published_version, 2)
  assert.equal(writes[0]?.body?.reason, "违规下架")
  assert.match(String(writes[0]?.body?.client_request_id ?? ""), /^feed_/)

  // Evaluation withdrawal carries evaluation category/version/body.
  await click(findExactButton("评价审核"))
  await click(findExactButton("核对"))
  await click(findExactButton("下架评价"))
  dialog = findDialog()
  assert.ok(nodeText(dialog).includes("评价审核 #9"))
  assert.ok(nodeText(dialog).includes("发布版本 2"))
  assert.ok(nodeText(dialog).includes("评价正文"))
  assert.ok(nodeText(dialog).includes("所属动态"))
  assert.ok(nodeText(dialog).includes("#5"))
  assert.ok(nodeText(dialog).includes("#11"))
  assert.ok(nodeText(dialog).includes("下架后该评价不再展示，请核对以下信息并填写原因。"))
  assert.equal(findExactButton("下架评价", dialog).getAttribute("data-variant"), "destructive")
})

test("account and store scope changes clear pending UI state and release records", async () => {
  const requests: string[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push(`${method} ${url}`)
    const session = sharedMod.getSession("admin")
    const userId = String(session.user?.id ?? "")
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      const text = userId === "11" ? "账号乙记录" : userId === "12" ? "新店记录" : "账号甲记录"
      return jsonResponse({ list: [{ id: userId === "11" ? 2 : 1, text, draft_version: 1 }], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/grants/4/")) {
      return jsonResponse({ account_id: 4, account_no: "PILOT000004", version: 1, is_active: false })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ id: 10, username: "admin1", roles: [{ code: "super_admin" }] })
  await fixture.mount(renderModeration(), 8)
  assert.ok(nodeText(doc.body).includes("账号甲记录"))
  const input = findById("provider-feed-grant-account")
  await triggerChange(input, { value: "4" })
  await submitForm(findById("provider-feed-grant-form"))
  assert.ok(nodeText(doc.body).includes("PILOT000004"))

  await act(async () => {
    loginAdmin({ id: 11, username: "admin2", roles: [{ code: "super_admin" }] })
    await settle()
  })
  await flush(10)
  assert.ok(nodeText(doc.body).includes("账号乙记录"))
  assert.equal(nodeText(doc.body).includes("账号甲记录"), false)
  assert.equal(nodeText(doc.body).includes("PILOT000004"), false)
  assert.equal((findById("provider-feed-grant-account") as unknown as { value?: string }).value, "")

  await act(async () => {
    loginAdmin({ id: 12, username: "admin3", storeSlug: "xinan", roles: [{ code: "super_admin" }] })
    await settle()
  })
  await flush(10)
  assert.ok(nodeText(doc.body).includes("新店记录"))
  assert.equal(nodeText(doc.body).includes("账号乙记录"), false)
  assert.ok(requests.filter((line) => line.includes("/api/admin/provider-feed/review-requests/")).length >= 3)
})

test("evaluation detail hides empty approval credential, labels compliance rules, and folds long digests", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  const ruleDigest = "a".repeat(64)
  const contentDigest = "b".repeat(64)
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/9/")) {
      return jsonResponse({
        id: 9, content: "待审核评价", publication_id: 5, published_version: 2,
        status: "PENDING_REVIEW", approval_id: null,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/")) {
      return jsonResponse({
        list: [{ id: 9, content: "待审核评价", publication_id: 5, published_version: 2, status: "PENDING_REVIEW", approval_id: null }],
        next_before_id: null,
      })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/evaluations/9/approve/")) {
      writes.push({ url, body: requestBody(init) })
      return jsonResponse({
        status: "APPROVED", evaluation_id: 9, publication_id: 5, published_version: 2,
        approval_id: 11, rule_version: 4, rule_set_sha256: ruleDigest, content_sha256: contentDigest,
      })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  await click(findExactButton("评价审核"))
  await click(findExactButton("核对"))
  const detailText = nodeText(doc.body)
  assert.equal(detailText.includes("审核凭证 #"), false, "empty approval id must not render a bare credential")
  assert.equal(detailText.includes("审核凭证"), false)
  assert.equal(findOptionalExactButton("下架评价"), undefined)
  assert.ok(findOptionalExactButton("审核通过"), "pending evaluation still uses the normal review actions")

  await click(findExactButton("驳回"))
  const rejectDialog = findDialog()
  assert.ok(nodeText(rejectDialog).includes("驳回后该评价不会展示，请核对以下信息并填写原因。"))
  await click(findExactButton("返回", rejectDialog))

  await click(findExactButton("审核通过"))
  const dialog = findDialog()
  assert.ok(nodeText(dialog).includes("评价审核 #9"))
  const approveText = nodeText(dialog)
  assert.ok(approveText.includes("审核通过后，有权查看原动态的本店老板立即可以看到该评价，无需单独发布；请核对以下信息后确认。"))
  assert.equal(approveText.includes("审核通过后仍需单独发布"), false)
  await submitDialogForm(dialog)
  assert.equal(writes.length, 1)
  assert.equal(writes[0]?.body?.published_version, 2)
  assert.match(String(writes[0]?.body?.client_request_id ?? ""), /^feed_/)
  assert.equal(findOptionalDialog(), undefined)
  const receipt = allElements(doc.body).find((node) => node.getAttribute("aria-label") === "操作回执")
  assert.ok(receipt, "successful evaluation approval must show a receipt")
  const receiptText = nodeText(receipt)
  assert.ok(receiptText.includes("合规规则版本 4"))
  assert.equal(receiptText.includes("正文规则版本"), false)
  assert.ok(receiptText.includes("评价记录 #9"))
  assert.ok(receiptText.includes("审核凭证 #11"))
  const summaries = allElements(receipt).filter((node) => node.tagName === "SUMMARY").map(nodeText)
  assert.ok(summaries.includes("规则摘要"))
  assert.ok(summaries.includes("原文摘要"))
  const digestDetails = allElements(receipt).filter((node) => node.tagName === "DETAILS")
  assert.equal(digestDetails.length, 2)
  for (const item of digestDetails) assert.equal(item.hasAttribute("open"), false)
  assert.ok(receiptText.includes(ruleDigest))
  assert.ok(receiptText.includes(contentDigest))
  assert.equal(storageDump().includes("待审核评价"), false)
})

test("evaluation withdrawal requires a positive approval credential", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  let detail: Record<string, unknown> = {
    id: 9, content: "评价正文", publication_id: 5, published_version: 2,
    status: "APPROVED", approval_id: null,
  }
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [], next_before_id: null })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/9/")) {
      return jsonResponse(detail)
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/evaluations/")) {
      return jsonResponse({
        list: [{ id: 9, content: "评价正文", publication_id: 5, published_version: 2, status: "APPROVED", approval_id: detail.approval_id }],
        next_before_id: null,
      })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/evaluations/9/withdraw/")) {
      writes.push({ url, body: requestBody(init) })
      return jsonResponse({
        status: "TAKEN_DOWN", evaluation_id: 9, publication_id: 5, published_version: 2,
        approval_id: 11, reason: "评价违规",
      })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  await click(findExactButton("评价审核"))
  for (const invalid of [null, 0, -1, 1.5]) {
    detail = { ...detail, approval_id: invalid }
    await click(findExactButton("核对"))
    const text = nodeText(doc.body)
    assert.equal(text.includes("审核凭证 #"), false, `approval_id ${String(invalid)} must not render a bare credential`)
    assert.equal(findOptionalExactButton("下架评价"), undefined)
    assert.ok(text.includes("当前记录暂无可执行操作。"))
  }

  detail = { ...detail, approval_id: 11 }
  await click(findExactButton("核对"))
  assert.ok(nodeText(doc.body).includes("审核凭证 #11"))
  await click(findExactButton("下架评价"))
  const dialog = findDialog()
  assert.ok(nodeText(dialog).includes("评价审核 #9"))
  assert.ok(nodeText(dialog).includes("审核凭证"))
  assert.ok(nodeText(dialog).includes("#11"))
  assert.ok(nodeText(dialog).includes("下架后该评价不再展示，请核对以下信息并填写原因。"))
  const reasonInput = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(reasonInput)
  await triggerChange(reasonInput, { value: "评价违规" })
  await submitDialogForm(dialog)
  assert.equal(writes.length, 1)
  assert.equal(writes[0]?.body?.approval_id, 11)
  assert.equal(writes[0]?.body?.published_version, 2)
  assert.equal(writes[0]?.body?.reason, "评价违规")
})

test("publish action requires a positive decision credential", async () => {
  let decisionId: unknown = 0
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/4/")) {
      return jsonResponse({
        id: 4, text: "待发布正文", draft_version: 2,
        moderation: { status: "APPROVED", decision_id: decisionId },
        publication: null,
      })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [{ id: 4, text: "待发布正文", draft_version: 2 }], next_before_id: null })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  for (const invalid of [null, 0, -1, 1.5]) {
    decisionId = invalid
    await click(findExactButton("核对"))
    const text = nodeText(doc.body)
    assert.equal(findOptionalExactButton("发布动态"), undefined, `decision_id ${String(invalid)} must not allow publish`)
    assert.equal(text.includes("审核凭证 #"), false)
    assert.equal(text.includes("审核决定 #"), false)
  }

  decisionId = 7
  await click(findExactButton("核对"))
  await click(findExactButton("发布动态"))
  const dialog = findDialog()
  assert.ok(nodeText(dialog).includes("发布动态"))
  assert.ok(nodeText(dialog).includes("审核凭证"))
  assert.ok(nodeText(dialog).includes("#7"))
})

test("unknown failure deduplicates reason, request id, verification, and original retry", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  let detailReads = 0
  let rejectAttempts = 0
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/4/")) {
      detailReads += 1
      return jsonResponse({ id: 4, text: "动态正文", draft_version: 2, moderation: { status: "PENDING_REVIEW" } })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [{ id: 4, text: "动态正文", draft_version: 2 }], next_before_id: null })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/review-requests/4/reject/")) {
      rejectAttempts += 1
      writes.push({ url, body: requestBody(init) })
      if (rejectAttempts === 1) throw new TypeError("network down")
      return jsonResponse({ status: "REJECTED", decision_id: 12, review_id: 4, draft_version: 2, reason: "内容违规" })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  await click(findExactButton("核对"))
  await click(findExactButton("驳回"))
  const dialog = findDialog()
  const reasonInput = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(reasonInput)
  await triggerChange(reasonInput, { value: "内容违规" })
  await submitDialogForm(dialog)

  const failedDialog = findDialog()
  const failedText = nodeText(failedDialog)
  const requestIdValue = String(writes[0]?.body?.client_request_id ?? "")
  assert.match(requestIdValue, /^feed_/)
  const unknownText = `网络中断，操作结果尚未确认。原请求编号 ${requestIdValue} 已保留。请核对记录后按原号重试，只发送原内容与原编号。`
  assert.ok(failedText.includes(unknownText))
  assert.equal(failedText.split("网络中断").length - 1, 1, "network failure reason must appear once")
  assert.equal(failedText.includes("操作结果未知"), false, "network failure must not repeat an unknown-result heading")
  assert.equal(failedText.split("操作结果尚未确认").length - 1, 1)
  assert.equal(failedText.split("原请求编号").length - 1, 1)
  assert.equal(failedText.split(requestIdValue).length - 1, 1, "request id must appear once in the failed dialog")
  assert.equal(failedText.split("已保留").length - 1, 1)
  assert.equal(failedText.split("核对记录").length - 1, 1)
  assert.equal(failedText.split("请核对记录后按原号重试").length - 1, 1)
  assert.equal(failedText.split("只发送原内容与原编号").length - 1, 1)
  assert.equal(failedText.includes("请保留原请求"), false)
  assert.equal(findExactButton("按原号重试", failedDialog).getAttribute("data-variant"), "destructive")
  const preservedReason = allElements(failedDialog).find((node) => node.tagName === "INPUT")
  assert.ok(preservedReason)
  assert.equal((preservedReason as unknown as { value?: string }).value, "内容违规")

  await click(findExactButton("核对原记录", failedDialog))
  assert.equal(findOptionalDialog(), undefined)
  assert.ok(detailReads >= 2, "checking the original record must refresh the detail")
  const pendingText = nodeText(doc.body)
  const pendingHint = "请先核对原记录；若实际状态已生效但缺少原请求的完整回执，按原号重试可取回原回执，只发送原内容与原编号。"
  assert.ok(pendingText.includes("操作结果未知，原请求编号已保留"))
  assert.equal(pendingText.split("操作结果未知，原请求编号已保留").length - 1, 1)
  assert.ok(pendingText.includes(requestIdValue))
  assert.equal(pendingText.split(requestIdValue).length - 1, 1, "request id must appear once in the pending notice")
  assert.ok(pendingText.includes(pendingHint))
  assert.equal(pendingText.split(pendingHint).length - 1, 1)
  assert.equal(pendingText.includes("确认未生效后再"), false)

  await click(findExactButton("按原号重试"))
  const retryDialog = findDialog()
  const retryText = nodeText(retryDialog)
  assert.ok(retryText.includes(requestIdValue))
  assert.equal(retryText.split(requestIdValue).length - 1, 1)
  assert.equal(retryText.split("按原号重试只发送原内容与原编号").length - 1, 1)
  await submitDialogForm(retryDialog)
  assert.equal(writes.length, 2)
  assert.deepEqual(writes[1]?.body, writes[0]?.body, "retry must reuse the original request id and payload")
  assert.equal(findOptionalDialog(), undefined)
  assert.ok(nodeText(doc.body).includes("操作回执（成功）"))
  assert.ok(nodeText(doc.body).includes(requestIdValue))
})

test("unknown write errors keep the specific server reason in the confirmation dialog", async () => {
  const writes: Array<{ url: string; body: Record<string, unknown> | null }> = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/4/")) {
      return jsonResponse({ id: 4, text: "动态正文", draft_version: 2, moderation: { status: "PENDING_REVIEW" } })
    }
    if (method === "GET" && url.includes("/api/admin/provider-feed/review-requests/")) {
      return jsonResponse({ list: [{ id: 4, text: "动态正文", draft_version: 2 }], next_before_id: null })
    }
    if (method === "POST" && url.includes("/api/admin/provider-feed/review-requests/4/reject/")) {
      writes.push({ url, body: requestBody(init) })
      return jsonResponse(null, 500, "审核服务暂时不可用")
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  loginAdmin({ roles: [{ code: "editor" }] })
  await fixture.mount(renderModeration(), 8)
  await click(findExactButton("核对"))
  await click(findExactButton("驳回"))
  const dialog = findDialog()
  const reasonInput = allElements(dialog).find((node) => node.tagName === "INPUT")
  assert.ok(reasonInput)
  await triggerChange(reasonInput, { value: "内容违规" })
  await submitDialogForm(dialog)

  const failedDialog = findDialog()
  const failedText = nodeText(failedDialog)
  const requestIdValue = String(writes[0]?.body?.client_request_id ?? "")
  assert.ok(failedText.includes(`操作结果未知：审核服务暂时不可用。原请求编号 ${requestIdValue} 已保留。请核对记录后按原号重试，只发送原内容与原编号。`))
  assert.equal(failedText.includes("网络中断"), false)
  assert.equal(failedText.split("操作结果未知").length - 1, 1)
  assert.equal(failedText.split(requestIdValue).length - 1, 1)
  assert.equal(failedText.split("只发送原内容与原编号").length - 1, 1)
  const preservedReason = allElements(failedDialog).find((node) => node.tagName === "INPUT")
  assert.ok(preservedReason)
  assert.equal((preservedReason as unknown as { value?: string }).value, "内容违规")
})
