import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react"
import { formatDateTime, randomUuid } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Textarea } from "@/components/ui/textarea"
import { Feedback, MutationDialog, Status } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import {
  PayrollInput,
  PayrollSelect,
  PayrollWarnings,
  PendingResult,
} from "@/components/PayrollFields"
import { currentMonth, percentInput, percentText, rmb, rmbInput, rmbText } from "@/lib/payroll"
import {
  platformRequest,
  platformSession,
  type PlatformProfile,
  type PlatformStore,
} from "@/lib/platform-session"
import {
  PAYROLL_PLAN_MONEY_FIELDS,
  PAYROLL_PLAN_RATE_FIELDS,
  assertConfigResult,
  assertPlanUpdateResult,
  assignmentPayload,
  configPayload,
  configUpdateOutcome,
  confirmPayload,
  createPlanPayload,
  filterPayrollStores,
  forgetPayrollIntent,
  isPayrollMonth,
  payrollIntentKey,
  payrollIntentRequest,
  payrollIntentTitle,
  payrollScopeAllows,
  payrollWriteFailure,
  planUpdateOutcome,
  platformStorePayrollScopes,
  readPayrollIntents,
  rememberPayrollIntent,
  samePayrollIntent,
  updatePlanPayload,
  validatePlanEditableFields,
  verifyPayrollIntentResult,
  type PayrollAssignmentPayload,
  type PayrollConfigPayload,
  type PayrollConfigSnapshot,
  type PayrollConfigUpdateAttempt,
  type PayrollIntent,
  type PayrollPlanCreatePayload,
  type PayrollPlanCurrent,
  type PayrollPlanEditableFields,
  type PayrollPlanForm,
  type PayrollPlanMoneyField,
  type PayrollPlanRateField,
  type PayrollPlanUpdateAttempt,
  type PayrollUpdateOutcome,
} from "@/lib/platform-store-payroll"

type PayrollPlan = PayrollPlanEditableFields & {
  id: number
  position: number
  position_name: string
  revision: number
  created_at?: string
  updated_at?: string
}

type PayrollPlanSnapshot = Partial<PayrollPlanEditableFields> & {
  id?: number
  position?: number
  position_code?: string
  position_name?: string
  revision?: number
}

type PayrollAssignment = {
  id: number
  month: string
  account: number
  account_name?: string
  plan: number
  plan_name?: string
  position_name?: string
  plan_snapshot?: PayrollPlanSnapshot | null
  revision?: number
}

type PayrollEmployee = {
  id: number
  name?: string
  username?: string | null
  account_no?: string | null
}

type PayrollConfigValues = PayrollConfigSnapshot

type PayrollTotals = {
  base_fen?: number | null
  performance_fen?: number | null
  dispatch_commission_fen?: number | null
  recharge_commission_fen?: number | null
  aftersale_commission_fen?: number | null
  exam_gross_fen?: number | null
  exam_deduction_fen?: number | null
  exam_commission_fen?: number | null
  late_adjustments_fen?: number | null
  total_fen?: number | null
  employee_count?: number | null
}

type PayrollLine = {
  account?: number
  account_name?: string
  assignment_id?: number
  plan_name?: string
  position_name?: string
  plan_snapshot?: PayrollPlanSnapshot | null
  base_fen?: number | null
  performance_fen?: number | null
  performance_basis_fen?: number | null
  dispatch_commission_fen?: number | null
  dispatch_day_amount_fen?: number | null
  dispatch_night_amount_fen?: number | null
  dispatch_unclassified_amount_fen?: number | null
  recharge_commission_fen?: number | null
  recharge_amount_fen?: number | null
  aftersale_commission_fen?: number | null
  aftersale_count?: number | null
  exam_commission_fen?: number | null
  exam_count?: number | null
  exam_gross_fen?: number | null
  exam_deduction_fen?: number | null
  late_adjustments_fen?: number | null
  total_fen?: number | null
  warnings?: string[] | null
}

type PayrollPreview = {
  month?: string
  status?: string
  can_confirm?: boolean
  warnings?: string[] | null
  totals?: PayrollTotals | null
  lines?: PayrollLine[] | null
  fingerprint?: string
  run_id?: number
  confirmed_at?: string
}

type PayrollRunRecord = {
  id?: number
  month?: string
  fingerprint?: string
  snapshot?: PayrollPreview | null
  confirmed_at?: string
  confirmed_by_name?: string
  status?: string
  warnings?: string[] | null
}

type PayrollRead<T> = {
  data: T | null
  loading: boolean
  error: string
  reload: () => Promise<T | null>
}

const TARGET_SCOPE_OPTIONS: Array<[string, string]> = [
  ["PERSON", "个人归属净消费"],
  ["STORE", "门店净消费"],
]

function usePayrollRead<T>(scopeKey: string, loader: () => Promise<T>): PayrollRead<T> {
  const sequence = useRef(0)
  const mounted = useRef(false)
  const [state, setState] = useState<{
    scope: string
    data: T | null
    loading: boolean
    error: string
  }>({ scope: "", data: null, loading: false, error: "" })
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      sequence.current += 1
    }
  }, [])
  const reload = useCallback(async (): Promise<T | null> => {
    if (!scopeKey) return null
    const current = ++sequence.current
    setState((old) => ({
      scope: scopeKey,
      data: old.scope === scopeKey ? old.data : null,
      loading: true,
      error: "",
    }))
    try {
      const result = await loader()
      if (mounted.current && current === sequence.current) {
        setState({ scope: scopeKey, data: result, loading: false, error: "" })
      }
      return result
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "读取失败，请重试。"
      if (mounted.current && current === sequence.current) {
        setState((old) => ({
          scope: scopeKey,
          data: old.scope === scopeKey ? old.data : null,
          loading: false,
          error: message,
        }))
      }
      return null
    }
  }, [loader, scopeKey])
  useEffect(() => {
    if (!scopeKey) {
      sequence.current += 1
      return
    }
    const current = ++sequence.current
    let active = true
    const run = async () => {
      try {
        const result = await loader()
        if (active && mounted.current && current === sequence.current) {
          setState({ scope: scopeKey, data: result, loading: false, error: "" })
        }
      } catch (cause) {
        const message = cause instanceof Error ? cause.message : "读取失败，请重试。"
        if (active && mounted.current && current === sequence.current) {
          setState((old) => ({
            scope: scopeKey,
            data: old.scope === scopeKey ? old.data : null,
            loading: false,
            error: message,
          }))
        }
      }
    }
    void run()
    return () => {
      active = false
    }
  }, [loader, scopeKey])
  const applied = state.scope === scopeKey
  return {
    data: applied ? state.data : null,
    loading: !!scopeKey && (!applied || state.loading),
    error: applied ? state.error : "",
    reload,
  }
}

async function loadPlans(slug: string): Promise<PayrollPlan[]> {
  const result = await platformRequest<{ list?: PayrollPlan[] }>(
    `store-payroll/${encodeURIComponent(slug)}/plans`,
  )
  const list = result?.list
  if (!Array.isArray(list)) throw new Error("薪资方案响应格式异常，请重试。")
  return list
}

async function loadConfig(slug: string): Promise<PayrollConfigValues> {
  const result = await platformRequest<PayrollConfigValues>(
    `store-payroll/${encodeURIComponent(slug)}/config`,
  )
  if (
    !result
    || (result.night_start !== null && typeof result.night_start !== "string")
    || (result.night_end !== null && typeof result.night_end !== "string")
    || typeof result.revision !== "number"
    || !Number.isSafeInteger(result.revision)
    || result.revision < 0
  ) {
    throw new Error("夜班配置响应格式异常，请重试。")
  }
  return {
    night_start: result.night_start,
    night_end: result.night_end,
    revision: result.revision,
  }
}

async function loadEmployees(slug: string): Promise<PayrollEmployee[]> {
  const result = await platformRequest<{ list?: PayrollEmployee[] }>(
    `store-payroll/${encodeURIComponent(slug)}/employees`,
  )
  const list = result?.list
  if (!Array.isArray(list)) throw new Error("员工列表响应格式异常，请重试。")
  return list
}

async function loadAssignments(slug: string, month: string): Promise<PayrollAssignment[]> {
  const result = await platformRequest<{ month?: string; list?: PayrollAssignment[] }>(
    `store-payroll/${encodeURIComponent(slug)}/assignments?month=${encodeURIComponent(month)}`,
  )
  const list = result?.list
  if (result?.month !== month || !Array.isArray(list)) {
    throw new Error("人员安排响应格式异常，请重试。")
  }
  return list
}

async function loadPreview(slug: string, month: string): Promise<PayrollPreview> {
  const result = await platformRequest<PayrollPreview>(
    `store-payroll/${encodeURIComponent(slug)}/preview?month=${encodeURIComponent(month)}`,
  )
  if (!result || typeof result !== "object" || typeof result.month !== "string") {
    throw new Error("月度薪资预览响应格式异常，请重试。")
  }
  return result
}

async function loadRun(slug: string, month: string): Promise<PayrollRunRecord | null> {
  const result = await platformRequest<PayrollRunRecord | null>(
    `store-payroll/${encodeURIComponent(slug)}/runs?month=${encodeURIComponent(month)}`,
  )
  if (result !== null && (typeof result !== "object" || Array.isArray(result))) {
    throw new Error("历史确认记录响应格式异常，请重试。")
  }
  return result
}

function payrollSessionStorage(): Storage | null {
  try {
    return globalThis.sessionStorage
  } catch {
    return null
  }
}

function rememberStoredIntent(intentKey: string, intent: PayrollIntent): void {
  if (!intentKey) throw new Error("平台登录已失效，请重新登录。")
  const storage = payrollSessionStorage()
  if (!storage) throw new Error("浏览器会话存储不可用，无法保存原操作编号，本次未提交。")
  rememberPayrollIntent(storage, intentKey, intent)
}

