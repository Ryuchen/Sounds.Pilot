import { COIN_UNIT, HUNDREDTH_COIN_UNIT, parseCoinAmount, type CoinUnitsPerCoin } from "@pilot/shared"

export function segmentRefundPreviewUnits(data: unknown): CoinUnitsPerCoin | null {
  const route = (data as {segment_refund_preview?: {kind?: unknown; coin_units_per_coin?: unknown}} | null)?.segment_refund_preview
  const units = route?.coin_units_per_coin
  return route?.kind === "ORDINARY" && (units === COIN_UNIT || units === HUNDREDTH_COIN_UNIT) ? units : null
}

export function segmentRefundPreviewBody(amount: string, units: CoinUnitsPerCoin, affected?: number[]) {
  const raw = /^\d+$/.test(amount.trim()) ? parseCoinAmount(amount, units) : 0
  if (raw <= 0) throw new Error("请输入有效的正数整数店币。")
  return {refund_amount: raw, coin_units_per_coin: units,
    ...(affected ? {affected_provider_account_ids: affected} : {})}
}

export function matchesSegmentRefundPreview(quote: Record<string, unknown> | null, orderId: number,
  body: ReturnType<typeof segmentRefundPreviewBody>) {
  if (!quote || quote.order_id !== orderId || quote.refund_amount !== body.refund_amount || quote.executable !== false ||
      (quote.coin_units_per_coin ?? COIN_UNIT) !== body.coin_units_per_coin ||
      !Array.isArray(quote.candidates) || !Array.isArray(quote.scope) || !quote.scope.length ||
      !Array.isArray(quote.burdens) || !Array.isArray(quote.payment_sources) || typeof quote.scope_locked !== "boolean") return false
  const scope = quote.scope
  const requested = body.affected_provider_account_ids
  return !requested || (scope.length === requested.length && requested.every(id => scope.includes(id)))
}
