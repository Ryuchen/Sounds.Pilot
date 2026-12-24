/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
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
    hash: "#/users",
    href: "http://admin.pilot.localhost/#/users",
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
const peopleDir = resolve(pagesDir, "people")
const selectStubId = "\0test-people-ui-select-stub"
const dialogStubId = "\0test-people-ui-dialog-stub"
const checkboxStubId = "\0test-people-ui-checkbox-stub"

const uiWrapperStubPlugin: Plugin = {
  name: "test-people-ui-wrapper-stubs",
  enforce: "pre",
  resolveId(source) {
    if (source === "@/components/ui/select" || source.endsWith("/components/ui/select") || source.endsWith("/components/ui/select.tsx")) {
      return selectStubId
    }
    if (source === "@/components/ui/dialog" || source.endsWith("/components/ui/dialog") || source.endsWith("/components/ui/dialog.tsx")) {
      return dialogStubId
    }
    if (source === "@/components/ui/checkbox" || source.endsWith("/components/ui/checkbox") || source.endsWith("/components/ui/checkbox.tsx")) {
      return checkboxStubId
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
const peopleMod = await server.ssrLoadModule("/src/pages/People.tsx")
const usersPageMod = await server.ssrLoadModule("/src/pages/people/UsersPage.tsx")
const escortsPageMod = await server.ssrLoadModule("/src/pages/people/EscortsPage.tsx")
const registrationsPageMod = await server.ssrLoadModule("/src/pages/people/RegistrationsPage.tsx")
const helpersMod = await server.ssrLoadModule("/src/pages/people/people-helpers.ts")
const userColumnsMod = await server.ssrLoadModule("/src/pages/people/UserColumns.tsx")
const escortColumnsMod = await server.ssrLoadModule("/src/pages/people/EscortColumns.tsx")
const escortAsideMod = await server.ssrLoadModule("/src/pages/people/EscortDetailAside.tsx")
const regColumnsMod = await server.ssrLoadModule("/src/pages/people/RegistrationColumns.tsx")
const regAsideMod = await server.ssrLoadModule("/src/pages/people/RegistrationReviewAside.tsx")
const regConfirmMod = await server.ssrLoadModule("/src/pages/people/RegistrationConfirmDialog.tsx")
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

function loginAdmin(permissions: string[], storeSlug = "shenglang") {
  sharedMod.persistSession("admin", {
    store_slug: storeSlug,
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
  await flush(4)
}

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status < 400 ? 0 : status, msg: status < 400 ? "ok" : "error", data }), {
    status,
    headers: { "content-type": "application/json" },
  })
}

test("People.tsx stays a thin facade (<50 LOC) with isolated people/* submodules and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "People.tsx"),
    privateSubdir: peopleDir,
    maxFacadeLoc: 50,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: ["UsersPage", "EscortsPage", "RegistrationsPage"],
  })
  assert.ok(result.privateFiles.length > 0)
  assert.deepEqual(result.facadeValueExports, ["EscortsPage", "RegistrationsPage", "UsersPage"])
})

