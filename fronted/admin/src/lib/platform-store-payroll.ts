import {
  PlatformRequestError,
  PlatformSessionError,
  platformMutationResultUnknown,
  type PlatformStorePayrollPath,
} from "./platform-session.ts"

export type PayrollGrant = { readonly role: string; readonly scope_slug: string }
export type PayrollProfile = { readonly grants: readonly PayrollGrant[] }

const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const MONTH = /^\d{4}-(?:0[1-9]|1[0-2])$/
const TIME = /^(?:[01]\d|2[0-3]):[0-5]\d$/
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const FINGERPRINT = /^[0-9a-f]{64}$/i
const PLAN_MONEY_MAX = 1_000_000_000_000

export type PayrollPlanMoneyField =
  | "base_fen"
  | "performance_fen"
  | "target_fen"
  | "aftersale_fee_fen"
  | "exam_fee_fen"
export type PayrollPlanRateField =
  | "dispatch_day_bps"
  | "dispatch_night_bps"
  | "recharge_bps"
  | "exam_commission_bps"

export const PAYROLL_PLAN_MONEY_FIELDS: readonly {
  readonly key: PayrollPlanMoneyField
  readonly label: string
}[] = [
  { key: "base_fen", label: "人均月度底薪（元）" },
  { key: "performance_fen", label: "人均月度绩效上限（元）" },
  { key: "target_fen", label: "月度绩效目标（元）" },
  { key: "aftersale_fee_fen", label: "完成售后单次提成（元）" },
  { key: "exam_fee_fen", label: "考试单次抽前金额（元）" },
]

export const PAYROLL_PLAN_RATE_FIELDS: readonly {
  readonly key: PayrollPlanRateField
  readonly label: string
}[] = [
  { key: "dispatch_day_bps", label: "日班派单提成（%）" },
  { key: "dispatch_night_bps", label: "夜班派单提成（%）" },
  { key: "recharge_bps", label: "预存充值提成（%）" },
  { key: "exam_commission_bps", label: "考试平台扣率（%）" },
]

export type PayrollPlanEditableFields = {
  name: string
  base_fen: number
  performance_fen: number
  target_fen: number
  target_scope: "PERSON" | "STORE"
  dispatch_day_bps: number
  dispatch_night_bps: number
  recharge_bps: number
  aftersale_fee_fen: number
  exam_fee_fen: number
  exam_commission_bps: number
  remark: string
  is_active: boolean
}

export type PayrollPlanForm = {
  position: string
  name: string
  target_scope: "PERSON" | "STORE"
  remark: string
  is_active: boolean
} & { [K in PayrollPlanMoneyField | PayrollPlanRateField]: string }

export type PayrollPlanCreatePayload = PayrollPlanEditableFields & { position: number }
export type PayrollPlanUpdatePayload = PayrollPlanEditableFields & { revision: number }
export type PayrollAssignmentPayload = {
  month: string
  account: number
  plan: number
  expected_plan_revision: number
}
export type PayrollConfirmPayload = { month: string; fingerprint: string }
export type PayrollConfigPayload = { night_start: string; night_end: string; revision: number }
export type PayrollConfigSnapshot = { night_start: string | null; night_end: string | null; revision: number }
export type PayrollPlanCurrent = PayrollPlanEditableFields & { position: number; revision: number }
export type PayrollPlanUpdateAttempt = {
  planId: number
  baseRevision: number
  previousPosition: number
  before: PayrollPlanEditableFields
  payload: PayrollPlanUpdatePayload
}
export type PayrollConfigUpdateAttempt = {
  baseRevision: number
  payload: PayrollConfigPayload
  before: PayrollConfigSnapshot
}
export type PayrollUpdateOutcome = "APPLIED" | "NOT_APPLIED" | "CHANGED"

export type PayrollIntent =
  | {
      version: 1
      kind: "plan-create"
      store: string
      requestId: string
      payload: PayrollPlanCreatePayload
    }
  | {
      version: 1
      kind: "assignment-create"
      store: string
      requestId: string
      payload: PayrollAssignmentPayload
    }
  | {
      version: 1
      kind: "confirm"
      store: string
      requestId: string
      payload: PayrollConfirmPayload
    }

