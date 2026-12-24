import type { PlatformProfile } from "./platform-session.ts"
import { hasControlOrLineSeparator } from "./control-characters.ts"

export type CustomizationOperation = "quote" | "approve" | "receipts" | "deliver" | "accept" | "publish"
export type CustomizationAction = Exclude<CustomizationOperation, "quote">
export type CustomizationEventKind = "APPROVED" | "DELIVERED" | "ACCEPTED" | "PUBLISHED"

export const CUSTOMIZATION_OPERATION_LABELS: Record<CustomizationOperation, string> = {
  quote: "定制报价",
  approve: "合同审批",
  receipts: "核对收款",
  deliver: "登记交付版本",
  accept: "登记版本验收",
  publish: "登记发布",
}

export const CUSTOMIZATION_EVENT_LABELS: Record<CustomizationEventKind, string> = {
  APPROVED: "合同审批",
  DELIVERED: "交付版本",
  ACCEPTED: "版本验收",
  PUBLISHED: "发布登记",
}

export type CustomizationContext = {
  storeSlug: string
  actorId: string
  sessionId: string
}

export type CustomizationMarker = {
  version: 1
  storeSlug: string
  actorId: string
  sessionId: string
  operation: CustomizationOperation
  projectId: string | null
  client_request_id: string
}

export type CustomizationProjectTerms = {
  id: string
  store_slug: string
  surface: "BOSS_H5_HOME_LAYOUT"
  contract_number: string
  contract_version: number
  scope: string
  currency: "CNY"
  amount_due_fen: number
  delivery_due_on: string
  quoted_by_id: string
  created_at: string
}

export type CustomizationProject = CustomizationProjectTerms & {
  amount_received_fen: number
  amount_remaining_fen: number
}

export type CustomizationReceipt = {
  id: string
  client_request_id: string
  amount_fen: number
  received_at: string
  evidence_ref: string
  evidence_sha256: string
  verified_by_id: string
  verified_at: string
}

type CustomizationEventBase = {
  id: string
  project_id: string
  version: number
  basis_id: string | null
  actor_id: string
  occurred_at: string
  recorded_at: string
}

export type ApprovedEvent = CustomizationEventBase & {
  kind: "APPROVED"
  version: 0
  basis_id: null
  evidence_ref: string
  evidence_sha256: string
}

export type DeliveredEvent = CustomizationEventBase & {
  kind: "DELIVERED"
  version: number
  basis_id: string
  artifact_ref: string
  artifact_sha256: string
}

export type AcceptedEvent = CustomizationEventBase & {
  kind: "ACCEPTED"
  version: number
  basis_id: string
  evidence_ref: string
  evidence_sha256: string
}

export type PublishedEvent = CustomizationEventBase & {
  kind: "PUBLISHED"
  version: number
  basis_id: string
  delivery_id: string
  artifact_ref: string
  artifact_sha256: string
}

export type CustomizationEvent = ApprovedEvent | DeliveredEvent | AcceptedEvent | PublishedEvent

export type CustomizationDetail = {
  project: CustomizationProject
  receipts: CustomizationReceipt[]
  events: CustomizationEvent[]
  current_publication: PublishedEvent | null
}

export type QuotePayload = {
  client_request_id: string
  contract_number: string
  contract_version: number
  scope: string
  amount_due_fen: number
  delivery_due_on: string
}

export type ApprovePayload = {
  client_request_id: string
  signed_at: string
  evidence_ref: string
  evidence_sha256: string
}

export type ReceiptPayload = {
  client_request_id: string
  amount_fen: number
  received_at: string
  evidence_ref: string
  evidence_sha256: string
}

export type DeliverPayload = {
  client_request_id: string
  version: number
  artifact_ref: string
  artifact_sha256: string
  delivered_at: string
}

export type AcceptPayload = {
  client_request_id: string
  version: number
  delivery_id: string
  artifact_sha256: string
  accepted_at: string
  evidence_ref: string
  evidence_sha256: string
}

export type PublishPayload = {
  client_request_id: string
  version: number
  expected_published_version: number
  acceptance_id: string
}

type IntentBase = {
  context: CustomizationContext
  projectId: string | null
  client_request_id: string
}

export type CustomizationIntent =
  | (IntentBase & { operation: "quote"; projectId: null; payload: QuotePayload })
  | (IntentBase & { operation: "approve"; projectId: string; payload: ApprovePayload })
  | (IntentBase & { operation: "receipts"; projectId: string; payload: ReceiptPayload })
  | (IntentBase & { operation: "deliver"; projectId: string; payload: DeliverPayload })
  | (IntentBase & { operation: "accept"; projectId: string; payload: AcceptPayload })
  | (IntentBase & { operation: "publish"; projectId: string; payload: PublishPayload })

export type CustomizationResult =
  | { operation: "quote"; project: CustomizationProjectTerms }
  | { operation: "approve" | "deliver" | "accept" | "publish"; projectId: string; event: CustomizationEvent }
  | { operation: "receipts"; projectId: string; receipt: CustomizationReceipt; amountReceivedFen: number }

export type CustomizationReceiptReply =
  | { status: "NOT_FOUND" }
  | { status: "APPLIED"; result: CustomizationResult }

export type CustomizationState = {
  approval: ApprovedEvent | null
  latestDelivery: DeliveredEvent | null
  latestAcceptance: AcceptedEvent | null
  currentPublication: PublishedEvent | null
  nextDeliveryVersion: number
  remainingFen: number
  canApprove: boolean
  canRecordPayment: boolean
  canDeliver: boolean
  canAccept: boolean
  canPublish: boolean
}

export type QuoteForm = {
  contractNumber: string
  contractVersion: string
  scope: string
  amountYuan: string
  deliveryDueOn: string
}

export type ApproveForm = {
  signedAt: string
  evidenceRef: string
  evidenceSha256: string
}

export type ReceiptForm = {
  amountYuan: string
  receivedAt: string
  evidenceRef: string
  evidenceSha256: string
}

