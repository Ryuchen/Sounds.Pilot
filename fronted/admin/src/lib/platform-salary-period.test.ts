/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import type { PlatformProfile } from "./platform-session.ts"
import {
  clearSalaryIntent,
  formatSalaryFen,
  formatSalaryFenInput,
  normalizeSalaryAccountIds,
  parseSalaryAccountDirectory,
  parseSalaryAdjustment,
  parseSalaryAdjustmentList,
  parseSalaryCloseResult,
  parseSalaryFenInput,
  parseSalaryMonth,
  parseSalaryPlan,
  parseSalaryRosterResult,
  parseSalaryWriteIntent,
  readSalaryIntent,
  salaryAccountLabel,
  salaryAdjustmentAccountIds,
  salaryCloseBlockers,
  salaryConfirmedTotalFen,
  salaryIntentStorageKey,
  salaryMonthRows,
  salaryPeriodAccess,
  salaryRosterCandidateIds,
  sameSalaryIntent,
  storeSalaryIntent,
  verifySalaryAdjustmentIntent,
  verifySalaryIntent,
  type SalaryAdjustment,
  type SalaryWriteIntent,
} from "./platform-salary-period.ts"

function uid(value: number) {
  return `00000000-0000-4000-8000-${String(value).padStart(12, "0")}`
}

const A = uid(1)
const B = uid(2)
const C = uid(3)
const REQUEST = uid(10)

function profile(grants: PlatformProfile["grants"]): PlatformProfile {
  return {
    id: A, username: "finance-a", nickname: "财务甲", identity_type: "platform",
    grants, capabilities: [],
  }
}

const superProfile = profile([{ role: "SUPER_ADMIN", scope_slug: "*" }])
const financeProfile = profile([{ role: "FINANCE", scope_slug: "*" }])

function plan(overrides: Record<string, unknown> = {}) {
  return {
    account_id: A, month: "2026-11", base_fen: 10000, performance_fen: 2000,
    confirmed: false, adjustment_increase_fen: null, adjustment_deduction_fen: null,
    net_fen: null, confirmed_at: null,
    ...overrides,
  }
}

function confirmedPlan(overrides: Record<string, unknown> = {}) {
  return plan({
    confirmed: true, adjustment_increase_fen: 1000, adjustment_deduction_fen: 500,
    net_fen: 12500, confirmed_at: "2026-11-30T08:00:00+00:00", ...overrides,
  })
}

function monthPayload(overrides: Record<string, unknown> = {}) {
  return {
    month: "2026-11", roster: [A], missing_plans: [], unconfirmed_accounts: [A],
    results: [plan()], ...overrides,
  }
}

function adjustmentRecord(overrides: Record<string, unknown> = {}) {
  return {
    id: uid(20), request_id: REQUEST, account_id: A, original_month: "2026-10",
    due_month: "2026-11", kind: "DEBIT", amount_fen: 15000, remaining_fen: 15000,
    deduction_source: "REFUND_COMMISSION", reason: "退款提成核对",
    created_at: "2026-12-01T02:00:00+00:00",
    ...overrides,
  }
}

function adjustment(overrides: Record<string, unknown> = {}): SalaryAdjustment {
  return parseSalaryAdjustment(adjustmentRecord(overrides))
}

function memoryStorage() {
  const values = new Map<string, string>()
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
  }
}

await test("只有全局平台超管或平台财务可进入；账号目录仅全局超管读取", () => {
  assert.deepEqual(salaryPeriodAccess(superProfile), {
    view: true, configure: true, confirm: true, accountDirectory: true,
  })
  assert.deepEqual(salaryPeriodAccess(financeProfile), {
    view: true, configure: true, confirm: true, accountDirectory: false,
  })
  assert.equal(salaryPeriodAccess(profile([{ role: "FINANCE", scope_slug: "xinan" }])).view, false)
  assert.equal(salaryPeriodAccess(profile([{ role: "SUPER_ADMIN", scope_slug: "xinan" }])).view, false)
  assert.equal(salaryPeriodAccess(profile([{ role: "ORDER_VIEWER", scope_slug: "*" }])).view, false)
})

