import { formatPilotCoin, formatRmbFen, type CoinUnitsPerCoin } from "@pilot/shared"
import { hasControlCharacter } from "./control-characters.ts"
import type { PlatformProfile } from "./platform-session.ts"

export type PlatformLedgerAccess = "ledger" | "service-fees" | "none"
export type PlatformLedgerRequestAccess = Exclude<PlatformLedgerAccess, "none">
export type PlatformLedgerRequestPath =
  | `ledger?month=${string}`
  | `service-fees?month=${string}`
export type PlatformFeeStatus = "VERIFIED" | "REVIEW"
export type PlatformFeeStoreStatus = PlatformFeeStatus | "UNAVAILABLE" | "NOT_INITIALIZED"
export type PlatformLedgerStoreStatus =
  | "OK"
  | "INCOMPLETE"
  | "UNAVAILABLE"
  | "NOT_INITIALIZED"

export type PlatformStoreOperating = {
  complete: boolean
  paidConsumptionFen: number | null
  refundedConsumptionFen: number | null
  netConsumptionFen: number | null
  totalCostFen: number | null
  profitFen: number | null
  unknownCostOrderIds: number[]
  revenueReviewOrderIds: number[]
  pointsRefundReviewOrderIds: number[]
  unknownReferralOrderIds: number[]
  invalidContinuationRewardIds: number[]
  salaryUnconfirmedMonths: string[]
}

export type PlatformLedgerStore = {
  slug: string
  name: string
  status: PlatformLedgerStoreStatus
  operating: PlatformStoreOperating | null
}

export type PlatformServiceFeeValues = {
  month: string
  status: PlatformFeeStatus
  coinUnitsPerCoin: CoinUnitsPerCoin
  accruedCoinHundredths: number | null
  reversedCoinHundredths: number | null
  accruedCoins: number | null
  reversedCoins: number | null
  netCoinHundredths: number | null
  netCoins: number | null
  verifiedAccruedCoinHundredths: number | null
  verifiedReversedCoinHundredths: number | null
  pendingAccrualOrderIds: number[]
  pendingRefundOrderIds: number[]
  snapshotChanged: boolean
}

export type PlatformServiceFeeStore = {
  slug: string
  name: string
  status: PlatformFeeStoreStatus
  fees: PlatformServiceFeeValues | null
}

export type PlatformServiceFeeReport = {
  month: string
  status: PlatformFeeStatus
  coinUnitsPerCoin: CoinUnitsPerCoin
  stores: PlatformServiceFeeStore[]
  accruedCoinHundredths: number | null
  reversedCoinHundredths: number | null
  netCoinHundredths: number | null
  netCoins: number | null
}

export type PlatformLedgerReport = {
  month: string
  currency: "CNY"
  stores: PlatformLedgerStore[]
  platformSalaryConfirmedFen: number
  platformServiceFee: PlatformServiceFeeReport
  platformSalarySupplementFen: number
  platformSalaryRosterRecorded: boolean
  platformSalaryMissingPlans: string[]
  platformSalaryUnconfirmedAccounts: string[]
  platformSalaryPeriodClosed: boolean
  complete: boolean
  totalCostFen: number | null
  profitFen: number | null
  roi: number | null
}

const MONTH = /^\d{4}-(?:0[1-9]|1[0-2])$/
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/

export function platformLedgerAccess(profile: PlatformProfile): PlatformLedgerAccess {
  const globalGrant = profile.grants.some(
    (grant) =>
      grant.scope_slug === "*" &&
      (grant.role === "SUPER_ADMIN" || grant.role === "FINANCE"),
  )
  if (globalGrant) return "ledger"
  const scopedFeeGrant = profile.grants.some(
    (grant) =>
      (grant.role === "SUPER_ADMIN" || grant.role === "FINANCE") &&
      grant.scope_slug !== "*",
  )
  return scopedFeeGrant ? "service-fees" : "none"
}

export function validLedgerMonth(value: string): boolean {
  return MONTH.test(value)
}

export function ledgerRequestPath(
  access: PlatformLedgerRequestAccess,
  month: string,
): PlatformLedgerRequestPath {
  if (!validLedgerMonth(month)) throw new Error("查询月份须为 YYYY-MM")
  return access === "ledger" ? `ledger?month=${month}` : `service-fees?month=${month}`
}