function clearStoredIntent(intentKey: string, intent: PayrollIntent): boolean {
  if (!intentKey) return false
  const storage = payrollSessionStorage()
  if (!storage) return false
  try {
    forgetPayrollIntent(storage, intentKey, intent)
    return true
  } catch {
    return false
  }
}

async function sendPayrollIntent(intent: PayrollIntent): Promise<void> {
  const { path, body } = payrollIntentRequest(intent)
  const result = await platformRequest<unknown>(path, { method: "POST", data: body })
  verifyPayrollIntentResult(intent, result)
}

function failureMessage(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message ? cause.message : fallback
}

function uncertainMessage(cause: unknown, fallback: string): string {
  const detail = cause instanceof Error && cause.message ? cause.message : ""
  return detail ? `${detail} ${fallback}` : fallback
}

function intentSuccessMessage(intent: PayrollIntent): string {
  if (intent.kind === "plan-create") return `薪资方案「${intent.payload.name}」已保存`
  if (intent.kind === "assignment-create") return `${intent.payload.month} 人员薪资安排已保存`
  return `${intent.payload.month} 薪资成本快照已确认，不执行转账`
}

function parsePositiveIdText(value: string, message: string): number {
  const text = value.trim()
  if (!/^[1-9]\d*$/.test(text)) throw new Error(message)
  const id = Number(text)
  if (!Number.isSafeInteger(id) || id <= 0) throw new Error(message)
  return id
}

function planMoneyLabel(key: PayrollPlanMoneyField): string {
  return PAYROLL_PLAN_MONEY_FIELDS.find((field) => field.key === key)?.label ?? key
}

function planRateLabel(key: PayrollPlanRateField): string {
  return PAYROLL_PLAN_RATE_FIELDS.find((field) => field.key === key)?.label ?? key
}

function parsePlanFields(form: PayrollPlanForm): PayrollPlanEditableFields {
  if (form.target_scope !== "PERSON" && form.target_scope !== "STORE") {
    throw new Error("请选择绩效目标范围。")
  }
  return validatePlanEditableFields({
    name: form.name,
    remark: form.remark,
    is_active: form.is_active,
    target_scope: form.target_scope,
    base_fen: rmbInput(form.base_fen, planMoneyLabel("base_fen")),
    performance_fen: rmbInput(form.performance_fen, planMoneyLabel("performance_fen")),
    target_fen: rmbInput(form.target_fen, planMoneyLabel("target_fen")),
    aftersale_fee_fen: rmbInput(form.aftersale_fee_fen, planMoneyLabel("aftersale_fee_fen")),
    exam_fee_fen: rmbInput(form.exam_fee_fen, planMoneyLabel("exam_fee_fen")),
    dispatch_day_bps: percentInput(form.dispatch_day_bps, planRateLabel("dispatch_day_bps")),
    dispatch_night_bps: percentInput(form.dispatch_night_bps, planRateLabel("dispatch_night_bps")),
    recharge_bps: percentInput(form.recharge_bps, planRateLabel("recharge_bps")),
    exam_commission_bps: percentInput(form.exam_commission_bps, planRateLabel("exam_commission_bps")),
  })
}

function planFormFromPlan(plan: PayrollPlan): PayrollPlanForm {
  return {
    position: String(plan.position),
    name: plan.name,
    target_scope: plan.target_scope === "STORE" ? "STORE" : "PERSON",
    remark: plan.remark,
    is_active: plan.is_active,
    base_fen: rmbText(plan.base_fen),
    performance_fen: rmbText(plan.performance_fen),
    target_fen: rmbText(plan.target_fen),
    dispatch_day_bps: rmbText(plan.dispatch_day_bps),
    dispatch_night_bps: rmbText(plan.dispatch_night_bps),
    recharge_bps: rmbText(plan.recharge_bps),
    aftersale_fee_fen: rmbText(plan.aftersale_fee_fen),
    exam_fee_fen: rmbText(plan.exam_fee_fen),
    exam_commission_bps: rmbText(plan.exam_commission_bps),
  }
}

function blankPlanForm(): PayrollPlanForm {
  return {
    position: "",
    name: "",
    target_scope: "PERSON",
    remark: "",
    is_active: true,
    base_fen: "0.00",
    performance_fen: "0.00",
    target_fen: "0.00",
    dispatch_day_bps: "0.00",
    dispatch_night_bps: "0.00",
    recharge_bps: "0.00",
    aftersale_fee_fen: "0.00",
    exam_fee_fen: "0.00",
    exam_commission_bps: "0.00",
  }
}

function planToEditableFields(plan: PayrollPlanEditableFields): PayrollPlanEditableFields {
  return {
    name: plan.name,
    base_fen: plan.base_fen,
    performance_fen: plan.performance_fen,
    target_fen: plan.target_fen,
    target_scope: plan.target_scope,
    dispatch_day_bps: plan.dispatch_day_bps,
    dispatch_night_bps: plan.dispatch_night_bps,
    recharge_bps: plan.recharge_bps,
    aftersale_fee_fen: plan.aftersale_fee_fen,
    exam_fee_fen: plan.exam_fee_fen,
    exam_commission_bps: plan.exam_commission_bps,
    remark: plan.remark,
    is_active: plan.is_active,
  }
}

function planCurrent(plan: PayrollPlan): PayrollPlanCurrent {
  return {
    ...planToEditableFields(plan),
    position: plan.position,
    revision: plan.revision,
  }
}

function employeeLabel(employee: PayrollEmployee): string {
  const name = employee.name || employee.username || `员工 #${employee.id}`
  const details = [employee.username, employee.account_no]
    .filter((value): value is string => typeof value === "string" && value.trim() !== "")
  return details.length ? `${name} · ${details.join(" · ")}` : `${name} · #${employee.id}`
}

