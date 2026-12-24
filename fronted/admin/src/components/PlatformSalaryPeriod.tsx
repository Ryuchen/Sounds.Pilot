import { useCallback, useEffect, useState } from "react"
import { randomUuid } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { DataTable, MutationDialog, Pagination, Status } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { formatDateTime } from "@/lib/format"
import { currentMonth } from "@/lib/payroll"
import {
  PLATFORM_AUTHORIZATION_DENIED_EVENT,
  PlatformRequestError,
  PlatformSessionError,
  platformMutationResultUnknown,
  platformRequest,
  platformSession,
  type PlatformProfile,
} from "@/lib/platform-session"
import {
  clearSalaryIntent,
  formatSalaryFen,
  formatSalaryFenInput,
  isSalaryMonth,
  normalizeSalaryAccountIds,
  parseSalaryAccountDirectory,
  parseSalaryAdjustmentList,
  parseSalaryAdjustmentResult,
  parseSalaryCloseResult,
  parseSalaryFenInput,
  parseSalaryMonth,
  parseSalaryPlan,
  parseSalaryRosterResult,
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
  type SalaryAccess,
  type SalaryAccount,
  type SalaryAdjustment,
  type SalaryAdjustmentKind,
  type SalaryDeductionSource,
  type SalaryMonth,
  type SalaryMonthRow,
  type SalaryWriteIntent,
} from "@/lib/platform-salary-period.ts"

type ListRead<T> = { settledKey: string; data: T | null; error: string }
type SalaryRead = { month: string; settledKey: string; data: SalaryMonth | null; error: string }
type AdjustForm = {
  accountId: string
  originalMonth: string
  kind: SalaryAdjustmentKind
  amountInput: string
  reason: string
  deductionSource: SalaryDeductionSource
}
type PlanEditor = { month: string; accountId: string; baseInput: string; performanceInput: string }
type Review = { intent: SalaryWriteIntent; acknowledged: boolean; retry: boolean }
type MonthView = SalaryMonthRow & { label: string }

const EMPTY_LIST: { settledKey: string; data: null; error: string } = { settledKey: "", data: null, error: "" }
const EMPTY_SALARY: SalaryRead = { month: "", settledKey: "", data: null, error: "" }
const ADJUST_PAGE_SIZE = 10
const ADJUSTMENT_KINDS: { value: SalaryAdjustmentKind; label: string }[] = [
  { value: "CREDIT", label: "补发" },
  { value: "DEBIT", label: "扣减" },
]
const DEDUCTION_SOURCES: { value: Exclude<SalaryDeductionSource, "">; label: string }[] = [
  { value: "REFUND_COMMISSION", label: "退款提成核对扣减" },
  { value: "OTHER", label: "其他扣减" },
]

function emptyAdjustForm(): AdjustForm {
  return {
    accountId: "", originalMonth: "", kind: "DEBIT",
    amountInput: "", reason: "", deductionSource: "REFUND_COMMISSION",
  }
}

function failureMessage(cause: unknown, fallback: string) {
  return cause instanceof Error && cause.message ? cause.message : fallback
}

function isAuthFailure(cause: unknown) {
  return (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403)) ||
    cause instanceof PlatformSessionError
}

function authFailureMessage(cause: unknown) {
  return failureMessage(cause, "平台权限已失效，请重新登录或核对授权。")
}

function adjustmentKindLabel(kind: SalaryAdjustmentKind) {
  return kind === "CREDIT" ? "补发" : "扣减"
}

function deductionSourceLabel(source: SalaryDeductionSource) {
  if (source === "REFUND_COMMISSION") return "退款提成核对扣减"
  if (source === "OTHER") return "其他扣减"
  return "—"
}

