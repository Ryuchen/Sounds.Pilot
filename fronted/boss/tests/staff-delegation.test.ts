import assert from "node:assert/strict"
import test from "node:test"
import {
  deadlinePassed,
  delegationPhase,
  nextDeadline,
  orderLinkId,
  quoteExpired,
} from "../src/business/staff-delegation-model.ts"

const deadline = "2026-12-11T04:00:00Z"
const deadlineMs = Date.parse(deadline)

test("委托到期按当前时间立即失效，不依赖服务端状态刷新", () => {
  for (const status of ["REQUESTED", "OPEN", "CONFIRMED"] as const) {
    assert.deepEqual(delegationPhase(status, deadline, deadlineMs - 1), {
      status,
      active: status !== "REQUESTED",
      waiting: true,
      expired: false,
    })
    const expired = delegationPhase(status, deadline, deadlineMs)
    assert.equal(expired.status, "EXPIRED")
    assert.equal(expired.active, false)
    assert.equal(expired.waiting, false)
    assert.equal(expired.expired, true)
  }
  for (const status of ["EXECUTED", "CANCELLED", "EXPIRED"] as const) {
    const phase = delegationPhase(status, deadline, deadlineMs + 1000)
    assert.equal(phase.status, status)
    assert.equal(phase.active, false)
    assert.equal(phase.waiting, false)
    assert.equal(phase.expired, status === "EXPIRED")
  }
})

test("缺失或非法截止时间按不可用处理", () => {
  for (const value of [null, undefined, "", "not-a-date", NaN]) {
    assert.equal(deadlinePassed(value, 100), true)
  }
  assert.equal(deadlinePassed(deadline, deadlineMs - 1), false)
  assert.equal(deadlinePassed(deadline, deadlineMs), true)
  assert.equal(quoteExpired({ expires_at: deadline }, deadlineMs - 1), false)
  assert.equal(quoteExpired({ expires_at: deadline }, deadlineMs), true)
  assert.equal(quoteExpired({ expires_at: "bad" }, 0), true)
  assert.equal(quoteExpired(null, 0), true)
})

test("后续到期时钟只安排未来的截止时间", () => {
  assert.equal(nextDeadline([deadline, "2026-12-11T03:00:00Z", "bad", null], deadlineMs), null)
  assert.equal(
    nextDeadline([deadline, "2026-12-11T05:00:00Z", "2026-12-11T06:00:00Z"], deadlineMs),
    Date.parse("2026-12-11T05:00:00Z"),
  )
})

test("订单回跳只接受正整数编号", () => {
  assert.equal(orderLinkId(12), 12)
  assert.equal(orderLinkId("12"), 12)
  for (const value of [0, -1, 1.5, "", "0", null, undefined, "abc", "01"]) {
    assert.equal(orderLinkId(value), null)
  }
})
