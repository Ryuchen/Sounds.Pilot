import { coinUnit, COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import { amountToPilotCoin } from "./format"
type Report = Record<string, any>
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
  if (row.status === "REJECTED") return "—"
  if (row.precise_income) {
    if (row.settlement_status === "REVIEW") return "收益待核对"
    const precise = row.precise_income
    const posted = precise.posted_income != null
    const amount = validReportAmount(row.coin_units_per_coin === HUNDREDTH_COIN_UNIT
      ? (posted ? row.payout_amount : row.expected_income)
      : (precise.posted_income ?? precise.expected_income))
    if (precise.coin_units_per_coin !== HUNDREDTH_COIN_UNIT || amount === null) return "收益待核对"
    const label = posted ? (amount === 0 ? "已结算" : "已入账") : row.status === "PENDING" ? "预计" : "核定收益"
    return `${label} ${amountToPilotCoin(amount, HUNDREDTH_COIN_UNIT)} ${coinUnit()}`
  }
  const value = validReportAmount(
    row.status === "PENDING" ? row.expected_income : reportPayoutValue(row)
  )
  const units = row.coin_units_per_coin === undefined ? COIN_UNIT : row.coin_units_per_coin
  if (value === null || (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT)) return "收益待核对"
  if (row.status === "PENDING") return `预计 ${amountToPilotCoin(value, units)} ${coinUnit()}`
  const refunded = ["PARTIALLY_REFUNDED", "REFUNDED"].includes(
    row.order_payment_status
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
  if (row.status !== "APPROVED")
    return row.status === "PENDING" ? "待审核" : "未通过审核"
  if (row.platform_funding_insufficient) return "待平台补款"
  const refunded = ["PARTIALLY_REFUNDED", "REFUNDED"].includes(
    row.order_payment_status
  )
  if (!row.precise_income && row.negotiated_settlement !== true && row.platform_subsidy_income == null && refunded)
    return row.order_payment_status === "PARTIALLY_REFUNDED"
      ? "已部分退款，净收益以钱包流水为准"
      : "已退款，收益变动以钱包流水为准"
  const status =
    row.platform_subsidy_income != null && refunded
      ? row.settled_at
        ? "SETTLED"
        : "WAITING"
      : row.settlement_status
  if (row.negotiated_settlement === true) {
    if (status === "WAITING") return "待本人结算条件满足"
    if (status === "SETTLED") {
      const value = validReportAmount(reportPayoutValue(row))
      return value === null ? "收益待核对" : value === 0 ? "已结算（收益为 0）" : "已结算（以钱包为准）"
    }
    return "收益待核对"
  }
  if (status === "WAITING") return row.precise_income ? "待本人结算条件满足" : "待整单结算"
  if (status === "SETTLED") {
    const value = validReportAmount(row.coin_units_per_coin === HUNDREDTH_COIN_UNIT
      ? row.payout_amount
      : (row.precise_income ? row.precise_income.posted_income : reportPayoutValue(row)))
    return value === null
      ? "收益待核对"
      : value === 0
        ? "已结算（收益为 0）"
        : "已入账（可能冻结）"
  }
  return "收益待核对"
}
