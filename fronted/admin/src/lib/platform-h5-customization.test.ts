/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  CustomizationStorageError,
  clearCustomizationMarker,
  createAcceptIntent,
  createApproveIntent,
  createDeliverIntent,
  createPublishIntent,
  createQuoteIntent,
  createReceiptIntent,
  customizationAccess,
  customizationFailure,
  customizationRetryId,
  customizationSessionMatches,
  customizationState,
  customizationStorageKey,
  customizationWriteMessage,
  formatFen,
  localDateTimeToInstant,
  markerFor,
  normalizeEvidenceRef,
  normalizeSha256,
  parseCustomizationDetail,
  parseCustomizationMarker,
  parseDeliveryDate,
  parseObservedInstant,
  parseProjectId,
  parseReceiptResponse,
  parseWriteResponse,
  parseYuanToFen,
  readCustomizationMarker,
  recoverCustomizationWrite,
  saveCustomizationMarker,
  submitCustomizationWrite,
  type CustomizationContext,
  type CustomizationIntent,
  type CustomizationMarker,
  type CustomizationResult,
} from "./platform-h5-customization.ts"
import type { PlatformProfile } from "./platform-session.ts"

const actorId = "11111111-1111-4111-8111-111111111111"
const sessionId = "session-1"
const storeSlug = "shenglang"
const projectId = "22222222-2222-4222-8222-222222222222"
const approvalId = "33333333-3333-4333-8333-333333333333"
const deliveryId = "44444444-4444-4444-8444-444444444444"
const delivery2Id = "44444444-4444-4444-8444-444444444445"
const acceptanceId = "55555555-5555-4555-8555-555555555555"
const acceptance2Id = "55555555-5555-4555-8555-555555555556"
const publicationId = "66666666-6666-4666-8666-666666666666"
const receiptId = "77777777-7777-4777-8777-777777777777"
const sha = "a".repeat(64)
const sha2 = "b".repeat(64)
const sha3 = "c".repeat(64)
const sha4 = "d".repeat(64)
const sha5 = "e".repeat(64)
const createdTime = "2026-11-01T00:00:00.000Z"
const approvedTime = "2026-11-01T01:00:00.000Z"
const receivedTime = "2026-11-01T02:00:00.000Z"
const deliveredTime = "2026-11-02T01:00:00.000Z"
const acceptedTime = "2026-11-02T02:00:00.000Z"
const publishedTime = "2026-11-02T03:00:00.000Z"
const delivered2Time = "2026-11-03T01:00:00.000Z"
const accepted2Time = "2026-11-03T02:00:00.000Z"
const now = Date.parse("2026-11-10T00:00:00.000Z")
const context: CustomizationContext = { storeSlug, actorId, sessionId }

