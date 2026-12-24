/// <reference types="node" />
import assert from "node:assert/strict"
import { test } from "node:test"
import {
  buildCloseoutPayload,
  buildReemploymentPayload,
  buildReemploymentPlanPayload,
  closeoutMatches,
  findCloseoutSettlement,
  formatFenInput,
  parseCloseoutReceipt,
  parseConfirmedRunSnapshots,
  parsePerformanceWaiverPage,
  parseReemploymentPlanReceipt,
  parseReemploymentReceipt,
  parseReemploymentRefundWaiverPage,
  parseSalaryPlanOptions,
  parseSeparationAmountFen,
  parseSettlementPage,
  parseSettlementReadback,
  separationFailureKind,
  validateReemploymentReason,
  validateReference,
  type SeparationSettlement,
} from "./payroll-separation.ts"

function settlementRow(overrides: Record<string, unknown> = {}) {
  return {
    id: 9,
    account_id: 3,
    account_name: "张三",
    account_no: "A003",
    final_run_id: 7,
    month: "2026-03",
    settled_fen: 1234,
    reference: "线下凭证-001",
    note: "已核对线下结清",
    confirmed_by_id: 1,
    confirmed_at: "2026-04-01T10:00:00+08:00",
    reemployment_id: null,
    reemployed_at: null,
    ...overrides,
  }
}

function parsedSettlement(overrides: Partial<SeparationSettlement> = {}): SeparationSettlement {
  const row = parseSettlementPage({ list: [settlementRow()], has_more: false, next_after_id: null }).list[0]
  assert.ok(row)
  return { ...row, ...overrides }
}

function planRow(overrides: Record<string, unknown> = {}) {
  return {
    id: 12,
    name: "客服月薪方案",
    revision: 4,
    position_name: "客服",
    is_active: true,
    base_fen: 300000,
    performance_fen: 50000,
    target_fen: 100000,
    target_scope: "PERSON",
    dispatch_day_bps: 500,
    dispatch_night_bps: 800,
    recharge_bps: 200,
    aftersale_fee_fen: 1000,
    exam_fee_fen: 5000,
    exam_commission_bps: 3000,
    ...overrides,
  }
}

await test("结清金额按人民币分严格解析，不接受浮点近似或混入文字", () => {
  assert.equal(formatFenInput(0), "0.00")
  assert.equal(formatFenInput(5), "0.05")
  assert.equal(formatFenInput(1234), "12.34")
  assert.equal(parseSeparationAmountFen("12.34", 1234), 1234)
  assert.equal(parseSeparationAmountFen("12.3", 1230), 1230)
  assert.equal(parseSeparationAmountFen(" 0 ", 0), 0)
  assert.equal(parseSeparationAmountFen("0.00", 0), 0)
  for (const text of ["", "-1", "1.234", "1e2", "01", ".5", "1.", "1,00", "+1", "abc"]) {
    assert.throws(() => parseSeparationAmountFen(text, 1234), /非负人民币金额/, text)
  }
  assert.throws(() => parseSeparationAmountFen("12.33", 1234), /须与已确认快照合计一致/)
  assert.throws(() => parseSeparationAmountFen("999999999999999.99", 1), /超出可录入范围/)
})

await test("离职结清只使用已确认快照与严格凭证，金额必须等于快照合计", () => {
  const employee = {
    runId: 7, month: "2026-03", accountId: 3, accountName: "张三",
    totalFen: 1234, planName: "客服月薪方案", positionName: "客服",
  }
  const payload = buildCloseoutPayload({
    employee, amountText: "12.34", reference: "  线下凭证-001 ", note: " 已核对 ",
    allWagesSettled: true,
  })
  assert.deepEqual(payload, {
    run_id: 7, account_id: 3, settled_fen: 1234,
    reference: "线下凭证-001", note: "已核对", all_wages_settled: true,
  })
  assert.throws(() => buildCloseoutPayload({
    employee, amountText: "12.34", reference: "凭证", note: "", allWagesSettled: false,
  }), /线下结清/)
  assert.throws(() => buildCloseoutPayload({
    employee, amountText: "12.34", reference: " ", note: "", allWagesSettled: true,
  }), /线下结清凭证/)
  assert.throws(() => validateReference("凭".repeat(201)), /200/)
  assert.throws(() => buildCloseoutPayload({
    employee, amountText: "12.35", reference: "凭证", note: "", allWagesSettled: true,
  }), /须与已确认快照合计一致/)
})