export function formatLedgerMoney(value: number | null): string {
  return value === null ? "待核对" : `¥${formatRmbFen(value)}`
}

export function formatLedgerFeeCoins(
  value: number | null,
  units: CoinUnitsPerCoin = 100,
): string {
  return value === null ? "待核对" : `${formatPilotCoin(value, units)} 店币`
}

export function formatLedgerRatio(value: number | null, complete: boolean): string {
  if (value === null) return complete ? "暂不可计算" : "待核对"
  return Number.isFinite(value) ? `${(value * 100).toFixed(2)}%` : "待核对"
}

export function platformLedgerScopeMatches(ledger: PlatformLedgerReport): boolean {
  const operating = new Set(ledger.stores.map((store) => store.slug))
  const fees = new Set(ledger.platformServiceFee.stores.map((store) => store.slug))
  if (operating.size !== fees.size) return false
  for (const slug of operating) {
    if (!fees.has(slug)) return false
  }
  return true
}

function fail(): never {
  throw new Error("平台总账响应格式异常，请刷新后核对。")
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function list(value: unknown, maximum = 10_000): unknown[] {
  if (!Array.isArray(value) || value.length > maximum) fail()
  return value
}

function booleanValue(value: unknown): boolean {
  if (typeof value !== "boolean") fail()
  return value
}

function integerOrNull(value: unknown): number | null {
  if (value === null) return null
  if (typeof value === "number" && Number.isSafeInteger(value)) return value
  fail()
}

function nonNegativeInteger(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) fail()
  return value
}

function text(value: unknown, maximum: number): string {
  if (
    typeof value !== "string" ||
    value.length > maximum ||
    value.trim().length === 0 ||
    hasControlCharacter(value)
  ) {
    fail()
  }
  return value
}

function expectedMonth(value: unknown, expected: string): string {
  if (typeof value !== "string" || value !== expected || !MONTH.test(value)) fail()
  return value
}

function slugValue(value: unknown): string {
  if (typeof value !== "string" || !STORE_SLUG.test(value)) fail()
  return value
}

function positiveIds(value: unknown): number[] {
  const ids: number[] = []
  const seen = new Set<number>()
  for (const item of list(value)) {
    if (typeof item !== "number" || !Number.isSafeInteger(item) || item <= 0 || seen.has(item)) {
      fail()
    }
    seen.add(item)
    ids.push(item)
  }
  return ids
}

function monthList(value: unknown): string[] {
  const months: string[] = []
  const seen = new Set<string>()
  for (const item of list(value)) {
    if (typeof item !== "string" || !MONTH.test(item) || seen.has(item)) fail()
    seen.add(item)
    months.push(item)
  }
  return months
}

function accountIds(value: unknown): string[] {
  const ids: string[] = []
  const seen = new Set<string>()
  for (const item of list(value)) {
    if (typeof item !== "string" || !UUID.test(item) || seen.has(item)) fail()
    seen.add(item)
    ids.push(item)
  }
  return ids
}

function coinUnits(value: unknown): CoinUnitsPerCoin {
  if (value !== 100) fail()
  return 100
}

function feeStatus(value: unknown): PlatformFeeStatus {
  if (value === "VERIFIED" || value === "REVIEW") return value
  fail()
}

function feeStoreStatus(value: unknown): PlatformFeeStoreStatus {
  if (
    value === "VERIFIED" ||
    value === "REVIEW" ||
    value === "UNAVAILABLE" ||
    value === "NOT_INITIALIZED"
  ) {
    return value
  }
  fail()
}

function ledgerStoreStatus(value: unknown): PlatformLedgerStoreStatus {
  if (
    value === "OK" ||
    value === "INCOMPLETE" ||
    value === "UNAVAILABLE" ||
    value === "NOT_INITIALIZED"
  ) {
    return value
  }
  fail()
}

