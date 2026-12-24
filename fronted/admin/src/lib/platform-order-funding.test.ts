/// <reference types="node" />
import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import {
  OrderFundingContractError,
  allocatablePassUnits,
  clearServiceAllocationIntent,
  formatCoinAmount,
  formatExactCoinAmount,
  formatResolvedCoin,
  fundingClaimBalanceInUnits,
  orderFundingDetailPath,
  orderFundingQueuePath,
  orderFundingStatusLabel,
  parseOrderFundingDetail,
  parseOrderFundingQueue,
  parseServiceAllocationResponse,
  persistServiceAllocationIntent,
  pointsOperationAmount,
  pointsOperationStatusLabel,
  pointsFundingRecoverPath,
  readServiceAllocationIntent,
  receiptAllocatedAmount,
  receiptUnallocatedAmount,
  reconciliationScopeMatches,
  refundRemainingAmount,
  refundShortfallAmount,
  resolveServiceAllocation,
  serviceAllocationIntentKey,
  serviceAllocationPath,
  serviceAllocationPayload,
  validatePassAllocation,
  validateServiceAllocation,
  type FundingClaimSource,
  type ServiceAllocationIntent,
  type ServiceAllocationOperationSource,
  type ServiceAllocationReconciliationSource,
} from "./platform-order-funding.ts"

const storedValues = new Map<string, string>()
let storageFails = false
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage")
Object.defineProperty(globalThis, "sessionStorage", {
  configurable: true,
  value: {
    getItem: (key: string) => {
      if (storageFails) throw new Error("storage failed")
      return storedValues.get(key) ?? null
    },
    setItem: (key: string, value: string) => {
      if (storageFails) throw new Error("storage failed")
      storedValues.set(key, value)
    },
    removeItem: (key: string) => {
      if (storageFails) throw new Error("storage failed")
      storedValues.delete(key)
    },
  },
})
afterEach(() => {
  storedValues.clear()
  storageFails = false
})
after(() => {
  if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage)
  else Reflect.deleteProperty(globalThis, "sessionStorage")
})

const ACTOR = "11111111-1111-4111-8111-111111111111"
const OTHER_ACTOR = "22222222-2222-4222-8222-222222222222"
const CLAIM_ID = "33333333-3333-4333-8333-333333333333"
const REQUEST_ID = "44444444-4444-4444-8444-444444444444"
const REQUEST_ID_2 = "55555555-5555-4555-8555-555555555555"
const OPERATION_ID = "66666666-6666-4666-8666-666666666666"
const OPERATION_ID_2 = "77777777-7777-4777-8777-777777777777"

function fundingRow(overrides: Record<string, unknown> = {}) {
  return {
    order_id: 12,
    order_no: "PILOT202612010001",
    order_status: "IN_SERVICE",
    payment_status: "PAID",
    funding_status: "NEEDS_FUNDING",
    required_units: 800,
    allocated_units: 300,
    remaining_units: 500,
    ...overrides,
  }
}

function fundingQueue(overrides: Record<string, unknown> = {}) {
  return {
    store_slug: "shenglang",
    list: [fundingRow()],
    scanned: 1,
    has_more: false,
    next_after_id: null,
    ...overrides,
  }
}

function fundingDetail(overrides: Record<string, unknown> = {}) {
  return {
    order_id: 12,
    store_slug: "shenglang",
    required_units: 800,
    allocated_units: 800,
    remaining_units: 0,
    fully_funded: true,
    ...overrides,
  }
}

