import { hasControlCharacter } from "./control-characters.ts"
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const MONTH = /^(\d{4})-(0[1-9]|1[0-2])$/
const DATE = /^(\d{4})-(\d{2})-(\d{2})$/
const FORMAT = "平台薪资响应格式异常"
export const SALARY_AMOUNT_LIMIT_FEN = 1_000_000_000_000

export type PlatformSalaryGrants = {
  grants: readonly { role: string; scope_slug: string }[]
}

export type SalaryPlanRow = {
  account_id: string
  month: string
  base_fen: number
  performance_fen: number
  confirmed: boolean
  adjustment_increase_fen: number | null
  adjustment_deduction_fen: number | null
  net_fen: number | null
  confirmed_at: string | null
}

export type SalaryMonthData = {
  month: string
  roster: string[] | null
  missing_plans: string[]
  unconfirmed_accounts: string[]
  results: SalaryPlanRow[]
}

export type SalaryPayment = {
  id: string
  request_id: string
  account_id: string
  month: string
  amount_fen: number
  reference: string
  paid_on: string
}

export type SalarySupplement = {
  id: string
  request_id: string
  account_id: string
  original_month: string | null
  basis_reference: string
  reason: string
  amount_fen: number
  recognition_month: string
  paid_fen: number
  unpaid_fen: number
  created_at: string
}

export type SalarySupplementPayment = {
  id: string
  request_id: string
  supplement_id: string
  amount_fen: number
  reference: string
  paid_on: string
}

export type SeparationAdjustment = {
  id: string
  kind: string
  remaining_fen: number
  source: string
}

export type SalarySeparationState = {
  has_salary_evidence: boolean
  missing_periods: string[]
  unpaid_salaries: {
    month: string
    net_fen: number
    paid_fen: number
    unpaid_fen: number
  }[]
  refund_commission_debts: SeparationAdjustment[]
  other_outstanding_adjustments: SeparationAdjustment[]
  account_disabled: boolean
  separated: boolean
}

export type SalaryEmployeeRow = {
  id: string
  accountId: string
  label: string
  nameKnown: boolean
  plan: SalaryPlanRow | null
  status: "CONFIRMED" | "UNCONFIRMED" | "MISSING_PLAN"
  netFen: number | null
}

export type SalaryPaymentStatus =
  | "PAID"
  | "UNPAID"
  | "PARTIAL"
  | "OVERPAID"
  | "UNCONFIRMED"
  | "MISSING_PLAN"
  | "PAYMENTS_UNKNOWN"

export type SalaryPaymentState = {
  paidFen: number | null
  remainingFen: number | null
  status: SalaryPaymentStatus
}

export type SalaryPaymentPayload = {
  request_id: string
  account_id: string
  month: string
  amount_fen: number
  reference: string
  paid_on: string
  payment_confirmed: true
}

export type SalarySupplementPayload = {
  request_id: string
  account_id: string
  original_month: string | null
  basis_reference: string
  reason: string
  amount_fen: number
}

export type SalarySupplementPaymentPayload = {
  request_id: string
  amount_fen: number
  reference: string
  paid_on: string
  payment_confirmed: true
}

export type SalarySeparationPayload = {
  request_id: string
  ended_on: string
  reason: string
  scope_confirmed: true
}

type PendingBase = {
  version: 1
  actor: string
  sessionId: string
  requestId: string
  accountId: string
  month: string
  summary: string
}

export type PendingSalaryWrite =
  | (PendingBase & { kind: "salary-payment"; payload: SalaryPaymentPayload })
  | (PendingBase & { kind: "separation"; endedOn: string; payload: SalarySeparationPayload })
  | (PendingBase & { kind: "supplement"; originalMonth: string | null; payload: SalarySupplementPayload })
  | (PendingBase & { kind: "supplement-payment"; supplementId: string; payload: SalarySupplementPaymentPayload })

export class SalaryReceiptError extends Error {
  constructor(message: string) {
    super(message)
    this.name = "SalaryReceiptError"
  }
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function exactKeys(value: Record<string, unknown>, keys: readonly string[]) {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every(key => Object.hasOwn(value, key))
}

function expectUuid(value: unknown, message: string): string {
  if (typeof value !== "string" || !UUID.test(value)) throw new Error(message)
  return value
}

function expectMonth(value: unknown, message: string): string {
  if (typeof value !== "string" || !MONTH.test(value)) throw new Error(message)
  return value
}

function expectDate(value: unknown, message: string): string {
  if (typeof value !== "string") throw new Error(message)
  const match = DATE.exec(value)
  if (!match) throw new Error(message)
  const [, yearText, monthText, dayText] = match
  if (!yearText || !monthText || !dayText) throw new Error(message)
  const year = Number(yearText)
  const month = Number(monthText)
  const day = Number(dayText)
  const date = new Date(Date.UTC(year, month - 1, day))
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) {
    throw new Error(message)
  }
  return value
}

function expectDateTime(value: unknown, message: string): string {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(value) || value.length > 64
      || !Number.isFinite(Date.parse(value))) {
    throw new Error(message)
  }
  return value
}