function projectTerms(overrides: Record<string, unknown> = {}) {
  return {
    id: projectId, store_slug: storeSlug, surface: "BOSS_H5_HOME_LAYOUT",
    contract_number: "H5-2026-001", contract_version: 1,
    scope: "老板端首页布局调整，保留原服务入口", currency: "CNY",
    amount_due_fen: 24000, delivery_due_on: "2026-12-01",
    quoted_by_id: actorId, created_at: createdTime, ...overrides,
  }
}
function receipt(overrides: Record<string, unknown> = {}) {
  return {
    id: receiptId, client_request_id: "receipt-request-1", amount_fen: 7000,
    received_at: receivedTime, evidence_ref: "offline:2026/11/receipt-0001",
    evidence_sha256: sha, verified_by_id: actorId, verified_at: receivedTime, ...overrides,
  }
}
function approvedEvent(overrides: Record<string, unknown> = {}) {
  return {
    id: approvalId, project_id: projectId, kind: "APPROVED", version: 0,
    basis_id: null, actor_id: actorId, occurred_at: approvedTime,
    recorded_at: approvedTime, evidence_ref: "contract:project-signed",
    evidence_sha256: sha, ...overrides,
  }
}
function deliveredEvent(overrides: Record<string, unknown> = {}) {
  return {
    id: deliveryId, project_id: projectId, kind: "DELIVERED", version: 1,
    basis_id: approvalId, actor_id: actorId, occurred_at: deliveredTime,
    recorded_at: deliveredTime, artifact_ref: "artifact:boss-home-v1",
    artifact_sha256: sha2, ...overrides,
  }
}
function acceptedEvent(overrides: Record<string, unknown> = {}) {
  return {
    id: acceptanceId, project_id: projectId, kind: "ACCEPTED", version: 1,
    basis_id: deliveryId, actor_id: actorId, occurred_at: acceptedTime,
    recorded_at: acceptedTime, evidence_ref: "acceptance:boss-home-v1",
    evidence_sha256: sha3, ...overrides,
  }
}
function publishedEvent(overrides: Record<string, unknown> = {}) {
  return {
    id: publicationId, project_id: projectId, kind: "PUBLISHED", version: 1,
    basis_id: acceptanceId, actor_id: actorId, occurred_at: publishedTime,
    recorded_at: publishedTime, delivery_id: deliveryId,
    artifact_ref: "artifact:boss-home-v1", artifact_sha256: sha2, ...overrides,
  }
}
type DetailOptions = {
  events?: Record<string, unknown>[]
  receipts?: Record<string, unknown>[]
  due?: number
  received?: number
  current?: Record<string, unknown> | null
}
function detailValue(options: DetailOptions = {}) {
  const due = options.due ?? 24000
  const received = options.received ?? 7000
  return {
    project: {
      ...projectTerms({ amount_due_fen: due }),
      amount_received_fen: received,
      amount_remaining_fen: due - received,
    },
    receipts: options.receipts ?? (received > 0 ? [receipt({ amount_fen: received })] : []),
    events: options.events ?? [],
    current_publication: options.current ?? null,
  }
}
function parseDetail(options: DetailOptions = {}) {
  return parseCustomizationDetail(detailValue(options), { storeSlug, projectId })
}
function actionIntent(id = "action-request-1") {
  return createApproveIntent(context, parseDetail(), {
    signedAt: approvedTime, evidenceRef: "contract:project-signed", evidenceSha256: sha,
  }, id, now)
}
function writeResponse(intent: CustomizationIntent, result: unknown) {
  return {
    store_slug: intent.context.storeSlug, client_request_id: intent.client_request_id,
    status: "APPLIED", result,
  }
}
function receiptReply(status: "APPLIED" | "NOT_FOUND", result?: unknown) {
  return status === "NOT_FOUND"
    ? { store_slug: storeSlug, client_request_id: "action-request-1", status }
    : { store_slug: storeSlug, client_request_id: "action-request-1", status, result }
}
class MemoryStorage {
  private readonly values = new Map<string, string>()
  getItem(key: string) {
    return this.values.get(key) ?? null
  }
  setItem(key: string, value: string) {
    this.values.set(key, value)
  }
  removeItem(key: string) {
    this.values.delete(key)
  }
}
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

void test("只有全局平台超级管理员且具备模块能力时才能操作私人定制", () => {
  const profile = (
    role: "SUPER_ADMIN" | "FINANCE",
    scope: string,
    capabilities: PlatformProfile["capabilities"],
  ): Pick<PlatformProfile, "grants" | "capabilities"> => ({
    grants: [{ role, scope_slug: scope }],
    capabilities,
  })
  assert.equal(customizationAccess(profile("SUPER_ADMIN", "*", ["SAAS_MODULES_V1"]), storeSlug), true)
  assert.equal(customizationAccess(profile("SUPER_ADMIN", storeSlug, ["SAAS_MODULES_V1"]), storeSlug), false)
  assert.equal(customizationAccess(profile("FINANCE", "*", ["SAAS_MODULES_V1"]), storeSlug), false)
  assert.equal(customizationAccess(profile("SUPER_ADMIN", "*", []), storeSlug), false)
  assert.equal(customizationAccess(profile("SUPER_ADMIN", "*", ["SAAS_MODULES_V1"]), "Bad Store"), false)
  assert.equal(customizationAccess(null, storeSlug), false)
  const allowed = profile("SUPER_ADMIN", "*", ["SAAS_MODULES_V1"])
  const session: { profile: PlatformProfile; sessionId: string } = {
    profile: { ...allowed, id: actorId, username: "platform", identity_type: "platform" }, sessionId,
  }
  assert.equal(customizationSessionMatches(session, context), true)
  assert.equal(customizationSessionMatches(session, { ...context, storeSlug: "Bad Store" }), false)
  assert.equal(customizationSessionMatches({ ...session, sessionId: "session-2" }, context), false)
  assert.equal(customizationSessionMatches({ ...session, profile: { ...session.profile, id: deliveryId } }, context), false)
  assert.equal(customizationSessionMatches({ ...session, profile: { ...session.profile, capabilities: [] } }, context), false)
  assert.equal(customizationSessionMatches(null, context), false)
})

