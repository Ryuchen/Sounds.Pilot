import assert from "node:assert/strict"
import { test } from "node:test"
import {
  billingScopeAllowed,
  buildDuePayload,
  buildReceiptPayload,
  buildVoidPayload,
  dueInputError,
  fenToYuanText,
  licenseBillingAccess,
  licenseContractPath,
  licenseContractReceiptsPath,
  licenseReceiptVoidPath,
  parseLicenseContractDetail,
  parseLicenseContractUpdateResult,
  parseLicenseReceiptResult,
  parseLicenseReceiptVoidResult,
  parsePendingMarker,
  parseYuanTextToFen,
  pendingMarkerKey,
  receiptInputError,
  validLicenseTarget,
  verifyPendingMarker,
  voidInputError,
  type BillingScope,
  type LicensePendingMarker,
} from "../src/lib/platform-license-billing.ts"

const actorId = "11111111-1111-4111-8111-111111111111"
const otherActor = "99999999-9999-4999-8999-999999999999"
const contractId = "22222222-2222-4222-8222-222222222222"
const receiptId = "33333333-3333-4333-8333-333333333333"
const requestId = "44444444-4444-4444-8444-444444444444"
const sessionId = "session-1"
const storeSlug = "shenglang"
const scope: BillingScope = { actorId, sessionId, storeId: 2, storeSlug, contractId }
const actor = { id: actorId, username: "admin", nickname: "管理员" }
const other = { id: otherActor, username: "other", nickname: "其他管理员" }

function receipt(overrides: Record<string, unknown> = {}) {
  return {
    id: receiptId,
    request_id: requestId,
    amount_fen: 3000,
    received_on: "2026-11-11",
    note: "线下核对",
    voided_at: null,
    void_reason: "",
    ...overrides,
  }
}

function recordedAudit(overrides: Record<string, unknown> = {}) {
  return {
    id: 10,
    action: "license.receipt_recorded",
    target_type: "license_receipt",
    target_id: receiptId,
    created_at: "2026-11-11T02:00:00+00:00",
    actor,
    detail: { contract_id: contractId, amount_fen: 3000, received_on: "2026-11-11", note: "线下核对" },
    ...overrides,
  }
}

function detail(overrides: Record<string, unknown> = {}) {
  return {
    id: contractId,
    store_slug: storeSlug,
    amount_due_fen: 10000,
    amount_received_fen: 3000,
    amount_remaining_fen: 7000,
    status: "PARTIAL",
    receipts: [receipt()],
    audit_events: [recordedAudit()],
    ...overrides,
  }
}

function parsedDetail(overrides: Record<string, unknown> = {}) {
  return parseLicenseContractDetail(detail(overrides), { storeSlug, contractId })
}

test("只有同一会话中的全局 * SUPER_ADMIN 可办理授权合同", () => {
  const global = { role: "SUPER_ADMIN", scope_slug: "*" }
  const scoped = { role: "SUPER_ADMIN", scope_slug: storeSlug }
  assert.equal(licenseBillingAccess({ grants: [global] }), true)
  assert.equal(licenseBillingAccess({ grants: [scoped] }), false)
  assert.equal(licenseBillingAccess({ grants: [{ role: "FINANCE", scope_slug: "*" }] }), false)
  assert.equal(licenseBillingAccess({ grants: [] }), false)
  assert.equal(licenseBillingAccess(null), false)
  assert.equal(billingScopeAllowed(scope, { sessionId, profile: { id: actorId, grants: [global] } }), true)
  assert.equal(billingScopeAllowed(scope, { sessionId: "session-2", profile: { id: actorId, grants: [global] } }), false)
  assert.equal(billingScopeAllowed(scope, { sessionId, profile: { id: otherActor, grants: [global] } }), false)
  assert.equal(billingScopeAllowed(scope, { sessionId, profile: { id: actorId, grants: [scoped] } }), false)
  assert.equal(billingScopeAllowed(scope, null), false)
  assert.equal(validLicenseTarget({ id: 2, slug: storeSlug }, contractId), true)
  assert.equal(validLicenseTarget({ id: 0, slug: storeSlug }, contractId), false)
  assert.equal(validLicenseTarget({ id: 2, slug: "bad slug" }, contractId), false)
  assert.equal(validLicenseTarget({ id: 2, slug: storeSlug }, "not-uuid"), false)
  assert.equal(licenseContractPath(contractId), `license-contracts/${contractId}`)
  assert.equal(licenseContractReceiptsPath(contractId), `license-contracts/${contractId}/receipts`)
  assert.equal(licenseReceiptVoidPath(receiptId), `license-receipts/${receiptId}`)
})