export type DeliverForm = {
  artifactRef: string
  artifactSha256: string
  deliveredAt: string
}

export type AcceptForm = {
  acceptedAt: string
  evidenceRef: string
  evidenceSha256: string
}

export class CustomizationStorageError extends Error {
  readonly localCode = "STORAGE_UNAVAILABLE"
  constructor(message = "浏览器无法保存原请求核对标记，本次未发送，请允许会话存储后重试") {
    super(message)
    this.name = "CustomizationStorageError"
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const REQUEST_KEY = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/
const SHA256 = /^[0-9a-f]{64}$/
const EVIDENCE_REF = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$/
const PROOF_REF = /^[A-Za-z0-9][A-Za-z0-9._-]{0,47}:[A-Za-z0-9][A-Za-z0-9._:/-]*$/
const BANK_ACCOUNT = /(?<![A-Za-z0-9])(?:\d[ -]?){12,19}(?![A-Za-z0-9])/
const MAX_VERSION = 2_147_483_647
const MAX_SAFE_FEN = Number.MAX_SAFE_INTEGER
const ISO_INSTANT = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$/
const LOCAL_INSTANT = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/
const TERMS_KEYS = [
  "id", "store_slug", "surface", "contract_number", "contract_version", "scope",
  "currency", "amount_due_fen", "delivery_due_on", "quoted_by_id", "created_at",
] as const
const DETAIL_PROJECT_KEYS = [...TERMS_KEYS, "amount_received_fen", "amount_remaining_fen"] as const
const RECEIPT_KEYS = [
  "id", "client_request_id", "amount_fen", "received_at", "evidence_ref", "evidence_sha256",
  "verified_by_id", "verified_at",
] as const
const EVENT_BASE_KEYS = [
  "id", "project_id", "kind", "version", "basis_id", "actor_id", "occurred_at", "recorded_at",
] as const
const MARKER_KEYS = [
  "version", "storeSlug", "actorId", "sessionId", "operation", "projectId", "client_request_id",
] as const

function invalid(message: string): never {
  throw new Error(message)
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every(name => Object.hasOwn(value, name))
}

function requireString(value: unknown, message: string): string {
  if (typeof value !== "string") invalid(message)
  return value
}

function requireUuid(value: unknown, message: string): string {
  if (typeof value !== "string" || !UUID.test(value)) invalid(message)
  return value
}

function requireSafeInteger(value: unknown, message: string, minimum = 0): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < minimum) invalid(message)
  return value
}

function requireInstant(value: unknown, message: string): string {
  if (typeof value !== "string") invalid(message)
  return parseObservedInstant(value, message, { verifyFuture: false, labelIsMessage: true })
}

function requireText(value: unknown, label: string, maximum: number): string {
  if (typeof value !== "string") invalid(`请填写有效的${label}`)
  const clean = value.trim()
  if (!clean || clean.length > maximum || !isPrintableText(clean) || clean.includes("<") || clean.includes(">")) {
    invalid(`请填写有效的${label}`)
  }
  return clean
}

function isPrintableText(value: string): boolean {
  for (const char of value) {
    if (char !== " " && /[\p{C}\p{Z}]/u.test(char)) return false
  }
  return true
}

function requireOperation(value: unknown): CustomizationOperation {
  if (value === "quote" || value === "approve" || value === "receipts" || value === "deliver" ||
      value === "accept" || value === "publish") return value
  invalid("定制操作无效")
}

function requireEventKind(value: unknown): CustomizationEventKind {
  if (value === "APPROVED" || value === "DELIVERED" || value === "ACCEPTED" || value === "PUBLISHED") return value
  invalid("项目事件类型待核")
}

function requireRequestId(value: unknown): string {
  if (typeof value !== "string" || !REQUEST_KEY.test(value)) invalid("请提供有效的请求编号")
  return value
}

function requireContext(context: CustomizationContext, requestId: string): void {
  if (typeof context.storeSlug !== "string" || !STORE_SLUG.test(context.storeSlug)) invalid("门店标识无效")
  if (typeof context.actorId !== "string" || !UUID.test(context.actorId)) invalid("平台操作账号无效")
  if (typeof context.sessionId !== "string" || !context.sessionId || context.sessionId.length > 128 || hasControlOrLineSeparator(context.sessionId)) {
    invalid("平台登录会话无效")
  }
  requireRequestId(requestId)
}

export function customizationAccess(profile: Pick<PlatformProfile, "grants" | "capabilities"> | null, storeSlug: string): boolean {
  return profile !== null && STORE_SLUG.test(storeSlug) &&
    profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*") &&
    profile.capabilities.includes("SAAS_MODULES_V1")
}

export function customizationContext(
  session: { profile: PlatformProfile; sessionId: string } | null,
  storeSlug: string,
): CustomizationContext | null {
  if (!session || !customizationAccess(session.profile, storeSlug)) return null
  const context = { storeSlug, actorId: session.profile.id, sessionId: session.sessionId }
  try {
    requireContext(context, "validate")
  } catch {
    return null
  }
  return context
}

export function customizationSessionMatches(
  session: { profile: PlatformProfile; sessionId: string } | null,
  context: CustomizationContext,
): boolean {
  return session !== null && session.profile.id === context.actorId &&
    session.sessionId === context.sessionId && customizationAccess(session.profile, context.storeSlug)
}

export function customizationRetryId(
  marker: CustomizationMarker | null,
  notFound: boolean,
  operation: CustomizationOperation,
  projectId: string | null,
  activeId: string,
): string | null {
  requireRequestId(activeId)
  if (marker === null) return activeId
  if (!notFound || marker.operation !== operation || marker.projectId !== projectId) return null
  return marker.client_request_id
}

export function customizationStorageKey(context: CustomizationContext): string {
  requireContext(context, "validate")
  return `pilot:fronted:admin:h5-customization:${encodeURIComponent(context.storeSlug)}:${encodeURIComponent(context.actorId)}:${encodeURIComponent(context.sessionId)}`
}

