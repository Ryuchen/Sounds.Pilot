import assert from "node:assert/strict"
import test from "node:test"
import {
  storeCardAmountRows,
  storeCardCashAmount,
  storeCardPaymentKind,
  storeCardStatus,
  storeCardTotalCash,
} from "../src/business/wallet-store-card-rules.ts"

test("每张店存卡分别列示当前余额、已消费和已退回原卡的店币金额", () => {
  assert.deepEqual(
    storeCardAmountRows({ balance: 15019, consumed_amount: 2300, refunded_amount: 1000, coin_units_per_coin: 100 }, "浪花"),
    [
      { label: "当前余额", value: "150 浪花" },
      { label: "已消费", value: "23 浪花" },
      { label: "已退回原卡", value: "10 浪花" },
    ],
  )
  assert.deepEqual(
    storeCardAmountRows({ balance: 0, consumed_amount: 0, refunded_amount: 0, coin_units_per_coin: 100 }, "星辉"),
    [
      { label: "当前余额", value: "0 星辉" },
      { label: "已消费", value: "0 星辉" },
      { label: "已退回原卡", value: "0 星辉" },
    ],
  )
})

test("缺证据或金额异常时保留待核，不把未知显示成 0，也不展示错误数字", () => {
  assert.deepEqual(
    storeCardAmountRows({ balance: 15019, consumed_amount: null, refunded_amount: undefined, coin_units_per_coin: 100 }, "浪花"),
    [
      { label: "当前余额", value: "150 浪花" },
      { label: "已消费", value: "待核" },
      { label: "已退回原卡", value: "待核" },
    ],
  )
  for (const invalid of [-1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, Number.MAX_SAFE_INTEGER + 1, "2300"]) {
    const rows = storeCardAmountRows(
      { balance: 15019, consumed_amount: invalid, refunded_amount: 1000, coin_units_per_coin: 100 },
      "浪花",
    )
    assert.equal(
      rows.find(row => row.label === "已消费")?.value,
      "待核",
    )
  }
  assert.deepEqual(
    storeCardAmountRows({ balance: 15019, consumed_amount: 2300, refunded_amount: 1000, coin_units_per_coin: 10 }, "浪花"),
    [
      { label: "当前余额", value: "待核" },
      { label: "已消费", value: "待核" },
      { label: "已退回原卡", value: "待核" },
    ],
  )
})

test("开卡与续充实收按人民币分展示，未核回执保持待核", () => {
  assert.equal(storeCardCashAmount(1500), "¥15.00")
  assert.equal(storeCardTotalCash(1500, "VERIFIED"), "¥15.00")
  assert.equal(storeCardTotalCash(0, "VERIFIED"), "¥0.00")
  assert.equal(storeCardTotalCash(1500, "UNVERIFIED"), "待核")
  assert.equal(storeCardTotalCash(null, "VERIFIED"), "待核")
  assert.equal(storeCardTotalCash(1500, undefined), "待核")
  for (const invalid of [null, undefined, -1, 1.5, Number.MAX_SAFE_INTEGER + 1, "1500"]) {
    assert.equal(storeCardCashAmount(invalid), "待核")
  }
})

test("未知卡状态和付款类型保持中性文字", () => {
  assert.equal(storeCardStatus("ACTIVE"), "已激活")
  assert.equal(storeCardStatus("FROZEN"), "已冻结")
  assert.equal(storeCardStatus("CLOSED"), "已退卡")
  assert.equal(storeCardStatus("OTHER"), "状态待核")
  assert.equal(storeCardStatus(null), "状态待核")
  assert.equal(storeCardPaymentKind("OPENING"), "开卡购买")
  assert.equal(storeCardPaymentKind("RENEWAL"), "续充")
  assert.equal(storeCardPaymentKind("OTHER"), "付款")
})