void test("报价按输入原文校验整数分、版本、文本和交付日期", () => {
  const intent = createQuoteIntent(context, {
    contractNumber: "  H5-2026-002  ", contractVersion: "2",
    scope: "  客户侧首页展示调整  ", amountYuan: "240.50", deliveryDueOn: "2026-12-01",
  }, "quote-request-1")
  assert.deepEqual(intent.payload, {
    client_request_id: "quote-request-1", contract_number: "H5-2026-002", contract_version: 2,
    scope: "客户侧首页展示调整", amount_due_fen: 24050, delivery_due_on: "2026-12-01",
  })
  assert.equal(intent.projectId, null)
  assert.deepEqual(Object.keys(markerFor(intent)).sort(), [
    "actorId", "client_request_id", "operation", "projectId", "sessionId", "storeSlug", "version",
  ])
  assert.equal(formatFen(24050), "¥240.50")
  assert.equal(formatFen(Number.MAX_SAFE_INTEGER), "¥90,071,992,547,409.91")
  assert.equal(parseYuanToFen("0.01"), 1)
  assert.equal(parseYuanToFen("90071992547409.91"), Number.MAX_SAFE_INTEGER)
  for (const amount of ["0", "0.00", "1.234", "1e2", "-1", "90071992547409.92", "abc", ""]) {
    assert.throws(() => parseYuanToFen(amount), /金额/)
  }
  for (const contractNumber of ["", "a".repeat(81), "<script>", "a\u0000b", "a\nb", "a\u00a0b"]) {
    assert.throws(() => createQuoteIntent(context, {
      contractNumber, contractVersion: "1", scope: "客户侧", amountYuan: "1", deliveryDueOn: "2026-12-01",
    }, "quote-request-1"), /合同编号/)
  }
  for (const contractVersion of ["0", "-1", "1.5", "1e2", "01", "2147483648"]) {
    assert.throws(() => createQuoteIntent(context, {
      contractNumber: "H5-1", contractVersion, scope: "客户侧", amountYuan: "1", deliveryDueOn: "2026-12-01",
    }, "quote-request-1"), /合同版本/)
  }
  assert.throws(() => createQuoteIntent(context, {
    contractNumber: "H5-1", contractVersion: "1", scope: "a".repeat(1001), amountYuan: "1", deliveryDueOn: "2026-12-01",
  }, "quote-request-1"), /合同范围/)
  for (const date of ["2026-02-30", "2025-02-29", "999-01-01", "2026-2-3", ""]) {
    assert.throws(() => parseDeliveryDate(date), /交付日期/)
  }
  assert.equal(parseDeliveryDate("2024-02-29"), "2024-02-29")
})

void test("凭证、摘要、项目编号和带时区时间严格校验", () => {
  assert.equal(normalizeEvidenceRef("  offline:2026/11/receipt-0001  "), "offline:2026/11/receipt-0001")
  for (const ref of ["offline", ":x", "offline:", `${"a".repeat(49)}:x`, "offline:6222020200112233445", "offline:x y"]) {
    assert.throws(() => normalizeEvidenceRef(ref), /凭证引用/)
  }
  assert.equal(normalizeSha256("A".repeat(64)), sha)
  for (const digest of ["a".repeat(63), "g".repeat(64), ""]) {
    assert.throws(() => normalizeSha256(digest), /SHA-256/)
  }
  assert.equal(parseProjectId(`  ${projectId.toUpperCase()}  `), projectId)
  assert.throws(() => parseProjectId("not-a-uuid"), /项目编号/)
  assert.equal(parseObservedInstant("2026-11-01T09:00:00+08:00", "审批时间", { now }), approvedTime)
  assert.throws(() => parseObservedInstant("2026-11-01T09:00:00", "审批时间", { now }), /审批时间/)
  assert.throws(() => parseObservedInstant("2026-11-10T00:00:01.000Z", "审批时间", { now }), /晚于当前/)
  assert.throws(() => parseObservedInstant("2026-11-01T00:30:00.000Z", "交付时间", { now, notBefore: approvedTime }), /早于前序/)
  assert.match(localDateTimeToInstant("2026-11-01T10:00", "审批时间", now), /^\d{4}-\d{2}-\d{2}T\d{2}:00:00\.000Z$/)
  assert.throws(() => localDateTimeToInstant("2026-02-30T10:00", "审批时间", now), /审批时间/)
})

