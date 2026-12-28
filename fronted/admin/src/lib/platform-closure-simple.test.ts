import assert from "node:assert/strict"
import test from "node:test"
import {
  buildConfirmCardBody,
  buildConfirmRefundBody,
  buildStartClosureBody,
  canStartClosure,
  canWithdrawClosure,
  isUncertainClosureWriteError,
  parseCardRefundPage,
  parseClosureChecklist,
  parseClosureState,
  parseStoredPendingRetry,
  parseRefundPage,
  refundStatusLabel,
} from "./platform-closure-simple.ts"

void test("closure state parser accepts new lifecycle states and rejects malformed payloads", () => {
  const pending = parseClosureState({ status: "SETTLEMENT_PENDING", new_activity_allowed: false, store_status: "ACTIVE", notice: { reason: "经营调整" } })
  assert.equal(pending.status, "SETTLEMENT_PENDING")
  assert.equal(pending.reason, "经营调整")
  assert.equal(canStartClosure(pending, true), false)
  assert.equal(canWithdrawClosure(pending, true), true)

  const finalized = parseClosureState({ status: "FINALIZED", new_activity_allowed: false, store_status: "DISABLED", finalized_at: "2026-12-28T00:00:00Z" })
  assert.equal(finalized.finalizedAt, "2026-12-28T00:00:00Z")
  assert.equal(canWithdrawClosure(finalized, true), false)

  const fresh = { status: "NOT_STARTED", new_activity_allowed: true, store_status: "ACTIVE" }
  assert.equal(canStartClosure(parseClosureState(fresh), true), true)
  assert.equal(canStartClosure(parseClosureState(fresh), false), false)
  assert.throws(() => parseClosureState({ status: "SETTLEMENT_PENDING" }))
})

void test("checklist parser preserves grouped blockers and non-cash summary", () => {
  const parsed = parseClosureChecklist({
    status: "BLOCKED", can_finalize: false, total_blockers: 3,
    items: [{ code: "PRINCIPAL_REFUNDS", label: "老板本金未退", count: 3, blocking_codes: ["READY_TO_PREPARE"] }],
    noncash: { accounts_with_gift_or_compensation: 2, accounts_with_points: 1, undisposed_grants: 4, pending_accounts: 2 },
  })
  assert.equal(parsed.canFinalize, false)
  assert.equal(parsed.items[0]?.blockingCodes[0], "READY_TO_PREPARE")
  assert.equal(parsed.noncash.undisposedGrants, 4)
})

void test("refund and card list parsers and offline bodies omit amount override", () => {
  const page = parseRefundPage({
    total: 1,
    summary: { counts: { READY_TO_PREPARE: 1, FROZEN: 0 } },
    list: [{ account_id: 9, business_cycle: 1, account_label: "老板甲", status: "READY_TO_PREPARE", wallet_units: 1000, principal_units: 1000, gift_units: 0, refund_fen: 1000, paid_fen: 0 }],
  })
  assert.equal(page.list[0]?.refundFen, 1000)
  assert.deepEqual(buildConfirmRefundBody(9, " BANK-1 ", "req-1", 1000, 2), { account_id: 9, external_reference: "BANK-1", client_request_id: "req-1", amount_fen: 1000, business_cycle: 2 })
  assert.deepEqual(buildConfirmRefundBody(9, "", "req-tail", 0), { account_id: 9, client_request_id: "req-tail", amount_fen: 0 })
  assert.deepEqual(buildConfirmCardBody(3, " CARD-1 ", "req-2", 500), { card_id: 3, external_reference: "CARD-1", client_request_id: "req-2", amount_fen: 500 })
  assert.deepEqual(buildStartClosureBody("OTHER", " 关店 ", 0, "req-3"), { reason_category: "OTHER", reason: "关店", client_request_id: "req-3", notice_days: 0 })
  assert.equal(refundStatusLabel("FROZEN"), "退款冻结中")

  const cards = parseCardRefundPage({
    total: 1, summary: { cards_with_principal: 1, remaining_principal_hundredths: 5000, remaining_refund_fen: 500 },
    list: [{ card_id: 3, boss_id: 9, boss_label: "老板甲", product_name: "金卡", card_status: "ACTIVE", principal_hundredths: 5000, refund_fen: 500, status: "READY_TO_REFUND", case_id: null }],
  })
  assert.equal(cards.summary.remainingRefundFen, 500)
})

void test("uncertain write errors include network/5xx and exclude 4xx business rejections", () => {
  assert.equal(isUncertainClosureWriteError(new Error("network")), true)
  assert.equal(isUncertainClosureWriteError({ status: 503 }), true)
  assert.equal(isUncertainClosureWriteError({ status: 409 }), false)
  assert.equal(isUncertainClosureWriteError({ status: 400 }), false)
})

void test("withdrawn notice cannot be restarted and stored pending retry is validated", () => {
  const withdrawn = parseClosureState({ status: "WITHDRAWN", new_activity_allowed: true, store_status: "ACTIVE" })
  assert.equal(canStartClosure(withdrawn, true), false)
  const good = JSON.stringify({ label: "发起停业", path: "store-management/1/closure", body: { client_request_id: "r-1" } })
  assert.equal(parseStoredPendingRetry(good)?.body.client_request_id, "r-1")
  assert.equal(parseStoredPendingRetry(null), null)
  assert.equal(parseStoredPendingRetry('{"label":"x","path":"other","body":{}}'), null)
  assert.equal(parseStoredPendingRetry('not-json'), null)
})