const PLAN_CREATE_KEYS = [
  "base_fen",
  "dispatch_day_bps",
  "dispatch_night_bps",
  "exam_commission_bps",
  "exam_fee_fen",
  "is_active",
  "name",
  "performance_fen",
  "position",
  "recharge_bps",
  "remark",
  "target_fen",
  "target_scope",
  "aftersale_fee_fen",
] as const
const ASSIGNMENT_KEYS = ["account", "expected_plan_revision", "month", "plan"] as const
const CONFIRM_KEYS = ["fingerprint", "month"] as const
const INTENT_KEYS = ["kind", "payload", "requestId", "store", "version"] as const

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every((key) => Object.hasOwn(value, key))
}

function moneyLabel(key: PayrollPlanMoneyField): string {
  return PAYROLL_PLAN_MONEY_FIELDS.find((field) => field.key === key)?.label ?? key
}

function rateLabel(key: PayrollPlanRateField): string {
  return PAYROLL_PLAN_RATE_FIELDS.find((field) => field.key === key)?.label ?? key
}

function integerValue(value: unknown, label: string, minimum: number): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < minimum) {
    throw new Error(`${label}须为有效整数。`)
  }
  return value
}

function positiveIntegerValue(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

function nonnegativeMoney(value: unknown, label: string): number {
  const amount = integerValue(value, label, 0)
  if (amount > PLAN_MONEY_MAX) throw new Error(`${label}超出可录入范围。`)
  return amount
}

function rateValue(value: unknown, label: string): number {
  const rate = integerValue(value, label, 0)
  if (rate > 10000) throw new Error(`${label}须在 0% 至 100% 之间。`)
  return rate
}

export function platformStorePayrollScopes(profile: PayrollProfile | null | undefined): string[] | null {
  if (!profile || !Array.isArray(profile.grants)) return null
  if (profile.grants.some((grant) => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")) {
    return ["*"]
  }
  const scopes = Array.from(
    new Set(
      profile.grants
        .filter((grant) => grant.role === "FINANCE")
        .map((grant) => grant.scope_slug),
    ),
  )
  return scopes.length ? scopes : null
}

export function payrollScopeAllows(scopes: readonly string[] | null, storeSlug: string): boolean {
  return !!scopes && (scopes.includes("*") || scopes.includes(storeSlug))
}

export function filterPayrollStores<T extends { slug: string }>(
  profile: PayrollProfile | null | undefined,
  stores: readonly T[],
): T[] {
  const scopes = platformStorePayrollScopes(profile)
  if (!scopes) return []
  return stores.filter((store) => payrollScopeAllows(scopes, store.slug))
}

export function validatePlanEditableFields(
  input: PayrollPlanEditableFields,
): PayrollPlanEditableFields {
  const name = typeof input.name === "string" ? input.name.trim() : ""
  if (!name) throw new Error("请填写方案名称。")
  if (name.length > 100) throw new Error("方案名称不能超过 100 字。")
  if (input.target_scope !== "PERSON" && input.target_scope !== "STORE") {
    throw new Error("请选择绩效目标范围。")
  }
  if (typeof input.is_active !== "boolean") throw new Error("方案状态无效。")
  if (typeof input.remark !== "string") throw new Error("薪资说明格式无效。")
  if (input.remark.length > 1000) throw new Error("薪资说明不能超过 1000 字。")
  const base_fen = nonnegativeMoney(input.base_fen, moneyLabel("base_fen"))
  const performance_fen = nonnegativeMoney(input.performance_fen, moneyLabel("performance_fen"))
  const target_fen = nonnegativeMoney(input.target_fen, moneyLabel("target_fen"))
  const aftersale_fee_fen = nonnegativeMoney(input.aftersale_fee_fen, moneyLabel("aftersale_fee_fen"))
  const exam_fee_fen = nonnegativeMoney(input.exam_fee_fen, moneyLabel("exam_fee_fen"))
  const dispatch_day_bps = rateValue(input.dispatch_day_bps, rateLabel("dispatch_day_bps"))
  const dispatch_night_bps = rateValue(input.dispatch_night_bps, rateLabel("dispatch_night_bps"))
  const recharge_bps = rateValue(input.recharge_bps, rateLabel("recharge_bps"))
  const exam_commission_bps = rateValue(input.exam_commission_bps, rateLabel("exam_commission_bps"))
  if (performance_fen > 0 && target_fen === 0) {
    throw new Error("有绩效时，请填写大于零的月度绩效目标。")
  }
  return {
    name,
    base_fen,
    performance_fen,
    target_fen,
    target_scope: input.target_scope,
    dispatch_day_bps,
    dispatch_night_bps,
    recharge_bps,
    aftersale_fee_fen,
    exam_fee_fen,
    exam_commission_bps,
    remark: input.remark,
    is_active: input.is_active,
  }
}

export function createPlanPayload(
  position: number,
  fields: PayrollPlanEditableFields,
): PayrollPlanCreatePayload {
  if (!positiveIntegerValue(position)) throw new Error("请选择薪资岗位。")
  return { position, ...validatePlanEditableFields(fields) }
}

export function updatePlanPayload(
  revision: number,
  fields: PayrollPlanEditableFields,
): PayrollPlanUpdatePayload {
  if (!positiveIntegerValue(revision)) throw new Error("薪资方案版本无效，请刷新核对。")
  return { ...validatePlanEditableFields(fields), revision }
}

export function assignmentPayload(
  month: string,
  account: number,
  plan: number,
  expectedPlanRevision: number,
): PayrollAssignmentPayload {
  if (!isPayrollMonth(month)) throw new Error("核算月份须为 YYYY-MM。")
  if (!positiveIntegerValue(account)) throw new Error("请选择员工。")
  if (!positiveIntegerValue(plan)) throw new Error("请选择薪资方案。")
  if (!positiveIntegerValue(expectedPlanRevision)) throw new Error("薪资方案版本无效，请刷新核对。")
  return { month, account, plan, expected_plan_revision: expectedPlanRevision }
}

export function confirmPayload(month: string, fingerprint: string): PayrollConfirmPayload {
  if (!isPayrollMonth(month)) throw new Error("核算月份须为 YYYY-MM。")
  if (!FINGERPRINT.test(fingerprint) || fingerprint.length !== 64) {
    throw new Error("成本快照指纹无效，请重新预览核对。")
  }
  return { month, fingerprint }
}

export function configPayload(
  start: string,
  end: string,
  revision: number,
): PayrollConfigPayload {
  if (!TIME.test(start) || !TIME.test(end)) throw new Error("请填写有效的夜班开始和结束时间。")
  if (start === end) throw new Error("夜班开始与结束时间不能相同。")
  if (!positiveIntegerValue(revision) && revision !== 0) {
    throw new Error("夜班配置版本无效，请刷新核对。")
  }
  return { night_start: start, night_end: end, revision }
}

export function isPayrollMonth(value: string): boolean {
  return MONTH.test(value)
}

function planFieldsEqual(
  left: PayrollPlanEditableFields,
  right: PayrollPlanEditableFields,
): boolean {
  return left.name === right.name
    && left.base_fen === right.base_fen
    && left.performance_fen === right.performance_fen
    && left.target_fen === right.target_fen
    && left.target_scope === right.target_scope
    && left.dispatch_day_bps === right.dispatch_day_bps
    && left.dispatch_night_bps === right.dispatch_night_bps
    && left.recharge_bps === right.recharge_bps
    && left.aftersale_fee_fen === right.aftersale_fee_fen
    && left.exam_fee_fen === right.exam_fee_fen
    && left.exam_commission_bps === right.exam_commission_bps
    && left.remark === right.remark
    && left.is_active === right.is_active
}

export function planUpdateOutcome(
  attempt: PayrollPlanUpdateAttempt,
  current: PayrollPlanCurrent | null | undefined,
): PayrollUpdateOutcome {
  if (!current || current.position !== attempt.previousPosition) return "CHANGED"
  if (current.revision === attempt.baseRevision + 1 && planFieldsEqual(current, attempt.payload)) {
    return "APPLIED"
  }
  if (current.revision === attempt.baseRevision && planFieldsEqual(current, attempt.before)) {
    return "NOT_APPLIED"
  }
  return "CHANGED"
}

export function configUpdateOutcome(
  attempt: PayrollConfigUpdateAttempt,
  current: PayrollConfigSnapshot | null | undefined,
): PayrollUpdateOutcome {
  if (!current) return "CHANGED"
  if (
    current.revision === attempt.baseRevision + 1
    && current.night_start === attempt.payload.night_start
    && current.night_end === attempt.payload.night_end
  ) {
    return "APPLIED"
  }
  if (
    current.revision === attempt.baseRevision
    && current.night_start === attempt.before.night_start
    && current.night_end === attempt.before.night_end
  ) {
    return "NOT_APPLIED"
  }
  return "CHANGED"
}

function planFieldsMatchRecord(
  value: Record<string, unknown>,
  fields: PayrollPlanEditableFields,
): boolean {
  return value.name === fields.name
    && value.base_fen === fields.base_fen
    && value.performance_fen === fields.performance_fen
    && value.target_fen === fields.target_fen
    && value.target_scope === fields.target_scope
    && value.dispatch_day_bps === fields.dispatch_day_bps
    && value.dispatch_night_bps === fields.dispatch_night_bps
    && value.recharge_bps === fields.recharge_bps
    && value.aftersale_fee_fen === fields.aftersale_fee_fen
    && value.exam_fee_fen === fields.exam_fee_fen
    && value.exam_commission_bps === fields.exam_commission_bps
    && value.remark === fields.remark
    && value.is_active === fields.is_active
}

export function verifyPayrollIntentResult(intent: PayrollIntent, value: unknown): void {
  if (!record(value)) {
    throw new Error("工资操作回执格式异常，请保留原请求编号核对。")
  }
  if (intent.kind === "plan-create") {
    if (
      !positiveIntegerValue(value.id)
      || value.position !== intent.payload.position
      || value.revision !== 1
      || !planFieldsMatchRecord(value, intent.payload)
    ) {
      throw new Error("薪资方案回执与原请求不一致，请保留原请求编号核对。")
    }
    return
  }
  if (intent.kind === "assignment-create") {
    const snapshot = value.plan_snapshot
    if (
      !positiveIntegerValue(value.id)
      || value.month !== intent.payload.month
      || value.account !== intent.payload.account
      || value.plan !== intent.payload.plan
      || !record(snapshot)
      || snapshot.revision !== intent.payload.expected_plan_revision
    ) {
      throw new Error("人员安排回执与原请求不一致，请保留原请求编号核对。")
    }
    return
  }
  if (
    value.status !== "CONFIRMED"
    || value.month !== intent.payload.month
    || value.fingerprint !== intent.payload.fingerprint
    || value.can_confirm !== false
    || !positiveIntegerValue(value.run_id)
  ) {
    throw new Error("成本确认回执与原请求不一致，请保留原请求编号核对。")
  }
}

export function assertPlanUpdateResult(
  planId: number,
  previousPosition: number,
  payload: PayrollPlanUpdatePayload,
  value: unknown,
): void {
  if (
    !record(value)
    || value.id !== planId
    || value.position !== previousPosition
    || value.revision !== payload.revision + 1
    || !planFieldsMatchRecord(value, payload)
  ) {
    throw new Error("薪资方案回执与原请求不一致，请重新读取门店薪资方案核对。")
  }
}

export function assertConfigResult(payload: PayrollConfigPayload, value: unknown): void {
  if (
    !record(value)
    || value.night_start !== payload.night_start
    || value.night_end !== payload.night_end
    || value.revision !== payload.revision + 1
  ) {
    throw new Error("夜班配置回执与原请求不一致，请重新读取门店配置核对。")
  }
}

export function payrollIntentRequest(intent: PayrollIntent): {
  path: PlatformStorePayrollPath
  body: Record<string, unknown>
} {
  const slug = encodeURIComponent(intent.store)
  if (intent.kind === "plan-create") {
    return {
      path: `store-payroll/${slug}/plans`,
      body: { request_id: intent.requestId, ...intent.payload },
    }
  }
  if (intent.kind === "assignment-create") {
    return {
      path: `store-payroll/${slug}/assignments`,
      body: { request_id: intent.requestId, ...intent.payload },
    }
  }
  return {
    path: `store-payroll/${slug}/confirm`,
    body: { request_id: intent.requestId, ...intent.payload },
  }
}

export function payrollIntentTitle(intent: PayrollIntent): string {
  if (intent.kind === "plan-create") return `新增薪资方案「${intent.payload.name}」`
  if (intent.kind === "assignment-create") {
    return `${intent.payload.month} 人员薪资安排（员工 #${intent.payload.account}）`
  }
  return `${intent.payload.month} 月度薪资成本确认`
}

function payloadSignature(payload: object): string {
  return JSON.stringify(
    Object.entries(payload).sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0)),
  )
}

