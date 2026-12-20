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
    hash: "#/club-claims",
    href: "http://admin.pilot.localhost/#/club-claims",
  },
})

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
const selectStubId = "\0test-operations-ui-select-stub"
const dialogStubId = "\0test-operations-ui-dialog-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-operations-ui-wrapper-stubs",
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
const operationsMod = await server.ssrLoadModule("/src/pages/Operations.tsx")
const { MemoryRouter, Route, Routes } = await server.ssrLoadModule("react-router")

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

function findButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.tagName === "BUTTON" && nodeText(node).includes(label),
  )
  assert.ok(found, `missing button containing "${label}"\n${nodeText(root)}`)
  return found
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(6)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "error", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

function installClaimsApiMock() {
  const requests: Array<{ method: string; url: string }> = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push({ method, url })
    if (method === "GET" && url.includes("/admin/club-claims/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (method === "GET" && url.includes("/admin/broadcasts/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch
  return requests
}

function parseQuery(requestUrl: string): URLSearchParams {
  return new URL(requestUrl, "http://admin.pilot.localhost").searchParams
}

function renderOperationsRouter(initialEntry: string) {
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
        path: "/club-claims",
        element: createElement(operationsMod.OperationPage, { section: "claims" }),
      }),
      createElement(Route, {
        path: "/broadcasts",
        element: createElement(operationsMod.OperationPage, { section: "feed" }),
      }),
      createElement(Route, {
        path: "/403",
        element: createElement("div", { "data-testid": "forbidden-page" }, "403 无权访问"),
      }),
    ),
  )
}

test("ClaimsPage applies deep-link search and needs_tag_review on the very first GET request", async () => {
  loginAdmin(["engagement:fulfill"])
  const requests = installClaimsApiMock()

  await fixture.mount(
    renderOperationsRouter("/club-claims?status=PENDING&search=VIP&needs_tag_review=1"),
    8,
  )

  const claimGets = requests.filter((req) => req.method === "GET" && req.url.includes("/admin/club-claims/"))
  assert.equal(claimGets.length, 1, "initial mount should issue exactly one GET /admin/club-claims/")

  const firstParams = parseQuery(claimGets[0].url)
  assert.equal(firstParams.get("status"), "PENDING")
  assert.equal(firstParams.get("search"), "VIP")
  assert.equal(firstParams.get("needs_tag_review"), "1")
  assert.equal(firstParams.get("page"), "1")

  const searchInput = allElements(doc.body).find(
    (node) => node.tagName === "INPUT" && (node as unknown as { value?: string }).value === "VIP",
  )
  assert.ok(searchInput, "search input should be prefilled with deep-link search value")

  await click(findButton("更多筛选"))
  const tagReviewCheckbox = allElements(doc.body).find(
    (node) =>
      node.tagName === "INPUT" &&
      ((node as unknown as { type?: string }).type === "checkbox" || node.getAttribute("type") === "checkbox") &&
      Boolean((node as unknown as { checked?: boolean }).checked),
  )
  assert.ok(tagReviewCheckbox, "needs_tag_review checkbox should be checked on initial load")
})

test("ClubOperationsPage legacy deep-link preserves search and needs_tag_review into ClaimsPage first GET", async () => {
  loginAdmin(["engagement:fulfill"])
  const requests = installClaimsApiMock()

  await fixture.mount(
    renderOperationsRouter("/club-operations?tab=claims&search=%E6%B5%B7%E6%B4%8B%E6%90%AD%E5%AD%90&needs_tag_review=1"),
    8,
  )

  const claimGets = requests.filter((req) => req.method === "GET" && req.url.includes("/admin/club-claims/"))
  assert.equal(claimGets.length, 1, "redirected legacy deep-link should issue one GET /admin/club-claims/")

  const firstParams = parseQuery(claimGets[0].url)
  assert.equal(firstParams.get("search"), "海洋搭子")
  assert.equal(firstParams.get("needs_tag_review"), "1")
  assert.equal(firstParams.has("status"), false)
})

test("ClaimsPage defaults to unfiltered GET when no URL search params are present", async () => {
  loginAdmin(["engagement:fulfill"])
  const requests = installClaimsApiMock()

  await fixture.mount(renderOperationsRouter("/club-claims"), 8)

  const claimGets = requests.filter((req) => req.method === "GET" && req.url.includes("/admin/club-claims/"))
  assert.equal(claimGets.length, 1)

  const firstParams = parseQuery(claimGets[0].url)
  assert.equal(firstParams.has("status"), false)
  assert.equal(firstParams.has("search"), false)
  assert.equal(firstParams.has("needs_tag_review"), false)
  assert.equal(firstParams.get("page"), "1")
  assert.equal(firstParams.get("page_size"), "10")
})

test("ClaimsPage preserves 403 permission boundary and zero claims GET requests when engagement:fulfill is absent", async () => {
  loginAdmin(["engagement:view"])
  const requests = installClaimsApiMock()

  const mount1 = await fixture.mount(
    renderOperationsRouter("/club-claims?status=PENDING&search=VIP&needs_tag_review=1"),
    8,
  )
  assert.ok(nodeText(doc.body).includes("403 无权访问"), "direct /club-claims without engagement:fulfill must redirect to /403")
  assert.equal(requests.length, 0, "unauthorized claims access must make zero API requests")
  await mount1.close()

  await fixture.mount(
    renderOperationsRouter("/club-operations?tab=claims&search=VIP&needs_tag_review=1"),
    8,
  )
  assert.ok(nodeText(doc.body).includes("403 无权访问"), "legacy /club-operations?tab=claims without engagement:fulfill must redirect to /403")
  assert.equal(requests.length, 0, "unauthorized legacy claims redirect must make zero API requests")
})

test("Operations.tsx preserves public exports and independent feed grant boundary", async () => {
  assert.equal(typeof operationsMod.default, "function")
  assert.equal(typeof operationsMod.OperationPage, "function")
  assert.equal(typeof operationsMod.CheckinPage, "function")

  loginAdmin([])
  const requests = installClaimsApiMock()
  // feed section checks ProviderFeedModeration independently and gates VisibilityRecords on engagement:view
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    requests.push({ method, url })
    return jsonResponse({ items: [], list: [], total: 0, page: 1, page_size: 10 })
  }) as typeof fetch

  await fixture.mount(renderOperationsRouter("/broadcasts"), 8)
  assert.equal(nodeText(doc.body).includes("403 无权访问"), false, "feed page must not redirect to /403 when lacking engagement:view")
  assert.equal(requests.some((req) => req.url.includes("/admin/broadcasts/")), false, "VisibilityRecords(feed) must stay gated behind engagement:view")
})
