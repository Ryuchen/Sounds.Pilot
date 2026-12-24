/** Annual H5 contract validation, receipts, and request markers. */

import { hasExtendedControlCharacter } from "./control-characters.ts"

export const H5_CONTRACT_STATUS_LABELS = {
  NOT_PURCHASED: "未购买",
  SCHEDULED: "待生效",
  ACTIVE: "已开通",
  EXPIRED: "已到期",
} as const
export type H5ContractStatus = keyof typeof H5_CONTRACT_STATUS_LABELS

export const H5_CONTRACT_OPERATION_LABELS = {
  quote: "录入报价",
  payment: "核对收款",
} as const
export type H5ContractOperation = keyof typeof H5_CONTRACT_OPERATION_LABELS
export const H5_CONTRACT_QUOTE_OBJECT = "quote"

export type H5Contract = {
  id: string
  contract_number: string
  contract_version: number
  currency: "CNY"
  amount_due_fen: number
  amount_received_fen: number
  amount_remaining_fen: number
  starts_at: string
  ends_at: string
  quoted_by_id: string
  created_at: string
}

export type H5ContractSummary = H5Contract & { status: H5ContractStatus }

export type H5ContractReceipt = {
  id: string
  client_request_id: string
  amount_fen: number
  received_at: string
  evidence_ref: string
  evidence_sha256: string
  verified_by_id: string
  verified_at: string
}

export type H5ContractAuthorization = {
  id: string
  contract_id: string
  final_payment_id: string
  starts_at: string
  ends_at: string
  issued_by_id: string
  issued_at: string
}

export type H5ContractResult = {
  contract: H5Contract
  receipt: H5ContractReceipt | null
  authorization: H5ContractAuthorization | null
}

export type H5ContractDetail = {
  store_slug: string
  contract: H5Contract
  receipts: H5ContractReceipt[]
  authorization: H5ContractAuthorization | null
}

export type H5ContractPage = {
  list: H5ContractSummary[]
  total: number
  page: number
  page_size: number
}

export type H5QuoteFormInput = {
  contractNumber: string
  contractVersion: string
  amountYuan: string
  startsAt: string
  endsAt: string
}
export type H5QuoteField = keyof H5QuoteFormInput
export type H5PaymentFormInput = {
  amountYuan: string
  receivedAt: string
  evidenceRef: string
  evidenceSha256: string
}
export type H5PaymentField = keyof H5PaymentFormInput

export type H5QuotePayload = {
  client_request_id: string
  contract_number: string
  contract_version: number
  amount_due_fen: number
  starts_at: string
  ends_at: string
}

export type H5PaymentPayload = {
  client_request_id: string
  amount_fen: number
  received_at: string
  evidence_ref: string
  evidence_sha256: string
}

export type H5ContractOperationResult =
  | { kind: "applied"; result: H5ContractResult }
  | { kind: "rejected"; message: string }
  | { kind: "not_found" }

