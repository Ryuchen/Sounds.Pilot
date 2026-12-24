export type SeparationStateFilter = "pending_reemployment" | "reemployed" | "all"

export type CursorListPage<T> = {
  list: T[]
  hasMore: boolean
  nextAfterId: number | null
}

export type SeparationSettlement = {
  id: number
  accountId: number
  accountName: string | null
  accountNo: string
  finalRunId: number
  month: string
  settledFen: number
  reference: string
  note: string
  confirmedById: number
  confirmedAt: string
  reemploymentId: number | null
  reemployedAt: string | null
}

export type PerformanceWaiver = {
  id: number
  settlementId: number
  accountId: number
  originalRunId: number
  refundId: number | null
  addonRefundId: number | null
  amountFen: number
  reason: string
  createdAt: string
}

export type ReemploymentRefundWaiver = {
  id: number
  settlementId: number
  accountId: number
  planId: number
  sourceRunId: number
  refundId: number | null
  addonRefundId: number | null
  sourcePaymentId: number
  waivedPerformanceFen: number | null
  reason: string
  createdAt: string
}

export type ConfirmedSnapshotEmployee = {
  runId: number
  month: string
  accountId: number
  accountName: string
  totalFen: number
  planName: string | null
  positionName: string | null
}

export type ConfirmedRunSnapshot = {
  runId: number
  month: string
  confirmedAt: string
  lines: ConfirmedSnapshotEmployee[]
}

export type SeparationSalaryPlan = {
  id: number
  name: string
  revision: number
  positionName: string
  baseFen: number
  performanceFen: number
  targetFen: number
  targetScope: string
  dispatchDayBps: number
  dispatchNightBps: number
  rechargeBps: number
  aftersaleFeeFen: number
  examFeeFen: number
  examCommissionBps: number
}

export type CloseoutPayload = {
  run_id: number
  account_id: number
  settled_fen: number
  reference: string
  note: string
  all_wages_settled: true
}

export type CloseoutReceipt = {
  id: number
  accountId: number
  finalRunId: number
  settledFen: number
  waivedFen: number
  confirmedAt: string
}

export type ReemploymentPayload = {
  action: "reemploy"
  account_id: number
  settlement_id: number
  reason: string
}

export type ReemploymentReceipt = {
  id: number
  accountId: number
  settlementId: number
  reason: string
  createdAt: string
}

export type ReemploymentPlanPayload = {
  action: "set_reemployment_plan"
  reemployment_id: number
  plan_id: number
  revision: number
}

export type ReemploymentPlanReceipt = {
  id: number
  reemploymentId: number
  planId: number
  planRevision: number
  planName: string
  effectiveAt: string
}

export type SeparationFailureKind = "unknown" | "denied" | "conflict" | "invalid"

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function requireRecord(value: unknown, message: string): Record<string, unknown> {
  if (!isRecord(value)) throw new Error(message)
  return value
}

function requireString(value: unknown, message: string): string {
  if (typeof value !== "string") throw new Error(message)
  return value
}

function requirePositiveInt(value: unknown, message: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value <= 0) throw new Error(message)
  return value
}

function requireNonNegativeInt(value: unknown, message: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) throw new Error(message)
  return value
}

function optionalPositiveInt(value: unknown, message: string): number | null {
  if (value === null || value === undefined) return null
  return requirePositiveInt(value, message)
}

function nullableString(value: unknown, message: string): string | null {
  if (value === null || value === undefined) return null
  return requireString(value, message)
}

function parseCursorPage<T extends { id: number }>(
  value: unknown,
  cursor: number,
  parseRow: (raw: unknown) => T,
  label: string,
): CursorListPage<T> {
  const root = requireRecord(value, `${label}回执数据不完整。`)
  const rawList = root.list
  if (!Array.isArray(rawList)) throw new Error(`${label}列表数据不完整。`)
  const hasMoreRaw = root.has_more
  if (typeof hasMoreRaw !== "boolean") throw new Error(`${label}分页标记不完整。`)
  const nextRaw = root.next_after_id
  let nextAfterId: number | null = null
  if (nextRaw !== null) {
    if (typeof nextRaw !== "number" || !Number.isSafeInteger(nextRaw) || nextRaw <= 0) {
      throw new Error(`${label}列表游标无效，请刷新后重试。`)
    }
    nextAfterId = nextRaw
  }
  if (nextAfterId !== null && nextAfterId <= cursor) {
    throw new Error(`${label}列表游标未前进，请刷新后重试。`)
  }
  const list = rawList.map(parseRow)
  let previous = cursor
  for (const item of list) {
    if (item.id <= previous) throw new Error(`${label}列表顺序待核对，请刷新后重试。`)
    previous = item.id
  }
  if (hasMoreRaw && (nextAfterId === null || list.length === 0)) {
    throw new Error(`${label}分页游标缺失，请刷新后重试。`)
  }
  return { list, hasMore: hasMoreRaw, nextAfterId }
}

