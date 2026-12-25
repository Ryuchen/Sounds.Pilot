import assert from "node:assert/strict"
import test from "node:test"
import type { SessionUser } from "@pilot/shared"
import {
  normalizeStoreCardPerkTemplates,
  parseStoreCardPerk,
  parseStoreCardPerkList,
  parseStoreCardTier,
  parseStoreCardTierList,
} from "@pilot/shared"
import {
  buildPerkExtendPayload,
  buildPerkRedeemPayload,
  canEditStoreCardTiers,
  canFulfillStoreCardPerks,
  canReadStoreCardTiers,
  canUseStoreCardPerksPage,
  defaultPerkTemplateFormRow,
  perkTemplatesToFormRows,
  serviceIdsToText,
  validatePerkTemplateFormRows,
} from "./store-card-perks.ts"

void test("template form rows normalize defaults and reject duplicate keys or fractional days", () => {
  const row = { ...defaultPerkTemplateFormRow(), title: "开业赠礼" }
  const ok = validatePerkTemplateFormRows([row])
  assert.equal(ok.ok, true)
  if (ok.ok) {
    assert.deepEqual(ok.items, [{
      key: "gift-1", kind: "GIFT", title: "开业赠礼", quantity: 1, claim_window_days: 180, service_id: null,
    }])
    assert.equal(perkTemplatesToFormRows(ok.items).at(0)?.claim_window_days, "180")
  }
  const duplicate = validatePerkTemplateFormRows([row, { ...row, title: "重复编码" }])
  assert.equal(duplicate.ok, false)
  const badDays = validatePerkTemplateFormRows([{ ...row, claim_window_days: "18.5" }])
  assert.equal(badDays.ok, false)
  const service = validatePerkTemplateFormRows([{ ...row, service_id: "12" }])
  assert.equal(service.ok, true)
  if (service.ok) assert.equal(service.items.at(0)?.service_id, 12)

  const raw = normalizeStoreCardPerkTemplates([{ key: "res-1", kind: "RESERVATION", title: "预约名额", quantity: 2 }])
  assert.equal(raw.ok, true)
  if (raw.ok) assert.equal(raw.items.at(0)?.claim_window_days, 180)
})

void test("parsers validate perk and tier shapes strictly", () => {
  const perk = {
    id: 5, card_id: 9, key: "comp-2", kind: "COMPANION", title: "赠陪名额", service_id: null,
    total_quantity: 3, claimed_quantity: 2, redeemed_quantity: 1, claim_window_days: 90,
    available_at: "2026-12-25T00:00:00Z", notified_at: "2026-12-25T00:00:01Z", expires_at: "2027-03-25T00:00:01Z",
    status: "AVAILABLE", version: 3,
  }
  assert.equal(parseStoreCardPerk(perk).claimed_quantity, 2)
  assert.equal(parseStoreCardPerkList([perk]).length, 1)
  assert.throws(() => parseStoreCardPerk({ ...perk, redeemed_quantity: 5 }), /无效/)
  assert.throws(() => parseStoreCardPerkList({ results: [] }))

  const tier = {
    id: 1, name: "启航卡", version: 2, opening_fen: 300000, minimum_renewal_fen: 30000,
    principal_ceiling_fen: 10000000, price_rate: 99, eligible_service_ids: [11], promised_perks: [],
    enabled: true, review: "APPROVED",
  }
  assert.equal(parseStoreCardTier(tier).promised_perks.length, 0)
  assert.equal(parseStoreCardTierList({ results: [tier] }).at(0)?.price_rate, 99)
  assert.throws(() => parseStoreCardTier({ ...tier, price_rate: "99" }))
})

void test("permissions follow dictionary edit, perk fulfillment and bank roles", () => {
  const editor = { permissions: ["dictionary:edit"] } as unknown as SessionUser
  assert.equal(canEditStoreCardTiers(editor), true)
  assert.equal(canReadStoreCardTiers(editor), true)
  assert.equal(canFulfillStoreCardPerks(editor), false)
  assert.equal(canUseStoreCardPerksPage(editor), true)

  const fulfiller = { permissions: ["engagement:fulfill"] } as unknown as SessionUser
  assert.equal(canEditStoreCardTiers(fulfiller), false)
  assert.equal(canReadStoreCardTiers(fulfiller), true)
  assert.equal(canFulfillStoreCardPerks(fulfiller), true)

  const viewer = { permissions: ["wallet:view"] } as unknown as SessionUser
  assert.equal(canUseStoreCardPerksPage(viewer), false)
  assert.equal(serviceIdsToText([3, 1]), "3, 1")
})

void test("redeem and extend payloads enforce quantities, notes and request ids", () => {
  const redeem = buildPerkRedeemPayload({
    quantityText: "1", pendingQuantity: 2, expectedVersion: 3, clientRequestId: "redeem-req-001", note: "现场核对交付",
  })
  assert.equal(redeem.ok, true)
  const over = buildPerkRedeemPayload({
    quantityText: "3", pendingQuantity: 2, expectedVersion: 3, clientRequestId: "redeem-req-001", note: "现场核对交付",
  })
  assert.equal(over.ok, false)
  const shortNote = buildPerkRedeemPayload({
    quantityText: "1", pendingQuantity: 2, expectedVersion: 3, clientRequestId: "redeem-req-001", note: "短",
  })
  assert.equal(shortNote.ok, false)

  const extend = buildPerkExtendPayload({
    daysText: "30", reasonSource: "PLATFORM", reason: "平台通知异常顺延", expectedVersion: 2, clientRequestId: "extend-req-001",
  })
  assert.equal(extend.ok, true)
  const badSource = buildPerkExtendPayload({
    daysText: "30", reasonSource: "OTHER", reason: "平台通知异常顺延", expectedVersion: 2, clientRequestId: "extend-req-001",
  })
  assert.equal(badSource.ok, false)
})