export type H5ContractScope = { actorId: string; sessionId: string }
export type H5ContractMarker = {
  actorId: string
  sessionId: string
  storeSlug: string
  operation: H5ContractOperation
  objectId: string
  clientRequestId: string
}
export type MarkerStorage = {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const REQUEST_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/
const SHA256 = /^[0-9a-f]{64}$/
const ISO_DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
const LOCAL_DATE_TIME = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/
const EVIDENCE_REF = /^[A-Za-z0-9][A-Za-z0-9._-]{0,47}:[A-Za-z0-9][A-Za-z0-9._:/-]*$/
const BANK_ACCOUNT = /(?<![A-Za-z0-9])(?:\d[ -]?){12,19}(?![A-Za-z0-9])/

const CONTRACT_KEYS = [
  "id",
  "contract_number",
  "contract_version",
  "currency",
  "amount_due_fen",
  "amount_received_fen",
  "amount_remaining_fen",
  "starts_at",
  "ends_at",
  "quoted_by_id",
  "created_at",
] as const
const SUMMARY_KEYS = [...CONTRACT_KEYS, "status"] as const
const RECEIPT_KEYS = [
  "id",
  "client_request_id",
  "amount_fen",
  "received_at",
  "evidence_ref",
  "evidence_sha256",
  "verified_by_id",
  "verified_at",
] as const
const AUTHORIZATION_KEYS = [
  "id",
  "contract_id",
  "final_payment_id",
  "starts_at",
  "ends_at",
  "issued_by_id",
  "issued_at",
] as const
const PAGE_KEYS = ["list", "total", "page", "page_size"] as const
const DETAIL_KEYS = ["store_slug", "contract", "receipts", "authorization"] as const
const RESULT_KEYS = ["contract", "receipt", "authorization"] as const
const MARKER_KEYS = [
  "actorId",
  "sessionId",
  "storeSlug",
  "operation",
  "objectId",
  "clientRequestId",
] as const
const RECEIPT_RESPONSE_KEYS = ["store_slug", "client_request_id", "status"] as const

const PAGE_ERROR = "年度合同列表响应格式异常，已停止展示，请重试或联系平台维护。"
const DETAIL_ERROR = "年度合同详情响应格式异常，已停止展示，请重试或联系平台维护。"
const RESULT_ERROR = "年度合同回执格式异常，已保留原请求并停止核对。"
const MARKER_ERROR = "本页待核对的年度合同请求无法读取，已暂停提交；请保留浏览器记录并联系平台核对。"

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every((key) => Object.hasOwn(value, key))
}

function isSafeInteger(value: unknown, minimum: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= minimum
}

function isPositiveInteger(value: unknown): value is number {
  return isSafeInteger(value, 1)
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value)
}

function isIdString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 64 && !hasExtendedControlCharacter(value)
}

function isInstant(value: unknown): value is string {
  return typeof value === "string" && ISO_DATE_TIME.test(value) && Number.isFinite(Date.parse(value))
}

function isContractStatus(value: unknown): value is H5ContractStatus {
  return value === "NOT_PURCHASED" || value === "SCHEDULED" || value === "ACTIVE" || value === "EXPIRED"
}

function isContractNumber(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    value.length <= 80 &&
    value.trim() === value &&
    !hasExtendedControlCharacter(value)
  )
}

function isSha256(value: unknown): value is string {
  return typeof value === "string" && SHA256.test(value)
}

/** Parse a positive RMB yuan input to integer fen without floating-point math. */
export function parseYuanToFen(value: string, label = "金额"): number {
  const text = value.trim()
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(text))
    throw new Error(`${label}请填写大于 0 的人民币金额，最多两位小数。`)
  const [whole = "0", fraction = ""] = text.split(".")
  if (whole.length > 16) throw new Error(`${label}超出可录入范围。`)
  const fen = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"))
  if (fen <= 0n) throw new Error(`${label}须大于 0。`)
  if (fen > BigInt(Number.MAX_SAFE_INTEGER)) throw new Error(`${label}超出可录入范围。`)
  return Number(fen)
}

export function parseContractVersionInput(value: string): number {
  const text = value.trim()
  if (!/^[1-9]\d*$/.test(text)) throw new Error("合同版本须为 1 至 2147483647 的整数。")
  const version = Number(text)
  if (!Number.isSafeInteger(version) || version > 2_147_483_647)
    throw new Error("合同版本须为 1 至 2147483647 的整数。")
  return version
}

