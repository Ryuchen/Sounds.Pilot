/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { createServer, type Plugin } from "vite"
import { createDomFixture, DomElement, DomEvent, DomNode } from "../../shared/tests/dom-fixture.ts"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/club-claims",
    href: "http://admin.pilot.localhost/#/club-claims",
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
const pagesDir = resolve(rootDir, "src/pages")
const operationsDir = resolve(pagesDir, "operations")
const selectStubId = "\0test-ops-ui-select-stub"
const dialogStubId = "\0test-ops-ui-dialog-stub"
const popoverStubId = "\0test-ops-ui-popover-stub"
const switchStubId = "\0test-ops-ui-switch-stub"
const alertDialogStubId = "\0test-ops-ui-alert-dialog-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-operations-decomposition-ui-stubs",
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
    if (source === "@/components/ui/switch" || source.endsWith("/components/ui/switch") || source.endsWith("/components/ui/switch.tsx")) {
      return switchStubId
    }
    if (source === "@/components/ui/alert-dialog" || source.endsWith("/components/ui/alert-dialog") || source.endsWith("/components/ui/alert-dialog.tsx")) {
      return alertDialogStubId
    }
    return null
  },
  load(id) {
    if (id === selectStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const SelectCtx = createContext(null)
        export function Select({ value, onValueChange, children }) {
          return createElement(SelectCtx.Provider, { value: { value, onValueChange } }, createElement("div", { "data-slot": "select" }, children))
        }
        export function SelectGroup({ children }) { return createElement("div", { "data-slot": "select-group" }, children) }
        export function SelectValue({ placeholder }) { return createElement("span", { "data-slot": "select-value" }, placeholder || "") }
        export function SelectTrigger({ children, ...props }) { return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children) }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectLabel({ children }) { return createElement("div", { "data-slot": "select-label" }, children) }
        export function SelectItem({ children, value }) {
          const ctx = useContext(SelectCtx)
          return createElement("button", { type: "button", "data-slot": "select-item", "data-value": value, onClick: () => ctx?.onValueChange?.(value) }, children)
        }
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
    if (id === switchStubId) {
      return `
        import { createElement } from "react"
        export function Switch({ id, name, checked = false, disabled = false, onCheckedChange, "aria-label": ariaLabel }) {
          return createElement("button", {
            id,
            name,
            type: "button",
            role: "switch",
            "aria-label": ariaLabel || name,
            "aria-checked": Boolean(checked),
            disabled,
            onClick: () => { if (!disabled) onCheckedChange?.(!checked) },
          })
        }
      `
    }
    if (id === alertDialogStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const AlertCtx = createContext(null)
        export function AlertDialog({ open = false, onOpenChange, children }) {
          if (!open) return null
          return createElement(AlertCtx.Provider, { value: { onOpenChange } }, createElement("div", { "data-slot": "alert-dialog" }, children))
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
          const ctx = useContext(AlertCtx)
          return createElement("button", { type: "button", ...props, onClick: (event) => { onClick?.(event); ctx?.onOpenChange?.(false) } }, children)
        }
        export function AlertDialogCancel({ children, onClick, ...props }) {
          const ctx = useContext(AlertCtx)
          return createElement("button", { type: "button", ...props, onClick: (event) => { onClick?.(event); ctx?.onOpenChange?.(false) } }, children)
        }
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
const operationsMod = await server.ssrLoadModule("/src/pages/Operations.tsx")
const operationsShellMod = await server.ssrLoadModule("/src/pages/operations/OperationsShell.tsx")
const checkinPageMod = await server.ssrLoadModule("/src/pages/operations/CheckinPage.tsx")
const opNavMod = await server.ssrLoadModule("/src/lib/operation-navigation.ts")
const reviewsMod = await server.ssrLoadModule("/src/lib/reviews.ts")
const pendingReviewsMod = await server.ssrLoadModule("/src/components/PendingReviews.tsx")
const { MemoryRouter, Route, Routes, useLocation } = await server.ssrLoadModule("react-router")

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

function isCheckbox(node: DomElement): boolean {
  return (
    node.tagName === "INPUT" &&
    ((node as unknown as { type?: string }).type === "checkbox" || node.getAttribute("type") === "checkbox")
  )
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
}

function findById(id: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => node.getAttribute("id") === id)
  assert.ok(found, `missing element #${id}`)
  return found
}

function findButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.tagName === "BUTTON" && nodeText(node).includes(label),
  )
  assert.ok(found, `missing button containing "${label}"\n${nodeText(root)}`)
  return found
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