void test("到账与退款优先按百分位字段显示，null 不回落，缺字段才按旧十分位", () => {
  const preciseReceipt = {
    allocated_amount: 2500,
    unallocated_amount: 2500,
    allocated_coin_hundredths: 250,
    unallocated_coin_hundredths: 250,
  }
  assert.deepEqual(receiptAllocatedAmount(preciseReceipt), { known: true, units: 100, value: 250 })
  assert.equal(formatResolvedCoin(receiptAllocatedAmount(preciseReceipt), "浪花"), "2 浪花")
  assert.deepEqual(receiptUnallocatedAmount(preciseReceipt), { known: true, units: 100, value: 250 })
  assert.equal(allocatablePassUnits(receiptUnallocatedAmount(preciseReceipt)), 25)

  const legacyReceipt = { allocated_amount: 250, unallocated_amount: 250 }
  assert.deepEqual(receiptAllocatedAmount(legacyReceipt), { known: true, units: 10, value: 250 })
  assert.equal(formatResolvedCoin(receiptAllocatedAmount(legacyReceipt), "浪花"), "25 浪花")
  assert.equal(allocatablePassUnits(receiptUnallocatedAmount(legacyReceipt)), 250)

  const unknownReceipt = {
    allocated_amount: 999,
    unallocated_amount: 999,
    allocated_coin_hundredths: null,
    unallocated_coin_hundredths: null,
  }
  assert.deepEqual(receiptUnallocatedAmount(unknownReceipt), { known: false })
  assert.equal(formatResolvedCoin(receiptUnallocatedAmount(unknownReceipt), "浪花"), "待核对")
  assert.equal(allocatablePassUnits(receiptUnallocatedAmount(unknownReceipt)), null)

  const malformedReceipt = { unallocated_amount: 999, unallocated_coin_hundredths: "100" }
  assert.deepEqual(receiptUnallocatedAmount(malformedReceipt), { known: false })

  const preciseRefund = {
    shortfall_amount: 220,
    allocated_amount: 20,
    remaining_amount: 20,
    shortfall_coin_hundredths: 2200,
    remaining_coin_hundredths: 15,
  }
  assert.deepEqual(refundShortfallAmount(preciseRefund), { known: true, units: 100, value: 2200 })
  assert.deepEqual(refundRemainingAmount(preciseRefund), { known: true, units: 100, value: 15 })
  assert.equal(allocatablePassUnits(refundRemainingAmount(preciseRefund)), 1)

  const unknownRefund = {
    shortfall_amount: 220,
    allocated_amount: 20,
    remaining_amount: 20,
    shortfall_coin_hundredths: null,
    remaining_coin_hundredths: null,
  }
  assert.deepEqual(refundShortfallAmount(unknownRefund), { known: false })
  assert.deepEqual(refundRemainingAmount(unknownRefund), { known: false })
  const legacyRefund = { shortfall_amount: 220, allocated_amount: 20, remaining_amount: 20 }
  assert.deepEqual(refundShortfallAmount(legacyRefund), { known: true, units: 10, value: 220 })
  assert.equal(formatResolvedCoin(refundRemainingAmount(legacyRefund), "浪花"), "2 浪花")
})

void test("通行证分配维持整分十分位，精确尾数不足一分或未知状态不得提交", () => {
  const preciseReceipt = { unallocated_coin_hundredths: 15 }
  const legacyRefund = { remaining_amount: 5 }
  assert.deepEqual(
    validatePassAllocation("0.1", receiptUnallocatedAmount(preciseReceipt), refundRemainingAmount(legacyRefund), "OK"),
    { ok: true, amount: 1 },
  )
  const overTail = validatePassAllocation("0.2", receiptUnallocatedAmount(preciseReceipt), refundRemainingAmount(legacyRefund), "OK")
  assert.equal(overTail.ok, false)
  if (!overTail.ok) assert.match(overTail.message, /分/)

  const tailOnlyReceipt = { unallocated_coin_hundredths: 5, unallocated_amount: 1000 }
  const tailOnlyRefund = { remaining_coin_hundredths: 5, remaining_amount: 1000 }
  assert.equal(allocatablePassUnits(receiptUnallocatedAmount(tailOnlyReceipt)), 0)
  assert.equal(
    validatePassAllocation("0.1", receiptUnallocatedAmount(tailOnlyReceipt), refundRemainingAmount(tailOnlyRefund), "OK").ok,
    false,
  )

  const unknownReceipt = { unallocated_coin_hundredths: null, unallocated_amount: 1000 }
  assert.equal(allocatablePassUnits(receiptUnallocatedAmount(unknownReceipt)), null)
  assert.equal(
    validatePassAllocation("0.1", receiptUnallocatedAmount(unknownReceipt), refundRemainingAmount(legacyRefund), "OK").ok,
    false,
  )
  assert.equal(
    validatePassAllocation("0.1", receiptUnallocatedAmount(preciseReceipt), refundRemainingAmount(legacyRefund), "PENDING").ok,
    false,
  )
  assert.equal(
    validatePassAllocation("0.1", receiptUnallocatedAmount(preciseReceipt), refundRemainingAmount(legacyRefund), "REVIEW").ok,
    false,
  )

  const legacyReceipt = { unallocated_amount: 25 }
  const legacyRefundLimit = { remaining_amount: 20 }
  assert.deepEqual(
    validatePassAllocation("2", receiptUnallocatedAmount(legacyReceipt), refundRemainingAmount(legacyRefundLimit), "OK"),
    { ok: true, amount: 20 },
  )
  assert.equal(
    validatePassAllocation("2.1", receiptUnallocatedAmount(legacyReceipt), refundRemainingAmount(legacyRefundLimit), "OK").ok,
    false,
  )
  for (const bad of ["", "0", "-1", "1.23", "abc", "10000000000"]) {
    assert.equal(
      validatePassAllocation(bad, receiptUnallocatedAmount(legacyReceipt), refundRemainingAmount(legacyRefundLimit), "OK").ok,
      false,
      bad,
    )
  }
})