/** Convert a browser-local datetime input to the aware ISO instant required by the API. */
export function parseLocalDateTimeToIso(value: string, label: string): string {
  const match = LOCAL_DATE_TIME.exec(value.trim())
  if (!match) throw new Error(`${label}请填写有效的日期时间。`)
  const [, yearText = "", monthText = "", dayText = "", hourText = "", minuteText = "", secondText = "0"] = match
  const year = Number(yearText)
  const month = Number(monthText)
  const day = Number(dayText)
  const hour = Number(hourText)
  const minute = Number(minuteText)
  const second = Number(secondText)
  if (year < 1000 || month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 59)
    throw new Error(`${label}请填写有效的日期时间。`)
  const date = new Date(year, month - 1, day, hour, minute, second, 0)
  if (
    !Number.isFinite(date.getTime()) ||
    date.getFullYear() !== year ||
    date.getMonth() !== month - 1 ||
    date.getDate() !== day ||
    date.getHours() !== hour ||
    date.getMinutes() !== minute ||
    date.getSeconds() !== second
  )
    throw new Error(`${label}请填写有效的日期时间。`)
  return date.toISOString()
}

function contractNumberValue(value: string): string {
  const text = value.trim()
  if (!text || text.length > 80 || hasExtendedControlCharacter(text))
    throw new Error("请填写 1 至 80 字的合同编号。")
  return text
}

function evidenceRefValue(value: string): string {
  const text = value.trim()
  if (!text || text.length > 200 || !EVIDENCE_REF.test(text))
    throw new Error("凭证引用须包含出票方和原收款凭证编号，最多 200 字符。")
  if (BANK_ACCOUNT.test(text)) throw new Error("凭证引用不能包含完整银行账号。")
  return text
}

function sha256Value(value: string): string {
  const text = value.trim().toLowerCase()
  if (!isSha256(text)) throw new Error("凭证 SHA-256 须为 64 位十六进制摘要。")
  return text
}

function requestIdValue(value: string): string {
  if (!REQUEST_ID.test(value)) throw new Error("请求编号无效，请刷新后重试。")
  return value
}

export function quoteFormErrors(input: H5QuoteFormInput): Partial<Record<H5QuoteField, string>> {
  const errors: Partial<Record<H5QuoteField, string>> = {}
  try { contractNumberValue(input.contractNumber) } catch (cause) { errors.contractNumber = messageOf(cause) }
  try { parseContractVersionInput(input.contractVersion) } catch (cause) { errors.contractVersion = messageOf(cause) }
  try { parseYuanToFen(input.amountYuan, "合同金额") } catch (cause) { errors.amountYuan = messageOf(cause) }
  let startsAt = ""
  let endsAt = ""
  try { startsAt = parseLocalDateTimeToIso(input.startsAt, "授权开始时间") } catch (cause) { errors.startsAt = messageOf(cause) }
  try { endsAt = parseLocalDateTimeToIso(input.endsAt, "授权结束时间") } catch (cause) { errors.endsAt = messageOf(cause) }
  if (!errors.startsAt && !errors.endsAt && Date.parse(startsAt) >= Date.parse(endsAt))
    errors.endsAt = "授权结束时间须晚于开始时间。"
  return errors
}

export function paymentFormErrors(
  input: H5PaymentFormInput,
  remainingFen?: number
): Partial<Record<H5PaymentField, string>> {
  const errors: Partial<Record<H5PaymentField, string>> = {}
  let amountFen: number
  try {
    amountFen = parseYuanToFen(input.amountYuan, "实收金额")
    if (remainingFen !== undefined && amountFen > remainingFen)
      errors.amountYuan = "本次实收不能超过合同剩余应收。"
  } catch (cause) { errors.amountYuan = messageOf(cause) }
  try { parseLocalDateTimeToIso(input.receivedAt, "实收时间") } catch (cause) { errors.receivedAt = messageOf(cause) }
  try { evidenceRefValue(input.evidenceRef) } catch (cause) { errors.evidenceRef = messageOf(cause) }
  try { sha256Value(input.evidenceSha256) } catch (cause) { errors.evidenceSha256 = messageOf(cause) }
  return errors
}

function messageOf(cause: unknown): string {
  return cause instanceof Error ? cause.message : "输入无效，请检查后重试。"
}