await test("金额输入按字符串精确转换为整数分，不把未知显示成 0", () => {
  assert.equal(parseSalaryFenInput("1.13"), 113)
  assert.equal(parseSalaryFenInput("0"), 0)
  assert.equal(parseSalaryFenInput("0.00"), 0)
  assert.equal(parseSalaryFenInput(" 3600.5 "), 360050)
  assert.equal(parseSalaryFenInput("10000000000"), 1_000_000_000_000)
  assert.equal(parseSalaryFenInput("10000000000.01"), null)
  for (const value of ["", "-1", "01", "1.234", "1,000", ".5", "1."]) {
    assert.equal(parseSalaryFenInput(value), null, value)
  }
  assert.equal(formatSalaryFenInput(360050), "3600.50")
  assert.equal(formatSalaryFen(360050), "¥3,600.50")
  assert.equal(formatSalaryFen(null), "—")
  assert.equal(formatSalaryFen(Number.NaN), "—")
})

await test("月度响应严格校验名单、方案、确认快照和净额一致性", () => {
  const pending = parseSalaryMonth(monthPayload(), "2026-11")
  assert.deepEqual(pending.roster, [A])
  assert.deepEqual(pending.missingPlans, [])
  assert.deepEqual(pending.unconfirmedAccounts, [A])
  assert.deepEqual(pending.plans[0], {
    accountId: A, month: "2026-11", baseFen: 10000, performanceFen: 2000,
    confirmed: false, adjustmentIncreaseFen: null, adjustmentDeductionFen: null,
    netFen: null, confirmedAt: null,
  })

  const confirmed = parseSalaryMonth(monthPayload({
    unconfirmed_accounts: [], results: [confirmedPlan()],
  }), "2026-11")
  assert.equal(confirmed.plans[0]?.netFen, 12500)
  assert.equal(confirmed.plans[0]?.confirmedAt, "2026-11-30T08:00:00+00:00")

  const invalidValues = [
    monthPayload({ month: "2026-12" }),
    monthPayload({ results: [plan({ base_fen: 1.5 })] }),
    monthPayload({ results: [plan({ extra: true })] }),
    monthPayload({ results: [plan({ confirmed: true })] }),
    monthPayload({ results: [confirmedPlan({ net_fen: 12499 })], unconfirmed_accounts: [] }),
    monthPayload({ results: [plan(), plan({ account_id: A })] }),
    monthPayload({ roster: [A, B], missing_plans: [] }),
    monthPayload({ unconfirmed_accounts: [] }),
    monthPayload({ roster: null, missing_plans: [A], unconfirmed_accounts: [] }),
  ]
  for (const value of invalidValues) {
    assert.throws(() => parseSalaryMonth(value, "2026-11"))
  }
  assert.throws(() => parseSalaryPlan(plan({ account_id: "bad" })))
})

await test("名单与关账回执只接受和原请求一致的结果", () => {
  assert.deepEqual(
    parseSalaryRosterResult({ month: "2026-11", roster: [B, A] }, { month: "2026-11", accountIds: [A, B] }),
    [A, B],
  )
  assert.throws(() => parseSalaryRosterResult(
    { month: "2026-11", roster: [A] }, { month: "2026-11", accountIds: [A, B] },
  ))
  assert.throws(() => parseSalaryRosterResult(
    { month: "2026-11", roster: [A] }, { month: "2026-12", accountIds: [A] },
  ))
  assert.deepEqual(
    parseSalaryCloseResult({ month: "2026-11", roster: [A], closed: true }, { month: "2026-11", accountIds: [A] }),
    [A],
  )
  assert.throws(() => parseSalaryCloseResult(
    { month: "2026-11", roster: [A], closed: false }, { month: "2026-11", accountIds: [A] },
  ))
  assert.throws(() => parseSalaryCloseResult(
    { month: "2026-11", roster: [B], closed: true }, { month: "2026-11", accountIds: [A] },
  ))
})

await test("薪资调整记录校验类型、来源、剩余金额和唯一编号", () => {
  const debit = adjustment()
  assert.equal(debit.kind, "DEBIT")
  assert.equal(debit.deductionSource, "REFUND_COMMISSION")
  const credit = adjustment({ id: uid(21), request_id: uid(22), kind: "CREDIT", deduction_source: "" })
  assert.equal(credit.deductionSource, "")
  assert.equal(parseSalaryAdjustmentList({
    results: [
      adjustmentRecord(),
      adjustmentRecord({ id: uid(21), request_id: uid(22), kind: "CREDIT", deduction_source: "" }),
    ],
  }).length, 2)

  for (const value of [
    adjustmentRecord({ kind: "CREDIT" }),
    adjustmentRecord({ deduction_source: "" }),
    adjustmentRecord({ deduction_source: "OTHER", kind: "OTHER" }),
    adjustmentRecord({ amount_fen: 0 }),
    adjustmentRecord({ remaining_fen: 15001 }),
    adjustmentRecord({ due_month: "2026-10" }),
    adjustmentRecord({ reason: " 原因" }),
    adjustmentRecord({ extra: 1 }),
  ]) {
    assert.throws(() => parseSalaryAdjustment(value))
  }
  assert.throws(() => parseSalaryAdjustmentList({ results: [adjustmentRecord(), adjustmentRecord()] }))
})