export function PlatformSalaryPeriod({ profile }: { profile: PlatformProfile }) {
  const access = salaryPeriodAccess(profile)
  if (!access.view) {
    return <section className="min-w-0 space-y-3" aria-label="平台员工薪资">
      <p role="status" className="rounded-lg border bg-muted/20 px-4 py-3 text-sm text-muted-foreground">
        仅全部门店授权的平台超级管理员或平台财务可操作平台员工薪资。
      </p>
    </section>
  }
  const session = platformSession()
  if (!session || session.profile.id !== profile.id) {
    return <section className="min-w-0 space-y-3" aria-label="平台员工薪资">
      <p role="alert" className="rounded-lg border bg-muted/20 px-4 py-3 text-sm">平台登录已失效，请重新登录。</p>
    </section>
  }
  const grantsKey = profile.grants
    .map(grant => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  return <SalaryPeriodWorkspace
    key={`${profile.id}:${session.sessionId}:${grantsKey}`}
    profile={profile}
    sessionId={session.sessionId}
    access={access}
  />
}

function SalaryPeriodWorkspace({ profile, sessionId, access }: {
  profile: PlatformProfile
  sessionId: string
  access: SalaryAccess
}) {
  const intentKey = salaryIntentStorageKey(profile.id, sessionId)
  const [month, setMonth] = useState<string>(() => currentMonth())
  const [salaryVersion, setSalaryVersion] = useState(0)
  const [accountsVersion, setAccountsVersion] = useState(0)
  const [adjustmentsVersion, setAdjustmentsVersion] = useState(0)
  const [salaryState, setSalaryState] = useState<SalaryRead>(() => ({ ...EMPTY_SALARY }))
  const [accountsState, setAccountsState] = useState<ListRead<SalaryAccount[]>>(() => ({ ...EMPTY_LIST }))
  const [adjustmentsState, setAdjustmentsState] = useState<ListRead<SalaryAdjustment[]>>(() => ({ ...EMPTY_LIST }))
  const [denied, setDenied] = useState("")
  const [pendingState, setPendingState] = useState<{ intent: SalaryWriteIntent | null; error: string }>(() => {
    try {
      return {
        intent: readSalaryIntent(sessionStorage, intentKey, { actorId: profile.id, sessionId }),
        error: "",
      }
    } catch (cause) {
      return { intent: null, error: failureMessage(cause, "浏览器中的原薪资请求无法读取。") }
    }
  })
  const [working, setWorking] = useState(false)
  const [notice, setNotice] = useState("")
  const [actionError, setActionError] = useState("")
  const [closedMonths, setClosedMonths] = useState<Record<string, boolean>>({})
  const [rosterOpenState, setRosterOpenState] = useState<{ month: string; open: boolean } | null>(null)
  const [rosterDraft, setRosterDraft] = useState<{ month: string; ids: string[] } | null>(null)
  const [planEditor, setPlanEditor] = useState<PlanEditor | null>(null)
  const [adjustForm, setAdjustForm] = useState<AdjustForm>(() => emptyAdjustForm())
  const [adjustPage, setAdjustPage] = useState(1)
  const [review, setReview] = useState<Review | null>(null)

  const validMonth = isSalaryMonth(month)
  const salaryKey = `${month}:${salaryVersion}`
  const accountsKey = String(accountsVersion)
  const adjustmentsKey = String(adjustmentsVersion)

  const deny = useCallback((message: string) => {
    setDenied(message)
    setSalaryState({ ...EMPTY_SALARY })
    setAccountsState({ ...EMPTY_LIST })
    setAdjustmentsState({ ...EMPTY_LIST })
    setNotice("")
    setActionError("")
    setClosedMonths({})
    setRosterOpenState(null)
    setRosterDraft(null)
    setPlanEditor(null)
    setAdjustForm(emptyAdjustForm())
    setReview(null)
  }, [])
  const sessionMatches = useCallback(() => {
    const current = platformSession()
    return !!current && current.sessionId === sessionId && current.profile.id === profile.id
  }, [profile.id, sessionId])

  useEffect(() => {
    if (!validMonth || denied) return
    let active = true
    void platformRequest<unknown>(`salaries?month=${month}`)
      .then(raw => {
        if (!active) return
        if (!sessionMatches()) {
          deny("登录状态已变化，请重新登录后核对。")
          return
        }
        const parsed = parseSalaryMonth(raw, month)
        setSalaryState({ month, data: parsed, settledKey: salaryKey, error: "" })
      })
      .catch(cause => {
        if (!active) return
        if (!sessionMatches()) {
          deny(isAuthFailure(cause) ? authFailureMessage(cause) : "登录状态已变化，请重新登录后核对。")
          return
        }
        if (isAuthFailure(cause)) {
          deny(authFailureMessage(cause))
          return
        }
        setSalaryState(prev => ({
          month,
          data: prev.month === month ? prev.data : null,
          settledKey: salaryKey,
          error: failureMessage(cause, "平台薪资月度数据读取失败。"),
        }))
      })
    return () => { active = false }
  }, [denied, deny, month, salaryKey, sessionMatches, validMonth])

  useEffect(() => {
    if (!access.accountDirectory || denied) return
    let active = true
    void platformRequest<unknown>("accounts")
      .then(raw => {
        if (!active) return
        if (!sessionMatches()) {
          deny("登录状态已变化，请重新登录后核对。")
          return
        }
        setAccountsState({ settledKey: accountsKey, data: parseSalaryAccountDirectory(raw), error: "" })
      })
      .catch(cause => {
        if (!active) return
        if (!sessionMatches()) {
          deny(isAuthFailure(cause) ? authFailureMessage(cause) : "登录状态已变化，请重新登录后核对。")
          return
        }
        if (isAuthFailure(cause)) {
          deny(authFailureMessage(cause))
          return
        }
        setAccountsState(prev => ({
          settledKey: accountsKey,
          data: prev.data,
          error: failureMessage(cause, "平台账号目录读取失败。"),
        }))
      })
    return () => { active = false }
  }, [access.accountDirectory, accountsKey, denied, deny, sessionMatches])

  useEffect(() => {
    if (denied) return
    let active = true
    void platformRequest<unknown>("salary-adjustments")
      .then(raw => {
        if (!active) return
        if (!sessionMatches()) {
          deny("登录状态已变化，请重新登录后核对。")
          return
        }
        setAdjustmentsState({
          settledKey: adjustmentsKey,
          data: parseSalaryAdjustmentList(raw),
          error: "",
        })
      })
      .catch(cause => {
        if (!active) return
        if (!sessionMatches()) {
          deny(isAuthFailure(cause) ? authFailureMessage(cause) : "登录状态已变化，请重新登录后核对。")
          return
        }
        if (isAuthFailure(cause)) {
          deny(authFailureMessage(cause))
          return
        }
        setAdjustmentsState(prev => ({
          settledKey: adjustmentsKey,
          data: prev.data,
          error: failureMessage(cause, "平台薪资调整记录读取失败。"),
        }))
      })
    return () => { active = false }
  }, [adjustmentsKey, denied, deny, sessionMatches])

  useEffect(() => {
    const recheck = () => {
      setSalaryVersion(value => value + 1)
      setAccountsVersion(value => value + 1)
      setAdjustmentsVersion(value => value + 1)
    }
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, recheck)
    return () => globalThis.removeEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, recheck)
  }, [])

  if (denied) {
    const canRetry = !!platformSession()
    return <section className="min-w-0 space-y-3" aria-label="平台员工薪资">
      <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-sm">
        <span>平台操作未获授权或登录已变化，已清除本页数据。{denied}</span>
        {canRetry && <Button type="button" variant="outline" size="sm" onClick={() => {
          setDenied("")
          setSalaryVersion(value => value + 1)
          setAccountsVersion(value => value + 1)
          setAdjustmentsVersion(value => value + 1)
        }}>重新核对权限</Button>}
      </div>
    </section>
  }

  const salary = validMonth && salaryState.month === month ? salaryState.data : null
  const salaryLoading = validMonth && salaryState.settledKey !== salaryKey
  const salaryError = validMonth && salaryState.month === month && salaryState.settledKey === salaryKey ? salaryState.error : ""
  const accounts = accountsState.data
  const accountsLoading = access.accountDirectory && accountsState.settledKey !== accountsKey
  const accountsError = accountsState.settledKey === accountsKey ? accountsState.error : ""
  const adjustments = adjustmentsState.data
  const adjustmentsLoading = adjustmentsState.settledKey !== adjustmentsKey
  const adjustmentsError = adjustmentsState.settledKey === adjustmentsKey ? adjustmentsState.error : ""
  const pending = pendingState.intent
  const pendingError = pendingState.error
  const writesBlocked = working || !!pending || !!pendingError
  const closed = closedMonths[month] === true
  const salaryReady = !!salary && !salaryLoading && !salaryError
  const monthlyWritable = access.configure && !writesBlocked && salaryReady && !closed
  const rosterReady = monthlyWritable && (!access.accountDirectory || (!accountsLoading && !accountsError && accounts !== null))
  const adjustReady = access.configure && !writesBlocked && !adjustmentsLoading && !adjustmentsError && adjustments !== null
  const labelFor = (id: string) => salaryAccountLabel(id, accounts, profile)

  const monthViews: MonthView[] = salary
    ? salaryMonthRows(salary)
        .map(row => ({ ...row, label: labelFor(row.accountId) }))
        .sort((left, right) => left.label.localeCompare(right.label, "zh-CN"))
    : []
  const monthViewMap = new Map<string, MonthView>()
  for (const row of monthViews) monthViewMap.set(row.accountId, row)
  const rosterCandidates = salary
    ? salaryRosterCandidateIds(salary, accounts, profile)
        .map(id => ({ id, label: labelFor(id) }))
        .sort((left, right) => left.label.localeCompare(right.label, "zh-CN"))
    : []
  const rosterOpen = rosterOpenState?.month === month
    ? rosterOpenState.open
    : false
  const selectedRosterIds = rosterDraft?.month === month ? rosterDraft.ids : salary?.roster ?? []
  const selectedRosterSet = new Set(selectedRosterIds)
  const closeBlockers = salary ? salaryCloseBlockers(salary) : []
  const confirmedTotalFen = salary ? salaryConfirmedTotalFen(salary) : null
  const adjustIds = salaryAdjustmentAccountIds(salary, adjustments ?? [], accounts, profile)
  const adjustSelectIds = adjustForm.accountId && !adjustIds.includes(adjustForm.accountId)
    ? [adjustForm.accountId, ...adjustIds]
    : adjustIds
  const activePlanEditor = planEditor?.month === month ? planEditor : null
  const planBaseFen = activePlanEditor ? parseSalaryFenInput(activePlanEditor.baseInput) : null
  const planPerformanceFen = activePlanEditor ? parseSalaryFenInput(activePlanEditor.performanceInput) : null
  const planTotalFen = planBaseFen !== null && planPerformanceFen !== null
    ? planBaseFen + planPerformanceFen
    : null
  const planBaseError = activePlanEditor && activePlanEditor.baseInput.trim() !== "" && planBaseFen === null
    ? "基本工资须为非负人民币金额，最多两位小数。"
    : ""
  const planPerformanceError = activePlanEditor && activePlanEditor.performanceInput.trim() !== "" && planPerformanceFen === null
    ? "绩效工资须为非负人民币金额，最多两位小数。"
    : ""
  const adjustAmountFen = parseSalaryFenInput(adjustForm.amountInput)
  const adjustAmountError = adjustForm.amountInput.trim() !== "" && (adjustAmountFen === null || adjustAmountFen <= 0)
    ? "调整金额须为大于 0 的人民币金额，最多两位小数。"
    : ""
  const adjustReason = adjustForm.reason.trim()
  const adjustReasonError = adjustForm.reason.length > 0 && !adjustReason ? "请填写调整原因。" : ""
  const adjustAccountValid = adjustForm.accountId !== "" && normalizeSalaryAccountIds([adjustForm.accountId]) !== null
  const adjustValid = adjustAccountValid && isSalaryMonth(adjustForm.originalMonth) &&
    adjustAmountFen !== null && adjustAmountFen > 0 &&
    adjustReason.length > 0 && adjustReason.length <= 500 &&
    (adjustForm.kind === "CREDIT" || adjustForm.deductionSource !== "")
  const safeAdjustPage = adjustments
    ? Math.min(adjustPage, Math.max(1, Math.ceil(adjustments.length / ADJUST_PAGE_SIZE)))
    : adjustPage
  const adjustPageRows = (adjustments ?? []).slice(
    (safeAdjustPage - 1) * ADJUST_PAGE_SIZE,
    safeAdjustPage * ADJUST_PAGE_SIZE,
  )
  const adjustMap = new Map<string, SalaryAdjustment>()
  for (const row of adjustments ?? []) adjustMap.set(row.id, row)

  function intentDescription(intent: SalaryWriteIntent): string {
    switch (intent.operation) {
      case "roster":
        return `保存 ${intent.month} 应发人员名单（${intent.accountIds.length} 人）`
      case "plan":
        return `${labelFor(intent.accountId)} ${intent.month} 薪资方案 · 基本 ${formatSalaryFen(intent.baseFen)} · 绩效 ${formatSalaryFen(intent.performanceFen)}`
      case "confirm":
        return `${labelFor(intent.accountId)} ${intent.month} 确认工资 · 基本 ${formatSalaryFen(intent.baseFen)} · 绩效 ${formatSalaryFen(intent.performanceFen)}`
      case "close":
        return `关账 ${intent.month} · 名单 ${intent.accountIds.length} 人 · 净额合计 ${intent.totalFen === null ? "—" : formatSalaryFen(intent.totalFen)}`
      case "adjustment":
        return `${labelFor(intent.accountId)} 原月份 ${intent.originalMonth} · ${adjustmentKindLabel(intent.kind)} ${formatSalaryFen(intent.amountFen)} · ${intent.reason}`
    }
    throw new Error("不支持的薪资请求操作。")
  }

  function intentDetails(intent: SalaryWriteIntent) {
    const labelWithId = (id: string) => <span className="break-all">
      <span>{labelFor(id)}</span>
      <span className="ml-2 font-mono text-xs text-muted-foreground">{id}</span>
    </span>
    switch (intent.operation) {
      case "roster":
        return <div className="space-y-2 text-sm">
          <p>月份：{intent.month} · 应发人员 {intent.accountIds.length} 人</p>
          {intent.accountIds.length
            ? <ul className="max-h-48 space-y-1 overflow-auto rounded-md border p-2">
                {intent.accountIds.map(id => <li key={id}>{labelWithId(id)}</li>)}
              </ul>
            : <p className="text-muted-foreground">名单为空。</p>}
          <p className="text-xs text-muted-foreground">结果：保存本月应发人员名单，用于薪资配置与关账；已有薪资方案的人员不能遗漏。</p>
        </div>
      case "plan":
        return <div className="space-y-2 text-sm">
          <p>对象：{labelWithId(intent.accountId)}</p>
          <p>月份：{intent.month}</p>
          <dl className="grid grid-cols-[120px_minmax(0,1fr)] gap-x-3 gap-y-1">
            <dt className="text-muted-foreground">基本工资</dt><dd>{formatSalaryFen(intent.baseFen)}</dd>
            <dt className="text-muted-foreground">绩效工资</dt><dd>{formatSalaryFen(intent.performanceFen)}</dd>
            <dt className="text-muted-foreground">方案合计</dt><dd>{formatSalaryFen(intent.baseFen + intent.performanceFen)}</dd>
          </dl>
          <p className="text-xs text-muted-foreground">结果：保存本月薪资方案；确认工资前仍可调整，不会发起转账或打款。</p>
        </div>
      case "confirm":
        return <div className="space-y-2 text-sm">
          <p>对象：{labelWithId(intent.accountId)}</p>
          <p>月份：{intent.month}</p>
          <dl className="grid grid-cols-[120px_minmax(0,1fr)] gap-x-3 gap-y-1">
            <dt className="text-muted-foreground">基本工资</dt><dd>{formatSalaryFen(intent.baseFen)}</dd>
            <dt className="text-muted-foreground">绩效工资</dt><dd>{formatSalaryFen(intent.performanceFen)}</dd>
            <dt className="text-muted-foreground">方案合计</dt><dd>{formatSalaryFen(intent.baseFen + intent.performanceFen)}</dd>
          </dl>
          <p className="text-xs text-muted-foreground">结果：生成本月不可变工资快照，并结转到期薪资调整；应计调整金额以服务端回执为准。确认仅计入平台总账，不会触发钱包发薪或转账。</p>
        </div>
      case "close":
        return <div className="space-y-2 text-sm">
          <p>月份：{intent.month} · 名单 {intent.accountIds.length} 人</p>
          {intent.accountIds.length > 0 && <ul className="max-h-48 space-y-1 overflow-auto rounded-md border p-2">
            {intent.accountIds.map(id => <li key={id}>{labelWithId(id)}</li>)}
          </ul>}
          <p>已确认净额合计：{intent.totalFen === null ? "—（未完整确认）" : formatSalaryFen(intent.totalFen)}</p>
          <p className="text-xs text-muted-foreground">结果：关账后本月名单、薪资方案和确认快照锁定，不可再修改；后续修正登记为跨期应计调整。</p>
        </div>
      case "adjustment":
        return <div className="space-y-2 text-sm">
          <dl className="grid grid-cols-[120px_minmax(0,1fr)] gap-x-3 gap-y-2">
            <dt className="text-muted-foreground">对象</dt><dd>{labelWithId(intent.accountId)}</dd>
            <dt className="text-muted-foreground">原已关账月份</dt><dd>{intent.originalMonth}</dd>
            <dt className="text-muted-foreground">结转月份</dt><dd>服务端按原月份之后首个未关账月份确定</dd>
            <dt className="text-muted-foreground">类型</dt><dd>{adjustmentKindLabel(intent.kind)}</dd>
            {intent.kind === "DEBIT" && <>
              <dt className="text-muted-foreground">扣减来源</dt><dd>{deductionSourceLabel(intent.deductionSource)}</dd>
            </>}
            <dt className="text-muted-foreground">金额</dt><dd>{formatSalaryFen(intent.amountFen)}</dd>
            <dt className="text-muted-foreground">原因</dt><dd className="break-words">{intent.reason}</dd>
            <dt className="text-muted-foreground">请求编号</dt><dd className="font-mono text-xs break-all">{intent.requestId}</dd>
          </dl>
          <p className="text-xs text-muted-foreground">结果：新增跨期应计调整；原已关账月份的工资快照保持不变，调整在后续未关账月份确认工资时结转。</p>
        </div>
    }
  }

  function changeMonth(next: string) {
    setMonth(next)
    setNotice("")
    setActionError("")
    setPlanEditor(null)
    setRosterDraft(null)
  }

  function openReview(intent: SalaryWriteIntent, retry = false) {
    if (!access.configure || working || denied) return
    if (retry) {
      if (!pending || !sameSalaryIntent(pending, intent)) return
    } else if (pending || pendingError) return
    setNotice("")
    setActionError("")
    setReview({ intent, acknowledged: false, retry })
  }

  function startPlanEditor(row: MonthView) {
    if (!monthlyWritable || !row.inRoster) return
    setNotice("")
    setActionError("")
    setPlanEditor({
      month,
      accountId: row.accountId,
      baseInput: row.plan ? formatSalaryFenInput(row.plan.baseFen) : "",
      performanceInput: row.plan ? formatSalaryFenInput(row.plan.performanceFen) : "0",
    })
  }

  function openPlanReview() {
    if (!activePlanEditor || !monthlyWritable || planBaseFen === null || planPerformanceFen === null) return
    openReview({
      version: 1, actorId: profile.id, sessionId, operation: "plan",
      month: activePlanEditor.month, accountId: activePlanEditor.accountId,
      baseFen: planBaseFen, performanceFen: planPerformanceFen,
    })
  }

  function openConfirmReview(row: MonthView) {
    if (!monthlyWritable || !row.inRoster || !row.plan || row.plan.confirmed) return
    openReview({
      version: 1, actorId: profile.id, sessionId, operation: "confirm",
      month, accountId: row.accountId, baseFen: row.plan.baseFen, performanceFen: row.plan.performanceFen,
    })
  }

  function openRosterReview() {
    if (!salary || !rosterReady) return
    const accountIds = normalizeSalaryAccountIds(selectedRosterIds)
    if (!accountIds) {
      setActionError("应发人员名单编号异常，请刷新后重试。")
      return
    }
    openReview({ version: 1, actorId: profile.id, sessionId, operation: "roster", month, accountIds })
  }

  function openCloseReview() {
    if (!salary || !monthlyWritable || salary.roster === null || closeBlockers.length > 0) return
    const accountIds = normalizeSalaryAccountIds(salary.roster)
    if (!accountIds) {
      setActionError("本月应发人员名单编号异常，请刷新后重试。")
      return
    }
    openReview({
      version: 1, actorId: profile.id, sessionId, operation: "close",
      month, accountIds, totalFen: confirmedTotalFen,
    })
  }

  function updateAdjustForm(patch: Partial<AdjustForm>) {
    setAdjustForm(current => ({ ...current, ...patch }))
  }

  function prefillAdjust(accountId: string) {
    if (!access.configure || writesBlocked || !validMonth) return
    setNotice("")
    setActionError("")
    updateAdjustForm({ accountId, originalMonth: month })
    window.requestAnimationFrame(() => {
      document.getElementById("platform-salary-adjust-original-month")?.focus()
    })
  }

  function openAdjustReview() {
    if (!adjustReady || !adjustValid) return
    const accountIds = normalizeSalaryAccountIds([adjustForm.accountId])
    if (!accountIds || !isSalaryMonth(adjustForm.originalMonth) ||
        adjustAmountFen === null || adjustAmountFen <= 0 || !adjustReason ||
        adjustReason.length > 500) return
    if (adjustForm.kind === "DEBIT" && adjustForm.deductionSource === "") return
    openReview({
      version: 1, actorId: profile.id, sessionId, operation: "adjustment",
      requestId: randomUuid(), accountId: adjustForm.accountId,
      originalMonth: adjustForm.originalMonth, kind: adjustForm.kind,
      amountFen: adjustAmountFen, reason: adjustReason,
      deductionSource: adjustForm.kind === "CREDIT" ? "" : adjustForm.deductionSource,
    })
  }

  function clearPending() {
    try {
      clearSalaryIntent(sessionStorage, intentKey)
      setPendingState({ intent: null, error: "" })
      return true
    } catch {
      setPendingState({ intent: null, error: "本机待核对记录未能清除，请刷新页面核对后再操作。" })
      return false
    }
  }

  function clearBrokenPending() {
    if (working) return
    try {
      sessionStorage.removeItem(intentKey)
      setPendingState({ intent: null, error: "" })
      setActionError("")
    } catch (cause) {
      setActionError(failureMessage(cause, "无法清除本机异常记录，请检查浏览器存储权限。"))
    }
  }

  async function sendSalaryIntent(intent: SalaryWriteIntent): Promise<{ message: string }> {
    switch (intent.operation) {
      case "roster": {
        const raw = await platformRequest<unknown>("salaries/roster", {
          method: "PUT",
          data: { month: intent.month, account_ids: intent.accountIds, scope_confirmed: true },
        })
        const roster = parseSalaryRosterResult(raw, { month: intent.month, accountIds: intent.accountIds })
        return { message: `已保存 ${intent.month} 应发人员名单，共 ${roster.length} 人。` }
      }
      case "plan": {
        const raw = await platformRequest<unknown>(`salaries/${intent.accountId}`, {
          method: "PUT",
          data: { month: intent.month, base_fen: intent.baseFen, performance_fen: intent.performanceFen },
        })
        const plan = parseSalaryPlan(raw)
        if (plan.accountId !== intent.accountId || plan.month !== intent.month || plan.confirmed ||
            plan.baseFen !== intent.baseFen || plan.performanceFen !== intent.performanceFen) {
          throw new Error("薪资方案回执与请求内容不一致，请保留原请求并核对。")
        }
        return { message: `已保存 ${labelFor(intent.accountId)} ${intent.month} 薪资方案。` }
      }
      case "confirm": {
        const raw = await platformRequest<unknown>(`salaries/${intent.accountId}/confirm`, {
          method: "POST", data: { month: intent.month },
        })
        const plan = parseSalaryPlan(raw)
        if (plan.accountId !== intent.accountId || plan.month !== intent.month || !plan.confirmed) {
          throw new Error("工资确认回执与请求不一致，请保留原请求并核对。")
        }
        if (plan.baseFen !== intent.baseFen || plan.performanceFen !== intent.performanceFen) {
          throw new Error("服务端已按不同方案快照确认该月工资，请核对；原请求不会重复提交。")
        }
        return {
          message: `已确认 ${labelFor(intent.accountId)} ${intent.month} 工资，净额 ${formatSalaryFen(plan.netFen)}（增 ${formatSalaryFen(plan.adjustmentIncreaseFen)}，扣 ${formatSalaryFen(plan.adjustmentDeductionFen)}）。`,
        }
      }
      case "close": {
        const raw = await platformRequest<unknown>("salaries/close", {
          method: "POST",
          data: { month: intent.month, account_ids: intent.accountIds, roster_confirmed: true },
        })
        const roster = parseSalaryCloseResult(raw, { month: intent.month, accountIds: intent.accountIds })
        return {
          message: `已关账 ${intent.month}，名单 ${roster.length} 人${intent.totalFen === null ? "" : `，确认净额合计 ${formatSalaryFen(intent.totalFen)}`}。`,
        }
      }
      case "adjustment": {
        const raw = await platformRequest<unknown>("salary-adjustments", {
          method: "POST",
          data: {
            request_id: intent.requestId, account_id: intent.accountId,
            original_month: intent.originalMonth, kind: intent.kind,
            amount_fen: intent.amountFen, reason: intent.reason,
            deduction_source: intent.deductionSource,
          },
        })
        const row = parseSalaryAdjustmentResult(raw)
        const verdict = verifySalaryAdjustmentIntent(intent, [row])
        if (verdict.status !== "applied") throw new Error(verdict.message)
        return { message: verdict.message }
      }
    }
    throw new Error("不支持的薪资请求操作。")
  }

  async function performIntent(intent: SalaryWriteIntent, retry: boolean): Promise<void> {
    if (working || !access.configure) throw new Error("暂不能提交薪资操作。")
    if (!sessionMatches()) {
      deny("登录状态已变化，请重新登录后核对原请求。")
      return
    }
    if (retry) {
      if (!pendingState.intent || !sameSalaryIntent(pendingState.intent, intent)) {
        throw new Error("原请求记录已变化，请重新核对后再试。")
      }
    } else if (pendingState.intent || pendingState.error) {
      throw new Error("存在待核对的薪资请求，请先核对结果。")
    }
    setWorking(true)
    setNotice("")
    setActionError("")
    let sent = false
    try {
      storeSalaryIntent(sessionStorage, intentKey, intent)
      setPendingState({ intent, error: "" })
      sent = true
      const outcome = await sendSalaryIntent(intent)
      if (!sessionMatches()) {
        deny("登录状态已变化，请重新登录后核对原请求。")
        return
      }
      const cleared = clearPending()
      if (intent.operation === "close") {
        const closedMonth = intent.month
        setClosedMonths(current => ({ ...current, [closedMonth]: true }))
      }
      if (intent.operation === "roster") setRosterDraft(null)
      if (intent.operation === "plan") {
        const planMonth = intent.month
        const planAccountId = intent.accountId
        setPlanEditor(current => current && current.month === planMonth && current.accountId === planAccountId ? null : current)
      }
      if (intent.operation === "adjustment") {
        setAdjustForm(emptyAdjustForm())
        setAdjustmentsVersion(value => value + 1)
      } else {
        setSalaryVersion(value => value + 1)
      }
      setNotice(cleared ? outcome.message : `${outcome.message} 本机待核对记录未能清除，请刷新核对。`)
    } catch (cause) {
      if (!sessionMatches()) {
        deny(isAuthFailure(cause) ? authFailureMessage(cause) : "登录状态已变化，请重新登录后核对原请求。")
        return
      }
      if (isAuthFailure(cause)) {
        if (!retry) clearPending()
        deny(authFailureMessage(cause))
        return
      }
      if (!sent) throw cause
      if (platformMutationResultUnknown(cause)) {
        setActionError(failureMessage(cause, "网络或服务异常，原请求结果尚未确认。"))
        return
      }
      if (!retry) clearPending()
      if (cause instanceof PlatformRequestError && cause.status === 409) {
        if (intent.operation === "adjustment") setAdjustmentsVersion(value => value + 1)
        else setSalaryVersion(value => value + 1)
      }
      throw cause
    } finally {
      setWorking(false)
    }
  }

  async function verifyPending() {
    if (!pending || working || denied) return
    if (!sessionMatches()) {
      deny("登录状态已变化，请重新登录后核对原请求。")
      return
    }
    setWorking(true)
    setNotice("")
    setActionError("")
    try {
      if (pending.operation === "adjustment") {
        const raw = await platformRequest<unknown>("salary-adjustments")
        if (!sessionMatches()) {
          deny("登录状态已变化，请重新登录后核对原请求。")
          return
        }
        const rows = parseSalaryAdjustmentList(raw)
        const verdict = verifySalaryAdjustmentIntent(pending, rows)
        if (verdict.status === "applied") {
          clearPending()
          setAdjustForm(emptyAdjustForm())
          setNotice(verdict.message)
        } else if (verdict.status === "conflict") {
          clearPending()
          setActionError(verdict.message)
        } else {
          setNotice(verdict.message)
        }
        setAdjustmentsVersion(value => value + 1)
      } else {
        const raw = await platformRequest<unknown>(`salaries?month=${pending.month}`)
        if (!sessionMatches()) {
          deny("登录状态已变化，请重新登录后核对原请求。")
          return
        }
        const parsed = parseSalaryMonth(raw, pending.month)
        const verdict = verifySalaryIntent(pending, parsed)
        if (verdict.status === "applied") {
          clearPending()
          if (pending.operation === "plan") {
            const planMonth = pending.month
            const planAccountId = pending.accountId
            setPlanEditor(current => current && current.month === planMonth && current.accountId === planAccountId ? null : current)
          }
          if (pending.operation === "close") {
            const closedMonth = pending.month
            setClosedMonths(current => ({ ...current, [closedMonth]: true }))
          }
          setNotice(verdict.message)
        } else if (verdict.status === "conflict") {
          clearPending()
          setActionError(verdict.message)
        } else {
          setNotice(verdict.message)
        }
        if (month !== pending.month) setMonth(pending.month)
        setSalaryVersion(value => value + 1)
      }
    } catch (cause) {
      if (!sessionMatches()) {
        deny(isAuthFailure(cause) ? authFailureMessage(cause) : "登录状态已变化，请重新登录后核对原请求。")
        return
      }
      if (isAuthFailure(cause)) {
        deny(authFailureMessage(cause))
        return
      }
      setActionError(failureMessage(cause, "原请求核对失败，请稍后重试。"))
    } finally {
      setWorking(false)
    }
  }

  function refreshAll() {
    if (working || denied) return
    setSalaryVersion(value => value + 1)
    setAccountsVersion(value => value + 1)
    setAdjustmentsVersion(value => value + 1)
  }

  function renderReviewTitle(reviewValue: Review) {
    const titles: Record<SalaryWriteIntent["operation"], string> = {
      roster: "确认本月应发人员名单",
      plan: "确认保存薪资方案",
      confirm: "确认本月工资",
      close: "确认关账",
      adjustment: "确认登记跨期薪资调整",
    }
    return reviewValue.retry ? `按原请求重试 · ${titles[reviewValue.intent.operation]}` : titles[reviewValue.intent.operation]
  }

  function renderReviewDescription(intent: SalaryWriteIntent) {
    if (intent.operation === "adjustment") return `原已关账月份 ${intent.originalMonth} · 平台员工薪资调整`
    return `${intent.month} · 平台员工薪资`
  }

  function renderSubmitText(intent: SalaryWriteIntent, retry: boolean) {
    if (retry) return "按原请求重试"
    const labels: Record<SalaryWriteIntent["operation"], string> = {
      roster: "确认保存名单",
      plan: "确认保存方案",
      confirm: "确认工资",
      close: "确认关账",
      adjustment: "确认提交调整",
    }
    return labels[intent.operation]
  }

  const reviewNeedsAck = review?.intent.operation === "roster" || review?.intent.operation === "close"
  const monthRow = (value: unknown) => monthViewMap.get(String(value))
  const adjustRow = (value: unknown) => adjustMap.get(String(value))

  return <section className="min-w-0 space-y-4" aria-label="平台员工薪资">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
      <div className="flex items-center gap-2">
        <Label htmlFor="platform-salary-month">月份</Label>
        <Input
          id="platform-salary-month"
          type="month"
          className="w-40"
          value={month}
          disabled={working}
          onChange={event => changeMonth(event.target.value)}
        />
        <Button type="button" variant="outline" disabled={working || salaryLoading || adjustmentsLoading || accountsLoading} onClick={refreshAll}>刷新</Button>
      </div>
      {closed && <Status value="confirmed" label="本月已关账" tone="muted" />}
      {salary
        ? <span className="text-xs tabular-nums text-muted-foreground">
            名单：{salary.roster === null ? "未确认" : `${salary.roster.length} 人`} · 待配置 {salary.missingPlans.length} 人 · 待确认 {salary.unconfirmedAccounts.length} 人
          </span>
        : validMonth && <span className="text-xs text-muted-foreground">名单状态待读取</span>}
    </div>

    {pendingError && <div role="alert" className="space-y-2 rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-sm">
      <p className="font-medium">本机原薪资请求记录异常，暂不能提交新写入。</p>
      <p className="text-xs text-muted-foreground">{pendingError} 请先核对服务端薪资调整和月度工资记录；仅在核对后清除本机异常记录，避免遗漏原请求。</p>
      <Button type="button" variant="outline" size="sm" disabled={working} onClick={clearBrokenPending}>清除本机异常记录</Button>
    </div>}
    {pending && <div role="status" className="space-y-2 rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Status value="pending" label="原薪资请求待核对" tone="warning" />
          <span className="break-words">{intentDescription(pending)}</span>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" size="sm" disabled={working} onClick={() => { void verifyPending() }}>核对原记录</Button>
          <Button type="button" size="sm" disabled={working || !access.configure} onClick={() => openReview(pending, true)}>按原请求重试</Button>
        </div>
      </div>
      {pending.operation === "adjustment" && <p className="font-mono text-xs break-all text-muted-foreground">原请求编号：{pending.requestId}</p>}
      <p className="text-xs text-muted-foreground">核对完成前保留原请求，暂不能提交新的薪资写入；重试沿用原请求内容。</p>
    </div>}
    {notice && <p role="status" className="text-sm">{notice}</p>}
    {actionError && <p role="alert" className="text-sm text-destructive">{actionError}</p>}

    {!validMonth
      ? <p role="status" className="rounded-lg border bg-muted/20 px-4 py-3 text-sm text-muted-foreground">请选择月份（YYYY-MM）。</p>
      : <>
        <div className="space-y-2 border-t pt-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h3 className="text-sm font-semibold">本月应发人员名单</h3>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!salary || salaryLoading || working}
              aria-expanded={rosterOpen}
              aria-controls="platform-salary-roster-editor"
              onClick={() => setRosterOpenState({ month, open: !rosterOpen })}
            >
              {rosterOpen ? "收起名单" : "编辑名单"}
            </Button>
          </div>
          {rosterOpen && <div id="platform-salary-roster-editor" className="space-y-3 rounded-md border p-3">
            {access.accountDirectory && accountsError && <ReadErrorNotice error={accountsError} retry={() => setAccountsVersion(value => value + 1)} hasSnapshot={accounts !== null} />}
            <fieldset disabled={!rosterReady} className="min-w-0 space-y-3">
              {rosterCandidates.length
                ? <div className="grid max-h-48 grid-cols-2 gap-x-4 gap-y-2 overflow-auto">
                    {rosterCandidates.map(candidate => <label key={candidate.id} className="flex items-start gap-2 text-sm">
                      <input
                        type="checkbox"
                        className="mt-1 size-4 shrink-0 accent-primary"
                        checked={selectedRosterSet.has(candidate.id)}
                        onChange={event => {
                          const next = event.target.checked
                            ? [...selectedRosterIds, candidate.id]
                            : selectedRosterIds.filter(id => id !== candidate.id)
                          setRosterDraft({ month, ids: [...new Set(next)].sort() })
                        }}
                      />
                      <span className="min-w-0 break-words">
                        <span>{candidate.label}</span>
                        <span className="ml-1 font-mono text-xs text-muted-foreground">{candidate.id}</span>
                      </span>
                    </label>)}
                  </div>
                : <p className="text-sm text-muted-foreground">
                    {access.accountDirectory ? "当前账号目录暂无可列入名单的全门店平台财务。" : "当前账号无平台账号目录权限，仅可核对或调整本月记录中出现的人员以及本人。"}
                  </p>}
              <div className="flex flex-wrap items-center justify-between gap-3">
                <p className="text-xs text-muted-foreground">已有方案人员不能遗漏；本月名单须包含当前已授权的全门店平台财务。</p>
                <Button type="button" disabled={!rosterReady} onClick={openRosterReview}>核对名单</Button>
              </div>
            </fieldset>
          </div>}
        </div>

        <div className="[&_.admin-table-placeholder]:min-h-24! [&_.admin-table-placeholder]:gap-1.5! [&_.admin-table-placeholder]:py-4!">
          <DataTable
            title={`月度工资 · ${month}`}
            description="按月份核对名单、薪资方案与确认快照"
            rows={monthViews}
            rowKey="accountId"
            loading={salaryLoading}
            error={salaryError}
            retry={() => setSalaryVersion(value => value + 1)}
            snapshotAvailable={salary !== null}
            empty="本月尚无薪资方案"
            emptyDescription="请先确认应发人员名单，再为人员配置薪资方案并确认工资。"
            minWidth={960}
            columns={[
            {
              key: "employee", label: "员工", render: row => {
                const item = monthRow(row.accountId)
                if (!item) return "—"
                return <div className="min-w-0">
                  <p className="font-medium">{item.label}</p>
                  <p className="font-mono text-xs break-all text-muted-foreground">{item.accountId}</p>
                </div>
              },
            },
            {
              key: "roster", label: "名单", render: row => {
                const item = monthRow(row.accountId)
                if (!item) return "—"
                return item.inRoster ? "已列入" : <span className="text-destructive">未列入</span>
              },
            },
            {
              key: "base_fen", label: "基本工资", align: "right", headerAlign: "right", render: row => {
                const item = monthRow(row.accountId)
                return item?.plan ? formatSalaryFen(item.plan.baseFen) : "—"
              },
            },
            {
              key: "performance_fen", label: "绩效工资", align: "right", headerAlign: "right", render: row => {
                const item = monthRow(row.accountId)
                return item?.plan ? formatSalaryFen(item.plan.performanceFen) : "—"
              },
            },
            {
              key: "net_fen", label: "确认净额", align: "right", headerAlign: "right", render: row => {
                const item = monthRow(row.accountId)
                const plan = item?.plan
                if (!plan) return "—"
                if (!plan.confirmed) return "—"
                return <div>
                  <p>{formatSalaryFen(plan.netFen)}</p>
                  <p className="text-xs text-muted-foreground">增 {formatSalaryFen(plan.adjustmentIncreaseFen)} · 扣 {formatSalaryFen(plan.adjustmentDeductionFen)}</p>
                </div>
              },
            },
            {
              key: "status", label: "状态", render: row => {
                const item = monthRow(row.accountId)
                if (!item) return "—"
                if (!item.inRoster) return <Status value="pending" label="未列入名单" tone="warning" />
                if (!item.plan) return <Status value="pending" label="待配置方案" tone="warning" />
                if (!item.plan.confirmed) return <Status value="pending" label="待确认工资" tone="warning" />
                return <div className="space-y-1">
                  <Status value="confirmed" label="已确认工资" />
                  <p className="text-xs text-muted-foreground">{formatDateTime(item.plan.confirmedAt)}</p>
                </div>
              },
            },
            {
              key: "actions", label: "操作", render: row => {
                const item = monthRow(row.accountId)
                if (!item || !access.configure) return null
                return <>
                  {item.inRoster && !item.plan && <Button
                    type="button"
                    actionTone="edit"
                    size="sm"
                    variant="outline"
                    disabled={!monthlyWritable}
                    onClick={() => startPlanEditor(item)}
                  >配置方案</Button>}
                  {item.inRoster && item.plan && !item.plan.confirmed && <>
                    <Button
                      type="button"
                      actionTone="edit"
                      size="sm"
                      variant="outline"
                      disabled={!monthlyWritable}
                      onClick={() => startPlanEditor(item)}
                    >编辑方案</Button>
                    <Button
                      type="button"
                      actionTone="approve"
                      size="sm"
                      variant="outline"
                      disabled={!monthlyWritable}
                      onClick={() => openConfirmReview(item)}
                    >确认工资</Button>
                  </>}
                  {item.plan?.confirmed && <Button
                    type="button"
                    actionTone="adjust"
                    size="sm"
                    variant="outline"
                    disabled={working || !!pending || !!pendingError || !adjustReady}
                    onClick={() => prefillAdjust(item.accountId)}
                  >跨期调整</Button>}
                </>
              },
            },
            ]}
          />
        </div>

        {activePlanEditor && <div className="space-y-3 border-t pt-4">
          <div>
            <h3 className="text-sm font-semibold">{monthViewMap.get(activePlanEditor.accountId)?.plan ? "调整薪资方案" : "配置薪资方案"}</h3>
            <p className="mt-1 text-xs text-muted-foreground">
              对象：{labelFor(activePlanEditor.accountId)} · 月份：{activePlanEditor.month} · 保存后仍需确认工资
            </p>
          </div>
          <fieldset disabled={!monthlyWritable} className="min-w-0 space-y-3">
            <div className="flex flex-wrap items-start gap-3">
              <div className="w-64 space-y-1">
                <Label htmlFor="platform-salary-plan-base">基本工资（人民币元）</Label>
                <Input
                  id="platform-salary-plan-base"
                  inputMode="decimal"
                  value={activePlanEditor.baseInput}
                  aria-invalid={planBaseError ? true : undefined}
                  onChange={event => setPlanEditor(current => current ? { ...current, baseInput: event.target.value } : current)}
                />
                {planBaseError && <p className="text-xs text-destructive">{planBaseError}</p>}
              </div>
              <div className="w-64 space-y-1">
                <Label htmlFor="platform-salary-plan-performance">绩效工资（人民币元）</Label>
                <Input
                  id="platform-salary-plan-performance"
                  inputMode="decimal"
                  value={activePlanEditor.performanceInput}
                  aria-invalid={planPerformanceError ? true : undefined}
                  onChange={event => setPlanEditor(current => current ? { ...current, performanceInput: event.target.value } : current)}
                />
                {planPerformanceError && <p className="text-xs text-destructive">{planPerformanceError}</p>}
              </div>
              <p className="pt-6 text-sm">方案合计：{planTotalFen === null ? "—" : formatSalaryFen(planTotalFen)}</p>
            </div>
          </fieldset>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              disabled={!monthlyWritable || planBaseFen === null || planPerformanceFen === null}
              onClick={openPlanReview}
            >核对并保存方案</Button>
            <Button type="button" variant="outline" disabled={working} onClick={() => setPlanEditor(null)}>取消</Button>
          </div>
        </div>}

        <div className="flex flex-wrap items-center justify-between gap-3 border-t pt-4">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            {salary && salary.roster !== null && closeBlockers.length > 0 && <p className="text-xs text-muted-foreground">
              关账前：{closeBlockers.join("；")}。
            </p>}
            {salary && salary.roster !== null && closeBlockers.length === 0 && <p className="text-xs text-muted-foreground">
              已确认净额合计：{confirmedTotalFen === null ? "—" : formatSalaryFen(confirmedTotalFen)}
            </p>}
          </div>
          <Button
            type="button"
            disabled={!monthlyWritable || !salary || salary.roster === null || closeBlockers.length > 0}
            onClick={openCloseReview}
          >关账本月</Button>
        </div>

        <div className="space-y-3 border-t pt-4">
          <div>
            <h3 className="text-sm font-semibold">跨期薪资调整</h3>
            <p className="mt-1 text-xs text-muted-foreground">
              仅对已关账月份已确认工资登记补发或扣减；原快照不变，结转月份由服务端确定。
            </p>
          </div>
          <fieldset disabled={!adjustReady} className="min-w-0 space-y-3">
            <div className="grid grid-cols-4 gap-3">
              <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-account">员工</Label>
                <select
                  id="platform-salary-adjust-account"
                  name="salary_adjust_account"
                  className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:opacity-50"
                  value={adjustForm.accountId}
                  onChange={event => updateAdjustForm({ accountId: event.target.value })}
                >
                  <option value="">请选择</option>
                  {adjustSelectIds.map(id => <option key={id} value={id}>{labelFor(id)}</option>)}
                </select>
              </div>
              <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-original-month">原已关账月份</Label>
                <Input
                  id="platform-salary-adjust-original-month"
                  type="month"
                  value={adjustForm.originalMonth}
                  onChange={event => updateAdjustForm({ originalMonth: event.target.value })}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-kind">调整类型</Label>
                <select
                  id="platform-salary-adjust-kind"
                  name="salary_adjust_kind"
                  className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:opacity-50"
                  value={adjustForm.kind}
                  onChange={event => {
                    const kind: SalaryAdjustmentKind = event.target.value === "CREDIT" ? "CREDIT" : "DEBIT"
                    updateAdjustForm({
                      kind,
                      deductionSource: kind === "CREDIT" ? "" : adjustForm.deductionSource || "REFUND_COMMISSION",
                    })
                  }}
                >
                  {ADJUSTMENT_KINDS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select>
              </div>
              {adjustForm.kind === "DEBIT" && <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-source">扣减来源</Label>
                <select
                  id="platform-salary-adjust-source"
                  name="salary_adjust_source"
                  className="h-10 w-full rounded-md border border-input bg-background px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:opacity-50"
                  value={adjustForm.deductionSource}
                  onChange={event => updateAdjustForm({
                    deductionSource: event.target.value === "OTHER" ? "OTHER" : "REFUND_COMMISSION",
                  })}
                >
                  {DEDUCTION_SOURCES.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select>
              </div>}
            </div>
            <div className="grid grid-cols-[220px_minmax(0,1fr)] items-start gap-3">
              <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-amount">调整金额（人民币元）</Label>
                <Input
                  id="platform-salary-adjust-amount"
                  inputMode="decimal"
                  value={adjustForm.amountInput}
                  aria-invalid={adjustAmountError ? true : undefined}
                  onChange={event => updateAdjustForm({ amountInput: event.target.value })}
                />
                {adjustAmountError && <p className="text-xs text-destructive">{adjustAmountError}</p>}
              </div>
              <div className="space-y-1">
                <Label htmlFor="platform-salary-adjust-reason">调整原因</Label>
                <Textarea
                  id="platform-salary-adjust-reason"
                  rows={2}
                  maxLength={500}
                  className="min-h-20"
                  value={adjustForm.reason}
                  aria-invalid={adjustReasonError ? true : undefined}
                  onChange={event => updateAdjustForm({ reason: event.target.value })}
                />
                {adjustReasonError && <p className="text-xs text-destructive">{adjustReasonError}</p>}
              </div>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <p className="text-xs text-muted-foreground">
                {adjustmentsLoading ? "调整记录读取中…" : adjustmentsError ? "调整记录读取失败，暂不能提交新的调整。" : "提交前会再次核对对象、月份、金额和结果。"}
              </p>
              <Button type="button" disabled={!adjustReady || !adjustValid} onClick={openAdjustReview}>核对并提交调整</Button>
            </div>
          </fieldset>
        </div>

        <div className="space-y-2 border-t pt-4">
          <DataTable
            title="跨期薪资调整记录"
            rows={adjustPageRows}
            rowKey="id"
            loading={adjustmentsLoading}
            error={adjustmentsError}
            retry={() => setAdjustmentsVersion(value => value + 1)}
            snapshotAvailable={adjustments !== null}
            empty="暂无跨期薪资调整记录"
            emptyDescription="已关账月份确认工资后，可登记跨期补发或扣减。"
            minWidth={900}
            columns={[
              {
                key: "employee", label: "员工", render: row => {
                  const item = adjustRow(row.id)
                  if (!item) return "—"
                  return <div className="min-w-0">
                    <p className="font-medium">{labelFor(item.accountId)}</p>
                    <p className="font-mono text-xs break-all text-muted-foreground">{item.accountId}</p>
                  </div>
                },
              },
              {
                key: "months", label: "原月份 → 结转月份", render: row => {
                  const item = adjustRow(row.id)
                  if (!item) return "—"
                  return <div>
                    <p>{item.originalMonth} → {item.dueMonth}</p>
                  </div>
                },
              },
              {
                key: "kind", label: "类型与来源", render: row => {
                  const item = adjustRow(row.id)
                  if (!item) return "—"
                  return <div>
                    <p>{adjustmentKindLabel(item.kind)}</p>
                    {item.kind === "DEBIT" && <p className="text-xs text-muted-foreground">{deductionSourceLabel(item.deductionSource)}</p>}
                  </div>
                },
              },
              {
                key: "amount_fen", label: "金额", align: "right", headerAlign: "right", render: row => {
                  const item = adjustRow(row.id)
                  return item ? formatSalaryFen(item.amountFen) : "—"
                },
              },
              {
                key: "remaining_fen", label: "剩余待结转", align: "right", headerAlign: "right", render: row => {
                  const item = adjustRow(row.id)
                  return item ? formatSalaryFen(item.remainingFen) : "—"
                },
              },
              {
                key: "reason", label: "原因", render: row => {
                  const item = adjustRow(row.id)
                  return item ? <span className="block max-w-64 whitespace-normal break-words">{item.reason}</span> : "—"
                },
              },
              {
                key: "created_at", label: "登记时间与请求编号", render: row => {
                  const item = adjustRow(row.id)
                  if (!item) return "—"
                  return <div>
                    <p>{formatDateTime(item.createdAt)}</p>
                    <p className="font-mono text-xs break-all text-muted-foreground">{item.requestId}</p>
                  </div>
                },
              },
            ]}
          />
          {adjustments !== null && <Pagination
            page={safeAdjustPage}
            total={adjustments.length}
            pageSize={ADJUST_PAGE_SIZE}
            loading={adjustmentsLoading || working}
            snapshotAvailable={adjustments !== null}
            onChange={setAdjustPage}
          />}
        </div>
      </>}

    {review && <MutationDialog
      title={renderReviewTitle(review)}
      description={renderReviewDescription(review.intent)}
      onClose={() => setReview(null)}
      submitText={renderSubmitText(review.intent, review.retry)}
      disabled={working || !access.configure || (reviewNeedsAck && !review.acknowledged)}
      onSubmit={async () => { await performIntent(review.intent, review.retry) }}
    >
      {intentDetails(review.intent)}
      {reviewNeedsAck && <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          className="mt-1 size-4 shrink-0 accent-primary"
          checked={review.acknowledged}
          onChange={event => setReview(current => current ? { ...current, acknowledged: event.target.checked } : current)}
        />
        <span>{review.intent.operation === "roster"
          ? "已核对本月全部应发人员名单，确认无遗漏。"
          : "已核对月份、名单与确认净额合计，确认关账后不再修改。"}</span>
      </label>}
    </MutationDialog>}
  </section>
}
