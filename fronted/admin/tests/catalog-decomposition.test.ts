/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { createServer, type Plugin } from "vite"
import { createDomFixture, DomElement, DomEvent, DomNode } from "../../shared/tests/dom-fixture.ts"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"
import type { ResourceField, ResourceSpec } from "../src/pages/Catalog.tsx"

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/service-items",
    href: "http://admin.pilot.localhost/#/service-items",
  },
})
Object.assign(fixture.window, { setTimeout, clearTimeout })

const originalOptionsDescriptor = Object.getOwnPropertyDescriptor(DomElement.prototype, "options")
const originalClosestDescriptor = Object.getOwnPropertyDescriptor(DomElement.prototype, "closest")
function collectOptions(node: DomNode, out: DomElement[] = []): DomElement[] {
  for (const child of node.childNodes) {
    if (child instanceof DomElement) {
      if (child.tagName === "OPTION") out.push(child)
      collectOptions(child, out)
    }
  }
  return out
}
function matchesSimpleSelector(el: DomElement, selector: string): boolean {
  return selector.split(",").some((part) => {
    const trimmed = part.trim()
    if (!trimmed) return false
    const tagMatch = trimmed.match(/^([a-zA-Z0-9_-]+)/)
    if (tagMatch && el.tagName !== tagMatch[1]!.toUpperCase()) return false
    const attrMatches = trimmed.matchAll(/\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]/g)
    for (const m of attrMatches) {
      const attrName = m[1]!
      const expected = m[2]
      const actual = el.getAttribute(attrName)
      if (actual === null) return false
      if (expected !== undefined && actual !== expected) return false
    }
    return true
  })
}
Object.defineProperty(DomElement.prototype, "options", {
  configurable: true,
  get(this: DomElement) {
    return collectOptions(this)
  },
})
Object.defineProperty(DomElement.prototype, "closest", {
  configurable: true,
  value(this: DomElement, selector: string): DomElement | null {
    let cur: DomNode | null = this
    while (cur) {
      if (cur instanceof DomElement && matchesSimpleSelector(cur, selector)) return cur
      cur = cur.parentNode
    }
    return null
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const pagesDir = resolve(rootDir, "src/pages")
const catalogDir = resolve(pagesDir, "catalog")
const selectStubId = "\0test-catalog-ui-select-stub"
const dialogStubId = "\0test-catalog-ui-dialog-stub"
const switchStubId = "\0test-catalog-ui-switch-stub"
const alertDialogStubId = "\0test-catalog-ui-alert-dialog-stub"
const tabsStubId = "\0test-catalog-ui-tabs-stub"
const richTextStubId = "\0test-catalog-rich-text-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-catalog-decomposition-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) {
      return selectStubId
    }
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) {
      return dialogStubId
    }
    if (source === "@/components/ui/switch" || source.endsWith("/components/ui/switch") || source.endsWith("/components/ui/switch.tsx")) {
      return switchStubId
    }
    if (source === "@/components/ui/alert-dialog" || source.endsWith("/components/ui/alert-dialog") || source.endsWith("/components/ui/alert-dialog.tsx")) {
      return alertDialogStubId
    }
    if (source === "@/components/ui/tabs" || source.endsWith("/components/ui/tabs") || source.endsWith("/components/ui/tabs.tsx")) {
      return tabsStubId
    }
    if (source === "@/components/RichTextEditor" || source.endsWith("/components/RichTextEditor") || source.endsWith("/components/RichTextEditor.tsx")) {
      return richTextStubId
    }
    return null
  },
  load(id) {
    if (id === selectStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const SelectCtx = createContext(null)
        export function Select({ value, onValueChange, disabled, children }) {
          return createElement(SelectCtx.Provider, { value: { value, onValueChange, disabled } }, createElement("div", { "data-slot": "select", "data-value": value ?? "" }, children))
        }
        export function SelectGroup({ children }) { return createElement("div", { "data-slot": "select-group" }, children) }
        export function SelectValue({ placeholder }) {
          const ctx = useContext(SelectCtx)
          return createElement("span", { "data-slot": "select-value" }, ctx?.value || placeholder || "")
        }
        export function SelectTrigger({ children, ...props }) {
          const ctx = useContext(SelectCtx)
          return createElement("button", { type: "button", "data-slot": "select-trigger", disabled: ctx?.disabled, ...props }, children)
        }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectLabel({ children }) { return createElement("div", { "data-slot": "select-label" }, children) }
        export function SelectItem({ children, value }) {
          const ctx = useContext(SelectCtx)
          return createElement("button", { type: "button", "data-slot": "select-item", "data-value": value, disabled: ctx?.disabled, onClick: () => ctx?.onValueChange?.(value) }, children)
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
    if (id === switchStubId) {
      return `
        import { createElement } from "react"
        export function Switch({ id, name, checked = false, disabled = false, onCheckedChange, "aria-label": ariaLabel }) {
          return createElement("button", {
            id,
            name,
            type: "button",
            role: "switch",
            "aria-label": ariaLabel,
            "aria-checked": String(Boolean(checked)),
            disabled,
            onClick: () => { if (!disabled) onCheckedChange?.(!checked) },
          }, checked ? "ON" : "OFF")
        }
      `
    }
    if (id === alertDialogStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const AlertCtx = createContext(null)
        export function AlertDialog({ open = false, onOpenChange, children }) {
          if (!open) return null
          return createElement(AlertCtx.Provider, { value: { onOpenChange } }, createElement("div", { "data-slot": "alert-dialog", role: "alertdialog" }, children))
        }
        export function AlertDialogContent({ children }) { return createElement("div", { "data-slot": "alert-dialog-content" }, children) }
        export function AlertDialogHeader({ children }) { return createElement("div", null, children) }
        export function AlertDialogFooter({ children }) { return createElement("div", null, children) }
        export function AlertDialogTitle({ children }) { return createElement("h2", null, children) }
        export function AlertDialogDescription({ children }) { return createElement("p", null, children) }
        export function AlertDialogAction({ children, onClick }) {
          const ctx = useContext(AlertCtx)
          return createElement("button", { type: "button", onClick: (e) => { onClick?.(e); ctx?.onOpenChange?.(false) } }, children)
        }
        export function AlertDialogCancel({ children, onClick }) {
          const ctx = useContext(AlertCtx)
          return createElement("button", { type: "button", onClick: (e) => { onClick?.(e); ctx?.onOpenChange?.(false) } }, children)
        }
      `
    }
    if (id === tabsStubId) {
      return `
        import { createContext, createElement, useContext } from "react"
        const TabsCtx = createContext(null)
        export function Tabs({ value, onValueChange, children }) {
          return createElement(TabsCtx.Provider, { value: { value, onValueChange } }, createElement("div", { "data-slot": "tabs", "data-value": value }, children))
        }
        export function TabsList({ children, className }) { return createElement("div", { role: "tablist", className }, children) }
        export function TabsTrigger({ value, children }) {
          const ctx = useContext(TabsCtx)
          return createElement("button", { type: "button", role: "tab", "aria-selected": String(ctx?.value === value), onClick: () => ctx?.onValueChange?.(value) }, children)
        }
        export function TabsContent({ value, children }) {
          const ctx = useContext(TabsCtx)
          if (ctx?.value !== value) return null
          return createElement("div", { role: "tabpanel" }, children)
        }
      `
    }
    if (id === richTextStubId) {
      return `
        import { createElement } from "react"
        export default function RichTextEditor({ value = "", onChange, label = "图文内容", disabled = false }) {
          return createElement("textarea", {
            "aria-label": label,
            value,
            disabled,
            onChange: (event) => onChange?.(event.target.value),
          })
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
const businessMod = await server.ssrLoadModule("/src/components/business.tsx")
const catalogMod = await server.ssrLoadModule("/src/pages/Catalog.tsx")
const primitivesMod = await server.ssrLoadModule("/src/pages/catalog/SourcePrimitives.tsx")
const resourcePageMod = await server.ssrLoadModule("/src/pages/catalog/ResourcePage.tsx")
const resourceEditorMod = await server.ssrLoadModule("/src/pages/catalog/ResourceEditor.tsx")
const resourceSpecsMod = await server.ssrLoadModule("/src/pages/catalog/resource-specs.tsx")
const servicesPageMod = await server.ssrLoadModule("/src/pages/catalog/ServicesPage.tsx")
const promotionsPageMod = await server.ssrLoadModule("/src/pages/catalog/PromotionsPage.tsx")
const couponsPageMod = await server.ssrLoadModule("/src/pages/catalog/CouponsPage.tsx")
const bannersPageMod = await server.ssrLoadModule("/src/pages/catalog/BannersPage.tsx")
const { MemoryRouter, Route, Routes, useLocation, useNavigate } = await server.ssrLoadModule("react-router")

const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
  if (originalOptionsDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "options")
  else Object.defineProperty(DomElement.prototype, "options", originalOptionsDescriptor)
  if (originalClosestDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "closest")
  else Object.defineProperty(DomElement.prototype, "closest", originalClosestDescriptor)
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

async function submitForm(dialogRoot: DomNode) {
  const form = allElements(dialogRoot).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing form")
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

const EXPECTED_VALUE_EXPORTS = [
  "BannersPage",
  "CouponsPage",
  "PromotionsPage",
  "ResourceEditor",
  "ResourcePage",
  "ServicesPage",
  "SourceDirectoryCard",
  "SourcePageHeader",
  "resourceSpecs",
  "useSourceReviewState",
] as const

const EXPECTED_TYPE_EXPORTS = ["ResourceField", "ResourceSpec"] as const

test("Catalog.tsx stays a thin barrel (<40 LOC) with isolated catalog/* submodules and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Catalog.tsx"),
    privateSubdir: catalogDir,
    maxFacadeLoc: 40,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: EXPECTED_VALUE_EXPORTS,
    expectedTypeExports: EXPECTED_TYPE_EXPORTS,
  })
  assert.ok(result.privateFiles.length > 0)
  assert.deepEqual(result.facadeValueExports, [...EXPECTED_VALUE_EXPORTS])
  assert.deepEqual(result.facadeTypeExports, [...EXPECTED_TYPE_EXPORTS])
})

test("Catalog.tsx preserves all 10 value exports and 2 type exports with identical references", () => {
  assert.deepEqual(Object.keys(catalogMod).sort(), [...EXPECTED_VALUE_EXPORTS])

  assert.equal(catalogMod.useSourceReviewState, primitivesMod.useSourceReviewState)
  assert.equal(catalogMod.SourcePageHeader, primitivesMod.SourcePageHeader)
  assert.equal(catalogMod.SourceDirectoryCard, primitivesMod.SourceDirectoryCard)
  assert.equal(catalogMod.ResourcePage, resourcePageMod.ResourcePage)
  assert.equal(catalogMod.ResourceEditor, resourceEditorMod.ResourceEditor)
  assert.equal(catalogMod.resourceSpecs, resourceSpecsMod.resourceSpecs)
  assert.equal(catalogMod.ServicesPage, servicesPageMod.ServicesPage)
  assert.equal(catalogMod.PromotionsPage, promotionsPageMod.PromotionsPage)
  assert.equal(catalogMod.CouponsPage, couponsPageMod.CouponsPage)
  assert.equal(catalogMod.BannersPage, bannersPageMod.BannersPage)

  const sampleField: ResourceField = { key: "name", label: "名称", required: true }
  const sampleSpec: ResourceSpec = catalogMod.resourceSpecs["boss-types"]
  assert.equal(sampleField.key, "name")
  assert.equal(sampleSpec.resource, "boss-types")
  assert.deepEqual(Object.keys(catalogMod.resourceSpecs).sort(), [
    "achievements",
    "announcements",
    "boss-types",
    "escort-levels",
    "gameplays",
    "support-cards",
  ])
})

test("useSourceReviewState scopes locking and sending state to the matching review prefix", async () => {
  loginAdmin(["service:view"])
  let observed = { locked: false, sending: false }
  function ReviewProbe({ prefix }: { prefix: string }) {
    observed = catalogMod.useSourceReviewState(prefix)
    return createElement("div", { "data-locked": String(observed.locked), "data-sending": String(observed.sending) })
  }

  await fixture.mount(createElement(ReviewProbe, { prefix: "/admin/promotions/" }), 4)
  assert.deepEqual(observed, { locked: false, sending: false })

  const promoStorageKey = "pilot:store:shenglang:pilot:fronted:admin:review:10:/admin/promotions/1/"
  localStorage.setItem(
    promoStorageKey,
    JSON.stringify({
      key: "/admin/promotions/1/",
      storeSlug: "shenglang",
      description: "促销待核对",
      path: "/promotions",
      startedAt: "2026-12-11T09:00:00Z",
    }),
  )
  await act(async () => {
    window.dispatchEvent(new DomEvent("pilot:admin-reviews"))
    await settle()
  })
  assert.equal(observed.locked, true)

  localStorage.removeItem(promoStorageKey)
  localStorage.setItem(
    "pilot:store:shenglang:pilot:fronted:admin:review:10:/admin/banners/1/",
    JSON.stringify({
      key: "/admin/banners/1/",
      storeSlug: "shenglang",
      description: "其他资源核对",
      path: "/banners",
      startedAt: "2026-12-11T09:00:00Z",
    }),
  )
  await act(async () => {
    window.dispatchEvent(new DomEvent("storage"))
    await settle()
  })
  assert.equal(observed.locked, false)
})

test("ResourcePage preserves cross-page ResourceSpec rendering, gameplay service links, and boss-types delete-only notice", async () => {
  loginAdmin(["service:view", "boss_type:view", "boss_type:delete"])
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/gameplays/")) {
      return jsonResponse({
        list: [
          {
            id: 12,
            name: "护航标准单",
            code: "escort-std",
            kind: "STANDARD",
            subtitle: "全程陪打",
            theme: "custom",
            service_count: 3,
            sort_order: 1,
            is_active: true,
            is_archived: false,
          },
        ],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    if (url.includes("/admin/boss-types/")) {
      return jsonResponse({
        list: [{ id: 1, name: "钻石老板", code: "VIP", discount_rate: 90, remark: "9折", sort_order: 1, is_active: true }],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  const gameplayMount = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/gameplays"] },
      createElement(catalogMod.ResourcePage, { spec: catalogMod.resourceSpecs.gameplays }),
    ),
    8,
  )
  const gameplayText = nodeText(doc.body)
  assert.ok(gameplayText.includes("玩法配置"))
  assert.ok(gameplayText.includes("护航标准单"))
  const link = allElements(doc.body).find((node) => node.tagName === "A" && nodeText(node).includes("配置商品"))
  assert.ok(link, "gameplays row should render 配置商品 link when user has service:view")
  assert.equal(link.getAttribute("href"), "/service-items?gameplay=12")
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("新增玩法")),
    false,
    "read-only service:view user must not see 新增玩法 button",
  )
  await gameplayMount.close()

  await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/boss-types"] },
      createElement(catalogMod.ResourcePage, { spec: catalogMod.resourceSpecs["boss-types"] }),
    ),
    8,
  )
  assert.ok(nodeText(doc.body).includes("当前可查看、删除老板分级。"))
  assert.ok(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("删除")))
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("新增老板分级")),
    false,
  )
})