export function parseProjectId(raw: string): string {
  const value = raw.trim()
  if (!UUID.test(value)) invalid("请填写有效的项目编号")
  return value.toLowerCase()
}

export function parseYuanToFen(raw: string, label = "金额"): number {
  const value = raw.trim()
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(value)
  if (!match) invalid(`${label}须为大于零、最多两位小数的人民币金额`)
  const whole = match[1]
  const fraction = match[2] ?? ""
  if (whole === undefined) invalid(`${label}须为大于零、最多两位小数的人民币金额`)
  const fen = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0") || "0")
  if (fen <= 0n || fen > BigInt(MAX_SAFE_FEN)) invalid(`${label}须为大于零且可精确表示的人民币金额`)
  return Number(fen)
}

export function formatFen(fen: number): string {
  if (!Number.isSafeInteger(fen) || fen < 0) return "—"
  const value = BigInt(fen)
  const yuan = value / 100n
  const cents = (value % 100n).toString().padStart(2, "0")
  return `¥${yuan.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",")}.${cents}`
}

export function parseDeliveryDate(raw: string): string {
  const value = raw.trim()
  if (!isValidDate(value)) invalid("请填写有效的合同交付日期")
  return value
}

export function parseObservedInstant(
  raw: string,
  label: string,
  options: { now?: number; notBefore?: string; verifyFuture?: boolean; labelIsMessage?: boolean } = {},
): string {
  const message = options.labelIsMessage ? label : `请填写有效的${label}`
  const value = raw.trim()
  if (value.length > 64) invalid(message)
  const match = ISO_INSTANT.exec(value)
  if (!match) invalid(message)
  const datePart = match[1]
  const hour = Number(match[2])
  const minute = Number(match[3])
  const second = Number(match[4])
  const zone = match[5]
  if (datePart === undefined || zone === undefined || !isValidDate(datePart) ||
      !Number.isInteger(hour) || hour > 23 || minute > 59 || second > 59) invalid(message)
  const offset = zone === "Z" ? [0, 0] : zone.slice(1).split(":").map(Number)
  if (zone !== "Z" && (offset.length !== 2 || Number.isNaN(offset[0]) || Number.isNaN(offset[1]) ||
      (offset[0] ?? 24) > 23 || (offset[1] ?? 60) > 59)) invalid(message)
  const parsed = Date.parse(value)
  if (!Number.isFinite(parsed)) invalid(message)
  if (options.verifyFuture !== false && parsed > (options.now ?? Date.now())) {
    invalid(options.labelIsMessage ? `${label}` : "发生时间不能晚于当前时间")
  }
  if (options.notBefore !== undefined) {
    const floor = Date.parse(options.notBefore)
    if (!Number.isFinite(floor) || parsed < floor) invalid("发生时间不能早于前序记录时间")
  }
  return new Date(parsed).toISOString()
}

export function localDateTimeToInstant(raw: string, label: string, now = Date.now()): string {
  const value = raw.trim()
  const match = LOCAL_INSTANT.exec(value)
  if (!match) invalid(`请填写有效的${label}`)
  const datePart = match[1]
  const hour = Number(match[2])
  const minute = Number(match[3])
  const second = match[4] === undefined ? 0 : Number(match[4])
  if (datePart === undefined || !isValidDate(datePart) || hour > 23 || minute > 59 || second > 59) {
    invalid(`请填写有效的${label}`)
  }
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) invalid(`请填写有效的${label}`)
  return parseObservedInstant(date.toISOString(), label, { now })
}

export function normalizeEvidenceRef(raw: string, label = "凭证引用"): string {
  const value = raw.trim()
  if (value.length > 200 || !EVIDENCE_REF.test(value) || !PROOF_REF.test(value) || BANK_ACCOUNT.test(value)) {
    invalid(`请填写有效的${label}（出票方:编号，不含完整银行账号）`)
  }
  return value
}

export function normalizeSha256(raw: string, label = "凭证摘要"): string {
  const value = raw.trim().toLowerCase()
  if (!SHA256.test(value)) invalid(`请填写有效的${label}（64 位十六进制 SHA-256）`)
  return value
}

function isValidDate(value: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  if (!match) return false
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (!Number.isInteger(year) || year < 1000 || month < 1 || month > 12 || day < 1) return false
  const days = [31, isLeapYear(year) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
  const maximum = days[month - 1]
  return maximum !== undefined && day <= maximum
}

function isLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0
}

function parseContractVersion(raw: string): number {
  const value = raw.trim()
  if (!/^[1-9]\d*$/.test(value)) invalid("合同版本须为正整数")
  const parsed = Number(value)
  if (!Number.isSafeInteger(parsed) || parsed > MAX_VERSION) invalid("合同版本须为正整数")
  return parsed
}

function parseTermsFields(value: Record<string, unknown>, expectedStore?: string): CustomizationProjectTerms {
  const id = requireUuid(value.id, "项目编号待核")
  const storeSlug = requireString(value.store_slug, "项目门店待核")
  if (!STORE_SLUG.test(storeSlug) || (expectedStore !== undefined && storeSlug !== expectedStore)) {
    invalid("项目门店与当前门店不一致")
  }
  if (value.surface !== "BOSS_H5_HOME_LAYOUT") invalid("定制项目范围类型待核")
  const contractNumber = requireText(value.contract_number, "项目合同编号", 80)
  const contractVersion = requireSafeInteger(value.contract_version, "合同版本待核", 1)
  if (contractVersion > MAX_VERSION) invalid("合同版本待核")
  const scope = requireText(value.scope, "项目合同范围", 1000)
  if (value.currency !== "CNY") invalid("定制项目币种待核")
  const amountDueFen = requireSafeInteger(value.amount_due_fen, "合同金额待核", 1)
  const deliveryDueOn = requireString(value.delivery_due_on, "交付日期待核")
  if (!isValidDate(deliveryDueOn)) invalid("交付日期待核")
  const quotedById = requireUuid(value.quoted_by_id, "报价人待核")
  const createdAt = requireInstant(value.created_at, "报价时间待核")
  return {
    id, store_slug: storeSlug, surface: "BOSS_H5_HOME_LAYOUT", contract_number: contractNumber,
    contract_version: contractVersion, scope, currency: "CNY", amount_due_fen: amountDueFen,
    delivery_due_on: deliveryDueOn, quoted_by_id: quotedById, created_at: createdAt,
  }
}

