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
    hash: "#/user-groups",
    href: "http://admin.pilot.localhost/#/user-groups",
  },
})
Object.assign(fixture.window, { setTimeout, clearTimeout })

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const selectStubId = "\0test-user-groups-ui-select-stub"
const dialogStubId = "\0test-user-groups-ui-dialog-stub"

const uiStubPlugin: Plugin = {
  name: "test-user-groups-ui-stubs",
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
  plugins: [uiStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router", "sonner"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const groupsMod = await server.ssrLoadModule("/src/pages/UserGroups.tsx")
const { MemoryRouter } = await server.ssrLoadModule("react-router")

const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  sharedMod.clearSession("admin")
})

function loginAdmin() {
  sharedMod.persistSession("admin", {
    store_slug: "shenglang",
    token: "tok-1",
    refresh: "ref-1",
    user: { id: 10, username: "admin1", role: "admin", permissions: ["engagement:edit"] },
  })
}

function renderPage() {
  return createElement(MemoryRouter, { initialEntries: ["/user-groups"] }, createElement(groupsMod.default))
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
  const found = allElements(root).find(
    (node) => node.tagName === "BUTTON" && nodeText(node) === label,
  )
  assert.ok(found, `missing exact button "${label}"\n${nodeText(root)}`)
  return found
}

function findById(id: string): DomElement {
  const found = allElements(doc.body).find((node) => node.getAttribute("id") === id)
  assert.ok(found, `missing element #${id}`)
  return found
}

function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find((name) => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted element <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `missing React props for ${key}`)
  return props
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(8)
}

