import { ApiError, COIN_UNIT, createApiClient, fundRequest, HUNDREDTH_COIN_UNIT, matchesReservationPayment, requestId as sharedRequestId, type CoinUnitsPerCoin } from "@pilot/shared"
import { clearReview, reviewDescriptor, storeReviewKey, trackReview } from "../lib/reviews"
import { matchesStaffWalletCancellation } from "../lib/order-cancellation"

export interface ApiResult<T = unknown> {
  code: number
  msg?: string
  data: T
}
export interface PageResult<T = unknown> {
  list: T[]
  total: number
  page: number
  page_size: number
  coin_units_per_coin?: CoinUnitsPerCoin
}
export interface RequestConfig {
  url: string
  method?: string
  params?: Record<string, unknown>
  data?: unknown
  baseURL?: string
  silent?: boolean
  signal?: AbortSignal
  /** Internal destination for checking this mutation's result in its own list. */
  reviewPath?: string
}
export const adminClient = createApiClient("admin")
export const dispatchPath = "/admin/orders/dispatch/"

function extractClientRequestId(data: unknown): string | undefined {
  if (data instanceof FormData) {
    return String(data.get("client_request_id") || "") || undefined
  }
  if (data && typeof data === "object" && "client_request_id" in data) {
    const value = (data as { client_request_id?: unknown }).client_request_id
    return typeof value === "string" ? value || undefined : value != null ? String(value) : undefined
  }
  return undefined
}

export function isDispatchQuoteConflict(error: unknown) {
  return error instanceof ApiError &&
    ["WALLET_UNIT_CHANGED", "WALLET_PAYMENT_UNAVAILABLE", "PRICE_CHANGED", "SERVICE_CHANGED"].includes(error.errorCode ?? "")
}