function parseProjectTerms(value: unknown, expectedStore: string): CustomizationProjectTerms {
  if (!record(value) || !exactKeys(value, TERMS_KEYS)) invalid("定制项目条款结构待核")
  return parseTermsFields(value, expectedStore)
}

function parseProject(value: unknown, expectedStore: string): CustomizationProject {
  if (!record(value) || !exactKeys(value, DETAIL_PROJECT_KEYS)) invalid("定制项目结构待核")
  const terms = parseTermsFields(value, expectedStore)
  const received = requireSafeInteger(value.amount_received_fen, "累计核验收款待核")
  const remaining = requireSafeInteger(value.amount_remaining_fen, "待核余额待核")
  if (received > terms.amount_due_fen || received + remaining !== terms.amount_due_fen) {
    invalid("定制项目金额合计不守恒")
  }
  return { ...terms, amount_received_fen: received, amount_remaining_fen: remaining }
}

function parseReceipt(value: unknown): CustomizationReceipt {
  if (!record(value) || !exactKeys(value, RECEIPT_KEYS)) invalid("收款凭证结构待核")
  const id = requireUuid(value.id, "收款凭证编号待核")
  const requestId = requireRequestId(value.client_request_id)
  const amountFen = requireSafeInteger(value.amount_fen, "收款金额待核", 1)
  const receivedAt = requireInstant(value.received_at, "实收时间待核")
  const evidenceRef = normalizeEvidenceRef(requireString(value.evidence_ref, "收款凭证引用待核"), "收款凭证引用")
  const evidenceSha = normalizeSha256(requireString(value.evidence_sha256, "收款凭证摘要待核"), "收款凭证摘要")
  const verifiedById = requireUuid(value.verified_by_id, "核款人待核")
  const verifiedAt = requireInstant(value.verified_at, "核款时间待核")
  return {
    id, client_request_id: requestId, amount_fen: amountFen, received_at: receivedAt,
    evidence_ref: evidenceRef, evidence_sha256: evidenceSha, verified_by_id: verifiedById, verified_at: verifiedAt,
  }
}

function parseEvent(value: unknown, expectedProjectId?: string): CustomizationEvent {
  if (!record(value)) invalid("定制项目事件结构待核")
  const kind = requireEventKind(value.kind)
  const keys = kind === "PUBLISHED"
    ? [...EVENT_BASE_KEYS, "delivery_id", "artifact_ref", "artifact_sha256"]
    : kind === "DELIVERED"
      ? [...EVENT_BASE_KEYS, "artifact_ref", "artifact_sha256"]
      : [...EVENT_BASE_KEYS, "evidence_ref", "evidence_sha256"]
  if (!exactKeys(value, keys)) invalid("定制项目事件结构待核")
  const id = requireUuid(value.id, "事件编号待核")
  const projectId = requireUuid(value.project_id, "事件项目待核")
  if (expectedProjectId !== undefined && projectId !== expectedProjectId) invalid("事件项目与当前项目不一致")
  const version = requireSafeInteger(value.version, "事件版本待核")
  const basisId = value.basis_id === null ? null : requireUuid(value.basis_id, "事件依据待核")
  const actorId = requireUuid(value.actor_id, "事件操作人待核")
  const occurredAt = requireInstant(value.occurred_at, "事件发生时间待核")
  const recordedAt = requireInstant(value.recorded_at, "事件登记时间待核")
  const base = { id, project_id: projectId, version, basis_id: basisId, actor_id: actorId, occurred_at: occurredAt, recorded_at: recordedAt }
  if (kind === "APPROVED") {
    if (version !== 0 || basisId !== null) invalid("合同审批事件版本或依据异常")
    return {
      ...base, kind, version: 0, basis_id: null,
      evidence_ref: normalizeEvidenceRef(requireString(value.evidence_ref, "审批凭证引用待核"), "审批凭证引用"),
      evidence_sha256: normalizeSha256(requireString(value.evidence_sha256, "审批凭证摘要待核"), "审批凭证摘要"),
    }
  }
  if (version < 1 || basisId === null) invalid("项目事件版本或依据异常")
  if (kind === "DELIVERED") {
    return {
      ...base, kind, version, basis_id: basisId,
      artifact_ref: normalizeEvidenceRef(requireString(value.artifact_ref, "交付原件引用待核"), "交付原件引用"),
      artifact_sha256: normalizeSha256(requireString(value.artifact_sha256, "交付原件摘要待核"), "交付原件摘要"),
    }
  }
  if (kind === "ACCEPTED") {
    return {
      ...base, kind, version, basis_id: basisId,
      evidence_ref: normalizeEvidenceRef(requireString(value.evidence_ref, "验收凭证引用待核"), "验收凭证引用"),
      evidence_sha256: normalizeSha256(requireString(value.evidence_sha256, "验收凭证摘要待核"), "验收凭证摘要"),
    }
  }
  return {
    ...base, kind, version, basis_id: basisId,
    delivery_id: requireUuid(value.delivery_id, "发布交付记录待核"),
    artifact_ref: normalizeEvidenceRef(requireString(value.artifact_ref, "发布原件引用待核"), "发布原件引用"),
    artifact_sha256: normalizeSha256(requireString(value.artifact_sha256, "发布原件摘要待核"), "发布原件摘要"),
  }
}

function samePublished(left: PublishedEvent, right: PublishedEvent): boolean {
  return left.id === right.id && left.project_id === right.project_id && left.version === right.version &&
    left.basis_id === right.basis_id && left.delivery_id === right.delivery_id &&
    left.artifact_ref === right.artifact_ref && left.artifact_sha256 === right.artifact_sha256 &&
    left.occurred_at === right.occurred_at && left.recorded_at === right.recorded_at
}

