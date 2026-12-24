import {
  COIN_UNIT,
  HUNDREDTH_COIN_UNIT,
  LEGACY_AMOUNT_LIMIT,
  formatPilotCoin,
  parseCoinAmount,
  type CoinUnitsPerCoin,
} from "@pilot/shared"

export const ORDER_FUNDING_PAGE_LIMIT = 20
export const ORDER_FUNDING_MAX_LIMIT = 50

export type OrderFundingStatus = "NEEDS_FUNDING" | "REVIEW"
export type OrderFundingOrderStatus = "GRABBED" | "IN_SERVICE" | "COMPLETED" | "CANCELLED"
export type OrderFundingPaymentStatus = "PAID" | "PARTIALLY_REFUNDED" | "REFUNDED"

export type OrderFundingRow = {
  orderId: number
  orderNo: string
  orderStatus: OrderFundingOrderStatus
  paymentStatus: OrderFundingPaymentStatus
  fundingStatus: OrderFundingStatus
  requiredUnits: number | null
  allocatedUnits: number | null
  remainingUnits: number | null
  coinUnitsPerCoin: CoinUnitsPerCoin
}

export type OrderFundingQueue = {
  storeSlug: string
  rows: OrderFundingRow[]
  scanned: number
  hasMore: boolean
  nextAfterId: number | null
}

export type OrderFundingDetail = {
  orderId: number
  storeSlug: string
  requiredUnits: number
  allocatedUnits: number
  remainingUnits: number
  fullyFunded: boolean
  coinUnitsPerCoin: CoinUnitsPerCoin
}

export class OrderFundingContractError extends Error {
  constructor(message = "订单补资响应格式异常，请刷新核对。") {
    super(message)
    this.name = "OrderFundingContractError"
  }
}

const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index)
    if (code < 0x20 || code === 0x7f) return true
  }
  return false
}
function orderFundingOrderStatus(value: unknown): OrderFundingOrderStatus {
  if (value === "GRABBED" || value === "IN_SERVICE" || value === "COMPLETED" || value === "CANCELLED") return value
  throw new OrderFundingContractError()
}

function orderFundingPaymentStatus(value: unknown): OrderFundingPaymentStatus {
  if (value === "PAID" || value === "PARTIALLY_REFUNDED" || value === "REFUNDED") return value
  throw new OrderFundingContractError()
}

function orderFundingStatus(value: unknown): OrderFundingStatus {
  if (value === "NEEDS_FUNDING" || value === "REVIEW") return value
  throw new OrderFundingContractError()
}
const ROW_REQUIRED_KEYS = [
  "order_id", "order_no", "order_status", "payment_status", "funding_status",
  "required_units", "allocated_units", "remaining_units",
] as const
const ROW_OPTIONAL_KEYS = ["coin_units_per_coin"] as const
const QUEUE_KEYS = ["store_slug", "list", "scanned", "has_more", "next_after_id"] as const
const DETAIL_REQUIRED_KEYS = [
  "order_id", "store_slug", "required_units", "allocated_units", "remaining_units", "fully_funded",
] as const
const DETAIL_OPTIONAL_KEYS = ["coin_units_per_coin"] as const

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function hasExactKeys(value: Record<string, unknown>, required: readonly string[], optional: readonly string[] = []) {
  return required.every(key => Object.hasOwn(value, key)) &&
    Object.keys(value).every(key => required.includes(key) || optional.includes(key))
}

function positiveSafeInteger(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value <= 0) {
    throw new OrderFundingContractError()
  }
  return value
}

function nonNegativeSafeInteger(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new OrderFundingContractError()
  }
  return value
}

function coinUnits(value: unknown, present: boolean): CoinUnitsPerCoin {
  if (!present) return COIN_UNIT
  if (value === COIN_UNIT) return COIN_UNIT
  if (value === HUNDREDTH_COIN_UNIT) return HUNDREDTH_COIN_UNIT
  throw new OrderFundingContractError("订单补资金额单位待核对，请刷新核对。")
}