function expectFen(value: unknown, allowZero: boolean, message: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < (allowZero ? 0 : 1)) {
    throw new Error(message)
  }
  return value
}

function expectText(value: unknown, max: number, message: string, trimmed: boolean, singleLine: boolean): string {
  if (typeof value !== "string" || !value.trim() || value.length > max) throw new Error(message)
  if (trimmed && value !== value.trim()) throw new Error(message)
  if (singleLine && hasControlCharacter(value)) throw new Error(message)
  return value
}

function expectOptionalText(value: unknown, max: number, message: string): string {
  if (typeof value !== "string" || value.length > max || value !== value.trim() || hasControlCharacter(value)) {
    throw new Error(message)
  }
  return value
}

function expectArray(value: unknown, message: string, maximum = 10000): unknown[] {
  if (!Array.isArray(value) || value.length > maximum) throw new Error(message)
  return value
}

function uniqueUuids(value: unknown, label: string): string[] {
  const seen = new Set<string>()
  return expectArray(value, `${FORMAT}：${label}`).map(item => {
    const id = expectUuid(item, `${FORMAT}：${label}`)
    if (seen.has(id)) throw new Error(`${FORMAT}：${label}重复`)
    seen.add(id)
    return id
  })
}

export function platformSalaryPaymentsAccess(profile: PlatformSalaryGrants | null | undefined): boolean {
  return !!profile && Array.isArray(profile.grants) && profile.grants.some(grant =>
    grant.scope_slug === "*" && (grant.role === "SUPER_ADMIN" || grant.role === "FINANCE"))
}

export function isMonthValue(value: string): boolean {
  return MONTH.test(value)
}

export function isDateValue(value: string): boolean {
  try {
    expectDate(value, "日期格式无效")
    return true
  } catch {
    return false
  }
}

function beijingDay(now: Date): string {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now)
}

export function currentSalaryMonth(now = new Date()): string {
  return beijingDay(now).slice(0, 7)
}

export function salaryToday(now = new Date()): string {
  return beijingDay(now)
}

export function fenToYuanText(fen: number): string {
  if (!Number.isSafeInteger(fen) || fen < 0) throw new Error("金额无效")
  const value = BigInt(fen)
  return `${value / 100n}.${(value % 100n).toString().padStart(2, "0")}`
}

export function parsePositiveYuanToFen(value: string): number | null {
  const text = value.trim()
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(text)) return null
  const [whole = "0", fraction = ""] = text.split(".")
  const fen = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0") || "0")
  if (fen <= 0n || fen > BigInt(SALARY_AMOUNT_LIMIT_FEN)) return null
  return Number(fen)
}

function parseSalaryPlanRow(value: unknown, expectedMonth: string): SalaryPlanRow {
  if (!record(value)) throw new Error(`${FORMAT}：薪资方案`)
  const accountId = expectUuid(value.account_id, `${FORMAT}：账号`)
  const month = expectMonth(value.month, `${FORMAT}：月份`)
  if (month !== expectedMonth) throw new Error(`${FORMAT}：月份不一致`)
  const base = expectFen(value.base_fen, true, `${FORMAT}：底薪`)
  const performance = expectFen(value.performance_fen, true, `${FORMAT}：绩效`)
  if (typeof value.confirmed !== "boolean") throw new Error(`${FORMAT}：确认状态`)
  if (value.confirmed) {
    const increase = expectFen(value.adjustment_increase_fen, true, `${FORMAT}：调增`)
    const deduction = expectFen(value.adjustment_deduction_fen, true, `${FORMAT}：调减`)
    const net = expectFen(value.net_fen, true, `${FORMAT}：确认净额`)
    const confirmedAt = expectDateTime(value.confirmed_at, `${FORMAT}：确认时间`)
    return {
      account_id: accountId,
      month,
      base_fen: base,
      performance_fen: performance,
      confirmed: true,
      adjustment_increase_fen: increase,
      adjustment_deduction_fen: deduction,
      net_fen: net,
      confirmed_at: confirmedAt,
    }
  }
  if (value.adjustment_increase_fen !== null || value.adjustment_deduction_fen !== null
      || value.net_fen !== null || value.confirmed_at !== null) {
    throw new Error(`${FORMAT}：未确认薪资快照`)
  }
  return {
    account_id: accountId,
    month,
    base_fen: base,
    performance_fen: performance,
    confirmed: false,
    adjustment_increase_fen: null,
    adjustment_deduction_fen: null,
    net_fen: null,
    confirmed_at: null,
  }
}

export function parseSalaryMonth(value: unknown, expectedMonth: string): SalaryMonthData {
  if (!isMonthValue(expectedMonth)) throw new Error("请使用 YYYY-MM 月份格式。")
  if (!record(value)) throw new Error(FORMAT)
  const month = expectMonth(value.month, `${FORMAT}：月份`)
  if (month !== expectedMonth) throw new Error(`${FORMAT}：月份不一致`)
  const roster = value.roster === null ? null : uniqueUuids(value.roster, "人员名单")
  const missingPlans = uniqueUuids(value.missing_plans, "缺方案名单")
  const unconfirmed = uniqueUuids(value.unconfirmed_accounts, "未确认名单")
  const seen = new Set<string>()
  const results = expectArray(value.results, `${FORMAT}：薪资列表`).map(item => {
    const row = parseSalaryPlanRow(item, month)
    if (seen.has(row.account_id)) throw new Error(`${FORMAT}：账号重复`)
    seen.add(row.account_id)
    return row
  })
  return { month, roster, missing_plans: missingPlans, unconfirmed_accounts: unconfirmed, results }
}