export function samePayrollIntent(left: PayrollIntent, right: PayrollIntent): boolean {
  return left.version === right.version
    && left.kind === right.kind
    && left.store === right.store
    && left.requestId === right.requestId
    && payloadSignature(left.payload) === payloadSignature(right.payload)
}

function parsePlanEditableFields(value: Record<string, unknown>): PayrollPlanEditableFields {
  const name = typeof value.name === "string" ? value.name : ""
  const remark = typeof value.remark === "string" ? value.remark : ""
  const targetScope = value.target_scope === "STORE"
    ? "STORE"
    : value.target_scope === "PERSON"
      ? "PERSON"
      : null
  if (typeof value.is_active !== "boolean") {
    throw new Error("浏览器中的原操作编号无法读取，请先核对已有工资操作结果。")
  }
  if (!targetScope) {
    throw new Error("浏览器中的原操作编号无法读取，请先核对已有工资操作结果。")
  }
  return validatePlanEditableFields({
    name,
    remark,
    is_active: value.is_active,
    target_scope: targetScope,
    base_fen: nonnegativeMoney(value.base_fen, moneyLabel("base_fen")),
    performance_fen: nonnegativeMoney(value.performance_fen, moneyLabel("performance_fen")),
    target_fen: nonnegativeMoney(value.target_fen, moneyLabel("target_fen")),
    aftersale_fee_fen: nonnegativeMoney(value.aftersale_fee_fen, moneyLabel("aftersale_fee_fen")),
    exam_fee_fen: nonnegativeMoney(value.exam_fee_fen, moneyLabel("exam_fee_fen")),
    dispatch_day_bps: rateValue(value.dispatch_day_bps, rateLabel("dispatch_day_bps")),
    dispatch_night_bps: rateValue(value.dispatch_night_bps, rateLabel("dispatch_night_bps")),
    recharge_bps: rateValue(value.recharge_bps, rateLabel("recharge_bps")),
    exam_commission_bps: rateValue(value.exam_commission_bps, rateLabel("exam_commission_bps")),
  })
}

