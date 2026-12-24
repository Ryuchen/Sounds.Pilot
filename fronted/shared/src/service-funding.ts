import { COIN_UNIT, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/money"

export function serviceQuoteUnits(units: unknown): CoinUnitsPerCoin {
  if (units === undefined || units === COIN_UNIT) return COIN_UNIT
  if (units === HUNDREDTH_COIN_UNIT) return HUNDREDTH_COIN_UNIT
  throw new Error("报价的钱包单位待核对，请重新获取报价")
}

export function legacyServiceUnitPrice(amount: unknown, units: unknown): number {
  const factor = serviceQuoteUnits(units) / COIN_UNIT
  if (typeof amount !== "number" || !Number.isSafeInteger(amount) || amount <= 0 || amount % factor)
    throw new Error("商品单价待核对，请重新获取报价")
  return amount / factor
}

export function serviceFundingSelection(gift: string | number, compensation: string | number, units: CoinUnitsPerCoin) {
  const amounts = [gift, compensation].map(value => {
    const text = String(value)
    const coins = Number(text || 0)
    // The API's bound is the same number of whole coins in both denominations.
    if (!/^\d*$/.test(text) || !Number.isSafeInteger(coins) || coins > 214748364)
      throw new Error("赠送与赔付须填写可记账的非负整数店币")
    return coins * units
  })
  return {
    ...(units === HUNDREDTH_COIN_UNIT ? { coin_units_per_coin: units } : {}),
    gift_balance_amount: amounts[0],
    compensation_balance_amount: amounts[1],
  }
}