export function parseCustomizationDetail(
  value: unknown,
  expected: { storeSlug: string; projectId?: string },
): CustomizationDetail {
  if (!record(value) || !exactKeys(value, ["project", "receipts", "events", "current_publication"]) ||
      !Array.isArray(value.receipts) || !Array.isArray(value.events)) invalid("定制项目详情结构待核")
  const project = parseProject(value.project, expected.storeSlug)
  if (expected.projectId !== undefined && project.id.toLowerCase() !== expected.projectId.toLowerCase()) {
    invalid("项目详情与请求的项目编号不一致")
  }
  const receiptValues: unknown[] = value.receipts
  const eventValues: unknown[] = value.events
  const receipts = receiptValues.map(parseReceipt)
  const receiptIds = new Set<string>()
  const receiptRequests = new Set<string>()
  let received = 0
  for (const receipt of receipts) {
    if (receiptIds.has(receipt.id) || receiptRequests.has(receipt.client_request_id)) invalid("收款凭证重复")
    receiptIds.add(receipt.id)
    receiptRequests.add(receipt.client_request_id)
    received += receipt.amount_fen
    if (!Number.isSafeInteger(received) || received > project.amount_due_fen) invalid("收款凭证合计待核")
  }
  if (received !== project.amount_received_fen) invalid("项目累计实收与凭证合计不一致")
  const events = eventValues.map(event => parseEvent(event, project.id))
  const eventIds = new Set<string>()
  const approvals: ApprovedEvent[] = []
  const deliveries = new Map<number, DeliveredEvent>()
  const acceptances = new Map<number, AcceptedEvent>()
  const publications = new Map<number, PublishedEvent>()
  for (const event of events) {
    if (eventIds.has(event.id)) invalid("项目事件重复")
    eventIds.add(event.id)
    if (event.kind === "APPROVED") approvals.push(event)
    else if (event.kind === "DELIVERED") {
      if (deliveries.has(event.version)) invalid("交付版本重复")
      deliveries.set(event.version, event)
    } else if (event.kind === "ACCEPTED") {
      if (acceptances.has(event.version)) invalid("验收版本重复")
      acceptances.set(event.version, event)
    } else {
      if (publications.has(event.version)) invalid("发布版本重复")
      publications.set(event.version, event)
    }
  }
  if (approvals.length > 1) invalid("合同审批记录重复")
  const approval = approvals[0] ?? null
  if (approval === null && (deliveries.size || acceptances.size || publications.size)) invalid("缺少合同审批记录")
  const versions = [...deliveries.keys()].sort((left, right) => left - right)
  versions.forEach((version, index) => {
    if (version !== index + 1) invalid("交付版本不连续")
    const delivery = deliveries.get(version)
    if (!delivery || !approval || delivery.basis_id !== approval.id) invalid("交付事件依据待核")
  })
  for (const acceptance of acceptances.values()) {
    const delivery = deliveries.get(acceptance.version)
    if (!delivery || acceptance.basis_id !== delivery.id ||
        Date.parse(acceptance.occurred_at) < Date.parse(delivery.occurred_at)) invalid("验收事件依据待核")
  }
  for (const publication of publications.values()) {
    const delivery = deliveries.get(publication.version)
    const acceptance = acceptances.get(publication.version)
    if (!delivery || !acceptance || publication.basis_id !== acceptance.id ||
        publication.delivery_id !== delivery.id || publication.artifact_ref !== delivery.artifact_ref ||
        publication.artifact_sha256 !== delivery.artifact_sha256 ||
        Date.parse(publication.occurred_at) < Date.parse(acceptance.occurred_at)) invalid("发布事件依据待核")
  }
  let currentPublication: PublishedEvent | null = null
  if (value.current_publication !== null) {
    const current = parseEvent(value.current_publication, project.id)
    if (current.kind !== "PUBLISHED") invalid("当前发布记录待核")
    const latest = [...publications.values()].sort((left, right) => right.version - left.version)[0]
    if (!latest || !samePublished(current, latest)) invalid("当前发布记录与历史事件不一致")
    currentPublication = current
  } else if (publications.size) {
    invalid("当前发布记录缺失")
  }
  return { project, receipts, events, current_publication: currentPublication }
}

export function customizationState(detail: CustomizationDetail): CustomizationState {
  let approval: ApprovedEvent | null = null
  const deliveries = new Map<number, DeliveredEvent>()
  const acceptances = new Map<number, AcceptedEvent>()
  for (const event of detail.events) {
    if (event.kind === "APPROVED") approval = event
    else if (event.kind === "DELIVERED") deliveries.set(event.version, event)
    else if (event.kind === "ACCEPTED") acceptances.set(event.version, event)
  }
  const latestDelivery = [...deliveries.values()].sort((left, right) => right.version - left.version)[0] ?? null
  const latestAcceptance = latestDelivery
    ? acceptances.get(latestDelivery.version) ?? null
    : null
  const currentPublication = detail.current_publication
  const publishedVersion = currentPublication?.version ?? 0
  const latestAcceptanceMatches = latestDelivery !== null && latestAcceptance !== null &&
    latestAcceptance.basis_id === latestDelivery.id
  return {
    approval,
    latestDelivery,
    latestAcceptance,
    currentPublication,
    nextDeliveryVersion: latestDelivery ? latestDelivery.version + 1 : 1,
    remainingFen: detail.project.amount_remaining_fen,
    canApprove: approval === null,
    canRecordPayment: approval !== null && detail.project.amount_remaining_fen > 0,
    canDeliver: approval !== null,
    canAccept: approval !== null && latestDelivery !== null && latestAcceptance === null,
    canPublish: approval !== null && latestDelivery !== null && latestAcceptanceMatches &&
      latestDelivery.version > publishedVersion,
  }
}