void test("订单补资队列严格校验默认单位、整数、非负与金额守恒，失败不当零", () => {
  const legacy = parseOrderFundingQueue(fundingQueue(), { slug: "shenglang", afterId: 0 })
  assert.equal(legacy.rows[0]?.coinUnitsPerCoin, 10)
  assert.equal(legacy.rows[0]?.requiredUnits, 800)
  assert.equal(legacy.rows[0]?.allocatedUnits, 300)
  assert.equal(legacy.rows[0]?.remainingUnits, 500)

  const precise = parseOrderFundingQueue(
    fundingQueue({ list: [fundingRow({ required_units: 65, allocated_units: 0, remaining_units: 65, coin_units_per_coin: 100 })] }),
    { slug: "shenglang", afterId: 0 },
  )
  assert.equal(precise.rows[0]?.coinUnitsPerCoin, 100)
  assert.equal(precise.rows[0]?.remainingUnits, 65)

  const review = parseOrderFundingQueue(
    fundingQueue({ list: [fundingRow({ funding_status: "REVIEW", required_units: null, allocated_units: null, remaining_units: null })] }),
    { slug: "shenglang", afterId: 0 },
  )
  assert.equal(review.rows[0]?.fundingStatus, "REVIEW")
  assert.equal(review.rows[0]?.remainingUnits, null)
  assert.equal(orderFundingStatusLabel(review.rows[0]?.fundingStatus || "REVIEW", review.rows[0]?.remainingUnits ?? null), "待核对")

  const invalidRows: Array<Record<string, unknown>> = [
    fundingRow({ coin_units_per_coin: 1 }),
    fundingRow({ coin_units_per_coin: "100" }),
    fundingRow({ coin_units_per_coin: null }),
    fundingRow({ required_units: -1 }),
    fundingRow({ required_units: 1.5 }),
    fundingRow({ required_units: Number.MAX_SAFE_INTEGER + 1 }),
    fundingRow({ allocated_units: 801, remaining_units: -1 }),
    fundingRow({ required_units: 800, allocated_units: 300, remaining_units: 400 }),
    fundingRow({ required_units: "800" }),
    fundingRow({ order_no: "" }),
    fundingRow({ funding_status: "OK" }),
    fundingRow({ funding_status: "REVIEW", required_units: 0, allocated_units: 0, remaining_units: 0 }),
    { ...fundingRow(), extra: true },
  ]
  for (const row of invalidRows) {
    assert.throws(() => parseOrderFundingQueue(fundingQueue({ list: [row] }), { slug: "shenglang", afterId: 0 }), OrderFundingContractError)
  }
  assert.throws(() => parseOrderFundingQueue(fundingQueue({ store_slug: "xinan" }), { slug: "shenglang", afterId: 0 }), /门店/)
  assert.throws(() => parseOrderFundingQueue(fundingQueue({ list: [fundingRow()] }), { slug: "Bad_Slug", afterId: 0 }), /门店标识/)
})

