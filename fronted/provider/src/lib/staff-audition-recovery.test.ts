/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  checkStaffAuditionAction,
  classifyStaffAuditionFailure,
  decideStaffAuditionConflict,
  decideStaffAuditionRecovery,
  isStaffAuditionWaiting,
  matchesStaffAuditionResult,
  resolveStaffAuditionStatus,
  type StaffAuditionAction,
  type StaffAuditionCandidate,
  type StaffAuditionCandidateMember,
  type StaffAuditionDetail,
  type StaffAuditionOperation,
} from "../pages/staff-audition-recovery.ts"

const NOW = Date.parse("2026-12-21T00:00:00Z")

function member(
  accountId: number,
  submitted = false,
): StaffAuditionCandidateMember {
  return {
    account_id: accountId,
    nickname: `陪玩${accountId}`,
    recording_submitted: submitted,
  }
}

function candidate(
  overrides: Partial<StaffAuditionCandidate> = {},
): StaffAuditionCandidate {
  return {
    id: 11,
    members: [member(1), member(2)],
    ready: false,
    withdrawn: false,
    ...overrides,
  }
}

function detail(
  overrides: Partial<StaffAuditionDetail> = {},
): StaffAuditionDetail {
  return {
    id: 7,
    status: "OPEN",
    service: { name: "双陪试音", fulfillment_provider_count: 2 },
    expires_at: "2026-12-21T01:00:00Z",
    candidates: [],
    ...overrides,
  }
}

void test("failure classification separates expiry, uncertainty, correction and wrong seat", () => {
  assert.equal(classifyStaffAuditionFailure(new Error("网络中断")), "uncertain")
  assert.equal(classifyStaffAuditionFailure({ status: 0 }), "uncertain")
  assert.equal(classifyStaffAuditionFailure({ status: 200 }), "uncertain")
  assert.equal(classifyStaffAuditionFailure({ status: 503 }), "uncertain")
  assert.equal(
    classifyStaffAuditionFailure({
      status: 409,
      errorCode: "STAFF_AUDITION_EXPIRED",
      message: "委托已超时",
    }),
    "expired",
  )
  assert.equal(
    classifyStaffAuditionFailure(
      { status: 409, message: "陪玩接单名额已满" },
      "apply",
    ),
    "conflict",
  )
  assert.equal(
    classifyStaffAuditionFailure(
      { status: 400, message: "请选择与委托人数相符的队伍" },
      "apply",
    ),
    "correctable",
  )
  assert.equal(
    classifyStaffAuditionFailure(
      { status: 404, message: "队友不存在" },
      "apply",
    ),
    "correctable",
  )
  assert.equal(
    classifyStaffAuditionFailure(
      { status: 404, message: "试音报名不存在" },
      "confirm",
    ),
    "blocked",
  )
  assert.equal(classifyStaffAuditionFailure({ status: 429 }), "retryable")
  assert.equal(classifyStaffAuditionFailure({ status: 403 }), "blocked")
})

