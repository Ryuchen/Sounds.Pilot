/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  MAX_ROOM_CONFIRM_MINUTES,
  MAX_ROOM_CONFIRM_VERSION,
  buildRoomConfirmationPayload,
  parseMinutesInput,
  parseVersionInput,
} from "./room-confirmation-config.ts"

void test("合法整数分钟与当前版本构造严格的 minutes、version 两键请求体", () => {
  const first = buildRoomConfirmationPayload(30, 0)
  assert.deepEqual(first, { minutes: 30, version: 0 })
  assert.deepEqual(Object.keys(first).sort(), ["minutes", "version"])
  assert.deepEqual(buildRoomConfirmationPayload("45", 1), { minutes: 45, version: 1 })
  assert.deepEqual(buildRoomConfirmationPayload(" 30 ", 2), { minutes: 30, version: 2 })
  assert.deepEqual(buildRoomConfirmationPayload(1, 0), { minutes: 1, version: 0 })
  assert.deepEqual(buildRoomConfirmationPayload(MAX_ROOM_CONFIRM_MINUTES, MAX_ROOM_CONFIRM_VERSION - 1), {
    minutes: 43200,
    version: 2147483646,
  })
  assert.equal(MAX_ROOM_CONFIRM_MINUTES, 43200)
})

void test("非法分钟输入一律抛中文错误，不产出请求体", () => {
  const invalid: unknown[] = [
    0,
    -5,
    43201,
    30.5,
    "30.5",
    "",
    "   ",
    "abc",
    "0",
    "-1",
    "1e2",
    "+30",
    null,
    undefined,
    true,
    false,
    NaN,
    Infinity,
    {},
  ]
  for (const value of invalid) {
    assert.throws(
      () => buildRoomConfirmationPayload(value, 0),
      /确认时限须为 1–43200 之间的整数分钟/,
      `应拒绝 ${String(value)}`,
    )
    assert.throws(() => parseMinutesInput(value), /确认时限须为 1–43200 之间的整数分钟/)
  }
})

void test("版本必须是 0 到 2147483646 的整数", () => {
  assert.equal(parseVersionInput(0), 0)
  assert.equal(parseVersionInput(MAX_ROOM_CONFIRM_VERSION - 1), 2147483646)
  const invalid: unknown[] = [-1, 1.5, "0", null, undefined, NaN, Infinity, MAX_ROOM_CONFIRM_VERSION]
  for (const version of invalid) {
    assert.throws(
      () => buildRoomConfirmationPayload(30, version),
      /当前配置版本无效，请重新加载后再保存/,
      `应拒绝版本 ${String(version)}`,
    )
  }
})