await test("快照回执校验对象身份与金额，未知结果只能按原内容核对", () => {
  const payload = buildCloseoutPayload({
    employee: {
      runId: 7, month: "2026-03", accountId: 3, accountName: "张三",
      totalFen: 1234, planName: "客服月薪方案", positionName: "客服",
    },
    amountText: "12.34", reference: "线下凭证-001", note: "已核对线下结清", allWagesSettled: true,
  })
  const receipt = parseCloseoutReceipt({
    id: 9, account_id: 3, final_run_id: 7, settled_fen: 1234, waived_fen: 200,
    confirmed_at: "2026-04-01T10:00:00+08:00",
  }, payload)
  assert.equal(receipt.id, 9)
  assert.equal(receipt.waivedFen, 200)
  assert.throws(() => parseCloseoutReceipt({
    id: 9, account_id: 3, final_run_id: 7, settled_fen: 1230, waived_fen: 0,
    confirmed_at: "2026-04-01T10:00:00+08:00",
  }, payload), /金额/)
  assert.throws(() => parseCloseoutReceipt({
    id: 9, account_id: 4, final_run_id: 7, settled_fen: 1234, waived_fen: 0,
    confirmed_at: "2026-04-01T10:00:00+08:00",
  }, payload), /员工/)
  const row = parsedSettlement()
  assert.equal(closeoutMatches(row, payload), true)
  assert.equal(findCloseoutSettlement([row], payload)?.id, 9)
  assert.equal(closeoutMatches({ ...row, note: "其他" }, payload), false)
  assert.equal(closeoutMatches({ ...row, reference: "其他凭证" }, payload), false)
  assert.equal(findCloseoutSettlement([{ ...row, settledFen: 1 }], payload), null)
})

await test("已确认工资快照只能从真实校验通过的快照取员工", () => {
  const snapshots = parseConfirmedRunSnapshots({
    list: [
      {
        id: 7, month: "2026-03", confirmed_at: "2026-04-01T10:00:00+08:00",
        snapshot: {
          month: "2026-03", can_confirm: true, fingerprint: "abc",
          lines: [{
            account: 3, account_name: "张三", total_fen: 1234,
            plan_name: "客服月薪方案", position_name: "客服",
          }],
        },
      },
      { id: 8, month: "2026-04", confirmed_at: "2026-05-01T10:00:00+08:00", snapshot: null },
      {
        id: 9, month: "2026-05",
        snapshot: {
          month: "2026-05", can_confirm: true,
          lines: [
            { account: 4, account_name: "李四", total_fen: 100 },
            { account: 4, account_name: "重复", total_fen: 200 },
          ],
        },
      },
    ],
  })
  assert.equal(snapshots.length, 1)
  assert.equal(snapshots[0]?.runId, 7)
  assert.deepEqual(snapshots[0]?.lines, [{
    runId: 7, month: "2026-03", accountId: 3, accountName: "张三",
    totalFen: 1234, planName: "客服月薪方案", positionName: "客服",
  }])
  assert.throws(() => parseConfirmedRunSnapshots({ list: null }), /不完整/)
  assert.deepEqual(parseConfirmedRunSnapshots({ list: [] }), [])
})

await test("结算列表使用递增游标，结算编号回读拒绝跨记录", () => {
  const page = parseSettlementPage({
    list: [settlementRow({ id: 8 }), settlementRow({ id: 9, reemployment_id: 2, reemployed_at: "2026-04-02T09:00:00+08:00" })],
    has_more: true,
    next_after_id: 9,
  }, 7)
  assert.equal(page.list.length, 2)
  assert.equal(page.list[1]?.reemploymentId, 2)
  assert.equal(page.hasMore, true)
  assert.equal(page.nextAfterId, 9)
  assert.throws(() => parseSettlementPage({
    list: [settlementRow({ id: 8 })], has_more: true, next_after_id: 8,
  }, 8), /游标/)
  assert.throws(() => parseSettlementPage({
    list: [settlementRow({ id: 8 })], has_more: true, next_after_id: null,
  }, 0), /分页游标缺失/)
  assert.throws(() => parseSettlementPage({
    list: [settlementRow({ id: 5 })], has_more: false, next_after_id: null,
  }, 5), /顺序/)
  assert.throws(() => parseSettlementPage({ list: "bad", has_more: false, next_after_id: null }), /不完整/)
  assert.equal(parseSettlementReadback({
    list: [settlementRow()], has_more: false, next_after_id: null,
  }, 9)?.id, 9)
  assert.equal(parseSettlementReadback({
    list: [], has_more: false, next_after_id: null,
  }, 9), null)
  assert.throws(() => parseSettlementReadback({
    list: [settlementRow({ id: 8 })], has_more: false, next_after_id: null,
  }, 9), /编号不一致/)
})