function parseOperating(value: unknown): PlatformStoreOperating {
  if (!isRecord(value)) fail()
  const complete = booleanValue(value.complete)
  const paidConsumptionFen = integerOrNull(value.paid_consumption_fen)
  const refundedConsumptionFen = integerOrNull(value.refunded_consumption_fen)
  const netConsumptionFen = integerOrNull(value.net_consumption_fen)
  const totalCostFen = integerOrNull(value.total_cost_fen)
  const profitFen = integerOrNull(value.profit_fen)
  if (complete) {
    if (
      paidConsumptionFen === null ||
      refundedConsumptionFen === null ||
      netConsumptionFen === null ||
      totalCostFen === null ||
      profitFen === null
    ) {
      fail()
    }
  } else if (totalCostFen !== null || profitFen !== null) {
    fail()
  }
  return {
    complete,
    paidConsumptionFen,
    refundedConsumptionFen,
    netConsumptionFen,
    totalCostFen,
    profitFen,
    unknownCostOrderIds: positiveIds(value.unknown_cost_order_ids),
    revenueReviewOrderIds: positiveIds(value.revenue_review_order_ids),
    pointsRefundReviewOrderIds: positiveIds(value.points_refund_review_order_ids),
    unknownReferralOrderIds: positiveIds(value.unknown_referral_order_ids),
    invalidContinuationRewardIds: positiveIds(value.invalid_continuation_reward_ids),
    salaryUnconfirmedMonths: monthList(value.salary_unconfirmed_months),
  }
}

function parseLedgerStore(value: unknown): PlatformLedgerStore {
  if (!isRecord(value)) fail()
  const slug = slugValue(value.slug)
  const name = text(value.name, 200)
  const status = ledgerStoreStatus(value.status)
  const operating = value.operating === null ? null : parseOperating(value.operating)
  if (status === "OK") {
    if (
      !operating ||
      !operating.complete ||
      operating.totalCostFen === null ||
      operating.profitFen === null
    ) {
      fail()
    }
  } else if (status === "INCOMPLETE") {
    if (!operating || operating.complete) fail()
  } else if (operating !== null) {
    fail()
  }
  return { slug, name, status, operating }
}

function parseServiceFeeValues(value: unknown, month: string): PlatformServiceFeeValues {
  if (!isRecord(value)) fail()
  const resultMonth = expectedMonth(value.month, month)
  const status = feeStatus(value.status)
  const coinUnitsPerCoin = coinUnits(value.coin_units_per_coin)
  const accruedCoinHundredths = integerOrNull(value.accrued_coin_hundredths)
  const reversedCoinHundredths = integerOrNull(value.reversed_coin_hundredths)
  const accruedCoins = integerOrNull(value.accrued_coins)
  const reversedCoins = integerOrNull(value.reversed_coins)
  const netCoinHundredths = integerOrNull(value.net_coin_hundredths)
  const netCoins = integerOrNull(value.net_coins)
  const verifiedAccruedCoinHundredths = integerOrNull(
    value.verified_accrued_coin_hundredths,
  )
  const verifiedReversedCoinHundredths = integerOrNull(
    value.verified_reversed_coin_hundredths,
  )
  const pendingAccrualOrderIds = positiveIds(value.pending_accrual_order_ids)
  const pendingRefundOrderIds = positiveIds(value.pending_refund_order_ids)
  const snapshotChanged = booleanValue(value.snapshot_changed)
  if (status === "VERIFIED") {
    if (
      accruedCoinHundredths === null ||
      reversedCoinHundredths === null ||
      accruedCoins === null ||
      reversedCoins === null ||
      netCoinHundredths === null ||
      netCoins === null ||
      verifiedAccruedCoinHundredths === null ||
      verifiedReversedCoinHundredths === null ||
      snapshotChanged ||
      pendingAccrualOrderIds.length > 0 ||
      pendingRefundOrderIds.length > 0
    ) {
      fail()
    }
  } else if (netCoinHundredths !== null || netCoins !== null) {
    fail()
  }
  return {
    month: resultMonth,
    status,
    coinUnitsPerCoin,
    accruedCoinHundredths,
    reversedCoinHundredths,
    accruedCoins,
    reversedCoins,
    netCoinHundredths,
    netCoins,
    verifiedAccruedCoinHundredths,
    verifiedReversedCoinHundredths,
    pendingAccrualOrderIds,
    pendingRefundOrderIds,
    snapshotChanged,
  }
}

function parseServiceFeeStore(value: unknown, month: string): PlatformServiceFeeStore {
  if (!isRecord(value)) fail()
  const slug = slugValue(value.slug)
  const name = text(value.name, 200)
  const status = feeStoreStatus(value.status)
  const fees = value.fees === null ? null : parseServiceFeeValues(value.fees, month)
  if (fees === null) {
    if (status !== "UNAVAILABLE" && status !== "NOT_INITIALIZED") fail()
  } else if (fees.status !== status) {
    fail()
  }
  return { slug, name, status, fees }
}