function checkedSlug(slug: string): string {
  if (!STORE_SLUG.test(slug)) throw new Error("门店标识无效。")
  return slug
}

function checkedAfterId(afterId: number): number {
  if (!Number.isSafeInteger(afterId) || afterId < 0) throw new Error("分页游标无效。")
  return afterId
}

function checkedOrderId(orderId: number): number {
  if (!Number.isSafeInteger(orderId) || orderId <= 0) throw new Error("订单编号无效。")
  return orderId
}

function parseRow(value: unknown): OrderFundingRow {
  if (!isRecord(value) || !hasExactKeys(value, ROW_REQUIRED_KEYS, ROW_OPTIONAL_KEYS)) {
    throw new OrderFundingContractError()
  }
  const orderId = positiveSafeInteger(value.order_id)
  if (typeof value.order_no !== "string" || value.order_no.length === 0 || value.order_no.length > 64 ||
      hasControlCharacter(value.order_no)) {
    throw new OrderFundingContractError()
  }
  const orderStatus = orderFundingOrderStatus(value.order_status)
  const paymentStatus = orderFundingPaymentStatus(value.payment_status)
  const fundingStatus = orderFundingStatus(value.funding_status)
  const units = coinUnits(value.coin_units_per_coin, Object.hasOwn(value, "coin_units_per_coin"))
  if (fundingStatus === "REVIEW") {
    if (value.required_units !== null || value.allocated_units !== null || value.remaining_units !== null) {
      throw new OrderFundingContractError("订单补资待核对记录格式异常，请刷新核对。")
    }
    return {
      orderId,
      orderNo: value.order_no,
      orderStatus,
      paymentStatus,
      fundingStatus,
      requiredUnits: null,
      allocatedUnits: null,
      remainingUnits: null,
      coinUnitsPerCoin: units,
    }
  }
  const requiredUnits = nonNegativeSafeInteger(value.required_units)
  const allocatedUnits = nonNegativeSafeInteger(value.allocated_units)
  const remainingUnits = nonNegativeSafeInteger(value.remaining_units)
  if (allocatedUnits > requiredUnits || requiredUnits - allocatedUnits !== remainingUnits) {
    throw new OrderFundingContractError("订单补资金额不一致，请刷新核对。")
  }
  return {
    orderId,
    orderNo: value.order_no,
    orderStatus,
    paymentStatus,
    fundingStatus,
    requiredUnits,
    allocatedUnits,
    remainingUnits,
    coinUnitsPerCoin: units,
  }
}

export function parseOrderFundingQueue(
  value: unknown,
  expected: { slug: string; afterId: number },
): OrderFundingQueue {
  const slug = checkedSlug(expected.slug)
  const afterId = checkedAfterId(expected.afterId)
  if (!isRecord(value) || !hasExactKeys(value, QUEUE_KEYS)) throw new OrderFundingContractError()
  if (value.store_slug !== slug) throw new OrderFundingContractError("订单补资门店不一致，请刷新核对。")
  if (!Array.isArray(value.list) || value.list.length > ORDER_FUNDING_MAX_LIMIT) {
    throw new OrderFundingContractError()
  }
  const rows: OrderFundingRow[] = []
  const ids = new Set<number>()
  let previousId = afterId
  for (const item of value.list) {
    const row = parseRow(item)
    if (ids.has(row.orderId) || row.orderId <= afterId || row.orderId <= previousId) {
      throw new OrderFundingContractError("订单补资队列顺序异常，请刷新核对。")
    }
    ids.add(row.orderId)
    previousId = row.orderId
    rows.push(row)
  }
  const scanned = nonNegativeSafeInteger(value.scanned)
  if (typeof value.has_more !== "boolean") throw new OrderFundingContractError()
  const hasMore = value.has_more
  const nextAfterId = value.next_after_id === null ? null : positiveSafeInteger(value.next_after_id)
  if (hasMore) {
    if (nextAfterId === null || nextAfterId <= afterId) {
      throw new OrderFundingContractError("订单补资分页游标异常，请刷新核对。")
    }
    const lastId = rows[rows.length - 1]?.orderId
    if (lastId !== undefined && nextAfterId < lastId) {
      throw new OrderFundingContractError("订单补资分页游标异常，请刷新核对。")
    }
  } else if (nextAfterId !== null) {
    throw new OrderFundingContractError("订单补资分页游标异常，请刷新核对。")
  }
  return { storeSlug: slug, rows, scanned, hasMore, nextAfterId }
}