void test("队列按 next_after_id 分页接受中间空页并拒绝异常游标", () => {
  const emptyMiddle = parseOrderFundingQueue(
    fundingQueue({ list: [], scanned: 20, has_more: true, next_after_id: 45 }),
    { slug: "shenglang", afterId: 0 },
  )
  assert.equal(emptyMiddle.rows.length, 0)
  assert.equal(emptyMiddle.hasMore, true)
  assert.equal(emptyMiddle.nextAfterId, 45)

  for (const bad of [
    fundingQueue({ list: [], scanned: 20, has_more: true, next_after_id: 0 }),
    fundingQueue({ list: [], scanned: 20, has_more: true, next_after_id: null }),
    fundingQueue({ list: [], scanned: 20, has_more: false, next_after_id: 45 }),
    fundingQueue({ list: [], scanned: -1, has_more: false, next_after_id: null }),
    fundingQueue({ list: [fundingRow({ order_id: 12 }), fundingRow({ order_id: 12 })], has_more: false, next_after_id: null }),
    fundingQueue({ list: [fundingRow({ order_id: 12 })], has_more: true, next_after_id: 11 }),
  ]) {
    assert.throws(() => parseOrderFundingQueue(bad, { slug: "shenglang", afterId: 0 }), OrderFundingContractError)
  }
  assert.throws(
    () => parseOrderFundingQueue(fundingQueue({ list: [fundingRow({ order_id: 3 })] }), { slug: "shenglang", afterId: 3 }),
    OrderFundingContractError,
  )
})

void test("订单详情核验当前店、订单与金额，剩余零显示已补齐，待核对不显示零", () => {
  const detail = parseOrderFundingDetail(fundingDetail(), { slug: "shenglang", orderId: 12 })
  assert.equal(detail.coinUnitsPerCoin, 10)
  assert.equal(detail.fullyFunded, true)
  assert.equal(orderFundingStatusLabel("REVIEW", detail.remainingUnits), "已补齐")
  assert.equal(
    orderFundingStatusLabel("NEEDS_FUNDING", detail.remainingUnits),
    "已补齐",
  )
  const precise = parseOrderFundingDetail(
    fundingDetail({ required_units: 65, allocated_units: 30, remaining_units: 35, fully_funded: false, coin_units_per_coin: 100 }),
    { slug: "shenglang", orderId: 12 },
  )
  assert.equal(precise.coinUnitsPerCoin, 100)
  assert.equal(orderFundingStatusLabel("REVIEW", precise.remainingUnits), "待核对")
  assert.equal(orderFundingStatusLabel("NEEDS_FUNDING", null), "待核对")
  assert.equal(orderFundingStatusLabel("NEEDS_FUNDING", 500), "需补资")

  assert.throws(() => parseOrderFundingDetail(fundingDetail({ store_slug: "xinan" }), { slug: "shenglang", orderId: 12 }), /门店/)
  assert.throws(() => parseOrderFundingDetail(fundingDetail({ order_id: 13 }), { slug: "shenglang", orderId: 12 }), /订单/)
  for (const bad of [
    fundingDetail({ required_units: 800, allocated_units: 700, remaining_units: 99 }),
    fundingDetail({ fully_funded: false }),
    fundingDetail({ required_units: null }),
    fundingDetail({ coin_units_per_coin: 1 }),
    fundingDetail({ order_id: 12, extra: true }),
  ]) {
    assert.throws(() => parseOrderFundingDetail(bad, { slug: "shenglang", orderId: 12 }), OrderFundingContractError)
  }
})