await test("免追明细解析保留空金额与游标，不编造缺失字段", () => {
  const performance = parsePerformanceWaiverPage({
    list: [{
      id: 21, settlement_id: 9, account_id: 3, original_run_id: 7,
      refund_id: 55, addon_refund_id: null, amount_fen: 300,
      reason: "离职后旧退款绩效免追", created_at: "2026-04-03T10:00:00+08:00",
    }],
    has_more: false, next_after_id: null,
  })
  assert.equal(performance.list[0]?.amountFen, 300)
  const reemployment = parseReemploymentRefundWaiverPage({
    list: [{
      id: 31, settlement_id: 9, account_id: 3, plan_id: 12, source_run_id: 8,
      refund_id: null, addon_refund_id: 66, source_payment_id: 77,
      waived_performance_fen: null, reason: "原周期工资已结清，原周期不追扣",
      created_at: "2026-04-04T10:00:00+08:00",
    }],
    has_more: true, next_after_id: 31,
  })
  assert.equal(reemployment.list[0]?.waivedPerformanceFen, null)
  assert.equal(reemployment.list[0]?.sourcePaymentId, 77)
  assert.equal(reemployment.nextAfterId, 31)
  assert.throws(() => parsePerformanceWaiverPage({
    list: [{
      id: 21, settlement_id: 9, account_id: 3, original_run_id: 7,
      refund_id: 55, addon_refund_id: null, amount_fen: -1,
      reason: "坏数据", created_at: "2026-04-03T10:00:00+08:00",
    }],
    has_more: false, next_after_id: null,
  }), /免追金额/)
})

await test("复职与复职薪资方案严格使用真实记录、原因和方案修订号", () => {
  const pending = parsedSettlement()
  const payload = buildReemploymentPayload(pending, "  原岗位复岗  ")
  assert.deepEqual(payload, {
    action: "reemploy", account_id: 3, settlement_id: 9, reason: "原岗位复岗",
  })
  assert.throws(() => buildReemploymentPayload(pending, "走"), /2 至 500/)
  assert.throws(() => validateReemploymentReason("原".repeat(501)), /2 至 500/)
  assert.throws(() => buildReemploymentPayload(parsedSettlement({ reemploymentId: 2 }), "原岗位复岗"), /已登记复职/)
  assert.equal(validateReemploymentReason(" 𠮷野 "), "𠮷野")
  const receipt = parseReemploymentReceipt({
    id: 2, account_id: 3, settlement_id: 9, reason: "原岗位复岗",
    created_at: "2026-04-02T09:00:00+08:00",
  }, pending, payload.reason)
  assert.equal(receipt.id, 2)
  assert.throws(() => parseReemploymentReceipt({
    id: 2, account_id: 4, settlement_id: 9, reason: "原岗位复岗",
    created_at: "2026-04-02T09:00:00+08:00",
  }, pending, payload.reason), /不一致/)
  assert.throws(() => parseReemploymentReceipt({
    id: 2, account_id: 3, settlement_id: 9, reason: "其他原因",
    created_at: "2026-04-02T09:00:00+08:00",
  }, pending, payload.reason), /原因/)

  const plans = parseSalaryPlanOptions([planRow(), planRow({ id: 13, is_active: false, revision: 1 })])
  assert.equal(plans.length, 1)
  const plan = plans[0]
  assert.ok(plan)
  assert.equal(plan.revision, 4)
  assert.throws(() => parseSalaryPlanOptions([planRow({ revision: 0 })]), /版本/)
  assert.throws(() => parseSalaryPlanOptions([planRow({ base_fen: -1 })]), /底薪/)
  const reemployed = parsedSettlement({ reemploymentId: 2, reemployedAt: "2026-04-02T09:00:00+08:00" })
  assert.throws(() => buildReemploymentPlanPayload(pending, plan), /先登记复职/)
  const planPayload = buildReemploymentPlanPayload(reemployed, plan)
  assert.deepEqual(planPayload, {
    action: "set_reemployment_plan", reemployment_id: 2, plan_id: 12, revision: 4,
  })
  const planReceipt = parseReemploymentPlanReceipt({
    id: 41, reemployment_id: 2, plan_id: 12, plan_revision: 4,
    plan_snapshot: { name: "客服月薪方案" },
    effective_at: "2026-04-02T09:05:00+08:00",
  }, planPayload, plan)
  assert.equal(planReceipt.planRevision, 4)
  assert.equal(planReceipt.planName, "客服月薪方案")
  assert.throws(() => parseReemploymentPlanReceipt({
    id: 41, reemployment_id: 2, plan_id: 12, plan_revision: 3,
    plan_snapshot: { name: "客服月薪方案" },
    effective_at: "2026-04-02T09:05:00+08:00",
  }, planPayload, plan), /版本不一致/)
})

await test("网络中断与 5xx 判为结果未知，403 和 409 不按未知重试", () => {
  assert.equal(separationFailureKind({ status: 0 }), "unknown")
  assert.equal(separationFailureKind({ status: 408 }), "unknown")
  assert.equal(separationFailureKind({ status: 503 }), "unknown")
  assert.equal(separationFailureKind({ code: "SESSION_CHANGED" }), "unknown")
  assert.equal(separationFailureKind({ status: 403 }), "denied")
  assert.equal(separationFailureKind({ status: 401 }), "denied")
  assert.equal(separationFailureKind({ status: 409 }), "conflict")
  assert.equal(separationFailureKind({ status: 400 }), "invalid")
  assert.equal(separationFailureKind(new Error("本地输入校验")), "invalid")
})
