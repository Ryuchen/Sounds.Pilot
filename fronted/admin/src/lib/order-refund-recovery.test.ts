import assert from "node:assert/strict"
import test from "node:test"
import {
  ORDER_REFUND_RECOVERY_INCOMPLETE,
  ORDER_REFUND_RECOVERY_MISSING,
  ORDER_REFUND_RECOVERY_NONE,
  orderRefundRecoveryView,
} from "./order-refund-recovery"

void test("退款试算空追回数组表示无人需追回，字段缺失或残缺按无法核对处理", () => {
  assert.deepEqual(orderRefundRecoveryView({ recoveries: [], shortfalls: [], recovery_total: 0 }), {
    kind: "none",
    message: ORDER_REFUND_RECOVERY_NONE,
  })
  assert.deepEqual(orderRefundRecoveryView({ recoveries: [] }), {
    kind: "none",
    message: ORDER_REFUND_RECOVERY_NONE,
  })
  for (const quote of [
    {},
    { recoveries: null },
    { recoveries: undefined },
    { recoveries: "none" },
    { recoveries: [null] },
    { recoveries: [[]] },
  ]) {
    assert.deepEqual(orderRefundRecoveryView(quote), {
      kind: "unverified",
      message: ORDER_REFUND_RECOVERY_MISSING,
    })
  }
  for (const quote of [
    { recoveries: [], shortfalls: [{ shortfall: 10 }] },
    { recoveries: [], shortfalls: [], recovery_total: 10 },
  ]) {
    assert.deepEqual(orderRefundRecoveryView(quote), {
      kind: "unverified",
      message: ORDER_REFUND_RECOVERY_INCOMPLETE,
    })
  }
})

void test("退款试算已有收益时保留追回明细用于表格核对", () => {
  const rows = [
    {
      wallet_id: 11,
      role: "PROVIDER",
      income_amount: 500,
      held_amount: 200,
      deposit_amount: 0,
      available_required: 300,
      available_balance: 100,
      shortfall: 200,
      explanation: "原抵扣后押金来源不明确；仅从可用余额追回，不动其他押金。".repeat(3),
    },
  ]
  assert.deepEqual(orderRefundRecoveryView({ recoveries: rows, shortfalls: [{ shortfall: 200 }], recovery_total: 500 }), {
    kind: "rows",
    rows,
  })
})