export function buildQuotePayload(input: H5QuoteFormInput, clientRequestId: string): H5QuotePayload {
  requestIdValue(clientRequestId)
  const contractNumber = contractNumberValue(input.contractNumber)
  const contractVersion = parseContractVersionInput(input.contractVersion)
  const amountFen = parseYuanToFen(input.amountYuan, "合同金额")
  const startsAt = parseLocalDateTimeToIso(input.startsAt, "授权开始时间")
  const endsAt = parseLocalDateTimeToIso(input.endsAt, "授权结束时间")
  if (Date.parse(startsAt) >= Date.parse(endsAt)) throw new Error("授权结束时间须晚于开始时间。")
  return {
    client_request_id: clientRequestId,
    contract_number: contractNumber,
    contract_version: contractVersion,
    amount_due_fen: amountFen,
    starts_at: startsAt,
    ends_at: endsAt,
  }
}

export function buildPaymentPayload(
  input: H5PaymentFormInput,
  clientRequestId: string,
  remainingFen?: number
): H5PaymentPayload {
  requestIdValue(clientRequestId)
  const amountFen = parseYuanToFen(input.amountYuan, "实收金额")
  if (remainingFen !== undefined && amountFen > remainingFen)
    throw new Error("本次实收不能超过合同剩余应收。")
  const receivedAt = parseLocalDateTimeToIso(input.receivedAt, "实收时间")
  const ref = evidenceRefValue(input.evidenceRef)
  const digest = sha256Value(input.evidenceSha256)
  return {
    client_request_id: clientRequestId,
    amount_fen: amountFen,
    received_at: receivedAt,
    evidence_ref: ref,
    evidence_sha256: digest,
  }
}

function parseContract(value: unknown, message = PAGE_ERROR): H5Contract {
  if (!isRecord(value) || !exactKeys(value, CONTRACT_KEYS)) {
    throw new Error(message)
  }
  const {
    id,
    contract_number,
    contract_version,
    currency,
    amount_due_fen,
    amount_received_fen,
    amount_remaining_fen,
    starts_at,
    ends_at,
    quoted_by_id,
    created_at,
  } = value
  if (
    !isUuid(id) ||
    !isContractNumber(contract_number) ||
    !isPositiveInteger(contract_version) ||
    contract_version > 2_147_483_647 ||
    currency !== "CNY" ||
    !isSafeInteger(amount_due_fen, 1) ||
    !isSafeInteger(amount_received_fen, 0) ||
    !isSafeInteger(amount_remaining_fen, 0) ||
    amount_due_fen - amount_received_fen !== amount_remaining_fen ||
    !isInstant(starts_at) ||
    !isInstant(ends_at) ||
    Date.parse(starts_at) >= Date.parse(ends_at) ||
    !isIdString(quoted_by_id) ||
    !isInstant(created_at)
  ) {
    throw new Error(message)
  }
  return {
    id,
    contract_number,
    contract_version,
    currency: "CNY",
    amount_due_fen,
    amount_received_fen,
    amount_remaining_fen,
    starts_at,
    ends_at,
    quoted_by_id,
    created_at,
  }
}

function parseSummary(value: unknown): H5ContractSummary {
  if (!isRecord(value)) throw new Error(PAGE_ERROR)
  const status = value.status
  if (!isContractStatus(status)) throw new Error(PAGE_ERROR)
  const contractFields: Record<string, unknown> = { ...value }
  delete contractFields.status
  return { ...parseContract(contractFields), status }
}

