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
    hash: "#/users",
    href: "http://admin.pilot.localhost/#/users",
  },
})
Object.assign(fixture.window, { setTimeout, clearTimeout })

const originalFocus = Object.getOwnPropertyDescriptor(DomElement.prototype, "focus")
Object.defineProperty(DomElement.prototype, "focus", {
  configurable: true,
  writable: true,
  value(this: DomElement, _options?: { preventScroll?: boolean }) {
    this.ownerDocument.activeElement = this
  },
})
const originalDisabled = Object.getOwnPropertyDescriptor(DomElement.prototype, "disabled")
Object.defineProperty(DomElement.prototype, "disabled", {
  configurable: true,
  get(this: DomElement): boolean {
    return this.hasAttribute("disabled")
  },
  set(this: DomElement, value: boolean) {
    if (value) this.setAttribute("disabled", "")
    else this.removeAttribute("disabled")
  },
})
const originalQuerySelectorAll = Object.getOwnPropertyDescriptor(DomElement.prototype, "querySelectorAll")
function isDescendantOf(element: DomElement, ancestor: DomElement): boolean {
  for (let current = element.parentNode; current; current = current.parentNode) {
    if (current === ancestor) return true
  }
  return false
}
Object.defineProperty(DomElement.prototype, "querySelectorAll", {
  configurable: true,
  writable: true,
  value(this: DomElement, selector: string): DomElement[] {
    return this.ownerDocument.querySelectorAll(selector).filter((element) => isDescendantOf(element, this))
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const selectStubId = "\0test-recruitment-select-stub"
const dialogStubId = "\0test-recruitment-dialog-stub"
const checkboxStubId = "\0test-recruitment-checkbox-stub"

const uiStubPlugin: Plugin = {
  name: "test-recruitment-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) return selectStubId
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) return dialogStubId
    if (source === "@/components/ui/checkbox" || source.endsWith("/components/ui/checkbox") || source.endsWith("/components/ui/checkbox.tsx")) return checkboxStubId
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
        export function DialogDescription({ children, className }) { return createElement("p", { "data-slot": "dialog-description", className }, children) }`
    }
    if (id === checkboxStubId) {
      return `import { createElement } from "react"
        export function Checkbox({ checked = false, onCheckedChange, disabled = false, id }) {
          return createElement("input", { id, type: "checkbox", disabled, checked: Boolean(checked),
            onChange: (event) => onCheckedChange?.(Boolean(event.target.checked)) })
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
const pageMod = await server.ssrLoadModule("/src/pages/people/RecruitmentPositions.tsx")
const { toast } = await server.ssrLoadModule("sonner")
const doc = fixture.document
const { flush, settle } = fixture
const originalFetch = globalThis.fetch
const originalToastSuccess = toast.success

after(async () => {
  await server.close()
  await fixture.teardown()
  if (originalFocus === undefined) Reflect.deleteProperty(DomElement.prototype, "focus")
  else Object.defineProperty(DomElement.prototype, "focus", originalFocus)
  if (originalDisabled === undefined) Reflect.deleteProperty(DomElement.prototype, "disabled")
  else Object.defineProperty(DomElement.prototype, "disabled", originalDisabled)
  if (originalQuerySelectorAll === undefined) Reflect.deleteProperty(DomElement.prototype, "querySelectorAll")
  else Object.defineProperty(DomElement.prototype, "querySelectorAll", originalQuerySelectorAll)
})

afterEach(async () => {
  await fixture.cleanup()
  doc.activeElement = doc.body
  globalThis.fetch = originalFetch
  toast.success = originalToastSuccess
  sharedMod.clearSession("admin")
})

function loginAdmin() {
  sharedMod.persistSession("admin", {
    store_slug: "shenglang",
    token: "tok-1",
    refresh: "ref-1",
    user: { id: 10, username: "admin1", role: "admin", permissions: ["recruitment:view", "recruitment:config"] },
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

function findDialog(): DomElement {
  const found = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")
  assert.ok(found, `missing dialog\n${nodeText(doc.body)}`)
  return found
}

function findButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => node.tagName === "BUTTON" && nodeText(node).includes(label))
  assert.ok(found, `missing button containing "${label}"\n${nodeText(root)}`)
  return found
}

function findById(id: string): DomElement {
  const found = allElements(doc.body).find((node) => node.getAttribute("id") === id)
  assert.ok(found, `missing element #${id}`)
  return found
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled")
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

async function changeInput(id: string, value: string) {
  const node = findById(id)
  const props = reactProps(node)
  assert.equal(typeof props.onChange, "function", `missing onChange on #${id}`)
  await act(async () => {
    ;(props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    await settle()
  })
  await flush(4)
}

async function submitForm() {
  const form = allElements(findDialog()).find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(10)
}

function jsonResponse(data: unknown, status = 200, msg = status < 400 ? "ok" : "error") {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg, data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

type Rule = {
  code: string; version: number; title: string; training_standard: string; assessment_standard: string
  validity_days: number; accepting: boolean; operator_account_id: number; created_at: string
}
interface RecordedRequest {
  method: string
  url: string
  body: Record<string, unknown> | null
}

function makeRule(patch: Partial<Rule> = {}): Rule {
  return {
    code: "coach", version: 1, title: "原岗位", training_standard: "原培训标准", assessment_standard: "原考核标准",
    validity_days: 180, accepting: true, operator_account_id: 10, created_at: "2026-12-20T10:00:00Z", ...patch,
  }
}

function saveRule(rules: Rule[], payload: Record<string, unknown>): Rule {
  const rule = makeRule({
    version: Number(payload.expected_version) + 1,
    title: String(payload.title),
    training_standard: String(payload.training_standard),
    assessment_standard: String(payload.assessment_standard),
    validity_days: Number(payload.validity_days),
    accepting: payload.accepting === true,
  })
  rules.splice(0, rules.length, rule)
  return rule
}

function installApi(initial: Rule[], options: {
  onPut?: (payload: Record<string, unknown>, attempt: number, rules: Rule[]) => Response | Promise<Response>
  onDetail?: (url: string, requests: RecordedRequest[]) => Response
} = {}) {
  const requests: RecordedRequest[] = []
  const rules = [...initial]
  let putAttempt = 0
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : null
    requests.push({ method, url, body })
    if (method === "GET" && url.includes("/recruitment/positions/") && !url.includes("/recruitment/positions/coach/"))
      return jsonResponse({ list: rules, total: rules.length, page: 1, page_size: 10 })
    if (method === "GET" && url.includes("/recruitment/positions/coach/")) {
      if (options.onDetail) return options.onDetail(url, requests)
      const version = Number(url.match(/version=(\d+)/)?.[1] ?? rules[0]?.version)
      const rule = rules.find((item) => item.version === version)
      return rule ? jsonResponse(rule) : jsonResponse(null, 404, "岗位或规则版本不存在")
    }
    if (method === "PUT" && url.includes("/recruitment/positions/coach/")) {
      putAttempt += 1
      if (options.onPut) return options.onPut(body ?? {}, putAttempt, rules)
      return jsonResponse(saveRule(rules, body ?? {}))
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }) as typeof fetch
  return { requests, rules }
}

function mountPage() {
  return fixture.mount(createElement(pageMod.RecruitmentPositions), 8)
}

function puts(requests: RecordedRequest[]) {
  return requests.filter((request) => request.method === "PUT")
}

test("list, create, edit and stop keep the form compact and stop only changes accepting", async () => {
  loginAdmin()
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success
  const api = installApi([])
  await mountPage()
  await click(findButton("招聘岗位"))
  await flush(8)

  assert.equal(api.requests.some((request) => request.method === "GET" && request.url.includes("/recruitment/positions/")), true)
  assert.equal(nodeText(findDialog()).includes("上一页"), false, "empty list must hide pagination")
  assert.equal(nodeText(findDialog()).includes("共 0 条"), false)
  assert.equal(doc.activeElement, findButton("新建岗位"), "list should focus its first action")

  await click(findButton("新建岗位"))
  const createText = nodeText(findDialog())
  assert.equal(createText.includes("v1"), false, "create form should not repeat version explanations")
  assert.equal(createText.includes("尚未保存"), false, "create form should not show an empty history panel")
  assert.equal(doc.activeElement, findById("field-code"), "create form should focus the first input")
  await changeInput("field-code", "coach")
  await changeInput("field-title", "双陪教练")
  await changeInput("field-validity_days", "30")
  await changeInput("field-training_standard", "完成培训")
  await changeInput("field-assessment_standard", "通过考核")
  assert.equal(isDisabled(findButton("保存岗位")), false)
  await submitForm()

  const firstPut = puts(api.requests)[0]
  assert.ok(firstPut?.body)
  assert.deepEqual(
    { ...firstPut.body, client_request_id: "id" },
    { title: "双陪教练", training_standard: "完成培训", assessment_standard: "通过考核", validity_days: 30,
      accepting: true, expected_version: 0, client_request_id: "id" },
  )
  assert.match(String(firstPut.body.client_request_id), /^recruitment-position_/)
  assert.ok(nodeText(findDialog()).includes("双陪教练"))
  assert.equal(toasts.at(-1), "已保存为 v1")

  await click(findButton("编辑"))
  assert.equal(doc.activeElement, findById("field-title"), "edit form should skip the disabled code input")
  const editText = nodeText(findDialog())
  assert.ok(editText.includes("当前版本 v1 保留，保存后生成 v2。"))
  assert.equal(editText.split("当前版本 v1 保留，保存后生成 v2。").length - 1, 1, "edit should mention the next version once")
  assert.ok(editText.includes("岗位代码不可修改。"))
  assert.ok(editText.includes("修改有效期仅影响之后的新申请。"))
  assert.ok(allElements(findDialog()).some((node) => node.tagName === "SUMMARY" && nodeText(node) === "查看当前版本标准"))
  assert.equal(isDisabled(findButton("保存新版本")), true, "save must stay disabled until content changes")
  assert.equal(findById("field-code").hasAttribute("disabled"), true)
  await changeInput("field-title", "双陪教练（新）")
  assert.equal(isDisabled(findButton("保存新版本")), false)
  await submitForm()
  const secondPut = puts(api.requests)[1]
  assert.equal(secondPut?.body?.expected_version, 1)
  assert.equal(secondPut?.body?.accepting, true)
  assert.equal(toasts.at(-1), "已保存为 v2")

  await click(findButton("停招"))
  const stopDialog = findDialog()
  assert.ok(nodeText(stopDialog).includes("停招后不再开放报名"))
  assert.ok(nodeText(stopDialog).includes("开放报名 → 已停招"))
  assert.ok(nodeText(stopDialog).includes("标题、培训/考核标准和有效期（30 天）保持不变。"))
  assert.equal(allElements(stopDialog).some((node) => node.tagName === "INPUT" || node.tagName === "TEXTAREA"), false,
    "stop confirmation must not expose editable fields")
  const confirm = findButton("确认停招", stopDialog)
  assert.equal(isDisabled(confirm), false)
  await submitForm()
  const stopPut = puts(api.requests)[2]
  assert.ok(stopPut?.body)
  assert.equal(stopPut.body.expected_version, 2)
  assert.equal(stopPut.body.accepting, false)
  assert.equal(stopPut.body.title, "双陪教练（新）")
  assert.equal(stopPut.body.training_standard, "完成培训")
  assert.equal(stopPut.body.assessment_standard, "通过考核")
  assert.equal(stopPut.body.validity_days, 30)
  assert.notEqual(stopPut.body.client_request_id, secondPut.body?.client_request_id)
  assert.ok(nodeText(findDialog()).includes("双陪教练（新）"))
  assert.ok(nodeText(findDialog()).includes("已停招"))
  assert.equal(nodeText(findDialog()).includes("停招岗位"), false, "successful stop must return to the list")
  assert.equal(toasts.at(-1), "已停招，保存为 v3")
})

test("unknown save keeps the request id collapsed and retries with the original payload", async () => {
  loginAdmin()
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success
  const api = installApi([makeRule()], {
    onPut: (payload, attempt, rules) => {
      if (attempt === 1) return jsonResponse(null, 500, "模拟丢响应")
      return jsonResponse({ ...saveRule(rules, payload), replayed: true })
    },
    onDetail: () => jsonResponse(null, 404, "岗位或规则版本不存在"),
  })
  await mountPage()
  await click(findButton("招聘岗位"))
  await flush(8)
  await click(findButton("编辑"))
  await changeInput("field-title", "改后岗位")
  await submitForm()

  assert.equal(puts(api.requests).length, 1)
  const original = puts(api.requests)[0]
  assert.ok(original?.body)
  const requestId = String(original.body.client_request_id)
  const pendingText = nodeText(findDialog())
  assert.ok(pendingText.includes("保存结果待核对"))
  assert.ok(pendingText.includes("不会自动重发"))
  assert.equal(doc.activeElement, findButton("核对原请求"), "pending result should focus verification")
  const details = allElements(findDialog()).find((node) => node.tagName === "DETAILS")
  assert.ok(details)
  assert.equal(details.hasAttribute("open"), false, "request id must be collapsed by default")
  assert.ok(nodeText(details).includes(requestId))

  await click(findButton("关闭弹窗"))
  await click(findButton("招聘岗位"))
  await flush(4)
  assert.equal(puts(api.requests).length, 1, "reopening an unknown result must not resend")
  assert.ok(nodeText(findDialog()).includes(requestId))

  const beforeVerify = api.requests.length
  await click(findButton("核对原请求"))
  await flush(4)
  assert.equal(api.requests.slice(beforeVerify).some((request) => request.method === "GET" && request.url.includes("version=2")), true)
  assert.ok(nodeText(findDialog()).includes("未查到原请求结果"))
  await click(findButton("使用原请求重试"))
  await flush(8)

  const allPuts = puts(api.requests)
  assert.equal(allPuts.length, 2)
  assert.deepEqual(allPuts[1]?.body, original.body, "retry must keep the original request id and payload")
  assert.equal(toasts.at(-1), "已核对原请求，已保存为 v2")
  assert.equal(nodeText(findDialog()).includes("改后岗位"), true)
  assert.equal(nodeText(findDialog()).includes("保存结果待核对"), false)
})

test("manual verification of a matching receipt returns to the list without another write", async () => {
  loginAdmin()
  const toasts: string[] = []
  toast.success = ((msg: unknown) => {
    toasts.push(String(msg))
    return 1
  }) as typeof toast.success
  let committed: Rule | null = null
  const api = installApi([makeRule()], {
    onPut: (payload, _attempt, rules) => {
      committed = saveRule(rules, payload)
      return jsonResponse(null, 500, "模拟丢响应")
    },
    onDetail: () => committed ? jsonResponse({ ...committed, replayed: true }) : jsonResponse(null, 404),
  })
  await mountPage()
  await click(findButton("招聘岗位"))
  await flush(8)
  await click(findButton("编辑"))
  await changeInput("field-title", "已保存岗位")
  await submitForm()
  assert.equal(puts(api.requests).length, 1)

  await click(findButton("核对原请求"))
  await flush(8)
  assert.equal(puts(api.requests).length, 1, "verification must not resend the write")
  assert.equal(toasts.at(-1), "已核对原请求，已保存为 v2")
  assert.ok(nodeText(findDialog()).includes("已保存岗位"))
  assert.equal(nodeText(findDialog()).includes("保存结果待核对"), false)
})