void test("详情解析校验金额守恒、事件依据和当前发布，状态按真实事件推导", () => {
  const full = parseDetail({
    events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent()],
    current: publishedEvent(),
  })
  const fullState = customizationState(full)
  assert.deepEqual([fullState.canApprove, fullState.canRecordPayment, fullState.canDeliver, fullState.canAccept, fullState.canPublish],
    [false, true, true, false, false])
  assert.equal(fullState.nextDeliveryVersion, 2)
  assert.equal(fullState.remainingFen, 17000)

  const delivered = parseDetail({ events: [approvedEvent(), deliveredEvent()] })
  assert.equal(customizationState(delivered).canAccept, true)
  assert.equal(customizationState(delivered).canPublish, false)
  const accepted = parseDetail({ events: [approvedEvent(), deliveredEvent(), acceptedEvent()] })
  assert.equal(customizationState(accepted).canPublish, true)
  const paid = parseDetail({ due: 7000, received: 7000, events: [approvedEvent()] })
  assert.equal(customizationState(paid).canRecordPayment, false)

  const delivery2 = deliveredEvent({
    id: delivery2Id, version: 2, artifact_ref: "artifact:boss-home-v2",
    artifact_sha256: sha4, occurred_at: delivered2Time, recorded_at: delivered2Time,
  })
  const acceptance2 = acceptedEvent({
    id: acceptance2Id, version: 2, basis_id: delivery2Id, evidence_ref: "acceptance:boss-home-v2",
    evidence_sha256: sha5, occurred_at: accepted2Time, recorded_at: accepted2Time,
  })
  const next = parseDetail({
    events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent(), delivery2, acceptance2],
    current: publishedEvent(),
  })
  const nextState = customizationState(next)
  assert.equal(nextState.canAccept, false)
  assert.equal(nextState.canPublish, true)
  assert.equal(nextState.nextDeliveryVersion, 3)

  for (const invalid of [
    detailValue({ events: [approvedEvent({ project_id: deliveryId })] }),
    detailValue({ due: 24000, received: 7000, receipts: [], events: [] }),
    { ...detailValue({ events: [approvedEvent()] }), project: { ...projectTerms(), amount_received_fen: 7000, amount_remaining_fen: 16000 } },
    detailValue({ events: [approvedEvent(), deliveredEvent({ basis_id: deliveryId })] }),
    detailValue({ events: [approvedEvent(), deliveredEvent(), acceptedEvent({ basis_id: approvalId })] }),
    detailValue({ events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent({ artifact_sha256: sha4 })], current: publishedEvent({ artifact_sha256: sha4 }) }),
    detailValue({ events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent()], current: null }),
    detailValue({ events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent()], current: publishedEvent({ version: 2 }) }),
    detailValue({ events: [approvedEvent(), approvedEvent({ id: deliveryId })] }),
    detailValue({ events: [approvedEvent(), deliveredEvent(), publishedEvent()], current: publishedEvent() }),
    detailValue({ events: [approvedEvent()], receipts: [receipt({ amount_fen: 7000 }), receipt({ id: deliveryId, client_request_id: "receipt-request-2" })] }),
  ]) {
    assert.throws(() => parseCustomizationDetail(invalid, { storeSlug, projectId }), /待核|不一致|重复|依据|异常|缺失|合计/)
  }
  assert.throws(() => parseCustomizationDetail(
    detailValue({ events: [approvedEvent()] }), { storeSlug: "xinan", projectId },
  ), /门店/)
})

