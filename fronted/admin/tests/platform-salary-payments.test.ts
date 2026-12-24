import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import {
  SalaryReceiptError,
  buildSalaryPaymentPayload,
  buildSalarySeparationPayload,
  buildSalarySupplementPayload,
  buildSalarySupplementPaymentPayload,
  createPendingSalaryPayment,
  createPendingSalarySeparation,
  createPendingSalarySupplement,
  createPendingSalarySupplementPayment,
  currentSalaryMonth,
  employeeSalaryRows,
  fenToYuanText,
  filterSalaryPayments,
  forgetPendingSalaryWrite,
  parsePositiveYuanToFen,
  parseSalaryAccountNames,
  parseSalaryMonth,
  parseSalaryPayments,
  parseSalarySeparation,
  parseSalarySupplementPayments,
  parseSalarySupplements,
  platformSalaryPaymentsAccess,
  readPendingSalaryWrites,
  rememberPendingSalaryWrite,
  salaryPaymentState,
  salaryPendingKey,
  salaryToday,
  separationBlockers,
  verifySalaryPaymentReceipt,
  verifySalarySeparationReceipt,
  verifySalarySupplementPaymentReceipt,
  verifySalarySupplementReceipt,
} from "../src/lib/platform-salary-payments.ts"

const actor = "11111111-1111-4111-8111-111111111111"
const otherActor = "22222222-2222-4222-8222-222222222222"
const account = "33333333-3333-4333-8333-333333333333"
const paymentId = "44444444-4444-4444-8444-444444444444"
const supplementId = "55555555-5555-4555-8555-555555555555"
const requestId = "66666666-6666-4666-8666-666666666666"
const requestId2 = "77777777-7777-4777-8777-777777777777"
const separationId = "88888888-8888-4888-8888-888888888888"
const adjustmentId = "99999999-9999-4999-8999-999999999999"
const sessionId = "session-1"

const values = new Map<string, string>()
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage")
Object.defineProperty(globalThis, "sessionStorage", {
  configurable: true,
  value: {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
  },
})

afterEach(() => values.clear())
after(() => {
  if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage)
  else Reflect.deleteProperty(globalThis, "sessionStorage")
})

function paymentRow(overrides: Record<string, unknown> = {}) {
  return {
    id: paymentId,
    request_id: requestId,
    account_id: account,
    month: "2026-11",
    amount_fen: 12000,
    reference: "synthetic-transfer-1",
    paid_on: "2026-11-20",
    ...overrides,
  }
}

function supplementRow(overrides: Record<string, unknown> = {}) {
  return {
    id: supplementId,
    request_id: requestId,
    account_id: account,
    original_month: "2026-10",
    basis_reference: "missed-wage-evidence-1",
    reason: "离职核算后发现漏发工资",
    amount_fen: 5000,
    recognition_month: "2026-12",
    paid_fen: 2000,
    unpaid_fen: 3000,
    created_at: "2026-12-01T02:00:00+00:00",
    ...overrides,
  }
}

function separationState(overrides: Record<string, unknown> = {}) {
  return {
    has_salary_evidence: true,
    missing_periods: [],
    unpaid_salaries: [],
    refund_commission_debts: [],
    other_outstanding_adjustments: [],
    account_disabled: true,
    separated: false,
    ...overrides,
  }
}

test("只有全局 SUPER_ADMIN 或全局 FINANCE 获得平台公共薪资权限", () => {
  assert.equal(platformSalaryPaymentsAccess({ grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }] }), true)
  assert.equal(platformSalaryPaymentsAccess({ grants: [{ role: "FINANCE", scope_slug: "*" }] }), true)
  assert.equal(platformSalaryPaymentsAccess({ grants: [{ role: "FINANCE", scope_slug: "shenglang" }] }), false)
  assert.equal(platformSalaryPaymentsAccess({ grants: [{ role: "SUPER_ADMIN", scope_slug: "shenglang" }] }), false)
  assert.equal(platformSalaryPaymentsAccess({ grants: [{ role: "ORDER_VIEWER", scope_slug: "*" }] }), false)
  assert.equal(platformSalaryPaymentsAccess(null), false)
  assert.equal(platformSalaryPaymentsAccess({ grants: [] }), false)
})

