/** 平台授权合同与线下到账：严格解析服务端事实、精确人民币分与同范围待核对。 */

import { hasControlCharacter } from "./control-characters.ts"

export type BillingProfileLike = {
  id: string
  grants: readonly { role: string; scope_slug: string }[]
}
export type BillingSessionLike = { sessionId: string; profile: BillingProfileLike } | null | undefined
export type BillingScope = {
  actorId: string
  sessionId: string
  storeId: number
  storeSlug: string
  contractId: string
}
export type LicenseStoreLike = { id: number; slug: string }

export const LICENSE_CONTRACT_STATUS_LABELS = {
  UNPAID: "未收款",
  PARTIAL: "部分收款",
  PAID: "已收款",
} as const
export type LicenseContractStatus = keyof typeof LICENSE_CONTRACT_STATUS_LABELS

export type LicenseReceipt = {
  id: string
  request_id: string
  amount_fen: number
  received_on: string
  note: string
  voided_at: string | null
  void_reason: string
}
export type LicenseAuditActor = { id: string; username: string; nickname: string }
type AuditBase = { id: number; target_id: string; created_at: string; actor: LicenseAuditActor }
export type LicenseAuditEvent =
  | (AuditBase & {
      action: "license.contract_amount_changed"
      target_type: "license_contract"
      detail: { before_fen: number; after_fen: number; reason: string }
    })
  | (AuditBase & {
      action: "license.receipt_recorded"
      target_type: "license_receipt"
      detail: { contract_id: string; amount_fen: number; received_on: string; note: string }
    })
  | (AuditBase & {
      action: "license.receipt_voided"
      target_type: "license_receipt"
      detail: { contract_id: string; reason: string }
    })
export type LicenseContractSummary = {
  id: string
  store_slug: string
  amount_due_fen: number
  amount_received_fen: number
  amount_remaining_fen: number
  status: LicenseContractStatus
}
export type LicenseContractDetail = LicenseContractSummary & {
  receipts: LicenseReceipt[]
  audit_events: LicenseAuditEvent[]
}
export type LicenseReceiptResult = LicenseReceipt & { newly_recorded: boolean }
export type DuePayload = { amount_due_fen: number; reason: string }
export type ReceiptPayload = {
  request_id: string
  amount_fen: number
  received_on: string
  note: string
}
export type VoidPayload = { reason: string }
export type DueForm = { amountYuan: string; reason: string }
export type ReceiptForm = { amountYuan: string; receivedOn: string; note: string }

export type LicensePendingMarker =
  | {
      version: 1
      scope: BillingScope
      kind: "due"
      payload: DuePayload
      baselineAuditId: number
    }
  | { version: 1; scope: BillingScope; kind: "receipt"; payload: ReceiptPayload }
  | { version: 1; scope: BillingScope; kind: "void"; receiptId: string; reason: string }
export type PendingVerification = {
  status: "confirmed" | "absent" | "conflict"
  message: string
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const STORE_SLUG_RE = /^[a-z][a-z0-9-]{0,47}$/
const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/
const INSTANT_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
const FORMAT = "授权合同响应格式异常，已停止展示。"
const DETAIL_KEYS = [
  "id", "store_slug", "amount_due_fen", "amount_received_fen",
  "amount_remaining_fen", "status", "receipts", "audit_events",
] as const
const SUMMARY_KEYS = [
  "id", "store_slug", "amount_due_fen", "amount_received_fen",
  "amount_remaining_fen", "status",
] as const
const RECEIPT_KEYS = [
  "id", "request_id", "amount_fen", "received_on", "note", "voided_at", "void_reason",
] as const
const AUDIT_KEYS = ["id", "action", "target_type", "target_id", "created_at", "actor", "detail"] as const
const ACTOR_KEYS = ["id", "username", "nickname"] as const
const SCOPE_KEYS = ["actorId", "sessionId", "storeId", "storeSlug", "contractId"] as const
const PENDING_PREFIX = "pilot:fronted:platform:license-billing:"
const MAX_FEN = BigInt(Number.MAX_SAFE_INTEGER)

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every(key => Object.hasOwn(value, key))
}
function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value)
}
function isDate(value: unknown): value is string {
  if (typeof value !== "string") return false
  const match = DATE_RE.exec(value)
  if (!match) return false
  const [, yearText, monthText, dayText] = match
  if (!yearText || !monthText || !dayText) return false
  const year = Number(yearText)
  const month = Number(monthText)
  const day = Number(dayText)
  const date = new Date(Date.UTC(year, month - 1, day))
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day
}
function isInstant(value: unknown): value is string {
  return typeof value === "string" && INSTANT_RE.test(value) && Number.isFinite(Date.parse(value))
}
function isFen(value: unknown, allowZero: boolean): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && (allowZero ? value >= 0 : value > 0)
}
function isPlainText(value: unknown, max: number, requireNonEmpty = false): value is string {
  return typeof value === "string" && value.length <= max && !hasControlCharacter(value) &&
    (!requireNonEmpty || value.trim().length > 0)
}
function isReason(value: unknown): value is string {
  return isPlainText(value, 200, true) && value === value.trim()
}
function notAllowed(): never {
  throw new Error(FORMAT)
}
function derivedStatus(due: number, received: number): LicenseContractStatus {
  return received === due ? "PAID" : received === 0 ? "UNPAID" : "PARTIAL"
}

