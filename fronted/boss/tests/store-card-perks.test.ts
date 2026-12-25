import assert from "node:assert/strict"
import test from "node:test"
import {
  STORE_CARD_PERK_KIND_LABELS,
  STORE_CARD_PERK_STATUS_LABELS,
  parseStoreCardPerkList,
} from "../../shared/src/store-card-perks.ts"
import {
  canClaimStoreCardPerkItem,
  parseStoreCardClaimQuantity,
  remainingClaimableQuantity,
  storeCardClaimSignature,
} from "../src/business/wallet-store-card-perk-rules.ts"

const perk = {
  id: 1, card_id: 7, key: "comp-1", kind: "COMPANION", title: "赠陪名额", service_id: null,
  total_quantity: 3, claimed_quantity: 1, redeemed_quantity: 0, claim_window_days: 180,
  available_at: "2026-12-25T00:00:00Z", notified_at: null, expires_at: "2027-06-23T00:00:00Z",
  status: "AVAILABLE", version: 2,
}

void test("shared perk parser and labels accept boss wallet response shape", () => {
  const [row] = parseStoreCardPerkList([perk])
  assert.equal(row.key, "comp-1")
  assert.equal(STORE_CARD_PERK_KIND_LABELS[row.kind], "赠陪")
  assert.equal(STORE_CARD_PERK_STATUS_LABELS[row.status], "可申请")
})

void test("claim rules respect remaining quota, status and integer input", () => {
  const [row] = parseStoreCardPerkList([perk])
  assert.equal(canClaimStoreCardPerkItem(row), true)
  assert.equal(remainingClaimableQuantity(row), 2)
  assert.deepEqual(parseStoreCardClaimQuantity("2", row), { ok: true, value: 2 })
  assert.equal(parseStoreCardClaimQuantity("3", row).ok, false)
  assert.equal(parseStoreCardClaimQuantity("1.5", row).ok, false)
  assert.equal(parseStoreCardClaimQuantity("true", row).ok, false)
  assert.equal(canClaimStoreCardPerkItem({ ...row, status: "EXPIRED" }), false)
  assert.equal(storeCardClaimSignature(7, 1, 2), "7:1:2")
})