test("金额输入按字符串精确换算为整数分，未知或非法金额不当作零", () => {
  assert.equal(parsePositiveYuanToFen("0.1"), 10)
  assert.equal(parsePositiveYuanToFen("132.00"), 13200)
  assert.equal(parsePositiveYuanToFen(" 12.3 "), 1230)
  assert.equal(parsePositiveYuanToFen("0"), null)
  assert.equal(parsePositiveYuanToFen("0.00"), null)
  assert.equal(parsePositiveYuanToFen("1.999"), null)
  assert.equal(parsePositiveYuanToFen("01"), null)
  assert.equal(parsePositiveYuanToFen("-1"), null)
  assert.equal(parsePositiveYuanToFen("10000000000.01"), null)
  assert.equal(fenToYuanText(0), "0.00")
  assert.equal(fenToYuanText(123), "1.23")
  assert.equal(fenToYuanText(1000000000000), "10000000000.00")
  assert.equal(currentSalaryMonth(new Date("2026-11-30T16:30:00Z")), "2026-12")
  assert.equal(salaryToday(new Date("2026-11-30T16:30:00Z")), "2026-12-01")
})

test("月份快照区分已确认、未确认、缺方案，金额未知保持待核对", () => {
  const parsed = parseSalaryMonth({
    month: "2026-11",
    roster: [account, otherActor],
    missing_plans: [otherActor],
    unconfirmed_accounts: [account],
    results: [
      { account_id: account, month: "2026-11", base_fen: 10000, performance_fen: 2000, confirmed: false,
        adjustment_increase_fen: null, adjustment_deduction_fen: null, net_fen: null, confirmed_at: null },
      { account_id: actor, month: "2026-11", base_fen: 30000, performance_fen: 5000, confirmed: true,
        adjustment_increase_fen: 1000, adjustment_deduction_fen: 2000, net_fen: 34000,
        confirmed_at: "2026-11-30T10:00:00+08:00" },
    ],
  }, "2026-11")
  const rows = employeeSalaryRows(parsed, { [account]: "张三" })
  assert.equal(rows.length, 3)
  const byId = new Map(rows.map(row => [row.accountId, row]))
  assert.equal(byId.get(account)?.status, "UNCONFIRMED")
  assert.equal(byId.get(account)?.label, "张三")
  assert.equal(byId.get(otherActor)?.status, "MISSING_PLAN")
  assert.equal(byId.get(actor)?.status, "CONFIRMED")
  assert.equal(byId.get(actor)?.netFen, 34000)
  assert.equal(byId.get(account)?.netFen, null)

  const payments = parseSalaryPayments({ results: [paymentRow({ account_id: actor })] })
  const known = salaryPaymentState(byId.get(actor)!, payments, "2026-11", true)
  assert.equal(known.status, "PARTIAL")
  assert.equal(known.remainingFen, 22000)
  assert.equal(known.paidFen, 12000)
  const unknown = salaryPaymentState(byId.get(actor)!, payments, "2026-11", false)
  assert.equal(unknown.paidFen, null)
  assert.equal(unknown.remainingFen, null)
  assert.equal(unknown.status, "PAYMENTS_UNKNOWN")
  const unconfirmed = salaryPaymentState(byId.get(account)!, [], "2026-11", true)
  assert.equal(unconfirmed.status, "UNCONFIRMED")
  assert.equal(unconfirmed.remainingFen, null)
  const over = salaryPaymentState(byId.get(actor)!, [paymentRow({ account_id: actor, amount_fen: 35000 })], "2026-11", true)
  assert.equal(over.status, "OVERPAID")
  assert.equal(over.remainingFen, null)
  assert.deepEqual(filterSalaryPayments(payments, actor, "2026-11").map(row => row.id), [paymentId])
  assert.equal(filterSalaryPayments(payments, actor, "2026-10").length, 0)
})