export function licenseBillingAccess(profile: BillingProfileLike | null | undefined): boolean {
  return !!profile && Array.isArray(profile.grants) &&
    profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")
}
export function billingScopeAllowed(scope: BillingScope, session: BillingSessionLike): boolean {
  return !!session && session.profile.id === scope.actorId && session.sessionId === scope.sessionId &&
    licenseBillingAccess(session.profile)
}
export function validLicenseTarget(store: LicenseStoreLike, contractId: string): boolean {
  return Number.isSafeInteger(store.id) && store.id > 0 &&
    STORE_SLUG_RE.test(store.slug) && isUuid(contractId)
}

export function licenseContractPath(contractId: string): `license-contracts/${string}` {
  if (!isUuid(contractId)) throw new Error("合同编号无效。")
  return `license-contracts/${encodeURIComponent(contractId)}`
}
export function licenseContractReceiptsPath(contractId: string): `license-contracts/${string}` {
  if (!isUuid(contractId)) throw new Error("合同编号无效。")
  return `license-contracts/${encodeURIComponent(contractId)}/receipts`
}
export function licenseReceiptVoidPath(receiptId: string): `license-receipts/${string}` {
  if (!isUuid(receiptId)) throw new Error("收据编号无效。")
  return `license-receipts/${encodeURIComponent(receiptId)}`
}

export function parseYuanTextToFen(value: string, allowZero: boolean): number | null {
  const text = value.trim()
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(text)) return null
  const [whole = "0", fraction = ""] = text.split(".")
  const fen = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0") || "0")
  if (fen > MAX_FEN || (!allowZero && fen <= 0n)) return null
  return Number(fen)
}
export function fenToYuanText(fen: number): string {
  if (!Number.isSafeInteger(fen) || fen < 0) throw new Error("金额无效。")
  const value = BigInt(fen)
  return `${value / 100n}.${(value % 100n).toString().padStart(2, "0")}`
}

export function dueInputError(input: DueForm, receivedFen: number): string {
  if (!Number.isSafeInteger(receivedFen) || receivedFen < 0) return "累计实收待核对，暂不能调整应收。"
  const amount = parseYuanTextToFen(input.amountYuan, true)
  if (amount === null) return "请输入合法的人民币金额，最多两位小数。"
  if (amount < receivedFen) return "合同应收不能低于累计实收。"
  if (!input.reason.trim()) return "请填写变更原因。"
  if (input.reason.trim().length > 200) return "变更原因不能超过 200 字。"
  return ""
}
export function buildDuePayload(input: DueForm, receivedFen: number): DuePayload {
  const error = dueInputError(input, receivedFen)
  if (error) throw new Error(error)
  const amountDueFen = parseYuanTextToFen(input.amountYuan, true)
  if (amountDueFen === null) throw new Error("请输入合法的人民币金额，最多两位小数。")
  return { amount_due_fen: amountDueFen, reason: input.reason.trim() }
}

