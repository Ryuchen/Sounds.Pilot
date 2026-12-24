import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/money"

export function matchesStaffWalletCancellation(
  order: Record<string, unknown> | null,
  orderId: number,
  payload: Record<string, unknown>,
) {
  if (!order || order.id !== orderId || order.status !== "CANCELLED" ||
      order.payment_status !== "REFUNDED" || order.cancel_reason !== payload.reason) return false

  const units = order.coin_units_per_coin === undefined ? COIN_UNIT : order.coin_units_per_coin
  const refund = order.refund_summary as Record<string, unknown> | null
  if ((units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) ||
      !Number.isSafeInteger(order.amount) || Number(order.amount) <= 0 ||
      !refund || refund.amount !== order.amount ||
      !Number.isSafeInteger(refund.id) || Number(refund.id) <= 0 ||
      !Array.isArray(refund.records) || refund.records.length !== 1) return false

  const original = refund.records[0]
  return original?.id === refund.id && original?.amount === refund.amount &&
    original?.client_request_id === payload.client_request_id
}