void test("订单补资路径绑定本店与安全游标，拒绝错误门店、订单和越界分页", () => {
  assert.equal(orderFundingQueuePath("shenglang", 0), "points-funding/shenglang/orders?after_id=0&limit=20")
  assert.equal(orderFundingQueuePath("shenglang", 45, 20), "points-funding/shenglang/orders?after_id=45&limit=20")
  assert.equal(orderFundingDetailPath("shenglang", 12), "points-funding/shenglang/orders/12")
  for (const slug of ["", "Shenglang", "bad_slug", "../xinan"]) {
    assert.throws(() => orderFundingQueuePath(slug, 0), /门店标识/)
    assert.throws(() => orderFundingDetailPath(slug, 12), /门店标识/)
  }
  for (const afterId of [-1, 1.5, Number.MAX_SAFE_INTEGER + 1, Number.NaN]) {
    assert.throws(() => orderFundingQueuePath("shenglang", afterId), /分页游标/)
  }
  for (const limit of [0, 51, 1.5]) {
    assert.throws(() => orderFundingQueuePath("shenglang", 0, limit), /每页数量/)
  }
  for (const orderId of [0, -1, 1.5, Number.MAX_SAFE_INTEGER + 1]) {
    assert.throws(() => orderFundingDetailPath("shenglang", orderId), /订单编号/)
  }
})

void test("订单补资操作对账结果区分待核对、作废、拒绝和已完成，且不视为结算成功", () => {
  assert.deepEqual(pointsOperationStatusLabel("PENDING"), { label: "待核对", tone: "warning" })
  assert.deepEqual(pointsOperationStatusLabel("REVIEW"), { label: "待核对", tone: "warning" })
  assert.deepEqual(pointsOperationStatusLabel("UNKNOWN"), { label: "待核对", tone: "warning" })
  assert.deepEqual(pointsOperationStatusLabel("VOIDED"), { label: "已作废", tone: "muted" })
  assert.deepEqual(pointsOperationStatusLabel("REJECTED"), { label: "已拒绝", tone: "destructive" })
  const completed = pointsOperationStatusLabel("COMPLETED")
  assert.equal(completed.label.includes("已完成"), true)
  assert.notEqual(completed.tone, "success")
  assert.equal(completed.label.includes("结算成功"), false)

  assert.deepEqual(pointsOperationAmount({ amount: 500 }), { known: true, units: 10, value: 500 })
  assert.deepEqual(pointsOperationAmount({ amount: 6500, coin_units_per_coin: 100 }), { known: true, units: 100, value: 6500 })
  assert.equal(formatCoinAmount(6500, 100, "浪花"), "65 浪花")
  assert.equal(formatCoinAmount(null, 10, "浪花"), "待核对")
  assert.deepEqual(pointsOperationAmount({ amount: 500, coin_units_per_coin: 1 }), { known: false })
  assert.deepEqual(pointsOperationAmount({ amount: 500, coin_units_per_coin: null }), { known: false })
  assert.deepEqual(pointsOperationAmount({ amount: null }), { known: false })
  assert.deepEqual(pointsOperationAmount(null), { known: false })
})

