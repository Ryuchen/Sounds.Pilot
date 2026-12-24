import type { PlatformProfile } from "./platform-session.ts"

export const SALARY_MAX_FEN = 1_000_000_000_000

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const MONTH = /^\d{4}-(?:0[1-9]|1[0-2])$/
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
const ACCOUNT_ROLES = new Set(["SUPER_ADMIN", "FINANCE", "ORDER_VIEWER", "ORDER_OPERATOR"])
const PLAN_KEYS = [
  "account_id", "month", "base_fen", "performance_fen", "confirmed",
  "adjustment_increase_fen", "adjustment_deduction_fen", "net_fen", "confirmed_at",
] as const
const MONTH_KEYS = ["month", "roster", "missing_plans", "unconfirmed_accounts", "results"] as const
const ADJUSTMENT_KEYS = [
  "id", "request_id", "account_id", "original_month", "due_month", "kind",
  "amount_fen", "remaining_fen", "deduction_source", "reason", "created_at",
] as const
const INTENT_KEYS = ["version", "actorId", "sessionId", "operation"] as const

export type SalaryAdjustmentKind = "CREDIT" | "DEBIT"
export type SalaryDeductionSource = "" | "REFUND_COMMISSION" | "OTHER"
export type SalaryPlan = {
  accountId: string
  month: string
  baseFen: number
  performanceFen: number
  confirmed: boolean
  adjustmentIncreaseFen: number | null
  adjustmentDeductionFen: number | null
  netFen: number | null
  confirmedAt: string | null
}
export type SalaryMonth = {
  month: string
  roster: string[] | null
  missingPlans: string[]
  unconfirmedAccounts: string[]
  plans: SalaryPlan[]
}
export type SalaryAdjustment = {
  id: string
  requestId: string
  accountId: string
  originalMonth: string
  dueMonth: string
  kind: SalaryAdjustmentKind
  amountFen: number
  remainingFen: number
  deductionSource: SalaryDeductionSource
  reason: string
  createdAt: string
}
export type SalaryAccount = {
  id: string
  username: string
  nickname: string
  isActive: boolean
  grants: { role: string; scopeSlug: string }[]
}
export type SalaryAccess = {
  view: boolean
  configure: boolean
  confirm: boolean
  accountDirectory: boolean
}
export type SalaryMonthRow = {
  accountId: string
  inRoster: boolean
  plan: SalaryPlan | null
}
export type SalaryIntentVerdict = {
  status: "applied" | "not_applied" | "conflict" | "unverifiable"
  message: string
}
export type SalaryAdjustmentVerdict = {
  status: "applied" | "not_found" | "conflict"
  message: string
  row: SalaryAdjustment | null
}
export type SalaryWriteIntent =
  | {
      version: 1; actorId: string; sessionId: string; operation: "roster"
      month: string; accountIds: string[]
    }
  | {
      version: 1; actorId: string; sessionId: string; operation: "plan"
      month: string; accountId: string; baseFen: number; performanceFen: number
    }
  | {
      version: 1; actorId: string; sessionId: string; operation: "confirm"
      month: string; accountId: string; baseFen: number; performanceFen: number
    }
  | {
      version: 1; actorId: string; sessionId: string; operation: "close"
      month: string; accountIds: string[]; totalFen: number | null
    }
  | {
      version: 1; actorId: string; sessionId: string; operation: "adjustment"
      requestId: string; accountId: string; originalMonth: string
      kind: SalaryAdjustmentKind; amountFen: number; reason: string
      deductionSource: SalaryDeductionSource
    }
