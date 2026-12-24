import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, type ComponentType } from "react"
import { createServer } from "vite"
import { createDomFixture, DomEvent, type DomElement, type DomNode } from "../../shared/tests/dom-fixture.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/platform",
    href: "http://admin.pilot.localhost/#/platform",
  },
  globals: {
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => true,
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

type PlatformProfileLike = {
  id: string
  username: string
  identity_type: "platform"
  grants: { role: string; scope_slug: string }[]
  capabilities: string[]
}
type PlatformStoreLike = { id: number; slug: string; name: string; status: "ACTIVE"; currency_name: string }
type BillingViewProps = {
  profile: PlatformProfileLike
  store: PlatformStoreLike
  contractId: string
  onBack: () => void
}
const viewMod: { PlatformLicenseBilling: ComponentType<BillingViewProps> } =
  await server.ssrLoadModule("/src/components/PlatformLicenseBilling.tsx")

const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
})

const actorId = "11111111-1111-4111-8111-111111111111"
const contractId = "22222222-2222-4222-8222-222222222222"
const receiptId = "33333333-3333-4333-8333-333333333333"
const requestId = "44444444-4444-4444-8444-444444444444"
const actor = { id: actorId, username: "admin", nickname: "管理员" }
const profile: PlatformProfileLike = {
  id: actorId,
  username: "admin",
  identity_type: "platform",
  grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }],
  capabilities: ["STORE_MANAGEMENT_V1"],
}
const store: PlatformStoreLike = {
  id: 2,
  slug: "shenglang",
  name: "声浪电竞",
  status: "ACTIVE",
  currency_name: "浪花",
}

function loginPlatform() {
  fixture.sessionStorage?.setItem("pilot:fronted:platform:session:v1", JSON.stringify({
    token: "token-1",
    refresh: "refresh-1",
    sessionId: "session-1",
    profile,
  }))
}

function receipt() {
  return {
    id: receiptId,
    request_id: requestId,
    amount_fen: 10000,
    received_on: "2026-11-11",
    note: "线下核对",
    voided_at: null,
    void_reason: "",
  }
}

function recordedAudit() {
  return {
    id: 10,
    action: "license.receipt_recorded",
    target_type: "license_receipt",
    target_id: receiptId,
    created_at: "2026-11-11T02:00:00+00:00",
    actor,
    detail: {
      contract_id: contractId,
      amount_fen: 10000,
      received_on: "2026-11-11",
      note: "线下核对",
    },
  }
}

function settledDetail(overrides: Record<string, unknown> = {}) {
  return {
    id: contractId,
    store_slug: store.slug,
    amount_due_fen: 10000,
    amount_received_fen: 10000,
    amount_remaining_fen: 0,
    status: "PAID",
    receipts: [receipt()],
    audit_events: [recordedAudit()],
    ...overrides,
  }
}

function jsonResponse(data: unknown) {
  return new Response(JSON.stringify({ code: 0, msg: "ok", data }), {
    status: 200,
    headers: { "content-type": "application/json" },
  })
}

function installFetch(current: () => Record<string, unknown>) {
  const requests: string[] = []
  globalThis.fetch = async (input) => {
    const url = String(input)
    requests.push(url)
    if (url === `/api/admin/platform/license-contracts/${contractId}`) {
      return jsonResponse(current())
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  return requests
}

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find(name => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `React props missing for ${key}`)
  return props
}

function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(node =>
    node.tagName === "BUTTON" && node.textContent.trim() === label)
  assert.ok(found, `missing button "${label}"\n${container.textContent}`)
  return found
}

function hasButton(container: DomNode, label: string): boolean {
  return allElements(container).some(node =>
    node.tagName === "BUTTON" && node.textContent.trim() === label)
}

function findSection(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(node =>
    node.tagName === "SECTION" && node.getAttribute("aria-label") === label)
  assert.ok(found, `missing section "${label}"\n${container.textContent}`)
  return found
}