function parseReceipt(value: unknown, message = DETAIL_ERROR): H5ContractReceipt {
  if (!isRecord(value) || !exactKeys(value, RECEIPT_KEYS)) throw new Error(message)
  const {
    id,
    client_request_id,
    amount_fen,
    received_at,
    evidence_ref,
    evidence_sha256,
    verified_by_id,
    verified_at,
  } = value
  if (
    !isUuid(id) ||
    typeof client_request_id !== "string" ||
    !REQUEST_ID.test(client_request_id) ||
    !isSafeInteger(amount_fen, 1) ||
    !isInstant(received_at) ||
    typeof evidence_ref !== "string" ||
    evidence_ref.length === 0 ||
    evidence_ref.length > 200 ||
    !EVIDENCE_REF.test(evidence_ref) ||
    !isSha256(evidence_sha256) ||
    !isIdString(verified_by_id) ||
    !isInstant(verified_at)
  ) {
    throw new Error(message)
  }
  return {
    id,
    client_request_id,
    amount_fen,
    received_at,
    evidence_ref,
    evidence_sha256,
    verified_by_id,
    verified_at,
  }
}

function parseAuthorization(
  value: unknown,
  contract: H5Contract,
  message = DETAIL_ERROR
): H5ContractAuthorization {
  if (!isRecord(value) || !exactKeys(value, AUTHORIZATION_KEYS)) throw new Error(message)
  const { id, contract_id, final_payment_id, starts_at, ends_at, issued_by_id, issued_at } = value
  if (
    !isUuid(id) ||
    !isUuid(contract_id) ||
    contract_id !== contract.id ||
    !isUuid(final_payment_id) ||
    !isInstant(starts_at) ||
    !isInstant(ends_at) ||
    Date.parse(starts_at) !== Date.parse(contract.starts_at) ||
    Date.parse(ends_at) !== Date.parse(contract.ends_at) ||
    !isIdString(issued_by_id) ||
    !isInstant(issued_at)
  ) {
    throw new Error(message)
  }
  return { id, contract_id, final_payment_id, starts_at, ends_at, issued_by_id, issued_at }
}

function parseResult(value: unknown): H5ContractResult {
  if (!isRecord(value) || !exactKeys(value, RESULT_KEYS)) throw new Error(RESULT_ERROR)
  const contract = parseContract(value.contract, RESULT_ERROR)
  const receipt = value.receipt === null ? null : parseReceipt(value.receipt, RESULT_ERROR)
  const authorization = value.authorization === null
    ? null
    : parseAuthorization(value.authorization, contract, RESULT_ERROR)
  if (authorization && (!receipt || authorization.final_payment_id !== receipt.id))
    throw new Error(RESULT_ERROR)
  return { contract, receipt, authorization }
}

export function parseH5ContractPage(value: unknown): H5ContractPage {
  if (!isRecord(value) || !exactKeys(value, PAGE_KEYS)) throw new Error(PAGE_ERROR)
  const { list, total, page, page_size } = value
  if (
    !Array.isArray(list) ||
    !isSafeInteger(total, 0) ||
    !isSafeInteger(page, 1) ||
    !isSafeInteger(page_size, 1) ||
    page_size > 100 ||
    list.length > page_size
  ) {
    throw new Error(PAGE_ERROR)
  }
  const rows: H5ContractSummary[] = []
  for (const row of list) {
    if (!isRecord(row) || !exactKeys(row, SUMMARY_KEYS)) throw new Error(PAGE_ERROR)
    rows.push(parseSummary(row))
  }
  return { list: rows, total, page, page_size }
}