export type SalaryIntentStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
function exactKeys(value: Record<string, unknown>, keys: readonly string[]) {
  const actual = Object.keys(value).sort()
  const expected = [...keys].sort()
  return actual.length === expected.length && actual.every((key, index) => key === expected[index])
}
function invalid(message: string): never {
  throw new Error(message)
}
function uuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value)
}
function isFen(value: unknown, positive = false): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) &&
    value >= (positive ? 1 : 0) && value <= SALARY_MAX_FEN
}
function isTotalFen(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}
function dateTime(value: unknown): value is string {
  return typeof value === "string" && DATE_TIME.test(value) && Number.isFinite(Date.parse(value))
}
function sameIdSet(left: readonly string[], right: readonly string[]) {
  const a = [...new Set(left)].sort()
  const b = [...new Set(right)].sort()
  return a.length === b.length && a.every((id, index) => id === b[index])
}
function accountIdList(value: unknown, label: string): string[] {
  if (!Array.isArray(value) || value.length > 10_000) invalid(`${label}格式异常`)
  const seen = new Set<string>()
  const ids: string[] = []
  for (const item of value) {
    if (!uuid(item) || seen.has(item)) invalid(`${label}格式异常或重复`)
    seen.add(item)
    ids.push(item)
  }
  return ids.sort()
}
function isAdjustmentKind(value: unknown): value is SalaryAdjustmentKind {
  return value === "CREDIT" || value === "DEBIT"
}
function isDeductionSource(kind: SalaryAdjustmentKind, value: unknown): value is SalaryDeductionSource {
  if (typeof value !== "string") return false
  return kind === "CREDIT" ? value === "" : value === "REFUND_COMMISSION" || value === "OTHER"
}

export function salaryPeriodAccess(profile: PlatformProfile): SalaryAccess {
  const identity = profile.identity_type === "platform"
  const globalSuper = identity &&
    profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")
  const globalFinance = identity &&
    profile.grants.some(grant => grant.role === "FINANCE" && grant.scope_slug === "*")
  const allowed = globalSuper || globalFinance
  return { view: allowed, configure: allowed, confirm: allowed, accountDirectory: globalSuper }
}

export function isSalaryMonth(value: unknown): value is string {
  return typeof value === "string" && MONTH.test(value) &&
    Number.isFinite(Date.parse(`${value}-01T00:00:00Z`))
}

/** Parse non-negative RMB input without floating point; returns integer fen or null. */
export function parseSalaryFenInput(value: string): number | null {
  const text = value.trim()
  const match = /^(0|[1-9]\d*)(?:\.(\d{1,2}))?$/.exec(text)
  if (!match || match[1] === undefined) return null
  const whole = match[1]
  const fraction = (match[2] ?? "").padEnd(2, "0")
  if (whole.length > 13) return null
  const fen = BigInt(whole) * 100n + BigInt(fraction)
  if (fen > BigInt(SALARY_MAX_FEN)) return null
  return Number(fen)
}

export function formatSalaryFenInput(fen: number): string {
  if (!Number.isSafeInteger(fen) || fen < 0) return ""
  const whole = Math.floor(fen / 100)
  const fraction = String(fen % 100).padStart(2, "0")
  return `${whole}.${fraction}`
}

export function formatSalaryFen(fen: number | null | undefined): string {
  if (typeof fen !== "number" || !Number.isSafeInteger(fen) || fen < 0) return "—"
  const text = formatSalaryFenInput(fen)
  if (!text) return "—"
  const point = text.indexOf(".")
  const whole = text.slice(0, point).replace(/\B(?=(\d{3})+(?!\d))/g, ",")
  return `¥${whole}${text.slice(point)}`
}

export function parseSalaryPlan(value: unknown): SalaryPlan {
  if (!record(value) || !exactKeys(value, PLAN_KEYS)) invalid("平台工资方案响应格式异常")
  const accountId = value.account_id
  const month = value.month
  const baseFen = value.base_fen
  const performanceFen = value.performance_fen
  const confirmed = value.confirmed
  if (!uuid(accountId) || !isSalaryMonth(month) || !isFen(baseFen) || !isFen(performanceFen) ||
      typeof confirmed !== "boolean") {
    invalid("平台工资方案响应格式异常")
  }
  const increase = value.adjustment_increase_fen
  const deduction = value.adjustment_deduction_fen
  const netFen = value.net_fen
  const confirmedAt = value.confirmed_at
  if (!confirmed) {
    if (increase !== null || deduction !== null || netFen !== null || confirmedAt !== null) {
      invalid("未确认工资方案的调整或确认字段异常")
    }
    return {
      accountId, month, baseFen, performanceFen, confirmed: false,
      adjustmentIncreaseFen: null, adjustmentDeductionFen: null, netFen: null, confirmedAt: null,
    }
  }
  if (!isFen(increase) || !isFen(deduction) || !isFen(netFen) || !dateTime(confirmedAt)) {
    invalid("已确认工资快照字段异常")
  }
  const expectedNet = baseFen + performanceFen + increase - deduction
  if (expectedNet !== netFen) invalid("已确认工资快照金额不一致")
  return {
    accountId, month, baseFen, performanceFen, confirmed: true,
    adjustmentIncreaseFen: increase,
    adjustmentDeductionFen: deduction,
    netFen,
    confirmedAt,
  }
}