test("PromotionsPage enforces read-only permission gating and preserves transform date validation", async () => {
  loginAdmin(["promotion:view"])
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/promotions/")) {
      return jsonResponse({
        list: [
          {
            id: 5,
            title: "周末直降",
            scope: "ALL",
            discount_rate: 88,
            start_at: "2026-12-01T10:00:00Z",
            end_at: "2026-12-31T10:00:00Z",
            priority: 1,
            is_active: true,
          },
        ],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    if (url.includes("/admin/options/service-categories/") || url.includes("/admin/options/service-items/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  const readOnlyMount = await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/promotions"] }, createElement(catalogMod.PromotionsPage)),
    8,
  )
  assert.ok(nodeText(doc.body).includes("促销活动"))
  assert.ok(nodeText(doc.body).includes("周末直降"))
  assert.ok(nodeText(doc.body).includes("当前为仅查看权限"))
  assert.ok(nodeText(doc.body).includes("可筛选并核对促销活动，编辑与处理操作需要对应授权。"))
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("新增")),
    false,
  )
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node) === "编辑"),
    false,
  )
  await readOnlyMount.close()

  loginAdmin(["promotion:view", "promotion:edit"])
  let postAttempted = false
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.includes("/admin/promotions/") && (!init?.method || init.method === "GET")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (url.includes("/admin/options/service-categories/") || url.includes("/admin/options/service-items/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    postAttempted = true
    return jsonResponse({})
  }) as typeof fetch

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/promotions"] }, createElement(catalogMod.PromotionsPage)),
    8,
  )
  await click(findButton("新增"))
  const dialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  const titleInput = allElements(dialog).find((node) => node.getAttribute("id") === "field-title")!
  const startInput = allElements(dialog).find((node) => node.getAttribute("id") === "field-start_at")!
  const endInput = allElements(dialog).find((node) => node.getAttribute("id") === "field-end_at")!
  await triggerChange(titleInput, { value: "跨年特惠" })
  await triggerChange(startInput, { value: "2026-12-30T10:00" })
  await triggerChange(endInput, { value: "2026-12-29T10:00" })
  await submitForm(dialog)
  assert.equal(postAttempted, false)
  assert.ok(nodeText(dialog).includes("结束时间须晚于开始时间。"))
})