void test("审批、收款、交付、验收和发布按当前详情生成精确载荷", () => {
  const approved = parseDetail({ events: [approvedEvent()] })
  const approvalIntent = createApproveIntent(context, parseDetail(), {
    signedAt: approvedTime, evidenceRef: "contract:project-signed", evidenceSha256: sha.toUpperCase(),
  }, "action-request-1", now)
  assert.deepEqual(approvalIntent.payload, {
    client_request_id: "action-request-1", signed_at: approvedTime,
    evidence_ref: "contract:project-signed", evidence_sha256: sha,
  })
  assert.throws(() => createApproveIntent(context, approved, {
    signedAt: approvedTime, evidenceRef: "contract:project-signed", evidenceSha256: sha,
  }, "action-request-2", now), /已审批/)

  const receiptIntent = createReceiptIntent(context, approved, {
    amountYuan: "170.00", receivedAt: receivedTime,
    evidenceRef: "offline:2026/11/receipt-0002", evidenceSha256: sha.toUpperCase(),
  }, "action-request-1", now)
  assert.deepEqual(receiptIntent.payload, {
    client_request_id: "action-request-1", amount_fen: 17000, received_at: receivedTime,
    evidence_ref: "offline:2026/11/receipt-0002", evidence_sha256: sha,
  })
  assert.throws(() => createReceiptIntent(context, approved, {
    amountYuan: "240.01", receivedAt: receivedTime, evidenceRef: "offline:receipt-2", evidenceSha256: sha,
  }, "action-request-2", now), /待核余额/)
  assert.throws(() => createReceiptIntent(context, parseDetail({ due: 7000, received: 7000, events: [approvedEvent()] }), {
    amountYuan: "0.01", receivedAt: receivedTime, evidenceRef: "offline:receipt-2", evidenceSha256: sha,
  }, "action-request-2", now), /已核清/)

  const deliverIntent = createDeliverIntent(context, approved, {
    artifactRef: "artifact:boss-home-v1", artifactSha256: sha2.toUpperCase(), deliveredAt: deliveredTime,
  }, "action-request-1", now)
  assert.deepEqual(deliverIntent.payload, {
    client_request_id: "action-request-1", version: 1,
    artifact_ref: "artifact:boss-home-v1", artifact_sha256: sha2, delivered_at: deliveredTime,
  })
  assert.throws(() => createDeliverIntent(context, approved, {
    artifactRef: "artifact:boss-home-v1", artifactSha256: sha2, deliveredAt: "2026-11-01T00:30:00.000Z",
  }, "action-request-2", now), /早于前序/)

  const delivered = parseDetail({ events: [approvedEvent(), deliveredEvent()] })
  const acceptIntent = createAcceptIntent(context, delivered, {
    acceptedAt: acceptedTime, evidenceRef: "acceptance:boss-home-v1", evidenceSha256: sha3,
  }, "action-request-1", now)
  assert.deepEqual(acceptIntent.payload, {
    client_request_id: "action-request-1", version: 1, delivery_id: deliveryId,
    artifact_sha256: sha2, accepted_at: acceptedTime,
    evidence_ref: "acceptance:boss-home-v1", evidence_sha256: sha3,
  })
  assert.throws(() => createAcceptIntent(context, delivered, {
    acceptedAt: "2026-11-02T00:30:00.000Z", evidenceRef: "acceptance:boss-home-v1", evidenceSha256: sha3,
  }, "action-request-2", now), /早于前序/)
  assert.throws(() => createAcceptIntent(context, parseDetail({ events: [approvedEvent(), deliveredEvent(), acceptedEvent()] }), {
    acceptedAt: acceptedTime, evidenceRef: "acceptance:boss-home-v1", evidenceSha256: sha3,
  }, "action-request-2", now), /已验收/)

  const accepted = parseDetail({ events: [approvedEvent(), deliveredEvent(), acceptedEvent()] })
  const publishIntent = createPublishIntent(context, accepted, "action-request-1")
  assert.deepEqual(publishIntent.payload, {
    client_request_id: "action-request-1", version: 1,
    expected_published_version: 0, acceptance_id: acceptanceId,
  })
  const published = parseDetail({
    events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent()],
    current: publishedEvent(),
  })
  assert.throws(() => createPublishIntent(context, published, "action-request-2"), /已发布|版本/)
  const delivery2 = deliveredEvent({
    id: delivery2Id, version: 2, artifact_ref: "artifact:boss-home-v2",
    artifact_sha256: sha4, occurred_at: delivered2Time, recorded_at: delivered2Time,
  })
  const acceptance2 = acceptedEvent({
    id: acceptance2Id, version: 2, basis_id: delivery2Id, evidence_ref: "acceptance:boss-home-v2",
    evidence_sha256: sha5, occurred_at: accepted2Time, recorded_at: accepted2Time,
  })
  const next = parseDetail({
    events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent(), deliveredEvent({
      id: delivery2Id, version: 2, artifact_ref: "artifact:boss-home-v2",
      artifact_sha256: sha4, occurred_at: delivered2Time, recorded_at: delivered2Time,
    })],
    current: publishedEvent(),
  })
  assert.throws(() => createPublishIntent(context, next, "action-request-2"), /验收/)
  const nextAccepted = parseDetail({
    events: [approvedEvent(), deliveredEvent(), acceptedEvent(), publishedEvent(), delivery2, acceptance2],
    current: publishedEvent(),
  })
  assert.deepEqual(createPublishIntent(context, nextAccepted, "action-request-2").payload, {
    client_request_id: "action-request-2", version: 2,
    expected_published_version: 1, acceptance_id: acceptance2Id,
  })
})