function inputsIn(container: DomNode): DomElement[] {
  return allElements(container).filter(node => node.tagName === "INPUT")
}

function inputValue(node: DomElement): string {
  const value = reactProps(node).value
  return typeof value === "string" ? value : ""
}

function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean((node as unknown as { disabled?: boolean }).disabled)
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}

async function change(node: DomElement, value: string) {
  const onChange = reactProps(node).onChange
  assert.equal(typeof onChange, "function")
  await act(async () => {
    (onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    await fixture.settle()
  })
  await fixture.flush(4)
}

async function blur(node: DomElement) {
  const onBlur = reactProps(node).onBlur
  assert.equal(typeof onBlur, "function")
  await act(async () => {
    (onBlur as () => void)()
    await fixture.settle()
  })
  await fixture.flush(4)
}

async function mountView() {
  const mounted = await fixture.mount(createElement(viewMod.PlatformLicenseBilling, {
    profile,
    store,
    contractId,
    onBack: () => {},
  }), 8)
  return mounted.container
}

test("已结清合同隐藏到账表单并保留应收调整、历史收据与作废入口，不重复已结清状态", async () => {
  loginPlatform()
  const requests = installFetch(() => settledDetail())
  const container = await mountView()

  assert.deepEqual(requests, [`/api/admin/platform/license-contracts/${contractId}`])
  assert.equal(container.textContent.split("已结清").length - 1, 1)
  assert.match(container.textContent, /¥100\.00/)
  assert.match(container.textContent, /线下核对/)
  assert.doesNotMatch(container.textContent, /仅登记线下实际到账/)
  assert.equal(hasButton(container, "登记到账"), false)
  assert.ok(findButton(container, "作废收据"))
  assert.ok(findButton(container, "调整应收"))
  assert.equal(inputsIn(findSection(container, "调整合同应收")).length, 2)
})

test("0 元已结清合同不在登记区和状态区重复已结清", async () => {
  loginPlatform()
  installFetch(() => settledDetail({
    amount_due_fen: 0,
    amount_received_fen: 0,
    amount_remaining_fen: 0,
    status: "PAID",
    receipts: [],
    audit_events: [],
  }))
  const container = await mountView()

  assert.equal(container.textContent.split("已结清").length - 1, 1)
  assert.match(findSection(container, "登记线下到账").textContent, /无需登记到账/)
  assert.equal(hasButton(container, "登记到账"), false)
})

test("最新剩余应收大于零时恢复到账登记表单", async () => {
  loginPlatform()
  let current = settledDetail()
  installFetch(() => current)
  const container = await mountView()
  assert.equal(hasButton(container, "登记到账"), false)

  current = settledDetail({
    amount_due_fen: 12000,
    amount_received_fen: 10000,
    amount_remaining_fen: 2000,
    status: "PARTIAL",
  })
  await click(findButton(container, "刷新合同"))

  assert.ok(findButton(container, "登记到账"))
  assert.doesNotMatch(container.textContent, /无需登记到账/)
  assert.match(container.textContent, /部分收款/)
})

test("应收金额输入三位小数时移到变更原因旁仍保留输入并显示具体错误", async () => {
  loginPlatform()
  installFetch(() => settledDetail())
  const container = await mountView()
  const dueInputs = inputsIn(findSection(container, "调整合同应收"))
  const amountInput = dueInputs[0]
  const reasonInput = dueInputs[1]
  assert.ok(amountInput)
  assert.ok(reasonInput)

  await change(amountInput, "100.001")
  await blur(amountInput)
  assert.equal(inputValue(amountInput), "100.001")
  assert.match(container.textContent, /请输入合法的人民币金额，最多两位小数。/)
  assert.equal(amountInput.getAttribute("aria-invalid"), "true")
  assert.ok(isDisabled(findButton(container, "调整应收")))
})
