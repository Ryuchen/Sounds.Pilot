/// <reference types="node" />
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
const checkboxStubId = "\0test-recruitment-ui-checkbox-stub"
const uiWrapperStubPlugin: Plugin = {
  name: "test-recruitment-ui-wrapper-stubs",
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
        export function Select({ children }) { return createElement("div", null, children) }
        export function SelectGroup({ children }) { return createElement("div", null, children) }
        export function SelectValue({ placeholder }) { return createElement("span", null, placeholder || "") }
        export function SelectTrigger({ children, ...props }) { return createElement("button", { type: "button", ...props }, children) }
        export function SelectContent({ children }) { return createElement("div", null, children) }
        export function SelectLabel({ children }) { return createElement("div", null, children) }
        export function SelectItem({ children }) { return createElement("div", null, children) }
        export function SelectSeparator() { return null }
        export function SelectScrollUpButton() { return null }
        export function SelectScrollDownButton() { return null }`
    }
    if (id === dialogStubId) {
      return `import { createElement } from "react"
        export function Dialog({ children }) { return createElement("div", null, children) }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children }) { return createElement("div", { role: "dialog" }, children) }
        export function DialogHeader({ children }) { return createElement("div", null, children) }
        export function DialogFooter({ children }) { return createElement("div", null, children) }
        export function DialogTitle({ children }) { return createElement("h2", null, children) }
        export function DialogDescription({ children }) { return createElement("p", null, children) }`
    }
    if (id === checkboxStubId) {
      return `import { createElement } from "react"
        export function Checkbox({ checked = false, onCheckedChange, disabled = false, name }) {
          return createElement("input", { type: "checkbox", name, disabled, checked: Boolean(checked), onChange: (event) => onCheckedChange?.(Boolean(event.target.checked)) })
        }`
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
const assessmentMod = await server.ssrLoadModule("/src/pages/people/RecruitmentAssessment.tsx")
const doc = fixture.document
const originalFetch = globalThis.fetch

after(async () => {
  try {
    await server.close()
    await fixture.teardown()
  } finally {
    if (originalOptionsDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "options")
    else Object.defineProperty(DomElement.prototype, "options", originalOptionsDescriptor)
  }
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
  return node instanceof DomElement ? [node, ...node.childNodes.flatMap(allElements)] : node.childNodes.flatMap(allElements)
}
function nodeText(node: DomNode): string {
  return node.textContent.trim()
}
function findButton(label: string, root: DomNode = doc.body): DomElement {
  const found = allElements(root).find((node) => node.tagName === "BUTTON" && nodeText(node).includes(label))
  assert.ok(found, `missing button containing "${label}"\n${nodeText(root)}`)
  return found
}
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find((name) => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted element <${node.tagName}> must expose React props`)
  const props: unknown = Reflect.get(node, key)
  if (!isRecord(props)) throw new Error(`mounted element <${node.tagName}> React props missing`)
  return props
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}
async function changeField(node: DomElement, value: string) {
  const onChange = reactProps(node).onChange
  assert.equal(typeof onChange, "function", `missing onChange on <${node.tagName}>`)
  await act(async () => {
    if (typeof onChange === "function") Reflect.apply(onChange, undefined, [{ target: { value } }])
    await fixture.settle()
  })
  await fixture.flush(4)
}
function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "error", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}
function localDateTime(time: number) {
  const date = new Date(time)
  const pad = (value: number) => String(value).padStart(2, "0")
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}
function ruleFixture(validityDays: number) {
  return { code: "coach", version: 2, title: "游戏教练", training_standard: "培训要求原文", assessment_standard: "考核要求原文", validity_days: validityDays, accepting: true }
}
function resultRow(id: number, stage: "TRAINING" | "ASSESSMENT", passed: boolean, occurredAt: number, validUntil: number | null, revision = 1) {
  return {
    id,
    revision,
    application_id: 9,
    position_rule_id: 11,
    stage,
    passed,
    source_reference: `${stage.toLowerCase()}-${id}`,
    training_result_id: stage === "ASSESSMENT" ? 1 : null,
    occurred_at: new Date(occurredAt).toISOString(),
    valid_until: validUntil === null ? null : new Date(validUntil).toISOString(),
    recorded_by_id: 3,
    recorded_at: new Date(occurredAt).toISOString(),
  }
}