export function parseSalaryMonth(value: unknown, expectedMonth?: string): SalaryMonth {
  if (!record(value) || !exactKeys(value, MONTH_KEYS)) invalid("平台工资月度响应格式或月份异常")
  const month = value.month
  if (!isSalaryMonth(month) || (expectedMonth !== undefined && month !== expectedMonth)) {
    invalid("平台工资月度响应格式或月份异常")
  }
  const rosterValue = value.roster
  const roster = rosterValue === null ? null : accountIdList(rosterValue, "应发人员名单")
  const missingPlans = accountIdList(value.missing_plans, "待配置人员名单")
  const unconfirmedAccounts = accountIdList(value.unconfirmed_accounts, "待确认人员名单")
  const results = value.results
  if (!Array.isArray(results) || results.length > 10_000) {
    invalid("平台工资方案列表格式异常")
  }
  const plans = results.map(parseSalaryPlan)
  const planIds = new Set<string>()
  const confirmedIds = new Set<string>()
  for (const plan of plans) {
    if (plan.month !== month) invalid("平台工资方案月份与请求不一致")
    if (planIds.has(plan.accountId)) invalid("平台工资方案出现重复人员")
    planIds.add(plan.accountId)
    if (plan.confirmed) confirmedIds.add(plan.accountId)
  }
  if (roster === null) {
    if (missingPlans.length || unconfirmedAccounts.length) invalid("平台工资名单状态不一致")
  } else {
    const expectedMissing = roster.filter(id => !planIds.has(id))
    const expectedUnconfirmed = roster.filter(id => !confirmedIds.has(id))
    if (!sameIdSet(missingPlans, expectedMissing) || !sameIdSet(unconfirmedAccounts, expectedUnconfirmed)) {
      invalid("平台工资名单与方案状态不一致")
    }
  }
  return { month, roster, missingPlans, unconfirmedAccounts, plans }
}

export function parseSalaryRosterResult(value: unknown, expected: { month: string; accountIds: readonly string[] }): string[] {
  if (!record(value) || !exactKeys(value, ["month", "roster"])) {
    invalid("薪资名单回执格式或月份异常")
  }
  const month = value.month
  const rosterValue = value.roster
  if (!isSalaryMonth(month) || month !== expected.month) invalid("薪资名单回执格式或月份异常")
  const roster = accountIdList(rosterValue, "应发人员名单回执")
  if (!sameIdSet(roster, expected.accountIds)) invalid("薪资名单回执与请求内容不一致")
  return roster
}

export function parseSalaryCloseResult(value: unknown, expected: { month: string; accountIds: readonly string[] }): string[] {
  if (!record(value) || !exactKeys(value, ["month", "roster", "closed"])) {
    invalid("薪资关账回执格式或月份异常")
  }
  const month = value.month
  const rosterValue = value.roster
  const closed = value.closed
  if (!isSalaryMonth(month) || month !== expected.month || closed !== true) {
    invalid("薪资关账回执格式或月份异常")
  }
  const roster = accountIdList(rosterValue, "关账名单回执")
  if (!sameIdSet(roster, expected.accountIds)) invalid("薪资关账回执名单与请求不一致")
  return roster
}

