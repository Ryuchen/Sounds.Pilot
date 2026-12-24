import { ApiError, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import { adminClient, request } from "../api/request"
import { clearReview, pendingReviews, reviewDescriptor, storeReviewKey, trackReview } from "./reviews"

type MixedRefund = {
  path: string
  order_id: number
  client_request_id: string
  plan_token: string
  reason: string
  wallet_credit_amount: number
  coin_units_per_coin: 100
  refund_amount?: number
  points_hundredths?: number
}

export function giftWalletRefundQuote(quote: Record<string, any> | null, isGift: boolean) {
  const proof = quote?.gift_wallet_refund
  if (proof === undefined || quote === null) return null
  if (!isGift || quote.coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
      !Number.isSafeInteger(quote.refund_amount) || quote.refund_amount <= 0 ||
      typeof proof?.full_refund_only !== "boolean" || (proof.full_refund_only && quote.full_refund !== true) ||
      (proof.aftersale_id !== null && (!Number.isSafeInteger(proof.aftersale_id) || proof.aftersale_id <= 0)))
    throw new Error("礼物退款试算金额或售后凭证待核对。")
  return { amount: quote.refund_amount, fullRefundOnly: proof.full_refund_only, aftersaleId: proof.aftersale_id }
}

export function pendingMixedRefund(orderId: number): MixedRefund | null {
  for (const review of pendingReviews()) {
    const value = review.originalPayload as MixedRefund | undefined
    if (value?.order_id !== orderId || value.coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
        typeof value.path !== "string" || review.key !== storeReviewKey(value.path) ||
        (value.path !== `/admin/orders/${orderId}/refund/` && !/^\/admin\/aftersales\/\d+\/refund\/$/.test(value.path)) ||
        value.client_request_id !== review.requestId || !value.client_request_id ||
        typeof value.plan_token !== "string" || typeof value.reason !== "string" ||
        !Number.isSafeInteger(value.wallet_credit_amount) || value.wallet_credit_amount <= 0 ||
        (value.refund_amount !== undefined && value.refund_amount !== value.wallet_credit_amount) ||
        (value.points_hundredths !== undefined && (value.path !== `/admin/orders/${orderId}/refund/` ||
         !Number.isSafeInteger(value.points_hundredths) || value.points_hundredths <= 0))) continue
    return value
  }
  return null
}

export async function reviewedMixedRefund(intent: MixedRefund, resume: boolean) {
  const descriptor = reviewDescriptor(intent.path)
  if (!descriptor) throw new Error("原退款入口待核对。")
  const isCase = intent.path.startsWith("/admin/aftersales/")
  const readOrder = `/orders/${intent.order_id}/`
  const explicitAmount = intent.refund_amount ?? (intent.points_hundredths !== undefined ? intent.wallet_credit_amount : null)
  try {
    await trackReview(intent.path, {...descriptor, path: `/orders?detail=${intent.order_id}`},
      intent.client_request_id, async () => {
        const result = await adminClient.requestEnvelope(intent.path, {method: "POST", data: {
          client_request_id: intent.client_request_id, plan_token: intent.plan_token,
          ...(isCase ? {resolution: intent.reason} : {reason: intent.reason}),
          ...(explicitAmount !== null ? {refund_amount: explicitAmount,
            coin_units_per_coin: HUNDREDTH_COIN_UNIT} : {}),
        }})
        const order = isCase ? (await request<{ id?: number; refund_summary?: { records?: { client_request_id: string; wallet_credit: { coin_units_per_coin: number; amount: number; transaction_id: number } | null; points_return_hundredths?: number | null }[] } }>({url: readOrder})).data : (result.data as { id?: number; refund_summary?: { records?: { client_request_id: string; wallet_credit: { coin_units_per_coin: number; amount: number; transaction_id: number } | null; points_return_hundredths?: number | null }[] } })
        const records: {client_request_id: string; wallet_credit: {
          coin_units_per_coin: number; amount: number; transaction_id: number
        } | null; points_return_hundredths?: number | null}[] = order?.refund_summary?.records || []
        const record = records?.find(row => row.client_request_id === intent.client_request_id)
        const credit = record?.wallet_credit
        if (order?.id !== intent.order_id || credit?.coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
            credit.amount !== intent.wallet_credit_amount || !Number.isSafeInteger(credit.transaction_id) ||
            credit.transaction_id <= 0 || (intent.points_hundredths !== undefined &&
              record?.points_return_hundredths !== intent.points_hundredths))
          throw new Error("退款入账回执待核对，请保留原操作。")
      }, {originalPayload: intent, resume})
  } catch (error) {
    if (error instanceof ApiError && error.errorCode === "REFUND_PLAN_CHANGED")
      clearReview(storeReviewKey(intent.path), intent.client_request_id)
    throw error
  }
}