function parseSettlementRow(raw: unknown): SeparationSettlement {
  const row = requireRecord(raw, "离职结清记录数据不完整。")
  const month = requireString(row.month, "结清记录月份不完整。")
  if (!/^\d{4}-\d{2}$/.test(month)) throw new Error("结清记录月份格式待核对。")
  const reemployedAt = row.reemployed_at
  if (reemployedAt !== null && reemployedAt !== undefined && typeof reemployedAt !== "string") {
    throw new Error("复职时间待核对。")
  }
  return {
    id: requirePositiveInt(row.id, "结清记录编号不完整。"),
    accountId: requirePositiveInt(row.account_id, "结清记录员工编号不完整。"),
    accountName: nullableString(row.account_name, "结清记录员工姓名待核对。"),
    accountNo: requireString(row.account_no, "结清记录员工账号不完整。"),
    finalRunId: requirePositiveInt(row.final_run_id, "结清记录快照编号不完整。"),
    month,
    settledFen: requireNonNegativeInt(row.settled_fen, "结清记录金额待核对。"),
    reference: requireString(row.reference, "结清记录线下凭证待核对。"),
    note: requireString(row.note, "结清记录核对说明待核对。"),
    confirmedById: requirePositiveInt(row.confirmed_by_id, "结清确认人待核对。"),
    confirmedAt: requireString(row.confirmed_at, "结清确认时间待核对。"),
    reemploymentId: optionalPositiveInt(row.reemployment_id, "复职记录编号待核对。"),
    reemployedAt: reemployedAt ?? null,
  }
}

export function parseSettlementPage(value: unknown, cursor = 0): CursorListPage<SeparationSettlement> {
  if (!Number.isSafeInteger(cursor) || cursor < 0) throw new Error("结清列表游标无效。")
  return parseCursorPage(value, cursor, parseSettlementRow, "离职结清")
}

export function parseSettlementReadback(value: unknown, expectedId: number): SeparationSettlement | null {
  if (!Number.isSafeInteger(expectedId) || expectedId <= 0) throw new Error("结清记录编号无效。")
  const page = parseSettlementPage(value, 0)
  if (page.list.length > 1) throw new Error("离职结清回读结果不唯一，请刷新后核对。")
  const row = page.list[0] ?? null
  if (row && row.id !== expectedId) throw new Error("离职结清回读编号不一致，请刷新后核对。")
  return row
}

function parsePerformanceWaiverRow(raw: unknown): PerformanceWaiver {
  const row = requireRecord(raw, "离职绩效免追记录数据不完整。")
  return {
    id: requirePositiveInt(row.id, "免追记录编号不完整。"),
    settlementId: requirePositiveInt(row.settlement_id, "免追结算编号不完整。"),
    accountId: requirePositiveInt(row.account_id, "免追员工编号不完整。"),
    originalRunId: requirePositiveInt(row.original_run_id, "原工资快照编号不完整。"),
    refundId: optionalPositiveInt(row.refund_id, "退款编号待核对。"),
    addonRefundId: optionalPositiveInt(row.addon_refund_id, "附加退款编号待核对。"),
    amountFen: requireNonNegativeInt(row.amount_fen, "免追金额待核对。"),
    reason: requireString(row.reason, "免追原因待核对。"),
    createdAt: requireString(row.created_at, "免追记录时间待核对。"),
  }
}

export function parsePerformanceWaiverPage(value: unknown, cursor = 0): CursorListPage<PerformanceWaiver> {
  if (!Number.isSafeInteger(cursor) || cursor < 0) throw new Error("免追列表游标无效。")
  return parseCursorPage(value, cursor, parsePerformanceWaiverRow, "离职绩效免追")
}

