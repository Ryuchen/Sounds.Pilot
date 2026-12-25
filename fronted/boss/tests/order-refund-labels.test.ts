import assert from "node:assert/strict"
import { register } from "node:module"
import test from "node:test"

register("./alias-hooks.mjs", import.meta.url)
const { bossRefundLabels } = await import("../src/business/orders.tsx")

const hourlyOrder = {
  escort_mode: "DOUBLE",
  quantity_unit: "小时",
  reservation_origin: { id: 21, can_open: true },
  payment_status: "PARTIALLY_REFUNDED",
}
const unknownSummary = {
  amount: null,
  remaining_amount: null,
  records: [{ id: 7, amount: null, wallet_credit: null }],
}

function labels(order: Record<string, unknown>, refund: Record<string, unknown>) {
  const result = bossRefundLabels({ ...order, refund_summary: refund })
  return [result.card, result.total, result.remaining, ...result.records.map(row => row.amountLabel)]
}

test("双陪小时原席实退按摘要单位展示明细、累计和余款", () => {
  for (const units of [10, 100]) {
    const factor = units / 10
    assert.deepEqual(labels(hourlyOrder, {
      coin_units_per_coin: units,
      amount: 5000 * factor,
      remaining_amount: 35000 * factor,
      records: [{ id: 7, amount: 5000 * factor, wallet_credit: { amount: 5000, coin_units_per_coin: 10 } }],
    }), ["已退 500 浪花", "500 浪花", "3,500 浪花", "500 浪花"])
  }
})

test("真实后端摘要带顶层单位，百分位原路入账不会把已退金额放大 10 倍", () => {
  for (const [units, factor] of [[10, 1], [100, 10]] as const) {
    const result = bossRefundLabels({
      ...cancelledRefundedOrder,
      coin_units_per_coin: units,
      amount: 40000 * factor,
      refund_summary: {
        original_amount: 40000 * factor,
        amount: 500 * factor,
        remaining_amount: 35000 * factor,
        refund_count: 1,
        coin_units_per_coin: units,
        records: [{
          id: 21,
          amount: 500 * factor,
          wallet_credit: { amount: 5000, coin_units_per_coin: 100 },
        }],
      },
    })
    assert.equal(result.card, "已退 50 浪花")
    assert.equal(result.total, "50 浪花")
    assert.equal(result.remaining, "3,500 浪花")
    assert.equal(result.heroSummary, "已退 50 浪花 · 退款后保留 3,500 浪花")
    assert.equal(result.records[0]?.amountLabel, "50 浪花")
  }
})

test("已核实的零额保留为 0", () => {
  assert.deepEqual(labels(hourlyOrder, {
    coin_units_per_coin: 10,
    amount: 0,
    remaining_amount: 40000,
    records: [{ id: 7, amount: 0 }],
  }), ["已退 0 浪花", "0 浪花", "4,000 浪花", "0 浪花"])
})

test("原席证据待核时仅该条和累计、余款待核", () => {
  for (const quantity_unit of ["小时", "份"]) {
    assert.deepEqual(labels({ ...hourlyOrder, quantity_unit }, {
      ...unknownSummary,
      records: [...unknownSummary.records, { id: 8, amount: 0 }],
    }), ["退款待核对", "待核对", "待核对", "待核对", "0 浪花"])
  }
})

test("预约来源缺失仍显示双陪原席待核", () => {
  for (const reservation_origin of [undefined, null, {}, { id: null }]) {
    assert.deepEqual(labels({ ...hourlyOrder, reservation_origin }, unknownSummary),
      ["退款待核对", "待核对", "待核对", "待核对"])
  }
})

test("非双陪小时和非原席待核信号沿用既有显示", () => {
  const usual = ["已退 0 浪花", "— 浪花", "— 浪花", "— 浪花"]
  assert.deepEqual(labels({ ...hourlyOrder, escort_mode: "SINGLE" }, unknownSummary), usual)
  assert.deepEqual(labels({ ...hourlyOrder, quantity_unit: "局" }, unknownSummary), usual)
  assert.deepEqual(labels(hourlyOrder, {
    ...unknownSummary,
    records: [{ id: 7, amount: null }],
  }), usual)
})

const cancelledRefundedOrder = {
  status: "CANCELLED",
  payment_status: "REFUNDED",
  amount: 1000,
  coin_units_per_coin: 10,
  escort_mode: "SINGLE",
  quantity_unit: "局",
}
const realRefundSummary = {
  original_amount: 1000,
  amount: 1000,
  remaining_amount: 0,
  refund_count: 1,
  coin_units_per_coin: 10,
  records: [{ id: 12, amount: 1000, wallet_credit: { amount: 1000, coin_units_per_coin: 10 } }],
}

