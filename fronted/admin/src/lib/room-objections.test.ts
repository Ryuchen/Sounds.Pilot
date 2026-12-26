/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  buildResolvePayload,
  formatRemainingDuration,
  objectionConfirmationNote,
  objectionStatusLabel,
  objectionTimerLabel,
} from "./room-objections.ts"

const key = "room-objection-11111111-2222-4333-8444-555555555555"

void test("未暂停确认计时时严格只发送两个键", () => {
  for (const confirmationReady of [undefined, null, true, false]) {
    const payload = buildResolvePayload({
      remainingMicroseconds: null,
      resolution: "  已核对双方凭证  ",
      clientRequestId: key,
      confirmationReady,
    })
    assert.deepEqual(Object.keys(payload).sort(), ["client_request_id", "resolution"])
    assert.equal(payload.resolution, "已核对双方凭证")
    assert.equal(payload.client_request_id, key)
    assert.equal("confirmation_ready" in payload, false)
  }
})

void test("暂停计时包含 0 微秒时必须明确选择是否恢复确认", () => {
  for (const remainingMicroseconds of [0, 600000000]) {
    for (const confirmationReady of [undefined, null]) {
      assert.throws(
        () => buildResolvePayload({ remainingMicroseconds, resolution: "已核对", clientRequestId: key, confirmationReady }),
        /请确认房间是否仍满足结单条件/,
      )
    }
    for (const confirmationReady of [true, false]) {
      const payload = buildResolvePayload({ remainingMicroseconds, resolution: "已核对", clientRequestId: key, confirmationReady })
      assert.deepEqual(Object.keys(payload).sort(), ["client_request_id", "confirmation_ready", "resolution"])
      assert.equal("confirmation_ready" in payload && payload.confirmation_ready, confirmationReady)
      assert.equal(payload.resolution, "已核对")
      assert.equal(payload.client_request_id, key)
    }
  }
})

void test("处理结果为空、纯空格或超过 1000 字时拒绝", () => {
  for (const resolution of ["", "   \n\t  ", "字".repeat(1010)]) {
    assert.throws(
      () => buildResolvePayload({ remainingMicroseconds: null, resolution, clientRequestId: key }),
      /处理结果/,
    )
  }
  const boundary = buildResolvePayload({ remainingMicroseconds: null, resolution: "字".repeat(1000), clientRequestId: key })
  assert.equal(boundary.resolution.length, 1000)
  const trimmed = buildResolvePayload({ remainingMicroseconds: null, resolution: ` ${"字".repeat(1000)} `, clientRequestId: key })
  assert.equal(trimmed.resolution.length, 1000)
})

void test("请求编号为空或长度超过 64 字时拒绝", () => {
  for (const clientRequestId of ["", "   ", "x".repeat(65), "非UUID请求号".repeat(12)]) {
    assert.throws(
      () => buildResolvePayload({ remainingMicroseconds: null, resolution: "已核对", clientRequestId }),
      /请求编号/,
    )
  }
  const boundary = buildResolvePayload({ remainingMicroseconds: null, resolution: "已核对", clientRequestId: "a".repeat(64) })
  assert.equal(boundary.client_request_id, "a".repeat(64))
})

void test("状态与剩余确认时长文案准确映射", () => {
  assert.equal(objectionStatusLabel("OPEN"), "处理中")
  assert.equal(objectionStatusLabel("RESOLVED"), "已处理")
  assert.equal(objectionStatusLabel("UNKNOWN"), "UNKNOWN")

  assert.equal(formatRemainingDuration(0), "0 秒（已到时）")
  assert.equal(formatRemainingDuration(-1), "0 秒（已到时）")
  assert.equal(formatRemainingDuration(500000), "不足 1 秒")
  assert.equal(formatRemainingDuration(15000000), "15 秒")
  assert.equal(formatRemainingDuration(90000000), "1 分 30 秒")
  assert.equal(formatRemainingDuration(600000000), "10 分钟")

  assert.equal(objectionTimerLabel(null), "未关联进行中的确认计时")
  assert.equal(objectionTimerLabel(0), "已暂停确认计时 · 已到时（剩余 0 秒）")
  assert.equal(objectionTimerLabel(500000), "已暂停确认计时 · 剩余不足 1 秒")
  assert.equal(objectionTimerLabel(600000000), "已暂停确认计时 · 剩余约 10 分钟")
})

void test("老板端异议说明不编造暂停或恢复结果", () => {
  assert.equal(objectionConfirmationNote({ status: "OPEN", remainingMicroseconds: null, confirmationReady: null }), "")
  assert.match(objectionConfirmationNote({ status: "OPEN", remainingMicroseconds: 600000000, confirmationReady: null }), /结单确认已暂停/)
  assert.match(objectionConfirmationNote({ status: "OPEN", remainingMicroseconds: 0, confirmationReady: null }), /剩余时间已到时/)
  assert.equal(
    objectionConfirmationNote({ status: "RESOLVED", remainingMicroseconds: null, confirmationReady: null }),
    "",
  )
  assert.match(
    objectionConfirmationNote({ status: "RESOLVED", remainingMicroseconds: 600000000, confirmationReady: true }),
    /已恢复剩余确认计时/,
  )
  assert.match(
    objectionConfirmationNote({ status: "RESOLVED", remainingMicroseconds: 0, confirmationReady: false }),
    /原确认计时已失效/,
  )
})