export function parseSalaryAdjustment(value: unknown): SalaryAdjustment {
  if (!record(value) || !exactKeys(value, ADJUSTMENT_KEYS)) {
    invalid("平台薪资调整记录格式异常")
  }
  const id = value.id
  const requestId = value.request_id
  const accountId = value.account_id
  const originalMonth = value.original_month
  const dueMonth = value.due_month
  const kind = value.kind
  const amountFen = value.amount_fen
  const remainingFen = value.remaining_fen
  const source = value.deduction_source
  const reason = value.reason
  const createdAt = value.created_at
  if (!uuid(id) || !uuid(requestId) || !uuid(accountId) ||
      !isSalaryMonth(originalMonth) || !isSalaryMonth(dueMonth) || dueMonth <= originalMonth ||
      !isAdjustmentKind(kind) || !isFen(amountFen, true) || !isFen(remainingFen) ||
      remainingFen > amountFen) {
    invalid("平台薪资调整记录格式异常")
  }
  if (!isDeductionSource(kind, source)) {
    invalid("平台薪资调整扣减来源异常")
  }
  if (typeof reason !== "string" || !reason || reason.length > 500 ||
      reason.trim() !== reason || !dateTime(createdAt)) {
    invalid("平台薪资调整原因或时间异常")
  }
  return {
    id, requestId, accountId, originalMonth, dueMonth, kind,
    amountFen, remainingFen, deductionSource: source, reason, createdAt,
  }
}

export function parseSalaryAdjustmentList(value: unknown): SalaryAdjustment[] {
  if (!record(value) || !exactKeys(value, ["results"])) {
    invalid("平台薪资调整列表格式异常")
  }
  const results = value.results
  if (!Array.isArray(results) || results.length > 100_000) {
    invalid("平台薪资调整列表格式异常")
  }
  const rows = results.map(parseSalaryAdjustment)
  const ids = new Set<string>()
  const requestIds = new Set<string>()
  for (const row of rows) {
    if (ids.has(row.id) || requestIds.has(row.requestId)) invalid("平台薪资调整列表出现重复记录")
    ids.add(row.id)
    requestIds.add(row.requestId)
  }
  return rows
}

export function parseSalaryAdjustmentResult(value: unknown): SalaryAdjustment {
  return parseSalaryAdjustment(value)
}

export function parseSalaryAccountDirectory(value: unknown): SalaryAccount[] {
  if (!record(value) || !exactKeys(value, ["results"])) {
    invalid("平台账号目录响应格式异常")
  }
  const results = value.results
  if (!Array.isArray(results) || results.length > 10_000) {
    invalid("平台账号目录响应格式异常")
  }
  const ids = new Set<string>()
  const accounts: SalaryAccount[] = []
  for (const item of results) {
    if (!record(item)) invalid("平台账号目录记录格式异常")
    const id = item.id
    const username = item.username
    const nickname = item.nickname
    const isActive = item.is_active
    const rawGrants = item.grants
    if (!uuid(id) || ids.has(id) ||
        typeof username !== "string" || !username.trim() || username.length > 150 ||
        typeof nickname !== "string" || nickname.length > 80 ||
        typeof isActive !== "boolean" || !Array.isArray(rawGrants) || rawGrants.length > 1_000) {
      invalid("平台账号目录记录格式异常")
    }
    const grants: SalaryAccount["grants"] = []
    for (const grant of rawGrants) {
      if (!record(grant)) invalid("平台账号职能授权格式异常")
      const role = grant.role
      const scopeSlug = grant.scope_slug
      if (typeof role !== "string" || !ACCOUNT_ROLES.has(role) ||
          typeof scopeSlug !== "string" ||
          (scopeSlug !== "*" && !STORE_SLUG.test(scopeSlug))) {
        invalid("平台账号职能授权格式异常")
      }
      grants.push({ role, scopeSlug })
    }
    ids.add(id)
    accounts.push({ id, username, nickname, isActive, grants })
  }
  return accounts
}

export function salaryAccountLabel(
  id: string,
  accounts: readonly SalaryAccount[] | null,
  identity: { id: string; username: string; nickname?: string },
): string {
  const account = accounts?.find(item => item.id === id)
  if (account) {
    const nickname = account.nickname.trim()
    if (!nickname) return account.username
    return nickname === account.username ? nickname : `${nickname}（${account.username}）`
  }
  if (identity.id === id) return identity.nickname?.trim() || identity.username
  return `平台账号 ${id.slice(0, 8)}…`
}

