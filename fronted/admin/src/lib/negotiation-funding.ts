import { COIN_UNIT, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/money"

type ProviderFunding = {account_id: number; pending_income_units: number; wallet_units: number; deposit_units: number; shortfall_units: number}
export type FundingPreview = {
  providers: ProviderFunding[]; book_amounts_sufficient: boolean; executable?: boolean
  execution_check_required?: boolean; read_only_points?: boolean
  refund_coin_units?: number; refund_points_hundredths?: number
}

const nonnegative = (amount: unknown): amount is number => typeof amount === "number" && Number.isSafeInteger(amount) && amount >= 0

function convertAmount(amount: unknown, from: CoinUnitsPerCoin, to: CoinUnitsPerCoin) {
  if (!nonnegative(amount)) return null
  const converted = from === to ? amount : to === HUNDREDTH_COIN_UNIT ? amount * 10 : amount / 10
  return nonnegative(converted) ? converted : null
}

export function fundingQuery(amount: number, agreementUnits: CoinUnitsPerCoin, advertised?: unknown) {
  const units = advertised === undefined ? agreementUnits : advertised
  if (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) throw new Error("资金试算单位待核对。")
  const raw = convertAmount(amount, agreementUnits, units)
  if (raw === null) throw new Error("协商金额的原单位待核对。")
  return {refund_units: raw, ...(advertised !== undefined || units === HUNDREDTH_COIN_UNIT ? {coin_units_per_coin: units} : {})}
}

export function matchesFundingPreview(result: Record<string, any> | null, query: ReturnType<typeof fundingQuery>,
  signed?: {terms: Record<string, any>; units: CoinUnitsPerCoin}): result is FundingPreview & Record<string, any> {
  const units = query.coin_units_per_coin ?? COIN_UNIT
  if (!result || result.refund_units !== query.refund_units || (result.coin_units_per_coin ?? COIN_UNIT) !== units ||
      typeof result.book_amounts_sufficient !== "boolean" || !Array.isArray(result.providers) ||
      !result.providers.every(row => row && nonnegative(row.account_id) && row.account_id > 0 &&
        [row.pending_income_units, row.wallet_units, row.deposit_units, row.shortfall_units].every(nonnegative)) ||
      (result.execution_check_required !== undefined && (result.execution_check_required !== true ||
        typeof result.executable !== "boolean"))) return false
  if (!signed) return true
  const coins = convertAmount(signed.terms.refund_coin_units, signed.units, units)
  const terms = signed.terms.provider_terms
  const providers = new Map<number, ProviderFunding>(result.providers.map((row: ProviderFunding) => [row.account_id, row]))
  return result.provider_recovery_display_only !== true && coins !== null && coins === result.refund_coin_units &&
    nonnegative(signed.terms.refund_points_hundredths) && signed.terms.refund_points_hundredths === result.refund_points_hundredths &&
    typeof result.read_only_points === "boolean" && typeof result.executable === "boolean" &&
    result.book_amounts_sufficient === result.providers.every(row => row.shortfall_units === 0) &&
    Array.isArray(terms) && result.providers.length === providers.size && terms.length === providers.size &&
    terms.every(term => {
      const row = providers.get(term?.account_id)
      return row && providers.delete(row.account_id) && row.pending_income_units + row.wallet_units + row.deposit_units + row.shortfall_units ===
        convertAmount(term.burden_units, signed.units, units)
    })
}

export function canExecuteFundingPreview(result: Omit<FundingPreview, "providers"> | null) {
  // Ordinary quotes return executable=false for the quote itself; points quotes carry an execution decision.
  return result?.book_amounts_sufficient === true && result.read_only_points !== true &&
    ((result.execution_check_required !== true && result.read_only_points === undefined) || result.executable === true)
}