export function parseSalaryAccountNames(value: unknown): Record<string, string> {
  if (!record(value)) throw new Error(`${FORMAT}：平台人员`)
  const names: Record<string, string> = {}
  for (const item of expectArray(value.results, `${FORMAT}：平台人员`)) {
    if (!record(item)) throw new Error(`${FORMAT}：平台人员`)
    const id = expectUuid(item.id, `${FORMAT}：人员编号`)
    if (Object.hasOwn(names, id)) throw new Error(`${FORMAT}：人员编号重复`)
    const username = expectText(item.username, 150, `${FORMAT}：人员账号`, true, true)
    if (Object.hasOwn(item, "nickname") && typeof item.nickname !== "string") {
      throw new Error(`${FORMAT}：人员姓名`)
    }
    const nickname = typeof item.nickname === "string" ? item.nickname : ""
    if (nickname.length > 80 || hasControlCharacter(nickname)) throw new Error(`${FORMAT}：人员姓名`)
    names[id] = nickname.trim() || username
  }
  return names
}

function parseSalaryPaymentRow(value: unknown): SalaryPayment {
  if (!record(value)) throw new Error(`${FORMAT}：实发记录`)
  return {
    id: expectUuid(value.id, `${FORMAT}：实发编号`),
    request_id: expectUuid(value.request_id, `${FORMAT}：请求编号`),
    account_id: expectUuid(value.account_id, `${FORMAT}：账号`),
    month: expectMonth(value.month, `${FORMAT}：月份`),
    amount_fen: expectFen(value.amount_fen, false, `${FORMAT}：实发金额`),
    reference: expectText(value.reference, 200, `${FORMAT}：付款凭证`, true, true),
    paid_on: expectDate(value.paid_on, `${FORMAT}：付款日期`),
  }
}

export function parseSalaryPayments(value: unknown): SalaryPayment[] {
  if (!record(value)) throw new Error(`${FORMAT}：实发记录`)
  const ids = new Set<string>()
  const requests = new Set<string>()
  const references = new Set<string>()
  return expectArray(value.results, `${FORMAT}：实发记录`).map(item => {
    const row = parseSalaryPaymentRow(item)
    if (ids.has(row.id) || requests.has(row.request_id) || references.has(row.reference)) {
      throw new Error(`${FORMAT}：实发记录重复`)
    }
    ids.add(row.id)
    requests.add(row.request_id)
    references.add(row.reference)
    return row
  })
}

function parseSupplementAdjustment(value: unknown, label: string, refundOnly: boolean): SeparationAdjustment {
  if (!record(value)) throw new Error(`${FORMAT}：${label}`)
  const kind = typeof value.kind === "string" && (value.kind === "CREDIT" || value.kind === "DEBIT")
    ? value.kind : ""
  if (!kind) throw new Error(`${FORMAT}：${label}`)
  const source = expectOptionalText(value.source, 24, `${FORMAT}：${label}`)
  if (refundOnly && (kind !== "DEBIT" || source !== "REFUND_COMMISSION")) {
    throw new Error(`${FORMAT}：${label}`)
  }
  return {
    id: expectUuid(value.id, `${FORMAT}：${label}`),
    kind,
    remaining_fen: expectFen(value.remaining_fen, false, `${FORMAT}：${label}金额`),
    source,
  }
}

export function parseSalarySeparation(value: unknown): SalarySeparationState {
  if (!record(value)) throw new Error(`${FORMAT}：离职结清`)
  const hasSalaryEvidence = value.has_salary_evidence
  const accountDisabled = value.account_disabled
  const separated = value.separated
  if (typeof hasSalaryEvidence !== "boolean" || typeof accountDisabled !== "boolean"
      || typeof separated !== "boolean") {
    throw new Error(`${FORMAT}：离职结清状态`)
  }
  const missingSeen = new Set<string>()
  const missingPeriods = expectArray(value.missing_periods, `${FORMAT}：缺失月份`).map(item => {
    const month = expectMonth(item, `${FORMAT}：缺失月份`)
    if (missingSeen.has(month)) throw new Error(`${FORMAT}：缺失月份重复`)
    missingSeen.add(month)
    return month
  })
  const unpaidSeen = new Set<string>()
  const unpaid = expectArray(value.unpaid_salaries, `${FORMAT}：未付工资`).map(item => {
    if (!record(item)) throw new Error(`${FORMAT}：未付工资`)
    const month = expectMonth(item.month, `${FORMAT}：未付月份`)
    if (unpaidSeen.has(month)) throw new Error(`${FORMAT}：未付月份重复`)
    unpaidSeen.add(month)
    const net = expectFen(item.net_fen, true, `${FORMAT}：未付工资`)
    const paid = expectFen(item.paid_fen, true, `${FORMAT}：未付工资`)
    const unpaidFen = expectFen(item.unpaid_fen, true, `${FORMAT}：未付工资`)
    if (paid > net || unpaidFen !== net - paid) throw new Error(`${FORMAT}：未付工资`)
    return { month, net_fen: net, paid_fen: paid, unpaid_fen: unpaidFen }
  })
  return {
    has_salary_evidence: hasSalaryEvidence,
    missing_periods: missingPeriods,
    unpaid_salaries: unpaid,
    refund_commission_debts: expectArray(value.refund_commission_debts, `${FORMAT}：退款提成欠款`)
      .map(item => parseSupplementAdjustment(item, "退款提成欠款", true)),
    other_outstanding_adjustments: expectArray(value.other_outstanding_adjustments, `${FORMAT}：其他调整`)
      .map(item => parseSupplementAdjustment(item, "其他调整", false)),
    account_disabled: accountDisabled,
    separated,
  }
}

