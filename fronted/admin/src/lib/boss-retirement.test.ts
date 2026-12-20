import assert from "node:assert/strict"
import { test } from "node:test"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT, formatPilotCoin } from "@pilot/shared"
import { parseBossRetirementPreview } from "./boss-retirement.ts"

const approved = {
  can_retire: true,
  confirmation_token: "isolated-original-signed-facts",
  coin_units_per_coin: COIN_UNIT,
  facts: {
    account_id: 7, business_cycle: 2, wallet_balance: 0, wallet_frozen: 0, points: -17,
    boss_type_id: null, unused_makeup_cards: { count: 0 }, unused_coupons: [], undelivered_claims: [],
    selected_tags: [], active_tags: [], active_namings: [], blocking_reasons: [],
  },
}

void test("retirement preserves the signed facts and negative points", () => {
  assert.equal(parseBossRetirementPreview(approved, 7), approved)
  assert.throws(() => parseBossRetirementPreview(approved, 8), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, confirmation_token: "" }, 7), /记录不完整/)
})

void test("a displayed zero does not allow retirement with a nonzero hundredth", () => {
  const blocked = {
    ...approved, coin_units_per_coin: HUNDREDTH_COIN_UNIT, can_retire: false,
    facts: { ...approved.facts, wallet_balance: 9, blocking_reasons: ["钱包余额或冻结资金未结清"] },
  }
  const preview = parseBossRetirementPreview(blocked, 7)
  assert.equal(formatPilotCoin(preview.facts.wallet_balance, preview.coin_units_per_coin), "0")
  assert.equal(preview.facts.wallet_balance, 9)
  assert.equal(preview.can_retire, false)
  assert.throws(() => parseBossRetirementPreview({ ...blocked, can_retire: true }, 7), /记录不完整/)
})

void test("missing or contradictory money and entitlement data cannot be confirmed", () => {
  assert.throws(() => parseBossRetirementPreview({ ...approved, coin_units_per_coin: undefined }, 7), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, facts: { ...approved.facts, wallet_frozen: null } }, 7), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, facts: { ...approved.facts, active_tags: [null] } }, 7), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, facts: { ...approved.facts, unused_coupons: [null] } }, 7), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, facts: { ...approved.facts, selected_tags: [null] } }, 7), /记录不完整/)
  assert.throws(() => parseBossRetirementPreview({ ...approved, facts: { ...approved.facts, unused_makeup_cards: { count: -1 } } }, 7), /记录不完整/)
})