test("薪资响应拒绝格式异常、金额不一致、重复记录和未确认快照混入金额", () => {
  assert.throws(() => parseSalaryMonth({ month: "2026-10", roster: [], missing_plans: [], unconfirmed_accounts: [], results: [] }, "2026-11"), /格式异常/)
  assert.throws(() => parseSalaryMonth({
    month: "2026-11", roster: [], missing_plans: [], unconfirmed_accounts: [],
    results: [{ account_id: account, month: "2026-11", base_fen: 1, performance_fen: 0, confirmed: false,
      adjustment_increase_fen: 0, adjustment_deduction_fen: null, net_fen: null, confirmed_at: null }],
  }, "2026-11"), /格式异常/)
  assert.throws(() => parseSalaryPayments({ results: [paymentRow(), paymentRow()] }), /格式异常/)
  assert.throws(() => parseSalaryPayments({ results: [paymentRow({ amount_fen: 0 })] }), /格式异常/)
  assert.throws(() => parseSalaryPayments({ results: [paymentRow({ paid_on: "2026-02-30" })] }), /格式异常/)
  assert.throws(() => parseSalarySupplements({ results: [supplementRow({ unpaid_fen: 2999 })] }), /格式异常/)
  assert.throws(() => parseSalarySupplementPayments({ results: [{ ...paymentRow(), supplement_id: supplementId }] }, requestId), /格式异常|补发编号无效/)
  assert.throws(() => parseSalarySupplementPayments({
    results: [{ id: paymentId, request_id: requestId, supplement_id: supplementId, amount_fen: 0,
      reference: "supplement-payment-1", paid_on: "2026-12-02" }],
  }, supplementId), /格式异常/)
  assert.throws(() => parseSalarySeparation(separationState({
    unpaid_salaries: [{ month: "2026-10", net_fen: 100, paid_fen: 80, unpaid_fen: 30 }],
  })), /格式异常/)
  assert.throws(() => parseSalarySeparation(separationState({
    refund_commission_debts: [{ id: adjustmentId, kind: "CREDIT", remaining_fen: 100, source: "REFUND_COMMISSION" }],
  })), /格式异常/)
})

test("补发、补发付款和人员姓名响应按实际字段解析", () => {
  const supplements = parseSalarySupplements({ results: [supplementRow()] })
  assert.equal(supplements[0]?.original_month, "2026-10")
  assert.equal(supplements[0]?.unpaid_fen, 3000)
  const payments = parseSalarySupplementPayments({
    results: [{ id: paymentId, request_id: requestId, supplement_id: supplementId, amount_fen: 2000,
      reference: "supplement-payment-1", paid_on: "2026-12-02" }],
  }, supplementId)
  assert.equal(payments[0]?.amount_fen, 2000)
  const names = parseSalaryAccountNames({ results: [
    { id: account, username: "finance-a", nickname: "平台财务甲", phone: "13800000000", is_active: true, extra: 1 },
    { id: otherActor, username: "finance-b", nickname: "", phone: "13800000001", is_active: true },
  ] })
  assert.deepEqual(names, { [account]: "平台财务甲", [otherActor]: "finance-b" })
  assert.throws(() => parseSalaryAccountNames({ results: [{ id: account, username: "" }] }), /格式异常/)
})

test("离职结清核对列出阻断项，退款提成欠款仅提示核销不阻断", () => {
  const state = parseSalarySeparation(separationState({
    account_disabled: false,
    unpaid_salaries: [{ month: "2026-10", net_fen: 20000, paid_fen: 12000, unpaid_fen: 8000 }],
    refund_commission_debts: [{ id: adjustmentId, kind: "DEBIT", remaining_fen: 5000, source: "REFUND_COMMISSION" }],
    other_outstanding_adjustments: [{ id: paymentId, kind: "CREDIT", remaining_fen: 15000, source: "" }],
  }))
  const blockers = separationBlockers(state)
  assert.equal(blockers.length, 3)
  assert.match(blockers.join("；"), /账号尚未停用/)
  assert.match(blockers.join("；"), /2026-10 待付 ¥80.00/)
  assert.match(blockers.join("；"), /¥150.00/)
  assert.deepEqual(separationBlockers(parseSalarySeparation(separationState({
    refund_commission_debts: [{ id: adjustmentId, kind: "DEBIT", remaining_fen: 5000, source: "REFUND_COMMISSION" }],
  }))), [])
})