void test("写回执和原请求查回严格匹配门店、请求号、操作和项目", () => {
  const intent = actionIntent()
  const event = approvedEvent()
  const result = parseWriteResponse(writeResponse(intent, { project_id: projectId, event }), intent)
  assert.equal(result.operation, "approve")
  assert.equal(result.operation === "approve" && result.event.kind, "APPROVED")
  const quoteIntent = createQuoteIntent(context, {
    contractNumber: "H5-2026-002", contractVersion: "1", scope: "客户侧",
    amountYuan: "1.00", deliveryDueOn: "2026-12-01",
  }, "quote-request-1")
  const quote = parseWriteResponse(writeResponse(quoteIntent, { project: projectTerms() }), quoteIntent)
  assert.equal(quote.operation === "quote" && quote.project.id, projectId)
  const receiptIntent = createReceiptIntent(context, parseDetail({ events: [approvedEvent()] }), {
    amountYuan: "70.00", receivedAt: receivedTime,
    evidenceRef: "offline:2026/11/receipt-0001", evidenceSha256: sha,
  }, "action-request-1", now)
  const paid = parseWriteResponse(writeResponse(receiptIntent, {
    project_id: projectId, receipt: receipt(), amount_received_fen: 7000,
  }), receiptIntent)
  assert.equal(paid.operation === "receipts" && paid.receipt.amount_fen, 7000)

  for (const value of [
    { ...writeResponse(intent, { project_id: projectId, event }), store_slug: "xinan" },
    { ...writeResponse(intent, { project_id: projectId, event }), client_request_id: "other" },
    receiptReply("NOT_FOUND"),
    writeResponse(intent, { project_id: deliveryId, event }),
    writeResponse(intent, { project_id: projectId, event: deliveredEvent() }),
    writeResponse(intent, { branding: {} }),
  ]) {
    assert.throws(() => parseWriteResponse(value, intent), /不一致|待核|异常|未确认/)
  }
  const marker = markerFor(intent)
  assert.deepEqual(parseReceiptResponse(receiptReply("NOT_FOUND"), marker), { status: "NOT_FOUND" })
  const found = parseReceiptResponse(receiptReply("APPLIED", { project_id: projectId, event }), marker)
  assert.equal(found.status, "APPLIED")
  assert.throws(() => parseReceiptResponse({ ...receiptReply("NOT_FOUND"), result: {} }, marker), /异常/)
  assert.throws(() => parseReceiptResponse(receiptReply("APPLIED", { project_id: projectId, event: deliveredEvent() }), marker), /不一致/)
})

void test("核对标记只保存最小字段，按门店/账号/会话隔离且不误清他人标记", () => {
  const storage = new MemoryStorage()
  const marker = markerFor(actionIntent("marker-request-1"))
  saveCustomizationMarker(storage, context, marker)
  const raw = storage.getItem(customizationStorageKey(context))
  if (raw === null) throw new Error("测试原始标记未保存")
  const parsedRaw: unknown = JSON.parse(raw)
  if (!isRecord(parsedRaw)) throw new Error("测试标记不是对象")
  assert.deepEqual(Object.keys(parsedRaw).sort(), [
    "actorId", "client_request_id", "operation", "projectId", "sessionId", "storeSlug", "version",
  ])
  assert.doesNotMatch(raw, /evidence|artifact|sha|scope|amount|contract/i)
  assert.deepEqual(readCustomizationMarker(storage, context), marker)
  assert.notEqual(customizationStorageKey(context), customizationStorageKey({ ...context, storeSlug: "xinan" }))
  assert.notEqual(customizationStorageKey(context), customizationStorageKey({ ...context, sessionId: "session-2" }))
  assert.equal(readCustomizationMarker(storage, { ...context, storeSlug: "xinan" }), null)
  assert.equal(readCustomizationMarker(storage, { ...context, actorId: deliveryId }), null)
  assert.throws(() => parseCustomizationMarker(raw, { ...context, actorId: deliveryId }), /不一致/)
  const stale = { ...marker, client_request_id: "other-request" }
  assert.equal(clearCustomizationMarker(storage, context, stale), false)
  assert.ok(storage.getItem(customizationStorageKey(context)))
  assert.equal(clearCustomizationMarker(storage, context, marker), true)
  assert.equal(readCustomizationMarker(storage, context), null)
  for (const bad of [
    "{}",
    JSON.stringify({ ...marker, extra: "evidence:secret" }),
    JSON.stringify({ ...marker, projectId: null }),
    JSON.stringify({ ...marker, operation: "quote" }),
    JSON.stringify({ ...marker, client_request_id: "bad id" }),
  ]) {
    assert.throws(() => parseCustomizationMarker(bad, context), /标记|无效|不一致|有效/)
  }
  const brokenStorage = {
    getItem: () => { throw new Error("denied") },
    setItem: () => { throw new Error("denied") },
    removeItem: () => { throw new Error("denied") },
  }
  assert.throws(() => readCustomizationMarker(brokenStorage, context), CustomizationStorageError)
  assert.throws(() => saveCustomizationMarker(brokenStorage, context, marker), CustomizationStorageError)
  assert.equal(clearCustomizationMarker(brokenStorage, context, marker), false)
})

