import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/shared"

export const couponAmountFields = ["threshold", "amount", "max_discount"] as const
type CouponFields = Record<string, unknown>

/** 账务单位支持的小数位数：十分位 1 位，百分位 2 位。 */
function coinDecimals(units: number): number {
  return units === HUNDREDTH_COIN_UNIT ? 2 : 1
}

/** 内部账务单位整数 → 店币文本。整除拼接，不经过浮点除法，不截断小数。 */
function coinText(amount: number, units: number): string {
  const whole = Math.floor(amount / units)
  const remainder = amount - whole * units
  if (remainder === 0) return String(whole)
  const fraction = String(remainder).padStart(coinDecimals(units), "0").replace(/0+$/, "")
  return `${whole}.${fraction}`
}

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
    draft[field] = coinText(amount, units)
  }
  return draft
}

export function couponAmountPayload(values: CouponFields, initial: CouponFields, edited: ReadonlySet<string>) {
  const units = initial.coin_units_per_coin
  if (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) throw new Error("请刷新优惠券金额单位")
  const payload: CouponFields = { ...values, coin_units_per_coin: units }
  const direct = values.discount_type === "DIRECT"
  const changedType = values.discount_type !== initial.discount_type
  const allowed = /^\d+(?:\.\d)?$/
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
    if (!allowed.test(displayed)) {
      throw new Error("优惠券金额请填写不小于 0 的数值，最多保留 1 位小数（0.1 店币）")
    }
    const [whole = "0", fraction = ""] = displayed.split(".")
    const amount = Number(whole) * units + Number(fraction || "0") * (units / 10)
    if (!Number.isSafeInteger(amount)) throw new Error("优惠券金额超出系统范围")
    payload[field] = amount
  }
  return payload
}