void test("订单补资按原单单位整数校验真实缺口与到账余额，未知或跨单位尾数不得超分", () => {
  const preciseOrder = { coinUnitsPerCoin: 100 as const, remainingUnits: 65 }
  const receiptAfterPass = { allocated_coin_hundredths: 10, unallocated_coin_hundredths: 80 - 10 }
  assert.deepEqual(receiptUnallocatedAmount(receiptAfterPass), { known: true, units: 100, value: 70 })
  assert.deepEqual(
    validateServiceAllocation("0.24", preciseOrder, receiptUnallocatedAmount(receiptAfterPass), "OK"),
    { ok: true, amount: 24 },
  )
  const afterFirst = { allocated_coin_hundredths: 34, unallocated_coin_hundredths: 70 - 24 }
  assert.deepEqual(
    validateServiceAllocation("0.41", { coinUnitsPerCoin: 100, remainingUnits: 41 }, receiptUnallocatedAmount(afterFirst), "OK"),
    { ok: true, amount: 41 },
  )
  const afterSecond = { allocated_coin_hundredths: 75, unallocated_coin_hundredths: 70 - 24 - 41 }
  assert.deepEqual(receiptUnallocatedAmount(afterSecond), { known: true, units: 100, value: 5 })
  assert.equal(
    validateServiceAllocation("0.05", { coinUnitsPerCoin: 100, remainingUnits: 0 }, receiptUnallocatedAmount(afterSecond), "OK").ok,
    false,
  )
  assert.equal(validateServiceAllocation("0.66", preciseOrder, receiptUnallocatedAmount(receiptAfterPass), "OK").ok, false)
  assert.equal(validateServiceAllocation("0.71", preciseOrder, receiptUnallocatedAmount(receiptAfterPass), "OK").ok, false)
  assert.equal(formatExactCoinAmount(65, 100, "浪花"), "0.65 浪花")
  assert.equal(formatExactCoinAmount(5, 100, "浪花"), "0.05 浪花")
  assert.equal(formatExactCoinAmount(6500, 100, "浪花"), "65 浪花")

  const legacyReceipt = { unallocated_amount: 7 }
  assert.deepEqual(receiptUnallocatedAmount(legacyReceipt), { known: true, units: 10, value: 7 })
  assert.deepEqual(
    validateServiceAllocation("0.24", preciseOrder, receiptUnallocatedAmount(legacyReceipt), "OK"),
    { ok: true, amount: 24 },
  )
  assert.equal(validateServiceAllocation("0.71", preciseOrder, receiptUnallocatedAmount(legacyReceipt), "OK").ok, false)

  const unknownReceipt = { unallocated_amount: 70, unallocated_coin_hundredths: null }
  assert.deepEqual(receiptUnallocatedAmount(unknownReceipt), { known: false })
  assert.equal(validateServiceAllocation("0.24", preciseOrder, receiptUnallocatedAmount(unknownReceipt), "OK").ok, false)

  const tailReceipt = { unallocated_coin_hundredths: 15 }
  assert.equal(
    validateServiceAllocation("0.1", { coinUnitsPerCoin: 10, remainingUnits: 10 }, receiptUnallocatedAmount(tailReceipt), "OK").ok,
    true,
  )
  assert.equal(
    validateServiceAllocation("0.2", { coinUnitsPerCoin: 10, remainingUnits: 10 }, receiptUnallocatedAmount(tailReceipt), "OK").ok,
    false,
  )
  const legacySmall = { unallocated_amount: 1 }
  assert.equal(validateServiceAllocation("0.1", preciseOrder, receiptUnallocatedAmount(legacySmall), "OK").ok, true)
  assert.equal(validateServiceAllocation("0.11", preciseOrder, receiptUnallocatedAmount(legacySmall), "OK").ok, false)
  assert.equal(
    validateServiceAllocation("0.1", { coinUnitsPerCoin: 10, remainingUnits: 10 }, receiptUnallocatedAmount({ unallocated_coin_hundredths: 5 }), "OK").ok,
    false,
  )
  assert.equal(validateServiceAllocation("0.24", preciseOrder, receiptUnallocatedAmount(receiptAfterPass), "PENDING").ok, false)
  assert.equal(validateServiceAllocation("0.24", preciseOrder, receiptUnallocatedAmount(receiptAfterPass), "REVIEW").ok, false)
  assert.equal(validateServiceAllocation("0.24", { coinUnitsPerCoin: 100, remainingUnits: 0 }, receiptUnallocatedAmount(receiptAfterPass), "OK").ok, false)
  assert.equal(
    validateServiceAllocation("214748364.8", { coinUnitsPerCoin: 10, remainingUnits: 2147483647 }, receiptUnallocatedAmount({ unallocated_amount: 2147483647 }), "OK").ok,
    false,
  )
})

