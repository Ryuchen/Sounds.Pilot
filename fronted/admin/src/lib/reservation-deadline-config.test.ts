/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  MAX_RESERVATION_MINUTES,
  MAX_RESERVATION_VERSION,
  RESERVATION_SLOT_OPTIONS,
  buildReservationDeadlinePayload,
  parseReservationVersionInput,
} from "./reservation-deadline-config.ts"

const defaults = {
  slot_minutes: 15,
  min_duration_minutes: 15,
  max_duration_minutes: 720,
  max_advance_days: 30,
}

void test("默认窗口值与合法时限构造严格 7 键请求体", () => {
  const payload = buildReservationDeadlinePayload(
    { ...defaults, confirmation_minutes: 30, payment_minutes: 60 },
    0,
  )
  assert.deepEqual(payload, {
    confirmation_minutes: 30,
    payment_minutes: 60,
    slot_minutes: 15,
    min_duration_minutes: 15,
    max_duration_minutes: 720,
    max_advance_days: 30,
    version: 0,
  })
  assert.deepEqual(Object.keys(payload).sort(), [
    "confirmation_minutes",
    "max_advance_days",
    "max_duration_minutes",
    "min_duration_minutes",
    "payment_minutes",
    "slot_minutes",
    "version",
  ])
  assert.deepEqual(RESERVATION_SLOT_OPTIONS, [1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60])
  assert.equal(MAX_RESERVATION_MINUTES, 43200)
})

void test("数字字符串按严格整数解析并接受边界值", () => {
  assert.deepEqual(
    buildReservationDeadlinePayload(
      {
        confirmation_minutes: " 30 ",
        payment_minutes: "60",
        slot_minutes: "15",
        min_duration_minutes: "30",
        max_duration_minutes: "60",
        max_advance_days: "365",
      },
      MAX_RESERVATION_VERSION - 1,
    ),
    {
      confirmation_minutes: 30,
      payment_minutes: 60,
      slot_minutes: 15,
      min_duration_minutes: 30,
      max_duration_minutes: 60,
      max_advance_days: 365,
      version: 2147483646,
    },
  )
  assert.deepEqual(
    buildReservationDeadlinePayload(
      {
        confirmation_minutes: 1,
        payment_minutes: MAX_RESERVATION_MINUTES,
        slot_minutes: 60,
        min_duration_minutes: 60,
        max_duration_minutes: MAX_RESERVATION_MINUTES,
        max_advance_days: 1,
      },
      0,
    ),
    {
      confirmation_minutes: 1,
      payment_minutes: 43200,
      slot_minutes: 60,
      min_duration_minutes: 60,
      max_duration_minutes: 43200,
      max_advance_days: 1,
      version: 0,
    },
  )
})

void test("非法时间粒度一律拒绝", () => {
  for (const slot of [7, 0, 90, 15.5, "15.5", "", "  ", "abc", "1e2", null, undefined, true]) {
    assert.throws(
      () => buildReservationDeadlinePayload({ ...defaults, slot_minutes: slot, confirmation_minutes: 30, payment_minutes: 60 }, 0),
      /预约时间粒度须选择规定的分钟档位/,
      `应拒绝粒度 ${String(slot)}`,
    )
  }
})

void test("最短与最长时长必须满足粒度、顺序和上限约束", () => {
  for (const [slot, minimum, maximum] of [
    [15, 20, 720],
    [15, 10, 720],
    [15, 15, 20],
    [15, 15, 43215],
    [15, 60, 30],
    [15, 43200, 43215],
  ] as const) {
    assert.throws(
      () => buildReservationDeadlinePayload(
        { ...defaults, slot_minutes: slot, min_duration_minutes: minimum, max_duration_minutes: maximum, confirmation_minutes: 30, payment_minutes: 60 },
        0,
      ),
      /最短时长|最长时长/,
      `应拒绝 ${slot}/${minimum}/${maximum}`,
    )
  }
  assert.throws(
    () => buildReservationDeadlinePayload({ ...defaults, min_duration_minutes: 15.5, confirmation_minutes: 30, payment_minutes: 60 }, 0),
    /最短时长须为整数分钟/,
  )
  assert.throws(
    () => buildReservationDeadlinePayload({ ...defaults, max_duration_minutes: 720.5, confirmation_minutes: 30, payment_minutes: 60 }, 0),
    /最长时长须为整数分钟/,
  )
  assert.throws(
    () => buildReservationDeadlinePayload({ ...defaults, max_duration_minutes: 43201, confirmation_minutes: 30, payment_minutes: 60 }, 0),
    /最长时长须不小于最短时长、不超过 43200 分钟且为粒度的整数倍/,
  )
})

void test("可提前天数仅接受 1 到 365 的整数", () => {
  for (const advance of [0, 366, -1, 1.5, "1.5", "", "1e2", true, null, undefined]) {
    assert.throws(
      () => buildReservationDeadlinePayload({ ...defaults, max_advance_days: advance, confirmation_minutes: 30, payment_minutes: 60 }, 0),
      /可提前天数须为 1–365 的整数/,
      `应拒绝天数 ${String(advance)}`,
    )
  }
  for (const advance of [1, 365]) {
    assert.equal(
      buildReservationDeadlinePayload({ ...defaults, max_advance_days: advance, confirmation_minutes: 30, payment_minutes: 60 }, 0).max_advance_days,
      advance,
    )
  }
})

void test("确认和付款时限仅接受 1 到 43200 的整数分钟", () => {
  for (const value of [0, -1, 43201, 15.5, "15.5", "", "  ", "abc", "1e2", "+30", true, false, null, undefined, NaN, Infinity, {}]) {
    assert.throws(
      () => buildReservationDeadlinePayload({ ...defaults, confirmation_minutes: value, payment_minutes: 60 }, 0),
      /确认时限须为 1–43200 的整数分钟/,
      `确认时限应拒绝 ${String(value)}`,
    )
    assert.throws(
      () => buildReservationDeadlinePayload({ ...defaults, confirmation_minutes: 30, payment_minutes: value }, 0),
      /付款时限须为 1–43200 的整数分钟/,
      `付款时限应拒绝 ${String(value)}`,
    )
  }
  for (const value of [1, 43200]) {
    assert.equal(
      buildReservationDeadlinePayload({ ...defaults, confirmation_minutes: value, payment_minutes: value }, 0).confirmation_minutes,
      value,
    )
  }
})

void test("版本必须是 0 到 2147483646 的整数", () => {
  assert.equal(parseReservationVersionInput(0), 0)
  assert.equal(parseReservationVersionInput(MAX_RESERVATION_VERSION - 1), 2147483646)
  for (const version of [-1, 1.5, "0", null, undefined, NaN, Infinity, MAX_RESERVATION_VERSION]) {
    assert.throws(
      () => buildReservationDeadlinePayload({ ...defaults, confirmation_minutes: 30, payment_minutes: 60 }, version),
      /当前配置版本无效，请重新加载后再保存/,
      `应拒绝版本 ${String(version)}`,
    )
  }
})