export function parseH5ContractDetail(
  value: unknown,
  expected: { storeSlug: string; contractId: string }
): H5ContractDetail {
  if (!isRecord(value) || !exactKeys(value, DETAIL_KEYS)) throw new Error(DETAIL_ERROR)
  const { store_slug, contract: rawContract, receipts: rawReceipts, authorization: rawAuthorization } = value
  if (store_slug !== expected.storeSlug) throw new Error("合同详情与当前门店不一致，已停止展示。")
  const contract = parseContract(rawContract)
  if (contract.id !== expected.contractId) throw new Error("合同详情与原合同不一致，已停止展示。")
  if (!Array.isArray(rawReceipts)) throw new Error(DETAIL_ERROR)
  const receipts: H5ContractReceipt[] = []
  for (const rawReceipt of rawReceipts) receipts.push(parseReceipt(rawReceipt))
  const authorization = rawAuthorization === null ? null : parseAuthorization(rawAuthorization, contract)
  const received = receipts.reduce((sum, row) => sum + row.amount_fen, 0)
  if (received !== contract.amount_received_fen) throw new Error(DETAIL_ERROR)
  if (authorization && !receipts.some((row) => row.id === authorization.final_payment_id))
    throw new Error(DETAIL_ERROR)
  return { store_slug: expected.storeSlug, contract, receipts, authorization }
}

export function parseH5ContractOperationResult(
  value: unknown,
  expected: {
    storeSlug: string
    clientRequestId: string
    operation: H5ContractOperation
    objectId?: string
  }
): H5ContractOperationResult {
  if (!isRecord(value)) throw new Error(RESULT_ERROR)
  const { store_slug, client_request_id, status } = value
  if (
    typeof store_slug !== "string" ||
    typeof client_request_id !== "string" ||
    typeof status !== "string" ||
    !RECEIPT_RESPONSE_KEYS.every((key) => Object.hasOwn(value, key))
  ) {
    throw new Error(RESULT_ERROR)
  }
  if (store_slug !== expected.storeSlug || client_request_id !== expected.clientRequestId)
    throw new Error("回执与当前门店或请求编号不一致，已保留原请求并停止核对。")
  if (status === "APPLIED") {
    if (!exactKeys(value, [...RECEIPT_RESPONSE_KEYS, "result"])) throw new Error(RESULT_ERROR)
    const result = parseResult(value.result)
    if (expected.operation === "quote") {
      if (result.receipt !== null || result.authorization !== null) throw new Error(RESULT_ERROR)
    } else {
      if (!result.receipt || !expected.objectId || result.contract.id !== expected.objectId)
        throw new Error("原请求回执与当前合同不一致，已保留原请求并停止核对。")
    }
    return { kind: "applied", result }
  }
  if (status === "REJECTED") {
    const baseKeys = [...RECEIPT_RESPONSE_KEYS]
    const withMessageKeys = [...RECEIPT_RESPONSE_KEYS, "message"]
    if (!exactKeys(value, baseKeys) && !exactKeys(value, withMessageKeys)) throw new Error(RESULT_ERROR)
    const rawMessage = value.message
    if (Object.hasOwn(value, "message") && typeof rawMessage !== "string") throw new Error(RESULT_ERROR)
    const message = typeof rawMessage === "string" && rawMessage.trim()
      ? rawMessage.trim().slice(0, 500)
      : "平台已明确拒绝本次操作，未生效。"
    return { kind: "rejected", message }
  }
  if (status === "NOT_FOUND") {
    if (!exactKeys(value, RECEIPT_RESPONSE_KEYS)) throw new Error(RESULT_ERROR)
    return { kind: "not_found" }
  }
  throw new Error(RESULT_ERROR)
}

export function h5ContractMarkerKey(scope: H5ContractScope, storeSlug: string): string {
  return `pilot:fronted:platform:h5-contract:${encodeURIComponent(scope.actorId)}:${encodeURIComponent(scope.sessionId)}:${encodeURIComponent(storeSlug)}`
}

function invalidMarker(): never {
  throw new Error("年度合同待核对请求标记无效，已暂停提交。")
}