void test("订单补资核对按账号、门店、到账与结果全字段判断，错店、未知、重放和 PENDING 不误判成功", () => {
  const intent: ServiceAllocationIntent = {
    version: 1, actor: ACTOR, slug: "shenglang", claimId: CLAIM_ID, requestId: REQUEST_ID,
    orderId: 12, amount: 24, coinUnitsPerCoin: 100,
  }
  const receipt = {
    id: 9, external_reference: "TX-1", verified_at: "2026-12-01T00:00:00+00:00",
    unallocated_coin_hundredths: 70,
  }
  const claim: FundingClaimSource = { claim_id: CLAIM_ID, status: "RECORDED", receipt }
  const result = { receipt_id: 9, allocation_id: 77, order_id: 12, amount: 24, coin_units_per_coin: 100 }
  const operation = (overrides: Partial<ServiceAllocationOperationSource> = {}): ServiceAllocationOperationSource => ({
    operation_id: OPERATION_ID, request_id: REQUEST_ID, claim_id: CLAIM_ID, actor_id: ACTOR,
    status: "COMPLETED", result, rejection_message: null, ...overrides,
  })
  const view = (overrides: Partial<ServiceAllocationReconciliationSource> = {}): ServiceAllocationReconciliationSource => ({
    slug: "shenglang", status: "OK", claims: [claim], points_operations: [operation()], ...overrides,
  })

  assert.equal(reconciliationScopeMatches(view(), "shenglang"), true)
  assert.equal(reconciliationScopeMatches(view({ slug: "xinan" }), "shenglang"), false)
  assert.equal(fundingClaimBalanceInUnits(claim, 100), 70)
  assert.deepEqual(resolveServiceAllocation(view(), intent), {
    kind: "COMPLETED", operationId: OPERATION_ID, receiptId: 9, allocationId: 77,
  })
  assert.equal(resolveServiceAllocation(view({ slug: "xinan" }), intent).kind, "CONFLICT")
  for (const changed of [
    { ...result, amount: 25 },
    { ...result, order_id: 13 },
    { ...result, receipt_id: 10 },
    { ...result, coin_units_per_coin: 10 },
    { receipt_id: 9, allocation_id: 77, order_id: 12, amount: 24 },
    { ...result, extra: true },
  ]) {
    assert.equal(
      resolveServiceAllocation(view({ points_operations: [operation({ result: changed })] }), intent).kind,
      "CONFLICT",
    )
  }
  assert.equal(
    resolveServiceAllocation(view({ points_operations: [operation({ actor_id: OTHER_ACTOR })] }), intent).kind,
    "CONFLICT",
  )
  assert.equal(
    resolveServiceAllocation(view({ points_operations: [operation(), operation({ operation_id: OPERATION_ID_2 })] }), intent).kind,
    "CONFLICT",
  )
  assert.deepEqual(resolveServiceAllocation(view({ points_operations: [] }), intent), { kind: "NOT_FOUND" })
  assert.equal(resolveServiceAllocation(view({ points_operations: [], status: "PENDING" }), intent).kind, "REVIEW")
  assert.deepEqual(
    resolveServiceAllocation(view({ points_operations: [operation({ status: "PENDING", result: null })] }), intent),
    { kind: "PENDING", operationId: OPERATION_ID },
  )
  assert.equal(
    resolveServiceAllocation(view({ points_operations: [operation({ status: "REVIEW", result: null })] }), intent).kind,
    "REVIEW",
  )
  assert.deepEqual(
    resolveServiceAllocation(view({ points_operations: [operation({ status: "REJECTED", result: null, rejection_message: "超额" })] }), intent),
    { kind: "REJECTED", message: "超额" },
  )
  assert.deepEqual(
    resolveServiceAllocation(view({ points_operations: [operation({ status: "VOIDED", result: null, rejection_message: "已作废" })] }), intent),
    { kind: "VOIDED", message: "已作废" },
  )
  assert.equal(
    fundingClaimBalanceInUnits({ ...claim, receipt: { ...receipt, unallocated_coin_hundredths: null, unallocated_amount: 7 } }, 100),
    null,
  )
  assert.equal(fundingClaimBalanceInUnits({ ...claim, receipt: { ...receipt, verified_at: null } }, 100), null)
})