test("People.tsx preserves exact public exports, identity, and route/Settings separation", () => {
  assert.deepEqual(Object.keys(peopleMod).sort(), ["EscortsPage", "RegistrationsPage", "UsersPage"])
  assert.equal(typeof peopleMod.UsersPage, "function")
  assert.equal(typeof peopleMod.EscortsPage, "function")
  assert.equal(typeof peopleMod.RegistrationsPage, "function")
  assert.equal(peopleMod.UsersPage, usersPageMod.UsersPage)
  assert.equal(peopleMod.EscortsPage, escortsPageMod.EscortsPage)
  assert.equal(peopleMod.RegistrationsPage, registrationsPageMod.RegistrationsPage)

  const appSource = readFileSync(resolve(rootDir, "src/App.tsx"), "utf8")
  assert.match(appSource, /import\s*\{\s*EscortsPage,\s*RegistrationsPage,\s*UsersPage\s*\}\s*from\s*["']@\/pages\/People["']/)
  assert.match(appSource, /AuditPage[\s\S]*MembersPage[\s\S]*RolesPage[\s\S]*from\s*["']@\/pages\/Settings["']/)
})

test("Users, Escorts, and Registrations columns/asides preserve keys and authority gates", () => {
  const noop = () => {}

  const userCols = userColumnsMod.buildUserColumns({ hasPerm: () => true, onOperation: noop })
  assert.deepEqual(
    userCols.map((col: { key: string }) => col.key),
    ["nickname", "real_name", "boss_type_name", "wallet_balance", "inviter_name", "state", "last_active_at", "actions"],
  )
  const sampleUser = { id: 7, username: "boss7", nickname: "老板七", is_active: true, can_login: true }
  const userFullHtml = renderToStaticMarkup(userCols.find((c: { key: string }) => c.key === "actions").render(sampleUser))
  assert.match(userFullHtml, />编辑</)
  assert.match(userFullHtml, />封禁记录</)
  assert.match(userFullHtml, />封禁</)
  assert.match(userFullHtml, />解封</)
  assert.match(userFullHtml, /aria-label="退店清空 老板七（编号 7）"/)

  const userReadOnlyCols = userColumnsMod.buildUserColumns({ hasPerm: () => false, onOperation: noop })
  const userReadOnlyHtml = renderToStaticMarkup(userReadOnlyCols.find((c: { key: string }) => c.key === "actions").render(sampleUser))
  assert.match(userReadOnlyHtml, />封禁记录</)
  assert.doesNotMatch(userReadOnlyHtml, />编辑</)
  assert.doesNotMatch(userReadOnlyHtml, />封禁</)
  assert.doesNotMatch(userReadOnlyHtml, />解封</)
  assert.doesNotMatch(userReadOnlyHtml, />退店清空</)

  const escortCols = escortColumnsMod.buildEscortColumns({ onSelectDetail: noop })
  assert.deepEqual(
    escortCols.map((col: { key: string }) => col.key),
    ["display_name", "gender_display", "qualifications", "status", "deposit_paid", "completed_order_count", "pass_tier_display", "actions"],
  )

  const escortCashRow = {
    id: 42,
    is_verified: false,
    deposit_mode: "CASH",
    deposit_paid: 5000,
    deposit_required: 20000,
    has_paid_deposit: true,
    qualifications: [],
  }
  const asideAllPermsHtml = renderToStaticMarkup(
    createElement(escortAsideMod.EscortDetailAside, {
      row: escortCashRow,
      loading: false,
      error: "",
      mediaFailed: false,
      onMediaError: noop,
      hasPerm: () => true,
      onEdit: noop,
      onOperation: noop,
    }),
  )
  assert.match(asideAllPermsHtml, /编辑陪玩资料/)
  assert.match(asideAllPermsHtml, /认证陪玩/)
  assert.match(asideAllPermsHtml, /奖励 \/ 罚款/)
  assert.match(asideAllPermsHtml, /退还押金/)
  assert.match(asideAllPermsHtml, /线下押金补差/)
  assert.match(asideAllPermsHtml, /封禁账号/)

  const asideNoPermsHtml = renderToStaticMarkup(
    createElement(escortAsideMod.EscortDetailAside, {
      row: escortCashRow,
      loading: false,
      error: "",
      mediaFailed: false,
      onMediaError: noop,
      hasPerm: () => false,
      onEdit: noop,
      onOperation: noop,
    }),
  )
  assert.match(asideNoPermsHtml, /封禁记录/)
  assert.doesNotMatch(asideNoPermsHtml, /编辑陪玩资料/)
  assert.doesNotMatch(asideNoPermsHtml, /线下押金补差/)
  assert.doesNotMatch(asideNoPermsHtml, /退还押金/)

  const regColsAudit = regColumnsMod.buildRegistrationColumns({ canAudit: true, onSelect: noop })
  assert.deepEqual(
    regColsAudit.map((col: { key: string }) => col.key),
    ["display_name", "real_name", "deposit_mode", "materials", "status", "actions"],
  )
  const pendingReg = { id: 9, status: "PENDING", deposit_mode: "CASH", deposit_required: 20000 }
  assert.match(
    renderToStaticMarkup(regColsAudit.find((c: { key: string }) => c.key === "actions").render(pendingReg)),
    />查看并审核</,
  )
  const regColsReadOnly = regColumnsMod.buildRegistrationColumns({ canAudit: false, onSelect: noop })
  assert.match(
    renderToStaticMarkup(regColsReadOnly.find((c: { key: string }) => c.key === "actions").render(pendingReg)),
    />查看详情</,
  )

  const regAsideReadOnlyHtml = renderToStaticMarkup(
    createElement(regAsideMod.RegistrationReviewAside, {
      data: pendingReg,
      loading: false,
      error: "",
      canAudit: false,
      review: helpersMod.buildRegistrationReviewDefaults(pendingReg),
      setReview: noop,
      onApprove: noop,
      onReject: noop,
    }),
  )
  assert.match(regAsideReadOnlyHtml, /审核操作已隐藏/)
  assert.doesNotMatch(regAsideReadOnlyHtml, /通过并开通账号/)

  const regAsideAuditHtml = renderToStaticMarkup(
    createElement(regAsideMod.RegistrationReviewAside, {
      data: pendingReg,
      loading: false,
      error: "",
      canAudit: true,
      review: helpersMod.buildRegistrationReviewDefaults(pendingReg),
      setReview: noop,
      onApprove: noop,
      onReject: noop,
    }),
  )
  assert.match(regAsideAuditHtml, /通过并开通账号/)
  assert.match(regAsideAuditHtml, /退回补充资料/)
})

const invalidDepositMessage = "请填写有效的人民币金额，最多保留两位小数，且不能超过 21474836.47 元"
const noopAction = () => {}
const pendingCashReg = {
  id: 9, status: "PENDING", deposit_mode: "CASH", deposit_required: 20000,
  revision: 1, username: "reg9", display_name: "候选丙", real_name: "王五",
}
const cashReview = (depositYuan: string) => ({
  level_id: 1, identity_confirmed: true, deposit_confirmed: true, deposit_yuan: depositYuan, review_note: "",
})
const cashAside = (depositYuan: string) =>
  createElement(regAsideMod.RegistrationReviewAside, {
    data: pendingCashReg, loading: false, error: "", canAudit: true,
    review: cashReview(depositYuan), setReview: noopAction, onApprove: noopAction, onReject: noopAction,
  })
const cashDialog = (depositYuan: string) =>
  createElement(regConfirmMod.RegistrationConfirmDialog, {
    action: "approve", id: pendingCashReg.id, data: pendingCashReg,
    loading: false, error: "", review: cashReview(depositYuan), onClose: noopAction, onSubmitted: noopAction,
  })

test("registration cash deposit preserves raw input and rejects invalid or insufficient amounts", () => {
  const invalidValues: unknown[] = ["", "200.0000000000000001", "2e2", "200.001", "21474836.48", "-1", null, undefined]
  for (const value of invalidValues) {
    assert.deepEqual(helpersMod.validateRegistrationDeposit(value, 20000), {
      rawAmount: null, error: invalidDepositMessage,
    })
  }
  assert.deepEqual(helpersMod.validateRegistrationDeposit("199.99", 20000), {
    rawAmount: null, error: "金额不得低于应缴金额",
  })
  const validCases: Array<[string | number, number]> = [
    ["200", 20000], ["200.00", 20000], [200, 20000], ["200.01", 20001], ["21474836.47", 2147483647],
  ]
  for (const [value, rawAmount] of validCases) {
    assert.deepEqual(helpersMod.validateRegistrationDeposit(value, 20000), { rawAmount, error: "" })
  }
})

test("registration cash deposit input keeps text mode and disables approve on invalid or short amounts", async () => {
  const aside = await fixture.mount(cashAside("200.0000000000000001"))
  try {
    const depositInput = allElements(doc.body).find(
      (node) => node.tagName === "INPUT" && node.getAttribute("id") === "field-deposit_yuan",
    )
    assert.ok(depositInput, "expected cash deposit input")
    assert.equal(reactProps(depositInput).type, "text")
    assert.equal(reactProps(depositInput).inputMode, "decimal")
    assert.equal(findButton("通过并开通账号").hasAttribute("disabled"), true)
    assert.ok(nodeText(doc.body).includes(invalidDepositMessage))

    await aside.render(cashAside("199.99"))
    assert.equal(findButton("通过并开通账号").hasAttribute("disabled"), true)
    assert.ok(nodeText(doc.body).includes("金额不得低于应缴金额"))
    assert.ok(!nodeText(doc.body).includes("请填写有效的人民币金额"))

    await aside.render(cashAside("200.00"))
    assert.equal(findButton("通过并开通账号").hasAttribute("disabled"), false)
    assert.ok(!nodeText(doc.body).includes("金额不得低于应缴金额"))
    assert.ok(!nodeText(doc.body).includes("请填写有效的人民币金额"))
  } finally {
    await aside.close()
  }
})

test("registration confirm dialog blocks invalid or short cash deposits without sending requests", async () => {
  let fetchCount = 0
  globalThis.fetch = async () => {
    fetchCount += 1
    throw new Error("unexpected fetch")
  }
  const dialog = await fixture.mount(cashDialog("200.0000000000000001"))
  try {
    assert.equal(findButton("确认").hasAttribute("disabled"), true)
    assert.ok(nodeText(doc.body).includes(invalidDepositMessage))
    const form = allElements(doc.body).find((node) => node.tagName === "FORM")
    assert.ok(form, "expected confirm dialog form")
    await act(async () => {
      form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
      await settle()
    })
    await flush(4)
    assert.equal(fetchCount, 0)

    await dialog.render(cashDialog("199.99"))
    assert.equal(findButton("确认").hasAttribute("disabled"), true)
    assert.ok(nodeText(doc.body).includes("金额不得低于应缴金额"))

    await dialog.render(cashDialog("200.00"))
    assert.equal(findButton("确认").hasAttribute("disabled"), false)
    assert.ok(!nodeText(doc.body).includes("金额不得低于应缴金额"))
    assert.ok(!nodeText(doc.body).includes("请填写有效的人民币金额"))
    assert.equal(fetchCount, 0)
  } finally {
    await dialog.close()
  }
})

test("pendingDepositRefund retains Store-key priority and legacy bare-path fallback without cross-store leakage", () => {
  loginAdmin(["escort:view", "escort:deposit_refund"], "shenglang")
  const path = "/admin/escorts/42/deposit-refund/"
  const storeKey = `shenglang:${path}`

  // 1. Legacy bare-path fallback when no store-keyed entry exists
  localStorage.setItem(
    `pilot:store::pilot:fronted:admin:review:10:${path}`,
    JSON.stringify({
      key: path,
      description: "旧退押金记录",
      path: "/escorts",
      startedAt: "2026-12-01T10:00:00Z",
    }),
  )
  const fallbackMatch = helpersMod.pendingDepositRefund(42)
  assert.ok(fallbackMatch, "legacy bare-path review must be found as fallback")
  assert.equal(fallbackMatch.key, path)
  assert.equal(fallbackMatch.unattributed, true)

  // 2. Store-keyed entry takes priority over bare-path fallback, and other store is ignored
  localStorage.setItem(
    `pilot:store:xinan:pilot:fronted:admin:review:10:xinan:${path}`,
    JSON.stringify({
      key: `xinan:${path}`,
      storeSlug: "xinan",
      description: "兴安退押金",
      path: "/escorts",
      startedAt: "2026-12-11T10:00:00Z",
      requestId: "req-xinan",
    }),
  )
  assert.equal(helpersMod.pendingDepositRefund(42)?.key, path, "other store entry must never leak into shenglang")

  localStorage.setItem(
    `pilot:store:shenglang:pilot:fronted:admin:review:10:${storeKey}`,
    JSON.stringify({
      key: storeKey,
      storeSlug: "shenglang",
      description: "声浪退押金",
      path: "/escorts",
      startedAt: "2026-12-11T09:00:00Z",
      requestId: "req-shenglang",
    }),
  )
  const storeMatch = helpersMod.pendingDepositRefund(42)
  assert.ok(storeMatch)
  assert.equal(storeMatch.key, storeKey)
  assert.equal(storeMatch.requestId, "req-shenglang")
})

test("active account and row draft separation prevents leaking drafts across registrations and users", async () => {
  // Unit-level separation check for registration review draft resolution
  const row101 = { id: 101, level: 2, deposit_required: 20000, review_note: "初次提交" }
  const row102 = { id: 102, level: 3, deposit_required: 30000, review_note: "第二条意见" }
  const activeDraft = {
    id: 101,
    data: {
      level_id: 9,
      identity_confirmed: true,
      deposit_confirmed: true,
      deposit_yuan: 250,
      review_note: "未提交的草稿备注",
    },
  }
  assert.equal(helpersMod.resolveRegistrationReview(activeDraft, 101, row101).review_note, "未提交的草稿备注")
  assert.equal(helpersMod.resolveRegistrationReview(activeDraft, 102, row102).review_note, "第二条意见")
  assert.equal(helpersMod.resolveRegistrationReview(activeDraft, 102, row102).identity_confirmed, false)
  assert.equal(helpersMod.resolveRegistrationReview(activeDraft, 102, row102).deposit_yuan, 300)

  // Mounted DOM check: RegistrationsPage discards #101's review_note draft when opening #102
  loginAdmin(["registration:view", "registration:audit"])
  const regList = [
    {
      id: 101,
      username: "reg101",
      display_name: "候选甲",
      real_name: "张三",
      phone: "13800000101",
      id_number_masked: "1101**********0101",
      deposit_mode: "EARNINGS",
      deposit_required: 20000,
      status: "PENDING",
      status_display: "待审核",
      revision: 1,
      submitted_at: "2026-12-10T10:00:00Z",
    },
    {
      id: 102,
      username: "reg102",
      display_name: "候选乙",
      real_name: "李四",
      phone: "13800000102",
      id_number_masked: "1101**********0102",
      deposit_mode: "CASH",
      deposit_required: 30000,
      status: "PENDING",
      status_display: "待审核",
      revision: 2,
      submitted_at: "2026-12-10T11:00:00Z",
    },
  ]
  const regDetails: Record<number, Record<string, unknown>> = {
    101: { ...regList[0], id_number: "110101199001010101", level: 1, review_note: "服务器初始意见101" },
    102: { ...regList[1], id_number: "110101199001010102", level: 2, review_note: "服务器初始意见102" },
  }

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/provider-registrations/101/")) return jsonResponse(regDetails[101])
    if (url.includes("/admin/provider-registrations/102/")) return jsonResponse(regDetails[102])
    if (url.includes("/admin/provider-registrations/")) {
      return jsonResponse({ list: regList, total: 2, page: 1, page_size: 10 })
    }
    if (url.includes("/admin/escort-levels/") || url.includes("/admin/options/escort-levels/")) {
      return jsonResponse({ list: [{ id: 1, name: "铜牌" }, { id: 2, name: "银牌" }], total: 2, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  const regMount = await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/provider-registrations"] }, createElement(peopleMod.RegistrationsPage)),
    8,
  )

  await click(findButton("候选甲"))
  assert.ok(nodeText(doc.body).includes("注册申请 #101"))
  const noteArea101 = allElements(doc.body).find((node) => node.tagName === "TEXTAREA")
  assert.ok(noteArea101, "expected review_note textarea in RegistrationDetailDialog")
  await triggerChange(noteArea101, { value: "只属于101的未保存审核意见" })
  assert.equal(reactProps(noteArea101).value, "只属于101的未保存审核意见")

  await click(findButton("关闭弹窗"))
  await click(findButton("候选乙"))
  assert.ok(nodeText(doc.body).includes("注册申请 #102"))
  const noteArea102 = allElements(doc.body).find((node) => node.tagName === "TEXTAREA")
  assert.ok(noteArea102, "expected review_note textarea for #102")
  assert.equal(reactProps(noteArea102).value, "服务器初始意见102")
  await regMount.close()

  // Mounted DOM check: UsersPage keeps UserEditor drafts isolated per active account row
  loginAdmin(["user:view", "user:edit"])
  const usersList = [
    { id: 1, boss_no: "B001", username: "boss1", nickname: "老板甲", real_name: "甲", phone: "13800000001", inviter_commission_rate: 5, is_active: true, can_login: true },
    { id: 2, boss_no: "B002", username: "boss2", nickname: "老板乙", real_name: "乙", phone: "13800000002", inviter_commission_rate: 10, is_active: true, can_login: true },
  ]
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes("/admin/users/") || url.includes("/admin/options/users/")) {
      return jsonResponse({ list: usersList, total: 2, page: 1, page_size: 10 })
    }
    if (url.includes("/admin/boss-types/") || url.includes("/admin/options/boss-types/")) {
      return jsonResponse({ list: [], total: 0, page: 1, page_size: 10 })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }) as typeof fetch

  await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/users"] }, createElement(peopleMod.UsersPage)),
    8,
  )

  const editButtons = allElements(doc.body).filter(
    (node) => node.tagName === "BUTTON" && nodeText(node) === "编辑",
  )
  assert.equal(editButtons.length, 2)
  await click(editButtons[0]!)
  assert.ok(nodeText(doc.body).includes("编辑老板资料"))
  const dialog1 = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  const nicknameInput1 = allElements(dialog1).find((node) => node.tagName === "INPUT")!
  assert.equal(reactProps(nicknameInput1).value, "老板甲")
  await triggerChange(nicknameInput1, { value: "老板甲-未保存修改" })

  await click(findButton("返回", dialog1))
  await click(editButtons[1]!)
  const dialog2 = allElements(doc.body).find((node) => node.getAttribute("data-slot") === "dialog-content")!
  const nicknameInput2 = allElements(dialog2).find((node) => node.tagName === "INPUT")!
  assert.equal(reactProps(nicknameInput2).value, "老板乙")
})

test("RegistrationsPage reloads identical filters, resets to page 1, and skips duplicate in-flight reads", async () => {
  loginAdmin(["registration:view", "registration:audit"])
  const requests: URL[] = []
  let rows: Array<Record<string, unknown>> = []
  let total = 0
  let holdNext = false
  let releaseHeld: (() => void) | null = null
  const newRegistration = {
    id: 201,
    username: "reg201",
    display_name: "候选丁",
    real_name: "赵六",
    phone: "13800000201",
    id_number_masked: "1101**********0201",
    deposit_mode: "EARNINGS",
    deposit_required: 20000,
    status: "PENDING",
    status_display: "待审核",
    revision: 1,
    submitted_at: "2026-12-10T12:00:00Z",
  }
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://admin.pilot.localhost")
    if (url.pathname !== "/api/admin/provider-registrations/") {
      throw new Error(`unexpected fetch: ${url.href}`)
    }
    requests.push(url)
    if (holdNext) {
      holdNext = false
      await new Promise<void>((resolve) => {
        releaseHeld = resolve
      })
    }
    return jsonResponse({ list: rows, total, page: 1, page_size: 10 })
  }) as typeof fetch

  const mount = await fixture.mount(
    createElement(MemoryRouter, { initialEntries: ["/provider-registrations"] }, createElement(peopleMod.RegistrationsPage)),
    8,
  )
  const searchInput = () => {
    const node = allElements(doc.body).find(
      (item) => item.tagName === "INPUT" && item.getAttribute("id") === "field-registration-search",
    )
    assert.ok(node, "expected registration search input")
    return node
  }
  const submitQuery = async () => {
    const form = allElements(doc.body).find((node) => node.tagName === "FORM")
    assert.ok(form, "expected registration filter form")
    await act(async () => {
      form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
      await settle()
    })
    await flush(8)
  }
  try {
    assert.equal(requests.length, 1)
    assert.ok(nodeText(doc.body).includes("没有匹配的申请"))
    assert.equal(findButton("查询申请").getAttribute("type"), "submit")

    rows = [newRegistration]
    total = 1
    await submitQuery()
    assert.equal(requests.length, 2)
    assert.ok(nodeText(doc.body).includes("候选丁"))
    await submitQuery()
    assert.equal(requests.length, 3)

    await triggerChange(searchInput(), { value: "   " })
    await submitQuery()
    assert.equal(requests.length, 4)
    assert.equal(requests[3]!.searchParams.get("search"), null)

    await triggerChange(searchInput(), { value: " 候选 " })
    await submitQuery()
    assert.equal(requests.length, 5)
    assert.equal(requests[4]!.searchParams.get("search"), "候选")
    await submitQuery()
    assert.equal(requests.length, 6)
    assert.equal(requests[5]!.searchParams.get("search"), "候选")

    holdNext = true
    await submitQuery()
    assert.equal(requests.length, 7)
    const release = releaseHeld
    assert.ok(release, "expected an in-flight request")
    await submitQuery()
    assert.equal(requests.length, 7)
    await act(async () => {
      release()
      await settle()
    })
    await flush(8)
    assert.equal(requests.length, 7)
    await submitQuery()
    assert.equal(requests.length, 8)

    total = 25
    const beforeReset = requests.length
    await click(findButton("重置"))
    assert.equal(requests.length, beforeReset + 1)
    assert.equal(requests[beforeReset]!.searchParams.get("status"), "PENDING")
    assert.equal(requests[beforeReset]!.searchParams.get("search"), null)
    assert.equal(requests[beforeReset]!.searchParams.get("page"), "1")

    const beforePage2 = requests.length
    await click(findButton("下一页"))
    assert.equal(requests.length, beforePage2 + 1)
    assert.equal(requests[beforePage2]!.searchParams.get("page"), "2")

    const beforePageReset = requests.length
    await click(findButton("重置"))
    assert.equal(requests.length, beforePageReset + 1)
    assert.equal(requests[beforePageReset]!.searchParams.get("page"), "1")

    rows = []
    total = 0
    await submitQuery()
    const beforeEmptyReset = requests.length
    await click(findButton("返回待审核"))
    assert.equal(requests.length, beforeEmptyReset + 1)
    assert.equal(requests[beforeEmptyReset]!.searchParams.get("status"), "PENDING")
    assert.equal(requests[beforeEmptyReset]!.searchParams.get("page"), "1")
  } finally {
    await mount.close()
  }
})