test("initial read loads frozen rule and real pages, ignores old revisions and exposes only valid linked assessment", async () => {
  loginAdmin(["recruitment:view", "registration:view", "recruitment:assess"])
  const now = Date.now()
  const trainingAt = now - 2 * 3600_000
  const assessmentAt = now - 3600_000
  const validUntil = assessmentAt + 30 * 86_400_000
  const rows = [
    { ...resultRow(202, "ASSESSMENT", true, assessmentAt, validUntil, 2), training_result_id: 201 },
    resultRow(201, "TRAINING", true, trainingAt, null, 2),
    { ...resultRow(102, "ASSESSMENT", true, now - 40 * 86_400_000, now - 10 * 86_400_000, 1), training_result_id: 101 },
    resultRow(101, "TRAINING", true, now - 41 * 86_400_000, null, 1),
  ]
  const urls: string[] = []
  let postCount = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    urls.push(`${init?.method ?? "GET"} ${url}`)
    if (url.includes("/admin/recruitment/positions/coach/")) return jsonResponse(ruleFixture(30))
    if (url.includes("/admin/recruitment/applications/9/results/")) {
      assert.equal(init?.method ?? "GET", "GET")
      return jsonResponse({ list: rows, total: 4, page: 1, page_size: 10 })
    }
    if (init?.method === "POST") postCount += 1
    throw new Error(`unexpected fetch: ${init?.method ?? "GET"} ${url}`)
  }
  const changes: Array<number | null> = []
  const mount = await fixture.mount(createElement(assessmentMod.RecruitmentAssessment, {
    applicationId: 9,
    revision: 2,
    positionCode: "coach",
    version: 2,
    onAssessmentChange: (id: number | null) => changes.push(id),
  }), 8)
  try {
    assert.ok(urls.some((entry) => entry.includes("/admin/recruitment/positions/coach/?version=2")), urls.join("\n"))
    assert.ok(urls.some((entry) => entry.includes("/admin/recruitment/applications/9/results/?page=1&page_size=10")), urls.join("\n"))
    assert.equal(postCount, 0)
    assert.equal(changes.at(-1), 202, `changes=${JSON.stringify(changes)}`)
    const text = nodeText(doc.body)
    assert.match(text, /游戏教练/)
    assert.match(text, /培训要求原文/)
    assert.match(text, /考核要求原文/)
    assert.match(text, /当前可录取考核 #202/)
    assert.match(text, /v1/)
  } finally {
    await mount.close()
  }
})

