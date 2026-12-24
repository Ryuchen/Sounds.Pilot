import { formatPilotCoin, formatRmbFen, HUNDREDTH_COIN_UNIT } from "@pilot/shared"

export const storeCardStatuses = {
  ACTIVE: "已激活",
  FROZEN: "已冻结",
  CLOSED: "已退卡",
} as const

export const storeCardPaymentKinds = {
  OPENING: "开卡购买",
  RENEWAL: "续充",
} as const

export type StoreCardStatus = keyof typeof storeCardStatuses
export type StoreCardPaymentKind = keyof typeof storeCardPaymentKinds

export type StoreCard = {
  card_id: number
  status: StoreCardStatus
  balance: number
  coin_units_per_coin: typeof HUNDREDTH_COIN_UNIT
  consumed_amount: number | null
  refunded_amount: number | null
}

export type StoreCardDetail = StoreCard & {
  opening_terms: { tier_id: number; tier_version: number; price_rate: number; eligible_service_ids: number[] }
  received_fen: number | null
  payment_verification_status: string
  payments: { kind: StoreCardPaymentKind; received_fen: number | null }[]
}

export type StoreCardAmounts = {
  balance: unknown
  consumed_amount: unknown
  refunded_amount: unknown
  coin_units_per_coin: unknown
}

const pending = "待核"

function validAmount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

export function storeCardCoinAmount(value: unknown, units: unknown, unit: string): string {
  return units === HUNDREDTH_COIN_UNIT && validAmount(value)
    ? `${formatPilotCoin(value, HUNDREDTH_COIN_UNIT)} ${unit}`
    : pending
}

export function storeCardAmountRows(card: StoreCardAmounts, unit: string) {
  return [
    { label: "当前余额", value: storeCardCoinAmount(card.balance, card.coin_units_per_coin, unit) },
    { label: "已消费", value: storeCardCoinAmount(card.consumed_amount, card.coin_units_per_coin, unit) },
    { label: "已退回原卡", value: storeCardCoinAmount(card.refunded_amount, card.coin_units_per_coin, unit) },
  ]
}

export function storeCardCashAmount(fen: unknown): string {
  return validAmount(fen) ? `¥${formatRmbFen(fen)}` : pending
}

export function storeCardTotalCash(fen: unknown, verificationStatus: unknown): string {
  return verificationStatus === "VERIFIED" ? storeCardCashAmount(fen) : pending
}

function isStoreCardStatus(value: unknown): value is StoreCardStatus {
  return typeof value === "string" && Object.hasOwn(storeCardStatuses, value)
}

export function storeCardStatus(value: unknown): string {
  return isStoreCardStatus(value) ? storeCardStatuses[value] : "状态待核"
}

function isStoreCardPaymentKind(value: unknown): value is StoreCardPaymentKind {
  return typeof value === "string" && Object.hasOwn(storeCardPaymentKinds, value)
}

export function storeCardPaymentKind(value: unknown): string {
  return isStoreCardPaymentKind(value) ? storeCardPaymentKinds[value] : "付款"
}