function isGlobalFinanceAccount(account: SalaryAccount) {
  return account.isActive &&
    account.grants.some(grant => grant.role === "FINANCE" && grant.scopeSlug === "*")
}

export function salaryRosterCandidateIds(
  month: SalaryMonth | null,
  accounts: readonly SalaryAccount[] | null,
  profile: PlatformProfile,
): string[] {
  const ids = new Set<string>()
  if (accounts) {
    for (const account of accounts) if (isGlobalFinanceAccount(account)) ids.add(account.id)
  }
  if (month) {
    for (const id of month.roster ?? []) ids.add(id)
    for (const plan of month.plans) ids.add(plan.accountId)
    for (const id of month.missingPlans) ids.add(id)
    for (const id of month.unconfirmedAccounts) ids.add(id)
  }
  if (profile.grants.some(grant => grant.role === "FINANCE" && grant.scope_slug === "*")) ids.add(profile.id)
  return [...ids].sort()
}

export function salaryAdjustmentAccountIds(
  month: SalaryMonth | null,
  adjustments: readonly SalaryAdjustment[],
  accounts: readonly SalaryAccount[] | null,
  profile: PlatformProfile,
): string[] {
  const ids = new Set(salaryRosterCandidateIds(month, accounts, profile))
  for (const row of adjustments) ids.add(row.accountId)
  return [...ids].sort()
}

export function salaryMonthRows(month: SalaryMonth): SalaryMonthRow[] {
  const ids = new Set<string>()
  for (const id of month.roster ?? []) ids.add(id)
  for (const plan of month.plans) ids.add(plan.accountId)
  for (const id of month.missingPlans) ids.add(id)
  for (const id of month.unconfirmedAccounts) ids.add(id)
  const roster = new Set(month.roster ?? [])
  const plans = new Map<string, SalaryPlan>()
  for (const plan of month.plans) plans.set(plan.accountId, plan)
  return [...ids].sort().map(accountId => ({
    accountId, inRoster: roster.has(accountId), plan: plans.get(accountId) ?? null,
  }))
}

export function normalizeSalaryAccountIds(value: readonly string[]): string[] | null {
  const seen = new Set<string>()
  for (const id of value) {
    if (!uuid(id) || seen.has(id)) return null
    seen.add(id)
  }
  return [...seen].sort()
}

export function salaryCloseBlockers(month: SalaryMonth): string[] {
  const blockers: string[] = []
  if (month.roster === null) blockers.push("请先确认本月应发人员名单")
  if (month.missingPlans.length) blockers.push(`尚有 ${month.missingPlans.length} 人未配置薪资方案`)
  if (month.unconfirmedAccounts.length) blockers.push(`尚有 ${month.unconfirmedAccounts.length} 人未确认工资`)
  const planIds = new Set(month.plans.map(plan => plan.accountId))
  const roster = new Set(month.roster ?? [])
  if (month.roster !== null && [...planIds].some(id => !roster.has(id))) {
    blockers.push("存在未列入应发名单的薪资方案")
  }
  if (month.plans.some(plan => !plan.confirmed)) blockers.push("存在未确认工资的薪资方案")
  return blockers
}

export function salaryConfirmedTotalFen(month: SalaryMonth): number | null {
  if (salaryCloseBlockers(month).length) return null
  let total = 0
  for (const plan of month.plans) {
    const net = plan.netFen
    if (net === null) return null
    total += net
    if (!Number.isSafeInteger(total)) return null
  }
  return total
}

export function salaryIntentStorageKey(actorId: string, sessionId: string) {
  return `pilot:platform-salary-period:pending:${actorId}:${sessionId}`
}