export function receiptInputError(input: ReceiptForm, remainingFen: number): string {
  const amount = parseYuanTextToFen(input.amountYuan, false)
  if (amount === null) return "请输入大于零的人民币金额，最多两位小数。"
  if (!Number.isSafeInteger(remainingFen) || remainingFen < 0) return "剩余应收待核对，暂不能登记到账。"
  if (amount > remainingFen) return "本次到账不能超过合同剩余应收。"
  if (!isDate(input.receivedOn)) return "请选择有效的到账日期。"
  if (input.note.trim().length > 200) return "备注不能超过 200 字。"
  return ""
}
export function buildReceiptPayload(input: ReceiptForm, requestId: string, remainingFen: number): ReceiptPayload {
  const error = receiptInputError(input, remainingFen)
  if (error) throw new Error(error)
  if (!isUuid(requestId)) throw new Error("收款请求编号无效。")
  const amountFen = parseYuanTextToFen(input.amountYuan, false)
  if (amountFen === null) throw new Error("请输入大于零的人民币金额，最多两位小数。")
  return {
    request_id: requestId,
    amount_fen: amountFen,
    received_on: input.receivedOn,
    note: input.note.trim(),
  }
}
export function voidInputError(reason: string): string {
  const value = reason.trim()
  if (!value) return "请填写作废原因。"
  if (value.length > 200) return "作废原因不能超过 200 字。"
  return ""
}
export function buildVoidPayload(reason: string): VoidPayload {
  const error = voidInputError(reason)
  if (error) throw new Error(error)
  return { reason: reason.trim() }
}

function parseActor(value: unknown): LicenseAuditActor {
  if (!record(value) || !exactKeys(value, ACTOR_KEYS)) notAllowed()
  const { id, username, nickname } = value
  if (!isUuid(id) || !isPlainText(username, 150, true) || !isPlainText(nickname, 80)) notAllowed()
  return { id, username, nickname }
}
function parseReceiptFields(value: Record<string, unknown>): LicenseReceipt {
  const { id, request_id, amount_fen, received_on, note, voided_at, void_reason } = value
  if (!isUuid(id) || !isUuid(request_id) || !isFen(amount_fen, false) ||
      !isDate(received_on) || !isPlainText(note, 200) ||
      !(voided_at === null || isInstant(voided_at)) || !isPlainText(void_reason, 200)) notAllowed()
  if (voided_at === null ? void_reason !== "" : !void_reason.trim()) notAllowed()
  return { id, request_id, amount_fen, received_on, note, voided_at, void_reason }
}
function parseSummaryFields(value: Record<string, unknown>): LicenseContractSummary {
  const { id, store_slug, amount_due_fen, amount_received_fen, amount_remaining_fen, status } = value
  if (!isUuid(id) || typeof store_slug !== "string" || !STORE_SLUG_RE.test(store_slug) ||
      !isFen(amount_due_fen, true) || !isFen(amount_received_fen, true) ||
      !isFen(amount_remaining_fen, true) ||
      amount_due_fen - amount_received_fen !== amount_remaining_fen ||
      !(status === "UNPAID" || status === "PARTIAL" || status === "PAID") ||
      status !== derivedStatus(amount_due_fen, amount_received_fen)) notAllowed()
  return {
    id,
    store_slug,
    amount_due_fen,
    amount_received_fen,
    amount_remaining_fen,
    status,
  }
}
function parseAuditEvent(value: unknown, contractId: string, receiptIds: ReadonlySet<string>): LicenseAuditEvent {
  if (!record(value) || !exactKeys(value, AUDIT_KEYS)) notAllowed()
  const { id, action, target_type, target_id, created_at, actor: rawActor, detail } = value
  if (!isFen(id, false) || !isInstant(created_at) || typeof target_id !== "string" || !record(detail)) notAllowed()
  const base = {
    id,
    target_id,
    created_at,
    actor: parseActor(rawActor),
  }
  if (action === "license.contract_amount_changed") {
    if (target_type !== "license_contract" || target_id !== contractId ||
        !exactKeys(detail, ["before_fen", "after_fen", "reason"])) notAllowed()
    const { before_fen, after_fen, reason } = detail
    if (!isFen(before_fen, true) || !isFen(after_fen, true) || !isReason(reason)) notAllowed()
    return {
      ...base,
      action: "license.contract_amount_changed",
      target_type: "license_contract",
      detail: { before_fen, after_fen, reason },
    }
  }
  if (action === "license.receipt_recorded") {
    if (target_type !== "license_receipt" || !isUuid(target_id) || !receiptIds.has(target_id) ||
        !exactKeys(detail, ["contract_id", "amount_fen", "received_on", "note"])) notAllowed()
    const { contract_id, amount_fen, received_on, note } = detail
    if (contract_id !== contractId || !isFen(amount_fen, false) ||
        !isDate(received_on) || !isPlainText(note, 200)) notAllowed()
    return {
      ...base,
      action: "license.receipt_recorded",
      target_type: "license_receipt",
      detail: { contract_id, amount_fen, received_on, note },
    }
  }
  if (action === "license.receipt_voided") {
    if (target_type !== "license_receipt" || !isUuid(target_id) || !receiptIds.has(target_id) ||
        !exactKeys(detail, ["contract_id", "reason"])) notAllowed()
    const { contract_id, reason } = detail
    if (contract_id !== contractId || !isReason(reason)) notAllowed()
    return {
      ...base,
      action: "license.receipt_voided",
      target_type: "license_receipt",
      detail: { contract_id, reason },
    }
  }
  return notAllowed()
}

