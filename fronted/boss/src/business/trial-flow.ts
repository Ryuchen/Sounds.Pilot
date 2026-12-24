import { HUNDREDTH_COIN_UNIT, TRIAL_ORDER_PATHS, TRIAL_WALLET_PATHS } from "@pilot/shared"
import { api, queryUrl, readIntent, type Intent } from "./ui"
import {
  checkoutIntentMatchesPath,
  checkoutResolvePath,
  STORE_CARD_CREATE_PATH,
  storeCardReceiptMatches,
} from "./store-card-checkout"

export type { Intent } from "./ui"

export const createOrderPath = TRIAL_ORDER_PATHS.create
export { STORE_CARD_CREATE_PATH }

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function positiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

function sameValue(left: unknown, right: unknown): boolean {
  if (left === right) return true
  if (Array.isArray(left) || Array.isArray(right))
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((value, index) => sameValue(value, right[index]))
    )
  if (!isRecord(left) || !isRecord(right)) return false
  const leftKeys = Object.keys(left)
  return (
    leftKeys.length === Object.keys(right).length &&
    leftKeys.every((key) => Object.hasOwn(right, key) && sameValue(left[key], right[key]))
  )
}

export function checkoutReceiptMatches(original: Intent, result: unknown) {
  if (!checkoutIntentMatchesPath(original.path, original.id, original.payload)) return false
  if (!isRecord(result) || !positiveInt(result.id)) return false
  if (original.path === STORE_CARD_CREATE_PATH)
    return storeCardReceiptMatches(original.payload, result)
  if (original.payload.coin_units_per_coin !== HUNDREDTH_COIN_UNIT) return true
  const payment = result.payment
  return (
    isRecord(payment) &&
    payment.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
    payment.amount === original.payload.expected_amount &&
    positiveInt(payment.transaction_id)
  )
}

export async function resolveCheckoutRequest(intent: Intent): Promise<number | null> {
  if (!checkoutIntentMatchesPath(intent.path, intent.id, intent.payload))
    throw new Error("原请求凭证不完整，请保留原请求并联系客服")
  const resolvePath = checkoutResolvePath(intent.path)
  if (!resolvePath) throw new Error("原请求凭证不完整，请保留原请求并联系客服")
  const stored = readIntent("order")
  if (
    !stored ||
    stored.blocked === true ||
    stored.attempted !== true ||
    intent.attempted !== true ||
    stored.id !== intent.id ||
    stored.path !== intent.path ||
    !checkoutIntentMatchesPath(stored.path, stored.id, stored.payload) ||
    !sameValue(stored.payload, intent.payload)
  )
    throw new Error("原请求记录已变化，请保留原请求并重新核对")
  const result = await api.post<unknown>(resolvePath, {
    client_request_id: intent.id,
    payload: { ...intent.payload, client_request_id: intent.id },
  })
  if (!isRecord(result)) throw new Error("结果仍待核对，请保留原凭证并联系客服")
  if (result.status === "SEALED") return null
  if (result.status !== "COMMITTED") throw new Error("结果仍待核对，请保留原凭证并联系客服")
  const fundResult = result.fundResult
  if (!isRecord(fundResult) || fundResult.code !== 0)
    throw new Error("结果仍待核对，请保留原凭证并联系客服")
  const data = fundResult.data
  if (!isRecord(data) || !checkoutReceiptMatches(intent, data))
    throw new Error("结果仍待核对，请保留原凭证并联系客服")
  const receiptId = data.id
  if (!positiveInt(receiptId)) throw new Error("结果仍待核对，请保留原凭证并联系客服")
  return receiptId
}

export function readSubmittedCheckoutIntent() {
  const intent = readIntent("order")
  return intent?.attempted === true &&
    !intent.blocked &&
    checkoutIntentMatchesPath(intent.path, intent.id, intent.payload)
    ? intent
    : null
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