test("人民币文本精确换算为整数分，允许零元应收但不接受非法格式", () => {
  assert.equal(parseYuanTextToFen("0", true), 0)
  assert.equal(parseYuanTextToFen("0", false), null)
  assert.equal(parseYuanTextToFen("0.1"), 10)
  assert.equal(parseYuanTextToFen(" 132.00 ", false), 13200)
  for (const value of ["", "01", "1.999", "-1", "1e2", "1,000", "100000000000000.00"]) {
    assert.equal(parseYuanTextToFen(value, true), null)
  }
  assert.equal(fenToYuanText(0), "0.00")
  assert.equal(fenToYuanText(123), "1.23")
})

test("表单构造校验金额、日期、原因并只提交服务端字段", () => {
  assert.match(dueInputError({ amountYuan: "", reason: "" }, 3000), /金额/)
  assert.match(dueInputError({ amountYuan: "29.99", reason: "核对" }, 3000), /累计实收/)
  assert.equal(dueInputError({ amountYuan: "30.00", reason: "  核对合同  " }, 3000), "")
  assert.deepEqual(buildDuePayload({ amountYuan: " 200.5 ", reason: " 核对合同 " }, 3000), {
    amount_due_fen: 20050,
    reason: "核对合同",
  })
  assert.match(receiptInputError({ amountYuan: "0", receivedOn: "2026-11-11", note: "" }, 7000), /大于零/)
  assert.match(receiptInputError({ amountYuan: "1", receivedOn: "2026-02-30", note: "" }, 7000), /日期/)
  assert.match(receiptInputError({ amountYuan: "70.01", receivedOn: "2026-11-11", note: "" }, 7000), /剩余应收/)
  assert.deepEqual(buildReceiptPayload({ amountYuan: "30", receivedOn: "2026-11-11", note: " 线下 " }, requestId, 7000), {
    request_id: requestId,
    amount_fen: 3000,
    received_on: "2026-11-11",
    note: "线下",
  })
  assert.throws(() => buildReceiptPayload({ amountYuan: "30", receivedOn: "2026-11-11", note: "" }, "bad", 7000), /请求编号/)
  assert.equal(voidInputError("  "), "请填写作废原因。")
  assert.deepEqual(buildVoidPayload(" 登记有误 "), { reason: "登记有误" })
})

test("合同详情核对门店、合同、金额守恒、收据清单与审计对象", () => {
  const parsed = parsedDetail()
  assert.equal(parsed.id, contractId)
  assert.equal(parsed.receipts[0]?.request_id, requestId)
  assert.equal(parsed.audit_events[0]?.id, 10)
  assert.throws(() => parseLicenseContractDetail(detail({ store_slug: "other" }), { storeSlug, contractId }), /不属于/)
  assert.throws(() => parseLicenseContractDetail(detail({ id: otherActor }), { storeSlug, contractId }), /不属于/)
  assert.throws(() => parsedDetail({ amount_received_fen: 2999, amount_remaining_fen: 7001 }), /不一致/)
  assert.throws(() => parsedDetail({ status: "PAID" }), /格式异常/)
  assert.throws(() => parsedDetail({ receipts: [receipt(), receipt()] }), /格式异常/)
  assert.throws(() => parsedDetail({ receipts: [receipt({ voided_at: "2026-11-12T00:00:00+00:00" })] }), /不一致|格式异常/)
  assert.throws(() => parsedDetail({ audit_events: [recordedAudit({ target_id: otherActor })] }), /格式异常/)
  assert.throws(() => parsedDetail({
    audit_events: [recordedAudit({ detail: { contract_id: otherActor, amount_fen: 3000, received_on: "2026-11-11", note: "线下核对" } })],
  }), /格式异常/)
  assert.throws(() => parsedDetail({ unexpected: true }), /格式异常/)
})

test("写回执必须匹配原对象与原请求，不能把其他门店或金额当作成功", () => {
  assert.deepEqual(parseLicenseContractUpdateResult({
    id: contractId, store_slug: storeSlug, amount_due_fen: 12000, amount_received_fen: 3000,
    amount_remaining_fen: 9000, status: "PARTIAL",
  }, { storeSlug, contractId, amountDueFen: 12000 }), {
    id: contractId, store_slug: storeSlug, amount_due_fen: 12000, amount_received_fen: 3000,
    amount_remaining_fen: 9000, status: "PARTIAL",
  })
  assert.throws(() => parseLicenseContractUpdateResult({
    id: contractId, store_slug: "other", amount_due_fen: 12000, amount_received_fen: 3000,
    amount_remaining_fen: 9000, status: "PARTIAL",
  }, { storeSlug, contractId, amountDueFen: 12000 }), /原门店/)
  assert.throws(() => parseLicenseContractUpdateResult({
    id: contractId, store_slug: storeSlug, amount_due_fen: 12001, amount_received_fen: 3000,
    amount_remaining_fen: 9001, status: "PARTIAL",
  }, { storeSlug, contractId, amountDueFen: 12000 }), /原请求/)

  const payload = { request_id: requestId, amount_fen: 3000, received_on: "2026-11-11", note: "线下核对" }
  const result = parseLicenseReceiptResult({ ...receipt(), newly_recorded: true }, payload)
  assert.equal(result.newly_recorded, true)
  assert.throws(() => parseLicenseReceiptResult({ ...receipt({ note: "其他" }), newly_recorded: true }, payload), /原请求/)
  assert.throws(() => parseLicenseReceiptResult({
    ...receipt({ voided_at: "2026-11-12T00:00:00+00:00", void_reason: "作废" }), newly_recorded: true,
  }, payload), /原请求/)
  const voided = receipt({ voided_at: "2026-11-12T00:00:00+00:00", void_reason: "登记有误" })
  const original = parsedDetail().receipts[0]
  assert.ok(original)
  assert.equal(parseLicenseReceiptVoidResult(voided, { receipt: original, reason: "登记有误" }).id, receiptId)
})

