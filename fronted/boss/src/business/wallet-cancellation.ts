import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/money"
import type { Row } from "./ui"

export function matchesWalletCancellation(result: Row, orderId: number, requestId: string) {
  const credit = result.wallet_credit
  const units = result.coin_units_per_coin === undefined ? COIN_UNIT : result.coin_units_per_coin
  return result.id === orderId && result.status === "CANCELLED" && result.payment_status === "REFUNDED" &&
    result.client_request_id === requestId && Number.isSafeInteger(result.amount) && result.amount > 0 &&
    (units === COIN_UNIT || units === HUNDREDTH_COIN_UNIT) &&
    (credit?.coin_units_per_coin === COIN_UNIT || credit?.coin_units_per_coin === HUNDREDTH_COIN_UNIT) &&
    Number.isSafeInteger(credit.transaction_id) && credit.transaction_id > 0 &&
    Number.isSafeInteger(credit.amount) && credit.amount > 0 &&
    BigInt(result.amount) * BigInt(credit.coin_units_per_coin) === BigInt(credit.amount) * BigInt(units)
}