void test("action checks keep expiry, stale reads and the no-repeat-lead rule blocked", () => {
  const fresh = detail()
  assert.equal(
    checkStaffAuditionAction({
      audition: fresh,
      action: { kind: "apply" },
      accountId: "1",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    true,
  )
  for (const row of [candidate(), candidate({ withdrawn: true })]) {
    const check = checkStaffAuditionAction({
      audition: detail({ candidates: [row] }),
      action: { kind: "apply" },
      accountId: "1",
      fresh: true,
      now: NOW,
      auditionId: 7,
    })
    assert.equal(check.allowed, false)
    assert.match(check.reason, /同一领队不能再次报名/)
  }
  assert.equal(
    checkStaffAuditionAction({
      audition: fresh,
      action: { kind: "apply" },
      accountId: "1",
      fresh: false,
      now: NOW,
      auditionId: 7,
    }).allowed,
    false,
  )
  const expired = detail({ expires_at: "2026-12-21T00:00:00Z" })
  const expiredCheck = checkStaffAuditionAction({
    audition: expired,
    action: { kind: "apply" },
    accountId: "1",
    fresh: true,
    now: NOW,
    auditionId: 7,
  })
  assert.equal(expiredCheck.allowed, false)
  assert.equal(expiredCheck.expired, true)
  assert.match(expiredCheck.reason, /已结束/)
  assert.equal(
    checkStaffAuditionAction({
      audition: detail({ status: "CANCELLED" }),
      action: { kind: "apply" },
      accountId: "1",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    false,
  )
})

void test("clock expiry covers confirmed waiting auditions but keeps executed and cancelled results", () => {
  const future = "2026-12-21T01:00:00Z"
  const atDeadline = "2026-12-21T00:00:00Z"
  const past = "2026-12-20T23:59:59Z"
  for (const status of ["REQUESTED", "OPEN", "CONFIRMED"]) {
    assert.equal(isStaffAuditionWaiting(status), true)
    assert.equal(
      resolveStaffAuditionStatus(detail({ status, expires_at: future }), NOW),
      status,
    )
    assert.equal(
      resolveStaffAuditionStatus(
        detail({ status, expires_at: atDeadline }),
        NOW,
      ),
      "EXPIRED",
    )
    assert.equal(
      resolveStaffAuditionStatus(detail({ status, expires_at: past }), NOW),
      "EXPIRED",
    )
    assert.equal(
      resolveStaffAuditionStatus(
        detail({ status, expires_at: "not-a-date" }),
        NOW,
      ),
      "EXPIRED",
    )
  }
  for (const status of ["EXECUTED", "CANCELLED", "EXPIRED"]) {
    assert.equal(isStaffAuditionWaiting(status), false)
    assert.equal(
      resolveStaffAuditionStatus(detail({ status, expires_at: past }), NOW),
      status,
    )
    assert.equal(
      resolveStaffAuditionStatus(
        detail({ status, expires_at: "not-a-date" }),
        NOW,
      ),
      status,
    )
  }
  assert.equal(resolveStaffAuditionStatus(null, NOW), undefined)
})

void test("preflight conflict stops confirmed and ended writes but keeps open actions allowed", () => {
  const row = candidate()
  const confirmed = detail({ status: "CONFIRMED", candidates: [row] })
  const actions: [StaffAuditionAction, string][] = [
    [{ kind: "apply" }, "1"],
    [{ kind: "confirm", id: 11 }, "2"],
    [{ kind: "withdraw", id: 11 }, "1"],
  ]
  for (const [action, accountId] of actions) {
    const check = checkStaffAuditionAction({
      audition: confirmed,
      action,
      accountId,
      fresh: true,
      now: NOW,
      auditionId: 7,
    })
    assert.equal(check.allowed, false)
    assert.equal(check.expired, false)
    const decision = decideStaffAuditionConflict(7, action, confirmed, accountId, NOW)
    assert.equal(decision.outcome, "blocked")
    if (decision.outcome === "blocked")
      assert.match(decision.message, /已确认.*待客服派单/)
  }
  const confirmedExpired = detail({
    status: "CONFIRMED",
    expires_at: "2026-12-20T23:59:59Z",
    candidates: [row],
  })
  const expiredDecision = decideStaffAuditionConflict(
    7,
    { kind: "withdraw", id: 11 },
    confirmedExpired,
    "1",
    NOW,
  )
  assert.equal(expiredDecision.outcome, "expired")
  if (expiredDecision.outcome === "expired")
    assert.match(expiredDecision.message, /已结束/)
  for (const status of ["EXECUTED", "CANCELLED"]) {
    const closed = detail({
      status,
      expires_at: "2026-12-20T23:59:59Z",
      candidates: [row],
    })
    const check = checkStaffAuditionAction({
      audition: closed,
      action: { kind: "withdraw", id: 11 },
      accountId: "1",
      fresh: true,
      now: NOW,
      auditionId: 7,
    })
    assert.equal(check.allowed, false)
    assert.equal(check.expired, false)
    const decision = decideStaffAuditionConflict(
      7,
      { kind: "withdraw", id: 11 },
      closed,
      "1",
      NOW,
    )
    assert.equal(decision.outcome, "blocked")
  }
  const open = detail({ candidates: [row] })
  assert.equal(
    decideStaffAuditionConflict(
      7,
      { kind: "withdraw", id: 11 },
      open,
      "1",
      NOW,
    ).outcome,
    "correctable",
  )
  assert.equal(
    decideStaffAuditionConflict(
      7,
      { kind: "confirm", id: 11 },
      open,
      "2",
      NOW,
    ).outcome,
    "correctable",
  )
  assert.equal(
    decideStaffAuditionConflict(7, { kind: "apply" }, open, "1", NOW)
      .outcome,
    "blocked",
  )
})

void test("confirm and withdraw seats only allow the current account seat", () => {
  const row = candidate()
  assert.equal(
    checkStaffAuditionAction({
      audition: detail({ candidates: [row] }),
      action: { kind: "confirm", id: 11 },
      accountId: "2",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    true,
  )
  const wrongSeat = checkStaffAuditionAction({
    audition: detail({ candidates: [row] }),
    action: { kind: "confirm", id: 11 },
    accountId: "1",
    fresh: true,
    now: NOW,
    auditionId: 7,
  })
  assert.equal(wrongSeat.allowed, false)
  assert.match(wrongSeat.reason, /队友席位/)
  assert.equal(
    checkStaffAuditionAction({
      audition: detail({
        candidates: [candidate({ members: [member(1), member(2, true)] })],
      }),
      action: { kind: "confirm", id: 11 },
      accountId: "2",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    false,
  )
  assert.equal(
    checkStaffAuditionAction({
      audition: detail({ candidates: [row] }),
      action: { kind: "withdraw", id: 11 },
      accountId: "1",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    true,
  )
  assert.equal(
    checkStaffAuditionAction({
      audition: detail({ candidates: [row] }),
      action: { kind: "withdraw", id: 11 },
      accountId: "9",
      fresh: true,
      now: NOW,
      auditionId: 7,
    }).allowed,
    false,
  )
})

void test("conflict resolution keeps correctable eligibility selection but blocks state changes", () => {
  const eligible = decideStaffAuditionConflict(
    7,
    { kind: "apply" },
    detail(),
    "1",
    NOW,
  )
  assert.equal(eligible.outcome, "correctable")
  const stateChanged = decideStaffAuditionConflict(
    7,
    { kind: "apply" },
    detail({ candidates: [candidate()] }),
    "1",
    NOW,
  )
  assert.equal(stateChanged.outcome, "blocked")
  const expired = decideStaffAuditionConflict(
    7,
    { kind: "confirm", id: 11 },
    detail({
      expires_at: "2026-12-20T23:59:59Z",
      candidates: [candidate()],
    }),
    "2",
    NOW,
  )
  assert.equal(expired.outcome, "expired")
  const wrongSeat = decideStaffAuditionConflict(
    7,
    { kind: "confirm", id: 11 },
    detail({ candidates: [candidate()] }),
    "1",
    NOW,
  )
  assert.equal(wrongSeat.outcome, "blocked")
})

void test("recovery recognises applied apply, confirm and withdraw by same person, seat and withdrawal", () => {
  const apply: StaffAuditionOperation = {
    kind: "apply",
    recordingId: 31,
    partnerId: 2,
  }
  assert.deepEqual(
    decideStaffAuditionRecovery(
      7,
      apply,
      detail({ candidates: [candidate()] }),
      "1",
      NOW,
    ),
    {
      outcome: "applied",
      message: "已重新读取委托，报名已提交 · 报名 #11",
      candidateId: 11,
    },
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "apply", recordingId: 31, partnerId: null },
      detail({
        service: { name: "单陪试音", fulfillment_provider_count: 1 },
        candidates: [candidate({ members: [member(1)] })],
      }),
      "1",
      NOW,
    ).outcome,
    "applied",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      detail({
        candidates: [candidate({ members: [member(1), member(2, true)] })],
      }),
      "2",
      NOW,
    ).outcome,
    "applied",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "withdraw", candidateId: 11 },
      detail({ candidates: [candidate({ withdrawn: true })] }),
      "2",
      NOW,
    ).outcome,
    "applied",
  )
})

void test("recovery retries only after verified absence and rejects wrong seat or expiry", () => {
  const apply: StaffAuditionOperation = {
    kind: "apply",
    recordingId: 31,
    partnerId: 2,
  }
  assert.equal(
    decideStaffAuditionRecovery(7, apply, detail(), "1", NOW).outcome,
    "retry",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      apply,
      detail({ candidates: [candidate({ members: [member(1), member(3)] })] }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      apply,
      detail({ candidates: [candidate({ withdrawn: true })] }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      apply,
      detail({ expires_at: "2026-12-21T00:00:00Z" }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      apply,
      detail({ expires_at: "not-a-date" }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      detail({ candidates: [candidate()] }),
      "2",
      NOW,
    ).outcome,
    "retry",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      detail({ candidates: [candidate()] }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "withdraw", candidateId: 11 },
      detail({ candidates: [candidate()] }),
      "2",
      NOW,
    ).outcome,
    "retry",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      detail({
        expires_at: "2026-12-21T00:00:00Z",
        candidates: [candidate()],
      }),
      "2",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "withdraw", candidateId: 11 },
      detail({
        expires_at: "2026-12-21T00:00:00Z",
        candidates: [candidate()],
      }),
      "2",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "withdraw", candidateId: 11 },
      detail({ candidates: [candidate({ withdrawn: true })] }),
      "9",
      NOW,
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideStaffAuditionRecovery(
      8,
      apply,
      detail({ candidates: [candidate()] }),
      "1",
      NOW,
    ).outcome,
    "blocked",
  )
  const confirmed = detail({
    status: "CONFIRMED",
    candidates: [candidate()],
  })
  const confirmedApply = decideStaffAuditionRecovery(
    7,
    apply,
    detail({ status: "CONFIRMED" }),
    "1",
    NOW,
  )
  assert.equal(confirmedApply.outcome, "blocked")
  if (confirmedApply.outcome === "blocked")
    assert.match(confirmedApply.message, /已确认.*待客服派单/)
  assert.equal(
    decideStaffAuditionRecovery(7, apply, confirmed, "1", NOW).outcome,
    "applied",
  )
  const confirmedConfirm = decideStaffAuditionRecovery(
    7,
    { kind: "confirm", candidateId: 11, recordingId: 32 },
    confirmed,
    "2",
    NOW,
  )
  assert.equal(confirmedConfirm.outcome, "blocked")
  assert.equal(
    decideStaffAuditionRecovery(
      7,
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      detail({
        status: "CONFIRMED",
        candidates: [candidate({ members: [member(1), member(2, true)] })],
      }),
      "2",
      NOW,
    ).outcome,
    "applied",
  )
})

void test("result matching rejects wrong seat, withdrawn and unconfirmed payloads", () => {
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "apply", recordingId: 31, partnerId: 2 },
      candidate(),
      "1",
    ),
    true,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "apply", recordingId: 31, partnerId: null },
      candidate({ members: [member(1)] }),
      "1",
    ),
    true,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "apply", recordingId: 31, partnerId: 2 },
      candidate({ withdrawn: true }),
      "1",
    ),
    false,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "apply", recordingId: 31, partnerId: 3 },
      candidate(),
      "1",
    ),
    false,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      candidate({ members: [member(1), member(2, true)] }),
      "2",
    ),
    true,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      candidate({ members: [member(1), member(2, true)] }),
      "1",
    ),
    false,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "confirm", candidateId: 11, recordingId: 32 },
      candidate(),
      "2",
    ),
    false,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "withdraw", candidateId: 11 },
      candidate({ withdrawn: true }),
      "1",
    ),
    true,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "withdraw", candidateId: 11 },
      candidate(),
      "1",
    ),
    false,
  )
  assert.equal(
    matchesStaffAuditionResult(
      { kind: "withdraw", candidateId: 99 },
      candidate({ withdrawn: true }),
      "1",
    ),
    false,
  )
})