await test("账号目录只接受已知职能，候选员工仅来自授权来源", () => {
  const accounts = parseSalaryAccountDirectory({
    results: [
      { id: uid(8), username: "owner", nickname: "超管", is_active: true, grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }], phone: "13800000000" },
      { id: B, username: "finance-b", nickname: "财务乙", is_active: true, grants: [{ role: "FINANCE", scope_slug: "*" }] },
      { id: C, username: "finance-c", nickname: "", is_active: false, grants: [{ role: "FINANCE", scope_slug: "*" }] },
      { id: uid(4), username: "finance-local", nickname: "门店财务", is_active: true, grants: [{ role: "FINANCE", scope_slug: "xinan" }] },
    ],
  })
  assert.equal(accounts.length, 4)
  assert.throws(() => parseSalaryAccountDirectory({
    results: [{ id: A, username: "x", nickname: "", is_active: true, grants: [{ role: "UNKNOWN", scope_slug: "*" }] }],
  }))
  assert.throws(() => parseSalaryAccountDirectory({
    results: [
      { id: A, username: "x", nickname: "", is_active: true, grants: [] },
      { id: A, username: "y", nickname: "", is_active: true, grants: [] },
    ],
  }))
  assert.equal(salaryAccountLabel(B, accounts, financeProfile), "财务乙（finance-b）")
  assert.equal(salaryAccountLabel(A, accounts, financeProfile), "财务甲")
  assert.equal(salaryAccountLabel(uid(99), accounts, financeProfile), "平台账号 00000000…")

  const month = parseSalaryMonth({
    month: "2026-11", roster: [C], missing_plans: [], unconfirmed_accounts: [C],
    results: [plan({ account_id: C })],
  })
  const ids = salaryRosterCandidateIds(month, accounts, financeProfile)
  assert.ok(ids.includes(A))
  assert.ok(ids.includes(B))
  assert.ok(ids.includes(C))
  assert.equal(ids.includes(uid(4)), false)
  assert.equal(ids.includes(uid(8)), false)
  const noDirectory = salaryRosterCandidateIds(month, null, financeProfile)
  assert.deepEqual(noDirectory, [A, C].sort())

  const rows = [
    adjustment({ account_id: uid(7) }),
  ]
  assert.ok(salaryAdjustmentAccountIds(month, rows, null, financeProfile).includes(uid(7)))
})

await test("月度行覆盖名单缺方案、非名单方案，并计算关账阻断与已知合计", () => {
  const incomplete = parseSalaryMonth(monthPayload({
    roster: [A, B], missing_plans: [B], unconfirmed_accounts: [A, B],
    results: [plan()],
  }))
  assert.deepEqual(salaryMonthRows(incomplete).map(row => [row.accountId, row.inRoster, !!row.plan]), [
    [A, true, true], [B, true, false],
  ])
  assert.match(salaryCloseBlockers(incomplete).join("；"), /未配置薪资方案/)
  assert.equal(salaryConfirmedTotalFen(incomplete), null)

  const complete = parseSalaryMonth(monthPayload({
    roster: [A, B], missing_plans: [], unconfirmed_accounts: [],
    results: [confirmedPlan(), confirmedPlan({ account_id: B, base_fen: 5000, performance_fen: 0, net_fen: 5500 })],
  }))
  assert.deepEqual(salaryCloseBlockers(complete), [])
  assert.equal(salaryConfirmedTotalFen(complete), 18000)

  const notInRoster = parseSalaryMonth(monthPayload({
    roster: [A], missing_plans: [], unconfirmed_accounts: [],
    results: [confirmedPlan(), confirmedPlan({ account_id: B })],
  }))
  assert.match(salaryCloseBlockers(notInRoster).join("；"), /未列入应发名单/)
  assert.deepEqual(normalizeSalaryAccountIds([B, A, A]), null)
  assert.deepEqual(normalizeSalaryAccountIds([B, A]), [A, B])
  assert.equal(normalizeSalaryAccountIds(["bad"]), null)
})

