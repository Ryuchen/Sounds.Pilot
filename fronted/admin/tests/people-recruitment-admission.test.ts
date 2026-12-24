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
    hash: "#/provider-registrations",
    href: "http://admin.pilot.localhost/#/provider-registrations",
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
const selectStubId = "\0test-recruitment-ui-select-stub"
const dialogStubId = "\0test-recruitment-ui-dialog-stub"
const popoverStubId = "\0test-recruitment-ui-popover-stub"
const checkboxStubId = "\0test-recruitment-ui-checkbox-stub"
const assessmentStubId = "\0test-recruitment-assessment-stub"
const positionsStubId = "\0test-recruitment-positions-stub"

const uiStubPlugin: Plugin = {
  name: "test-recruitment-stubs",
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
    if (source === "@/components/ui/checkbox" || source.endsWith("/components/ui/checkbox") || source.endsWith("/components/ui/checkbox.tsx")) {
      return checkboxStubId
    }
    if (source.endsWith("/RecruitmentAssessment") || source.endsWith("/RecruitmentAssessment.tsx")) {
      return assessmentStubId
    }
    if (source.endsWith("/RecruitmentPositions") || source.endsWith("/RecruitmentPositions.tsx")) {
      return positionsStubId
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
    if (id === checkboxStubId) {
      return `
        import { createElement } from "react"
        export function Checkbox({ checked = false, onCheckedChange, disabled = false, name }) {
          return createElement("input", {
            type: "checkbox",
            name,
            disabled,
            checked: Boolean(checked),
            onChange: (event) => onCheckedChange?.(Boolean(event.target.checked)),
          })
        }
      `
    }
    if (id === assessmentStubId) {
      return `
        import { createElement } from "react"
        let previousCallback = null
        export function RecruitmentAssessment(props) {
          const stable = previousCallback === props.onAssessmentChange
          previousCallback = props.onAssessmentChange
          return createElement(
            "div",
            {
              "data-testid": "recruitment-assessment",
              "data-application-id": String(props.applicationId),
              "data-revision": String(props.revision),
              "data-position-code": String(props.positionCode),
              "data-version": String(props.version),
              "data-reentry-id": props.reentryApplicationId == null ? "" : String(props.reentryApplicationId),
              "data-read-only": String(Boolean(props.readOnly)),
              "data-callback-stable": String(stable),
            },
            createElement("button", {
              type: "button",
              "data-assessment-select": "1",
              onClick: () => props.onAssessmentChange?.(501),
            }, "选择考核结果 #501"),
            createElement("button", {
              type: "button",
              "data-assessment-clear": "1",
              onClick: () => props.onAssessmentChange?.(null),
            }, "清除考核结果"),
          )
        }
      `
    }
    if (id === positionsStubId) {
      return `
        import { createElement } from "react"
        export function RecruitmentPositions() {
          return createElement("span", { "data-testid": "recruitment-positions" }, "招聘岗位配置")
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
  plugins: [uiStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router", "sonner"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const peopleMod = await server.ssrLoadModule("/src/pages/People.tsx")
const helpersMod = await server.ssrLoadModule("/src/pages/people/people-helpers.ts")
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

function findAssessment(root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.getAttribute("data-testid") === "recruitment-assessment",
  )
  assert.ok(found, `missing recruitment assessment\n${nodeText(root)}`)
  return found
}

function findOptionalAssessment(root: DomNode = doc.body): DomElement | undefined {
  return allElements(root).find(
    (node) => node.getAttribute("data-testid") === "recruitment-assessment",
  )
}

function findIdentityCheckbox(root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => {
    if (node.tagName !== "INPUT") return false
    const props = reactProps(node)
    if (props.type !== "checkbox") return false
    const name = props.name
    return typeof name === "string" && name.includes("身份证")
  })
  assert.ok(found, "missing identity confirmation checkbox")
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
  await flush(4)
}

function findByAriaLabel(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find(
    (node) => node.tagName === "BUTTON" && node.getAttribute("aria-label") === label,
  )
  assert.ok(found, `missing control labelled "${label}"`)
  return found
}

async function chooseOption(label: string, optionText: string) {
  await click(findByAriaLabel(label))
  const option = allElements(doc.body).find(
    (node) => node.tagName === "BUTTON" && node.getAttribute("role") === "option" && nodeText(node).includes(optionText),
  )
  assert.ok(option, `missing option "${optionText}" for "${label}"`)
  await click(option)
}

async function submitDialogForm(root: DomNode = doc.body) {
  const dialogs = allElements(root).filter(
    (node) => node.getAttribute("data-slot") === "dialog-content",
  )
  assert.ok(dialogs.length > 0, "missing open dialog content")
  const form = dialogs
    .slice()
    .reverse()
    .flatMap((dialog) => allElements(dialog))
    .find((node) => node.tagName === "FORM")
  assert.ok(form, "missing dialog form")
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush(8)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "服务器繁忙", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

interface RecordedRequest {
  method: string
  url: string
  body: Record<string, unknown> | null
}

function installApi(handler: (request: RecordedRequest) => Response | Promise<Response>) {
  const requests: RecordedRequest[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    let body: Record<string, unknown> | null = null
    if (typeof init?.body === "string" && init.body) {
      try {
        const parsed: unknown = JSON.parse(init.body)
        body = parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? parsed as Record<string, unknown>
          : null
      } catch {
        body = null
      }
    }
    const recorded: RecordedRequest = { method, url, body }
    requests.push(recorded)
    return handler(recorded)
  }) as typeof fetch
  return { requests }
}

function registrationRow(overrides: Record<string, unknown> = {}) {
  return {
    id: 42,
    username: "reg42",
    display_name: "候选甲",
    real_name: "张三",
    phone: "13800000042",
    id_number_masked: "1101**********0042",
    deposit_mode: "EARNINGS",
    deposit_required: 20000,
    deposit_paid: 0,
    status: "PENDING",
    status_display: "待审核",
    revision: 3,
    submitted_at: "2026-12-20T09:00:00Z",
    level: 1,
    level_name: "",
    reviewer_name: "",
    reviewed_at: null,
    review_note: "",
    recruitment: { position_code: "coach", version: 2 },
    ...overrides,
  }
}

function reentryProgress(overrides: Record<string, unknown> = {}) {
  return {
    id: 77,
    business_cycle: 2,
    revision: 5,
    position_code: "coach",
    position_version: 3,
    status: "PENDING",
    training: { passed: true, valid_until: "2027-01-20T00:00:00Z", id: 10 },
    assessment: { passed: true, valid_until: "2027-01-20T00:00:00Z", id: 20 },
    ...overrides,
  }
}

function isList(url: string) {
  return /\/admin\/provider-registrations\/\?/.test(url)
}

function isDetail(url: string, id = 42) {
  return url.includes(`/admin/provider-registrations/${id}/`) &&
    !url.includes(`/provider-registrations/${id}/reentry/`) &&
    !url.includes(`/provider-registrations/${id}/admit/`)
}

function isReentry(url: string, id = 42) {
  return url.includes(`/admin/provider-registrations/${id}/reentry/`)
}

function isAdmit(url: string, id = 42) {
  return url.includes(`/admin/provider-registrations/${id}/admit/`)
}

function isLevels(url: string) {
  return url.includes("/admin/options/escort-levels/")
}

function mountRegistrations() {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/provider-registrations"] },
      createElement(peopleMod.RegistrationsPage),
    ),
    8,
  )
}

test("recruitment helpers derive period/version context and exact admission payloads", () => {
  const original = registrationRow({ status: "PENDING", revision: 3 })
  const initial = helpersMod.buildRecruitmentAssessmentContext(42, original, null)
  assert.ok(initial)
  assert.equal(initial.key, "42:initial:3:coach:2")
  assert.equal(initial.applicationId, 42)
  assert.equal(initial.revision, 3)
  assert.equal(initial.positionCode, "coach")
  assert.equal(initial.version, 2)
  assert.equal(initial.reentryApplicationId, undefined)
  assert.equal(initial.readOnly, false)

  const reentry = helpersMod.readReentryProgress(reentryProgress())
  const current = helpersMod.buildRecruitmentAssessmentContext(
    42,
    registrationRow({ status: "APPROVED", revision: 3 }),
    reentry,
  )
  assert.ok(current)
  assert.equal(current.key, "42:reentry:77:5:coach:3")
  assert.equal(current.applicationId, 42)
  assert.equal(current.revision, 5)
  assert.equal(current.positionCode, "coach")
  assert.equal(current.version, 3)
  assert.equal(current.reentryApplicationId, 77)
  assert.equal(current.readOnly, false)
  assert.equal(helpersMod.readReentryProgress(null), null)
  assert.throws(() => helpersMod.readReentryProgress({ id: 77 }))

  const initialPayload = helpersMod.buildInitialAdmissionPayload({
    revision: 3,
    levelId: 1,
    identityConfirmed: true,
    depositConfirmed: false,
    depositPaid: 0,
    assessmentResultId: 501,
    clientRequestId: "registration-approve-key",
    reviewNote: "核对通过",
  })
  assert.deepEqual(Object.keys(initialPayload), [
    "revision",
    "review_note",
    "level_id",
    "identity_confirmed",
    "deposit_confirmed",
    "deposit_paid",
    "assessment_result_id",
    "client_request_id",
  ])
  const reentryPayload = helpersMod.buildReentryAdmissionPayload({
    reentryApplicationId: 77,
    revision: 5,
    assessmentResultId: 501,
    clientRequestId: "registration-reentry-key",
  })
  assert.deepEqual(reentryPayload, {
    reentry_application_id: 77,
    revision: 5,
    assessment_result_id: 501,
    client_request_id: "registration-reentry-key",
  })
  assert.equal(
    helpersMod.registrationPositionText(original),
    "coach · v2",
  )
})

test("registration list shows recruitment position beside page refresh and keeps read-only role gated", async () => {
  loginAdmin(["registration:view", "registration:audit"])
  const row = registrationRow({ status: "APPROVED", status_display: "已通过", deposit_mode: "CASH", deposit_paid: 20000 })
  installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    assert.ok(nodeText(doc.body).includes("招聘岗位 coach · v2"))
    assert.ok(nodeText(doc.body).includes("招聘岗位配置"))
  } finally {
    await mount.close()
  }
})

test("initial recruitment admission uses admit endpoint with assessment credential and stable callback", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const toasts: string[] = []
  toast.success = ((message: unknown) => {
    toasts.push(String(message))
    return 1
  }) as typeof toast.success
  const row = registrationRow({ level: null })
  const detail = { ...row, id_number: "110101199001010042", review_note: "" }
  const api = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) return jsonResponse(detail)
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "POST" && isAdmit(request.url)) {
      return jsonResponse({
        id: 42, account_id: 900, status: "APPROVED", admission_id: 800,
        business_cycle: 1, assessment_result_id: 501, admitted_by_id: 10,
        admitted_at: "2026-12-20T10:00:00Z",
      }, 201)
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    const assessment = findAssessment()
    assert.equal(assessment.getAttribute("data-application-id"), "42")
    assert.equal(assessment.getAttribute("data-revision"), "3")
    assert.equal(assessment.getAttribute("data-position-code"), "coach")
    assert.equal(assessment.getAttribute("data-version"), "2")
    assert.equal(assessment.getAttribute("data-reentry-id"), "")
    assert.equal(assessment.getAttribute("data-read-only"), "false")

    const note = allElements(doc.body).find((node) => node.tagName === "TEXTAREA")
    assert.ok(note, "expected review note textarea")
    await triggerChange(note, { value: "核对通过" })
    assert.equal(findAssessment().getAttribute("data-callback-stable"), "true")

    const admitButton = findButton("录取并开通账号")
    assert.equal(admitButton.hasAttribute("disabled"), true)
    await click(findButton("选择考核结果 #501"))
    assert.ok(nodeText(doc.body).includes("本次录取带入考核结果 #501。"))
    assert.equal(findButton("录取并开通账号").hasAttribute("disabled"), true)
    assert.ok(nodeText(findByAriaLabel("开通后的陪玩等级")).includes("请选择"))
    await chooseOption("开通后的陪玩等级", "铜牌")
    assert.ok(nodeText(findByAriaLabel("开通后的陪玩等级")).includes("铜牌"))
    assert.equal(findButton("录取并开通账号").hasAttribute("disabled"), true)
    assert.equal(reactProps(findIdentityCheckbox()).type, "checkbox")
    await triggerChange(findIdentityCheckbox(), { checked: true })
    assert.equal(reactProps(findIdentityCheckbox()).checked, true)
    assert.equal(findButton("录取并开通账号").hasAttribute("disabled"), false)
    await click(findButton("录取并开通账号"))
    assert.ok(nodeText(doc.body).includes("确认招聘录取"))
    assert.equal(findButton("确认招聘录取").hasAttribute("disabled"), false)
    await submitDialogForm()

    const admitRequests = api.requests.filter((request) => request.method === "POST" && isAdmit(request.url))
    assert.equal(admitRequests.length, 1)
    const body = admitRequests[0]?.body
    assert.ok(body)
    assert.equal(body.revision, 3)
    assert.equal(body.review_note, "核对通过")
    assert.equal(body.level_id, 1)
    assert.equal(body.identity_confirmed, true)
    assert.equal(body.deposit_confirmed, false)
    assert.equal(body.deposit_paid, 0)
    assert.equal(body.assessment_result_id, 501)
    assert.match(String(body.client_request_id), /^registration-approve_[0-9a-f-]{36}$/)
    assert.ok(!("reentry_application_id" in body))
    assert.ok(!api.requests.some((request) => request.url.includes("/approve/")))
    assert.deepEqual(toasts, ["招聘录取已完成，账号已开通"])
    assert.equal(helpersMod.pendingRegistrationAdmission(42), undefined)
  } finally {
    await mount.close()
  }
})

test("initial recruitment unknown result keeps original request and retries with same payload", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const row = registrationRow()
  let admitAttempt = 0
  let detailGets = 0
  const api = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      detailGets += 1
      return jsonResponse({ ...row, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "POST" && isAdmit(request.url)) {
      admitAttempt += 1
      if (admitAttempt === 1) return jsonResponse(null, 500)
      return jsonResponse({
        id: 42, account_id: 900, status: "APPROVED", admission_id: 800,
        business_cycle: 1, assessment_result_id: 501, admitted_by_id: 10,
        admitted_at: "2026-12-20T10:00:00Z",
      }, 201)
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await click(findButton("选择考核结果 #501"))
    await triggerChange(findIdentityCheckbox(), { checked: true })
    await click(findButton("录取并开通账号"))
    await submitDialogForm()

    assert.ok(nodeText(doc.body).includes("核对招聘录取"))
    assert.ok(nodeText(doc.body).includes("按原请求重试"))
    assert.ok(nodeText(doc.body).includes("原录取结果未确认"))
    assert.ok(nodeText(doc.body).includes("请求编号"))
    const firstBody = api.requests.find((request) => request.method === "POST" && isAdmit(request.url))?.body
    assert.ok(firstBody)
    assert.ok(helpersMod.pendingRegistrationAdmission(42))
    const detailGetsBeforeRetry = detailGets

    await submitDialogForm()
    const admitRequests = api.requests.filter((request) => request.method === "POST" && isAdmit(request.url))
    assert.equal(admitRequests.length, 2)
    assert.deepEqual(admitRequests[1]?.body, firstBody)
    assert.ok(detailGets > detailGetsBeforeRetry, "retry must recheck current registration first")
    assert.ok(!nodeText(doc.body).includes("核对招聘录取"))
    assert.equal(helpersMod.pendingRegistrationAdmission(42), undefined)
  } finally {
    await mount.close()
  }
})

test("approved recruitment reentry flow takes current period evidence and preserves original history", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const toasts: string[] = []
  toast.success = ((message: unknown) => {
    toasts.push(String(message))
    return 1
  }) as typeof toast.success
  const row = registrationRow({
    status: "APPROVED",
    status_display: "已通过",
    deposit_mode: "CASH",
    deposit_required: 20000,
    deposit_paid: 20000,
    level_name: "金牌",
    reviewer_name: "审核员甲",
    reviewed_at: "2026-12-19T10:00:00Z",
    review_note: "原审核历史",
    revision: 2,
  })
  const api = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...row, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isReentry(request.url)) {
      return jsonResponse(reentryProgress())
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "POST" && isAdmit(request.url)) {
      return jsonResponse({
        id: 77, reentry_application_id: 77, account_id: 900, status: "APPROVED",
        admission_id: 801, business_cycle: 2, assessment_result_id: 501,
        admitted_by_id: 10, admitted_at: "2026-12-20T10:00:00Z",
      }, 201)
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await flush(8)
    assert.equal(api.requests.filter((request) => request.method === "GET" && isReentry(request.url)).length, 1)
    assert.ok(nodeText(doc.body).includes("审核通过并开通账号"))
    assert.ok(nodeText(doc.body).includes("原审核历史"))
    assert.ok(nodeText(doc.body).includes("资料版本 v2"))

    const assessment = findAssessment()
    assert.equal(assessment.getAttribute("data-application-id"), "42")
    assert.equal(assessment.getAttribute("data-revision"), "5")
    assert.equal(assessment.getAttribute("data-position-code"), "coach")
    assert.equal(assessment.getAttribute("data-version"), "3")
    assert.equal(assessment.getAttribute("data-reentry-id"), "77")
    assert.equal(assessment.getAttribute("data-read-only"), "false")

    assert.equal(findButton("确认本期录取").hasAttribute("disabled"), true)
    await click(findButton("选择考核结果 #501"))
    assert.equal(findButton("确认本期录取").hasAttribute("disabled"), false)
    await click(findButton("确认本期录取"))
    assert.ok(nodeText(doc.body).includes("确认本期重入录取"))
    assert.ok(nodeText(doc.body).includes("本期重入申请 #77 · 资料版本 v5"))
    const confirmSummary = allElements(doc.body).find((node) =>
      (node.getAttribute("class") || node.className).includes("admin-registration-confirm-summary"),
    )
    assert.ok(confirmSummary, "expected recruitment confirm summary")
    assert.ok(!nodeText(confirmSummary).includes("登记现金押金"))
    await submitDialogForm()

    const admitRequests = api.requests.filter((request) => request.method === "POST" && isAdmit(request.url))
    assert.equal(admitRequests.length, 1)
    const body = admitRequests[0]?.body
    assert.ok(body)
    assert.deepEqual(Object.keys(body).sort(), [
      "assessment_result_id",
      "client_request_id",
      "reentry_application_id",
      "revision",
    ])
    assert.equal(body.reentry_application_id, 77)
    assert.equal(body.revision, 5)
    assert.equal(body.assessment_result_id, 501)
    assert.match(String(body.client_request_id), /^registration-approve_[0-9a-f-]{36}$/)
    assert.deepEqual(toasts, ["本期招聘录取已完成"])
    assert.equal(helpersMod.pendingRegistrationAdmission(42), undefined)
  } finally {
    await mount.close()
  }
})

test("reentry unknown result rechecks current period and retries the exact original request", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const row = registrationRow({
    status: "APPROVED",
    status_display: "已通过",
    revision: 2,
  })
  let admitAttempt = 0
  const api = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...row, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isReentry(request.url)) {
      return jsonResponse(reentryProgress())
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "POST" && isAdmit(request.url)) {
      admitAttempt += 1
      if (admitAttempt === 1) return jsonResponse(null, 500)
      return jsonResponse({
        id: 77, reentry_application_id: 77, account_id: 900, status: "APPROVED",
        admission_id: 801, business_cycle: 2, assessment_result_id: 501,
        admitted_by_id: 10, admitted_at: "2026-12-20T10:00:00Z",
      }, 201)
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await flush(8)
    await click(findButton("选择考核结果 #501"))
    await click(findButton("确认本期录取"))
    await submitDialogForm()
    assert.ok(nodeText(doc.body).includes("核对本期重入录取"))
    assert.ok(nodeText(doc.body).includes("本期重入申请 #77"))
    const firstBody = api.requests.find((request) => request.method === "POST" && isAdmit(request.url))?.body
    assert.ok(firstBody)
    const reentryGets = api.requests.filter((request) => request.method === "GET" && isReentry(request.url)).length

    await submitDialogForm()
    const admitRequests = api.requests.filter((request) => request.method === "POST" && isAdmit(request.url))
    assert.equal(admitRequests.length, 2)
    assert.deepEqual(admitRequests[1]?.body, firstBody)
    assert.ok(
      api.requests.filter((request) => request.method === "GET" && isReentry(request.url)).length > reentryGets,
      "reentry retry must recheck current period progress first",
    )
    assert.equal(helpersMod.pendingRegistrationAdmission(42), undefined)
  } finally {
    await mount.close()
  }
})

test("recruitment permissions gate reentry query, assessment rendering and admission actions", async () => {
  // Missing recruitment:view: no assessment/reentry query, but reject remains available.
  loginAdmin(["registration:view", "registration:audit"])
  const pending = registrationRow()
  const pendingApi = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [pending], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...pending, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount1 = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    assert.ok(nodeText(doc.body).includes("缺少招聘查看权限"))
    assert.equal(findOptionalAssessment(), undefined)
    assert.equal(findOptionalButton("录取并开通账号"), undefined)
    assert.ok(findButton("退回补充资料"))
    assert.equal(pendingApi.requests.filter((request) => isReentry(request.url)).length, 0)
  } finally {
    await mount1.close()
  }
  await fixture.cleanup()

  // registration:view + recruitment:view can query reentry but lacks audit/admit to admit.
  loginAdmin(["registration:view", "recruitment:view"])
  const approved = registrationRow({ status: "APPROVED", status_display: "已通过", revision: 2 })
  const viewApi = installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [approved], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...approved, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isReentry(request.url)) {
      return jsonResponse(reentryProgress())
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount2 = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await flush(8)
    assert.equal(viewApi.requests.filter((request) => request.method === "GET" && isReentry(request.url)).length, 1)
    assert.ok(findAssessment())
    assert.ok(nodeText(doc.body).includes("缺少招聘录取权限"))
    assert.equal(findOptionalButton("确认本期录取"), undefined)
    assert.ok(!viewApi.requests.some((request) => request.method === "POST"))
  } finally {
    await mount2.close()
  }
})

test("reentry progress errors show retry and never fall back to original assessment before recovery", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const row = registrationRow({ status: "APPROVED", status_display: "已通过", revision: 2 })
  let reentryAttempt = 0
  installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...row, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isReentry(request.url)) {
      reentryAttempt += 1
      if (reentryAttempt === 1) return jsonResponse(null, 500)
      return jsonResponse(reentryProgress())
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await flush(8)
    assert.ok(nodeText(doc.body).includes("本期重入进度：服务器繁忙"))
    assert.equal(findOptionalAssessment(), undefined)
    await click(findButton("重试"))
    await flush(8)
    assert.equal(reentryAttempt, 2)
    const assessment = findAssessment()
    assert.equal(assessment.getAttribute("data-reentry-id"), "77")
    assert.equal(assessment.getAttribute("data-revision"), "5")
  } finally {
    await mount.close()
  }
})

test("permission revocation blocks an already open recruitment confirmation", async () => {
  loginAdmin(["registration:view", "registration:audit", "recruitment:view", "recruitment:admit"])
  const row = registrationRow()
  installApi((request) => {
    if (request.method === "GET" && isList(request.url)) {
      return jsonResponse({ list: [row], total: 1, page: 1, page_size: 10 })
    }
    if (request.method === "GET" && isDetail(request.url)) {
      return jsonResponse({ ...row, id_number: "110101199001010042" })
    }
    if (request.method === "GET" && isLevels(request.url)) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }], total: 1, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${request.method} ${request.url}`)
  })
  const mount = await mountRegistrations()
  try {
    await click(findButton("候选甲"))
    await click(findButton("选择考核结果 #501"))
    await triggerChange(findIdentityCheckbox(), { checked: true })
    await click(findButton("录取并开通账号"))
    assert.equal(findButton("确认招聘录取").hasAttribute("disabled"), false)
    sharedMod.updateProfile("admin", {
      permissions: ["registration:view", "registration:audit", "recruitment:view"],
    })
    await act(async () => {
      await settle()
    })
    await flush(6)
    assert.ok(nodeText(doc.body).includes("当前角色缺少招聘录取权限"))
    assert.equal(findButton("确认招聘录取").hasAttribute("disabled"), true)
  } finally {
    await mount.close()
  }
})
