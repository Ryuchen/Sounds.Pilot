import assert from "node:assert/strict"
import test from "node:test"
import {
  canOperateStaffAudition,
  isStaffAuditionExpired,
  matchesStaffAuditionReceipt,
  parseStaffAuditionExecutionRequests,
  parseStaffAuditionGroup,
  reviewStaffAudition,
  sameStaffAuditionReview,
  staffAuditionPendingExecution,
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

void test("expiry is enforced at the exact deadline only for unfinished auditions", () => {
  const deadline = "2026-12-02T10:30:00Z"
  const at = Date.parse(deadline)
  for (const status of ["REQUESTED", "OPEN", "CONFIRMED"] as const) {
    assert.equal(isStaffAuditionExpired({ status, expires_at: deadline }, at - 1), false)
    assert.equal(isStaffAuditionExpired({ status, expires_at: deadline }, at), true)
    assert.equal(isStaffAuditionExpired({ status, expires_at: deadline }, at + 1), true)
  }
  for (const status of ["EXECUTED", "CANCELLED", "EXPIRED"] as const) {
    assert.equal(isStaffAuditionExpired({ status, expires_at: deadline }, at + 1), false)
  }
  assert.equal(isStaffAuditionExpired({ status: "OPEN", expires_at: "not-a-date" }, at), false)
})

void test("a changed candidate or payment unit must be reviewed again", () => {
  assert.equal(sameStaffAuditionReview(reviewed, { ...reviewed, candidateId: 4 }), false)
  assert.equal(sameStaffAuditionReview(reviewed, { ...reviewed, units: 10 }), false)
})

void test("only the current receiver in the audition group can operate detail actions", () => {
  const receiver = { can_read: true, claimed_by: 12 }
  assert.equal(canOperateStaffAudition({ group_id: null }, receiver, 12), true)
  assert.equal(canOperateStaffAudition({ group_id: 5, execution_request_id: null }, receiver, 12), true)
  assert.equal(canOperateStaffAudition({ group_id: 5, execution_request_id: "fund-original" }, receiver, "12"), true)
  assert.equal(canOperateStaffAudition({ group_id: 5 }, receiver, 12), false)
  assert.equal(canOperateStaffAudition({ group_id: 5, execution_request_id: "fund-original" }, receiver, 13), false)
  assert.equal(canOperateStaffAudition(
    { group_id: 5, execution_request_id: "fund-original" }, { can_read: false, claimed_by: 12 }, 12,
  ), false)
  assert.equal(canOperateStaffAudition(
    { group_id: 5, execution_request_id: "fund-original" }, { can_read: true, claimed_by: null }, 12,
  ), false)
})

void test("execution recovery keeps the original confirmation and request id", () => {
  const savedRequest = { requestId: "fund-original", payload: { confirmation_id: 8 } }
  assert.deepEqual(parseStaffAuditionExecutionRequests([
    savedRequest,
    { requestId: "fund-extra", payload: { confirmation_id: 8, amount: 1 } },
    { requestId: "fund-wrong-field", payload: { client_request_id: "fund-original" } },
    { requestId: "", payload: { confirmation_id: 8 } },
  ]), [{ requestId: "fund-original", confirmationId: 8 }])

  assert.deepEqual(staffAuditionPendingExecution([savedRequest], reviewed, "CONFIRMED"), {
    request: savedRequest, requestId: "fund-original", replayable: true,
  })
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXECUTED", "fund-original")?.replayable, true)
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXECUTED", "fund-other")?.replayable, false)
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXECUTED", null)?.replayable, false)
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXECUTED")?.replayable, false)
  assert.equal(staffAuditionPendingExecution([savedRequest], { ...reviewed, confirmationId: 9 }, "CONFIRMED"), null)
  assert.equal(staffAuditionPendingExecution([savedRequest], null, "CONFIRMED"), null)
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, undefined), null)
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXPIRED")?.requestId, "fund-original")
  assert.equal(staffAuditionPendingExecution([savedRequest], reviewed, "EXPIRED")?.replayable, false)
  assert.equal(staffAuditionPendingExecution(
    [{ requestId: "fund-extra", payload: { confirmation_id: 8, amount: 1 } }], reviewed, "CONFIRMED",
  ), null)
})