test("ServicesPage preserves gameplay deep link first request, dual-provider display, read-only gating, and e774 fix", async () => {
  const requests: string[] = []
  const serviceRows = [
    {
      id: 21,
      name: "双陪摸金尊享",
      description: "双人护航服务",
      game_category: 1,
      game_category_name: "三角洲",
      service_category: 2,
      service_category_name: "护航",
      gameplay: 7,
      gameplay_name: "机密护航",
      price: 500,
      coin_units_per_coin: 10,
      price_unit: "小时",
      billing_provider_count: 2,
      purchase_mode: "DIRECT",
      commission_policy: "REGULAR",
      commission_override: false,
      is_active: true,
      is_gift: false,
      is_addon: false,
      sort_order: 1,
    },
  ]

  function installServiceFetch() {
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input)
      requests.push(url)
      if (url.includes("/admin/service-items/")) {
        return jsonResponse({ list: serviceRows, total: 1, page: 1, page_size: 10, coin_units_per_coin: 10 })
      }
      if (url.includes("/admin/options/gameplays/")) {
        return jsonResponse([
          { id: 7, name: "机密护航" },
          { id: 8, name: "绝密护航" },
        ])
      }
      if (url.includes("/admin/options/game-categories/") || url.includes("/admin/game-categories/")) {
        return jsonResponse({ list: [{ id: 1, name: "三角洲", remark: "FPS", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
      }
      if (url.includes("/admin/options/service-categories/") || url.includes("/admin/service-categories/")) {
        return jsonResponse({ list: [{ id: 2, name: "护航", remark: "主类", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
      }
      if (url.includes("/admin/options/escort-levels/")) {
        return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
      }
      throw new Error(`unexpected fetch: ${url}`)
    }) as typeof fetch
  }

  // 1. Read-only view with deep link ?gameplay=7&config=games
  loginAdmin(["service:view"])
  installServiceFetch()
  const roMount = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/service-items?gameplay=7&config=games"] },
      createElement(
        Routes,
        null,
        createElement(Route, {
          path: "/service-items",
          element: createElement("div", null, createElement(LocationProbe), createElement(catalogMod.ServicesPage)),
        }),
      ),
    ),
    8,
  )
  const firstServiceReq = requests.find((url) => url.includes("/admin/service-items/"))
  assert.ok(firstServiceReq, "expected first /admin/service-items/ request")
  assert.ok(firstServiceReq.includes("gameplay=7"), `expected gameplay=7 in first request, got ${firstServiceReq}`)

  const bodyText = nodeText(doc.body)
  assert.ok(bodyText.includes("双陪摸金尊享"))
  assert.ok(bodyText.includes("50 浪花"))
  assert.ok(bodyText.includes("双陪合计 100 浪花"))
  assert.ok(bodyText.includes("双陪"))
  assert.ok(bodyText.includes("当前为仅查看权限"))
  assert.ok(bodyText.includes("可筛选并核对服务商品，编辑与处理操作需要对应授权。"))
  assert.equal(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("新增服务项")), false)
  assert.equal(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("编辑套餐")), false)
  assert.equal(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("删除")), false)
  assert.equal(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("游戏类目")), false)
  assert.equal(
    allElements(doc.body).some((node) => node.getAttribute("data-slot") === "dialog-content"),
    false,
    "read-only user must not open games/categories config dialog even when ?config=games is in URL",
  )

  // Fixed #52 e774 behavior: selecting gameplay "8" while ?gameplay=7 is in URL updates local selection and triggers a GET with gameplay=8
  const reqCountBeforeSelect = requests.length
  const gameplayOption8 = allElements(doc.body).find(
    (node) => node.getAttribute("data-slot") === "select-item" && node.getAttribute("data-value") === "8",
  )!
  await click(gameplayOption8)
  const selectTrigger = allElements(doc.body).find((node) => node.getAttribute("id") === "service-gameplay")!
  assert.equal(nodeText(selectTrigger), "8", "selecting gameplay 8 must update displayed selection even with ?gameplay=7 in URL")
  const serviceReqsAfterSelect = requests.slice(reqCountBeforeSelect).filter((url) => url.includes("/admin/service-items/"))
  assert.ok(
    serviceReqsAfterSelect.some((url) => new URL(url, "http://admin.pilot.localhost").searchParams.get("gameplay") === "8"),
    `expected /admin/service-items/ GET with gameplay=8 after selection, got ${JSON.stringify(serviceReqsAfterSelect)}`,
  )
  await roMount.close()
})