export function parseOrderFundingDetail(
  value: unknown,
  expected: { slug: string; orderId: number },
): OrderFundingDetail {
  const slug = checkedSlug(expected.slug)
  const expectedOrderId = positiveSafeInteger(expected.orderId)
  if (!isRecord(value) || !hasExactKeys(value, DETAIL_REQUIRED_KEYS, DETAIL_OPTIONAL_KEYS)) {
    throw new OrderFundingContractError()
  }
  if (value.store_slug !== slug) throw new OrderFundingContractError("订单补资门店不一致，请刷新核对。")
  const orderId = positiveSafeInteger(value.order_id)
  if (orderId !== expectedOrderId) throw new OrderFundingContractError("订单补资订单不一致，请刷新核对。")
  const requiredUnits = nonNegativeSafeInteger(value.required_units)
  const allocatedUnits = nonNegativeSafeInteger(value.allocated_units)
  const remainingUnits = nonNegativeSafeInteger(value.remaining_units)
  const fullyFunded = value.fully_funded
  if (allocatedUnits > requiredUnits || requiredUnits - allocatedUnits !== remainingUnits ||
      typeof fullyFunded !== "boolean" || fullyFunded !== (remainingUnits === 0)) {
    throw new OrderFundingContractError("订单补资金额或状态不一致，请刷新核对。")
  }
  const units = coinUnits(value.coin_units_per_coin, Object.hasOwn(value, "coin_units_per_coin"))
  return {
    orderId,
    storeSlug: slug,
    requiredUnits,
    allocatedUnits,
    remainingUnits,
    fullyFunded,
    coinUnitsPerCoin: units,
  }
}

export function orderFundingQueuePath(
  slug: string,
  afterId: number,
  limit: number = ORDER_FUNDING_PAGE_LIMIT,
): `points-funding/${string}/orders?${string}` {
  const checked = checkedSlug(slug)
  const cursor = checkedAfterId(afterId)
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > ORDER_FUNDING_MAX_LIMIT) {
    throw new Error("每页数量无效。")
  }
  return `points-funding/${encodeURIComponent(checked)}/orders?after_id=${cursor}&limit=${limit}`
}

export function orderFundingDetailPath(
  slug: string,
  orderId: number,
): `points-funding/${string}/orders/${number}` {
  const checked = checkedSlug(slug)
  const id = checkedOrderId(orderId)
  return `points-funding/${encodeURIComponent(checked)}/orders/${id}`
}

export function orderFundingStatusLabel(status: OrderFundingStatus, remainingUnits: number | null): string {
  if (remainingUnits === 0) return "已补齐"
  if (status === "REVIEW" || remainingUnits === null) return "待核对"
  return "需补资"
}

export type ReceiptPrecisionSource = {
  allocated_amount?: unknown
  unallocated_amount?: unknown
  allocated_coin_hundredths?: unknown
  unallocated_coin_hundredths?: unknown
}

export type RefundPrecisionSource = {
  shortfall_amount?: unknown
  allocated_amount?: unknown
  remaining_amount?: unknown
  shortfall_coin_hundredths?: unknown
  remaining_coin_hundredths?: unknown
}

export type KnownCoinAmount = { known: true; units: CoinUnitsPerCoin; value: number }
export type UnknownCoinAmount = { known: false }
export type ResolvedCoinAmount = KnownCoinAmount | UnknownCoinAmount

function resolvedAmount(value: unknown, units: CoinUnitsPerCoin): ResolvedCoinAmount {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? { known: true, units, value }
    : { known: false }
}