function parseReemploymentRefundWaiverRow(raw: unknown): ReemploymentRefundWaiver {
  const row = requireRecord(raw, "复职退款免追记录数据不完整。")
  const waivedRaw = row.waived_performance_fen
  const waivedPerformanceFen = waivedRaw === null || waivedRaw === undefined
    ? null
    : requireNonNegativeInt(waivedRaw, "复职退款免追绩效金额待核对。")
  return {
    id: requirePositiveInt(row.id, "复职退款免追记录编号不完整。"),
    settlementId: requirePositiveInt(row.settlement_id, "复职退款免追结算编号不完整。"),
    accountId: requirePositiveInt(row.account_id, "复职退款免追员工编号不完整。"),
    planId: requirePositiveInt(row.plan_id, "复职方案编号不完整。"),
    sourceRunId: requirePositiveInt(row.source_run_id, "复职原周期快照编号不完整。"),
    refundId: optionalPositiveInt(row.refund_id, "复职退款编号待核对。"),
    addonRefundId: optionalPositiveInt(row.addon_refund_id, "复职附加退款编号待核对。"),
    sourcePaymentId: requirePositiveInt(row.source_payment_id, "复职退款支付编号不完整。"),
    waivedPerformanceFen,
    reason: requireString(row.reason, "复职退款免追原因待核对。"),
    createdAt: requireString(row.created_at, "复职退款免追记录时间待核对。"),
  }
}

export function parseReemploymentRefundWaiverPage(
  value: unknown,
  cursor = 0,
): CursorListPage<ReemploymentRefundWaiver> {
  if (!Number.isSafeInteger(cursor) || cursor < 0) throw new Error("复职退款免追列表游标无效。")
  return parseCursorPage(value, cursor, parseReemploymentRefundWaiverRow, "复职退款免追")
}

export function parseConfirmedRunSnapshots(value: unknown): ConfirmedRunSnapshot[] {
  const root = requireRecord(value, "已确认工资快照列表不完整。")
  const rawList = root.list
  if (!Array.isArray(rawList)) throw new Error("已确认工资快照列表不完整。")
  const snapshots: ConfirmedRunSnapshot[] = []
  for (const rawRun of rawList) {
    const run = requireRecord(rawRun, "已确认工资快照记录不完整。")
    const runId = requirePositiveInt(run.id, "已确认工资快照编号不完整。")
    const month = requireString(run.month, "已确认工资快照月份不完整。")
    if (!/^\d{4}-\d{2}$/.test(month)) throw new Error("已确认工资快照月份格式待核对。")
    const snapshot = run.snapshot
    if (!isRecord(snapshot)) continue
    const rawLines = snapshot.lines
    if (!Array.isArray(rawLines)) continue
    if (snapshot.month !== month || snapshot.can_confirm !== true) continue
    const seen = new Set<number>()
    const lines: ConfirmedSnapshotEmployee[] = []
    let valid = true
    for (const rawLine of rawLines) {
      if (!isRecord(rawLine)) {
        valid = false
        break
      }
      const accountId = rawLine.account
      const totalFen = rawLine.total_fen
      const accountName = rawLine.account_name
      if (typeof accountId !== "number" || !Number.isSafeInteger(accountId) || accountId <= 0 ||
          seen.has(accountId) || typeof accountName !== "string" || !accountName.trim() ||
          typeof totalFen !== "number" || !Number.isSafeInteger(totalFen) || totalFen < 0) {
        valid = false
        break
      }
      seen.add(accountId)
      lines.push({
        runId,
        month,
        accountId,
        accountName,
        totalFen,
        planName: typeof rawLine.plan_name === "string" ? rawLine.plan_name : null,
        positionName: typeof rawLine.position_name === "string" ? rawLine.position_name : null,
      })
    }
    if (!valid || lines.length === 0) continue
    const confirmedAt = typeof run.confirmed_at === "string" ? run.confirmed_at : ""
    snapshots.push({ runId, month, confirmedAt, lines })
  }
  return snapshots
}