function parseSalarySupplementRow(value: unknown): SalarySupplement {
  if (!record(value)) throw new Error(`${FORMAT}：补发记录`)
  const amount = expectFen(value.amount_fen, false, `${FORMAT}：补发金额`)
  const paid = expectFen(value.paid_fen, true, `${FORMAT}：补发已付`)
  const unpaid = expectFen(value.unpaid_fen, true, `${FORMAT}：补发待付`)
  if (paid > amount || unpaid !== amount - paid) throw new Error(`${FORMAT}：补发金额`)
  return {
    id: expectUuid(value.id, `${FORMAT}：补发编号`),
    request_id: expectUuid(value.request_id, `${FORMAT}：请求编号`),
    account_id: expectUuid(value.account_id, `${FORMAT}：账号`),
    original_month: value.original_month === null || value.original_month === undefined
      ? null : expectMonth(value.original_month, `${FORMAT}：原工资月份`),
    basis_reference: expectText(value.basis_reference, 200, `${FORMAT}：补发依据`, true, true),
    reason: expectText(value.reason, 500, `${FORMAT}：补发原因`, true, false),
    amount_fen: amount,
    recognition_month: expectMonth(value.recognition_month, `${FORMAT}：计入月份`),
    paid_fen: paid,
    unpaid_fen: unpaid,
    created_at: expectDateTime(value.created_at, `${FORMAT}：创建时间`),
  }
}

export function parseSalarySupplements(value: unknown): SalarySupplement[] {
  if (!record(value)) throw new Error(`${FORMAT}：补发记录`)
  const ids = new Set<string>()
  const requests = new Set<string>()
  const bases = new Set<string>()
  return expectArray(value.results, `${FORMAT}：补发记录`).map(item => {
    const row = parseSalarySupplementRow(item)
    if (ids.has(row.id) || requests.has(row.request_id) || bases.has(row.basis_reference)) {
      throw new Error(`${FORMAT}：补发记录重复`)
    }
    ids.add(row.id)
    requests.add(row.request_id)
    bases.add(row.basis_reference)
    return row
  })
}

function parseSupplementPaymentRow(value: unknown): SalarySupplementPayment {
  if (!record(value)) throw new Error(`${FORMAT}：补发付款`)
  return {
    id: expectUuid(value.id, `${FORMAT}：补发付款编号`),
    request_id: expectUuid(value.request_id, `${FORMAT}：请求编号`),
    supplement_id: expectUuid(value.supplement_id, `${FORMAT}：补发编号`),
    amount_fen: expectFen(value.amount_fen, false, `${FORMAT}：补发付款金额`),
    reference: expectText(value.reference, 200, `${FORMAT}：付款凭证`, true, true),
    paid_on: expectDate(value.paid_on, `${FORMAT}：付款日期`),
  }
}

export function parseSalarySupplementPayments(value: unknown, supplementId: string): SalarySupplementPayment[] {
  expectUuid(supplementId, "补发编号无效。")
  if (!record(value)) throw new Error(`${FORMAT}：补发付款`)
  const ids = new Set<string>()
  const requests = new Set<string>()
  const references = new Set<string>()
  return expectArray(value.results, `${FORMAT}：补发付款`).map(item => {
    const row = parseSupplementPaymentRow(item)
    if (row.supplement_id !== supplementId || ids.has(row.id) || requests.has(row.request_id)
        || references.has(row.reference)) {
      throw new Error(`${FORMAT}：补发付款记录`)
    }
    ids.add(row.id)
    requests.add(row.request_id)
    references.add(row.reference)
    return row
  })
}

export function sumFen(values: readonly number[]): number | null {
  let total = 0
  for (const value of values) {
    if (!Number.isSafeInteger(value) || value < 0 || !Number.isSafeInteger(total + value)) return null
    total += value
  }
  return total
}