test("真实已取消已退款订单首屏改为原实付并紧凑展示已退和退款后保留", () => {
  for (const units of [10, 100]) {
    const factor = units / 10
    const result = bossRefundLabels({
      ...cancelledRefundedOrder,
      amount: 1000 * factor,
      refund_summary: {
        original_amount: 1000 * factor,
        amount: 1000 * factor,
        remaining_amount: 0,
        refund_count: 1,
        coin_units_per_coin: units,
        records: [{ id: 12, amount: 1000 * factor }],
      },
    })
    assert.equal(result.amountLabel, "原实付")
    assert.equal(result.heroSummary, "已退 100 浪花 · 退款后保留 0 浪花")
    assert.equal(result.card, "已退 100 浪花")
    assert.equal(result.total, "100 浪花")
    assert.equal(result.remaining, "0 浪花")
  }
  const real = bossRefundLabels({ ...cancelledRefundedOrder, refund_summary: realRefundSummary })
  assert.equal(real.amountLabel, "原实付")
  assert.equal(real.heroSummary, "已退 100 浪花 · 退款后保留 0 浪花")
  assert.equal(real.records[0]?.amountLabel, "100 浪花")
})

test("部分退款订单首屏展示原实付、已退和退款后保留", () => {
  for (const units of [10, 100]) {
    const factor = units / 10
    const result = bossRefundLabels({
      ...cancelledRefundedOrder,
      payment_status: "PARTIALLY_REFUNDED",
      amount: 1000 * factor,
      refund_summary: {
        original_amount: 1000 * factor,
        amount: 300 * factor,
        remaining_amount: 700 * factor,
        refund_count: 1,
        coin_units_per_coin: units,
        records: [{ id: 14, amount: 300 * factor }],
      },
    })
    assert.equal(result.amountLabel, "原实付")
    assert.equal(result.heroSummary, "已退 30 浪花 · 退款后保留 70 浪花")
  }
})

test("退款摘要的真实零值按 0 展示而不是待核对", () => {
  const zeroRefund = bossRefundLabels({
    ...cancelledRefundedOrder,
    payment_status: "PARTIALLY_REFUNDED",
    refund_summary: {
      ...realRefundSummary,
      amount: 0,
      remaining_amount: 1000,
      records: [{ id: 15, amount: 0 }],
    },
  })
  assert.equal(zeroRefund.amountLabel, "原实付")
  assert.equal(zeroRefund.heroSummary, "已退 0 浪花 · 退款后保留 100 浪花")
  assert.equal(zeroRefund.total, "0 浪花")
  assert.equal(zeroRefund.remaining, "100 浪花")
  const zeroBoth = bossRefundLabels({
    ...cancelledRefundedOrder,
    payment_status: "PARTIALLY_REFUNDED",
    refund_summary: { ...realRefundSummary, amount: 0, remaining_amount: 0, records: [] },
  })
  assert.equal(zeroBoth.heroSummary, "已退 0 浪花 · 退款后保留 0 浪花")
})

test("退款摘要缺失、null、负数、非整数或不可核对时明确待核对", () => {
  const invalidAmounts: unknown[] = [undefined, null, -1, 1.5, "100", Number.NaN, Number.POSITIVE_INFINITY, true]
  for (const amount of invalidAmounts) {
    const result = bossRefundLabels({
      ...cancelledRefundedOrder,
      refund_summary: { ...realRefundSummary, amount, records: [{ id: 16, amount }] },
    })
    assert.equal(result.amountLabel, "原实付")
    assert.equal(result.heroSummary, "已退 待核对 · 退款后保留 0 浪花")
  }
  for (const remaining_amount of invalidAmounts) {
    const result = bossRefundLabels({
      ...cancelledRefundedOrder,
      refund_summary: { ...realRefundSummary, remaining_amount },
    })
    assert.equal(result.amountLabel, "原实付")
    assert.equal(result.heroSummary, "已退 100 浪花 · 退款后保留 待核对")
  }
  const missing = bossRefundLabels({ ...cancelledRefundedOrder })
  assert.equal(missing.amountLabel, "原实付")
  assert.equal(missing.heroSummary, "已退 待核对 · 退款后保留 待核对")
  const empty = bossRefundLabels({ ...cancelledRefundedOrder, refund_summary: {} })
  assert.equal(empty.amountLabel, "原实付")
  assert.equal(empty.heroSummary, "已退 待核对 · 退款后保留 待核对")
})

test("双人按时原席待核与直付、待支付订单保持待核对", () => {
  const dualHourly = bossRefundLabels({
    ...hourlyOrder,
    reservation_origin: undefined,
    refund_summary: unknownSummary,
  })
  assert.equal(dualHourly.amountLabel, "原实付")
  assert.equal(dualHourly.heroSummary, "已退 待核对 · 退款后保留 待核对")
  for (const order of [
    { ...cancelledRefundedOrder, payment_display: { kind: "DIRECT_TEST" } },
    { ...cancelledRefundedOrder, payment_status: "UNPAID" },
  ]) {
    const result = bossRefundLabels({ ...order, refund_summary: realRefundSummary })
    assert.equal(result.amountLabel, "待核对金额")
    assert.equal(result.heroSummary, null)
  }
})

test("正常未退款订单保持本单实付且不展示退款摘要行", () => {
  const result = bossRefundLabels({
    ...cancelledRefundedOrder,
    status: "IN_SERVICE",
    payment_status: "PAID",
  })
  assert.equal(result.amountLabel, "本单实付")
  assert.equal(result.heroSummary, null)
})