export function parseLicenseContractDetail(
  value: unknown,
  expected: { storeSlug: string; contractId: string },
): LicenseContractDetail {
  if (!record(value) || !exactKeys(value, DETAIL_KEYS) || !isUuid(expected.contractId) ||
      !STORE_SLUG_RE.test(expected.storeSlug)) notAllowed()
  const summary = parseSummaryFields(value)
  if (summary.id !== expected.contractId || summary.store_slug !== expected.storeSlug) {
    throw new Error("授权合同不属于当前门店或合同编号，已停止展示。")
  }
  const rawReceipts = value.receipts
  const rawAudits = value.audit_events
  if (!Array.isArray(rawReceipts) || rawReceipts.length > 10_000 ||
      !Array.isArray(rawAudits) || rawAudits.length > 10_000) notAllowed()
  const receiptItems: readonly unknown[] = rawReceipts
  const auditItems: readonly unknown[] = rawAudits
  const receiptIds = new Set<string>()
  const requestIds = new Set<string>()
  let received = 0
  const receipts = receiptItems.map((item): LicenseReceipt => {
    if (!record(item) || !exactKeys(item, RECEIPT_KEYS)) notAllowed()
    const receipt = parseReceiptFields(item)
    if (receiptIds.has(receipt.id) || requestIds.has(receipt.request_id)) notAllowed()
    receiptIds.add(receipt.id)
    requestIds.add(receipt.request_id)
    if (receipt.voided_at === null) {
      received += receipt.amount_fen
      if (!Number.isSafeInteger(received) || received > summary.amount_due_fen) notAllowed()
    }
    return receipt
  })
  if (received !== summary.amount_received_fen) {
    throw new Error("授权合同收款清单与累计实收不一致，已停止展示。")
  }
  const auditIds = new Set<number>()
  const auditEvents = auditItems.map((item): LicenseAuditEvent => {
    const event = parseAuditEvent(item, summary.id, receiptIds)
    if (auditIds.has(event.id)) notAllowed()
    auditIds.add(event.id)
    return event
  })
  return { ...summary, receipts, audit_events: auditEvents }
}

export function parseLicenseContractUpdateResult(
  value: unknown,
  expected: { storeSlug: string; contractId: string; amountDueFen: number },
): LicenseContractSummary {
  if (!record(value) || !exactKeys(value, SUMMARY_KEYS)) {
    throw new Error("合同应收回执格式异常，请核对最新合同清单。")
  }
  const summary = parseSummaryFields(value)
  if (summary.id !== expected.contractId || summary.store_slug !== expected.storeSlug) {
    throw new Error("合同应收回执不是原门店或原合同，请核对最新合同清单。")
  }
  if (summary.amount_due_fen !== expected.amountDueFen) {
    throw new Error("合同应收回执金额与原请求不一致，请核对最新合同清单。")
  }
  return summary
}
export function parseLicenseReceiptResult(value: unknown, expected: ReceiptPayload): LicenseReceiptResult {
  if (!record(value) || !exactKeys(value, [...RECEIPT_KEYS, "newly_recorded"]) ||
      typeof value.newly_recorded !== "boolean") {
    throw new Error("到账登记回执格式异常，请核对最新合同清单。")
  }
  const newlyRecorded = value.newly_recorded
  const receipt = parseReceiptFields(value)
  if (receipt.request_id !== expected.request_id || receipt.amount_fen !== expected.amount_fen ||
      receipt.received_on !== expected.received_on || receipt.note !== expected.note ||
      (newlyRecorded && receipt.voided_at !== null)) {
    throw new Error("到账登记回执与原请求不一致，请核对最新合同清单。")
  }
  return { ...receipt, newly_recorded: newlyRecorded }
}
export function parseLicenseReceiptVoidResult(
  value: unknown,
  expected: { receipt: LicenseReceipt; reason: string },
): LicenseReceipt {
  if (!record(value) || !exactKeys(value, RECEIPT_KEYS)) {
    throw new Error("收据作废回执格式异常，请核对最新合同清单。")
  }
  const receipt = parseReceiptFields(value)
  if (receipt.id !== expected.receipt.id || receipt.request_id !== expected.receipt.request_id ||
      receipt.amount_fen !== expected.receipt.amount_fen ||
      receipt.received_on !== expected.receipt.received_on || receipt.note !== expected.receipt.note) {
    throw new Error("收据作废回执与原收据不一致，请核对最新合同清单。")
  }
  if (receipt.voided_at === null || receipt.void_reason !== expected.reason.trim()) {
    throw new Error("收据作废回执未确认原请求作废，请核对最新合同清单。")
  }
  return receipt
}