export function employeeSalaryRows(data: SalaryMonthData, names: Readonly<Record<string, string>>): SalaryEmployeeRow[] {
  const ids = new Set<string>()
  for (const id of data.roster ?? []) ids.add(id)
  for (const row of data.results) ids.add(row.account_id)
  for (const id of data.missing_plans) ids.add(id)
  for (const id of data.unconfirmed_accounts) ids.add(id)
  const plans = new Map(data.results.map(row => [row.account_id, row]))
  const rows = [...ids].map(accountId => {
    const plan = plans.get(accountId) ?? null
    const name = names[accountId]?.trim() ?? ""
    const status = plan === null ? "MISSING_PLAN" as const : plan.confirmed ? "CONFIRMED" as const : "UNCONFIRMED" as const
    return {
      id: accountId,
      accountId,
      label: name || accountId,
      nameKnown: !!name,
      plan,
      status,
      netFen: plan?.confirmed ? plan.net_fen : null,
    }
  })
  rows.sort((left, right) => left.label.localeCompare(right.label, "zh-CN") || left.accountId.localeCompare(right.accountId))
  return rows
}

export function filterSalaryPayments(payments: readonly SalaryPayment[], accountId: string, month: string): SalaryPayment[] {
  return payments.filter(row => row.account_id === accountId && row.month === month)
}

export function salaryPaymentState(
  row: SalaryEmployeeRow,
  payments: readonly SalaryPayment[],
  month: string,
  paymentsKnown: boolean,
): SalaryPaymentState {
  const paidFen = paymentsKnown
    ? sumFen(filterSalaryPayments(payments, row.accountId, month).map(payment => payment.amount_fen))
    : null
  if (row.status === "MISSING_PLAN") return { paidFen, remainingFen: null, status: "MISSING_PLAN" }
  if (row.status === "UNCONFIRMED" || row.netFen === null) return { paidFen, remainingFen: null, status: "UNCONFIRMED" }
  if (paidFen === null) return { paidFen: null, remainingFen: null, status: "PAYMENTS_UNKNOWN" }
  if (paidFen > row.netFen) return { paidFen, remainingFen: null, status: "OVERPAID" }
  const remainingFen = row.netFen - paidFen
  return {
    paidFen,
    remainingFen,
    status: remainingFen === 0 ? "PAID" : paidFen === 0 ? "UNPAID" : "PARTIAL",
  }
}

export function separationBlockers(state: SalarySeparationState | null): string[] {
  if (!state) return ["离职结清状态尚未读取。"]
  if (state.separated) return []
  const blockers: string[] = []
  if (!state.account_disabled) blockers.push("平台账号尚未停用，需先在平台账号管理中停用。")
  if (!state.has_salary_evidence) blockers.push("尚无已确认工资记录。")
  if (state.missing_periods.length) blockers.push(`缺少已确认并关账月份：${state.missing_periods.join("、")}。`)
  if (state.unpaid_salaries.length) {
    blockers.push(`仍有未付工资：${state.unpaid_salaries
      .map(row => `${row.month} 待付 ¥${fenToYuanText(row.unpaid_fen)}`).join("；")}。`)
  }
  if (state.other_outstanding_adjustments.length) {
    blockers.push(`仍有其他未核销调整：${state.other_outstanding_adjustments
      .map(row => `¥${fenToYuanText(row.remaining_fen)}（${row.source || row.kind}）`).join("；")}。`)
  }
  return blockers
}

function requireUuid(value: string, message: string): string {
  return expectUuid(value, message)
}

function evidenceText(value: string, max: number, message: string): string {
  const text = value.trim()
  if (!text || text.length > max || hasControlCharacter(text)) throw new Error(message)
  return text
}

function reasonText(value: string, max: number, message: string): string {
  const text = value.trim()
  if (!text || text.length > max) throw new Error(message)
  return text
}

function positiveAmount(value: number, message: string): number {
  if (!Number.isSafeInteger(value) || value <= 0 || value > SALARY_AMOUNT_LIMIT_FEN) throw new Error(message)
  return value
}

export function buildSalaryPaymentPayload(input: {
  requestId: string
  accountId: string
  month: string
  amountFen: number
  reference: string
  paidOn: string
  today: string
  paymentConfirmed: boolean
}): SalaryPaymentPayload {
  const requestId = requireUuid(input.requestId, "请求编号无效。")
  const accountId = requireUuid(input.accountId, "员工账号无效。")
  const month = expectMonth(input.month, "请使用 YYYY-MM 工资月份。")
  const amount = positiveAmount(input.amountFen, "实发金额须为大于零的有效人民币金额。")
  const reference = evidenceText(input.reference, 200, "请填写有效的付款凭证编号，最多 200 字。")
  const paidOn = expectDate(input.paidOn, "请填写有效的付款日期。")
  const today = expectDate(input.today, "今天日期无效。")
  if (paidOn > today) throw new Error("付款日期不能晚于今天。")
  if (input.paymentConfirmed !== true) throw new Error("请先确认已核对线下实际付款凭据。")
  return { request_id: requestId, account_id: accountId, month, amount_fen: amount, reference, paid_on: paidOn, payment_confirmed: true }
}