export function receiptAllocatedAmount(receipt: ReceiptPrecisionSource): ResolvedCoinAmount {
  if (Object.hasOwn(receipt, "allocated_coin_hundredths")) {
    return resolvedAmount(receipt.allocated_coin_hundredths, HUNDREDTH_COIN_UNIT)
  }
  return resolvedAmount(receipt.allocated_amount, COIN_UNIT)
}

export function receiptUnallocatedAmount(receipt: ReceiptPrecisionSource): ResolvedCoinAmount {
  if (Object.hasOwn(receipt, "unallocated_coin_hundredths")) {
    return resolvedAmount(receipt.unallocated_coin_hundredths, HUNDREDTH_COIN_UNIT)
  }
  return resolvedAmount(receipt.unallocated_amount, COIN_UNIT)
}

export function refundShortfallAmount(refund: RefundPrecisionSource): ResolvedCoinAmount {
  if (Object.hasOwn(refund, "shortfall_coin_hundredths")) {
    return resolvedAmount(refund.shortfall_coin_hundredths, HUNDREDTH_COIN_UNIT)
  }
  return resolvedAmount(refund.shortfall_amount, COIN_UNIT)
}

export function refundRemainingAmount(refund: RefundPrecisionSource): ResolvedCoinAmount {
  if (Object.hasOwn(refund, "remaining_coin_hundredths")) {
    return resolvedAmount(refund.remaining_coin_hundredths, HUNDREDTH_COIN_UNIT)
  }
  return resolvedAmount(refund.remaining_amount, COIN_UNIT)
}

export function allocatablePassUnits(amount: ResolvedCoinAmount): number | null {
  if (!amount.known) return null
  const hundredthsPerLegacyUnit = HUNDREDTH_COIN_UNIT / COIN_UNIT
  return amount.units === HUNDREDTH_COIN_UNIT
    ? Math.floor(amount.value / hundredthsPerLegacyUnit)
    : amount.value
}

export function formatCoinAmount(
  value: number | null,
  units: CoinUnitsPerCoin,
  currency: string,
): string {
  if (value === null || typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    return "待核对"
  }
  const formatted = formatPilotCoin(value, units)
  return currency ? `${formatted} ${currency}` : formatted
}

export function formatResolvedCoin(amount: ResolvedCoinAmount, currency: string): string {
  return amount.known ? formatCoinAmount(amount.value, amount.units, currency) : "待核对"
}

function parseLegacyCoinInput(text: string): number {
  const value = text.trim()
  if (!/^\d{1,10}(?:\.\d)?$/.test(value)) throw new Error("请输入有效店币金额，最多一位小数。")
  const [whole = "", fraction = ""] = value.split(".")
  const units = BigInt(whole) * 10n + BigInt(fraction.padEnd(1, "0"))
  if (units <= 0n || units > 2147483647n) throw new Error("金额超出允许范围。")
  return Number(units)
}

export type PassAllocationCheck =
  | { ok: true; amount: number }
  | { ok: false; message: string }

export function validatePassAllocation(
  input: string,
  receipt: ResolvedCoinAmount,
  refund: ResolvedCoinAmount,
  status: string,
): PassAllocationCheck {
  if (status !== "OK") return { ok: false, message: "对账状态尚未确认，暂不能分配。" }
  const receiptLimit = allocatablePassUnits(receipt)
  const refundLimit = allocatablePassUnits(refund)
  if (receiptLimit === null || refundLimit === null) {
    return { ok: false, message: "可分配余额待核对，暂不能分配。" }
  }
  let amount: number
  try {
    amount = parseLegacyCoinInput(input)
  } catch (cause) {
    return { ok: false, message: cause instanceof Error ? cause.message : "请输入有效店币金额，最多一位小数。" }
  }
  if (amount > receiptLimit || amount > refundLimit) {
    return { ok: false, message: "分配金额不能超过可分配余额或退款剩余缺口；精确尾数不足 1 分不可分配。" }
  }
  return { ok: true, amount }
}

export type PointsOperationStatus = "PENDING" | "COMPLETED" | "REJECTED" | "VOIDED" | "REVIEW"
export type PointsOperationStatusView = {
  label: string
  tone: "warning" | "muted" | "destructive" | "primary"
}

