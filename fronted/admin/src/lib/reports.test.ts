/// <reference types="node" />
import test from "node:test"
import assert from "node:assert/strict"
import { reportPayoutDisplay, reportSettlementLabel } from "./reports.ts"

void test("an exact zero settlement has a known outcome without an income posting", () => {
  const row = {
    status: "APPROVED",
    order_payment_status: "REFUNDED",
    settlement_status: "SETTLED",
    payout_amount: 0,
    coin_units_per_coin: 100,
    precise_income: { posted_income: 0, expected_income: 0, coin_units_per_coin: 100 },
  }

  assert.match(reportPayoutDisplay(row), /^已结算 0 /)
  assert.equal(reportSettlementLabel(row), "已结算（收益为 0）")
  const unverified = { ...row, settlement_status: "REVIEW" }
  assert.equal(reportSettlementLabel(unverified), "收益待核对")
  assert.equal(reportPayoutDisplay(unverified), "收益待核对")
  assert.equal(reportSettlementLabel({ ...row, precise_income: null }), "已退款，收益变动以钱包流水为准")
})

void test("precise legacy-unit income keeps its own unit and retained amount", () => {
  const row = {
    status: "APPROVED",
    settlement_status: "SETTLED",
    payout_amount: 800,
    expected_income: 800,
    precise_income: {
      coin_units_per_coin: 10,
      expected_income: 480,
      posted_income: 480,
    },
  }

  assert.match(reportPayoutDisplay(row), /^已入账 48 /)
  assert.equal(reportSettlementLabel(row), "已入账（可能冻结）")
  assert.match(reportPayoutDisplay({ ...row, coin_units_per_coin: 100 }), /^已入账 48 /)
  assert.equal(
    reportSettlementLabel({ ...row, coin_units_per_coin: 100 }),
    "已入账（可能冻结）",
  )
  assert.match(
    reportPayoutDisplay({
      status: "PENDING",
      payout_amount: 800,
      precise_income: {
        coin_units_per_coin: 10,
        expected_income: 480,
        posted_income: null,
      },
    }),
    /^预计 48 /,
  )
  assert.match(
    reportPayoutDisplay({
      ...row,
      settlement_status: "WAITING",
      precise_income: {
        coin_units_per_coin: 10,
        expected_income: 480,
        posted_income: null,
      },
    }),
    /^核定收益 48 /,
  )
})

void test("precise legacy-unit zero and malformed proofs keep their semantics", () => {
  const zero = {
    status: "APPROVED",
    settlement_status: "SETTLED",
    payout_amount: 800,
    precise_income: {
      coin_units_per_coin: 10,
      expected_income: 0,
      posted_income: 0,
    },
  }
  assert.match(reportPayoutDisplay(zero), /^已结算 0 /)
  assert.equal(reportSettlementLabel(zero), "已结算（收益为 0）")

  for (const precise_income of [
    { coin_units_per_coin: 10.5, expected_income: 480, posted_income: 480 },
    { coin_units_per_coin: 1, expected_income: 480, posted_income: 480 },
    { coin_units_per_coin: "10", expected_income: 480, posted_income: 480 },
    { coin_units_per_coin: 10, expected_income: 479.5, posted_income: 479.5 },
    { coin_units_per_coin: 10, expected_income: null, posted_income: null },
  ]) {
    const row = {
      status: "APPROVED",
      settlement_status: "SETTLED",
      payout_amount: 800,
      precise_income,
    }
    assert.equal(reportPayoutDisplay(row), "收益待核对")
    assert.equal(reportSettlementLabel(row), "收益待核对")
  }

  const review = {
    status: "APPROVED",
    settlement_status: "REVIEW",
    payout_amount: 800,
    precise_income: {
      coin_units_per_coin: 10,
      expected_income: 480,
      posted_income: 480,
    },
  }
  assert.equal(reportPayoutDisplay(review), "收益待核对")
  assert.equal(reportSettlementLabel(review), "收益待核对")
})