await test("原请求按身份会话存储；损坏、错会话或字段不全均拒绝读取", () => {
  const storage = memoryStorage()
  const key = salaryIntentStorageKey(A, "session-1")
  const roster: SalaryWriteIntent = {
    version: 1, actorId: A, sessionId: "session-1", operation: "roster",
    month: "2026-11", accountIds: [B, A],
  }
  storeSalaryIntent(storage, key, roster)
  assert.deepEqual(readSalaryIntent(storage, key, { actorId: A, sessionId: "session-1" }), { ...roster, accountIds: [A, B] })
  assert.throws(() => readSalaryIntent(storage, key, { actorId: B, sessionId: "session-1" }))
  assert.throws(() => readSalaryIntent(storage, key, { actorId: A, sessionId: "session-2" }))
  assert.throws(() => parseSalaryWriteIntent({ ...roster, extra: true }, { actorId: A, sessionId: "session-1" }))
  assert.throws(() => parseSalaryWriteIntent({ ...roster, accountIds: ["bad"] }, { actorId: A, sessionId: "session-1" }))
  clearSalaryIntent(storage, key)
  assert.equal(readSalaryIntent(storage, key, { actorId: A, sessionId: "session-1" }), null)
  storage.setItem(key, "{")
  assert.throws(() => readSalaryIntent(storage, key, { actorId: A, sessionId: "session-1" }))

  const adjustmentIntent: SalaryWriteIntent = {
    version: 1, actorId: A, sessionId: "session-1", operation: "adjustment",
    requestId: REQUEST, accountId: A, originalMonth: "2026-10", kind: "DEBIT",
    amountFen: 15000, reason: "退款提成核对", deductionSource: "REFUND_COMMISSION",
  }
  assert.deepEqual(parseSalaryWriteIntent(adjustmentIntent, { actorId: A, sessionId: "session-1" }), adjustmentIntent)
  assert.throws(() => parseSalaryWriteIntent(
    { ...adjustmentIntent, kind: "CREDIT" }, { actorId: A, sessionId: "session-1" },
  ))
  assert.equal(sameSalaryIntent(roster, { ...roster, accountIds: [A, B] }), true)
  assert.equal(sameSalaryIntent(roster, { ...roster, month: "2026-12" }), false)
})

await test("核对原请求只能返回匹配的回执，不把未查到当作已生效", () => {
  const pendingMonth = parseSalaryMonth(monthPayload())
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "roster", month: "2026-11", accountIds: [A],
  }, pendingMonth).status, "applied")
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "plan", month: "2026-11",
    accountId: A, baseFen: 10000, performanceFen: 2000,
  }, pendingMonth).status, "applied")
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "plan", month: "2026-11",
    accountId: A, baseFen: 10000, performanceFen: 3000,
  }, pendingMonth).status, "not_applied")
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "confirm", month: "2026-11",
    accountId: A, baseFen: 10000, performanceFen: 2000,
  }, pendingMonth).status, "not_applied")

  const confirmedMonth = parseSalaryMonth(monthPayload({
    unconfirmed_accounts: [], results: [confirmedPlan()],
  }))
  const confirmedVerdict = verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "confirm", month: "2026-11",
    accountId: A, baseFen: 10000, performanceFen: 2000,
  }, confirmedMonth)
  assert.equal(confirmedVerdict.status, "applied")
  assert.match(confirmedVerdict.message, /125\.00/)
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "confirm", month: "2026-11",
    accountId: A, baseFen: 9000, performanceFen: 2000,
  }, confirmedMonth).status, "conflict")
  assert.equal(verifySalaryIntent({
    version: 1, actorId: A, sessionId: "s", operation: "close", month: "2026-11",
    accountIds: [A], totalFen: 12500,
  }, confirmedMonth).status, "unverifiable")

  const adjustmentIntent: Extract<SalaryWriteIntent, { operation: "adjustment" }> = {
    version: 1, actorId: A, sessionId: "s", operation: "adjustment",
    requestId: REQUEST, accountId: A, originalMonth: "2026-10", kind: "DEBIT",
    amountFen: 15000, reason: "退款提成核对", deductionSource: "REFUND_COMMISSION",
  }
  const found = verifySalaryAdjustmentIntent(adjustmentIntent, [adjustment()])
  assert.equal(found.status, "applied")
  assert.match(found.message, /2026-11/)
  assert.equal(verifySalaryAdjustmentIntent(adjustmentIntent, []).status, "not_found")
  assert.equal(verifySalaryAdjustmentIntent(
    adjustmentIntent, [adjustment({ amount_fen: 16000, remaining_fen: 16000 })],
  ).status, "conflict")
})