void test("订单补资分配请求只含约定字段，回执全字段匹配且省略单位按 10 核对", () => {
  const intent: ServiceAllocationIntent = {
    version: 1, actor: ACTOR, slug: "shenglang", claimId: CLAIM_ID, requestId: REQUEST_ID,
    orderId: 12, amount: 24, coinUnitsPerCoin: 100,
  }
  assert.deepEqual(serviceAllocationPayload(intent), {
    request_id: REQUEST_ID, order_id: 12, amount: 24, coin_units_per_coin: 100,
  })
  assert.deepEqual(Object.keys(serviceAllocationPayload(intent)).sort(), [
    "amount", "coin_units_per_coin", "order_id", "request_id",
  ])
  const response = {
    operation_id: OPERATION_ID, status: "COMPLETED", receipt_id: 9, allocation_id: 77,
    order_id: 12, amount: 24, coin_units_per_coin: 100,
  }
  const expected = { receiptId: 9, orderId: 12, amount: 24, coinUnitsPerCoin: 100 as const }
  assert.deepEqual(parseServiceAllocationResponse(response, expected), {
    operationId: OPERATION_ID, status: "COMPLETED", receiptId: 9, allocationId: 77,
    orderId: 12, amount: 24, coinUnitsPerCoin: 100,
  })
  const legacy = {
    operation_id: OPERATION_ID, status: "COMPLETED", receipt_id: 9, allocation_id: 77, order_id: 12, amount: 24,
  }
  assert.equal(
    parseServiceAllocationResponse(legacy, { ...expected, coinUnitsPerCoin: 10 }).coinUnitsPerCoin,
    10,
  )
  assert.throws(() => parseServiceAllocationResponse(legacy, expected), OrderFundingContractError)
  assert.throws(
    () => parseServiceAllocationResponse(response, { ...expected, operationId: OPERATION_ID_2 }),
    OrderFundingContractError,
  )
  for (const bad of [
    { ...response, status: "PENDING" },
    { ...response, order_id: 13 },
    { ...response, amount: 25 },
    { ...response, receipt_id: 10 },
    { ...response, allocation_id: 0 },
    { ...response, coin_units_per_coin: 10 },
    { ...response, extra: true },
    { ...legacy, coin_units_per_coin: null },
  ]) {
    assert.throws(() => parseServiceAllocationResponse(bad, expected), OrderFundingContractError)
  }
  assert.equal(
    serviceAllocationPath("shenglang", CLAIM_ID),
    `pass-refund-repayments/shenglang/${CLAIM_ID}/service-allocation`,
  )
  assert.equal(pointsFundingRecoverPath("shenglang", OPERATION_ID), `points-funding/shenglang/${OPERATION_ID}/recover`)
  assert.throws(() => serviceAllocationPath("Bad_Slug", CLAIM_ID), /门店标识/)
  assert.throws(() => serviceAllocationPath("shenglang", "bad"), /到账记录编号/)
  assert.throws(() => pointsFundingRecoverPath("shenglang", "bad"), /操作编号/)
})

void test("订单补资待核对意图绑定账号门店，只清除匹配请求并拦截存储异常", () => {
  const intent: ServiceAllocationIntent = {
    version: 1, actor: ACTOR, slug: "shenglang", claimId: CLAIM_ID, requestId: REQUEST_ID,
    orderId: 12, amount: 24, coinUnitsPerCoin: 100,
  }
  const key = serviceAllocationIntentKey(ACTOR, "shenglang")
  const otherKey = `pilot:pass-repayment:pending:${ACTOR}:shenglang`
  storedValues.set(otherKey, "other")
  assert.deepEqual(readServiceAllocationIntent(ACTOR, "shenglang"), { intent: null, error: "" })
  assert.equal(persistServiceAllocationIntent(intent), true)
  assert.deepEqual(readServiceAllocationIntent(ACTOR, "shenglang"), { intent, error: "" })
  assert.equal(storedValues.has(key), true)
  assert.deepEqual(readServiceAllocationIntent(OTHER_ACTOR, "shenglang"), { intent: null, error: "" })
  assert.deepEqual(readServiceAllocationIntent(ACTOR, "xinan"), { intent: null, error: "" })
  assert.equal(clearServiceAllocationIntent({ ...intent, requestId: REQUEST_ID_2 }), false)
  assert.equal(storedValues.get(key), JSON.stringify(intent))
  assert.equal(clearServiceAllocationIntent(intent), true)
  assert.equal(storedValues.has(key), false)
  assert.equal(storedValues.get(otherKey), "other")
  storedValues.set(key, "{")
  assert.match(readServiceAllocationIntent(ACTOR, "shenglang").error, /无法读取/)
  storageFails = true
  assert.equal(persistServiceAllocationIntent(intent), false)
  assert.match(readServiceAllocationIntent(ACTOR, "shenglang").error, /无法读取/)
  storageFails = false
  assert.equal(persistServiceAllocationIntent(intent), true)
  assert.equal(readServiceAllocationIntent(ACTOR, "shenglang").intent?.requestId, REQUEST_ID)
})