export function parsePlatformServiceFeeReport(
  value: unknown,
  expected: string,
): PlatformServiceFeeReport {
  if (!isRecord(value)) fail()
  const month = expectedMonth(value.month, expected)
  const status = feeStatus(value.status)
  const coinUnitsPerCoin = coinUnits(value.coin_units_per_coin)
  const stores: PlatformServiceFeeStore[] = []
  const slugs = new Set<string>()
  for (const item of list(value.stores)) {
    const store = parseServiceFeeStore(item, month)
    if (slugs.has(store.slug)) fail()
    slugs.add(store.slug)
    stores.push(store)
  }
  const accruedCoinHundredths = integerOrNull(value.accrued_coin_hundredths)
  const reversedCoinHundredths = integerOrNull(value.reversed_coin_hundredths)
  const netCoinHundredths = integerOrNull(value.net_coin_hundredths)
  const netCoins = integerOrNull(value.net_coins)
  if (status === "VERIFIED") {
    if (
      accruedCoinHundredths === null ||
      reversedCoinHundredths === null ||
      netCoinHundredths === null ||
      netCoins === null ||
      stores.some((store) => store.status !== "VERIFIED")
    ) {
      fail()
    }
  } else if (
    accruedCoinHundredths !== null ||
    reversedCoinHundredths !== null ||
    netCoinHundredths !== null ||
    netCoins !== null
  ) {
    fail()
  }
  return {
    month,
    status,
    coinUnitsPerCoin,
    stores,
    accruedCoinHundredths,
    reversedCoinHundredths,
    netCoinHundredths,
    netCoins,
  }
}

export function parsePlatformLedger(
  value: unknown,
  expected: string,
): PlatformLedgerReport {
  if (!isRecord(value)) fail()
  const month = expectedMonth(value.month, expected)
  if (value.currency !== "CNY") fail()
  const stores: PlatformLedgerStore[] = []
  const slugs = new Set<string>()
  for (const item of list(value.stores)) {
    const store = parseLedgerStore(item)
    if (slugs.has(store.slug)) fail()
    slugs.add(store.slug)
    stores.push(store)
  }
  const platformServiceFee = parsePlatformServiceFeeReport(
    value.platform_service_fee,
    month,
  )
  const platformSalaryConfirmedFen = nonNegativeInteger(
    value.platform_salary_confirmed_fen,
  )
  const platformSalarySupplementFen = nonNegativeInteger(
    value.platform_salary_supplement_fen,
  )
  const platformSalaryRosterRecorded = booleanValue(
    value.platform_salary_roster_recorded,
  )
  const platformSalaryMissingPlans = accountIds(
    value.platform_salary_missing_plans,
  )
  const platformSalaryUnconfirmedAccounts = accountIds(
    value.platform_salary_unconfirmed_accounts,
  )
  const platformSalaryPeriodClosed = booleanValue(
    value.platform_salary_period_closed,
  )
  const complete = booleanValue(value.complete)
  const totalCostFen = integerOrNull(value.total_cost_fen)
  const profitFen = integerOrNull(value.profit_fen)
  let roi: number | null
  if (value.roi === null) roi = null
  else if (
    typeof value.roi === "number" &&
    Number.isFinite(value.roi)
  ) {
    roi = value.roi
  } else {
    fail()
  }
  if (complete) {
    if (
      totalCostFen === null ||
      profitFen === null ||
      !platformSalaryRosterRecorded ||
      !platformSalaryPeriodClosed ||
      platformSalaryMissingPlans.length > 0 ||
      platformSalaryUnconfirmedAccounts.length > 0 ||
      stores.length === 0 ||
      stores.some((store) => store.status !== "OK")
    ) {
      fail()
    }
  } else if (totalCostFen !== null || profitFen !== null || roi !== null) {
    fail()
  }
  return {
    month,
    currency: "CNY",
    stores,
    platformSalaryConfirmedFen,
    platformServiceFee,
    platformSalarySupplementFen,
    platformSalaryRosterRecorded,
    platformSalaryMissingPlans,
    platformSalaryUnconfirmedAccounts,
    platformSalaryPeriodClosed,
    complete,
    totalCostFen,
    profitFen,
    roi,
  }
}