function parseMarkerValue(value: unknown, scope: H5ContractScope, storeSlug: string): H5ContractMarker {
  if (!isRecord(value) || !exactKeys(value, MARKER_KEYS)) invalidMarker()
  const { actorId, sessionId, storeSlug: markerStore, operation, objectId, clientRequestId } = value
  if (
    typeof actorId !== "string" ||
    actorId.length === 0 ||
    actorId.length > 128 ||
    typeof sessionId !== "string" ||
    sessionId.length === 0 ||
    sessionId.length > 128 ||
    typeof markerStore !== "string" ||
    !STORE_SLUG.test(markerStore) ||
    markerStore !== storeSlug ||
    actorId !== scope.actorId ||
    sessionId !== scope.sessionId ||
    typeof objectId !== "string" ||
    typeof clientRequestId !== "string" ||
    !REQUEST_ID.test(clientRequestId)
  ) {
    invalidMarker()
  }
  if (operation !== "quote" && operation !== "payment") invalidMarker()
  if (operation === "quote" && objectId !== H5_CONTRACT_QUOTE_OBJECT) invalidMarker()
  if (operation === "payment" && !isUuid(objectId)) invalidMarker()
  const parsedOperation: H5ContractOperation = operation === "quote"
    ? "quote"
    : operation === "payment"
      ? "payment"
      : invalidMarker()
  return {
    actorId,
    sessionId,
    storeSlug: markerStore,
    operation: parsedOperation,
    objectId,
    clientRequestId,
  }
}

export function parseH5ContractMarker(
  raw: string | null,
  scope: H5ContractScope,
  storeSlug: string
): H5ContractMarker | null {
  if (raw === null) return null
  let value: unknown = null
  try { value = JSON.parse(raw) } catch { invalidMarker() }
  return parseMarkerValue(value, scope, storeSlug)
}

export function readH5ContractMarker(
  storage: MarkerStorage,
  scope: H5ContractScope,
  storeSlug: string
): { marker: H5ContractMarker | null; error: string } {
  try {
    const raw = storage.getItem(h5ContractMarkerKey(scope, storeSlug))
    return { marker: parseH5ContractMarker(raw, scope, storeSlug), error: "" }
  } catch {
    return { marker: null, error: MARKER_ERROR }
  }
}

export function writeH5ContractMarker(storage: MarkerStorage, marker: H5ContractMarker): void {
  const scope = { actorId: marker.actorId, sessionId: marker.sessionId }
  const normalized = parseMarkerValue(marker, scope, marker.storeSlug)
  const key = h5ContractMarkerKey(scope, normalized.storeSlug)
  const raw = JSON.stringify(normalized)
  try {
    storage.setItem(key, raw)
    if (storage.getItem(key) !== raw) throw new Error("unverified")
  } catch {
    throw new Error("浏览器无法保存请求核对标记，本次未发送，请允许会话存储后重试。")
  }
}

function sameMarker(left: H5ContractMarker, right: H5ContractMarker): boolean {
  return (
    left.actorId === right.actorId &&
    left.sessionId === right.sessionId &&
    left.storeSlug === right.storeSlug &&
    left.operation === right.operation &&
    left.objectId === right.objectId &&
    left.clientRequestId === right.clientRequestId
  )
}

export function clearH5ContractMarker(storage: MarkerStorage, marker: H5ContractMarker): void {
  const scope = { actorId: marker.actorId, sessionId: marker.sessionId }
  const normalized = parseMarkerValue(marker, scope, marker.storeSlug)
  const key = h5ContractMarkerKey(scope, normalized.storeSlug)
  let raw: string | null
  try { raw = storage.getItem(key) } catch {
    throw new Error("浏览器无法读取待核对标记，暂未解除，请刷新后核对。")
  }
  if (raw === null) return
  let stored: H5ContractMarker | null
  try { stored = parseH5ContractMarker(raw, scope, normalized.storeSlug) } catch {
    throw new Error("待核对标记与当前请求不一致，暂未解除，请刷新后核对。")
  }
  if (!stored || !sameMarker(stored, normalized))
    throw new Error("待核对标记与当前请求不一致，暂未解除，请刷新后核对。")
  try { storage.removeItem(key) } catch {
    throw new Error("浏览器无法解除待核对标记，请刷新后核对。")
  }
}