export function pointsOperationStatusLabel(status: string): PointsOperationStatusView {
  if (status === "VOIDED") return { label: "已作废", tone: "muted" }
  if (status === "REJECTED") return { label: "已拒绝", tone: "destructive" }
  if (status === "COMPLETED") return { label: "已完成分配", tone: "primary" }
  return { label: "待核对", tone: "warning" }
}

export type PointsOperationAmountSource = {
  amount?: number | null
  coin_units_per_coin?: number | null
}

export function pointsOperationAmount(
  result: PointsOperationAmountSource | null | undefined,
): ResolvedCoinAmount {
  if (!result) return { known: false }
  const units = result.coin_units_per_coin === undefined
    ? COIN_UNIT
    : result.coin_units_per_coin === COIN_UNIT
      ? COIN_UNIT
      : result.coin_units_per_coin === HUNDREDTH_COIN_UNIT
        ? HUNDREDTH_COIN_UNIT
        : null
  if (units === null) return { known: false }
  return resolvedAmount(result.amount, units)
}

export type ServiceAllocationIntent = {
  version: 1
  actor: string
  slug: string
  claimId: string
  requestId: string
  orderId: number
  amount: number
  coinUnitsPerCoin: CoinUnitsPerCoin
}

export type FundingClaimSource = {
  claim_id: string
  status: string
  receipt: (ReceiptPrecisionSource & {
    id: number
    external_reference: string
    verified_at: string | null
  }) | null
}

export type ServiceAllocationOperationSource = {
  operation_id: string
  request_id: string
  claim_id: string
  actor_id: string
  status: string
  result: unknown
  rejection_message: string | null
}

export type ServiceAllocationReconciliationSource = {
  slug: string
  status: string
  claims: readonly FundingClaimSource[]
  points_operations?: readonly ServiceAllocationOperationSource[]
}

export type ServiceAllocationReceipt = {
  operationId: string
  status: "COMPLETED"
  receiptId: number
  allocationId: number
  orderId: number
  amount: number
  coinUnitsPerCoin: CoinUnitsPerCoin
}

export type ServiceAllocationCheck =
  | { kind: "COMPLETED"; operationId: string; receiptId: number; allocationId: number }
  | { kind: "REJECTED"; message: string }
  | { kind: "VOIDED"; message: string }
  | { kind: "PENDING"; operationId: string }
  | { kind: "REVIEW"; operationId: string | null; message: string }
  | { kind: "CONFLICT"; message: string }
  | { kind: "NOT_FOUND" }

export type ServiceAllocationValidation =
  | { ok: true; amount: number }
  | { ok: false; message: string }

const SERVICE_ALLOCATION_KEY_PREFIX = "pilot:pass-repayment:service-allocation:"
const SERVICE_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const SERVICE_ALLOCATION_KEYS = [
  "version", "actor", "slug", "claimId", "requestId", "orderId", "amount", "coinUnitsPerCoin",
] as const
const SERVICE_ALLOCATION_RESPONSE_KEYS = [
  "operation_id", "status", "receipt_id", "allocation_id", "order_id", "amount",
] as const
const SERVICE_ALLOCATION_RESULT_KEYS = ["receipt_id", "allocation_id", "order_id", "amount"] as const
const SERVICE_ALLOCATION_RESULT_OPTIONAL_KEYS = ["coin_units_per_coin"] as const

export function reconciliationScopeMatches(value: unknown, slug: string): boolean {
  return isRecord(value) && value.slug === slug
}

export function formatExactCoinAmount(
  value: number | null,
  units: CoinUnitsPerCoin,
  currency: string,
): string {
  if (value === null || typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    return "待核对"
  }
  const digits = units === HUNDREDTH_COIN_UNIT ? 2 : 1
  const remainder = value % units
  const whole = (value - remainder) / units
  const fraction = remainder === 0
    ? ""
    : `.${String(remainder).padStart(digits, "0").replace(/0+$/, "")}`
  const formatted = `${whole.toLocaleString("en-US")}${fraction}`
  return currency ? `${formatted} ${currency}` : formatted
}