async function triggerChange(node: DomElement, value: string) {
  const props = reactProps(node)
  assert.equal(typeof props.onChange, "function", `missing onChange on <${node.tagName}>`)
  await act(async () => {
    ;(props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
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
  await flush(12)
}

function jsonResponse(data: unknown, status = 200, msg = status < 400 ? "ok" : "request failed") {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg, data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

interface RecordedPost {
  body: { name: string; client_request_id: string }
}

function installGroupsApi(options: {
  onPost?: (body: RecordedPost["body"], attempt: number) => Response | Promise<Response>
  groups?: () => Array<{ id: number; name: string }>
  denied?: boolean | (() => boolean)
} = {}) {
  const posts: RecordedPost[] = []
  let createAttempt = 0
  const denied = () => typeof options.denied === "function" ? options.denied() : !!options.denied
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (method === "GET" && url.includes("/api/admin/user-groups/") && !url.includes("/members/")) {
      if (denied()) return jsonResponse(null, 403, "缺少当前门店的群操作授权")
      const list = options.groups ? options.groups() : []
      return jsonResponse({ list, total: list.length, page: 1, page_size: 10 })
    }
    if (method === "POST" && url.includes("/api/admin/user-groups/")) {
      createAttempt += 1
      const body = JSON.parse(String(init?.body ?? "{}")) as RecordedPost["body"]
      posts.push({ body })
      if (options.onPost) return options.onPost(body, createAttempt)
      return jsonResponse({ group_id: 71, id: 71 })
    }
    if (method === "GET" && url.includes("/members/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    if (method === "GET" && url.includes("/api/admin/club/content/")) {
      return jsonResponse([])
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch
  return posts
}

function storedCreateRecords() {
  const storage = fixture.sessionStorage
  assert.ok(storage, "sessionStorage fixture must exist")
  const records: Array<{ key: string; value: Record<string, unknown> }> = []
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index)
    assert.ok(key)
    if (key.startsWith("pilot:admin:group-create:")) {
      records.push({ key, value: JSON.parse(storage.getItem(key) ?? "null") as Record<string, unknown> })
    }
  }
  return records
}

test("建群响应丢失后返回、重开和刷新仍用原号原名称核对，不新建同名群", async () => {
  loginAdmin()
  let created: { id: number; name: string } | null = null
  const posts = installGroupsApi({
    groups: () => created ? [created] : [],
    onPost: (body, attempt) => {
      if (!created) created = { id: 71, name: body.name }
      if (attempt === 1) throw new Error("network down")
      return jsonResponse({ group_id: created.id, id: created.id })
    },
  })
  const first = await fixture.mount(renderPage(), 8)
  await click(findExactButton("新建群"))
  await triggerChange(findById("create-user-group-name"), "  周末活动群  ")
  await submitDialogForm()

  assert.equal(posts.length, 1)
  const original = posts[0].body
  assert.equal(original.name, "周末活动群")
  assert.match(original.client_request_id, /^group-create-/)
  const stored = storedCreateRecords()
  assert.equal(stored.length, 1)
  assert.deepEqual(stored[0]?.value, {
    version: 1,
    storeSlug: "shenglang",
    sessionId: sharedMod.getSession("admin").sessionId,
    name: original.name,
    client_request_id: original.client_request_id,
  })
  assert.equal(JSON.stringify(stored[0]?.value).includes("tok-1"), false)
  assert.equal(nodeText(doc.body).includes("网络中断"), true)
  assert.equal(reactProps(findById("create-user-group-name")).readOnly, true)
  assert.ok(findExactButton("核对原建群"))
  assert.ok(findExactButton("返回"))

  await click(findExactButton("返回"))
  assert.ok(nodeText(doc.body).includes("「周末活动群」的建群结果待核对"))
  assert.ok(findExactButton("核对原建群"))
  assert.equal(posts.length, 1)

  await first.close()
  await fixture.mount(renderPage(), 8)
  assert.ok(nodeText(doc.body).includes("「周末活动群」的建群结果待核对"))
  await click(findExactButton("核对原建群"))
  const reopenedInput = findById("create-user-group-name")
  assert.equal(reactProps(reopenedInput).value, "周末活动群")
  assert.equal(reactProps(reopenedInput).readOnly, true)
  assert.ok(nodeText(doc.body).includes("核对原建群"))
  await submitDialogForm()
  await flush(10)

  assert.equal(posts.length, 2)
  assert.deepEqual(posts[1].body, original, "核对只重放原请求号和原名称")
  assert.equal(storedCreateRecords().length, 0, "核对成功后清除待核对记录")
  assert.equal(nodeText(doc.body).includes("周末活动群"), true)
  assert.equal(nodeText(doc.body).includes("当前成员"), true)
})

test("待核时顶部直接核对原建群，只保留一处可断行状态", async () => {
  loginAdmin()
  const longName = "长".repeat(80)
  installGroupsApi({
    groups: () => [],
    onPost: () => {
      throw new Error("network down")
    },
  })
  await fixture.mount(renderPage(), 8)
  await click(findExactButton("新建群"))
  await triggerChange(findById("create-user-group-name"), longName)
  await submitDialogForm()
  await click(findExactButton("返回"))

  const status = allElements(doc.body).find(
    (node) => node.getAttribute("role") === "status" && nodeText(node).includes(`「${longName}」的建群结果待核对`),
  )
  assert.ok(status, `missing pending create status\n${nodeText(doc.body)}`)
  assert.ok(status.getAttribute("class")?.includes("[overflow-wrap:anywhere]"))
  assert.equal(
    allElements(doc.body).filter((node) => node.tagName === "BUTTON" && nodeText(node) === "核对原建群").length,
    1,
  )
  assert.equal(
    allElements(doc.body).some((node) => node.tagName === "BUTTON" && nodeText(node) === "新建群"),
    false,
  )

  await click(findExactButton("核对原建群"))
  const input = findById("create-user-group-name")
  assert.equal(reactProps(input).readOnly, true)
  assert.equal(reactProps(input).value, longName)
  assert.ok(findExactButton("核对原建群"))
})

test("建群返回确定性输入错误时保留原输入可改，并可新建请求重试", async () => {
  loginAdmin()
  let created: { id: number; name: string } | null = null
  const posts = installGroupsApi({
    groups: () => created ? [created] : [],
    onPost: (body, attempt) => {
      if (attempt === 1) return jsonResponse(null, 400, "群名称不符合要求")
      created = { id: 72, name: body.name }
      return jsonResponse({ group_id: created.id, id: created.id })
    },
  })
  await fixture.mount(renderPage(), 8)
  await click(findExactButton("新建群"))
  await triggerChange(findById("create-user-group-name"), "  待修改群  ")
  await submitDialogForm()

  assert.equal(posts.length, 1)
  assert.equal(nodeText(doc.body).includes("群名称不符合要求"), true)
  const input = findById("create-user-group-name")
  assert.equal(reactProps(input).readOnly, false)
  assert.equal(reactProps(input).value, "  待修改群  ")
  assert.equal(storedCreateRecords().length, 0)
  assert.ok(findExactButton("新建群"))

  await triggerChange(input, "修改后的群")
  await submitDialogForm()
  assert.equal(posts.length, 2)
  assert.equal(posts[1].body.name, "修改后的群")
  assert.notEqual(posts[1].body.client_request_id, posts[0].body.client_request_id)
  assert.equal(nodeText(doc.body).includes("修改后的群"), true)
})

test("建群回执不完整时保留原请求待核对，重放仍用同一编号和名称", async () => {
  loginAdmin()
  let created: { id: number; name: string } | null = null
  const posts = installGroupsApi({
    groups: () => created ? [created] : [],
    onPost: (body, attempt) => {
      if (attempt === 1) return jsonResponse({}, 200)
      created = { id: 73, name: body.name }
      return jsonResponse({ group_id: created.id, id: created.id })
    },
  })
  await fixture.mount(renderPage(), 8)
  await click(findExactButton("新建群"))
  await triggerChange(findById("create-user-group-name"), "回执核对群")
  await submitDialogForm()

  assert.equal(posts.length, 1)
  assert.equal(nodeText(doc.body).includes("建群回执不完整"), true)
  assert.equal(reactProps(findById("create-user-group-name")).readOnly, true)
  assert.ok(findExactButton("核对原建群"))
  assert.equal(storedCreateRecords().length, 1)
  await submitDialogForm()
  assert.equal(posts.length, 2)
  assert.deepEqual(posts[1].body, posts[0].body)
  assert.equal(storedCreateRecords().length, 0)
  assert.equal(nodeText(doc.body).includes("回执核对群"), true)
})

test("损坏的会话存储阻止新建请求并给出核对提示", async () => {
  loginAdmin()
  const posts = installGroupsApi()
  const storage = fixture.sessionStorage
  assert.ok(storage)
  const sessionId = sharedMod.getSession("admin").sessionId
  storage.setItem(`pilot:admin:group-create:shenglang:${sessionId}`, "{")
  await fixture.mount(renderPage(), 8)

  assert.equal(nodeText(doc.body).includes("待核对建群记录无法读取"), true)
  assert.equal(isDisabled(findExactButton("新建群")), true)
  assert.equal(posts.length, 0)
  assert.equal(storage.getItem(`pilot:admin:group-create:shenglang:${sessionId}`), "{")
})

test("建群返回无权时清空原列表和弹窗，不打开原群", async () => {
  loginAdmin()
  let denied = false
  const posts = installGroupsApi({
    groups: () => denied ? [] : [{ id: 70, name: "旧群" }],
    denied: () => denied,
    onPost: () => {
      denied = true
      return jsonResponse(null, 403, "缺少当前门店的群操作授权")
    },
  })
  await fixture.mount(renderPage(), 8)
  assert.equal(nodeText(doc.body).includes("旧群"), true)
  await click(findExactButton("新建群"))
  await triggerChange(findById("create-user-group-name"), "越权建群")
  await submitDialogForm()

  assert.equal(posts.length, 1)
  assert.equal(nodeText(doc.body).includes("旧群"), false)
  assert.equal(nodeText(doc.body).includes("新建用户群"), false)
  assert.equal(storedCreateRecords().length, 0)
})