void test("提交先留存标记，未知结果保留标记，明确拒绝才清理", async () => {
  const storage = new MemoryStorage()
  const intent = actionIntent("submit-request-1")
  const marker = markerFor(intent)
  const result: CustomizationResult = {
    operation: "approve", projectId, event: {
      id: approvalId, project_id: projectId, kind: "APPROVED", version: 0, basis_id: null,
      actor_id: actorId, occurred_at: approvedTime, recorded_at: approvedTime,
      evidence_ref: "contract:project-signed", evidence_sha256: sha,
    },
  }
  const events: string[] = []
  const outcome = await submitCustomizationWrite(intent, {
    save: value => { events.push("save"); saveCustomizationMarker(storage, context, value) },
    send: async () => { events.push("send"); assert.deepEqual(readCustomizationMarker(storage, context), marker); return result },
    clear: value => { events.push("clear"); return clearCustomizationMarker(storage, context, value) },
  })
  assert.deepEqual(events, ["save", "send", "clear"])
  assert.equal(outcome.cleared, true)
  assert.equal(readCustomizationMarker(storage, context), null)

  for (const cause of [
    Object.assign(new Error("network down"), { name: "PlatformNetworkError" }),
    Object.assign(new Error("服务暂不可用"), { status: 503, code: "H5_CONTRACT_UNAVAILABLE" }),
    Object.assign(new Error("timeout"), { status: 408, code: "TIMEOUT" }),
  ]) {
    saveCustomizationMarker(storage, context, marker)
    const unknownEvents: string[] = []
    await assert.rejects(() => submitCustomizationWrite(intent, {
      save: () => { unknownEvents.push("save") },
      send: async () => { unknownEvents.push("send"); throw cause },
      clear: () => { unknownEvents.push("clear"); return clearCustomizationMarker(storage, context, marker) },
    }))
    assert.deepEqual(unknownEvents, ["save", "send"])
    assert.deepEqual(readCustomizationMarker(storage, context), marker)
    assert.equal(customizationFailure(cause).clear, false)
    assert.match(customizationWriteMessage(cause), /原请求号查回|不要换号|保留/)
  }
  for (const status of [400, 404, 409]) {
    const cause = Object.assign(new Error("rejected"), { status, code: "REQUEST_ID_CONFLICT" })
    assert.equal(customizationFailure(cause).clear, true)
    const clearEvents: string[] = []
    await assert.rejects(() => submitCustomizationWrite(intent, {
      save: () => {},
      send: async () => { throw cause },
      clear: value => { clearEvents.push("clear"); return clearCustomizationMarker(storage, context, value) },
    }))
    assert.deepEqual(clearEvents, ["clear"])
  }
  for (const status of [401, 403]) {
    const cause = Object.assign(new Error("denied"), { status, code: "PLATFORM_FORBIDDEN" })
    assert.equal(customizationFailure(cause).clear, false)
    const clearEvents: string[] = []
    await assert.rejects(() => submitCustomizationWrite(intent, {
      save: () => {},
      send: async () => { throw cause },
      clear: () => { clearEvents.push("clear"); return true },
    }))
    assert.deepEqual(clearEvents, [])
  }
  const entitlementDenied = Object.assign(new Error("本店 H5 定制发布授权未生效"), {
    status: 403, code: "H5_CUSTOMIZATION_NOT_ALLOWED",
  })
  assert.deepEqual(customizationFailure(entitlementDenied), { kind: "rejected", clear: true })
  assert.doesNotMatch(customizationWriteMessage(entitlementDenied), /原请求标记仍保留/)
  const sendEvents: string[] = []
  await assert.rejects(() => submitCustomizationWrite(intent, {
    save: () => { throw new CustomizationStorageError() },
    send: async () => { sendEvents.push("send"); return result },
    clear: () => true,
  }), CustomizationStorageError)
  assert.deepEqual(sendEvents, [])
  const pendingMarker = markerFor(intent)
  assert.equal(customizationRetryId(null, false, "quote", null, "active-request"), "active-request")
  assert.equal(customizationRetryId(pendingMarker, false, "approve", projectId, "active-request"), null)
  assert.equal(customizationRetryId(pendingMarker, true, "receipts", projectId, "active-request"), null)
  assert.equal(customizationRetryId(pendingMarker, true, "approve", deliveryId, "active-request"), null)
  assert.equal(customizationRetryId(pendingMarker, true, "approve", projectId, "active-request"), "submit-request-1")
  const quoteMarker: CustomizationMarker = {
    version: 1, storeSlug, actorId, sessionId, operation: "quote",
    projectId: null, client_request_id: "quote-retry-1",
  }
  assert.equal(customizationRetryId(quoteMarker, true, "quote", null, "active-request"), "quote-retry-1")
})

