import { HUNDREDTH_COIN_UNIT } from "@pilot/money"

const positiveInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0

type NativeRefundAmounts = {refund_coin_units: number; refund_points_hundredths: number}
export type NegotiationIntent = {
  proposal_id: number; client_request_id: string; refund_units?: number; coin_units_per_coin?: number
  points_only_hundredths?: number; native_points_refund?: NativeRefundAmounts
}

export function nativeRefundAmounts(value: unknown, equivalent: unknown): NativeRefundAmounts | null {
  const {refund_coin_units: coins, refund_points_hundredths: points} = (value ?? {}) as Partial<NativeRefundAmounts>
  if (!positiveInteger(equivalent) || (coins !== 0 && !positiveInteger(coins)) || coins > equivalent ||
      (points !== 0 && !positiveInteger(points)) || (coins === 0 && points === 0)) return null
  return {refund_coin_units: coins, refund_points_hundredths: points}
}

export function negotiationExecutionPayload(intent: NegotiationIntent, method: "GET" | "POST") {
  const identifiers = {proposal_id: intent.proposal_id, client_request_id: intent.client_request_id}
  return method === "POST" && intent.native_points_refund
    ? {...identifiers, refund_units: intent.refund_units, coin_units_per_coin: intent.coin_units_per_coin}
    : identifiers
}

export const completedNegotiationMarker = (proposalId: number) => `completed:${proposalId}`

export function reserveNegotiationIntent(storage: Pick<Storage, "getItem" | "setItem">, key: string,
  intent: NegotiationIntent, marker?: string | null) {
  if (intent.native_points_refund && marker === completedNegotiationMarker(intent.proposal_id)) return "completed"
  if (storage.getItem(key) !== null) return "pending"
  storage.setItem(key, JSON.stringify(intent))
  return "saved"
}

export function matchesPreciseNegotiationReceipt(
  result: Record<string, unknown> | null,
  intent: NegotiationIntent,
  orderId: number,
): boolean {
  if (!result || intent.coin_units_per_coin !== HUNDREDTH_COIN_UNIT || !positiveInteger(intent.refund_units) ||
      result.status !== "COMPLETED" || result.proposal_id !== intent.proposal_id ||
      result.client_request_id !== intent.client_request_id || result.order_id !== orderId ||
      result.coin_units_per_coin !== intent.coin_units_per_coin || result.refund_units !== intent.refund_units)
    return false
  if (intent.native_points_refund !== undefined) {
    const expected = nativeRefundAmounts(intent.native_points_refund, intent.refund_units)
    if (!expected) return false
    const {refund_coin_units: coins, refund_points_hundredths: points} = expected
    return result.refund_equivalent_units === intent.refund_units && result.refund_coin_units === coins &&
      result.refund_points_hundredths === points && result.wallet_refund_amount === coins &&
      result.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
      (coins ? positiveInteger(result.customer_transaction_id) : result.customer_transaction_id === null) &&
      (points ? positiveInteger(result.points_ledger_id) : result.points_ledger_id === null)
  }
  if (positiveInteger(result.customer_transaction_id)) {
    if (intent.points_only_hundredths) return false
    const pointsFields = ["refund_equivalent_units", "refund_coin_units", "refund_points_hundredths",
      "wallet_refund_amount", "wallet_coin_units_per_coin", "points_ledger_id"]
    if (pointsFields.every(field => result[field] === undefined)) return true
    return positiveInteger(result.refund_coin_units) && result.refund_coin_units <= intent.refund_units &&
      result.wallet_refund_amount === result.refund_coin_units &&
      result.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT && result.refund_equivalent_units === intent.refund_units
  }
  return intent.points_only_hundredths !== 0 && result.customer_transaction_id === null &&
    result.refund_equivalent_units === intent.refund_units &&
    result.refund_coin_units === 0 && result.wallet_refund_amount === 0 &&
    result.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT && positiveInteger(result.points_ledger_id) &&
    positiveInteger(result.refund_points_hundredths) &&
    (intent.points_only_hundredths === undefined || result.refund_points_hundredths === intent.points_only_hundredths)
}