function PayrollTotalsView({ totals }: { totals?: PayrollTotals | null }) {
  const entries: Array<{ label: string; value: string; strong?: boolean }> = [
    {
      label: "员工数",
      value: totals?.employee_count != null && Number.isSafeInteger(totals.employee_count)
        ? `${totals.employee_count} 人`
        : "—",
    },
    { label: "底薪", value: rmb(totals?.base_fen) },
    { label: "绩效", value: rmb(totals?.performance_fen) },
    { label: "派单提成", value: rmb(totals?.dispatch_commission_fen) },
    { label: "预存提成", value: rmb(totals?.recharge_commission_fen) },
    { label: "售后提成", value: rmb(totals?.aftersale_commission_fen) },
    { label: "考试实得", value: rmb(totals?.exam_commission_fen) },
    { label: "其他调整", value: rmb(totals?.late_adjustments_fen) },
    { label: "薪资总成本", value: rmb(totals?.total_fen), strong: true },
  ]
  return (
    <dl className="grid grid-cols-5 gap-x-6 gap-y-3 border-y py-3 text-sm">
      {entries.map((entry) => (
        <div key={entry.label} className="min-w-0">
          <dt className="text-xs text-muted-foreground">{entry.label}</dt>
          <dd className={`mt-0.5 whitespace-nowrap tabular-nums ${entry.strong ? "font-semibold" : "font-medium"}`}>
            {entry.value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

function PayrollLinesTable({
  lines,
  emptyText,
}: {
  lines: PayrollLine[]
  emptyText: string
}) {
  if (!lines.length) {
    return (
      <p className="rounded-lg border px-3 py-4 text-sm text-muted-foreground">
        {emptyText}
      </p>
    )
  }
  return (
    <div className="overflow-x-auto rounded-lg border">
      <table className="w-full min-w-[960px] text-left text-sm">
        <caption className="sr-only">员工核算明细</caption>
        <thead>
          <tr className="border-b">
            <th scope="col" className="px-3 py-2">员工 / 岗位方案</th>
            <th scope="col" className="px-3 py-2 text-right">底薪</th>
            <th scope="col" className="px-3 py-2 text-right">绩效</th>
            <th scope="col" className="px-3 py-2 text-right">派单提成</th>
            <th scope="col" className="px-3 py-2 text-right">预存提成</th>
            <th scope="col" className="px-3 py-2 text-right">售后提成</th>
            <th scope="col" className="px-3 py-2 text-right">考试实得</th>
            <th scope="col" className="px-3 py-2 text-right">其他调整</th>
            <th scope="col" className="px-3 py-2 text-right">薪资成本合计</th>
            <th scope="col" className="px-3 py-2">待核事项</th>
          </tr>
        </thead>
        <tbody>
          {lines.map((line, index) => {
            const warnings = line.warnings ?? []
            return (
              <tr key={line.account ?? index} className="border-b last:border-0 align-top">
                <td className="px-3 py-2">
                  <div className="max-w-48 break-words">
                    <p className="font-medium">
                      {line.account_name || (line.account != null ? `员工 #${line.account}` : "—")}
                    </p>
                    <p className="mt-0.5 text-xs text-muted-foreground">
                      {line.position_name || line.plan_snapshot?.position_name || "—"}
                      {" · "}
                      {line.plan_name || line.plan_snapshot?.name || "—"}
                    </p>
                  </div>
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">{rmb(line.base_fen)}</td>
                <td className="px-3 py-2 text-right tabular-nums">
                  <p className="whitespace-nowrap">{rmb(line.performance_fen)}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    业绩 <span className="whitespace-nowrap">{rmb(line.performance_basis_fen)}</span>
                    <br />
                    目标 <span className="whitespace-nowrap">{rmb(line.plan_snapshot?.target_fen)}</span>
                  </p>
                </td>
                <td className="px-3 py-2 text-right tabular-nums">
                  <p className="whitespace-nowrap">{rmb(line.dispatch_commission_fen)}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    日 <span className="whitespace-nowrap">{rmb(line.dispatch_day_amount_fen)}</span>
                    <br />
                    夜 <span className="whitespace-nowrap">{rmb(line.dispatch_night_amount_fen)}</span>
                    {(line.dispatch_unclassified_amount_fen ?? 0) !== 0 && (
                      <>
                        <br />
                        待分类 <span className="whitespace-nowrap">{rmb(line.dispatch_unclassified_amount_fen)}</span>
                      </>
                    )}
                  </p>
                </td>
                <td className="px-3 py-2 text-right tabular-nums">
                  <p className="whitespace-nowrap">{rmb(line.recharge_commission_fen)}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    实充 <span className="whitespace-nowrap">{rmb(line.recharge_amount_fen)}</span>
                  </p>
                </td>
                <td className="px-3 py-2 text-right tabular-nums">
                  <p className="whitespace-nowrap">{rmb(line.aftersale_commission_fen)}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    {line.aftersale_count != null ? `${line.aftersale_count} 次` : "—"}
                  </p>
                </td>
                <td className="px-3 py-2 text-right tabular-nums">
                  <p className="whitespace-nowrap">{rmb(line.exam_commission_fen)}</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    {line.exam_count != null ? `${line.exam_count} 次` : "—"} · 抽前 <span className="whitespace-nowrap">{rmb(line.exam_gross_fen)}</span>
                    <br />
                    平台扣除 <span className="whitespace-nowrap">{rmb(line.exam_deduction_fen)}</span>
                  </p>
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                  {rmb(line.late_adjustments_fen)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right font-semibold tabular-nums">
                  {rmb(line.total_fen)}
                </td>
                <td className="px-3 py-2 text-xs whitespace-normal">
                  <div className="max-w-56 break-words">
                    {warnings.length ? (
                      <ul className="list-disc space-y-1 pl-4">
                        {warnings.map((warning, warningIndex) => (
                          <li key={`${warningIndex}-${warning}`}>{warning}</li>
                        ))}
                      </ul>
                    ) : (
                      "—"
                    )}
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

function PlanTerms({
  title,
  plan,
}: {
  title: string
  plan: PayrollPlanSnapshot | PayrollPlan
}) {
  return (
    <section className="space-y-2 border-t pt-3">
      <h3 className="text-sm font-medium">
        {title} · 第 {plan.revision ?? "—"} 版
      </h3>
      <p className="text-sm">
        {plan.name || "—"} · {plan.position_name || "—"}
      </p>
      <dl className="grid grid-cols-2 gap-x-6 gap-y-2 text-sm">
        <div>
          <dt className="text-xs text-muted-foreground">人均月度底薪</dt>
          <dd className="mt-0.5 tabular-nums">{rmb(plan.base_fen)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">绩效上限 / 目标</dt>
          <dd className="mt-0.5 tabular-nums">
            {rmb(plan.performance_fen)} / {rmb(plan.target_fen)} ·{" "}
            {plan.target_scope === "STORE" ? "门店" : "个人"}
          </dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">派单日班 / 夜班提成</dt>
          <dd className="mt-0.5 tabular-nums">
            {percentText(plan.dispatch_day_bps)} / {percentText(plan.dispatch_night_bps)}
          </dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">预存充值提成</dt>
          <dd className="mt-0.5 tabular-nums">{percentText(plan.recharge_bps)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">售后单次提成</dt>
          <dd className="mt-0.5 tabular-nums">{rmb(plan.aftersale_fee_fen)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">考试单次抽前 / 平台扣率</dt>
          <dd className="mt-0.5 tabular-nums">
            {rmb(plan.exam_fee_fen)} / {percentText(plan.exam_commission_bps)}
          </dd>
        </div>
      </dl>
    </section>
  )
}

function PlanEditor({
  store,
  plan,
  positionOptions,
  intentKey,
  onIntentsChanged,
  onReloadPlans,
  onSaved,
  onNeedsCheck,
  onClose,
}: {
  store: PlatformStore
  plan: PayrollPlan | null
  positionOptions: Array<[number, string]>
  intentKey: string
  onIntentsChanged: () => void
  onReloadPlans: () => Promise<PayrollPlan[] | null>
  onSaved: (message: string) => void
  onNeedsCheck: () => void
  onClose: () => void
}) {
  const remarkId = useId()
  const [initialPlan] = useState(plan)
  const [form, setForm] = useState<PayrollPlanForm>(() =>
    initialPlan ? planFormFromPlan(initialPlan) : blankPlanForm(),
  )
  type PlanCreateIntent = Extract<PayrollIntent, { kind: "plan-create" }>
  const [createAttempt, setCreateAttemptState] = useState<PlanCreateIntent | null>(null)
  const createAttemptRef = useRef<PlanCreateIntent | null>(null)
  const [updateAttempt, setUpdateAttempt] = useState<PayrollPlanUpdateAttempt | null>(null)
  const [checkOutcome, setCheckOutcome] = useState<PayrollUpdateOutcome | null>(null)
  const [checking, setChecking] = useState(false)
  const [checkMessage, setCheckMessage] = useState("")
  const [checkError, setCheckError] = useState("")
  const busyRef = useRef(false)

  function setCreateAttempt(intent: PlanCreateIntent | null) {
    createAttemptRef.current = intent
    setCreateAttemptState(intent)
  }

  function setField<K extends keyof PayrollPlanForm>(key: K, value: PayrollPlanForm[K]) {
    setForm((old) => {
      const next = { ...old }
      next[key] = value
      return next
    })
  }

  const locked = !!createAttempt || !!updateAttempt

  async function checkUpdate() {
    if (!updateAttempt || checking) return
    setChecking(true)
    setCheckError("")
    try {
      const currentPlans = await onReloadPlans()
      if (!currentPlans) throw new Error("薪资方案读取失败，请重试核对。")
      const current = currentPlans.find((item) => item.id === updateAttempt.planId)
      const outcome = planUpdateOutcome(
        updateAttempt,
        current ? planCurrent(current) : null,
      )
      if (outcome === "NOT_APPLIED") {
        setUpdateAttempt(null)
        setCheckOutcome(null)
        setCheckMessage("重新读取后未发现本次保存生效，可重新保存。")
        return
      }
      setCheckOutcome(outcome)
      setCheckMessage(
        outcome === "APPLIED"
          ? "已重新读取核对，本次保存已生效，可确认关闭。"
          : "当前薪资方案已变化，无法确认本次保存结果，请关闭后重新核对最新方案。",
      )
    } catch (cause) {
      setCheckError(failureMessage(cause, "重新读取核对失败，请重试。"))
    } finally {
      setChecking(false)
    }
  }

  async function submit() {
    if (busyRef.current) return
    busyRef.current = true
    setCheckError("")
    try {
      if (initialPlan) {
        if (updateAttempt) {
          if (checkOutcome === "APPLIED") {
            onSaved("薪资方案已保存")
            return
          }
          return
        }
        const payload = updatePlanPayload(initialPlan.revision, parsePlanFields(form))
        setCheckMessage("")
        try {
          const result = await platformRequest<unknown>(
            `store-payroll/${encodeURIComponent(store.slug)}/plans/${initialPlan.id}`,
            { method: "PUT", data: payload },
          )
          assertPlanUpdateResult(initialPlan.id, initialPlan.position, payload, result)
          onSaved("薪资方案已更新")
        } catch (cause) {
          if (payrollWriteFailure(cause) === "unknown") {
            setUpdateAttempt({
              planId: initialPlan.id,
              baseRevision: initialPlan.revision,
              previousPosition: initialPlan.position,
              before: planToEditableFields(initialPlan),
              payload,
            })
            setCheckOutcome(null)
            setCheckMessage("")
            throw new Error(
              uncertainMessage(
                cause,
                "保存结果未确认，请点击“重新读取核对”，确认是否已生效后再继续。",
              ),
              { cause },
            )
          }
          throw cause
        }
        return
      }
      let intent = createAttemptRef.current
      if (!intent) {
        const position = parsePositiveIdText(form.position, "请选择薪资岗位。")
        const payload: PayrollPlanCreatePayload = createPlanPayload(
          position,
          parsePlanFields(form),
        )
        intent = {
          version: 1,
          kind: "plan-create",
          store: store.slug,
          requestId: randomUuid(),
          payload,
        }
        rememberStoredIntent(intentKey, intent)
        setCreateAttempt(intent)
        onIntentsChanged()
      }
      try {
        await sendPayrollIntent(intent)
      } catch (cause) {
        if (payrollWriteFailure(cause) === "unknown") {
          throw new Error(
            uncertainMessage(
              cause,
              "创建结果待核对，已保留原请求编号；请核对并按原请求重试，不要更换编号。",
            ),
            { cause },
          )
        }
        clearStoredIntent(intentKey, intent)
        onIntentsChanged()
        setCreateAttempt(null)
        throw cause
      }
      const cleared = clearStoredIntent(intentKey, intent)
      onIntentsChanged()
      setCreateAttempt(null)
      const warning = cleared ? "" : " 浏览器原请求记录未清除，请保留编号。"
      onSaved(`薪资方案「${intent.payload.name}」已创建${warning}`)
    } finally {
      busyRef.current = false
    }
  }

  const updateBlocked = !!updateAttempt && checkOutcome !== "APPLIED"
  const effectivePositionOptions: Array<[number, string]> = [...positionOptions]
  if (initialPlan && !positionOptions.some(([id]) => id === initialPlan.position)) {
    effectivePositionOptions.unshift([initialPlan.position, initialPlan.position_name])
  }
  const submitText = createAttempt
    ? "核对并重试原请求"
    : updateAttempt
      ? checkOutcome === "APPLIED"
        ? "确认完成"
        : "核对后保存"
      : initialPlan
        ? "保存方案"
        : "创建方案"

  function close() {
    if (updateAttempt && checkOutcome !== "APPLIED") onNeedsCheck()
    onClose()
  }

  return (
    <MutationDialog
      title={initialPlan ? "编辑岗位薪资方案" : "新增岗位薪资方案"}
      description={
        initialPlan
          ? `${store.name} · 按当前版本保存；已有人员安排保留原方案快照。`
          : `${store.name} · 新增方案沿用现有方案的薪资岗位。`
      }
      onClose={close}
      submitText={submitText}
      contentClassName="sm:max-w-4xl"
      confirmDiscard
      disabled={updateBlocked}
      onSubmit={submit}
    >
      {createAttempt && (
        <PendingResult>
          结果待核对，已保留原请求编号 {createAttempt.requestId}；重试只发送原请求与原内容。
        </PendingResult>
      )}
      {updateAttempt && (
        <div className="flex flex-wrap items-center gap-2">
          <PendingResult>保存结果待核对，原内容已保留；请先重新读取门店薪资方案核对。</PendingResult>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={checking}
            onClick={() => void checkUpdate()}
          >
            {checking ? "读取中…" : "重新读取核对"}
          </Button>
        </div>
      )}
      {checkMessage && (
        <p role="status" className="text-sm text-muted-foreground">{checkMessage}</p>
      )}
      {checkError && <Feedback message={checkError} />}
      <div className={locked ? "space-y-4 opacity-70" : "space-y-4"}>
        <div className="space-y-3">
          <h3 className="text-sm font-medium">方案与岗位</h3>
          <div className="grid grid-cols-2 gap-4">
            <PayrollInput
              label="方案名称"
              required
              value={form.name}
              disabled={locked}
              onChange={(value) => setField("name", value)}
            />
            <PayrollSelect
              label="薪资岗位"
              required
              value={form.position}
              disabled={locked || !!initialPlan}
              options={effectivePositionOptions}
              onChange={(value) => setField("position", value)}
            />
          </div>
        </div>
        <div className="space-y-3 border-t pt-4">
          <h3 className="text-sm font-medium">月度底薪与绩效</h3>
          <div className="grid grid-cols-2 gap-4">
            {PAYROLL_PLAN_MONEY_FIELDS.slice(0, 3).map(({ key, label }) => (
              <PayrollInput
                key={key}
                label={label}
                money
                required
                value={form[key]}
                disabled={locked}
                onChange={(value) => setField(key, value)}
              />
            ))}
            <PayrollSelect
              label="绩效目标范围"
              value={form.target_scope}
              disabled={locked}
              options={TARGET_SCOPE_OPTIONS}
              onChange={(value) =>
                setField("target_scope", value === "STORE" ? "STORE" : "PERSON")
              }
            />
          </div>
        </div>
        <div className="space-y-3 border-t pt-4">
          <h3 className="text-sm font-medium">提成与计次薪资</h3>
          <div className="grid grid-cols-2 gap-4">
            {PAYROLL_PLAN_RATE_FIELDS.slice(0, 3).map(({ key, label }) => (
              <PayrollInput
                key={key}
                label={label}
                money
                required
                value={form[key]}
                disabled={locked}
                onChange={(value) => setField(key, value)}
              />
            ))}
            {PAYROLL_PLAN_MONEY_FIELDS.slice(3).map(({ key, label }) => (
              <PayrollInput
                key={key}
                label={label}
                money
                required
                value={form[key]}
                disabled={locked}
                onChange={(value) => setField(key, value)}
              />
            ))}
            <PayrollInput
              label="考试平台扣率（%）"
              money
              required
              value={form.exam_commission_bps}
              disabled={locked}
              onChange={(value) => setField("exam_commission_bps", value)}
            />
          </div>
        </div>
        <div className="space-y-3 border-t pt-4">
          <h3 className="text-sm font-medium">启用与备注</h3>
          <label className="flex items-center gap-2 text-sm">
            <Checkbox
              checked={form.is_active}
              disabled={locked}
              onCheckedChange={(checked) => setField("is_active", checked === true)}
            />
            <span>启用方案</span>
          </label>
          <div className="space-y-2">
            <Label htmlFor={remarkId}>薪资说明</Label>
            <Textarea
              id={remarkId}
              rows={3}
              value={form.remark}
              disabled={locked}
              onChange={(event) => setField("remark", event.target.value)}
            />
          </div>
        </div>
        {!initialPlan && !positionOptions.length && (
          <p className="text-xs text-muted-foreground">
            当前门店暂无可沿用的薪资岗位，平台接口未提供独立岗位字典。
          </p>
        )}
      </div>
    </MutationDialog>
  )
}

function NightConfigEditor({
  store,
  initial,
  reloadConfig,
  onSaved,
  onNeedsCheck,
  onClose,
}: {
  store: PlatformStore
  initial: PayrollConfigValues
  reloadConfig: () => Promise<PayrollConfigValues | null>
  onSaved: (message: string) => void
  onNeedsCheck: () => void
  onClose: () => void
}) {
  const [initialConfig] = useState(initial)
  const [start, setStart] = useState(initialConfig.night_start ?? "")
  const [end, setEnd] = useState(initialConfig.night_end ?? "")
  const [attempt, setAttempt] = useState<PayrollConfigUpdateAttempt | null>(null)
  const [outcome, setOutcome] = useState<PayrollUpdateOutcome | null>(null)
  const [checking, setChecking] = useState(false)
  const [checkMessage, setCheckMessage] = useState("")
  const [checkError, setCheckError] = useState("")
  const busyRef = useRef(false)

  async function checkUpdate() {
    if (!attempt || checking) return
    setChecking(true)
    setCheckError("")
    try {
      const current = await reloadConfig()
      if (!current) throw new Error("夜班配置读取失败，请重试核对。")
      const result = configUpdateOutcome(attempt, current)
      if (result === "NOT_APPLIED") {
        setAttempt(null)
        setOutcome(null)
        setCheckMessage("重新读取后未发现本次保存生效，可重新保存。")
        return
      }
      setOutcome(result)
      setCheckMessage(
        result === "APPLIED"
          ? "已重新读取核对，本次夜班配置已生效，可确认关闭。"
          : "当前夜班配置已变化，无法确认本次保存结果，请关闭后重新核对。",
      )
    } catch (cause) {
      setCheckError(failureMessage(cause, "重新读取核对失败，请重试。"))
    } finally {
      setChecking(false)
    }
  }

  async function submit() {
    if (busyRef.current) return
    busyRef.current = true
    setCheckError("")
    try {
      if (attempt) {
        if (outcome === "APPLIED") {
          onSaved("夜班时段已保存")
          return
        }
        return
      }
      setCheckMessage("")
      const payload: PayrollConfigPayload = configPayload(
        start,
        end,
        initialConfig.revision,
      )
      try {
        const result = await platformRequest<unknown>(
          `store-payroll/${encodeURIComponent(store.slug)}/config`,
          { method: "PUT", data: payload },
        )
        assertConfigResult(payload, result)
        onSaved("夜班时段已保存")
      } catch (cause) {
        if (payrollWriteFailure(cause) === "unknown") {
          setAttempt({
            baseRevision: initialConfig.revision,
            payload,
            before: {
              night_start: initialConfig.night_start,
              night_end: initialConfig.night_end,
              revision: initialConfig.revision,
            },
          })
          setOutcome(null)
          setCheckMessage("")
          throw new Error(
            uncertainMessage(
              cause,
              "保存结果未确认，请点击“重新读取核对”，确认门店配置是否已生效。",
            ),
            { cause },
          )
        }
        throw cause
      }
    } finally {
      busyRef.current = false
    }
  }

  const locked = !!attempt
  const updateBlocked = locked && outcome !== "APPLIED"
  const submitText = attempt
    ? outcome === "APPLIED"
      ? "确认完成"
      : "核对后保存"
    : "保存夜班时段"

  return (
    <MutationDialog
      title="配置夜班自动判定"
      description={`${store.name} · 使用真实派单时间与北京时间判断日夜班；支持跨午夜，起始时刻包含、结束时刻不包含。`}
      onClose={() => {
        if (attempt && outcome !== "APPLIED") onNeedsCheck()
        onClose()
      }}
      submitText={submitText}
      contentClassName="sm:max-w-xl"
      confirmDiscard
      disabled={!start || !end || start === end || updateBlocked}
      onSubmit={submit}
    >
      {attempt && (
        <div className="flex flex-wrap items-center gap-2">
          <PendingResult>保存结果待核对，原内容已保留；请先重新读取门店配置核对。</PendingResult>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={checking}
            onClick={() => void checkUpdate()}
          >
            {checking ? "读取中…" : "重新读取核对"}
          </Button>
        </div>
      )}
      {checkMessage && (
        <p role="status" className="text-sm text-muted-foreground">{checkMessage}</p>
      )}
      {checkError && <Feedback message={checkError} />}
      <div className="grid grid-cols-2 gap-4">
        <PayrollInput
          label="夜班开始（北京时间）"
          type="time"
          required
          value={start}
          disabled={locked}
          onChange={setStart}
        />
        <PayrollInput
          label="夜班结束（北京时间）"
          type="time"
          required
          value={end}
          disabled={locked}
          onChange={setEnd}
        />
      </div>
    </MutationDialog>
  )
}

function AssignmentEditor({
  store,
  month,
  plans,
  employees,
  assignedAccounts,
  plansLoading,
  plansError,
  employeesLoading,
  employeesError,
  reloadPlans,
  reloadEmployees,
  intentKey,
  onIntentsChanged,
  onSaved,
  onClose,
}: {
  store: PlatformStore
  month: string
  plans: PayrollPlan[]
  employees: PayrollEmployee[]
  assignedAccounts: ReadonlySet<number>
  plansLoading: boolean
  plansError: string
  employeesLoading: boolean
  employeesError: string
  reloadPlans: () => Promise<PayrollPlan[] | null>
  reloadEmployees: () => Promise<PayrollEmployee[] | null>
  intentKey: string
  onIntentsChanged: () => void
  onSaved: (message: string) => void
  onClose: () => void
}) {
  type AssignmentIntent = Extract<PayrollIntent, { kind: "assignment-create" }>
  const [account, setAccount] = useState("")
  const [plan, setPlan] = useState("")
  const [attempt, setAttemptState] = useState<AssignmentIntent | null>(null)
  const attemptRef = useRef<AssignmentIntent | null>(null)
  const busyRef = useRef(false)

  function setAttempt(intent: AssignmentIntent | null) {
    attemptRef.current = intent
    setAttemptState(intent)
  }

  const activePlans = plans.filter((item) => item.is_active)
  const availableEmployees = employees.filter((item) => !assignedAccounts.has(item.id))
  const selectedPlan = activePlans.find((item) => String(item.id) === plan)
  const selectedEmployeeAvailable = availableEmployees.some((item) => String(item.id) === account)
  const locked = !!attempt

  async function submit() {
    if (busyRef.current) return
    busyRef.current = true
    try {
      let intent = attemptRef.current
      if (!intent) {
        if (plansLoading || plansError) throw new Error("薪资方案尚未读取，请先重试读取。")
        if (employeesLoading || employeesError) throw new Error("员工列表尚未读取，请先重试读取。")
        if (!selectedPlan) throw new Error("请选择启用的薪资方案。")
        const employeeId = parsePositiveIdText(account, "请选择员工。")
        if (assignedAccounts.has(employeeId)) throw new Error("该员工在该月已有薪资安排。")
        const payload: PayrollAssignmentPayload = assignmentPayload(
          month,
          employeeId,
          selectedPlan.id,
          selectedPlan.revision,
        )
        intent = {
          version: 1,
          kind: "assignment-create",
          store: store.slug,
          requestId: randomUuid(),
          payload,
        }
        rememberStoredIntent(intentKey, intent)
        setAttempt(intent)
        onIntentsChanged()
      }
      try {
        await sendPayrollIntent(intent)
      } catch (cause) {
        if (payrollWriteFailure(cause) === "unknown") {
          throw new Error(
            uncertainMessage(
              cause,
              "安排结果待核对，已保留原请求编号；请核对并按原请求重试，不要更换编号。",
            ),
            { cause },
          )
        }
        clearStoredIntent(intentKey, intent)
        onIntentsChanged()
        setAttempt(null)
        throw cause
      }
      const cleared = clearStoredIntent(intentKey, intent)
      onIntentsChanged()
      setAttempt(null)
      const warning = cleared ? "" : " 浏览器原请求记录未清除，请保留编号。"
      onSaved(`${month} 人员薪资安排已保存${warning}`)
    } finally {
      busyRef.current = false
    }
  }

  return (
    <MutationDialog
      title="新增人员月度薪资安排"
      description={`${store.name} · ${month} · 每位员工每月选择一份方案，保存后冻结所选方案版本。`}
      onClose={onClose}
      submitText={attempt ? "核对并重试原请求" : "保存人员安排"}
      contentClassName="sm:max-w-2xl"
      confirmDiscard
      disabled={
        !attempt
        && (
          !account
          || !selectedEmployeeAvailable
          || !selectedPlan
          || plansLoading
          || !!plansError
          || employeesLoading
          || !!employeesError
        )
      }
      onSubmit={submit}
    >
      {attempt && (
        <PendingResult>
          结果待核对，已保留原请求编号 {attempt.requestId}；重试只发送原请求与原内容。
        </PendingResult>
      )}
      <Feedback
        message={employeesError}
        retry={employeesError ? () => void reloadEmployees() : undefined}
      />
      <Feedback
        message={plansError}
        retry={plansError ? () => void reloadPlans() : undefined}
      />
      <div className={locked ? "space-y-4 opacity-70" : "space-y-4"}>
        <div className="grid grid-cols-2 gap-4">
          <PayrollSelect
            label="员工"
            required
            value={account}
            disabled={locked || employeesLoading || !!employeesError}
            options={availableEmployees.map((item): [number, string] => [item.id, employeeLabel(item)])}
            onChange={setAccount}
          />
          <PayrollSelect
            label="薪资方案"
            required
            value={plan}
            disabled={locked || plansLoading || !!plansError}
            options={activePlans.map((item): [number, string] => [
              item.id,
              `${item.name} · ${item.position_name} · 第 ${item.revision} 版`,
            ])}
            onChange={setPlan}
          />
        </div>
        {!employeesLoading && !employeesError && !availableEmployees.length && (
          <p className="text-xs text-muted-foreground">该月没有可安排的在职员工。</p>
        )}
        {!!account && !selectedEmployeeAvailable && !employeesLoading && !employeesError && (
          <p className="text-xs text-muted-foreground">所选员工在该月已有安排或已不在可选范围。</p>
        )}
        {!plansLoading && !plansError && !activePlans.length && (
          <p className="text-xs text-muted-foreground">当前门店暂无启用的薪资方案。</p>
        )}
        {selectedPlan && (
          <PlanTerms title="本次冻结的薪资条款" plan={selectedPlan} />
        )}
      </div>
    </MutationDialog>
  )
}

function ConfirmDialog({
  store,
  month,
  preview,
  intentKey,
  onIntentsChanged,
  onSaved,
  onClose,
}: {
  store: PlatformStore
  month: string
  preview: PayrollPreview
  intentKey: string
  onIntentsChanged: () => void
  onSaved: (message: string) => void
  onClose: () => void
}) {
  type ConfirmIntent = Extract<PayrollIntent, { kind: "confirm" }>
  const [attempt, setAttemptState] = useState<ConfirmIntent | null>(null)
  const attemptRef = useRef<ConfirmIntent | null>(null)
  const busyRef = useRef(false)

  function setAttempt(intent: ConfirmIntent | null) {
    attemptRef.current = intent
    setAttemptState(intent)
  }

  async function submit() {
    if (busyRef.current) return
    busyRef.current = true
    try {
      let intent = attemptRef.current
      if (!intent) {
        if (preview.status !== "PREVIEW" || preview.can_confirm !== true) {
          throw new Error("当前预览不可确认，请重新读取核对后再操作。")
        }
        if (typeof preview.fingerprint !== "string") {
          throw new Error("成本快照指纹缺失，请重新预览核对。")
        }
        const payload = confirmPayload(month, preview.fingerprint)
        intent = {
          version: 1,
          kind: "confirm",
          store: store.slug,
          requestId: randomUuid(),
          payload,
        }
        rememberStoredIntent(intentKey, intent)
        setAttempt(intent)
        onIntentsChanged()
      }
      try {
        await sendPayrollIntent(intent)
      } catch (cause) {
        if (payrollWriteFailure(cause) === "unknown") {
          throw new Error(
            uncertainMessage(
              cause,
              "确认结果待核对，已保留原请求编号；请核对并按原请求重试，不要更换编号。",
            ),
            { cause },
          )
        }
        clearStoredIntent(intentKey, intent)
        onIntentsChanged()
        setAttempt(null)
        throw cause
      }
      const cleared = clearStoredIntent(intentKey, intent)
      onIntentsChanged()
      setAttempt(null)
      const warning = cleared ? "" : " 浏览器原请求记录未清除，请保留编号。"
      onSaved(`${month} 薪资成本快照已确认，不执行转账${warning}`)
    } finally {
      busyRef.current = false
    }
  }

  const employeeCount = preview.totals?.employee_count
  const total = preview.totals?.total_fen
  return (
    <MutationDialog
      title="确认月度薪资成本"
      description={`${store.name} · ${month} · 共 ${employeeCount != null ? `${employeeCount} 人` : "—"}，薪资成本 ${rmb(total)}。确认后冻结本月核算记录，不执行转账。`}
      onClose={onClose}
      submitText={attempt ? "核对并重试原请求" : "确认成本快照"}
      onSubmit={submit}
    >
      {attempt && (
        <PendingResult>
          结果待核对，已保留原请求编号 {attempt.requestId}；重试只发送原请求与原内容。
        </PendingResult>
      )}
      <PayrollWarnings warnings={preview.warnings ?? []} />
    </MutationDialog>
  )
}

export function PlatformStorePayroll({
  profile,
  stores,
  revision,
}: {
  profile: PlatformProfile
  stores: PlatformStore[]
  revision: number
}) {
  if (!platformStorePayrollScopes(profile)) {
    return (
      <section className="saas-section">
        <p className="text-sm text-muted-foreground">当前平台身份未获得门店薪资授权。</p>
      </section>
    )
  }
  const session = platformSession()
  if (!session || session.profile.id !== profile.id) {
    return (
      <section className="saas-section">
        <p role="alert" className="text-sm text-destructive">平台登录已失效，请重新登录后核对。</p>
      </section>
    )
  }
  const grantsKey = profile.grants
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  return (
    <PayrollWorkspace
      key={`${profile.id}:${session.sessionId}:${grantsKey}`}
      profile={profile}
      stores={stores}
      revision={revision}
    />
  )
}

function PayrollWorkspace({
  profile,
  stores,
  revision,
}: {
  profile: PlatformProfile
  stores: PlatformStore[]
  revision: number
}) {
  const scopes = useMemo(() => platformStorePayrollScopes(profile), [profile])
  const allowedStores = useMemo(() => filterPayrollStores(profile, stores), [profile, stores])
  const [storeSlug, setStoreSlug] = useState("")
  const [month, setMonth] = useState(currentMonth)
  const activeStore = allowedStores.find((store) => store.slug === storeSlug)
  const activeSlug = activeStore?.slug ?? ""
  const monthValid = isPayrollMonth(month)
  const readMonth = monthValid ? month : ""
  const [notice, setNotice] = useState("")
  const [pendingError, setPendingError] = useState<{
    store: string
    requestId: string
    message: string
  } | null>(null)
  const [retrying, setRetrying] = useState<string | null>(null)
  const retryingRef = useRef(false)
  const [intentTick, setIntentTick] = useState(0)
  const refreshIntents = useCallback(() => setIntentTick((value) => value + 1), [])
  const session = platformSession()
  const intentKey = session ? payrollIntentKey(session.profile.id, session.sessionId) : ""
  const intentState = useMemo<{
    intents: PayrollIntent[]
    error: string
    revision: number
  }>(() => {
    if (!intentKey) {
      return { intents: [], error: "平台登录已失效，请重新登录。", revision: intentTick }
    }
    const storage = payrollSessionStorage()
    if (!storage) {
      return {
        intents: [],
        error: "浏览器会话存储不可用，无法读取原操作编号。",
        revision: intentTick,
      }
    }
    try {
      return {
        intents: readPayrollIntents(storage, intentKey),
        error: "",
        revision: intentTick,
      }
    } catch (cause) {
      return {
        intents: [],
        error: failureMessage(cause, "浏览器中的原操作编号无法读取，请先核对已有工资操作结果。"),
        revision: intentTick,
      }
    }
  }, [intentKey, intentTick])
  const storageError = intentState.error
  const storePending = activeStore && !storageError
    ? intentState.intents.filter((intent) => intent.store === activeStore.slug)
    : []
  const writesBlocked = !!storageError || storePending.length > 0 || retrying !== null

  const loadPlansForStore = useCallback(
    () => activeSlug ? loadPlans(activeSlug) : Promise.resolve<PayrollPlan[]>([]),
    [activeSlug],
  )
  const loadConfigForStore = useCallback(
    () => activeSlug
      ? loadConfig(activeSlug)
      : Promise.resolve<PayrollConfigValues>({ night_start: null, night_end: null, revision: 0 }),
    [activeSlug],
  )
  const loadEmployeesForStore = useCallback(
    () => activeSlug ? loadEmployees(activeSlug) : Promise.resolve<PayrollEmployee[]>([]),
    [activeSlug],
  )
  const loadAssignmentsForStore = useCallback(
    () => activeSlug && readMonth
      ? loadAssignments(activeSlug, readMonth)
      : Promise.resolve<PayrollAssignment[]>([]),
    [activeSlug, readMonth],
  )
  const loadPreviewForStore = useCallback(
    () => activeSlug && readMonth
      ? loadPreview(activeSlug, readMonth)
      : Promise.resolve<PayrollPreview>({}),
    [activeSlug, readMonth],
  )
  const loadRunForStore = useCallback(
    () => activeSlug && readMonth
      ? loadRun(activeSlug, readMonth)
      : Promise.resolve<PayrollRunRecord | null>(null),
    [activeSlug, readMonth],
  )
  const plansRead = usePayrollRead<PayrollPlan[]>(
    activeSlug ? `${revision}:${activeSlug}:plans` : "",
    loadPlansForStore,
  )
  const configRead = usePayrollRead<PayrollConfigValues>(
    activeSlug ? `${revision}:${activeSlug}:config` : "",
    loadConfigForStore,
  )
  const employeesRead = usePayrollRead<PayrollEmployee[]>(
    activeSlug ? `${revision}:${activeSlug}:employees` : "",
    loadEmployeesForStore,
  )
  const assignmentsRead = usePayrollRead<PayrollAssignment[]>(
    activeSlug && readMonth ? `${revision}:${activeSlug}:${readMonth}:assignments` : "",
    loadAssignmentsForStore,
  )
  const previewRead = usePayrollRead<PayrollPreview>(
    activeSlug && readMonth ? `${revision}:${activeSlug}:${readMonth}:preview` : "",
    loadPreviewForStore,
  )
  const runsRead = usePayrollRead<PayrollRunRecord | null>(
    activeSlug && readMonth ? `${revision}:${activeSlug}:${readMonth}:runs` : "",
    loadRunForStore,
  )

  const plans = plansRead.data
  const config = configRead.data
  const employees = employeesRead.data
  const assignments = assignmentsRead.data
  const preview = previewRead.data
  const run = runsRead.data
  const runSnapshot = run?.snapshot ?? null
  const planList = plans ?? []
  const activePlans = planList.filter((item) => item.is_active)
  const positionOptions = useMemo<Array<[number, string]>>(() => {
    const seen = new Set<number>()
    const options: Array<[number, string]> = []
    for (const item of plans ?? []) {
      if (!Number.isSafeInteger(item.position) || item.position <= 0 || seen.has(item.position)) continue
      seen.add(item.position)
      options.push([item.position, item.position_name || `岗位 #${item.position}`])
    }
    return options
  }, [plans])
  const assignedAccountIds = useMemo(
    () => new Set((assignments ?? []).map((item) => item.account)),
    [assignments],
  )

  const [planEditor, setPlanEditor] = useState<{ store: string; plan: PayrollPlan | null } | null>(null)
  const [configEditor, setConfigEditor] = useState<{ store: string } | null>(null)
  const [assignmentDraft, setAssignmentDraft] = useState<{ store: string; month: string } | null>(null)
  const [confirmDraft, setConfirmDraft] = useState<{
    store: string
    month: string
    fingerprint: string
  } | null>(null)
  const activePlanEditor = planEditor && activeStore && planEditor.store === activeStore.slug && !storageError
    ? planEditor
    : null
  const activeConfigEditor = configEditor && activeStore && configEditor.store === activeStore.slug
    && config && !storageError
    ? configEditor
    : null
  const activeAssignmentDraft = assignmentDraft && activeStore
    && assignmentDraft.store === activeStore.slug
    && assignmentDraft.month === readMonth
    && !storageError
    ? assignmentDraft
    : null
  const activeConfirmDraft = confirmDraft && activeStore
    && confirmDraft.store === activeStore.slug
    && confirmDraft.month === readMonth
    && preview && preview.status === "PREVIEW"
    && preview.can_confirm === true
    && preview.fingerprint === confirmDraft.fingerprint
    && !previewRead.loading
    && !previewRead.error
    ? confirmDraft
    : null
  const visiblePendingError = pendingError && activeStore && pendingError.store === activeStore.slug
    ? pendingError.message
    : ""

  async function reloadForIntent(intent: PayrollIntent) {
    if (intent.kind === "plan-create") {
      await plansRead.reload()
      return
    }
    if (intent.kind === "assignment-create") {
      await Promise.all([assignmentsRead.reload(), previewRead.reload()])
      return
    }
    await Promise.all([previewRead.reload(), runsRead.reload()])
  }

  async function retryPending(intent: PayrollIntent) {
    if (
      retryingRef.current
      || retrying !== null
      || !intentKey
      || !activeStore
      || !scopes
      || intent.store !== activeStore.slug
      || !payrollScopeAllows(scopes, intent.store)
      || storageError
      || !storePending.some((item) => samePayrollIntent(item, intent))
    ) return
    const storeName = activeStore.name
    const storageKey = intentKey
    retryingRef.current = true
    setRetrying(intent.requestId)
    setPendingError(null)
    try {
      await sendPayrollIntent(intent)
      const cleared = clearStoredIntent(storageKey, intent)
      refreshIntents()
      setPendingError(null)
      const warning = cleared ? "" : " 浏览器原请求记录未清除，请保留编号。"
      setNotice(`${storeName} · ${intentSuccessMessage(intent)}${warning}`)
      await reloadForIntent(intent)
    } catch (cause) {
      const message = failureMessage(cause, "原请求重试失败")
      if (payrollWriteFailure(cause) === "unknown") {
        setPendingError({
          store: activeStore.slug,
          requestId: intent.requestId,
          message: uncertainMessage(cause, "结果仍待核对，请保留原请求编号并核对后再重试。"),
        })
      } else {
        const cleared = clearStoredIntent(storageKey, intent)
        refreshIntents()
        setPendingError({
          store: activeStore.slug,
          requestId: intent.requestId,
          message: cleared ? message : `${message} 浏览器原请求记录未清除，请保留编号。`,
        })
        await reloadForIntent(intent)
      }
    } finally {
      retryingRef.current = false
      setRetrying(null)
    }
  }

  function selectStore(value: string) {
    setStoreSlug(value)
    setNotice("")
    setPendingError(null)
    setPlanEditor(null)
    setConfigEditor(null)
    setAssignmentDraft(null)
    setConfirmDraft(null)
  }

  function selectMonth(value: string) {
    setMonth(value)
    setNotice("")
    setPendingError(null)
    setAssignmentDraft(null)
    setConfirmDraft(null)
  }

  function openPlanEditor(plan: PayrollPlan | null) {
    if (!activeStore || writesBlocked) return
    setPendingError(null)
    setPlanEditor({ store: activeStore.slug, plan })
  }

  function openConfigEditor() {
    if (!activeStore || !config || writesBlocked) return
    setPendingError(null)
    setConfigEditor({ store: activeStore.slug })
  }

  function openAssignmentEditor() {
    if (
      !activeStore
      || !readMonth
      || !plans
      || !employees
      || !assignments
      || plansRead.loading
      || plansRead.error
      || employeesRead.loading
      || employeesRead.error
      || assignmentsRead.loading
      || assignmentsRead.error
      || !preview
      || previewRead.loading
      || previewRead.error
      || preview.status !== "PREVIEW"
      || writesBlocked
    ) return
    setPendingError(null)
    setAssignmentDraft({ store: activeStore.slug, month: readMonth })
  }

  function openConfirmDialog() {
    if (
      !activeStore
      || !readMonth
      || !preview
      || preview.status !== "PREVIEW"
      || preview.can_confirm !== true
      || typeof preview.fingerprint !== "string"
      || previewRead.loading
      || previewRead.error
      || writesBlocked
    ) return
    setPendingError(null)
    setConfirmDraft({
      store: activeStore.slug,
      month: readMonth,
      fingerprint: preview.fingerprint,
    })
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end gap-4">
        <div className="w-64">
          <PayrollSelect
            label="目标门店"
            required
            value={activeSlug}
            disabled={!allowedStores.length || retrying !== null}
            options={allowedStores.map((store): [string, string] => [store.slug, `${store.name} · ${store.slug}`])}
            placeholder="请选择授权门店"
            onChange={selectStore}
          />
        </div>
        <div className="w-44">
          <PayrollInput
            label="核算月份"
            type="month"
            value={month}
            disabled={retrying !== null}
            onChange={selectMonth}
          />
        </div>
      </div>
      {storageError && (
        <p role="alert" className="text-sm text-destructive">
          {storageError} 在恢复前不能发起新的薪资写入。
        </p>
      )}
      {notice && <p role="status" className="text-sm">{notice}</p>}
      {visiblePendingError && pendingError && (
        <p role="alert" className="text-sm text-destructive">
          {visiblePendingError}（原请求编号 {pendingError.requestId}）
        </p>
      )}
      {!allowedStores.length && (
        <p className="rounded-lg border bg-muted/20 px-4 py-6 text-center text-sm text-muted-foreground">
          当前授权范围内暂无可用门店。
        </p>
      )}
      {!!allowedStores.length && !activeStore && (
        <p className="rounded-lg border bg-muted/20 px-4 py-6 text-center text-sm text-muted-foreground">
          请选择目标门店，再核对门店薪资。
        </p>
      )}
      {activeStore && (
        <div className="space-y-8">
          {!!storePending.length && (
            <section
              aria-labelledby="payroll-pending-title"
              className="space-y-3 rounded-lg border border-warning/40 bg-warning/5 p-3"
            >
              <div className="flex flex-wrap items-center gap-2">
                <Status label="结果待核对" tone="warning" />
                <h2 id="payroll-pending-title" className="text-sm font-medium">
                  原薪资操作待核对
                </h2>
              </div>
              <p className="text-xs leading-5 text-muted-foreground">
                结果未确认时保留原请求编号，重试沿用原内容与编号。
              </p>
              <ul className="space-y-2">
                {storePending.map((intent) => (
                  <li
                    key={intent.requestId}
                    className="flex flex-wrap items-center justify-between gap-2 text-sm"
                  >
                    <div className="min-w-0">
                      <p className="font-medium">{payrollIntentTitle(intent)}</p>
                      <p className="break-all text-xs text-muted-foreground">
                        原请求编号 {intent.requestId}
                      </p>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={retrying !== null}
                        onClick={() => void reloadForIntent(intent)}
                      >
                        重新读取
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={retrying !== null || !!storageError}
                        onClick={() => void retryPending(intent)}
                      >
                        {retrying === intent.requestId ? "核对中…" : "核对并重试原请求"}
                      </Button>
                    </div>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <section aria-labelledby="payroll-plans-title" className="space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 id="payroll-plans-title" className="text-base font-semibold">薪资方案</h2>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                  按方案版本保存，已有安排保留原方案快照。
                </p>
              </div>
              <div className="flex items-center gap-2">
                {plansRead.loading && plans && (
                  <span role="status" className="text-xs text-muted-foreground">刷新中…</span>
                )}
                <Button
                  type="button"
                  size="sm"
                  disabled={
                    writesBlocked
                    || !plans
                    || plansRead.loading
                    || !!plansRead.error
                    || !positionOptions.length
                  }
                  onClick={() => openPlanEditor(null)}
                >
                  新增薪资方案
                </Button>
              </div>
            </div>
            {plans && !plansRead.loading && !plansRead.error && !positionOptions.length && (
              <p className="text-xs text-muted-foreground">
                当前门店暂无既有方案岗位，无法通过平台接口新建方案。
              </p>
            )}
            <ReadErrorNotice
              error={plansRead.error}
              retry={() => void plansRead.reload()}
              hasSnapshot={plans !== null}
            />
            <div className="overflow-x-auto rounded-lg border">
              <table className="w-full min-w-[960px] text-left text-sm">
                <caption className="sr-only">门店薪资方案</caption>
                <thead>
                  <tr className="border-b">
                    <th scope="col" className="px-3 py-2">方案</th>
                    <th scope="col" className="px-3 py-2">岗位</th>
                    <th scope="col" className="px-3 py-2 text-right">人均底薪</th>
                    <th scope="col" className="px-3 py-2 text-right">绩效</th>
                    <th scope="col" className="px-3 py-2 text-right">派单提成</th>
                    <th scope="col" className="px-3 py-2 text-right">预存提成</th>
                    <th scope="col" className="px-3 py-2 text-right">售后 / 次</th>
                    <th scope="col" className="px-3 py-2 text-right">考试 / 次</th>
                    <th scope="col" className="px-3 py-2">版本与状态</th>
                    <th scope="col" data-table-action className="px-3 py-2 text-center">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {planList.map((plan) => (
                    <tr key={plan.id} className="border-b align-top last:border-0">
                      <td className="px-3 py-2 whitespace-normal">
                        <div className="max-w-56 break-words">
                          <p className="font-medium">{plan.name}</p>
                          {plan.remark && (
                            <p className="mt-0.5 text-xs text-muted-foreground">{plan.remark}</p>
                          )}
                        </div>
                      </td>
                      <td className="px-3 py-2 whitespace-normal">
                        <div className="max-w-32 break-words">{plan.position_name}</div>
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">{rmb(plan.base_fen)}</td>
                      <td className="px-3 py-2 text-right tabular-nums">
                        <p className="whitespace-nowrap">{rmb(plan.performance_fen)}</p>
                        <p className="mt-0.5 text-xs text-muted-foreground">
                          目标 <span className="whitespace-nowrap">{rmb(plan.target_fen)}</span> · {plan.target_scope === "STORE" ? "门店" : "个人"}
                        </p>
                      </td>
                      <td className="px-3 py-2 text-right tabular-nums">
                        <p className="whitespace-nowrap">日班 {percentText(plan.dispatch_day_bps)}</p>
                        <p className="mt-0.5 whitespace-nowrap text-xs text-muted-foreground">
                          夜班 {percentText(plan.dispatch_night_bps)}
                        </p>
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                        {percentText(plan.recharge_bps)}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                        {rmb(plan.aftersale_fee_fen)}
                      </td>
                      <td className="px-3 py-2 text-right tabular-nums">
                        <p className="whitespace-nowrap">{rmb(plan.exam_fee_fen)}</p>
                        <p className="mt-0.5 text-xs text-muted-foreground">
                          平台扣率 <span className="whitespace-nowrap">{percentText(plan.exam_commission_bps)}</span>
                        </p>
                      </td>
                      <td className="px-3 py-2 whitespace-nowrap">
                        <p className="tabular-nums">第 {plan.revision} 版</p>
                        <div className="mt-1">
                          <Status
                            value={plan.is_active}
                            label={plan.is_active ? "启用" : "停用"}
                          />
                        </div>
                      </td>
                      <td data-table-action className="whitespace-nowrap px-3 py-2">
                        <div className="admin-table-actions ml-auto flex items-center justify-end">
                          <Button
                            type="button"
                            actionTone="edit"
                            size="sm"
                            variant="outline"
                            disabled={writesBlocked || plansRead.loading || !!plansRead.error}
                            onClick={() => openPlanEditor(plan)}
                          >
                            编辑方案
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {!planList.length && (
                    <tr>
                      <td colSpan={10} className="px-3 py-4 text-sm text-muted-foreground">
                        {plansRead.loading
                          ? "正在读取薪资方案…"
                          : plansRead.error
                            ? "薪资方案未读取，请重试。"
                            : "暂无薪资方案"}
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <section aria-labelledby="payroll-config-title" className="space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 id="payroll-config-title" className="text-base font-semibold">夜班时段</h2>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                  按北京时间判定日夜班；未配置时不假定夜班。
                </p>
              </div>
              <div className="flex items-center gap-2">
                {configRead.loading && config && (
                  <span role="status" className="text-xs text-muted-foreground">刷新中…</span>
                )}
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={writesBlocked || !config || configRead.loading || !!configRead.error}
                  onClick={openConfigEditor}
                >
                  配置夜班时段
                </Button>
              </div>
            </div>
            <ReadErrorNotice
              error={configRead.error}
              retry={() => void configRead.reload()}
              hasSnapshot={config !== null}
            />
            {config && (
              <dl className="flex flex-wrap gap-x-10 gap-y-2 text-sm">
                <div>
                  <dt className="text-xs text-muted-foreground">当前夜班</dt>
                  <dd className="mt-0.5">
                    {config.night_start && config.night_end
                      ? `${config.night_start}–${config.night_end}（北京时间）`
                      : <Status label="未配置" tone="muted" />}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">配置版本</dt>
                  <dd className="mt-0.5 tabular-nums">{config.revision}</dd>
                </div>
              </dl>
            )}
            {!config && configRead.loading && (
              <p role="status" className="text-sm text-muted-foreground">正在读取夜班配置…</p>
            )}
          </section>

          <section aria-labelledby="payroll-assignments-title" className="space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 id="payroll-assignments-title" className="text-base font-semibold">人员月度安排</h2>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                  每人每月一份方案，保存后冻结条款；已确认月份不可调整。
                </p>
              </div>
              <div className="flex items-center gap-2">
                {assignmentsRead.loading && assignments && (
                  <span role="status" className="text-xs text-muted-foreground">刷新中…</span>
                )}
                <Button
                  type="button"
                  size="sm"
                  disabled={
                    writesBlocked
                    || !readMonth
                    || !plans
                    || !employees
                    || !assignments
                    || plansRead.loading
                    || !!plansRead.error
                    || employeesRead.loading
                    || !!employeesRead.error
                    || assignmentsRead.loading
                    || !!assignmentsRead.error
                    || !preview
                    || previewRead.loading
                    || !!previewRead.error
                    || preview.status !== "PREVIEW"
                  }
                  onClick={openAssignmentEditor}
                >
                  新增人员安排
                </Button>
              </div>
            </div>
            {!monthValid && (
              <p className="text-sm text-muted-foreground">请先选择有效的核算月份。</p>
            )}
            {monthValid && preview?.status === "CONFIRMED" && (
              <p className="text-xs text-muted-foreground">该月已确认成本快照，人员安排已冻结。</p>
            )}
            {employeesRead.loading && !employees && (
              <p role="status" className="text-xs text-muted-foreground">正在读取员工列表…</p>
            )}
            <ReadErrorNotice
              error={employeesRead.error}
              retry={() => void employeesRead.reload()}
              hasSnapshot={employees !== null}
            />
            {monthValid && (
              <>
                <ReadErrorNotice
                  error={assignmentsRead.error}
                  retry={() => void assignmentsRead.reload()}
                  hasSnapshot={assignments !== null}
                />
                <div className="overflow-x-auto rounded-lg border">
                  <table className="w-full min-w-[760px] text-left text-sm">
                    <caption className="sr-only">员工月度薪资安排</caption>
                    <thead>
                      <tr className="border-b">
                        <th scope="col" className="px-3 py-2">员工</th>
                        <th scope="col" className="px-3 py-2">薪资岗位</th>
                        <th scope="col" className="px-3 py-2">方案快照</th>
                        <th scope="col" className="px-3 py-2 text-right">人均底薪</th>
                        <th scope="col" className="px-3 py-2 text-right">绩效上限</th>
                        <th scope="col" className="px-3 py-2">方案版本</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(assignments ?? []).map((assignment) => {
                        const snapshot = assignment.plan_snapshot
                        return (
                          <tr key={assignment.id} className="border-b align-top last:border-0">
                            <td className="px-3 py-2 font-medium">
                              <div className="max-w-48 break-words">
                                {assignment.account_name || `员工 #${assignment.account}`}
                              </div>
                            </td>
                            <td className="px-3 py-2">
                              <div className="max-w-32 break-words">
                                {snapshot?.position_name || assignment.position_name || "—"}
                              </div>
                            </td>
                            <td className="px-3 py-2">
                              <div className="max-w-48 break-words">
                                {snapshot?.name || assignment.plan_name || "—"}
                              </div>
                            </td>
                            <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                              {rmb(snapshot?.base_fen)}
                            </td>
                            <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                              {rmb(snapshot?.performance_fen)}
                            </td>
                            <td className="whitespace-nowrap px-3 py-2 tabular-nums">
                              {snapshot && snapshot.revision != null
                                ? `第 ${snapshot.revision} 版`
                                : "—"}
                            </td>
                          </tr>
                        )
                      })}
                      {!(assignments ?? []).length && (
                        <tr>
                          <td colSpan={6} className="px-3 py-4 text-sm text-muted-foreground">
                            {assignmentsRead.loading
                              ? "正在读取人员安排…"
                              : assignmentsRead.error
                                ? "人员安排未读取，请重试。"
                                : "该月尚未安排人员薪资"}
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </section>

          <section aria-labelledby="payroll-preview-title" className="space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 id="payroll-preview-title" className="text-base font-semibold">月度成本预览</h2>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                  确认只冻结成本快照，不执行转账。
                </p>
              </div>
              <div className="flex items-center gap-2">
                <Status
                  value={preview?.status}
                  label={
                    preview
                      ? preview.status === "CONFIRMED"
                        ? "已确认快照"
                        : preview.status === "PREVIEW"
                          ? "待核对预览"
                          : "状态待核对"
                      : "未读取"
                  }
                  tone={preview?.status === "CONFIRMED" ? "success" : "warning"}
                  readState={
                    !preview
                      ? previewRead.loading
                        ? "loading"
                        : previewRead.error
                          ? "error"
                          : "unread"
                      : undefined
                  }
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={
                    writesBlocked
                    || !readMonth
                    || !preview
                    || preview.status !== "PREVIEW"
                    || preview.can_confirm !== true
                    || previewRead.loading
                    || !!previewRead.error
                  }
                  onClick={openConfirmDialog}
                >
                  确认本月核算
                </Button>
              </div>
            </div>
            {!monthValid && (
              <p className="text-sm text-muted-foreground">请先选择有效的核算月份。</p>
            )}
            {monthValid && (
              <>
                <ReadErrorNotice
                  error={previewRead.error}
                  retry={() => void previewRead.reload()}
                  hasSnapshot={preview !== null}
                />
                {previewRead.loading && preview && (
                  <p role="status" className="text-xs text-muted-foreground">
                    正在重新核算，以下为上次读取结果，暂不能确认。
                  </p>
                )}
                {!preview && previewRead.loading && (
                  <p role="status" className="text-sm text-muted-foreground">正在读取月度薪资预览…</p>
                )}
                {preview && (
                  <>
                    {!!preview.warnings?.length && (
                      <PayrollWarnings warnings={preview.warnings ?? []} />
                    )}
                    <PayrollTotalsView totals={preview.totals} />
                    <PayrollLinesTable
                      lines={preview.lines ?? []}
                      emptyText={
                        previewRead.loading
                          ? "正在读取员工核算明细…"
                          : "该月尚未安排人员薪资"
                      }
                    />
                  </>
                )}
              </>
            )}
          </section>

          <section aria-labelledby="payroll-runs-title" className="space-y-3">
            <div>
              <h2 id="payroll-runs-title" className="text-base font-semibold">历史确认核对</h2>
              <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                核对确认快照与确认人；快照待核时不推算金额。
              </p>
            </div>
            {!monthValid && (
              <p className="text-sm text-muted-foreground">请先选择有效的核算月份。</p>
            )}
            {monthValid && (
              <>
                <ReadErrorNotice
                  error={runsRead.error}
                  retry={() => void runsRead.reload()}
                  hasSnapshot={run !== null || (!runsRead.loading && !runsRead.error)}
                />
                {runsRead.loading && !run && (
                  <p role="status" className="text-sm text-muted-foreground">正在读取确认记录…</p>
                )}
                {!runsRead.loading && !runsRead.error && run === null && (
                  <p className="rounded-lg border px-3 py-4 text-sm text-muted-foreground">
                    该月暂无确认记录
                  </p>
                )}
                {run && (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center gap-2 text-sm">
                      {run.status === "REVIEW" || !runSnapshot ? (
                        <Status
                          value="REVIEW"
                          label="快照待核对"
                          tone="warning"
                        />
                      ) : (
                        <Status value="CONFIRMED" label="已确认快照" tone="success" />
                      )}
                      <span className="text-muted-foreground">
                        确认时间 {formatDateTime(run.confirmed_at)}
                      </span>
                      <span className="text-muted-foreground">
                        确认人 {run.confirmed_by_name || "—"}
                      </span>
                      {run.id != null && (
                        <span className="text-muted-foreground">记录 #{run.id}</span>
                      )}
                    </div>
                    {run.status === "REVIEW" || !runSnapshot ? (
                      <>
                        <PayrollWarnings
                          warnings={run.warnings?.length ? (run.warnings ?? []) : ["已确认工资快照待核对"]}
                        />
                        <p className="text-sm text-muted-foreground">
                          该月已有确认记录，但快照内容待核对，暂不展示金额与明细。
                        </p>
                      </>
                    ) : (
                      <>
                        <PayrollTotalsView totals={runSnapshot.totals} />
                        <details className="rounded-lg border">
                          <summary className="cursor-pointer px-3 py-2 text-sm font-medium">
                            查看已确认员工明细（{(runSnapshot.lines ?? []).length} 人）
                          </summary>
                          <div className="border-t pt-3">
                            <PayrollLinesTable
                              lines={runSnapshot.lines ?? []}
                              emptyText="该快照未包含员工核算明细"
                            />
                          </div>
                        </details>
                        {run.fingerprint && (
                          <p className="break-all text-xs text-muted-foreground">
                            快照指纹 {run.fingerprint}
                          </p>
                        )}
                      </>
                    )}
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      )}

      {activePlanEditor && activeStore && (
        <PlanEditor
          key={`${activePlanEditor.store}:${activePlanEditor.plan?.id ?? "new"}`}
          store={activeStore}
          plan={activePlanEditor.plan}
          positionOptions={positionOptions}
          intentKey={intentKey}
          onIntentsChanged={refreshIntents}
          onReloadPlans={plansRead.reload}
          onSaved={(message) => {
            setNotice(`${activeStore.name} · ${message}`)
            void plansRead.reload()
          }}
          onNeedsCheck={() => {
            void plansRead.reload().then((current) => {
              setNotice(
                current
                  ? `${activeStore.name} · 已重新读取当前门店薪资方案，请核对上次保存结果。`
                  : `${activeStore.name} · 薪资方案重新读取失败，请重试核对。`,
              )
            })
          }}
          onClose={() => setPlanEditor(null)}
        />
      )}
      {activeConfigEditor && activeStore && config && (
        <NightConfigEditor
          key={activeConfigEditor.store}
          store={activeStore}
          initial={config}
          reloadConfig={configRead.reload}
          onSaved={(message) => {
            setNotice(`${activeStore.name} · ${message}`)
            void configRead.reload()
            void previewRead.reload()
          }}
          onNeedsCheck={() => {
            void configRead.reload().then((current) => {
              if (current) void previewRead.reload()
              setNotice(
                current
                  ? `${activeStore.name} · 已重新读取当前门店夜班配置，请核对上次保存结果。`
                  : `${activeStore.name} · 夜班配置重新读取失败，请重试核对。`,
              )
            })
          }}
          onClose={() => setConfigEditor(null)}
        />
      )}
      {activeAssignmentDraft && activeStore && (
        <AssignmentEditor
          key={`${activeAssignmentDraft.store}:${activeAssignmentDraft.month}`}
          store={activeStore}
          month={activeAssignmentDraft.month}
          plans={activePlans}
          employees={employees ?? []}
          assignedAccounts={assignedAccountIds}
          plansLoading={plansRead.loading}
          plansError={plansRead.error}
          employeesLoading={employeesRead.loading}
          employeesError={employeesRead.error}
          reloadPlans={plansRead.reload}
          reloadEmployees={employeesRead.reload}
          intentKey={intentKey}
          onIntentsChanged={refreshIntents}
          onSaved={(message) => {
            setNotice(`${activeStore.name} · ${message}`)
            void assignmentsRead.reload()
            void previewRead.reload()
          }}
          onClose={() => setAssignmentDraft(null)}
        />
      )}
      {activeConfirmDraft && activeStore && preview && (
        <ConfirmDialog
          key={`${activeConfirmDraft.store}:${activeConfirmDraft.month}:${activeConfirmDraft.fingerprint}`}
          store={activeStore}
          month={activeConfirmDraft.month}
          preview={preview}
          intentKey={intentKey}
          onIntentsChanged={refreshIntents}
          onSaved={(message) => {
            setNotice(`${activeStore.name} · ${message}`)
            void previewRead.reload()
            void runsRead.reload()
          }}
          onClose={() => setConfirmDraft(null)}
        />
      )}
    </div>
  )
}