export function buildSalarySupplementPayload(input: {
  requestId: string
  accountId: string
  originalMonth: string
  basisReference: string
  reason: string
  amountFen: number
}): SalarySupplementPayload {
  const requestId = requireUuid(input.requestId, "请求编号无效。")
  const accountId = requireUuid(input.accountId, "员工账号无效。")
  const originalText = input.originalMonth.trim()
  const originalMonth = originalText ? expectMonth(originalText, "原工资月份须使用 YYYY-MM。") : null
  const basisReference = evidenceText(input.basisReference, 200, "请填写有效的补发依据，最多 200 字。")
  const reason = reasonText(input.reason, 500, "请填写有效的补发原因，最多 500 字。")
  const amount = positiveAmount(input.amountFen, "补发金额须为大于零的有效人民币金额。")
  return { request_id: requestId, account_id: accountId, original_month: originalMonth, basis_reference: basisReference, reason, amount_fen: amount }
}

export function buildSalarySupplementPaymentPayload(input: {
  requestId: string
  amountFen: number
  reference: string
  paidOn: string
  today: string
  paymentConfirmed: boolean
}): SalarySupplementPaymentPayload {
  const requestId = requireUuid(input.requestId, "请求编号无效。")
  const amount = positiveAmount(input.amountFen, "补发付款金额须为大于零的有效人民币金额。")
  const reference = evidenceText(input.reference, 200, "请填写有效的付款凭证编号，最多 200 字。")
  const paidOn = expectDate(input.paidOn, "请填写有效的付款日期。")
  const today = expectDate(input.today, "今天日期无效。")
  if (paidOn > today) throw new Error("付款日期不能晚于今天。")
  if (input.paymentConfirmed !== true) throw new Error("请先确认已核对线下实际付款凭据。")
  return { request_id: requestId, amount_fen: amount, reference, paid_on: paidOn, payment_confirmed: true }
}

export function buildSalarySeparationPayload(input: {
  requestId: string
  endedOn: string
  reason: string
  today: string
  scopeConfirmed: boolean
}): SalarySeparationPayload {
  const requestId = requireUuid(input.requestId, "请求编号无效。")
  const endedOn = expectDate(input.endedOn, "请填写有效的离职日期。")
  const today = expectDate(input.today, "今天日期无效。")
  if (endedOn > today) throw new Error("离职日期不能晚于今天。")
  const reason = reasonText(input.reason, 500, "请填写有效的结清原因，最多 500 字。")
  if (input.scopeConfirmed !== true) throw new Error("请先确认全部工资与调整核对范围。")
  return { request_id: requestId, ended_on: endedOn, reason, scope_confirmed: true }
}

export function verifySalaryPaymentReceipt(payload: SalaryPaymentPayload, value: unknown): SalaryPayment {
  let row: SalaryPayment
  try {
    row = parseSalaryPaymentRow(value)
  } catch {
    throw new SalaryReceiptError("原付款回执无法核对，已保留原请求编号，请核对记录。")
  }
  if (row.request_id !== payload.request_id || row.account_id !== payload.account_id || row.month !== payload.month
      || row.amount_fen !== payload.amount_fen || row.reference !== payload.reference || row.paid_on !== payload.paid_on) {
    throw new SalaryReceiptError("原付款回执与请求不一致，已保留原请求编号，请核对记录。")
  }
  return row
}

export function verifySalarySupplementReceipt(payload: SalarySupplementPayload, value: unknown): SalarySupplement {
  let row: SalarySupplement
  try {
    row = parseSalarySupplementRow(value)
  } catch {
    throw new SalaryReceiptError("原补发回执无法核对，已保留原请求编号，请核对记录。")
  }
  if (row.request_id !== payload.request_id || row.account_id !== payload.account_id
      || row.original_month !== payload.original_month || row.basis_reference !== payload.basis_reference
      || row.reason !== payload.reason || row.amount_fen !== payload.amount_fen) {
    throw new SalaryReceiptError("原补发回执与请求不一致，已保留原请求编号，请核对记录。")
  }
  return row
}

export function verifySalarySupplementPaymentReceipt(
  supplementId: string,
  payload: SalarySupplementPaymentPayload,
  value: unknown,
): SalarySupplementPayment {
  let row: SalarySupplementPayment
  try {
    row = parseSupplementPaymentRow(value)
  } catch {
    throw new SalaryReceiptError("原补发付款回执无法核对，已保留原请求编号，请核对记录。")
  }
  if (row.supplement_id !== supplementId || row.request_id !== payload.request_id
      || row.amount_fen !== payload.amount_fen || row.reference !== payload.reference || row.paid_on !== payload.paid_on) {
    throw new SalaryReceiptError("原补发付款回执与请求不一致，已保留原请求编号，请核对记录。")
  }
  return row
}

export function verifySalarySeparationReceipt(value: unknown): { id: string; separated: true } {
  if (!record(value)) throw new SalaryReceiptError("原结清回执无法核对，已保留原请求编号，请核对记录。")
  const id = typeof value.id === "string" ? value.id : ""
  if (!UUID.test(id) || value.separated !== true) {
    throw new SalaryReceiptError("原结清回执无法核对，已保留原请求编号，请核对记录。")
  }
  return { id, separated: true }
}

export function salaryPendingKey(actor: string, sessionId: string, accountId: string, month: string): string {
  return `pilot:platform-salary-payments:pending:${actor}:${sessionId}:${accountId}:${month}`
}

function pendingError(): string {
  return "浏览器中的待核对薪资请求无法读取，请先核对原记录。"
}