async function submitDialogForm(dialogRoot: DomNode) {
  const form = allElements(dialogRoot).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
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

function LocationProbe() {
  const loc = useLocation()
  return createElement("div", { "data-testid": "location-probe" }, `${loc.pathname}${loc.search}`)
}

function renderAllOperationRoutes(initialEntry: string) {
  return createElement(
    MemoryRouter,
    { initialEntries: [initialEntry] },
    createElement(
      Routes,
      null,
      createElement(Route, {
        path: "/club-operations",
        element: createElement(operationsMod.default),
      }),
      createElement(Route, {
        path: "/checkin",
        element: createElement(operationsMod.CheckinPage),
      }),
      ...opNavMod.operationPages.map((page: { path: string; section: string }) =>
        createElement(Route, {
          key: page.path,
          path: `/${page.path}`,
          element: createElement(
            "div",
            null,
            createElement(LocationProbe),
            createElement(operationsMod.OperationPage, { section: page.section }),
          ),
        }),
      ),
      createElement(Route, {
        path: "/403",
        element: createElement("div", { "data-testid": "forbidden-page" }, "403 无权访问"),
      }),
    ),
  )
}

function baseClubConfigSnapshot(overrides: Record<string, unknown> = {}) {
  return {
    points_enabled: true,
    vip_enabled: true,
    birthday_multiplier: 2,
    base_points_rate: 100,
    vip_min_single_recharge: 1000,
    coupon_stacking: false,
    season_code: "S1",
    season_ends_at: "2027-01-01T00:00",
    updated_at: "2026-12-01T00:00:00Z",
    vip_coupon_protection_enabled: true,
    vip_threshold_recalculation_enabled: false,
    vip_coupon_terms_config_enabled: false,
    vip_deferred: false,
    ...overrides,
  }
}

function renderMemberSettingsWithReviews() {
  return createElement(
    "div",
    null,
    createElement(
      MemoryRouter,
      { initialEntries: ["/member-settings"] },
      createElement(pendingReviewsMod.default),
      createElement(operationsMod.OperationPage, { section: "settings" }),
    ),
  )
}

test("Operations.tsx stays a thin barrel (<50 LOC) with isolated operations/* submodules and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Operations.tsx"),
    privateSubdir: operationsDir,
    maxFacadeLoc: 50,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: ["default", "OperationPage", "CheckinPage"],
  })
  assert.ok(result.privateFiles.length > 0)
  assert.deepEqual(result.facadeValueExports, ["CheckinPage", "OperationPage", "default"])
})

test("Operations.tsx preserves exact public export identities for ClubOperationsPage, OperationPage, and CheckinPage", () => {
  assert.deepEqual(Object.keys(operationsMod).sort(), ["CheckinPage", "OperationPage", "default"])
  assert.equal(operationsMod.default, operationsShellMod.default)
  assert.equal(operationsMod.OperationPage, operationsShellMod.OperationPage)
  assert.equal(operationsMod.CheckinPage, checkinPageMod.CheckinPage)
})