test("ServicesPage preserves editor draft discard & reopening and independent game/category dialogs with gameplay preserved", async () => {
  const serviceRows = [
    {
      id: 21,
      name: "双陪摸金尊享",
      description: "双人护航服务",
      game_category: 1,
      game_category_name: "三角洲",
      service_category: 2,
      service_category_name: "护航",
      gameplay: 7,
      gameplay_name: "机密护航",
      price: 500,
      coin_units_per_coin: 10,
      price_unit: "小时",
      billing_provider_count: 2,
      purchase_mode: "DIRECT",
      commission_policy: "REGULAR",
      commission_override: false,
      is_active: true,
      is_gift: false,
      is_addon: false,
      sort_order: 1,
    },
  ]
  loginAdmin(["service:view", "service:edit"])
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/service-items/")) {
      return jsonResponse({ list: serviceRows, total: 1, page: 1, page_size: 10, coin_units_per_coin: 10 })
    }
    if (url.includes("/admin/options/gameplays/")) {
      return jsonResponse([
        { id: 7, name: "机密护航" },
        { id: 8, name: "绝密护航" },
      ])
    }
    if (url.includes("/admin/options/game-categories/") || url.includes("/admin/game-categories/")) {
      return jsonResponse({ list: [{ id: 1, name: "三角洲", remark: "FPS", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
    }
    if (url.includes("/admin/options/service-categories/") || url.includes("/admin/service-categories/")) {
      return jsonResponse({ list: [{ id: 2, name: "护航", remark: "主类", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
    }
    if (url.includes("/admin/options/escort-levels/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch
  await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/service-items?gameplay=7"] },
      createElement(
        Routes,
        null,
        createElement(Route, {
          path: "/service-items",
          element: createElement("div", null, createElement(LocationProbe), createElement(catalogMod.ServicesPage)),
        }),
      ),
    ),
    8,
  )

  await click(findButton("编辑套餐"))
  let editorDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  const nameInput = allElements(editorDialog).find((node) => node.getAttribute("id") === "field-name")!
  assert.equal(reactProps(nameInput).value, "双陪摸金尊享")
  await triggerChange(nameInput, { value: "未保存的草稿商品名" })
  assert.equal(reactProps(nameInput).value, "未保存的草稿商品名")

  await click(findButton("返回", editorDialog))
  const discardDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "alert-dialog")!
  assert.ok(nodeText(discardDialog).includes("放弃当前填写内容？"))
  await click(findButton("放弃并关闭", discardDialog))

  await click(findButton("编辑套餐"))
  editorDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  const reopenedNameInput = allElements(editorDialog).find((node) => node.getAttribute("id") === "field-name")!
  assert.equal(reactProps(reopenedNameInput).value, "双陪摸金尊享")
  await click(findButton("返回", editorDialog))

  // Independent game-categories dialog preserves gameplay=7
  await click(findButton("游戏类目"))
  const gamesDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  assert.ok(nodeText(gamesDialog).includes("游戏类目"))
  assert.ok(nodeText(gamesDialog).includes("三角洲"))
  assert.ok(nodeText(allElements(doc.body).find((n) => n.getAttribute("data-testid") === "location-probe")!).includes("gameplay=7"))
  await click(findButton("关闭配置", gamesDialog))
  assert.equal(nodeText(allElements(doc.body).find((n) => n.getAttribute("data-testid") === "location-probe")!), "/service-items?gameplay=7")
})

test("CouponsPage preserves configuration and claims tabs", async () => {
  loginAdmin(["coupon:view"])
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/coupons/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10, coin_units_per_coin: 10 })
    }
    if (url.includes("/admin/user-coupons/")) {
      return jsonResponse({
        list: [{ id: 1, user_name: "老板一号", coupon_name: "首单券", status_display: "未使用", order_no: "ORD-1" }],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/coupons"] }, createElement(catalogMod.CouponsPage)),
    8,
  )
  await click(findButton("领取与核销记录"))
  assert.ok(nodeText(doc.body).includes("优惠券领取与核销"))
  assert.ok(nodeText(doc.body).includes("老板一号"))
})

test("BannersPage preserves read-only permission boundaries", async () => {
  loginAdmin(["banner:view"])
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/banners/")) {
      return jsonResponse({
        list: [{ id: 9, title: "周年庆主图", link_type: "NONE", link_value: "", sort_order: 1, is_active: true }],
        total: 1,
        page: 1,
        page_size: 10,
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/banners"] }, createElement(catalogMod.BannersPage)),
    8,
  )
  assert.ok(nodeText(doc.body).includes("首页 Banner"))
  assert.ok(nodeText(doc.body).includes("周年庆主图"))
  assert.equal(allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node).includes("新增 Banner")), false)
})

for (const resource of ["banners", "lotteries"]) {
  test(`${resource} submits the draft filters together and clears them`, async () => {
    const banners = resource === "banners"
    const page = banners
      ? catalogMod.BannersPage
      : (await server.ssrLoadModule("/src/pages/operations/LotteriesPage.tsx")).LotteriesPage
    loginAdmin([banners ? "banner:view" : "engagement:view"])
    const requests: URLSearchParams[] = []
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost")
      if (url.pathname.endsWith(`/admin/${resource}/`)) requests.push(url.searchParams)
      else assert.ok(url.pathname.endsWith("/admin/club-rewards/"))
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }) as typeof fetch
    await fixture.mount(
      createElement(MemoryRouter, { initialEntries: [`/${resource}`] }, createElement(page)),
      8,
    )
    const initial = requests.length
    assert.ok(initial > 0)
    const input = allElements(doc.body).find(node => node.tagName === "INPUT")
    assert.ok(input)
    await triggerChange(input, { value: "  周年庆  " })
    if (banners) await click(findButton("外部链接"))
    await click(findButton(banners ? "停用" : "已暂停"))
    assert.equal(requests.length, initial)
    await submitForm(doc.body)
    const status = banners ? "is_active" : "enabled"
    const filters = requests.at(-1)!
    assert.equal(filters.get("keyword"), "周年庆")
    assert.equal(filters.get(status), "false")
    assert.equal(filters.get("link_type"), banners ? "URL" : null)
    assert.equal(filters.get("page"), "1")
    await click(findButton("清除筛选"))
    for (const key of ["keyword", "link_type", status]) assert.equal(requests.at(-1)!.has(key), false)
  })
}

test("ServicesPage gameplay filter handles unfiltered selection, prefilled switch/clear, config return, URL change, and back navigation", async () => {
  const requests: string[] = []
  const serviceRows = [
    {
      id: 21,
      name: "双陪摸金尊享",
      description: "双人护航服务",
      game_category: 1,
      game_category_name: "三角洲",
      service_category: 2,
      service_category_name: "护航",
      gameplay: 7,
      gameplay_name: "机密护航",
      price: 500,
      coin_units_per_coin: 10,
      price_unit: "小时",
      billing_provider_count: 2,
      purchase_mode: "DIRECT",
      commission_policy: "REGULAR",
      commission_override: false,
      is_active: true,
      is_gift: false,
      is_addon: false,
      sort_order: 1,
    },
  ]

  function installServiceFetch() {
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input)
      requests.push(url)
      if (url.includes("/admin/service-items/")) {
        return jsonResponse({ list: serviceRows, total: 1, page: 1, page_size: 10, coin_units_per_coin: 10 })
      }
      if (url.includes("/admin/options/gameplays/")) {
        return jsonResponse([
          { id: 7, name: "机密护航" },
          { id: 8, name: "绝密护航" },
          { id: 9, name: "摸金校准" },
        ])
      }
      if (url.includes("/admin/options/game-categories/") || url.includes("/admin/game-categories/")) {
        return jsonResponse({ list: [{ id: 1, name: "三角洲", remark: "FPS", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
      }
      if (url.includes("/admin/options/service-categories/") || url.includes("/admin/service-categories/")) {
        return jsonResponse({ list: [{ id: 2, name: "护航", remark: "主类", sort_order: 1, is_active: true }], total: 1, page: 1, page_size: 10 })
      }
      if (url.includes("/admin/options/escort-levels/")) {
        return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
      }
      if (url.includes("/admin/qualification-options/")) {
        return jsonResponse({ kinds: [], platforms: [], scopes: [] })
      }
      throw new Error(`unexpected fetch: ${url}`)
    }) as typeof fetch
  }

  function serviceRequestsSince(offset: number): URL[] {
    return requests
      .slice(offset)
      .filter((url) => url.includes("/admin/service-items/"))
      .map((url) => new URL(url, "http://admin.pilot.localhost"))
  }

  function gameplaySelectTrigger(): DomElement {
    const trigger = allElements(doc.body).find((node) => node.getAttribute("id") === "service-gameplay")
    assert.ok(trigger, "missing #service-gameplay trigger")
    return trigger
  }

  function gameplaySelectOption(value: string): DomElement {
    const option = allElements(doc.body).find(
      (node) => node.getAttribute("data-slot") === "select-item" && node.getAttribute("data-value") === value,
    )
    assert.ok(option, `missing gameplay select option "${value}"`)
    return option
  }

  let navigateFn: ((to: string | number) => void) | null = null
  function NavigateProbe() {
    navigateFn = useNavigate() as (to: string | number) => void
    return createElement(LocationProbe)
  }

  async function navigateTo(to: string | number) {
    assert.ok(navigateFn, "missing navigate function")
    await act(async () => {
      navigateFn!(to)
      await settle()
    })
    await flush(8)
  }

  // 1. Unfiltered initial URL -> select gameplay -> clear back to unfiltered via ALL
  loginAdmin(["service:view", "service:edit"])
  installServiceFetch()
  const unfilteredMount = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/service-items"] },
      createElement(
        Routes,
        null,
        createElement(Route, {
          path: "/service-items",
          element: createElement("div", null, createElement(NavigateProbe), createElement(catalogMod.ServicesPage)),
        }),
      ),
    ),
    8,
  )

  const initialUnfilteredReqs = serviceRequestsSince(0)
  assert.ok(initialUnfilteredReqs.length >= 1)
  assert.equal(initialUnfilteredReqs[0]!.searchParams.has("gameplay"), false)
  assert.equal(nodeText(gameplaySelectTrigger()), "ALL")

  let cursor = requests.length
  await click(gameplaySelectOption("8"))
  assert.equal(nodeText(gameplaySelectTrigger()), "8")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "8"),
    "selecting gameplay 8 from unfiltered URL must issue GET with gameplay=8",
  )

  // Config return from unfiltered URL preserves local gameplay selection "8"
  await click(findButton("服务分类"))
  const categoriesDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  assert.ok(nodeText(categoriesDialog).includes("服务分类"))
  await click(findButton("关闭配置", categoriesDialog))
  assert.equal(nodeText(gameplaySelectTrigger()), "8", "returning from category config must preserve local gameplay selection")

  // Navigating to a new ?gameplay=9 updates active filter, and navigating back returns to unfiltered
  cursor = requests.length
  await navigateTo("/service-items?gameplay=9")
  assert.equal(nodeText(gameplaySelectTrigger()), "9")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "9"),
    "navigating to ?gameplay=9 must issue GET with gameplay=9",
  )

  cursor = requests.length
  await navigateTo(-1)
  assert.equal(nodeText(gameplaySelectTrigger()), "ALL", "back navigation to /service-items must reset to unfiltered instead of keeping stale override")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => !url.searchParams.has("gameplay")),
    "back navigation to /service-items must issue unfiltered GET",
  )
  await unfilteredMount.close()

  // 2. Prefilled deep link (?gameplay=7) -> switch -> config return -> clear -> URL change -> back navigation
  requests.length = 0
  navigateFn = null
  const prefilledMount = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/service-items?gameplay=7"] },
      createElement(
        Routes,
        null,
        createElement(Route, {
          path: "/service-items",
          element: createElement("div", null, createElement(NavigateProbe), createElement(catalogMod.ServicesPage)),
        }),
      ),
    ),
    8,
  )

  const initialPrefilledReqs = serviceRequestsSince(0)
  assert.ok(initialPrefilledReqs.length >= 1)
  assert.equal(initialPrefilledReqs[0]!.searchParams.get("gameplay"), "7")
  assert.equal(nodeText(gameplaySelectTrigger()), "7")

  // Switch from 7 -> 8
  cursor = requests.length
  await click(gameplaySelectOption("8"))
  assert.equal(nodeText(gameplaySelectTrigger()), "8")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "8"),
    "switching gameplay from ?gameplay=7 to 8 must issue GET with gameplay=8",
  )

  // Config return from prefilled URL preserves locally switched gameplay "8"
  cursor = requests.length
  await click(findButton("游戏类目"))
  const gamesDialog = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  assert.ok(nodeText(gamesDialog).includes("游戏类目"))
  await click(findButton("关闭配置", gamesDialog))
  assert.equal(nodeText(gameplaySelectTrigger()), "8", "returning from game config must preserve switched gameplay 8")
  assert.equal(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "7"),
    false,
    "returning from game config must not revert to gameplay=7",
  )

  // Clear filter ("清除筛选") resets to unfiltered and issues unfiltered GET
  cursor = requests.length
  await click(findButton("清除筛选"))
  assert.equal(nodeText(gameplaySelectTrigger()), "ALL")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => !url.searchParams.has("gameplay")),
    "clearing filter from ?gameplay=7 must issue unfiltered GET",
  )

  // Navigate to new ?gameplay=9 then back to ?gameplay=7
  cursor = requests.length
  await navigateTo("/service-items?gameplay=9")
  assert.equal(nodeText(gameplaySelectTrigger()), "9")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "9"),
    "navigating to ?gameplay=9 must update active filter and issue GET with gameplay=9",
  )

  cursor = requests.length
  await navigateTo(-1)
  assert.equal(nodeText(gameplaySelectTrigger()), "7", "back navigation to ?gameplay=7 must restore gameplay=7 instead of stale cleared filter")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => url.searchParams.get("gameplay") === "7"),
    "back navigation to ?gameplay=7 must issue GET with gameplay=7",
  )

  cursor = requests.length
  await click(gameplaySelectOption("ALL"))
  assert.equal(nodeText(gameplaySelectTrigger()), "ALL")
  assert.ok(
    serviceRequestsSince(cursor).some((url) => !url.searchParams.has("gameplay")),
    "selecting ALL option from ?gameplay=7 must issue unfiltered GET",
  )
  await prefilledMount.close()
})