export function formatExactResolvedCoin(amount: ResolvedCoinAmount, currency: string): string {
  return amount.known ? formatExactCoinAmount(amount.value, amount.units, currency) : "待核对"
}

export function receiptUnitsInOrderUnits(
  amount: ResolvedCoinAmount,
  orderUnits: CoinUnitsPerCoin,
): number | null {
  if (!amount.known) return null
  if (amount.units === orderUnits) return amount.value
  if (orderUnits === HUNDREDTH_COIN_UNIT) {
    const converted = amount.value * (HUNDREDTH_COIN_UNIT / COIN_UNIT)
    return Number.isSafeInteger(converted) ? converted : null
  }
  return Math.floor(amount.value / (HUNDREDTH_COIN_UNIT / COIN_UNIT))
}

export function fundingClaimBalanceInUnits(
  claim: FundingClaimSource,
  orderUnits: CoinUnitsPerCoin,
): number | null {
  if (claim.status !== "RECORDED" || !claim.receipt || !claim.receipt.verified_at) return null
  return receiptUnitsInOrderUnits(receiptUnallocatedAmount(claim.receipt), orderUnits)
}

export function validateServiceAllocation(
  input: string,
  order: { coinUnitsPerCoin: CoinUnitsPerCoin; remainingUnits: number | null },
  receipt: ResolvedCoinAmount,
  status: string,
): ServiceAllocationValidation {
  if (status !== "OK") return { ok: false, message: "平台对账状态尚未确认，暂不能分配。" }
  if (order.remainingUnits === null || !Number.isSafeInteger(order.remainingUnits) || order.remainingUnits <= 0) {
    return { ok: false, message: "订单剩余缺口待核对，暂不能分配。" }
  }
  const receiptLimit = receiptUnitsInOrderUnits(receipt, order.coinUnitsPerCoin)
  if (receiptLimit === null) return { ok: false, message: "到账可分配余额待核对，暂不能分配。" }
  const amount = parseCoinAmount(input, order.coinUnitsPerCoin)
  if (amount <= 0) {
    return {
      ok: false,
      message: order.coinUnitsPerCoin === HUNDREDTH_COIN_UNIT
        ? "请输入有效分配金额，最多两位小数。"
        : "请输入有效分配金额，最多一位小数。",
    }
  }
  if (amount > LEGACY_AMOUNT_LIMIT) return { ok: false, message: "分配金额超出允许范围。" }
  if (amount > order.remainingUnits) return { ok: false, message: "分配金额不能超过订单剩余缺口。" }
  if (amount > receiptLimit) {
    return { ok: false, message: "分配金额不能超过到账可分配余额；不足本单最小单位的尾数不可分配。" }
  }
  return { ok: true, amount }
}

type ServiceAllocationExpected = {
  receiptId: number
  orderId: number
  amount: number
  coinUnitsPerCoin: CoinUnitsPerCoin
}

function checkedAllocationFields(value: Record<string, unknown>, expected: ServiceAllocationExpected) {
  const receiptId = positiveSafeInteger(value.receipt_id)
  const allocationId = positiveSafeInteger(value.allocation_id)
  const orderId = positiveSafeInteger(value.order_id)
  const amount = positiveSafeInteger(value.amount)
  const coinUnitsPerCoin = coinUnits(value.coin_units_per_coin, Object.hasOwn(value, "coin_units_per_coin"))
  if (receiptId !== expected.receiptId || orderId !== expected.orderId ||
      amount !== expected.amount || coinUnitsPerCoin !== expected.coinUnitsPerCoin) {
    throw new OrderFundingContractError("订单补资分配回执与请求不一致，请核对原平台操作，勿重复提交。")
  }
  return { receiptId, allocationId, orderId, amount, coinUnitsPerCoin }
}