test("Operations preserves all 14 unique operationPages destinations, legacy tab redirects, and independent feed grant boundary", async () => {
  assert.equal(opNavMod.operationPages.length, 14)
  assert.equal(new Set(opNavMod.operationPages.map((p: { path: string }) => p.path)).size, 14)
  assert.equal(new Set(opNavMod.operationPages.map((p: { section: string }) => p.section)).size, 14)

  const requestedUrls: string[] = []
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    requestedUrls.push(url)
    if (url.includes("/admin/club-config/")) {
      return jsonResponse({
        points_enabled: true,
        vip_enabled: true,
        birthday_multiplier: 2,
        base_points_rate: 100,
        vip_min_single_recharge: 1000,
        coupon_stacking: false,
        season_code: "S1",
        season_ends_at: "2027-01-01T00:00",
      })
    }
    if (url.includes("/admin/config/points-usage/")) {
      return jsonResponse({ issuance_enabled: false, version: 1 })
    }
    if (url.includes("/admin/config/points-redemption/")) {
      return jsonResponse({ enabled: false, version: 1 })
    }
    if (url.includes("/admin/kook-points-status/")) {
      return jsonResponse({ enabled: false, connected: false, status: "" })
    }
    return jsonResponse({ items: [], list: [], total: 0, page: 1, page_size: 10 })
  }) as typeof fetch

  // Verify every one of the 14 unique destinations mounts through ClubOperationsPage -> OperationPage
  loginAdmin(["engagement:view", "engagement:edit", "engagement:fulfill", "engagement:points", "store_follow:view"])
  for (const page of opNavMod.operationPages as Array<{ path: string; section: string }>) {
    const mount = await fixture.mount(renderAllOperationRoutes(`/club-operations?tab=${page.section}`), 8)
    const probe = allElements(doc.body).find((el) => el.getAttribute("data-testid") === "location-probe")
    assert.equal(probe?.textContent, `/${page.path}`, `tab=${page.section} must redirect to /${page.path}`)
    assert.equal(nodeText(doc.body).includes("403 无权访问"), false, `/${page.path} must not redirect to /403 when permitted`)
    await mount.close()
  }

  // Independent feed grant boundary: feed renders ProviderFeedModeration even without engagement:view,
  // while VisibilityRecords(feed) remains gated behind engagement:view.
  loginAdmin([])
  requestedUrls.length = 0
  const feedMount = await fixture.mount(renderAllOperationRoutes("/broadcasts"), 8)
  assert.equal(nodeText(doc.body).includes("403 无权访问"), false, "feed section must bypass OperationPage 403 gate")
  assert.equal(requestedUrls.some((url) => url.includes("/admin/broadcasts/")), false, "VisibilityRecords(feed) must not fetch without engagement:view")
  await feedMount.close()

  // Other sections (e.g. tiers) enforce their permission gate
  const tiersMount = await fixture.mount(renderAllOperationRoutes("/vip-tiers"), 8)
  assert.ok(nodeText(doc.body).includes("403 无权访问"), "tiers section must redirect to /403 without engagement:view")
  await tiersMount.close()
})