function parsePayrollIntent(value: unknown): PayrollIntent {
  const invalid = () => new Error("浏览器中的原操作编号无法读取，请先核对已有工资操作结果。")
  if (!record(value) || !exactKeys(value, INTENT_KEYS)) throw invalid()
  const payload = value.payload
  const store = value.store
  const requestId = value.requestId
  const kind = value.kind
  if (
    value.version !== 1
    || typeof store !== "string"
    || !STORE_SLUG.test(store)
    || typeof requestId !== "string"
    || !UUID.test(requestId)
    || !record(payload)
  ) {
    throw invalid()
  }
  if (kind === "plan-create") {
    if (!exactKeys(payload, PLAN_CREATE_KEYS)) throw invalid()
    const position = payload.position
    if (!positiveIntegerValue(position)) throw invalid()
    return {
      version: 1,
      kind: "plan-create",
      store,
      requestId,
      payload: { position, ...parsePlanEditableFields(payload) },
    }
  }
  if (kind === "assignment-create") {
    if (!exactKeys(payload, ASSIGNMENT_KEYS)) throw invalid()
    const account = payload.account
    const plan = payload.plan
    const expected = payload.expected_plan_revision
    const month = payload.month
    if (
      !positiveIntegerValue(account)
      || !positiveIntegerValue(plan)
      || !positiveIntegerValue(expected)
      || typeof month !== "string"
      || !isPayrollMonth(month)
    ) {
      throw invalid()
    }
    return {
      version: 1,
      kind: "assignment-create",
      store,
      requestId,
      payload: { month, account, plan, expected_plan_revision: expected },
    }
  }
  if (kind === "confirm") {
    if (!exactKeys(payload, CONFIRM_KEYS)) throw invalid()
    const month = payload.month
    const fingerprint = payload.fingerprint
    if (
      typeof month !== "string"
      || !isPayrollMonth(month)
      || typeof fingerprint !== "string"
      || fingerprint.length !== 64
      || !FINGERPRINT.test(fingerprint)
    ) {
      throw invalid()
    }
    return {
      version: 1,
      kind: "confirm",
      store,
      requestId,
      payload: { month, fingerprint },
    }
  }
  throw invalid()
}