export function parseServiceAllocationResponse(
  value: unknown,
  expected: ServiceAllocationExpected & { operationId?: string },
): ServiceAllocationReceipt {
  if (!isRecord(value) ||
      !hasExactKeys(value, SERVICE_ALLOCATION_RESPONSE_KEYS, SERVICE_ALLOCATION_RESULT_OPTIONAL_KEYS) ||
      typeof value.operation_id !== "string" || !SERVICE_UUID.test(value.operation_id) ||
      value.status !== "COMPLETED" ||
      (expected.operationId !== undefined && value.operation_id !== expected.operationId)) {
    throw new OrderFundingContractError("订单补资分配回执与请求不一致，请核对原平台操作，勿重复提交。")
  }
  const fields = checkedAllocationFields(value, expected)
  return { operationId: value.operation_id, status: "COMPLETED", ...fields }
}

export function serviceAllocationPayload(intent: ServiceAllocationIntent) {
  return {
    request_id: intent.requestId,
    order_id: intent.orderId,
    amount: intent.amount,
    coin_units_per_coin: intent.coinUnitsPerCoin,
  }
}

export function serviceAllocationPath(
  slug: string,
  claimId: string,
): `pass-refund-repayments/${string}/${string}/service-allocation` {
  const checked = checkedSlug(slug)
  if (typeof claimId !== "string" || !SERVICE_UUID.test(claimId)) throw new Error("到账记录编号无效。")
  return `pass-refund-repayments/${encodeURIComponent(checked)}/${encodeURIComponent(claimId)}/service-allocation`
}

export function pointsFundingRecoverPath(
  slug: string,
  operationId: string,
): `points-funding/${string}/${string}/recover` {
  const checked = checkedSlug(slug)
  if (typeof operationId !== "string" || !SERVICE_UUID.test(operationId)) throw new Error("操作编号无效。")
  return `points-funding/${encodeURIComponent(checked)}/${encodeURIComponent(operationId)}/recover`
}

function serviceOperationId(operation: ServiceAllocationOperationSource): string | null {
  return typeof operation.operation_id === "string" && SERVICE_UUID.test(operation.operation_id)
    ? operation.operation_id
    : null
}

export function resolveServiceAllocation(
  reconciliation: ServiceAllocationReconciliationSource | null | undefined,
  intent: ServiceAllocationIntent,
): ServiceAllocationCheck {
  if (!reconciliation || !reconciliationScopeMatches(reconciliation, intent.slug)) {
    return { kind: "CONFLICT", message: "核对的订单补资记录与当前门店不一致，请刷新后核对。" }
  }
  const operations = reconciliation.points_operations ?? []
  const sameRequest = operations.filter(operation => operation.request_id === intent.requestId)
  const exact = sameRequest.filter(operation =>
    operation.actor_id === intent.actor && operation.claim_id === intent.claimId)
  if (exact.length > 1 || sameRequest.length !== exact.length) {
    return { kind: "CONFLICT", message: "原请求号存在其他订单补资记录，暂不重新提交，请核对。" }
  }
  if (!exact.length) {
    if (reconciliation.status !== "OK") {
      return { kind: "REVIEW", operationId: null, message: "平台对账存在待核对记录，请先核对，暂不重新提交。" }
    }
    return { kind: "NOT_FOUND" }
  }
  const operation = exact[0]
  if (!operation) return { kind: "NOT_FOUND" }
  if (operation.status === "COMPLETED") {
    const operationId = serviceOperationId(operation)
    const claim = reconciliation.claims.find(row => row.claim_id === intent.claimId)
    if (!operationId || !claim || claim.status !== "RECORDED" ||
        !claim.receipt || !claim.receipt.verified_at) {
      return { kind: "CONFLICT", message: "原订单补资回执或到账记录不一致，暂不重新提交，请核对。" }
    }
    const receipt = claim.receipt
    const result = operation.result
    if (!isRecord(result) ||
        !hasExactKeys(result, SERVICE_ALLOCATION_RESULT_KEYS, SERVICE_ALLOCATION_RESULT_OPTIONAL_KEYS)) {
      return { kind: "CONFLICT", message: "原订单补资回执字段不完整，暂不重新提交，请核对。" }
    }
    try {
      const fields = checkedAllocationFields(result, {
        receiptId: positiveSafeInteger(receipt.id),
        orderId: intent.orderId,
        amount: intent.amount,
        coinUnitsPerCoin: intent.coinUnitsPerCoin,
      })
      return { kind: "COMPLETED", operationId, receiptId: fields.receiptId, allocationId: fields.allocationId }
    } catch {
      return { kind: "CONFLICT", message: "原订单补资回执与请求不一致，暂不重新提交，请核对。" }
    }
  }
  if (operation.status === "REJECTED") {
    return { kind: "REJECTED", message: operation.rejection_message || "订单补资分配已被平台拒绝。" }
  }
  if (operation.status === "VOIDED") {
    return { kind: "VOIDED", message: operation.rejection_message || "订单补资分配已作废，请重新确认。" }
  }
  if (operation.status === "PENDING") {
    const operationId = serviceOperationId(operation)
    if (!operationId) return { kind: "CONFLICT", message: "原订单补资操作编号异常，请人工核对。" }
    return { kind: "PENDING", operationId }
  }
  return {
    kind: "REVIEW",
    operationId: serviceOperationId(operation),
    message: operation.rejection_message || "原订单补资操作待核对，暂不重新提交，请先核对原平台记录。",
  }
}

