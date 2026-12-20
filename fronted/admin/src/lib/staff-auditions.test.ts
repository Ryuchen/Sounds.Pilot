import assert from "node:assert/strict"
import test from "node:test"
import {
  matchesStaffAuditionReceipt,
  parseStaffAuditionGroup,
  reviewStaffAudition,
  sameStaffAuditionReview,
  type StaffAuditionDetail,
  type StaffAuditionReceipt,
} from "./staff-auditions.ts"

const confirmation: NonNullable<StaffAuditionDetail["confirmation"]> = {
  id: 8,
  candidate_id: 3,
  confirmed_at: "2026-12-02T10:00:00Z",
  quote: { amount: 9907, payment_method: "WALLET", coin_units_per_coin: 100 },
}
const reviewed = reviewStaffAudition(confirmation)!

void test("dispatch registration sends the group name and unique local account IDs", () => {
  assert.deepEqual(parseStaffAuditionGroup("  夜班组 ", "12，18\n12、20"), {
    name: "夜班组", member_ids: [12, 18, 20],
  })
  assert.deepEqual(parseStaffAuditionGroup("  夜班组 ", "12"), { name: "夜班组", member_ids: [12] })
})

void test("dispatch registration refuses incomplete or ambiguous input", () => {
  assert.throws(() => parseStaffAuditionGroup(" ", "12"), /组名/)
  assert.throws(() => parseStaffAuditionGroup("a".repeat(81), "12"), /组名/)
  for (const members of ["", "0", "-1", "3.5", "1e2", "PILOT807001", "9007199254740992"]) {
    assert.throws(() => parseStaffAuditionGroup("夜班组", members), /账号 ID/)
  }
  assert.throws(() => parseStaffAuditionGroup("夜班组", Array.from({ length: 51 }, (_, index) => index + 1).join(",")), /50 名/)
})

void test("the reviewed boss confirmation keeps the exact server amount and unit", () => {
  assert.deepEqual(reviewed, { confirmationId: 8, candidateId: 3, amount: 9907, units: 100 })
  const legacy = { ...confirmation, quote: { amount: 1200, payment_method: "WALLET" as const } }
  assert.equal(reviewStaffAudition(legacy)?.units, 10)
  assert.equal(reviewStaffAudition({ ...confirmation, quote: null }), null)
})

void test("a later confirmation or a changed payment amount must be reviewed again", () => {
  assert.equal(sameStaffAuditionReview(reviewed, { ...reviewed }), true)
  assert.equal(sameStaffAuditionReview(reviewed, { ...reviewed, confirmationId: 9 }), false)
  assert.equal(sameStaffAuditionReview(reviewed, { ...reviewed, amount: 9908 }), false)
  assert.equal(sameStaffAuditionReview(reviewed, null), false)
})

void test("exact replay must return the original order and matching payment evidence", () => {
  const receipt: StaffAuditionReceipt = {
    id: 42, status: "EXECUTED", order_id: 7,
    payment: { amount: 9907, coin_units_per_coin: 100, transaction_id: 5 },
  }
  assert.equal(matchesStaffAuditionReceipt(receipt, 42, null, reviewed), true)
  assert.equal(matchesStaffAuditionReceipt(receipt, 42, 7, reviewed), true)
  assert.equal(matchesStaffAuditionReceipt(receipt, 42, 6, reviewed), false)
  assert.equal(matchesStaffAuditionReceipt(receipt, 43, 7, reviewed), false)
  assert.equal(matchesStaffAuditionReceipt({ ...receipt, payment: undefined }, 42, 7, reviewed), false)
  assert.equal(matchesStaffAuditionReceipt({
    ...receipt, payment: { ...receipt.payment!, coin_units_per_coin: 10 },
  }, 42, 7, reviewed), false)
  assert.equal(matchesStaffAuditionReceipt({ ...receipt, payment: undefined }, 42, 7, { ...reviewed, units: 10 }), true)
})