export function parseSalaryWriteIntent(
  value: unknown,
  expected: { actorId: string; sessionId: string },
): SalaryWriteIntent {
  if (!record(value) || value.version !== 1) {
    invalid("浏览器中的原薪资请求与当前登录身份不一致。")
  }
  const actorId = value.actorId
  const sessionId = value.sessionId
  if (!uuid(actorId) || typeof sessionId !== "string" ||
      !sessionId || sessionId.length > 200 ||
      actorId !== expected.actorId || sessionId !== expected.sessionId) {
    invalid("浏览器中的原薪资请求与当前登录身份不一致。")
  }
  const base: { version: 1; actorId: string; sessionId: string } = {
    version: 1, actorId, sessionId,
  }
  if (value.operation === "roster") {
    const month = value.month
    const accountIds = value.accountIds
    if (!exactKeys(value, [...INTENT_KEYS, "month", "accountIds"]) || !isSalaryMonth(month)) {
      invalid("原薪资名单请求格式异常。")
    }
    return { ...base, operation: "roster", month, accountIds: accountIdList(accountIds, "名单请求人员") }
  }
  if (value.operation === "plan" || value.operation === "confirm") {
    const operation = value.operation
    const month = value.month
    const accountId = value.accountId
    const baseFen = value.baseFen
    const performanceFen = value.performanceFen
    if (!exactKeys(value, [...INTENT_KEYS, "month", "accountId", "baseFen", "performanceFen"]) ||
        !isSalaryMonth(month) || !uuid(accountId) ||
        !isFen(baseFen) || !isFen(performanceFen)) {
      invalid("原薪资方案或确认请求格式异常。")
    }
    if (operation === "plan") {
      return { ...base, operation: "plan", month, accountId, baseFen, performanceFen }
    }
    return { ...base, operation: "confirm", month, accountId, baseFen, performanceFen }
  }
  if (value.operation === "close") {
    const month = value.month
    const accountIds = value.accountIds
    const totalFen = value.totalFen
    if (!exactKeys(value, [...INTENT_KEYS, "month", "accountIds", "totalFen"]) ||
        !isSalaryMonth(month)) {
      invalid("原薪资关账请求格式异常。")
    }
    const total = totalFen === null
      ? null
      : isTotalFen(totalFen) ? totalFen : invalid("原薪资关账请求格式异常。")
    return {
      ...base, operation: "close", month,
      accountIds: accountIdList(accountIds, "关账请求人员"), totalFen: total,
    }
  }
  if (value.operation === "adjustment") {
    const requestId = value.requestId
    const accountId = value.accountId
    const originalMonth = value.originalMonth
    const kind = value.kind
    const amountFen = value.amountFen
    const reason = value.reason
    const deductionSource = value.deductionSource
    if (!exactKeys(value, [
          ...INTENT_KEYS, "requestId", "accountId", "originalMonth",
          "kind", "amountFen", "reason", "deductionSource",
        ]) || !uuid(requestId) || !uuid(accountId) ||
        !isSalaryMonth(originalMonth) ||
        !isAdjustmentKind(kind) ||
        !isFen(amountFen, true) ||
        typeof reason !== "string" || !reason || reason.length > 500 ||
        reason.trim() !== reason) {
      invalid("原薪资调整请求格式异常。")
    }
    if (!isDeductionSource(kind, deductionSource)) invalid("原薪资调整请求格式异常。")
    return {
      ...base, operation: "adjustment", requestId, accountId, originalMonth,
      kind, amountFen, reason,
      deductionSource,
    }
  }
  invalid("原薪资请求操作类型异常。")
}

export function readSalaryIntent(
  storage: SalaryIntentStorage,
  key: string,
  expected: { actorId: string; sessionId: string },
): SalaryWriteIntent | null {
  const raw = storage.getItem(key)
  if (raw === null || raw === "") return null
  let value: unknown = null
  try {
    value = JSON.parse(raw)
  } catch {
    invalid("浏览器中的原薪资请求无法读取，请先核对服务端薪资记录。")
  }
  return parseSalaryWriteIntent(value, expected)
}

export function storeSalaryIntent(storage: SalaryIntentStorage, key: string, intent: SalaryWriteIntent) {
  try {
    storage.setItem(key, JSON.stringify(intent))
  } catch {
    throw new Error("浏览器无法保存原薪资请求，本次未提交。")
  }
}

export function clearSalaryIntent(storage: SalaryIntentStorage, key: string) {
  storage.removeItem(key)
}