test("待核对记录按会话门店合同隔离，核对同一合同新清单区分已登记、未见与冲突", () => {
  const key = pendingMarkerKey(scope)
  assert.ok(key.includes(sessionId) && key.includes(storeSlug) && key.includes(contractId))
  const receiptPayload = {
    request_id: requestId, amount_fen: 3000, received_on: "2026-11-11", note: "线下核对",
  }
  const marker: LicensePendingMarker = {
    version: 1, scope, kind: "receipt", payload: receiptPayload,
  }
  assert.deepEqual(parsePendingMarker(JSON.stringify(marker), scope), marker)
  assert.equal(parsePendingMarker(null, scope), null)
  assert.throws(() => parsePendingMarker("{bad", scope), /无法解析/)
  assert.throws(() => parsePendingMarker(JSON.stringify(marker), { ...scope, storeId: 3 }), /其他会话、门店或合同/)
  assert.throws(() => parsePendingMarker(JSON.stringify(marker), { ...scope, contractId: otherActor }), /其他会话、门店或合同/)
  assert.throws(() => parsePendingMarker(JSON.stringify({
    version: 1, scope, kind: "receipt", payload: { ...receiptPayload, note: " 线下 " },
  }), scope), /格式异常/)

  assert.equal(verifyPendingMarker(parsedDetail(), marker).status, "confirmed")
  assert.equal(verifyPendingMarker(parsedDetail({
    amount_received_fen: 0, amount_remaining_fen: 10000, status: "UNPAID",
    receipts: [], audit_events: [],
  }), marker).status, "absent")
  assert.equal(verifyPendingMarker(parsedDetail({
    audit_events: [recordedAudit({ actor: other })],
  }), marker).status, "conflict")

  const dueMarker: LicensePendingMarker = {
    version: 1, scope, kind: "due",
    payload: { amount_due_fen: 10000, reason: "优惠调整" }, baselineAuditId: 10,
  }
  const dueEvent = {
    id: 11, action: "license.contract_amount_changed", target_type: "license_contract",
    target_id: contractId, created_at: "2026-11-12T02:00:00+00:00", actor,
    detail: { before_fen: 12000, after_fen: 10000, reason: "优惠调整" },
  }
  assert.equal(verifyPendingMarker(parsedDetail({ audit_events: [recordedAudit(), dueEvent] }), dueMarker).status, "confirmed")
  assert.equal(verifyPendingMarker(parsedDetail({ audit_events: [recordedAudit()] }), dueMarker).status, "conflict")
  const dueAbsentMarker: LicensePendingMarker = {
    version: 1, scope, kind: "due",
    payload: { amount_due_fen: 12000, reason: "优惠调整" }, baselineAuditId: 10,
  }
  assert.equal(verifyPendingMarker(parsedDetail({ amount_due_fen: 13000, amount_remaining_fen: 10000 }), dueAbsentMarker).status, "absent")

  const voided = receipt({ voided_at: "2026-11-12T02:00:00+00:00", void_reason: "登记有误" })
  const voidAudit = {
    id: 12, action: "license.receipt_voided", target_type: "license_receipt", target_id: receiptId,
    created_at: "2026-11-12T02:00:00+00:00", actor,
    detail: { contract_id: contractId, reason: "登记有误" },
  }
  const voidMarker: LicensePendingMarker = { version: 1, scope, kind: "void", receiptId, reason: "登记有误" }
  assert.equal(verifyPendingMarker(parsedDetail({
    amount_received_fen: 0, amount_remaining_fen: 10000, status: "UNPAID",
    receipts: [voided], audit_events: [recordedAudit(), voidAudit],
  }), voidMarker).status, "confirmed")
  assert.equal(verifyPendingMarker(parsedDetail(), voidMarker).status, "absent")
  assert.equal(verifyPendingMarker(parsedDetail({
    amount_received_fen: 0, amount_remaining_fen: 10000, status: "UNPAID",
    receipts: [receipt({ voided_at: "2026-11-12T02:00:00+00:00", void_reason: "其他原因" })],
    audit_events: [recordedAudit()],
  }), voidMarker).status, "conflict")
})