export function serviceAllocationIntentKey(actor: string, slug: string): string {
  return `${SERVICE_ALLOCATION_KEY_PREFIX}${actor}:${slug}`
}

function isServiceAllocationIntent(
  value: unknown,
  actor: string,
  slug: string,
): value is ServiceAllocationIntent {
  return isRecord(value) &&
    hasExactKeys(value, SERVICE_ALLOCATION_KEYS) &&
    typeof actor === "string" && actor.length > 0 && STORE_SLUG.test(slug) &&
    value.version === 1 && value.actor === actor && value.slug === slug &&
    typeof value.claimId === "string" && SERVICE_UUID.test(value.claimId) &&
    typeof value.requestId === "string" && SERVICE_UUID.test(value.requestId) &&
    typeof value.orderId === "number" && Number.isSafeInteger(value.orderId) && value.orderId > 0 &&
    typeof value.amount === "number" && Number.isSafeInteger(value.amount) &&
    value.amount > 0 && value.amount <= LEGACY_AMOUNT_LIMIT &&
    (value.coinUnitsPerCoin === COIN_UNIT || value.coinUnitsPerCoin === HUNDREDTH_COIN_UNIT)
}

export function readServiceAllocationIntent(
  actor: string,
  slug: string,
): { intent: ServiceAllocationIntent | null; error: string } {
  try {
    const raw = sessionStorage.getItem(serviceAllocationIntentKey(actor, slug))
    if (!raw) return { intent: null, error: "" }
    const value: unknown = JSON.parse(raw)
    if (!isServiceAllocationIntent(value, actor, slug)) {
      return { intent: null, error: "本浏览器的订单补资待核对记录无法读取，请联系平台核对后再操作。" }
    }
    return { intent: value, error: "" }
  } catch {
    return { intent: null, error: "无法读取本浏览器的订单补资待核对记录，请检查浏览器存储后再操作。" }
  }
}

export function persistServiceAllocationIntent(intent: ServiceAllocationIntent): boolean {
  try {
    if (!isServiceAllocationIntent(intent, intent.actor, intent.slug)) return false
    const key = serviceAllocationIntentKey(intent.actor, intent.slug)
    const raw = JSON.stringify(intent)
    sessionStorage.setItem(key, raw)
    return sessionStorage.getItem(key) === raw
  } catch {
    return false
  }
}

export function clearServiceAllocationIntent(intent: ServiceAllocationIntent): boolean {
  try {
    const key = serviceAllocationIntentKey(intent.actor, intent.slug)
    const raw = sessionStorage.getItem(key)
    if (raw === null) return true
    const saved: unknown = JSON.parse(raw)
    if (!isRecord(saved) || saved.requestId !== intent.requestId) return false
    sessionStorage.removeItem(key)
    return sessionStorage.getItem(key) === null
  } catch {
    return false
  }
}