export function createQuoteIntent(context: CustomizationContext, form: QuoteForm, id: string): CustomizationIntent {
  requireContext(context, id)
  const payload: QuotePayload = {
    client_request_id: id,
    contract_number: requireText(form.contractNumber, "项目合同编号", 80),
    contract_version: parseContractVersion(form.contractVersion),
    scope: requireText(form.scope, "项目合同范围", 1000),
    amount_due_fen: parseYuanToFen(form.amountYuan, "合同金额"),
    delivery_due_on: parseDeliveryDate(form.deliveryDueOn),
  }
  return { context, projectId: null, operation: "quote", client_request_id: id, payload }
}

function requireDetail(context: CustomizationContext, detail: CustomizationDetail): void {
  if (detail.project.store_slug !== context.storeSlug) invalid("项目不属于当前门店，已停止提交")
}

export function createApproveIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  form: ApproveForm,
  id: string,
  now = Date.now(),
): CustomizationIntent {
  requireContext(context, id)
  requireDetail(context, detail)
  if (!customizationState(detail).canApprove) invalid("本项目合同已审批，请勿重复登记")
  const payload: ApprovePayload = {
    client_request_id: id,
    signed_at: parseObservedInstant(form.signedAt, "审批时间", { now }),
    evidence_ref: normalizeEvidenceRef(form.evidenceRef, "审批凭证引用"),
    evidence_sha256: normalizeSha256(form.evidenceSha256, "审批凭证摘要"),
  }
  return { context, projectId: detail.project.id, operation: "approve", client_request_id: id, payload }
}

export function createReceiptIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  form: ReceiptForm,
  id: string,
  now = Date.now(),
): CustomizationIntent {
  requireContext(context, id)
  requireDetail(context, detail)
  const state = customizationState(detail)
  if (state.approval === null) invalid("请先登记合同审批，再核对收款")
  if (detail.project.amount_remaining_fen <= 0) invalid("合同款已核清，无需重复登记收款")
  const amountFen = parseYuanToFen(form.amountYuan, "本次核验实收")
  if (amountFen > detail.project.amount_remaining_fen) invalid("本次核验实收不能超过待核余额")
  const payload: ReceiptPayload = {
    client_request_id: id,
    amount_fen: amountFen,
    received_at: parseObservedInstant(form.receivedAt, "实收时间", { now }),
    evidence_ref: normalizeEvidenceRef(form.evidenceRef, "收款凭证引用"),
    evidence_sha256: normalizeSha256(form.evidenceSha256, "收款凭证摘要"),
  }
  return { context, projectId: detail.project.id, operation: "receipts", client_request_id: id, payload }
}

export function createDeliverIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  form: DeliverForm,
  id: string,
  now = Date.now(),
): CustomizationIntent {
  requireContext(context, id)
  requireDetail(context, detail)
  const state = customizationState(detail)
  const approval = state.approval
  if (approval === null) invalid("请先登记合同审批，再登记交付版本")
  const payload: DeliverPayload = {
    client_request_id: id,
    version: state.nextDeliveryVersion,
    artifact_ref: normalizeEvidenceRef(form.artifactRef, "交付原件引用"),
    artifact_sha256: normalizeSha256(form.artifactSha256, "交付原件摘要"),
    delivered_at: parseObservedInstant(form.deliveredAt, "交付时间", { now, notBefore: approval.occurred_at }),
  }
  return { context, projectId: detail.project.id, operation: "deliver", client_request_id: id, payload }
}

export function createAcceptIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  form: AcceptForm,
  id: string,
  now = Date.now(),
): CustomizationIntent {
  requireContext(context, id)
  requireDetail(context, detail)
  const state = customizationState(detail)
  const approval = state.approval
  const delivery = state.latestDelivery
  if (approval === null) invalid("请先登记合同审批，再登记验收")
  if (delivery === null) invalid("请先登记交付版本，再登记验收")
  if (state.latestAcceptance !== null) invalid("当前交付版本已验收，请勿重复登记")
  if (delivery.basis_id !== approval.id) invalid("交付版本与当前合同审批记录不一致")
  const payload: AcceptPayload = {
    client_request_id: id,
    version: delivery.version,
    delivery_id: delivery.id,
    artifact_sha256: delivery.artifact_sha256,
    accepted_at: parseObservedInstant(form.acceptedAt, "验收时间", { now, notBefore: delivery.occurred_at }),
    evidence_ref: normalizeEvidenceRef(form.evidenceRef, "验收凭证引用"),
    evidence_sha256: normalizeSha256(form.evidenceSha256, "验收凭证摘要"),
  }
  return { context, projectId: detail.project.id, operation: "accept", client_request_id: id, payload }
}

export function createPublishIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  id: string,
): CustomizationIntent {
  requireContext(context, id)
  requireDetail(context, detail)
  const state = customizationState(detail)
  const approval = state.approval
  const delivery = state.latestDelivery
  const acceptance = state.latestAcceptance
  if (approval === null) invalid("请先登记合同审批，再登记发布")
  if (delivery === null) invalid("请先登记交付版本，再登记发布")
  if (acceptance === null) invalid("请先核对当前交付版本的验收凭证，再登记发布")
  if (acceptance.basis_id !== delivery.id) invalid("请先核对当前交付版本的验收凭证，再登记发布")
  const expected = state.currentPublication?.version ?? 0
  if (delivery.version <= expected) invalid("当前交付版本已发布或发布版本已变化，请刷新项目后核对")
  const payload: PublishPayload = {
    client_request_id: id,
    version: delivery.version,
    expected_published_version: expected,
    acceptance_id: acceptance.id,
  }
  return { context, projectId: detail.project.id, operation: "publish", client_request_id: id, payload }
}

export function markerFor(intent: CustomizationIntent): CustomizationMarker {
  return {
    version: 1,
    storeSlug: intent.context.storeSlug,
    actorId: intent.context.actorId,
    sessionId: intent.context.sessionId,
    operation: intent.operation,
    projectId: intent.projectId,
    client_request_id: intent.client_request_id,
  }
}