test("ClaimsPage preserves prefill, draft continuity across detail reloads, expected_* fields, and 409 conflict handling", async () => {
  loginAdmin(["engagement:fulfill"])

  const detailRow42 = {
    id: 42,
    name_snapshot: "定制 TAG",
    account: 101,
    account_name: "老板甲",
    account_type: "BOSS",
    source: "REDEMPTION",
    kind_snapshot: "TAG",
    status: "PENDING",
    status_label: "待处理",
    highlighted: true,
    duration_days: 30,
    duration_months: 0,
    points_spent: 500,
    points_returned: false,
    details: { tag: "原TAG", note: "old" },
    created_at: "2026-12-01T10:00:00Z",
  }
  const detailRow43 = {
    id: 43,
    name_snapshot: "已完成 TAG",
    account: 102,
    account_name: "老板乙",
    account_type: "BOSS",
    source: "GIFT",
    kind_snapshot: "TAG",
    status: "COMPLETED",
    status_label: "已完成",
    highlighted: false,
    duration_days: 15,
    duration_months: 0,
    points_spent: 0,
    tag_reviewed: false,
    tag_editable: false,
    tag_expired: false,
    details: { tag: "待审TAG" },
    created_at: "2026-12-01T11:00:00Z",
  }

  let detail42Fetches = 0
  const postCalls: Array<{ url: string; body: Record<string, unknown> }> = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/admin/club-claims/42/")) {
      detail42Fetches += 1
      return jsonResponse(detailRow42)
    }
    if (method === "GET" && url.includes("/admin/club-claims/43/")) {
      return jsonResponse(detailRow43)
    }
    if (method === "GET" && url.includes("/admin/club-claims/")) {
      return jsonResponse({ list: [detailRow42, detailRow43], total: 2, page: 1, page_size: 10 })
    }
    if (method === "POST" && url.includes("/admin/club-claims/42/process/")) {
      postCalls.push({ url, body: JSON.parse(String(init?.body || "{}")) })
      return jsonResponse(null, 409)
    }
    if (method === "POST" && url.includes("/admin/club-claims/43/review-tag/")) {
      postCalls.push({ url, body: JSON.parse(String(init?.body || "{}")) })
      return jsonResponse({ ...detailRow43, tag_reviewed: true })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  await fixture.mount(renderAllOperationRoutes("/club-claims?status=PENDING&search=TAG&needs_tag_review=1"), 8)
  await click(findButton("核对处理"))
  assert.equal(detail42Fetches, 1)

  await click(findButton("完成交付"))
  const dialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog" && nodeText(el).includes("更新权益交付"))!
  assert.ok(dialog, "ClaimActionDialog must open")

  const noteArea = allElements(dialog).find((el) => el.tagName === "TEXTAREA")!
  const confirmCheckbox = allElements(dialog).find(isCheckbox)!
  await triggerChange(noteArea, { value: "已核对完成交付" })
  await triggerChange(confirmCheckbox, { checked: true })

  // Trigger 409 conflict on process action
  await submitDialogForm(dialog)

  assert.equal(postCalls.length, 1)
  assert.deepEqual(postCalls[0].body, {
    status: "COMPLETED",
    note: "已核对完成交付",
    tag_reviewed: true,
    expected_details: { tag: "原TAG", note: "old" },
    expected_status: "PENDING",
    expected_terms: { duration_days: 30, duration_months: 0, highlighted: true },
  })
  assert.equal(detail42Fetches, 2, "409 conflict must trigger detail reload")
  assert.ok(
    nodeText(doc.body).includes("交付资料、状态或处理结果已变化。请返回详情重新核对后继续。"),
    "409 conflict must render stale-state blocked feedback",
  )
  // Draft continuity after conflict & detail reload
  const noteAreaAfter = allElements(dialog).find((el) => el.tagName === "TEXTAREA") as unknown as { value?: string }
  assert.equal(noteAreaAfter.value, "已核对完成交付", "draft note must persist across 409 detail reload")
  const submitBtnAfter = findButton("确认", dialog) as unknown as { disabled?: boolean; hasAttribute: (name: string) => boolean }
  assert.equal(submitBtnAfter.hasAttribute("disabled") || Boolean(submitBtnAfter.disabled), true, "blocked state must disable submit")

  // Assert pending review recorded for /admin/club-claims/42/process/ and acknowledge it before separate TAG edit
  const pending = reviewsMod.pendingReviews()
  assert.equal(pending.length, 1)
  assert.ok(pending[0].key.endsWith("/admin/club-claims/42/process/"))
  await act(async () => {
    reviewsMod.acknowledgeReview(pending[0], "shenglang", 10)
    await settle()
  })
  await flush(4)

  // Close dirty action dialog via discard confirmation, close detail dialog, then verify tag action payload uses expected_tag
  const backBtn = findButton("返回", dialog)
  await act(async () => {
    ;(reactProps(backBtn).onClick as () => void)()
    await settle()
  })
  await flush(8)
  await click(findButton("放弃并关闭", doc.body))
  await click(findButton("关闭弹窗"))
  const processButtons = allElements(doc.body).filter((el) => el.tagName === "BUTTON" && nodeText(el).includes("核对处理"))
  await click(processButtons[1])
  await click(findButton("审核 TAG"))
  const tagDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog" && nodeText(el).includes("审核 TAG 内容"))!
  const tagCheckbox = allElements(tagDialog).find(isCheckbox)!
  await triggerChange(tagCheckbox, { checked: true })
  await submitDialogForm(tagDialog)

  assert.equal(postCalls.length, 2)
  assert.deepEqual(postCalls[1].body, {
    expected_tag: "待审TAG",
    tag_reviewed: true,
  })
})