export function latestAuditEventId(detail: LicenseContractDetail): number {
  return detail.audit_events.reduce((max, event) => Math.max(max, event.id), 0)
}

function parseScope(value: unknown): BillingScope {
  if (!record(value) || !exactKeys(value, SCOPE_KEYS) || !isUuid(value.actorId) ||
      !isPlainText(value.sessionId, 200, true) || !Number.isSafeInteger(value.storeId) ||
      typeof value.storeId !== "number" || value.storeId <= 0 ||
      typeof value.storeSlug !== "string" || !STORE_SLUG_RE.test(value.storeSlug) ||
      !isUuid(value.contractId)) {
    throw new Error("本机待核对记录范围无效，已暂停写入；请先核对合同记录。")
  }
  return {
    actorId: value.actorId,
    sessionId: value.sessionId,
    storeId: value.storeId,
    storeSlug: value.storeSlug,
    contractId: value.contractId,
  }
}
function sameScope(a: BillingScope, b: BillingScope): boolean {
  return a.actorId === b.actorId && a.sessionId === b.sessionId && a.storeId === b.storeId &&
    a.storeSlug === b.storeSlug && a.contractId === b.contractId
}

export function pendingMarkerKey(scope: BillingScope): string {
  return `${PENDING_PREFIX}${scope.actorId}:${scope.sessionId}:${scope.storeId}:${scope.storeSlug}:${scope.contractId}`
}
export function parsePendingMarker(raw: string | null, scope: BillingScope): LicensePendingMarker | null {
  if (raw === null) return null
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    throw new Error("本机待核对记录无法解析，已暂停写入；请先核对合同记录。")
  }
  if (!record(value) || value.version !== 1 || !record(value.scope) ||
      !(value.kind === "due" || value.kind === "receipt" || value.kind === "void")) {
    throw new Error("本机待核对记录格式异常，已暂停写入；请先核对合同记录。")
  }
  const parsedScope = parseScope(value.scope)
  if (!sameScope(parsedScope, scope)) {
    throw new Error("本机待核对记录属于其他会话、门店或合同，已暂停写入。")
  }
  if (value.kind === "due") {
    const payload = value.payload
    const baselineAuditId = value.baselineAuditId
    if (!exactKeys(value, ["version", "scope", "kind", "payload", "baselineAuditId"]) ||
        !record(payload) || !exactKeys(payload, ["amount_due_fen", "reason"])) {
      throw new Error("本机应收调整待核对记录格式异常，已暂停写入。")
    }
    const { amount_due_fen, reason } = payload
    if (!isFen(amount_due_fen, true) || !isReason(reason) || !isFen(baselineAuditId, true)) {
      throw new Error("本机应收调整待核对记录格式异常，已暂停写入。")
    }
    return {
      version: 1,
      scope: parsedScope,
      kind: "due",
      payload: { amount_due_fen, reason },
      baselineAuditId,
    }
  }
  if (value.kind === "receipt") {
    const payload = value.payload
    if (!exactKeys(value, ["version", "scope", "kind", "payload"]) ||
        !record(payload) ||
        !exactKeys(payload, ["request_id", "amount_fen", "received_on", "note"])) {
      throw new Error("本机到账登记待核对记录格式异常，已暂停写入。")
    }
    const { request_id, amount_fen, received_on, note } = payload
    if (!isUuid(request_id) || !isFen(amount_fen, false) || !isDate(received_on) ||
        typeof note !== "string" || note.length > 200 || note !== note.trim()) {
      throw new Error("本机到账登记待核对记录格式异常，已暂停写入。")
    }
    return {
      version: 1,
      scope: parsedScope,
      kind: "receipt",
      payload: { request_id, amount_fen, received_on, note },
    }
  }
  const receiptId = value.receiptId
  const reason = value.reason
  if (!exactKeys(value, ["version", "scope", "kind", "receiptId", "reason"]) ||
      !isUuid(receiptId) || !isReason(reason)) {
    throw new Error("本机收据作废待核对记录格式异常，已暂停写入。")
  }
  return { version: 1, scope: parsedScope, kind: "void", receiptId, reason }
}