function parseStoredSalaryPaymentPayload(value: unknown, base: PendingBase): SalaryPaymentPayload {
  if (!record(value) || !exactKeys(value, ["request_id", "account_id", "month", "amount_fen", "reference", "paid_on", "payment_confirmed"])) {
    throw new Error(pendingError())
  }
  const requestId = expectUuid(value.request_id, pendingError())
  const accountId = expectUuid(value.account_id, pendingError())
  const month = expectMonth(value.month, pendingError())
  const amount = expectFen(value.amount_fen, false, pendingError())
  if (amount > SALARY_AMOUNT_LIMIT_FEN) throw new Error(pendingError())
  const reference = expectText(value.reference, 200, pendingError(), true, true)
  const paidOn = expectDate(value.paid_on, pendingError())
  if (value.payment_confirmed !== true || requestId !== base.requestId || accountId !== base.accountId
      || month !== base.month) {
    throw new Error(pendingError())
  }
  return { request_id: requestId, account_id: accountId, month, amount_fen: amount, reference, paid_on: paidOn, payment_confirmed: true }
}

function parseStoredSupplementPayload(value: unknown, base: PendingBase): { payload: SalarySupplementPayload; originalMonth: string | null } {
  if (!record(value) || !exactKeys(value, ["request_id", "account_id", "original_month", "basis_reference", "reason", "amount_fen"])) {
    throw new Error(pendingError())
  }
  const requestId = expectUuid(value.request_id, pendingError())
  const accountId = expectUuid(value.account_id, pendingError())
  const originalMonth = value.original_month === null ? null : expectMonth(value.original_month, pendingError())
  const basis = expectText(value.basis_reference, 200, pendingError(), true, true)
  const reason = expectText(value.reason, 500, pendingError(), true, false)
  const amount = expectFen(value.amount_fen, false, pendingError())
  if (amount > SALARY_AMOUNT_LIMIT_FEN || requestId !== base.requestId || accountId !== base.accountId) {
    throw new Error(pendingError())
  }
  return {
    payload: { request_id: requestId, account_id: accountId, original_month: originalMonth, basis_reference: basis, reason, amount_fen: amount },
    originalMonth,
  }
}

function parseStoredSupplementPaymentPayload(value: unknown, base: PendingBase): SalarySupplementPaymentPayload {
  if (!record(value) || !exactKeys(value, ["request_id", "amount_fen", "reference", "paid_on", "payment_confirmed"])) {
    throw new Error(pendingError())
  }
  const requestId = expectUuid(value.request_id, pendingError())
  const amount = expectFen(value.amount_fen, false, pendingError())
  if (amount > SALARY_AMOUNT_LIMIT_FEN) throw new Error(pendingError())
  const reference = expectText(value.reference, 200, pendingError(), true, true)
  const paidOn = expectDate(value.paid_on, pendingError())
  if (value.payment_confirmed !== true || requestId !== base.requestId) throw new Error(pendingError())
  return { request_id: requestId, amount_fen: amount, reference, paid_on: paidOn, payment_confirmed: true }
}

function parseStoredSeparationPayload(value: unknown, base: PendingBase): { payload: SalarySeparationPayload; endedOn: string } {
  if (!record(value) || !exactKeys(value, ["request_id", "ended_on", "reason", "scope_confirmed"])) {
    throw new Error(pendingError())
  }
  const requestId = expectUuid(value.request_id, pendingError())
  const endedOn = expectDate(value.ended_on, pendingError())
  const reason = expectText(value.reason, 500, pendingError(), true, false)
  if (value.scope_confirmed !== true || requestId !== base.requestId) throw new Error(pendingError())
  return { payload: { request_id: requestId, ended_on: endedOn, reason, scope_confirmed: true }, endedOn }
}

function parsePendingSalaryWrite(value: unknown): PendingSalaryWrite {
  if (!record(value)) throw new Error(pendingError())
  if (value.version !== 1) throw new Error(pendingError())
  const base: PendingBase = {
    version: 1,
    actor: expectUuid(value.actor, pendingError()),
    sessionId: expectText(value.sessionId, 200, pendingError(), false, true),
    requestId: expectUuid(value.requestId, pendingError()),
    accountId: expectUuid(value.accountId, pendingError()),
    month: expectMonth(value.month, pendingError()),
    summary: expectText(value.summary, 1000, pendingError(), true, false),
  }
  if (typeof value.kind !== "string") throw new Error(pendingError())
  if (value.kind === "salary-payment") {
    return { ...base, kind: "salary-payment", payload: parseStoredSalaryPaymentPayload(value.payload, base) }
  }
  if (value.kind === "supplement") {
    const stored = parseStoredSupplementPayload(value.payload, base)
    return { ...base, kind: "supplement", originalMonth: stored.originalMonth, payload: stored.payload }
  }
  if (value.kind === "supplement-payment") {
    return {
      ...base,
      kind: "supplement-payment",
      supplementId: expectUuid(value.supplementId, pendingError()),
      payload: parseStoredSupplementPaymentPayload(value.payload, base),
    }
  }
  if (value.kind === "separation") {
    const stored = parseStoredSeparationPayload(value.payload, base)
    return { ...base, kind: "separation", endedOn: stored.endedOn, payload: stored.payload }
  }
  throw new Error(pendingError())
}