test("MutationInline caller parity: ExternalPointsPage, OperationConfigPage, and CheckinPage", async () => {
  loginAdmin(["engagement:points", "engagement:view", "engagement:edit", "checkin:view", "checkin:edit"])

  const mutations: Array<{ method: string; url: string; body: Record<string, unknown> }> = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/admin/users/")) {
      return jsonResponse({ list: [{ id: 88, username: "boss88", nickname: "老板88" }], total: 1 })
    }
    if (method === "POST" && url.includes("/admin/external-points/")) {
      mutations.push({ method, url, body: JSON.parse(String(init?.body || "{}")) })
      return jsonResponse({ points: 30 })
    }
    if (method === "GET" && url.includes("/admin/club-config/")) {
      return jsonResponse({
        points_enabled: true,
        vip_enabled: true,
        birthday_multiplier: 2,
        base_points_rate: 100,
        vip_min_single_recharge: 1000,
        coupon_stacking: false,
        season_code: "S1",
        season_ends_at: "2027-01-01T00:00",
      })
    }
    if (method === "GET" && url.includes("/admin/config/checkin")) {
      return jsonResponse({
        daily_spend_required: 100,
        makeup_card_spend_required: 200,
        max_makeup_cards: 3,
        full_attendance_reward_name: "全勤礼包",
        full_attendance_reward_desc: "描述",
        full_attendance_tag_code: "FULL",
        coin_units_per_coin: 10,
      })
    }
    if (method === "GET" && url.includes("/admin/checkin-progress/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (method === "GET" && url.includes("/admin/checkin-gifts/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (method === "PUT" && url.includes("/admin/config/checkin")) {
      mutations.push({ method, url, body: JSON.parse(String(init?.body || "{}")) })
      return jsonResponse({ ok: true })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  // 1) ExternalPointsPage caller
  const extMount = await fixture.mount(renderAllOperationRoutes("/external-points"), 8)
  await click(findButton("请选择老板账号"))
  await click(findButton("老板88"))
  await triggerChange(findById("field-source_id"), { value: "kook-evt-1" })
  const extCheck = allElements(doc.body).find(isCheckbox)!
  await triggerChange(extCheck, { checked: true })
  await click(findButton("登记外部积分"))
  const extDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog")!
  await submitDialogForm(extDialog)
  assert.equal(mutations.length, 1)
  assert.equal(mutations[0].body.account_id, 88)
  assert.equal(mutations[0].body.source_id, "kook-evt-1")
  await extMount.close()

  // 2) OperationConfigPage caller: snapshot-bound draft updates rendered value and enables save
  const cfgMount = await fixture.mount(renderAllOperationRoutes("/member-settings"), 8)
  assert.ok(nodeText(doc.body).includes("配置已与读取快照一致"))
  const birthdayInput = findById("operation-birthday") as unknown as { value?: string | number }
  assert.equal(String(birthdayInput.value), "2")
  await triggerChange(findById("operation-birthday"), { value: "3" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.ok(nodeText(doc.body).includes("有未保存的修改"))
  assert.equal(findButton("保存运营设置").hasAttribute("disabled") || Boolean((findButton("保存运营设置") as unknown as { disabled?: boolean }).disabled), false)
  await cfgMount.close()

  // 3) CheckinPage caller (unit conversion + threshold validation + tab switching)
  const checkinMount = await fixture.mount(renderAllOperationRoutes("/checkin"), 8)
  await triggerChange(findById("field-daily_coin"), { value: "15" })
  await click(findButton("保存签到规则"))
  const checkinDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog")!
  await submitDialogForm(checkinDialog)
  assert.equal(mutations.length, 2)
  assert.equal(mutations[1].body.daily_spend_required, 150)
  assert.equal(mutations[1].body.makeup_card_spend_required, 200)
  assert.equal("daily_coin" in mutations[1].body, false)
  assert.equal("makeup_coin" in mutations[1].body, false)

  await click(findButton("月度进度"))
  assert.ok(nodeText(doc.body).includes("月度签到进度"))
  await click(findButton("签到礼物"))
  assert.ok(nodeText(doc.body).includes("按月签到天数配置礼物与钱包奖励"))
  await checkinMount.close()
})

test("OperationConfigPage authorized editing updates rendered value, submits unchanged PUT payload, and reload resets draft", async () => {
  loginAdmin(["engagement:view", "engagement:edit"])

  let serverSnapshot = baseClubConfigSnapshot()
  let getCount = 0
  const putCalls: Array<Record<string, unknown>> = []

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/admin/club-config/")) {
      getCount += 1
      return jsonResponse(serverSnapshot)
    }
    if (method === "PUT" && url.includes("/admin/club-config/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      putCalls.push(body)
      serverSnapshot = baseClubConfigSnapshot({
        ...serverSnapshot,
        ...body,
        vip_min_single_recharge: Number(body.vip_min_single_recharge),
        updated_at: "2026-12-02T00:00:00Z",
      })
      return jsonResponse(serverSnapshot)
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  await fixture.mount(renderMemberSettingsWithReviews(), 8)
  assert.equal(getCount, 1)
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "2")
  assert.ok(nodeText(doc.body).includes("配置已与读取快照一致"))
  assert.equal(isDisabled(findButton("保存运营设置")), true)

  await triggerChange(findById("operation-birthday"), { value: "3" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.ok(nodeText(doc.body).includes("有未保存的修改"))
  assert.equal(isDisabled(findButton("保存运营设置")), false)

  await click(findButton("保存运营设置"))
  const dialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog")!
  assert.ok(dialog, "save confirmation dialog must open")
  await submitDialogForm(dialog)

  assert.equal(putCalls.length, 1)
  assert.deepEqual(putCalls[0], {
    points_enabled: true,
    vip_enabled: true,
    birthday_multiplier: 3,
    base_points_rate: 100,
    vip_min_single_recharge: 1000,
    coupon_stacking: false,
    season_code: "S1",
    season_ends_at: "2027-01-01T00:00",
  })

  assert.equal(getCount, 2)
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.ok(nodeText(doc.body).includes("配置已与读取快照一致"))
  assert.equal(isDisabled(findButton("保存运营设置")), true)

  await triggerChange(findById("operation-birthday"), { value: "5" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "5")
  await click(findButton("重置"))
  const resetDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog" && nodeText(el).includes("重置未保存的修改"))!
  assert.ok(resetDialog, "reset dialog must open")
  await submitDialogForm(resetDialog)
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.equal(putCalls.length, 1)
})

test("OperationConfigPage reset restores the loaded snapshot without making any write request", async () => {
  loginAdmin(["engagement:view", "engagement:edit"])

  const putCalls: Array<Record<string, unknown>> = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/admin/club-config/")) {
      return jsonResponse(baseClubConfigSnapshot({ birthday_multiplier: 2, season_code: "S1" }))
    }
    if (method === "PUT") {
      putCalls.push(JSON.parse(String(init?.body || "{}")))
      return jsonResponse({})
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  await fixture.mount(renderMemberSettingsWithReviews(), 8)
  await triggerChange(findById("operation-birthday"), { value: "6" })
  await triggerChange(findById("field-season_code"), { value: "S2" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "6")
  assert.equal(String((findById("field-season_code") as unknown as { value?: string }).value), "S2")
  assert.ok(nodeText(doc.body).includes("有未保存的修改"))

  await click(findButton("重置"))
  const resetDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog" && nodeText(el).includes("重置未保存的修改"))!
  assert.ok(resetDialog)
  await submitDialogForm(resetDialog)

  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "2")
  assert.equal(String((findById("field-season_code") as unknown as { value?: string }).value), "S1")
  assert.ok(nodeText(doc.body).includes("配置已与读取快照一致"))
  assert.equal(isDisabled(findButton("保存运营设置")), true)
  assert.equal(putCalls.length, 0)
})

test("OperationConfigPage 503 uncertain commit retains draft & locks save, failed reread keeps draft & lock, successful reread applies saved snapshot until 核对后解除", async () => {
  loginAdmin(["engagement:view", "engagement:edit"])

  let getAttempt = 0
  const putCalls: Array<Record<string, unknown>> = []

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/admin/club-config/")) {
      getAttempt += 1
      if (getAttempt === 1) {
        return jsonResponse(baseClubConfigSnapshot({ birthday_multiplier: 2 }))
      }
      if (getAttempt === 2) {
        return new Response(JSON.stringify({ code: 500, msg: "读取配置失败" }), {
          status: 500,
          headers: { "content-type": "application/json" },
        })
      }
      return jsonResponse(baseClubConfigSnapshot({ birthday_multiplier: 4, updated_at: "2026-12-03T00:00:00Z" }))
    }
    if (method === "PUT" && url.includes("/admin/club-config/")) {
      putCalls.push(JSON.parse(String(init?.body || "{}")))
      return new Response(JSON.stringify({ code: 503, msg: "保存结果待确认" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch

  await fixture.mount(renderMemberSettingsWithReviews(), 8)
  await triggerChange(findById("operation-birthday"), { value: "3" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")

  // Post-commit 503/uncertain response retains draft & locks save (pending review)
  await click(findButton("保存运营设置"))
  const saveDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog")!
  await submitDialogForm(saveDialog)
  assert.equal(putCalls.length, 1)

  await click(findButton("返回", saveDialog))
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.ok(nodeText(doc.body).includes("保存结果待核对，请重新读取当前配置后再操作。"))
  assert.equal(isDisabled(findById("operation-birthday")), true)
  assert.equal(isDisabled(findButton("保存运营设置")), true)
  assert.equal(reviewsMod.pendingReviews().length, 1)
  assert.ok(nodeText(doc.body).includes("运营设置 保存 · 结果待核对"))

  // Failed reread retains draft and locks
  const pendingAlert1 = allElements(doc.body).find(
    (el) => el.getAttribute("role") === "alert" && nodeText(el).includes("保存结果待核对"),
  )!
  assert.ok(pendingAlert1, "expected 保存结果待核对 alert")
  await click(findButton("重试", pendingAlert1))
  assert.equal(getAttempt, 2)
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "3")
  assert.ok(nodeText(doc.body).includes("读取配置失败"))
  assert.ok(nodeText(doc.body).includes("保存结果待核对，请重新读取当前配置后再操作。"))
  assert.equal(isDisabled(findById("operation-birthday")), true)
  assert.equal(isDisabled(findButton("保存运营设置")), true)

  // Successful reread applies the saved snapshot while retaining shared pending-review block
  const pendingAlert2 = allElements(doc.body).find(
    (el) => el.getAttribute("role") === "alert" && nodeText(el).includes("保存结果待核对"),
  )!
  assert.ok(pendingAlert2, "expected 保存结果待核对 alert")
  await click(findButton("重试", pendingAlert2))
  assert.equal(getAttempt, 3)
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "4")
  assert.equal(nodeText(doc.body).includes("保存结果待核对，请重新读取当前配置后再操作。"), false)
  assert.ok(nodeText(doc.body).includes("配置已与读取快照一致"))
  assert.equal(reviewsMod.pendingReviews().length, 1)
  assert.equal(isDisabled(findById("operation-birthday")), true)
  assert.equal(isDisabled(findButton("保存运营设置")), true)

  // Explicit 核对后解除 unlocks without issuing another PUT
  await click(findButton("核对后解除"))
  const ackDialog = allElements(doc.body).find((el) => el.getAttribute("role") === "dialog" && nodeText(el).includes("解除结果待核对限制"))!
  assert.ok(ackDialog, "acknowledge review dialog must open")
  const ackCheckbox = allElements(ackDialog).find(isCheckbox)!
  await triggerChange(ackCheckbox, { checked: true })
  await submitDialogForm(ackDialog)

  assert.equal(putCalls.length, 1, "核对后解除 must not issue another PUT")
  assert.equal(reviewsMod.pendingReviews().length, 0)
  assert.equal(isDisabled(findById("operation-birthday")), false)

  await triggerChange(findById("operation-birthday"), { value: "5" })
  assert.equal(String((findById("operation-birthday") as unknown as { value?: string | number }).value), "5")
  assert.equal(isDisabled(findButton("保存运营设置")), false)
})
