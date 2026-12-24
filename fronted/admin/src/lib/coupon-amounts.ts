import { COIN_UNIT, HUNDREDTH_COIN_UNIT, toCoin } from "@pilot/shared"

export const couponAmountFields = ["threshold", "amount", "max_discount"] as const
type CouponFields = Record<string, unknown>

export function couponAmountDraft(values: CouponFields, units: unknown) {
  if ((units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) ||
      (values.id != null && (values.coin_units_per_coin ?? COIN_UNIT) !== units)) {
    throw new Error("优惠券金额单位待核对，请刷新列表")
  }
  const draft: CouponFields = { ...values, coin_units_per_coin: units }
  for (const field of couponAmountFields) {
    const amount = values[field]
    if (typeof amount !== "number" || !Number.isSafeInteger(amount) || amount < 0) {
      throw new Error("优惠券金额待核对，请刷新列表")
    }
    draft[field] = Math.floor(toCoin(amount, units))
  }
  return draft
}

export function couponAmountPayload(values: CouponFields, initial: CouponFields, edited: ReadonlySet<string>) {
  const units = initial.coin_units_per_coin
  if (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) throw new Error("请刷新优惠券金额单位")
  const payload: CouponFields = { ...values, coin_units_per_coin: units }
  const direct = values.discount_type === "DIRECT"
  const changedType = values.discount_type !== initial.discount_type
  for (const field of couponAmountFields) {
    if (field === "threshold" && direct && (initial.id == null || changedType)) {
      payload.threshold = 0
      continue
    }
    const displayed = String(values[field] ?? "")
    if (initial.id != null && !edited.has(field) && displayed === String(initial[field])) {
      delete payload[field]
      continue
    }
    if (!/^\d+$/.test(displayed)) throw new Error("优惠券金额请填写不小于 0 的整数店币")
    const amount = Number(displayed) * units
    if (!Number.isSafeInteger(amount)) throw new Error("优惠券金额超出系统范围")
    payload[field] = amount
  }
  return payload
}