test("shared column alignment keeps explicit priority, field coverage and ID monospacing", () => {
  const align = (key: string, extra: Record<string, unknown> = {}) =>
    businessMod.columnAlignment({ key, label: key, ...extra })
  assert.equal(align("status"), "text-center")
  assert.equal(align("review_status"), "text-center")
  assert.equal(align("is_active"), "text-center")
  assert.equal(align("is_verified"), "text-center")
  assert.equal(align("amount"), "text-right tabular-nums")
  assert.equal(align("amount_fen"), "text-right tabular-nums")
  assert.equal(align("member_count"), "text-right tabular-nums")
  assert.equal(align("account"), "text-left")
  assert.equal(align("buyer_account"), "text-left")
  assert.equal(align("user_account"), "text-left")
  assert.equal(align("discount"), "text-left")
  assert.equal(align("deposit_paid"), "text-right tabular-nums")
  assert.equal(align("total_cost"), "text-right tabular-nums")
  assert.equal(align("refund_rate"), "text-right tabular-nums")
  assert.equal(align("refund_ratio"), "text-right tabular-nums")
  assert.equal(align("refund_quantity"), "text-right tabular-nums")
  assert.equal(align("order_no"), "text-left whitespace-nowrap tabular-nums")
  assert.equal(align("actions"), "text-right whitespace-nowrap [&>*]:justify-end")
  assert.equal(align("amount", { label: "操作" }), "text-right whitespace-nowrap [&>*]:justify-end")
  assert.equal(align("amount", { align: "left" }), "text-left")
  assert.equal(align("amount", { className: "text-center" }), "")
  assert.equal(align("amount", { className: "tabular-nums" }), "text-right tabular-nums")
  assert.equal(align("actions", { align: "center" }), "text-center whitespace-nowrap [&>*]:justify-end")
  assert.equal(align("order_no", { align: "right" }), "text-right whitespace-nowrap tabular-nums")
})
