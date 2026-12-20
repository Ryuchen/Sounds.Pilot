import { COIN_UNIT, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/shared"

type BossRetirementPreview = {
  can_retire: boolean
  confirmation_token: string
  coin_units_per_coin: CoinUnitsPerCoin
  facts: {
    account_id: number
    business_cycle: number
    wallet_balance: number
    wallet_frozen: number
    points: number
    boss_type_id: number | null
    unused_makeup_cards: { count: number }
    unused_coupons: { id: number; coupon_id: number }[]
    undelivered_claims: { id: number; name_snapshot: string }[]
    selected_tags: string[]
    active_tags: { id: number; title: string }[]
    active_namings: { id: number; title: string }[]
    blocking_reasons: string[]
  }
}

function positiveId(id: number) {
  return Number.isSafeInteger(id) && id > 0
}

export function parseBossRetirementPreview(input: unknown, accountId: number): BossRetirementPreview {
  const data = input as BossRetirementPreview | null
  const facts = data?.facts
  if (!data || !facts || facts.account_id !== accountId || typeof data.can_retire !== "boolean" ||
      typeof data.confirmation_token !== "string" || !data.confirmation_token ||
      ![COIN_UNIT, HUNDREDTH_COIN_UNIT].includes(data.coin_units_per_coin) ||
      !positiveId(facts.business_cycle) || (facts.boss_type_id !== null && !positiveId(facts.boss_type_id)) ||
      ![facts.wallet_balance, facts.wallet_frozen, facts.points, facts.unused_makeup_cards?.count].every(Number.isSafeInteger) ||
      facts.unused_makeup_cards.count < 0 ||
      ![facts.unused_coupons, facts.undelivered_claims, facts.selected_tags, facts.active_tags,
        facts.active_namings, facts.blocking_reasons].every(Array.isArray) ||
      !facts.unused_coupons.every(row => row && positiveId(row.id) && positiveId(row.coupon_id)) ||
      !facts.selected_tags.every(tag => typeof tag === "string") ||
      !facts.undelivered_claims.every(row => row && positiveId(row.id) && typeof row.name_snapshot === "string") ||
      ![...facts.active_tags, ...facts.active_namings].every(row => row && positiveId(row.id) && typeof row.title === "string") ||
      !facts.blocking_reasons.every(reason => typeof reason === "string") ||
      data.can_retire !== (facts.wallet_balance === 0 && facts.wallet_frozen === 0 && facts.blocking_reasons.length === 0)) {
    throw new Error("退店预览记录不完整，请重试")
  }
  return data
}