test("reentry reads only the current period endpoint and hides writes without assess permission", async () => {
  loginAdmin(["recruitment:view", "registration:view"])
  const now = Date.now()
  const urls: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    urls.push(url)
    if (url.includes("/admin/recruitment/positions/coach/")) return jsonResponse(ruleFixture(15))
    if (url.includes("/admin/provider-registrations/9/reentry/")) {
      return jsonResponse({
        id: 77,
        business_cycle: 3,
        revision: 2,
        position_code: "coach",
        position_version: 2,
        status: "PENDING",
        training: { id: 301, passed: true, valid_until: null },
        assessment: { id: 302, passed: true, valid_until: new Date(now + 5 * 86_400_000).toISOString() },
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  const changes: Array<number | null> = []
  const mount = await fixture.mount(createElement(assessmentMod.RecruitmentAssessment, {
    applicationId: 9,
    revision: 2,
    positionCode: "coach",
    version: 2,
    reentryApplicationId: 77,
    onAssessmentChange: (id: number | null) => changes.push(id),
  }), 8)
  try {
    assert.ok(urls.some((url) => url.includes("/admin/provider-registrations/9/reentry/")))
    assert.ok(!urls.some((url) => url.includes("/recruitment/applications/")))
    assert.equal(changes.at(-1), 302)
    const text = nodeText(doc.body)
    assert.match(text, /本期重入/)
    assert.match(text, /本期培训/)
    assert.match(text, /本期考核/)
    assert.match(text, /登记培训和考核实绩需要招聘考核权限/)
    assert.equal(allElements(doc.body).some((node) => node.tagName === "FORM"), false)
  } finally {
    await mount.close()
  }
})

test("conflict keeps input and unknown result rereads then retries with the original request id", async () => {
  loginAdmin(["recruitment:view", "registration:view", "recruitment:assess"])
  const now = Date.now()
  const rule = ruleFixture(30)
  const posted: Array<Record<string, unknown>> = []
  let postCount = 0
  let resultReads = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/admin/recruitment/positions/coach/")) return jsonResponse(rule)
    if (url.includes("/admin/recruitment/applications/9/results/")) {
      if (init?.method === "POST") {
        postCount += 1
        const body: unknown = init.body ? JSON.parse(String(init.body)) : null
        if (isRecord(body)) posted.push(body)
        if (postCount === 1) return jsonResponse(null, 409)
        if (postCount === 2) return jsonResponse(null, 500)
        return jsonResponse({ id: 55, stage: "TRAINING", passed: true }, 201)
      }
      resultReads += 1
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${init?.method ?? "GET"} ${url}`)
  }
  const changes: Array<number | null> = []
  const mount = await fixture.mount(createElement(assessmentMod.RecruitmentAssessment, {
    applicationId: 9,
    revision: 1,
    positionCode: "coach",
    version: 2,
    onAssessmentChange: (id: number | null) => changes.push(id),
  }), 8)
  try {
    const fields = allElements(doc.body).filter((node) => node.tagName === "INPUT")
    const source = fields.find((node) => reactProps(node).name === "source_reference")
    const occurred = fields.find((node) => reactProps(node).name === "occurred_at")
    assert.ok(source && occurred)
    await changeField(source, "training-record/314")
    await changeField(occurred, localDateTime(now - 120_000))
    const form = allElements(doc.body).find((node) => node.tagName === "FORM")
    assert.ok(form)
    const submit = async () => {
      await act(async () => {
        form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
        await fixture.settle()
      })
      await fixture.flush(8)
    }
    await submit()
    assert.equal(posted.length, 1)
    const firstId = posted[0]?.client_request_id
    assert.equal(typeof firstId, "string")
    assert.equal(reactProps(source).value, "training-record/314")
    assert.equal(reactProps(occurred).value, localDateTime(now - 120_000))
    assert.ok(!nodeText(doc.body).includes("已登记"))
    const readsAfterConflict = resultReads
    assert.ok(readsAfterConflict >= 1)

    await submit()
    assert.equal(posted.length, 2)
    const secondId = posted[1]?.client_request_id
    assert.equal(typeof secondId, "string")
    assert.notEqual(secondId, firstId)
    assert.equal(reactProps(source).value, "training-record/314")
    assert.ok(resultReads > readsAfterConflict, "unknown result must reread before retrying")
    assert.match(nodeText(doc.body), /原请求编号/)
    await click(findButton("按原请求重试"))
    assert.equal(posted.length, 3)
    assert.equal(posted[2]?.client_request_id, secondId)
    assert.equal(posted[2]?.stage, "TRAINING")
    assert.equal(posted[2]?.revision, 1)
    assert.equal(posted[2]?.source_reference, "training-record/314")
    assert.ok(!("reentry_application_id" in (posted[2] ?? {})))
    assert.equal(changes.at(-1), null)
  } finally {
    await mount.close()
  }
})
