import { HUNDREDTH_COIN_UNIT, TRIAL_ORDER_PATHS, TRIAL_WALLET_PATHS } from "@pilot/shared"
import { api, queryUrl, readIntent, type Intent, type Row } from "./ui"

export type { Intent } from "./ui"

export const createOrderPath = TRIAL_ORDER_PATHS.create

export function checkoutReceiptMatches(original: Intent, result: Row | null | undefined) {
  if (!Number.isSafeInteger(result?.id) || Number(result?.id) <= 0) return false
  if (original.payload.coin_units_per_coin !== HUNDREDTH_COIN_UNIT) return true
  const payment = result?.payment
  return payment?.coin_units_per_coin === HUNDREDTH_COIN_UNIT && payment.amount === original.payload.expected_amount &&
    Number.isSafeInteger(payment.transaction_id) && payment.transaction_id > 0
}

export async function resolveCheckoutRequest(intent: Intent): Promise<number | null> {
  const result = await api.post<any>(`${createOrderPath}resolve/`, {
    client_request_id: intent.id,
    payload: { ...intent.payload, client_request_id: intent.id },
  })
  if (
    result.status === "COMMITTED" &&
    result.fundResult?.code === 0 &&
    checkoutReceiptMatches(intent, result.fundResult.data)
  ) return result.fundResult.data.id
  if (result.status === "SEALED") return null
  throw new Error("结果仍待核对，请保留原凭证并联系客服")
}

export function readSubmittedCheckoutIntent() {
  const intent = readIntent("order")
  return intent?.attempted === true && intent.path === createOrderPath && intent.id ? intent : null
}

export function loadWalletInfo() {
  return api.get(TRIAL_WALLET_PATHS.info)
}

export function loadWalletTransactions(query: { page: number; page_size: number; tx_type?: string }) {
  return api.get(queryUrl(TRIAL_WALLET_PATHS.transactions, query))
}

export const walletTxTypeLabels: Record<string, string> = {
  TOPUP: "充值入账",
  PAY: "订单支付",
  REFUND: "订单退款",
  INCOME: "收入",
  WITHDRAW: "提现",
  DEPOSIT: "押金",
  REWARD: "奖励",
  ADJUST: "账务调整",
  GIFT: "赠送",
}