test("写请求构造只包含真实接口字段并严格校验确认、日期和凭证", () => {
  const payment = buildSalaryPaymentPayload({
    requestId, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "  synthetic-transfer-1  ", paidOn: "2026-11-20", today: "2026-11-21", paymentConfirmed: true,
  })
  assert.deepEqual(payment, {
    request_id: requestId, account_id: account, month: "2026-11", amount_fen: 12000,
    reference: "synthetic-transfer-1", paid_on: "2026-11-20", payment_confirmed: true,
  })
  assert.throws(() => buildSalaryPaymentPayload({
    requestId, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "ref", paidOn: "2026-11-20", today: "2026-11-21", paymentConfirmed: false,
  }), /确认/)
  assert.throws(() => buildSalaryPaymentPayload({
    requestId, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "ref", paidOn: "2026-11-22", today: "2026-11-21", paymentConfirmed: true,
  }), /不能晚于今天/)
  const supplement = buildSalarySupplementPayload({
    requestId, accountId: account, originalMonth: "", basisReference: " basis ",
    reason: " 漏发核对 ", amountFen: 5000,
  })
  assert.deepEqual(supplement, {
    request_id: requestId, account_id: account, original_month: null,
    basis_reference: "basis", reason: "漏发核对", amount_fen: 5000,
  })
  const supplementPayment = buildSalarySupplementPaymentPayload({
    requestId, amountFen: 3000, reference: "late-ref", paidOn: "2026-12-02",
    today: "2026-12-02", paymentConfirmed: true,
  })
  assert.deepEqual(supplementPayment, {
    request_id: requestId, amount_fen: 3000, reference: "late-ref",
    paid_on: "2026-12-02", payment_confirmed: true,
  })
  const separation = buildSalarySeparationPayload({
    requestId, endedOn: "2026-12-02", reason: "离职核对", today: "2026-12-02", scopeConfirmed: true,
  })
  assert.deepEqual(separation, {
    request_id: requestId, ended_on: "2026-12-02", reason: "离职核对", scope_confirmed: true,
  })
  assert.throws(() => buildSalarySeparationPayload({
    requestId, endedOn: "2026-12-02", reason: "", today: "2026-12-02", scopeConfirmed: true,
  }), /原因/)
  assert.throws(() => buildSalarySeparationPayload({
    requestId, endedOn: "2026-12-02", reason: "核对", today: "2026-12-02", scopeConfirmed: false,
  }), /确认/)
})

test("回执必须与原请求字段一致，不一致或格式异常不能清除原请求", () => {
  const payload = buildSalaryPaymentPayload({
    requestId, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "synthetic-transfer-1", paidOn: "2026-11-20", today: "2026-11-21", paymentConfirmed: true,
  })
  assert.equal(verifySalaryPaymentReceipt(payload, paymentRow()).id, paymentId)
  assert.throws(() => verifySalaryPaymentReceipt(payload, paymentRow({ amount_fen: 12001 })), SalaryReceiptError)
  assert.throws(() => verifySalaryPaymentReceipt(payload, paymentRow({ account_id: otherActor })), SalaryReceiptError)
  assert.throws(() => verifySalaryPaymentReceipt(payload, { ...paymentRow(), paid_on: undefined }), SalaryReceiptError)

  const supplementPayload = buildSalarySupplementPayload({
    requestId, accountId: account, originalMonth: "2026-10", basisReference: "missed-wage-evidence-1",
    reason: "离职核算后发现漏发工资", amountFen: 5000,
  })
  assert.equal(verifySalarySupplementReceipt(supplementPayload, supplementRow()).recognition_month, "2026-12")
  assert.throws(() => verifySalarySupplementReceipt(supplementPayload, supplementRow({ original_month: null })), SalaryReceiptError)
  assert.throws(() => verifySalarySupplementReceipt(supplementPayload, supplementRow({ unpaid_fen: 2999 })), SalaryReceiptError)

  const supplementPaymentPayload = buildSalarySupplementPaymentPayload({
    requestId, amountFen: 2000, reference: "supplement-payment-1", paidOn: "2026-12-02",
    today: "2026-12-02", paymentConfirmed: true,
  })
  const supplementPayment = {
    id: paymentId, request_id: requestId, supplement_id: supplementId, amount_fen: 2000,
    reference: "supplement-payment-1", paid_on: "2026-12-02",
  }
  assert.equal(verifySalarySupplementPaymentReceipt(supplementId, supplementPaymentPayload, supplementPayment).id, paymentId)
  assert.throws(() => verifySalarySupplementPaymentReceipt(otherActor, supplementPaymentPayload, supplementPayment), SalaryReceiptError)
  assert.throws(() => verifySalarySupplementPaymentReceipt(supplementId, supplementPaymentPayload, { ...supplementPayment, reference: "other" }), SalaryReceiptError)

  assert.deepEqual(verifySalarySeparationReceipt({ id: separationId, separated: true }), { id: separationId, separated: true })
  assert.throws(() => verifySalarySeparationReceipt({ id: separationId, separated: false }), SalaryReceiptError)
  assert.throws(() => verifySalarySeparationReceipt({ id: "bad", separated: true }), SalaryReceiptError)
})