export type PayrollIntentStorage = {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

export function payrollIntentKey(actorId: string, sessionId: string): string {
  return `pilot:platform-store-payroll:pending:${actorId}:${sessionId}`
}

export function readPayrollIntents(
  storage: PayrollIntentStorage,
  key: string,
): PayrollIntent[] {
  let raw: string | null
  try {
    raw = storage.getItem(key)
  } catch (cause) {
    throw new Error("浏览器会话存储不可用，无法读取原操作编号。", { cause })
  }
  if (raw === null) return []
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch (cause) {
    throw new Error("浏览器中的原操作编号无法读取，请先核对已有工资操作结果。", { cause })
  }
  if (!Array.isArray(parsed) || parsed.length > 100) {
    throw new Error("浏览器中的原操作编号无法读取，请先核对已有工资操作结果。")
  }
  const items: unknown[] = parsed
  const intents: PayrollIntent[] = []
  const ids = new Set<string>()
  for (const item of items) {
    const intent = parsePayrollIntent(item)
    if (ids.has(intent.requestId)) {
      throw new Error("浏览器中的原操作记录重复，请先核对已有工资操作结果。")
    }
    ids.add(intent.requestId)
    intents.push(intent)
  }
  return intents
}

export function rememberPayrollIntent(
  storage: PayrollIntentStorage,
  key: string,
  intent: PayrollIntent,
): PayrollIntent[] {
  const normalized = parsePayrollIntent(intent)
  const existing = readPayrollIntents(storage, key)
  const previous = existing.find((item) => item.requestId === normalized.requestId)
  if (previous) {
    if (!samePayrollIntent(previous, normalized)) {
      throw new Error("原请求编号已用于其他工资操作。")
    }
    return existing
  }
  const next = [...existing, normalized]
  try {
    storage.setItem(key, JSON.stringify(next))
  } catch (cause) {
    throw new Error("浏览器无法保存原操作编号，本次未提交。", { cause })
  }
  return next
}

export function forgetPayrollIntent(
  storage: PayrollIntentStorage,
  key: string,
  intent: PayrollIntent,
): PayrollIntent[] {
  const next = readPayrollIntents(storage, key).filter((item) => !samePayrollIntent(item, intent))
  try {
    if (next.length) storage.setItem(key, JSON.stringify(next))
    else storage.removeItem(key)
  } catch (cause) {
    throw new Error("浏览器原请求记录未能清除，请保留原请求编号核对。", { cause })
  }
  return next
}

export function payrollWriteFailure(
  cause: unknown,
): "unknown" | "rejected" | "expired" {
  if (cause instanceof PlatformSessionError) return "expired"
  if (platformMutationResultUnknown(cause)) return "unknown"
  if (cause instanceof PlatformRequestError && cause.status === 429) return "unknown"
  return "rejected"
}