export function parseSalaryPlanOptions(value: unknown): SeparationSalaryPlan[] {
  if (!Array.isArray(value)) throw new Error("薪资方案列表回执不完整。")
  const plans: SeparationSalaryPlan[] = []
  for (const raw of value) {
    const row = requireRecord(raw, "薪资方案数据不完整。")
    if (row.is_active !== true) continue
    const name = requireString(row.name, "薪资方案名称不完整。")
    if (!name.trim()) throw new Error("薪资方案名称不完整。")
    const targetScope = requireString(row.target_scope, "薪资方案绩效范围不完整。")
    plans.push({
      id: requirePositiveInt(row.id, "薪资方案编号不完整。"),
      name,
      revision: requirePositiveInt(row.revision, "薪资方案版本不完整。"),
      positionName: requireString(row.position_name, "薪资方案岗位不完整。"),
      baseFen: requireNonNegativeInt(row.base_fen, "薪资方案底薪待核对。"),
      performanceFen: requireNonNegativeInt(row.performance_fen, "薪资方案绩效待核对。"),
      targetFen: requireNonNegativeInt(row.target_fen, "薪资方案目标待核对。"),
      targetScope,
      dispatchDayBps: requireNonNegativeInt(row.dispatch_day_bps, "薪资方案日班提成待核对。"),
      dispatchNightBps: requireNonNegativeInt(row.dispatch_night_bps, "薪资方案夜班提成待核对。"),
      rechargeBps: requireNonNegativeInt(row.recharge_bps, "薪资方案充值提成待核对。"),
      aftersaleFeeFen: requireNonNegativeInt(row.aftersale_fee_fen, "薪资方案售后提成待核对。"),
      examFeeFen: requireNonNegativeInt(row.exam_fee_fen, "薪资方案考试金额待核对。"),
      examCommissionBps: requireNonNegativeInt(row.exam_commission_bps, "薪资方案考试扣率待核对。"),
    })
  }
  return plans
}

export function formatFenInput(fen: number): string {
  if (!Number.isSafeInteger(fen) || fen < 0) throw new Error("快照金额待核对。")
  const whole = Math.floor(fen / 100)
  const fraction = fen % 100
  return `${whole}.${String(fraction).padStart(2, "0")}`
}