export function parseCustomizationMarker(raw: string, context: CustomizationContext): CustomizationMarker {
  requireContext(context, "validate")
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    invalid("原请求核对标记无法解析，已阻止新的写入；请保留浏览器会话数据并联系平台管理员")
  }
  if (!record(value) || !exactKeys(value, MARKER_KEYS) || value.version !== 1 ||
      value.storeSlug !== context.storeSlug || value.actorId !== context.actorId || value.sessionId !== context.sessionId) {
    invalid("原请求核对标记与当前门店、账号或会话不一致，已阻止新的写入")
  }
  const operation = requireOperation(value.operation)
  const projectId = value.projectId === null ? null : requireUuid(value.projectId, "原请求项目编号待核")
  if (operation === "quote" ? projectId !== null : projectId === null) invalid("原请求标记的操作与项目不一致")
  const requestId = requireRequestId(value.client_request_id)
  return {
    version: 1,
    storeSlug: context.storeSlug,
    actorId: context.actorId,
    sessionId: context.sessionId,
    operation,
    projectId,
    client_request_id: requestId,
  }
}

export function readCustomizationMarker(
  storage: Pick<Storage, "getItem"> | undefined,
  context: CustomizationContext,
): CustomizationMarker | null {
  if (!storage) return null
  let raw: string | null
  try {
    raw = storage.getItem(customizationStorageKey(context))
  } catch {
    throw new CustomizationStorageError("浏览器会话存储不可用，无法读取原请求核对标记")
  }
  return raw === null ? null : parseCustomizationMarker(raw, context)
}

export function saveCustomizationMarker(
  storage: Pick<Storage, "setItem"> | undefined,
  context: CustomizationContext,
  marker: CustomizationMarker,
): void {
  if (!storage) throw new CustomizationStorageError()
  try {
    storage.setItem(customizationStorageKey(context), JSON.stringify(marker))
  } catch {
    throw new CustomizationStorageError()
  }
}

export function clearCustomizationMarker(
  storage: Pick<Storage, "getItem" | "removeItem"> | undefined,
  context: CustomizationContext,
  expected: CustomizationMarker,
): boolean {
  if (!storage) return false
  try {
    const key = customizationStorageKey(context)
    const raw = storage.getItem(key)
    if (raw === null) return true
    if (raw !== JSON.stringify(expected)) return false
    storage.removeItem(key)
    return true
  } catch {
    return false
  }
}

type ExpectedResult = {
  storeSlug: string
  requestId: string
  operation: CustomizationOperation
  projectId: string | null
}

function parseEnvelope(
  value: unknown,
  expected: { storeSlug: string; requestId: string },
): { status: "NOT_FOUND" } | { status: "APPLIED"; result: unknown } {
  if (!record(value) || typeof value.status !== "string" ||
      value.store_slug !== expected.storeSlug || value.client_request_id !== expected.requestId) {
    invalid("回执与当前门店或原请求编号不一致，不能认定成功")
  }
  if (value.status === "NOT_FOUND") {
    if (!exactKeys(value, ["store_slug", "client_request_id", "status"])) invalid("未找到回执的结构异常")
    return { status: "NOT_FOUND" }
  }
  if (value.status !== "APPLIED" || !exactKeys(value, ["store_slug", "client_request_id", "status", "result"])) {
    invalid("回执结构异常，请按原请求号查回")
  }
  return { status: "APPLIED", result: value.result }
}

function parseAppliedResult(value: unknown, expected: ExpectedResult): CustomizationResult {
  const operation = expected.operation
  const targetProjectId = expected.projectId
  if (operation === "quote") {
    if (targetProjectId !== null || !record(value) || !exactKeys(value, ["project"])) invalid("报价回执结构待核")
    return { operation: "quote", project: parseProjectTerms(value.project, expected.storeSlug) }
  }
  if (targetProjectId === null) invalid("原请求缺少项目编号")
  if (operation === "receipts") {
    if (!record(value) || !exactKeys(value, ["project_id", "receipt", "amount_received_fen"])) invalid("收款回执结构待核")
    const projectId = requireUuid(value.project_id, "收款回执项目待核")
    if (projectId !== targetProjectId) invalid("收款回执与原请求项目不一致")
    const receipt = parseReceipt(value.receipt)
    const amountReceivedFen = requireSafeInteger(value.amount_received_fen, "累计实收待核")
    if (amountReceivedFen < receipt.amount_fen) invalid("累计实收与本次凭证金额不一致")
    return { operation: "receipts", projectId, receipt, amountReceivedFen }
  }
  if (!record(value) || !exactKeys(value, ["project_id", "event"])) invalid("定制事件回执结构待核")
  const projectId = requireUuid(value.project_id, "事件回执项目待核")
  if (projectId !== targetProjectId) invalid("事件回执与原请求项目不一致")
  const event = parseEvent(value.event, projectId)
  const expectedKind: Record<Exclude<CustomizationOperation, "quote" | "receipts">, CustomizationEventKind> = {
    approve: "APPROVED", deliver: "DELIVERED", accept: "ACCEPTED", publish: "PUBLISHED",
  }
  if (event.kind !== expectedKind[operation]) invalid("事件回执类型与原请求不一致")
  return { operation, projectId, event }
}

export function parseWriteResponse(value: unknown, intent: CustomizationIntent): CustomizationResult {
  const envelope = parseEnvelope(value, { storeSlug: intent.context.storeSlug, requestId: intent.client_request_id })
  if (envelope.status !== "APPLIED") invalid("提交回执未确认成功，请按原请求号查回")
  return parseAppliedResult(envelope.result, {
    storeSlug: intent.context.storeSlug,
    requestId: intent.client_request_id,
    operation: intent.operation,
    projectId: intent.projectId,
  })
}

