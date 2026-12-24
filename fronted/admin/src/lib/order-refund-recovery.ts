export type OrderRefundRecoveryRow = Record<string, unknown>

export type OrderRefundRecoveryView =
  | { kind: "none"; message: string }
  | { kind: "unverified"; message: string }
  | { kind: "rows"; rows: OrderRefundRecoveryRow[] }

export const ORDER_REFUND_RECOVERY_NONE = "本次退款无需追回各方收益。"
export const ORDER_REFUND_RECOVERY_MISSING = "试算未返回收益追回明细，暂无法核对，请重新读取试算。"
export const ORDER_REFUND_RECOVERY_INCOMPLETE = "试算显示存在收益追回或缺口，但未返回明细，暂无法核对，请重新读取试算。"

function isRecoveryRow(value: unknown): value is OrderRefundRecoveryRow {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

export function orderRefundRecoveryView(quote: {
  recoveries?: unknown
  shortfalls?: unknown
  recovery_total?: unknown
}): OrderRefundRecoveryView {
  const recoveries = quote.recoveries
  if (!Array.isArray(recoveries) || !recoveries.every(isRecoveryRow))
    return { kind: "unverified", message: ORDER_REFUND_RECOVERY_MISSING }
  if (recoveries.length > 0)
    return { kind: "rows", rows: recoveries }
  const shortfalls = Array.isArray(quote.shortfalls) ? quote.shortfalls.length : 0
  const recoveryTotal = typeof quote.recovery_total === "number" ? quote.recovery_total : 0
  if (shortfalls > 0 || (Number.isFinite(recoveryTotal) && recoveryTotal > 0))
    return { kind: "unverified", message: ORDER_REFUND_RECOVERY_INCOMPLETE }
  return { kind: "none", message: ORDER_REFUND_RECOVERY_NONE }
}