/** Preserve the existing console API envelope while sharing session refresh. */
export function request<T = unknown>(config: RequestConfig): Promise<ApiResult<T>> {
  const absolute = config.baseURL && !config.baseURL.endsWith("/admin")
  const path =
    config.url.startsWith("/admin/") ||
    (config.url.startsWith("/orders/") && absolute)
      ? config.url
      : absolute
        ? config.url
        : `/admin${config.url.startsWith("/") ? "" : "/"}${config.url}`
  const run = () =>
    adminClient.requestEnvelope<T>(path, {
      method: config.method || "GET",
      data: config.data,
      query: config.params,
      signal: config.signal,
    })
  const method = (config.method || "GET").toUpperCase()
  const descriptor = !["GET", "HEAD", "OPTIONS"].includes(method)
    ? reviewDescriptor(path, method)
    : null
  return descriptor
    ? trackReview(
        path,
        config.reviewPath ? { ...descriptor, path: config.reviewPath } : descriptor,
        extractClientRequestId(config.data),
        run
      )
    : run()
}
export function reviewedFundRequest<T = unknown>(
  path: string,
  payload: Record<string, unknown>,
  recovery?: "capture" | "resume"
) {
  const descriptor = reviewDescriptor(path)
  const walletId = recovery && Number(path.match(/^\/admin\/wallets\/(\d+)\/adjust\/$/)?.[1])
  const depositProfileId = recovery && Number(path.match(/^\/admin\/escorts\/(\d+)\/deposit-refund\/$/)?.[1])
  const disposeProfileId = Number(path.match(/^\/admin\/escorts\/(\d+)\/dispose\/$/)?.[1])
  const platformTopup = path === "/admin/wallets/platform-topup/"
  const reservationId = recovery && Number(path.match(/^\/(?:admin\/)?orders\/reservations\/(\d+)\/convert\/$/)?.[1])
  const handoffOrderId = recovery && payload.prestart_handoff === true &&
    Number(path.match(/^\/admin\/orders\/(\d+)\/transfer\/$/)?.[1])
  const transferOrderId = recovery && payload.penalty_coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
    Number(path.match(/^\/admin\/orders\/(\d+)\/transfer\/$/)?.[1])
  const cancelOrderId = recovery && Number(path.match(/^\/admin\/orders\/(\d+)\/cancel\/$/)?.[1])
  const run = () => fundRequest<T>("admin", path, payload, recovery ? {
    acceptsResult: data => {
      const receipt = data as Record<string, unknown> | null
      const units = payload.coin_units_per_coin ?? COIN_UNIT
      if (path === dispatchPath) {
        if (!receipt || !Number.isSafeInteger(receipt.id) || Number(receipt.id) <= 0 ||
            receipt.customer !== Number(payload.customer_id) || receipt.service_item !== Number(payload.service_id))
          return false
        if (payload.coin_units_per_coin !== HUNDREDTH_COIN_UNIT)
          return receipt.amount === payload.expected_amount
        const payment = receipt.payment as Record<string, unknown> | null
        return !!payment && payment.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
          payment.amount === payload.expected_amount && Number.isSafeInteger(payment.transaction_id) &&
          Number(payment.transaction_id) > 0
      }
      if (depositProfileId) {
        const originalUnits = payload.coin_units_per_coin === undefined ? COIN_UNIT : payload.coin_units_per_coin
        return !!receipt && (originalUnits === COIN_UNIT || originalUnits === HUNDREDTH_COIN_UNIT) &&
          receipt.profile_id === depositProfileId && receipt.coin_units_per_coin === originalUnits &&
          Number.isSafeInteger(payload.amount) && Number(payload.amount) > 0 && receipt.refunded_amount === payload.amount &&
          Number.isSafeInteger(receipt.refund_transaction_id) &&
          Number(receipt.refund_transaction_id) > 0
      }
      if (disposeProfileId) {
        const record = receipt?.record as Record<string, unknown> | null
        return !!receipt && !!record && receipt.profile_id === disposeProfileId &&
          receipt.coin_units_per_coin === HUNDREDTH_COIN_UNIT && record.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
          record.amount === payload.amount && record.dispose_type === payload.dispose_type &&
          Number.isSafeInteger(record.transaction_id) && Number(record.transaction_id) > 0 && Number.isSafeInteger(receipt.balance_after)
      }
      if (platformTopup) {
        return !!receipt && (units === COIN_UNIT || units === HUNDREDTH_COIN_UNIT) &&
          receipt.coin_units_per_coin === units && receipt.amount === payload.amount &&
          receipt.reference === payload.reference && Number.isSafeInteger(receipt.wallet_id) && Number(receipt.wallet_id) > 0 &&
          Number.isSafeInteger(receipt.transaction_id) && Number(receipt.transaction_id) > 0 && Number.isSafeInteger(receipt.balance)
      }
      if (reservationId) return matchesReservationPayment(receipt, reservationId, payload)
      if (cancelOrderId) return matchesStaffWalletCancellation(receipt, cancelOrderId, payload)
      if (transferOrderId) {
        const moves = Array.isArray(payload.transfers) ? payload.transfers : []
        if (receipt?.id !== transferOrderId || !moves.length) return false
        const penalized = moves.filter(move => move.penalty_amount > 0)
        const native = receipt.native_transfer_receipt as Record<string, unknown> | null
        const penalty = receipt.transfer_penalty_receipt as Record<string, unknown> | null
        const positiveId = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value) && value > 0
        if (native != null || payload.native_wallet_transfer === true || !penalized.length) {
          if (!native || moves.length !== 1 || native.order_id !== transferOrderId ||
              native.client_request_id !== payload.client_request_id ||
              ![native.transfer_log_id, native.operator_cycle, native.event_id].every(positiveId)) return false
        }
        if (!penalized.length) return penalty == null
        const penalties = penalty?.penalties
        return penalty?.order_id === transferOrderId && penalty.client_request_id === payload.client_request_id &&
          penalty.coin_units_per_coin === HUNDREDTH_COIN_UNIT && positiveId(penalty.transfer_log_id) &&
          (native == null || (native.transfer_log_id === penalty.transfer_log_id && native.operator_cycle === penalty.operator_cycle)) &&
          Array.isArray(penalties) && penalties.length === penalized.length &&
          penalized.every((move, index) => {
            const line = penalties[index]
            return !!line && line.account_id === move.old_provider_id && line.new_account_id === move.new_provider_id &&
              line.amount === move.penalty_amount && [line.seat_event_id, line.dispose_id, line.transaction_id].every(positiveId)
          })
      }
      if (handoffOrderId) {
        const handoff = receipt?.prestart_handoff_receipt as Record<string, unknown> | null
        const move = Array.isArray(payload.transfers) && payload.transfers.length === 1 ? payload.transfers[0] : null
        return receipt?.id === handoffOrderId && !!handoff && !!move && handoff.order_id === handoffOrderId &&
          handoff.client_request_id === payload.client_request_id && handoff.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
          handoff.old_provider_account_id === move.old_provider_id && handoff.new_provider_account_id === move.new_provider_id &&
          Number.isSafeInteger(handoff.id) && Number(handoff.id) > 0 &&
          Number.isSafeInteger(handoff.payment_id) && Number(handoff.payment_id) > 0
      }
      return !!receipt && !!walletId && (units === COIN_UNIT || units === HUNDREDTH_COIN_UNIT) &&
        receipt.id === walletId && receipt.coin_units_per_coin === units && Number.isSafeInteger(receipt.balance) &&
        Number.isSafeInteger(receipt.transaction_id) && Number(receipt.transaction_id) > 0
    },
  } : {})
  if (!descriptor) return run()
  const requestId = payload.client_request_id ? String(payload.client_request_id) : undefined
  const reviewed = trackReview(path, descriptor, requestId, run,
    recovery ? { originalPayload: payload, resume: recovery === "resume", blockLegacy: !!walletId || !!depositProfileId || platformTopup } : undefined)
  const resolvesKnownRefusal = disposeProfileId ||
    (recovery && (path === dispatchPath || walletId || depositProfileId || platformTopup || reservationId || handoffOrderId || transferOrderId || cancelOrderId))
  if (!resolvesKnownRefusal || !requestId) return reviewed
  return reviewed.catch(error => {
    const refused = path === dispatchPath || reservationId ? isDispatchQuoteConflict(error) :
      error instanceof ApiError && (transferOrderId ? ["WALLET_UNIT_CHANGED", "TRANSFER_PENALTY_REFUSED",
        "SERVICE_TRANSFER_REFUSED", "SERVICE_TRANSFER_STATE_CHANGED"].includes(error.errorCode ?? "") :
        cancelOrderId ? error.errorCode === "CANCEL_STATE_CHANGED" :
        handoffOrderId ? error.errorCode === "PRESTART_HANDOFF_STATE_CHANGED" : disposeProfileId
        ? error.errorCode === "WALLET_UNIT_CHANGED" || error.errorCode === "DISPOSE_REFUSED"
        : walletId ? error.errorCode === "WALLET_COIN_UNITS_CHANGED"
        : platformTopup ? error.errorCode === "WALLET_UNIT_CHANGED" : error.errorCode === "DEPOSIT_REFUND_REFUSED")
    if (refused) clearReview(recovery ? storeReviewKey(path) : path, requestId)
    throw error
  })
}
export function errorMessage(error: unknown): string {
  const value = error as {
    msg?: string
    message?: string
    data?: { msg?: string }
    response?: { data?: { msg?: string } }
  }
  return (
    value?.response?.data?.msg ||
    value?.data?.msg ||
    value?.msg ||
    value?.message ||
    "请求未完成，请检查网络后重试。"
  )
}
export const requestId = (prefix = "admin") => sharedRequestId(prefix, "_")
export default adminClient
