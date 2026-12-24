import { coinUnit } from "@pilot/shared"
import { money, type Row } from "../ui"

export const lotteryMotionKey = "pilot:boss:web:lottery-simple-motion"

export function balanceAwardText(claim: Row) {
  if (claim.kind_snapshot !== "BALANCE") return null
  return typeof claim.balance_amount === "number"
    ? `已入账 ${money(claim.balance_amount, claim.coin_units_per_coin)} ${coinUnit()}`
    : "到账待核对"
}

export const rewardTerms = (row: Row) => ({
  name: row.name,
  kind: row.kind,
  description: row.description || "",
  balance_amount: row.balance_amount || 0,
  point_value: row.point_value || 0,
  duration_days: row.duration_days || 0,
  duration_months: row.duration_months || 0,
  highlighted: !!row.highlighted,
  service_id: row.service || null,
})