export function readPendingSalaryWrites(key: string): PendingSalaryWrite[] {
  const raw = sessionStorage.getItem(key)
  if (!raw) return []
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    throw new Error(pendingError())
  }
  if (!Array.isArray(parsed) || parsed.length > 100) throw new Error(pendingError())
  const items = parsed.map(parsePendingSalaryWrite)
  const requests = new Set<string>()
  for (const item of items) {
    if (requests.has(item.requestId)) throw new Error(pendingError())
    requests.add(item.requestId)
  }
  return items
}

function pendingTarget(item: PendingSalaryWrite): string {
  if (item.kind === "salary-payment") return `salary-payment:${item.accountId}:${item.month}`
  if (item.kind === "separation") return `separation:${item.accountId}`
  if (item.kind === "supplement") return `supplement:${item.accountId}`
  return `supplement-payment:${item.supplementId}`
}

export function rememberPendingSalaryWrite(key: string, item: PendingSalaryWrite): PendingSalaryWrite[] {
  const existing = readPendingSalaryWrites(key)
  if (existing.some(row => row.requestId === item.requestId)) return existing
  if (existing.some(row => pendingTarget(row) === pendingTarget(item))) {
    throw new Error("该对象已有待核对的原请求，请先核对或使用原请求重试。")
  }
  const next = [...existing, item]
  try {
    sessionStorage.setItem(key, JSON.stringify(next))
    if (sessionStorage.getItem(key) !== JSON.stringify(next)) throw new Error("storage")
  } catch {
    throw new Error("浏览器无法保存原请求编号，本次未提交。")
  }
  return next
}

export function forgetPendingSalaryWrite(key: string, requestId: string): PendingSalaryWrite[] {
  const next = readPendingSalaryWrites(key).filter(item => item.requestId !== requestId)
  if (next.length) sessionStorage.setItem(key, JSON.stringify(next))
  else sessionStorage.removeItem(key)
  return next
}

export function createPendingSalaryPayment(
  actor: string, sessionId: string, accountLabel: string, payload: SalaryPaymentPayload,
): PendingSalaryWrite {
  return {
    version: 1,
    kind: "salary-payment",
    actor: requireUuid(actor, "平台身份无效。"),
    sessionId: evidenceText(sessionId, 200, "平台登录状态无效。"),
    requestId: payload.request_id,
    accountId: payload.account_id,
    month: payload.month,
    summary: `${accountLabel} · ${payload.month} · 线下实发 ¥${fenToYuanText(payload.amount_fen)}（凭证 ${payload.reference}，付款日期 ${payload.paid_on}）`,
    payload,
  }
}

export function createPendingSalarySeparation(
  actor: string, sessionId: string, accountId: string, accountLabel: string, month: string, payload: SalarySeparationPayload,
): PendingSalaryWrite {
  return {
    version: 1,
    kind: "separation",
    actor: requireUuid(actor, "平台身份无效。"),
    sessionId: evidenceText(sessionId, 200, "平台登录状态无效。"),
    requestId: payload.request_id,
    accountId: requireUuid(accountId, "员工账号无效。"),
    month: expectMonth(month, "月份无效。"),
    summary: `${accountLabel} · 离职日期 ${payload.ended_on} · 原因：${payload.reason}`,
    endedOn: payload.ended_on,
    payload,
  }
}

export function createPendingSalarySupplement(
  actor: string, sessionId: string, accountId: string, accountLabel: string, month: string, payload: SalarySupplementPayload,
): PendingSalaryWrite {
  return {
    version: 1,
    kind: "supplement",
    actor: requireUuid(actor, "平台身份无效。"),
    sessionId: evidenceText(sessionId, 200, "平台登录状态无效。"),
    requestId: payload.request_id,
    accountId: requireUuid(accountId, "员工账号无效。"),
    month: expectMonth(month, "月份无效。"),
    summary: `${accountLabel} · 原工资月 ${payload.original_month ?? "未关联"} · 补发 ¥${fenToYuanText(payload.amount_fen)}（依据 ${payload.basis_reference}）`,
    originalMonth: payload.original_month,
    payload,
  }
}

export function createPendingSalarySupplementPayment(
  actor: string, sessionId: string, accountId: string, accountLabel: string, month: string,
  supplementId: string, payload: SalarySupplementPaymentPayload,
): PendingSalaryWrite {
  return {
    version: 1,
    kind: "supplement-payment",
    actor: requireUuid(actor, "平台身份无效。"),
    sessionId: evidenceText(sessionId, 200, "平台登录状态无效。"),
    requestId: payload.request_id,
    accountId: requireUuid(accountId, "员工账号无效。"),
    month: expectMonth(month, "月份无效。"),
    supplementId: requireUuid(supplementId, "补发编号无效。"),
    summary: `${accountLabel} · 补发 ${supplementId} · ¥${fenToYuanText(payload.amount_fen)}（凭证 ${payload.reference}，付款日期 ${payload.paid_on}）`,
    payload,
  }
}