export function verifyPendingMarker(
  detail: LicenseContractDetail,
  marker: LicensePendingMarker,
): PendingVerification {
  if (detail.id !== marker.scope.contractId || detail.store_slug !== marker.scope.storeSlug) {
    return { status: "conflict", message: "最新合同清单不属于原门店或原合同，已停止核对，请重新进入。" }
  }
  if (marker.kind === "due") {
    const event = detail.audit_events.find(item =>
      item.action === "license.contract_amount_changed" &&
      item.id > marker.baselineAuditId && item.actor.id === marker.scope.actorId &&
      item.detail.after_fen === marker.payload.amount_due_fen &&
      item.detail.reason === marker.payload.reason)
    if (event) {
      return {
        status: "confirmed",
        message: `已核对同一合同最新清单：应收调整已登记（¥${fenToYuanText(marker.payload.amount_due_fen)}），并记录原变更审计。`,
      }
    }
    if (detail.amount_due_fen === marker.payload.amount_due_fen) {
      return {
        status: "conflict",
        message: "最新合同应收为目标金额，但未找到与原请求一致的新增审计记录；请人工核对，暂不重复提交。",
      }
    }
    return { status: "absent", message: "最新合同清单未包含原应收调整结果；请核对审计事实后再处理。" }
  }
  if (marker.kind === "receipt") {
    const receipt = detail.receipts.find(item => item.request_id === marker.payload.request_id)
    if (!receipt) {
      return {
        status: "absent",
        message: "最新合同清单未包含原收款请求，原请求未登记；请保留原请求编号核对后再处理。",
      }
    }
    if (receipt.amount_fen !== marker.payload.amount_fen ||
        receipt.received_on !== marker.payload.received_on ||
        receipt.note !== marker.payload.note) {
      return {
        status: "conflict",
        message: "原请求编号对应的收据金额、到账日期或备注与原请求不一致；请人工核对，暂不重复提交。",
      }
    }
    const audit = detail.audit_events.find(item =>
      item.action === "license.receipt_recorded" && item.target_id === receipt.id &&
      item.actor.id === marker.scope.actorId && item.detail.contract_id === detail.id &&
      item.detail.amount_fen === marker.payload.amount_fen &&
      item.detail.received_on === marker.payload.received_on &&
      item.detail.note === marker.payload.note)
    if (!audit) {
      return {
        status: "conflict",
        message: "已找到原请求编号的收据，但未找到一致的新增审计记录；请人工核对，暂不重复提交。",
      }
    }
    return {
      status: "confirmed",
      message: `已核对同一合同最新清单：原收款请求已登记为收据 ${receipt.id}（¥${fenToYuanText(receipt.amount_fen)}，到账日 ${receipt.received_on}）。`,
    }
  }
  const receipt = detail.receipts.find(item => item.id === marker.receiptId)
  if (!receipt) {
    return { status: "conflict", message: "最新合同清单未找到原收据；请人工核对，暂不重复提交。" }
  }
  if (receipt.voided_at === null) {
    return { status: "absent", message: "最新合同清单显示原收据尚未作废；请核对后再处理。" }
  }
  if (receipt.void_reason !== marker.reason) {
    return {
      status: "conflict",
      message: "原收据已作废，但作废原因与原请求不一致；请人工核对，暂不重复提交。",
    }
  }
  const audit = detail.audit_events.find(item =>
    item.action === "license.receipt_voided" && item.target_id === receipt.id &&
    item.actor.id === marker.scope.actorId && item.detail.contract_id === detail.id &&
    item.detail.reason === marker.reason)
  if (!audit) {
    return {
      status: "conflict",
      message: "原收据已作废，但未找到与原请求一致的作废审计；请人工核对，暂不重复提交。",
    }
  }
  return {
    status: "confirmed",
    message: `已核对同一合同最新清单：原收据 ${receipt.id} 作废已登记并记录审计。`,
  }
}