test("待核对原请求按会话员工月份隔离保存，重复目标拒绝新编号", () => {
  const today = "2026-11-21"
  const payment = buildSalaryPaymentPayload({
    requestId, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "synthetic-transfer-1", paidOn: "2026-11-20", today, paymentConfirmed: true,
  })
  const pendingPayment = createPendingSalaryPayment(actor, sessionId, "张三", payment)
  const key = salaryPendingKey(actor, sessionId, account, "2026-11")
  assert.equal(key.includes(sessionId), true)
  assert.equal(readPendingSalaryWrites(key).length, 0)
  const saved = rememberPendingSalaryWrite(key, pendingPayment)
  assert.equal(saved.length, 1)
  assert.equal(saved[0]?.requestId, requestId)
  const restored = readPendingSalaryWrites(key)
  assert.deepEqual(restored[0], pendingPayment)

  const duplicatePayment = buildSalaryPaymentPayload({
    requestId: requestId2, accountId: account, month: "2026-11", amountFen: 12000,
    reference: "synthetic-transfer-2", paidOn: "2026-11-20", today, paymentConfirmed: true,
  })
  assert.throws(() => rememberPendingSalaryWrite(key, createPendingSalaryPayment(actor, sessionId, "张三", duplicatePayment)), /已有待核对/)
  const otherKey = salaryPendingKey(actor, sessionId, account, "2026-10")
  assert.equal(readPendingSalaryWrites(otherKey).length, 0)

  const supplementPayload = buildSalarySupplementPayload({
    requestId: requestId2, accountId: account, originalMonth: "", basisReference: "basis-1",
    reason: "漏发核对", amountFen: 5000,
  })
  const pendingSupplement = createPendingSalarySupplement(actor, sessionId, account, "张三", "2026-11", supplementPayload)
  const supplemented = rememberPendingSalaryWrite(key, pendingSupplement)
  assert.equal(supplemented.length, 2)
  const separationPayload = buildSalarySeparationPayload({
    requestId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", endedOn: "2026-11-21",
    reason: "离职核对", today, scopeConfirmed: true,
  })
  const withSeparation = rememberPendingSalaryWrite(key, createPendingSalarySeparation(
    actor, sessionId, account, "张三", "2026-11", separationPayload,
  ))
  assert.equal(withSeparation.length, 3)
  const otherSeparation = buildSalarySeparationPayload({
    requestId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", endedOn: "2026-11-21",
    reason: "离职核对", today, scopeConfirmed: true,
  })
  assert.throws(() => rememberPendingSalaryWrite(key, createPendingSalarySeparation(
    actor, sessionId, account, "张三", "2026-11", otherSeparation,
  )), /已有待核对/)
  assert.equal(readPendingSalaryWrites(key).length, 3)

  const remaining = forgetPendingSalaryWrite(key, requestId)
  assert.equal(remaining.length, 2)
  const afterSupplement = forgetPendingSalaryWrite(key, requestId2)
  assert.equal(afterSupplement.length, 1)
  assert.equal(forgetPendingSalaryWrite(key, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa").length, 0)
  assert.equal(readPendingSalaryWrites(key).length, 0)

  sessionStorage.setItem(key, "{broken")
  assert.throws(() => readPendingSalaryWrites(key), /无法读取/)
  values.clear()
  const supplementPaymentPayload = buildSalarySupplementPaymentPayload({
    requestId: requestId2, amountFen: 2000, reference: "late-ref", paidOn: "2026-11-20",
    today, paymentConfirmed: true,
  })
  assert.equal(rememberPendingSalaryWrite(key, createPendingSalarySupplementPayment(
    actor, sessionId, account, "张三", "2026-11", supplementId, supplementPaymentPayload,
  )).length, 1)
})
