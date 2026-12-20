import { LEGACY_AMOUNT_LIMIT } from "@pilot/money"
import { COIN_UNIT, formatMoney, formatDateTime, parseCoinAmount, parseRmbFen, toCoin, toRawAmount, type CoinUnitsPerCoin } from "@pilot/shared"
export const amountToPilotCoin = formatMoney
export const amountToCoinNumber = toCoin
export const pilotCoinToAmount = toRawAmount
export { formatDateTime }
export function parseRuleCoinAmount(value: number | string, units: CoinUnitsPerCoin) {
  const text = String(value).trim()
  const validZero = units === COIN_UNIT ? /^0(?:\.0)?$/ : /^0(?:\.0{1,2})?$/
  const amount = parseCoinAmount(text, units)
  const limit = LEGACY_AMOUNT_LIMIT * (units / COIN_UNIT)
  return (amount > 0 || validZero.test(text)) && amount <= limit ? amount : undefined
}
export function parseDepositTarget(value: string, units: CoinUnitsPerCoin) {
  const fen = parseRmbFen(value.trim())
  return fen > 0 && fen <= LEGACY_AMOUNT_LIMIT ? fen * (units / COIN_UNIT) : undefined
}
export const numberText = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value)
    ? value.toLocaleString("zh-CN")
    : "—"

export interface IdentityLike {
  id?: string | number | null
  nickname?: string | null
  username?: string | null
  name?: string | null
}

export interface ProviderNameLike {
  nickname?: string | null
  provider_name?: string | null
  provider_nickname?: string | null
  provider?: {
    nickname?: string | null
    username?: string | null
  } | null
}

export interface OrderProvidersLike {
  providers?: ProviderNameLike[] | null
  order_providers?: ProviderNameLike[] | null
  provider_name?: string | null
  provider_nickname?: string | null
}

export const identity = (value: IdentityLike | null | undefined): string =>
  value?.nickname ||
  value?.username ||
  value?.name ||
  (value?.id ? `#${value.id}` : "—")

export const providerNames = (order: OrderProvidersLike | null | undefined): string =>
  (order?.providers || order?.order_providers || [])
    .map(
      (person) =>
        person.nickname ||
        person.provider_name ||
        person.provider_nickname ||
        person.provider?.nickname ||
        person.provider?.username
    )
    .filter(Boolean)
    .join(" / ") ||
  order?.provider_name ||
  order?.provider_nickname ||
  "待安排"
