import {
  coinUnit,
  COIN_UNIT,
  HUNDREDTH_COIN_UNIT,
  type CoinUnitsPerCoin,
} from "@pilot/shared"
import { amountToPilotCoin } from "./format"

type Report = Record<string, unknown>
type PreciseIncome = Record<string, unknown>

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value)
const reportCoinUnits = (value: unknown): CoinUnitsPerCoin | null =>
  value === COIN_UNIT || value === HUNDREDTH_COIN_UNIT ? value : null
const reportStatus = (row: Report): string =>
  typeof row.status === "string" ? row.status : ""
const reportPaymentStatus = (row: Report): string =>
  typeof row.order_payment_status === "string" ? row.order_payment_status : ""

function preciseIncome(
  row: Report,
): {
  precise: PreciseIncome
  units: CoinUnitsPerCoin
  useRowProjection: boolean
} | null {
  const precise = row.precise_income
  if (!isRecord(precise)) return null
  const units = reportCoinUnits(precise.coin_units_per_coin)
  if (units === null) return null
  return {
    precise,
    units,
    useRowProjection:
      units === HUNDREDTH_COIN_UNIT &&
      row.coin_units_per_coin === HUNDREDTH_COIN_UNIT,
  }
}

export function validReportAmount(amount: unknown): number | null {
  if (
    (typeof amount !== "number" && typeof amount !== "string") ||
    String(amount).trim() === ""
  )
    return null
  const value = Number(amount)
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}
export function reportPayoutValue(row: Report): unknown {
  return row.platform_subsidy_income != null
    ? row.expected_income
    : row.payout_amount
}
export function reportPayoutDisplay(row: Report) {
  const status = reportStatus(row)
  if (status === "REJECTED") return "—"
  if (row.precise_income) {
    if (row.settlement_status === "REVIEW") return "收益待核对"
    const view = preciseIncome(row)
    if (view === null) return "收益待核对"
    const posted = view.precise.posted_income != null
    const amount = validReportAmount(
      view.useRowProjection
        ? posted
          ? row.payout_amount
          : row.expected_income
        : (view.precise.posted_income ?? view.precise.expected_income),
    )
    if (amount === null) return "收益待核对"
    const label = posted
      ? amount === 0
        ? "已结算"
        : "已入账"
      : status === "PENDING"
        ? "预计"
        : "核定收益"
    return `${label} ${amountToPilotCoin(amount, view.units)} ${coinUnit()}`
  }
  const value = validReportAmount(
    status === "PENDING" ? row.expected_income : reportPayoutValue(row),
  )
  const units = reportCoinUnits(
    row.coin_units_per_coin === undefined
      ? COIN_UNIT
      : row.coin_units_per_coin,
  )
  if (value === null || units === null) return "收益待核对"
  if (status === "PENDING")
    return `预计 ${amountToPilotCoin(value, units)} ${coinUnit()}`
  const refunded = ["PARTIALLY_REFUNDED", "REFUNDED"].includes(
    reportPaymentStatus(row),
  )
  const label =
    row.negotiated_settlement === true
      ? "协商保留收益"
      : row.platform_subsidy_income != null
      ? refunded
        ? "协商报酬"
        : "平台补贴报酬"
      : refunded
        ? "原核定收益"
        : "核定收益"
  return `${label} ${amountToPilotCoin(value, units)} ${coinUnit()}`
}
export function reportSettlementLabel(row: Report) {
  const status = reportStatus(row)
  if (status !== "APPROVED")
    return status === "PENDING" ? "待审核" : "未通过审核"
  if (row.platform_funding_insufficient) return "待平台补款"
  const refunded = ["PARTIALLY_REFUNDED", "REFUNDED"].includes(
    reportPaymentStatus(row),
  )
  if (!row.precise_income && row.negotiated_settlement !== true && row.platform_subsidy_income == null && refunded)
    return reportPaymentStatus(row) === "PARTIALLY_REFUNDED"
      ? "已部分退款，净收益以钱包流水为准"
      : "已退款，收益变动以钱包流水为准"
  const settlementStatus =
    row.platform_subsidy_income != null && refunded
      ? row.settled_at
        ? "SETTLED"
        : "WAITING"
      : row.settlement_status
  if (row.negotiated_settlement === true) {
    if (settlementStatus === "WAITING") return "待本人结算条件满足"
    if (settlementStatus === "SETTLED") {
      const value = validReportAmount(reportPayoutValue(row))
      return value === null ? "收益待核对" : value === 0 ? "已结算（收益为 0）" : "已结算（以钱包为准）"
    }
    return "收益待核对"
  }
  if (settlementStatus === "WAITING") {
    if (row.precise_income && preciseIncome(row) === null) return "收益待核对"
    return row.precise_income ? "待本人结算条件满足" : "待整单结算"
  }
  if (settlementStatus === "SETTLED") {
    let raw: unknown
    if (row.precise_income) {
      const view = preciseIncome(row)
      if (view === null) return "收益待核对"
      raw = view.useRowProjection
        ? row.payout_amount
        : view.precise.posted_income
    } else {
      raw =
        row.coin_units_per_coin === HUNDREDTH_COIN_UNIT
          ? row.payout_amount
          : reportPayoutValue(row)
    }
    const value = validReportAmount(raw)
    return value === null
      ? "收益待核对"
      : value === 0
        ? "已结算（收益为 0）"
        : "已入账（可能冻结）"
  }
  return "收益待核对"
}
