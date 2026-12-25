import assert from "node:assert/strict"
import { test } from "node:test"
import { couponAmountDraft, couponAmountPayload } from "./coupon-amounts.ts"

void test("unchanged display does not rewrite a historical coupon threshold or cap", () => {
  const draft = couponAmountDraft({ id: 7, discount_type: "DIRECT", threshold: 570,
    max_discount: 199, amount: 490, coin_units_per_coin: 100 }, 100)
  // 初值按单位精确换算，不再向下取整：570 → 5.7，199 → 1.99，490 → 4.9。
  assert.deepEqual([draft.threshold, draft.max_discount, draft.amount], ["5.7", "1.99", "4.9"])
  const unchanged = couponAmountPayload({ ...draft, name: "更名" }, draft, new Set())
  assert.equal(unchanged.threshold, undefined)
  assert.equal(unchanged.max_discount, undefined)
  assert.equal(unchanged.amount, undefined)
  assert.equal(unchanged.coin_units_per_coin, 100)
  assert.equal(couponAmountPayload({ ...draft, amount: 6 }, draft, new Set(["amount"])).amount, 600)
  assert.equal(couponAmountPayload(draft, draft, new Set(["amount"])).amount, 490)
})

void test("configuration requires a known book unit and exact edits", () => {
  const draft = couponAmountDraft({ discount_type: "THRESHOLD", threshold: 0, amount: 0, max_discount: 0 }, 10)
  assert.deepEqual([draft.threshold, draft.amount, draft.max_discount], ["0", "0", "0"])
  assert.equal(couponAmountPayload({ ...draft, threshold: 9, amount: 2 }, draft, new Set()).threshold, 90)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "0.09" }, draft, new Set()), /最多保留 1 位小数/)
  assert.throws(() => couponAmountDraft({ ...draft, id: 7 }, 100), /金额单位待核对/)
})

void test("hundredth unit keeps decimals on display and saves backend-supported precision", () => {
  const draft = couponAmountDraft({ id: 11, discount_type: "THRESHOLD", threshold: 150, amount: 105,
    max_discount: 0, coin_units_per_coin: 100 }, 100)
  assert.equal(draft.threshold, "1.5")
  assert.equal(draft.amount, "1.05")
  // 后端券金额统一按十分位存储，只接受 0.1 店币精度：未改动的历史值不提交，编辑时限制为 1 位小数。
  assert.equal(couponAmountPayload(draft, draft, new Set()).amount, undefined)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "1.05" }, draft, new Set(["amount"])), /最多保留 1 位小数/)
  assert.equal(couponAmountPayload({ ...draft, amount: "1.5" }, draft, new Set(["amount"])).amount, 150)
  assert.equal(couponAmountPayload({ ...draft, amount: "0.1" }, draft, new Set(["amount"])).amount, 10)
  assert.equal(couponAmountPayload({ ...draft, amount: 2 }, draft, new Set(["amount"])).amount, 200)
})

void test("tenth unit allows one decimal and rejects finer precision", () => {
  const draft = couponAmountDraft({ discount_type: "THRESHOLD", threshold: 0, amount: 0, max_discount: 0 }, 10)
  assert.equal(couponAmountPayload({ ...draft, amount: "1.5" }, draft, new Set(["amount"])).amount, 15)
  assert.equal(couponAmountPayload({ ...draft, amount: "0.9" }, draft, new Set(["amount"])).amount, 9)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "1.55" }, draft, new Set(["amount"])), /最多保留 1 位小数/)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "-1" }, draft, new Set(["amount"])), /不小于 0/)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "abc" }, draft, new Set(["amount"])), /不小于 0/)
})

void test("over-precision input is rejected instead of rounded or truncated", () => {
  const draft = couponAmountDraft({ discount_type: "THRESHOLD", threshold: 0, amount: 0,
    max_discount: 0, coin_units_per_coin: 100 }, 100)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "1.05" }, draft, new Set(["amount"])), /最多保留 1 位小数/)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "1.234" }, draft, new Set(["amount"])), /最多保留 1 位小数/)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "1." }, draft, new Set(["amount"])), /最多保留 1 位小数/)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "9007199254740993" }, draft, new Set(["amount"])),
    /超出系统范围/)
})

void test("unthresholded coupons still zero the threshold on create or type change", () => {
  const created = couponAmountDraft({ discount_type: "DIRECT", threshold: 5, amount: 0, max_discount: 0 }, 100)
  assert.equal(couponAmountPayload(created, created, new Set()).threshold, 0)
  const existing = couponAmountDraft({ id: 9, discount_type: "THRESHOLD", threshold: 500, amount: 100,
    max_discount: 0, coin_units_per_coin: 100 }, 100)
  const switched = couponAmountPayload({ ...existing, discount_type: "DIRECT" }, existing, new Set(["threshold"]))
  assert.equal(switched.threshold, 0)
})