void test("未知或错误回执按同人本店原请求号查回，未找到时不清理标记", async () => {
  const storage = new MemoryStorage()
  const marker = markerFor(actionIntent())
  saveCustomizationMarker(storage, context, marker)
  const notFound = await recoverCustomizationWrite(marker, {
    read: async () => receiptReply("NOT_FOUND"),
    clear: value => clearCustomizationMarker(storage, context, value),
  })
  assert.deepEqual(notFound, { status: "NOT_FOUND" })
  assert.deepEqual(readCustomizationMarker(storage, context), marker)

  const event = approvedEvent()
  const found = await recoverCustomizationWrite(marker, {
    read: async () => receiptReply("APPLIED", { project_id: projectId, event }),
    clear: value => clearCustomizationMarker(storage, context, value),
  })
  assert.equal(found.status, "FOUND")
  assert.equal(found.status === "FOUND" && found.result.operation, "approve")
  assert.equal(readCustomizationMarker(storage, context), null)

  for (const raw of [
    { ...receiptReply("APPLIED", { project_id: projectId, event }), store_slug: "xinan" },
    { ...receiptReply("APPLIED", { project_id: projectId, event }), client_request_id: "other" },
    receiptReply("APPLIED", { project_id: deliveryId, event }),
    receiptReply("APPLIED", { project_id: projectId, event: deliveredEvent() }),
    receiptReply("APPLIED", { branding: {} }),
    { ...receiptReply("APPLIED", { project_id: projectId, event }), status: "PROCESSING" },
  ]) {
    const clearCalls: string[] = []
    await assert.rejects(() => recoverCustomizationWrite(marker, {
      read: async () => raw,
      clear: () => { clearCalls.push("clear"); return true },
    }), /不一致|待核|异常/)
    assert.deepEqual(clearCalls, [])
  }
  const readFailure = Object.assign(new Error("服务暂不可用"), { status: 503 })
  await assert.rejects(() => recoverCustomizationWrite(marker, {
    read: async () => { throw readFailure },
    clear: () => true,
  }))
  const uncleared = await recoverCustomizationWrite(marker, {
    read: async () => receiptReply("APPLIED", { project_id: projectId, event }),
    clear: () => false,
  })
  assert.equal(uncleared.status, "FOUND")
  assert.equal(uncleared.status === "FOUND" && uncleared.cleared, false)
  const quoteMarker: CustomizationMarker = {
    version: 1, storeSlug, actorId, sessionId, operation: "quote",
    projectId: null, client_request_id: "quote-request-1",
  }
  const quoteFound = await recoverCustomizationWrite(quoteMarker, {
    read: async () => ({
      store_slug: storeSlug, client_request_id: "quote-request-1",
      status: "APPLIED", result: { project: projectTerms() },
    }),
    clear: () => true,
  })
  assert.equal(quoteFound.status, "FOUND")
  assert.equal(quoteFound.status === "FOUND" && quoteFound.result.operation, "quote")
})