export function parseSeparationAmountFen(text: string, expectedFen: number): number {
  const trimmed = text.trim()
  if (!/^(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(trimmed)) {
    throw new Error("结清金额请填写非负人民币金额，最多两位小数。")
  }
  if (!Number.isSafeInteger(expectedFen) || expectedFen < 0) {
    throw new Error("已确认快照金额待核对，不能办理结清。")
  }
  const parts = trimmed.split(".")
  const wholeText = parts[0] ?? ""
  const fractionText = parts[1] ?? ""
  const whole = Number(wholeText)
  if (!Number.isSafeInteger(whole) || whole > Math.floor(Number.MAX_SAFE_INTEGER / 100)) {
    throw new Error("结清金额超出可录入范围。")
  }
  const fen = whole * 100 + Number(fractionText.padEnd(2, "0"))
  if (!Number.isSafeInteger(fen)) throw new Error("结清金额超出可录入范围。")
  if (fen !== expectedFen) {
    throw new Error(`结清金额须与已确认快照合计一致（¥${formatFenInput(expectedFen)}）。`)
  }
  return fen
}

export function validateReference(value: string): string {
  const text = value.trim()
  if (!text) throw new Error("请填写线下结清凭证编号或说明。")
  if (Array.from(text).length > 200) throw new Error("线下结清凭证不能超过 200 字。")
  return text
}

export function validateNote(value: string): string {
  const text = value.trim()
  if (Array.from(text).length > 500) throw new Error("结清核对说明不能超过 500 字。")
  return text
}

export function validateReemploymentReason(value: string): string {
  const text = value.trim()
  const length = Array.from(text).length
  if (length < 2 || length > 500) throw new Error("请填写 2 至 500 字的复职原因。")
  return text
}

export function buildCloseoutPayload(input: {
  employee: ConfirmedSnapshotEmployee
  amountText: string
  reference: string
  note: string
  allWagesSettled: boolean
}): CloseoutPayload {
  if (input.allWagesSettled !== true) throw new Error("请先确认此前工资已全部在线下结清。")
  const settledFen = parseSeparationAmountFen(input.amountText, input.employee.totalFen)
  return {
    run_id: input.employee.runId,
    account_id: input.employee.accountId,
    settled_fen: settledFen,
    reference: validateReference(input.reference),
    note: validateNote(input.note),
    all_wages_settled: true,
  }
}

export function closeoutMatches(row: SeparationSettlement, payload: CloseoutPayload): boolean {
  return row.accountId === payload.account_id &&
    row.finalRunId === payload.run_id &&
    row.settledFen === payload.settled_fen &&
    row.reference === payload.reference &&
    row.note === payload.note
}

export function findCloseoutSettlement(
  rows: SeparationSettlement[],
  payload: CloseoutPayload,
): SeparationSettlement | null {
  return rows.find((row) => closeoutMatches(row, payload)) ?? null
}

export function parseCloseoutReceipt(value: unknown, payload: CloseoutPayload): CloseoutReceipt {
  const row = requireRecord(value, "结清回执数据不完整。")
  const accountId = requirePositiveInt(row.account_id, "结清回执员工不完整。")
  if (accountId !== payload.account_id) throw new Error("结清回执员工与所选快照不一致，请核对原记录。")
  const finalRunId = requirePositiveInt(row.final_run_id, "结清回执快照不完整。")
  if (finalRunId !== payload.run_id) throw new Error("结清回执快照与所选快照不一致，请核对原记录。")
  const settledFen = requireNonNegativeInt(row.settled_fen, "结清回执金额待核对。")
  if (settledFen !== payload.settled_fen) throw new Error("结清回执金额与提交金额不一致，请核对原记录。")
  return {
    id: requirePositiveInt(row.id, "结清回执编号不完整。"),
    accountId,
    finalRunId,
    settledFen,
    waivedFen: requireNonNegativeInt(row.waived_fen, "结清回执免追金额待核对。"),
    confirmedAt: requireString(row.confirmed_at, "结清回执确认时间待核对。"),
  }
}

export function buildReemploymentPayload(settlement: SeparationSettlement, reason: string): ReemploymentPayload {
  if (settlement.reemploymentId !== null) throw new Error("该结清已登记复职，无需重复登记。")
  return {
    action: "reemploy",
    account_id: settlement.accountId,
    settlement_id: settlement.id,
    reason: validateReemploymentReason(reason),
  }
}

export function parseReemploymentReceipt(
  value: unknown,
  settlement: SeparationSettlement,
  expectedReason: string,
): ReemploymentReceipt {
  const row = requireRecord(value, "复职回执数据不完整。")
  const accountId = requirePositiveInt(row.account_id, "复职回执员工不完整。")
  const settlementId = requirePositiveInt(row.settlement_id, "复职回执结清编号不完整。")
  if (accountId !== settlement.accountId || settlementId !== settlement.id) {
    throw new Error("复职回执与原结清记录不一致，请核对原记录。")
  }
  const reason = requireString(row.reason, "复职回执原因不完整。")
  if (reason !== expectedReason) throw new Error("复职回执原因与提交原因不一致，请核对原记录。")
  return {
    id: requirePositiveInt(row.id, "复职回执编号不完整。"),
    accountId,
    settlementId,
    reason,
    createdAt: requireString(row.created_at, "复职回执时间待核对。"),
  }
}

export function buildReemploymentPlanPayload(
  settlement: SeparationSettlement,
  plan: SeparationSalaryPlan,
): ReemploymentPlanPayload {
  if (settlement.reemploymentId === null) throw new Error("请先登记复职，再设置复职薪资方案。")
  if (!Number.isSafeInteger(plan.id) || plan.id <= 0 || !Number.isSafeInteger(plan.revision) || plan.revision <= 0) {
    throw new Error("请选择真实启用薪资方案后再保存。")
  }
  return {
    action: "set_reemployment_plan",
    reemployment_id: settlement.reemploymentId,
    plan_id: plan.id,
    revision: plan.revision,
  }
}

export function parseReemploymentPlanReceipt(
  value: unknown,
  payload: ReemploymentPlanPayload,
  plan: SeparationSalaryPlan,
): ReemploymentPlanReceipt {
  const row = requireRecord(value, "复职薪资方案回执数据不完整。")
  const reemploymentId = requirePositiveInt(row.reemployment_id, "复职方案回执复职编号不完整。")
  const planId = requirePositiveInt(row.plan_id, "复职方案回执方案编号不完整。")
  const planRevision = requirePositiveInt(row.plan_revision, "复职方案回执版本不完整。")
  if (reemploymentId !== payload.reemployment_id || planId !== plan.id || planRevision !== plan.revision) {
    throw new Error("复职薪资方案回执与所选方案版本不一致，请核对原记录。")
  }
  const snapshot = requireRecord(row.plan_snapshot, "复职薪资方案快照不完整。")
  return {
    id: requirePositiveInt(row.id, "复职薪资方案回执编号不完整。"),
    reemploymentId,
    planId,
    planRevision,
    planName: requireString(snapshot.name, "复职薪资方案名称不完整。"),
    effectiveAt: requireString(row.effective_at, "复职薪资方案生效时间待核对。"),
  }
}

export function separationFailureKind(error: unknown): SeparationFailureKind {
  if (typeof error === "object" && error !== null) {
    if ("code" in error && error.code === "SESSION_CHANGED") return "unknown"
    if ("status" in error && typeof error.status === "number") {
      if (error.status === 0 || error.status === 408 || error.status >= 500) return "unknown"
      if (error.status === 401 || error.status === 403) return "denied"
      if (error.status === 409) return "conflict"
      return "invalid"
    }
  }
  return "invalid"
}