export function sameSalaryIntent(left: SalaryWriteIntent, right: SalaryWriteIntent): boolean {
  if (left.operation !== right.operation || left.actorId !== right.actorId ||
      left.sessionId !== right.sessionId) return false
  switch (left.operation) {
    case "roster":
      return right.operation === "roster" && left.month === right.month &&
        sameIdSet(left.accountIds, right.accountIds)
    case "plan":
      return right.operation === "plan" && left.month === right.month &&
        left.accountId === right.accountId && left.baseFen === right.baseFen &&
        left.performanceFen === right.performanceFen
    case "confirm":
      return right.operation === "confirm" && left.month === right.month &&
        left.accountId === right.accountId && left.baseFen === right.baseFen &&
        left.performanceFen === right.performanceFen
    case "close":
      return right.operation === "close" && left.month === right.month &&
        left.totalFen === right.totalFen && sameIdSet(left.accountIds, right.accountIds)
    case "adjustment":
      return right.operation === "adjustment" && left.requestId === right.requestId &&
        left.accountId === right.accountId && left.originalMonth === right.originalMonth &&
        left.kind === right.kind && left.amountFen === right.amountFen &&
        left.reason === right.reason && left.deductionSource === right.deductionSource
  }
  return false
}

export function verifySalaryIntent(intent: SalaryWriteIntent, month: SalaryMonth): SalaryIntentVerdict {
  if (intent.operation === "adjustment") {
    return { status: "unverifiable", message: "请核对薪资调整记录中的原请求编号。" }
  }
  if (intent.operation === "close") {
    return {
      status: "unverifiable",
      message: "服务端未提供关账结果的单独查询；请按原名单核对后重试同一关账请求，服务端会幂等处理。",
    }
  }
  if (intent.month !== month.month) {
    return { status: "not_applied", message: "核对月份与原请求不一致，原请求仍保留。" }
  }
  if (intent.operation === "roster") {
    if (month.roster && sameIdSet(month.roster, intent.accountIds)) {
      return { status: "applied", message: `已核对 ${intent.month} 应发人员名单已保存，共 ${month.roster.length} 人。` }
    }
    return { status: "not_applied", message: "尚未查到本次应发人员名单保存结果，原请求仍保留。" }
  }
  const plan = month.plans.find(row => row.accountId === intent.accountId)
  if (intent.operation === "plan") {
    if (plan && plan.baseFen === intent.baseFen && plan.performanceFen === intent.performanceFen) {
      return { status: "applied", message: `已核对 ${intent.month} 薪资方案已保存。` }
    }
    return { status: "not_applied", message: "尚未查到本次薪资方案保存结果，原请求仍保留。" }
  }
  if (!plan || !plan.confirmed) {
    return { status: "not_applied", message: "尚未查到本次工资确认结果，原请求仍保留。" }
  }
  if (plan.baseFen === intent.baseFen && plan.performanceFen === intent.performanceFen) {
    return {
      status: "applied",
      message: `已核对 ${intent.month} 工资已确认，净额 ${formatSalaryFen(plan.netFen)}。`,
    }
  }
  return {
    status: "conflict",
    message: "该月工资已确认，但快照金额与原方案不同，请人工核对；不会按原请求覆盖。",
  }
}

export function verifySalaryAdjustmentIntent(
  intent: Extract<SalaryWriteIntent, { operation: "adjustment" }>,
  rows: readonly SalaryAdjustment[],
): SalaryAdjustmentVerdict {
  const row = rows.find(item => item.requestId === intent.requestId)
  if (!row) {
    return { status: "not_found", message: "暂未查到原调整请求编号的记录，结果仍待核对。", row: null }
  }
  if (row.accountId === intent.accountId && row.originalMonth === intent.originalMonth &&
      row.kind === intent.kind && row.amountFen === intent.amountFen &&
      row.reason === intent.reason && row.deductionSource === intent.deductionSource) {
    return {
      status: "applied",
      message: `原调整请求已登记：计入 ${row.dueMonth}，金额 ${formatSalaryFen(row.amountFen)}，剩余待结转 ${formatSalaryFen(row.remainingFen)}。`,
      row,
    }
  }
  return {
    status: "conflict",
    message: "原请求编号已有不同内容的薪资调整，请人工核对，不会按本次内容覆盖。",
    row,
  }
}