export function parseReceiptResponse(value: unknown, marker: CustomizationMarker): CustomizationReceiptReply {
  const envelope = parseEnvelope(value, { storeSlug: marker.storeSlug, requestId: marker.client_request_id })
  if (envelope.status === "NOT_FOUND") return { status: "NOT_FOUND" }
  return {
    status: "APPLIED",
    result: parseAppliedResult(envelope.result, {
      storeSlug: marker.storeSlug,
      requestId: marker.client_request_id,
      operation: marker.operation,
      projectId: marker.projectId,
    }),
  }
}

export type CustomizationFailure = {
  kind: "denied" | "conflict" | "rejected" | "unknown"
  clear: boolean
}

export function customizationFailure(cause: unknown): CustomizationFailure {
  let status = 0
  if (record(cause) && typeof cause.status === "number" && Number.isInteger(cause.status)) status = cause.status
  const code = causeCode(cause)
  if (status === 409) return { kind: "conflict", clear: true }
  if (status === 401 || code === "PLATFORM_FORBIDDEN" || code === "PLATFORM_AUTHORITY_CHANGED") {
    return { kind: "denied", clear: false }
  }
  if (status === 403) {
    return code === "H5_CUSTOMIZATION_NOT_ALLOWED"
      ? { kind: "rejected", clear: true }
      : { kind: "denied", clear: false }
  }
  if (status === 400 || status === 404 || (status >= 400 && status < 500 && status !== 408)) {
    return { kind: "rejected", clear: true }
  }
  return { kind: "unknown", clear: false }
}

function causeCode(cause: unknown): string {
  return record(cause) && typeof cause.code === "string" ? cause.code : ""
}

function causeMessage(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : record(cause) && typeof cause.message === "string" ? cause.message : ""
}

export function customizationWriteMessage(cause: unknown): string {
  const code = causeCode(cause)
  const messages: Record<string, string> = {
    REQUEST_ID_CONFLICT: "请求编号已用于其他内容，本次未覆盖原记录；请核对后重新操作。",
    PLATFORM_FORBIDDEN: "当前平台账号没有本店私人定制的操作权限，未写入。",
    PLATFORM_AUTHORITY_CHANGED: "平台权限或登录状态已变化，未写入。",
    H5_CUSTOMIZATION_SEPARATE_CONTRACT_REQUIRED: "合同编号已被年度或标准 H5 合同使用，请提供独立的定制项目合同编号。",
    H5_CUSTOMIZATION_ALREADY_QUOTED: "本店该合同编号和版本已登记，请核对原项目。",
    H5_CUSTOMIZATION_ALREADY_APPROVED: "本项目合同已审批，请刷新项目核对。",
    H5_CUSTOMIZATION_APPROVAL_REQUIRED: "请先登记本项目合同审批。",
    H5_CUSTOMIZATION_DELIVERY_REQUIRED: "请先登记本项目交付版本。",
    H5_CUSTOMIZATION_ALREADY_ACCEPTED: "当前交付版本已验收，请刷新项目核对。",
    H5_CUSTOMIZATION_VERSION_CONFLICT: "交付或发布版本已变化，请刷新项目后重新核对。",
    H5_CUSTOMIZATION_ACCEPTANCE_REQUIRED: "请先核对当前交付版本的验收凭证，再登记发布。",
    H5_CUSTOMIZATION_DELIVERY_MISMATCH: "验收证据与本项目当前交付原件不一致，未写入。",
    H5_CUSTOMIZATION_EVIDENCE_CONFLICT: "该凭证或摘要已被其他记录使用，请核对原件。",
    H5_CUSTOMIZATION_PROOF_UNAVAILABLE: "无法核对原审批或验收凭证，未写入。",
    H5_PAYMENT_EVIDENCE_CONFLICT: "该原收款凭证已登记，请核对原记录。",
    H5_CUSTOMIZATION_NOT_ALLOWED: "本店 H5 定制发布授权未生效，未登记发布。",
    H5_CONTRACT_AMOUNT_EXCEEDED: "累计核验实收不能超过项目合同价，未写入。",
    H5_CUSTOMIZATION_NOT_FOUND: "本店定制项目不存在，请核对项目编号。",
    H5_CONTRACT_UNAVAILABLE: "H5 合同服务暂不可用，请按原请求号查回。",
  }
  const base = messages[code] || causeMessage(cause)
  const failure = customizationFailure(cause)
  if (failure.kind === "unknown") {
    return `${base || "操作结果尚未确认"}；请按原请求号查回，不要换号重试或视为成功。`
  }
  if (failure.kind === "denied") {
    return `${base || "当前平台权限已拒绝"}；原请求标记仍保留，恢复授权或登录后先查回原请求。`
  }
  return base || "操作未完成，请核对后重试。"
}

export async function submitCustomizationWrite(
  intent: CustomizationIntent,
  io: {
    save: (marker: CustomizationMarker) => void
    send: (intent: CustomizationIntent) => Promise<CustomizationResult>
    clear: (marker: CustomizationMarker) => boolean
  },
): Promise<{ result: CustomizationResult; cleared: boolean }> {
  const marker = markerFor(intent)
  io.save(marker)
  try {
    const result = await io.send(intent)
    let cleared = true
    try {
      cleared = io.clear(marker)
    } catch {
      cleared = false
    }
    return { result, cleared }
  } catch (cause) {
    if (customizationFailure(cause).clear) {
      try {
        io.clear(marker)
      } catch {
        // Keep the original marker if storage cannot be updated.
      }
    }
    throw cause
  }
}

export async function recoverCustomizationWrite(
  marker: CustomizationMarker,
  io: {
    read: (marker: CustomizationMarker) => Promise<unknown>
    clear: (marker: CustomizationMarker) => boolean
  },
): Promise<{ status: "NOT_FOUND" } | { status: "FOUND"; result: CustomizationResult; cleared: boolean }> {
  const reply = parseReceiptResponse(await io.read(marker), marker)
  if (reply.status === "NOT_FOUND") return { status: "NOT_FOUND" }
  let cleared: boolean
  try {
    cleared = io.clear(marker)
  } catch {
    cleared = false
  }
  return { status: "FOUND", result: reply.result, cleared }
}
