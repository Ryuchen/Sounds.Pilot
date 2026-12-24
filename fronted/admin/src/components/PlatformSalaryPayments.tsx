import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import { apiErrorMessage, formatRmbFen, randomUuid } from "@pilot/shared"
import { DataTable, Pagination, Status, type Column } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { formatDateTime } from "@/lib/format"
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
  filterSalaryPayments,
  forgetPendingSalaryWrite,
  isDateValue,
  isMonthValue,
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
  sumFen,
  verifySalaryPaymentReceipt,
  verifySalarySeparationReceipt,
  verifySalarySupplementPaymentReceipt,
  verifySalarySupplementReceipt,
  type PendingSalaryWrite,
  type SalaryEmployeeRow,
  type SalarySupplement,
  type SalarySupplementPayment,
} from "@/lib/platform-salary-payments"

type EmployeeDisplayRow = SalaryEmployeeRow & {
  statusLabel: string
  statusTone: "success" | "warning"
  costText: string
  breakdownText: string
  paidText: string
  remainingText: string
}

type ConfirmState = {
  pending: PendingSalaryWrite
  title: string
  details: Array<[string, string]>
  ackLabel?: string
  ack: boolean
}

const statusLabels: Record<SalaryEmployeeRow["status"], string> = {
  CONFIRMED: "已确认",
  UNCONFIRMED: "未确认",
  MISSING_PLAN: "缺工资方案",
}

const writeKindLabels: Record<PendingSalaryWrite["kind"], string> = {
  "salary-payment": "线下实发登记",
  separation: "离职结清",
  supplement: "迟核补发",
  "supplement-payment": "补发付款",
}

function money(fen: number | null | undefined): string {
  return typeof fen === "number" && Number.isSafeInteger(fen) && fen >= 0
    ? `¥${formatRmbFen(fen)}`
    : "待核对"
}

function isAuthLost(cause: unknown): boolean {
  return cause instanceof PlatformSessionError
    || (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403))
}

async function requestSalary(
  actor: string,
  sessionId: string,
  path: Parameters<typeof platformRequest>[0],
  options?: Parameters<typeof platformRequest>[1],
): Promise<unknown> {
  const current = platformSession()
  if (!current || current.sessionId !== sessionId || current.profile.id !== actor) {
    throw new PlatformSessionError("平台登录已变化，请重新进入。")
  }
  return platformRequest<unknown>(path, options)
}

function useSalaryRead<T>(load: () => Promise<T>, deps: readonly unknown[]) {
  const scopeKey = JSON.stringify(deps)
  const loaderRef = useRef(load)
  loaderRef.current = load
  const sequence = useRef(0)
  const mounted = useRef(true)
  const [state, setState] = useState<{
    scope: string
    data: T | null
    loading: boolean
    error: string
    forbidden: boolean
  }>({ scope: "", data: null, loading: true, error: "", forbidden: false })
  const reload = useCallback(async () => {
    if (!mounted.current) return
    const current = ++sequence.current
    const scope = scopeKey
    setState(old => ({ ...old, scope, data: old.scope === scope ? old.data : null, loading: true, error: "", forbidden: false }))
    try {
      const data = await loaderRef.current()
      if (mounted.current && current === sequence.current) {
        setState({ scope, data, loading: false, error: "", forbidden: false })
      }
    } catch (cause) {
      if (mounted.current && current === sequence.current) {
        const forbidden = isAuthLost(cause)
        setState(old => ({
          scope,
          data: forbidden ? null : old.scope === scope ? old.data : null,
          loading: false,
          error: apiErrorMessage(cause),
          forbidden,
        }))
      }
    }
  }, [scopeKey])
  useEffect(() => {
    mounted.current = true
    void reload()
    return () => {
      mounted.current = false
      sequence.current += 1
    }
  }, [reload])
  const applied = state.scope === scopeKey
  return {
    data: applied ? state.data : null,
    loading: !applied || state.loading,
    error: applied ? state.error : "",
    forbidden: applied && state.forbidden,
    reload,
  }
}

function useRowPage<T>(rows: readonly T[], pageSize = 10) {
  const [page, setPage] = useState(1)
  const pages = Math.max(1, Math.ceil(rows.length / pageSize))
  const current = Math.min(page, pages)
  return {
    rows: rows.slice((current - 1) * pageSize, current * pageSize),
    total: rows.length,
    page: current,
    pageSize,
    setPage,
  }
}

function readPending(key: string): { items: PendingSalaryWrite[]; error: string } {
  try {
    return { items: readPendingSalaryWrites(key), error: "" }
  } catch (cause) {
    return { items: [], error: apiErrorMessage(cause) }
  }
}

export function PlatformSalaryPayments({ profile }: { profile: PlatformProfile }) {
  if (!platformSalaryPaymentsAccess(profile)) return null
  const session = platformSession()
  if (!session || session.profile.id !== profile.id || !platformSalaryPaymentsAccess(session.profile)) return null
  return <SalaryPaymentsWorkspace key={`${profile.id}:${session.sessionId}`} profile={profile} actor={profile.id} sessionId={session.sessionId} />
}

function SalaryPaymentsWorkspace({ profile, actor, sessionId }: { profile: PlatformProfile; actor: string; sessionId: string }) {
  const [month, setMonth] = useState(() => currentSalaryMonth())
  const [readTick, setReadTick] = useState(0)
  const [accountId, setAccountId] = useState("")
  const [denied, setDenied] = useState(false)
  const namesAllowed = profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")

  useEffect(() => {
    const onDenied = () => setDenied(true)
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, onDenied)
    return () => globalThis.removeEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, onDenied)
  }, [])

  const namesRead = useSalaryRead(async () => {
    if (!namesAllowed) return null
    const raw = await requestSalary(actor, sessionId, "accounts" as const)
    return parseSalaryAccountNames(raw)
  }, [actor, sessionId, namesAllowed, readTick])
  const salaryRead = useSalaryRead(async () => {
    const raw = await requestSalary(actor, sessionId, `salaries?month=${encodeURIComponent(month)}` as const)
    return parseSalaryMonth(raw, month)
  }, [actor, sessionId, month, readTick])
  const paymentsRead = useSalaryRead(async () => {
    const raw = await requestSalary(actor, sessionId, "salary-payments" as const)
    return parseSalaryPayments(raw)
  }, [actor, sessionId, readTick])
  const supplementsRead = useSalaryRead(async () => {
    const raw = await requestSalary(actor, sessionId, "salary-supplements" as const)
    return parseSalarySupplements(raw)
  }, [actor, sessionId, readTick])

  const names: Record<string, string> = namesAllowed && namesRead.data ? namesRead.data : {}
  const employees = salaryRead.data ? employeeSalaryRows(salaryRead.data, names) : []
  const paymentsKnown = !!paymentsRead.data && !paymentsRead.error && !paymentsRead.loading
  const payments = paymentsRead.data ?? []
  const supplements = supplementsRead.data ?? []
  const displayRows: EmployeeDisplayRow[] = employees.map(employee => {
    const payment = salaryPaymentState(employee, payments, month, paymentsKnown)
    const plan = employee.plan
    const breakdown = plan
      ? `底薪 ${money(plan.base_fen)} · 绩效 ${money(plan.performance_fen)}`
        + (plan.confirmed ? ` · 调增 ${money(plan.adjustment_increase_fen)} · 调减 ${money(plan.adjustment_deduction_fen)}` : "")
      : "未配置工资方案"
    return {
      ...employee,
      statusLabel: statusLabels[employee.status],
      statusTone: employee.status === "CONFIRMED" ? "success" : "warning",
      costText: employee.status === "CONFIRMED" ? money(employee.netFen) : "待核对",
      breakdownText: breakdown,
      paidText: payment.paidFen === null ? "待核对" : money(payment.paidFen),
      remainingText: payment.remainingFen === null ? "待核对" : money(payment.remainingFen),
    }
  })
  const employeePage = useRowPage(displayRows)
  const selectedEmployee = accountId ? employees.find(employee => employee.accountId === accountId) ?? null : null
  const selectedPayments = accountId ? filterSalaryPayments(payments, accountId, month) : []
  const selectedSupplements = accountId ? supplements.filter(row => row.account_id === accountId) : []
  const forbidden = denied || salaryRead.forbidden || paymentsRead.forbidden || supplementsRead.forbidden
  const forbid = useCallback(() => setDenied(true), [])

  function changeMonth(value: string) {
    if (!isMonthValue(value) || value === month) return
    setMonth(value)
    setAccountId("")
    employeePage.setPage(1)
  }

  if (forbidden) {
    return <section className="min-w-0 space-y-3" aria-label="平台公共员工薪资发放与补发">
      <p role="alert" className="text-sm text-destructive">平台薪资权限已失效，请重新登录或刷新授权。</p>
    </section>
  }

  const columns: Column[] = [
    {
      key: "label",
      label: "员工",
      render: row => <div>
        <p className="font-medium">{String(row.label)}</p>
        {row.nameKnown ? <p className="text-xs break-all text-muted-foreground">{String(row.accountId)}</p> : null}
      </div>,
    },
    {
      key: "status",
      label: "状态",
      render: row => <Status value={String(row.status)} label={String(row.statusLabel)} tone={row.statusTone} />,
    },
    {
      key: "cost",
      label: "确认成本",
      align: "right",
      render: row => <div>
        <p className="tabular-nums">{String(row.costText)}</p>
        <p className="text-xs text-muted-foreground">{String(row.breakdownText)}</p>
      </div>,
    },
    {
      key: "paid",
      label: "线下实发",
      align: "right",
      render: row => <span className="tabular-nums">{String(row.paidText)}</span>,
    },
    {
      key: "remaining",
      label: "应付余款",
      align: "right",
      render: row => <span className="tabular-nums">{String(row.remainingText)}</span>,
    },
    {
      key: "actions",
      label: "操作",
      render: row => <Button type="button" size="sm" variant={String(row.id) === accountId ? "default" : "outline"}
        actionTone="read" onClick={() => setAccountId(String(row.id))}>
        {String(row.id) === accountId ? "当前员工" : "核对发放"}
      </Button>,
    },
  ]

  return <section className="min-w-0 space-y-4" aria-label="平台公共员工薪资发放与补发">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
      <div className="flex items-center gap-2">
        <label htmlFor="platform-salary-month" className="text-sm">月份</label>
        <Input id="platform-salary-month" type="month" className="w-40" value={month}
          onChange={event => changeMonth(event.target.value)} />
        <Button type="button" variant="outline" disabled={salaryRead.loading || paymentsRead.loading || supplementsRead.loading}
          onClick={() => setReadTick(value => value + 1)}>刷新</Button>
      </div>
      {salaryRead.data && <span className="text-xs text-muted-foreground tabular-nums">
        人员名单：{salaryRead.data.roster === null ? "未记录" : `${salaryRead.data.roster.length} 人`}
        {" · "}已确认 {salaryRead.data.results.filter(row => row.confirmed).length} 人
        {" · "}缺工资方案 {salaryRead.data.missing_plans.length} 人
        {" · "}未确认 {salaryRead.data.unconfirmed_accounts.length} 人
      </span>}
    </div>
    {namesAllowed && namesRead.error && <ReadErrorNotice error={namesRead.error} retry={namesRead.reload} hasSnapshot={!!namesRead.data} />}
    {namesAllowed && namesRead.loading && !namesRead.data && <p role="status" className="text-xs text-muted-foreground">正在读取平台人员姓名…</p>}
    <DataTable title={`${month} 平台员工成本快照`}
      rows={employeePage.rows} rowKey="id" columns={columns}
      loading={salaryRead.loading} error={salaryRead.error || undefined} retry={salaryRead.reload}
      snapshotAvailable={!!salaryRead.data}
      empty="该月份暂无平台员工工资方案或名单记录"
      emptyDescription="可切换其他月份查看。" />
    {employeePage.total > employeePage.pageSize && <Pagination page={employeePage.page} total={employeePage.total}
      pageSize={employeePage.pageSize} loading={salaryRead.loading}
      snapshotAvailable={!!salaryRead.data} onChange={employeePage.setPage} />}
    {selectedEmployee && <EmployeeSalaryPanel key={`${actor}:${sessionId}:${month}:${selectedEmployee.accountId}`}
      actor={actor} sessionId={sessionId} month={month} revision={readTick}
      employee={selectedEmployee} onClose={() => setAccountId("")} onForbidden={forbid}
      payments={selectedPayments} paymentsLoading={paymentsRead.loading} paymentsError={paymentsRead.error}
      paymentsSnapshot={!!paymentsRead.data} paymentsKnown={paymentsKnown} onReloadPayments={paymentsRead.reload}
      supplements={selectedSupplements} supplementsLoading={supplementsRead.loading} supplementsError={supplementsRead.error}
      supplementsSnapshot={!!supplementsRead.data} supplementsReady={!!supplementsRead.data && !supplementsRead.error && !supplementsRead.loading}
      onReloadSupplements={supplementsRead.reload} />}
  </section>
}

function EmployeeSalaryPanel({
  actor,
  sessionId,
  month,
  revision,
  employee,
  onClose,
  onForbidden,
  payments,
  paymentsLoading,
  paymentsError,
  paymentsSnapshot,
  paymentsKnown,
  onReloadPayments,
  supplements,
  supplementsLoading,
  supplementsError,
  supplementsSnapshot,
  supplementsReady,
  onReloadSupplements,
}: {
  actor: string
  sessionId: string
  month: string
  revision: number
  employee: SalaryEmployeeRow
  onClose: () => void
  onForbidden: () => void
  payments: ReturnType<typeof filterSalaryPayments>
  paymentsLoading: boolean
  paymentsError: string
  paymentsSnapshot: boolean
  paymentsKnown: boolean
  onReloadPayments: () => void
  supplements: SalarySupplement[]
  supplementsLoading: boolean
  supplementsError: string
  supplementsSnapshot: boolean
  supplementsReady: boolean
  onReloadSupplements: () => void
}) {
  const todayValue = salaryToday()
  const pendingKey = salaryPendingKey(actor, sessionId, employee.accountId, month)
  const [pendingState, setPendingState] = useState(() => readPending(pendingKey))
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const mounted = useRef(true)
  const [notice, setNotice] = useState("")
  const [pendingAlert, setPendingAlert] = useState("")
  const [actionError, setActionError] = useState<{ kind: PendingSalaryWrite["kind"]; message: string } | null>(null)
  const [confirm, setConfirm] = useState<ConfirmState | null>(null)
  const [selectedSupplementId, setSelectedSupplementId] = useState("")

  const [salaryAmount, setSalaryAmount] = useState("")
  const [salaryPaidOn, setSalaryPaidOn] = useState("")
  const [salaryReference, setSalaryReference] = useState("")
  const [separationEndedOn, setSeparationEndedOn] = useState("")
  const [separationReason, setSeparationReason] = useState("")
  const [separationConfirmed, setSeparationConfirmed] = useState(false)
  const [supplementOriginalMonth, setSupplementOriginalMonth] = useState("")
  const [supplementBasis, setSupplementBasis] = useState("")
  const [supplementReason, setSupplementReason] = useState("")
  const [supplementAmount, setSupplementAmount] = useState("")
  const [supplementPaidAmount, setSupplementPaidAmount] = useState("")
  const [supplementPaidOn, setSupplementPaidOn] = useState("")
  const [supplementReference, setSupplementReference] = useState("")

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const separationRead = useSalaryRead(async () => {
    const raw = await requestSalary(actor, sessionId, `salaries/${encodeURIComponent(employee.accountId)}/separation` as const)
    return parseSalarySeparation(raw)
  }, [actor, sessionId, employee.accountId, revision])

  const selectedSupplement = selectedSupplementId
    ? supplements.find(row => row.id === selectedSupplementId) ?? null
    : null
  const supplementPaymentsRead = useSalaryRead(async () => {
    if (!selectedSupplementId) return null
    const raw = await requestSalary(actor, sessionId, `salary-supplements/${encodeURIComponent(selectedSupplementId)}/payments` as const)
    return parseSalarySupplementPayments(raw, selectedSupplementId)
  }, [actor, sessionId, selectedSupplementId, revision])

  useEffect(() => {
    if (separationRead.forbidden || supplementPaymentsRead.forbidden) onForbidden()
  }, [separationRead.forbidden, supplementPaymentsRead.forbidden, onForbidden])

  const separation = separationRead.data
  const separated = separation?.separated === true
  const blockers = separationBlockers(separation)
  const paymentState = salaryPaymentState(employee, payments, month, paymentsKnown)
  const pendingError = pendingState.error
  const salaryPending = pendingState.items.some(item => item.kind === "salary-payment")
  const separationPending = pendingState.items.some(item => item.kind === "separation")
  const supplementPending = pendingState.items.some(item => item.kind === "supplement")
  const supplementPaymentPending = (supplementId: string) =>
    pendingState.items.some(item => item.kind === "supplement-payment" && item.supplementId === supplementId)

  const paymentPage = useRowPage(payments)
  const supplementPage = useRowPage(supplements)
  const supplementPayments: SalarySupplementPayment[] = supplementPaymentsRead.data ?? []

  const salaryAmountFen = parsePositiveYuanToFen(salaryAmount)
  const salaryAmountError = salaryAmount.trim() !== ""
    && (salaryAmountFen === null || (paymentState.remainingFen !== null && salaryAmountFen > paymentState.remainingFen))
  const salaryDateValid = isDateValue(salaryPaidOn) && salaryPaidOn <= todayValue
  const salaryReferenceValid = salaryReference.trim().length > 0 && salaryReference.trim().length <= 200
  const salaryLocked = busy || !!pendingError || salaryPending || !paymentsKnown || paymentState.remainingFen === null
    || separationRead.loading || !!separationRead.error || !separation || separated
  const salaryCanOpen = !salaryLocked && !salaryAmountError && salaryAmountFen !== null && salaryDateValid && salaryReferenceValid
  const showSalaryForm = employee.status === "CONFIRMED" && !separated && paymentState.status !== "PAID" && paymentState.status !== "OVERPAID"

  const supplementAmountFen = parsePositiveYuanToFen(supplementAmount)
  const supplementMonthValid = supplementOriginalMonth.trim() === "" || isMonthValue(supplementOriginalMonth.trim())
  const supplementBasisValid = supplementBasis.trim().length > 0 && supplementBasis.trim().length <= 200
  const supplementReasonValid = supplementReason.trim().length > 0 && supplementReason.trim().length <= 500
  const supplementLocked = busy || !!pendingError || supplementPending || separationRead.loading
    || !!separationRead.error || !separated || !supplementsReady
  const supplementCanOpen = !supplementLocked && supplementAmountFen !== null && supplementMonthValid
    && supplementBasisValid && supplementReasonValid

  const supplementPaidAmountFen = parsePositiveYuanToFen(supplementPaidAmount)
  const selectedSupplementUnpaid = selectedSupplement?.unpaid_fen ?? null
  const supplementPaidAmountError = supplementPaidAmount.trim() !== "" && (supplementPaidAmountFen === null
    || (selectedSupplementUnpaid !== null && supplementPaidAmountFen > selectedSupplementUnpaid))
  const supplementPaidDateValid = isDateValue(supplementPaidOn) && supplementPaidOn <= todayValue
  const supplementReferenceValid = supplementReference.trim().length > 0 && supplementReference.trim().length <= 200
  const supplementPaymentsReady = !!supplementPaymentsRead.data && !supplementPaymentsRead.error && !supplementPaymentsRead.loading
  const supplementPaymentLocked = busy || !!pendingError || !selectedSupplement || !supplementPaymentsReady
    || !supplementsReady || supplementPaymentPending(selectedSupplement?.id ?? "")
    || selectedSupplementUnpaid === null || selectedSupplementUnpaid <= 0
  const supplementPaymentCanOpen = !supplementPaymentLocked && !supplementPaidAmountError
    && supplementPaidAmountFen !== null && supplementPaidDateValid && supplementReferenceValid

  function resetForm(kind: PendingSalaryWrite["kind"]) {
    if (kind === "salary-payment") {
      setSalaryAmount("")
      setSalaryPaidOn("")
      setSalaryReference("")
    } else if (kind === "separation") {
      setSeparationEndedOn("")
      setSeparationReason("")
      setSeparationConfirmed(false)
    } else if (kind === "supplement") {
      setSupplementOriginalMonth("")
      setSupplementBasis("")
      setSupplementReason("")
      setSupplementAmount("")
    } else {
      setSupplementPaidAmount("")
      setSupplementPaidOn("")
      setSupplementReference("")
    }
  }

  function reloadForKind(kind: PendingSalaryWrite["kind"]) {
    if (kind === "salary-payment") onReloadPayments()
    else onReloadSupplements()
    if (!mounted.current) return
    if (kind === "salary-payment" || kind === "separation" || kind === "supplement") void separationRead.reload()
    else if (selectedSupplementId) void supplementPaymentsRead.reload()
  }

  function reloadRecords() {
    onReloadPayments()
    onReloadSupplements()
    void separationRead.reload()
    if (selectedSupplementId) void supplementPaymentsRead.reload()
    setNotice("已重新读取付款、补发与结清记录，请先核对原请求是否已有结果。")
  }

  async function performWrite(item: PendingSalaryWrite): Promise<string> {
    if (item.kind === "salary-payment") {
      const raw = await requestSalary(actor, sessionId, "salary-payments" as const, { method: "POST", data: item.payload })
      const row = verifySalaryPaymentReceipt(item.payload, raw)
      return `已登记线下实发 ${money(row.amount_fen)}（凭证 ${row.reference}，付款日期 ${row.paid_on}）。`
    }
    if (item.kind === "separation") {
      const raw = await requestSalary(actor, sessionId, `salaries/${encodeURIComponent(item.accountId)}/separation` as const, { method: "POST", data: item.payload })
      const row = verifySalarySeparationReceipt(raw)
      return `已登记离职结清，结清编号 ${row.id}。`
    }
    if (item.kind === "supplement") {
      const raw = await requestSalary(actor, sessionId, "salary-supplements" as const, { method: "POST", data: item.payload })
      const row = verifySalarySupplementReceipt(item.payload, raw)
      return `补发已登记，计入 ${row.recognition_month}，金额 ${money(row.amount_fen)}，待付 ${money(row.unpaid_fen)}。`
    }
    const raw = await requestSalary(actor, sessionId, `salary-supplements/${encodeURIComponent(item.supplementId)}/payments` as const, { method: "POST", data: item.payload })
    const row = verifySalarySupplementPaymentReceipt(item.supplementId, item.payload, raw)
    return `已登记补发付款 ${money(row.amount_fen)}（凭证 ${row.reference}，付款日期 ${row.paid_on}）。`
  }

  async function sendWrite(item: PendingSalaryWrite, retry: boolean) {
    if (working.current) return
    if (pendingError) {
      setActionError({ kind: item.kind, message: pendingError })
      return
    }
    const current = platformSession()
    if (!current || current.sessionId !== sessionId || current.profile.id !== actor) {
      onForbidden()
      return
    }
    working.current = true
    if (mounted.current) {
      setBusy(true)
      setPendingAlert("")
      setNotice("")
      setActionError(null)
    }
    if (!retry) {
      try {
        const next = rememberPendingSalaryWrite(pendingKey, item)
        if (mounted.current) setPendingState({ items: next, error: "" })
      } catch (cause) {
        if (mounted.current) {
          setBusy(false)
          setConfirm(null)
          setActionError({ kind: item.kind, message: apiErrorMessage(cause) })
        }
        working.current = false
        return
      }
    }
    try {
      const message = await performWrite(item)
      let cleared = true
      let nextItems = pendingState.items
      try {
        nextItems = forgetPendingSalaryWrite(pendingKey, item.requestId)
      } catch {
        cleared = false
      }
      if (mounted.current) {
        if (cleared) setPendingState({ items: nextItems, error: "" })
        setConfirm(null)
        setNotice(`${message}${cleared ? "" : " 本机待核对记录未能清除，请核对原请求。"}`)
        resetForm(item.kind)
      }
      reloadForKind(item.kind)
    } catch (cause) {
      const unknown = cause instanceof SalaryReceiptError || platformMutationResultUnknown(cause)
      if (mounted.current) {
        if (isAuthLost(cause)) onForbidden()
        setConfirm(null)
        if (unknown) {
          setPendingAlert(`操作结果尚未确认，已保留原请求编号 ${item.requestId}。请先核对相关记录，或使用原请求重试；勿新建编号重放。`)
          reloadForKind(item.kind)
        } else if (retry) {
          setPendingAlert(`原请求仍待核对：${apiErrorMessage(cause)} 原请求编号 ${item.requestId} 已保留，请核对记录后使用原请求重试。`)
        } else {
          try {
            const next = forgetPendingSalaryWrite(pendingKey, item.requestId)
            setPendingState({ items: next, error: "" })
          } catch {
            setPendingState(old => ({ ...old, error: "本机待核对记录未能清除，请核对原记录。" }))
          }
          setActionError({ kind: item.kind, message: apiErrorMessage(cause) })
          reloadForKind(item.kind)
        }
      } else if (!unknown && !retry) {
        try { forgetPendingSalaryWrite(pendingKey, item.requestId) } catch { /* 由原记录页面核对 */ }
      }
    } finally {
      working.current = false
      if (mounted.current) setBusy(false)
    }
  }

  function openSalaryConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!salaryCanOpen) return
    setActionError(null)
    try {
      if (salaryAmountFen === null || paymentState.remainingFen === null) throw new Error("应付余款尚未确定，暂不能登记。")
      if (salaryAmountFen > paymentState.remainingFen) throw new Error("本次实发金额超过该月应付余款。")
      const payload = buildSalaryPaymentPayload({
        requestId: randomUuid(), accountId: employee.accountId, month,
        amountFen: salaryAmountFen, reference: salaryReference, paidOn: salaryPaidOn,
        today: todayValue, paymentConfirmed: true,
      })
      const pending = createPendingSalaryPayment(actor, sessionId, employee.label, payload)
      setConfirm({
        pending,
        title: "确认登记线下实发",
        details: [
          ["对象", employee.nameKnown ? `${employee.label}（${employee.accountId}）` : employee.accountId],
          ["月份", month],
          ["金额", money(payload.amount_fen)],
          ["凭证编号", payload.reference],
          ["付款日期", payload.paid_on],
          ["结果", "仅登记线下实际付款，不发起转账；登记后计入该员工该月线下实发，应付余款按服务端记录重算。"],
        ],
        ackLabel: "已核对线下实际付款凭证、对象、月份和金额，确认仅登记实际付款。",
        ack: false,
      })
    } catch (cause) {
      setActionError({ kind: "salary-payment", message: apiErrorMessage(cause) })
    }
  }

  function openSeparationConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || pendingError || separationPending || separationRead.loading || !!separationRead.error
        || !separation || separated || blockers.length || !separationEndedOn || !separationReason.trim() || !separationConfirmed) return
    setActionError(null)
    try {
      const payload = buildSalarySeparationPayload({
        requestId: randomUuid(), endedOn: separationEndedOn, reason: separationReason,
        today: todayValue, scopeConfirmed: separationConfirmed,
      })
      const writeOffTotal = sumFen(separation.refund_commission_debts.map(item => item.remaining_fen))
      if (writeOffTotal === null) throw new Error("退款提成核销金额待核对，暂不能登记结清。")
      const pending = createPendingSalarySeparation(actor, sessionId, employee.accountId, employee.label, month, payload)
      const writeOff = separation.refund_commission_debts.length
        ? separation.refund_commission_debts.map(item => `${money(item.remaining_fen)}（${item.id}）`).join("；")
        : "无"
      setConfirm({
        pending,
        title: "确认登记离职结清",
        details: [
          ["对象", employee.nameKnown ? `${employee.label}（${employee.accountId}）` : employee.accountId],
          ["月份", `全部工资月份（截至离职日期 ${payload.ended_on}）`],
          ["金额", `未付工资：无；核销退款提成：${money(writeOffTotal)}`],
          ["核销明细", writeOff],
          ["离职日期", payload.ended_on],
          ["原因", payload.reason],
          ["结果", "登记离职结清；该账号后续不能再新增工资付款、方案或调整，未追回的退款提成按上方金额核销，原记录保留。"],
        ],
        ack: true,
      })
    } catch (cause) {
      setActionError({ kind: "separation", message: apiErrorMessage(cause) })
    }
  }

  function openSupplementConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!supplementCanOpen || supplementAmountFen === null) return
    setActionError(null)
    try {
      const payload = buildSalarySupplementPayload({
        requestId: randomUuid(), accountId: employee.accountId,
        originalMonth: supplementOriginalMonth, basisReference: supplementBasis,
        reason: supplementReason, amountFen: supplementAmountFen,
      })
      const pending = createPendingSalarySupplement(actor, sessionId, employee.accountId, employee.label, month, payload)
      setConfirm({
        pending,
        title: "确认登记迟核补发",
        details: [
          ["对象", employee.nameKnown ? `${employee.label}（${employee.accountId}）` : employee.accountId],
          ["月份", payload.original_month ? `原工资月份 ${payload.original_month}；计入月份以服务端回执为准` : "未关联原工资月份；计入月份以服务端回执为准"],
          ["金额", money(payload.amount_fen)],
          ["补发依据", payload.basis_reference],
          ["补发原因", payload.reason],
          ["结果", "登记离职后的迟核补发成本，由服务端计入当月或下一未封账月份；本登记不视为已付款。"],
        ],
        ack: true,
      })
    } catch (cause) {
      setActionError({ kind: "supplement", message: apiErrorMessage(cause) })
    }
  }

  function openSupplementPaymentConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!supplementPaymentCanOpen || !selectedSupplement || supplementPaidAmountFen === null) return
    if (selectedSupplementUnpaid === null || supplementPaidAmountFen > selectedSupplementUnpaid) {
      setActionError({ kind: "supplement-payment", message: "本次补发付款金额超过待付余款。" })
      return
    }
    setActionError(null)
    try {
      const payload = buildSalarySupplementPaymentPayload({
        requestId: randomUuid(), amountFen: supplementPaidAmountFen, reference: supplementReference,
        paidOn: supplementPaidOn, today: todayValue, paymentConfirmed: true,
      })
      const pending = createPendingSalarySupplementPayment(
        actor, sessionId, employee.accountId, employee.label, month, selectedSupplement.id, payload,
      )
      setConfirm({
        pending,
        title: "确认登记补发付款",
        details: [
          ["对象", `${employee.nameKnown ? `${employee.label}（${employee.accountId}）` : employee.accountId} · 补发 ${selectedSupplement.id}`],
          ["月份", `原工资月 ${selectedSupplement.original_month ?? "未关联"} · 计入 ${selectedSupplement.recognition_month}`],
          ["金额", money(payload.amount_fen)],
          ["凭证编号", payload.reference],
          ["付款日期", payload.paid_on],
          ["结果", "仅登记线下实际补发付款，不发起转账；登记后计入该笔补发的已付金额并重算待付余款。"],
        ],
        ackLabel: "已核对线下实际付款凭证、补发对象、金额和日期，确认仅登记实际付款。",
        ack: false,
      })
    } catch (cause) {
      setActionError({ kind: "supplement-payment", message: apiErrorMessage(cause) })
    }
  }

  function toggleSupplement(id: string) {
    setSelectedSupplementId(current => current === id ? "" : id)
    setSupplementPaidAmount("")
    setSupplementPaidOn("")
    setSupplementReference("")
    if (actionError?.kind === "supplement-payment") setActionError(null)
  }

  if (separationRead.forbidden || supplementPaymentsRead.forbidden) {
    return <section className="min-w-0 space-y-3" aria-label="平台员工薪资办理">
      <p role="alert" className="text-sm text-destructive">平台薪资权限已失效，请重新登录或刷新授权。</p>
    </section>
  }

  const paymentColumns: Column[] = [
    { key: "paid_on", label: "付款日期", render: row => <span className="tabular-nums">{String(row.paid_on)}</span> },
    { key: "amount_fen", label: "金额", render: row => <span className="tabular-nums">{money(typeof row.amount_fen === "number" ? row.amount_fen : null)}</span> },
    { key: "reference", label: "付款凭证", render: row => <span className="break-all">{String(row.reference)}</span> },
    { key: "request_id", label: "原请求编号", render: row => <span className="text-xs break-all text-muted-foreground">{String(row.request_id)}</span> },
  ]
  const supplementColumns: Column[] = [
    { key: "original_month", label: "原工资月", render: row => <span className="tabular-nums">{row.original_month ? String(row.original_month) : "—"}</span> },
    { key: "basis_reference", label: "补发依据", render: row => <span className="break-all">{String(row.basis_reference)}</span> },
    { key: "reason", label: "补发原因", render: row => <span className="break-all">{String(row.reason)}</span> },
    { key: "amount_fen", label: "补发金额", render: row => <span className="tabular-nums">{money(typeof row.amount_fen === "number" ? row.amount_fen : null)}</span> },
    { key: "recognition_month", label: "计入月份", render: row => <span className="tabular-nums">{String(row.recognition_month)}</span> },
    { key: "paid", label: "已登记 / 待付", render: row => <span className="tabular-nums">{money(typeof row.paid_fen === "number" ? row.paid_fen : null)} / {money(typeof row.unpaid_fen === "number" ? row.unpaid_fen : null)}</span> },
    { key: "created_at", label: "创建时间", render: row => <span className="tabular-nums">{formatDateTime(String(row.created_at))}</span> },
    { key: "actions", label: "操作", render: row => <Button type="button" size="sm" variant="outline" actionTone="read"
      aria-expanded={String(row.id) === selectedSupplementId}
      disabled={busy} onClick={() => toggleSupplement(String(row.id))}>
      {String(row.id) === selectedSupplementId ? "收起付款" : "查付款"}
    </Button> },
  ]
  const supplementPaymentColumns: Column[] = [
    { key: "paid_on", label: "付款日期", render: row => <span className="tabular-nums">{String(row.paid_on)}</span> },
    { key: "amount_fen", label: "金额", render: row => <span className="tabular-nums">{money(typeof row.amount_fen === "number" ? row.amount_fen : null)}</span> },
    { key: "reference", label: "付款凭证", render: row => <span className="break-all">{String(row.reference)}</span> },
    { key: "request_id", label: "原请求编号", render: row => <span className="text-xs break-all text-muted-foreground">{String(row.request_id)}</span> },
  ]

  return <div className="space-y-4 border-t pt-4">
    <div className="flex items-start justify-between gap-3">
      <div>
        <h3 className="font-medium">员工：{employee.label}</h3>
        <p className="text-xs break-all text-muted-foreground">账号 {employee.accountId} · 月份 {month}</p>
      </div>
      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={onClose}>收起</Button>
    </div>
    {notice && <p role="status" className="text-sm">{notice}</p>}
    {pendingAlert && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 p-3 text-sm">{pendingAlert}</p>}
    {pendingError && <p role="alert" className="text-sm text-destructive">{pendingError}</p>}
    {!!pendingState.items.length && <section className="space-y-2" aria-label="待核对的原请求">
      <h4 className="text-sm font-medium">待核对的原请求</h4>
      <ul className="divide-y rounded-md border">
        {pendingState.items.map(item => <li key={item.requestId} className="flex flex-wrap items-center justify-between gap-2 p-3 text-sm">
          <div className="min-w-0">
            <p className="break-words">{writeKindLabels[item.kind]}：{item.summary}</p>
            <p className="text-xs break-all text-muted-foreground">原请求编号 {item.requestId}</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button type="button" size="sm" variant="outline" disabled={busy || !!pendingError}
              onClick={() => void sendWrite(item, true)}>使用原请求重试</Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={reloadRecords}>查询记录</Button>
          </div>
        </li>)}
      </ul>
    </section>}
    <section className="space-y-2" aria-label="确认成本">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-medium">确认成本</h4>
        <Status value={employee.status} label={statusLabels[employee.status]}
          tone={employee.status === "CONFIRMED" ? "success" : "warning"} />
      </div>
      {employee.plan === null
        ? <p className="text-sm text-muted-foreground">该员工本月尚无工资方案，确认成本与应付余款待核对。</p>
        : <dl className="grid grid-cols-6 gap-3 text-sm">
          <div><dt className="text-xs text-muted-foreground">{employee.plan.confirmed ? "底薪" : "方案底薪"}</dt><dd className="tabular-nums">{money(employee.plan.base_fen)}</dd></div>
          <div><dt className="text-xs text-muted-foreground">{employee.plan.confirmed ? "绩效" : "方案绩效"}</dt><dd className="tabular-nums">{money(employee.plan.performance_fen)}</dd></div>
          <div><dt className="text-xs text-muted-foreground">调整增加</dt><dd className="tabular-nums">{employee.plan.confirmed ? money(employee.plan.adjustment_increase_fen) : "待核对"}</dd></div>
          <div><dt className="text-xs text-muted-foreground">调整扣减</dt><dd className="tabular-nums">{employee.plan.confirmed ? money(employee.plan.adjustment_deduction_fen) : "待核对"}</dd></div>
          <div><dt className="text-xs text-muted-foreground">确认净额</dt><dd className="font-medium tabular-nums">{employee.plan.confirmed ? money(employee.plan.net_fen) : "待确认"}</dd></div>
          <div><dt className="text-xs text-muted-foreground">确认时间</dt><dd className="tabular-nums">{employee.plan.confirmed_at ? formatDateTime(employee.plan.confirmed_at) : "—"}</dd></div>
        </dl>}
      {employee.status === "UNCONFIRMED" && <p className="text-xs text-muted-foreground">该月工资尚未确认，以上方案金额不计作确认成本或应付余款。</p>}
    </section>
    <section className="space-y-3" aria-label="线下实发">
      <div className="grid grid-cols-3 gap-3 text-sm">
        <div><p className="text-xs text-muted-foreground">确认成本</p><p className="font-medium tabular-nums">{employee.status === "CONFIRMED" ? money(employee.netFen) : "待核对"}</p></div>
        <div><p className="text-xs text-muted-foreground">已登记线下实发</p><p className="font-medium tabular-nums">{paymentState.paidFen === null ? "待核对" : money(paymentState.paidFen)}</p></div>
        <div><p className="text-xs text-muted-foreground">应付余款</p><p className="font-medium tabular-nums">{paymentState.remainingFen === null ? "待核对" : money(paymentState.remainingFen)}</p></div>
      </div>
      {paymentState.status === "OVERPAID" && <p role="alert" className="text-sm text-destructive">付款记录超过确认成本，待核对；暂不能新增付款登记。</p>}
      <DataTable title="线下实发记录" rows={paymentPage.rows} rowKey="id" columns={paymentColumns}
        loading={paymentsLoading} error={paymentsError || undefined} retry={onReloadPayments}
        snapshotAvailable={paymentsSnapshot}
        toolbar={<Button type="button" size="sm" variant="outline" disabled={busy || paymentsLoading}
          onClick={onReloadPayments}>查询付款</Button>}
        empty="该员工本月暂无线下付款登记" emptyDescription="仅登记实际线下付款凭据。" />
      {paymentPage.total > paymentPage.pageSize && <Pagination page={paymentPage.page} total={paymentPage.total}
        pageSize={paymentPage.pageSize} loading={paymentsLoading} snapshotAvailable={paymentsSnapshot}
        onChange={paymentPage.setPage} />}
      {actionError?.kind === "salary-payment" && <p role="alert" className="text-sm text-destructive">{actionError.message}</p>}
      {showSalaryForm ? <form className="space-y-3" onSubmit={openSalaryConfirm}>
        <h5 className="text-sm font-medium">登记线下实发</h5>
        <fieldset disabled={salaryLocked} className="grid grid-cols-4 items-end gap-3 disabled:opacity-60">
          <label htmlFor="salary-payment-amount" className="text-sm">本次实发金额（元）
            <Input id="salary-payment-amount" inputMode="decimal" className="mt-1 tabular-nums" value={salaryAmount}
              aria-invalid={salaryAmountError} onChange={event => setSalaryAmount(event.target.value)} />
          </label>
          <label htmlFor="salary-payment-date" className="text-sm">付款日期
            <Input id="salary-payment-date" type="date" max={todayValue} className="mt-1" value={salaryPaidOn}
              onChange={event => setSalaryPaidOn(event.target.value)} />
          </label>
          <label htmlFor="salary-payment-reference" className="text-sm">付款凭证编号
            <Input id="salary-payment-reference" maxLength={200} className="mt-1" value={salaryReference}
              onChange={event => setSalaryReference(event.target.value)} />
          </label>
          <Button type="submit" disabled={!salaryCanOpen || busy}>核对并登记实发</Button>
        </fieldset>
        {salaryAmountError && <p role="alert" className="text-xs text-destructive">
          {paymentState.remainingFen !== null && salaryAmountFen !== null && salaryAmountFen > paymentState.remainingFen
            ? "本次实发金额超过该月应付余款。" : "请输入大于零的人民币金额，最多两位小数。"}
        </p>}
        {salaryPending && <p className="text-xs text-muted-foreground">该月已有待核对的原付款请求，请先核对或使用原请求重试。</p>}
        {!paymentsKnown && !salaryPending && <p className="text-xs text-muted-foreground">
          {paymentsError ? "付款记录读取失败，暂不能登记；请先重试读取。" : "付款记录尚未读取，暂不能登记。"}
        </p>}
        {!separation && !salaryPending && <p className="text-xs text-muted-foreground">离职结清状态尚未读取，暂不能登记付款。</p>}
      </form> : employee.status === "CONFIRMED" && paymentState.status === "PAID"
        ? <p className="text-sm text-muted-foreground">该月确认成本已登记全额线下实发。</p>
        : employee.status === "CONFIRMED" && !separated && paymentState.status !== "OVERPAID"
          ? <p className="text-sm text-muted-foreground">付款记录尚未读取，暂不能登记。</p>
          : separated && <p className="text-sm text-muted-foreground">该员工已离职结清，不能新增工资付款登记。</p>}
    </section>
    <section className="space-y-3" aria-label="离职结清">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-medium">离职结清</h4>
        <Button type="button" size="sm" variant="outline" disabled={busy || separationRead.loading}
          onClick={() => void separationRead.reload()}>查询结清</Button>
      </div>
      {separationRead.loading && !separation && <p role="status" className="text-sm text-muted-foreground">正在核对离职结清状态…</p>}
      {separationRead.error && <ReadErrorNotice error={separationRead.error} retry={separationRead.reload} hasSnapshot={!!separation} />}
      {separation && <>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <Status value={separation.separated ? "COMPLETED" : "PENDING"} label={separation.separated ? "已离职结清" : "未结清"}
            tone={separation.separated ? "success" : "warning"} />
          <span>账号{separation.account_disabled ? "已停用" : "未停用"}</span>
          <span>{separation.has_salary_evidence ? "有已确认工资记录" : "尚无已确认工资记录"}</span>
        </div>
        {separation.missing_periods.length > 0 && <p role="alert" className="text-sm">缺少已确认并关账月份：{separation.missing_periods.join("、")}。</p>}
        {separation.unpaid_salaries.length > 0 && <DataTable title="未付工资" rows={separation.unpaid_salaries} rowKey="month"
          snapshotAvailable={!!separation} columns={[
            { key: "month", label: "月份", render: row => <span className="tabular-nums">{String(row.month)}</span> },
            { key: "net_fen", label: "确认成本", render: row => <span className="tabular-nums">{money(typeof row.net_fen === "number" ? row.net_fen : null)}</span> },
            { key: "paid_fen", label: "已登记线下实发", render: row => <span className="tabular-nums">{money(typeof row.paid_fen === "number" ? row.paid_fen : null)}</span> },
            { key: "unpaid_fen", label: "应付余款", render: row => <span className="tabular-nums">{money(typeof row.unpaid_fen === "number" ? row.unpaid_fen : null)}</span> },
          ]} />}
        {separation.refund_commission_debts.length > 0 && <div className="space-y-1 text-sm">
          <p className="font-medium">结清时核销的退款提成欠款</p>
          <ul className="space-y-1">{separation.refund_commission_debts.map(item => <li key={item.id} className="flex flex-wrap justify-between gap-2">
            <span className="break-all text-xs text-muted-foreground">调整 {item.id} · {item.source}</span>
            <span className="tabular-nums">{money(item.remaining_fen)}</span>
          </li>)}</ul>
        </div>}
        {separation.other_outstanding_adjustments.length > 0 && <div className="space-y-1 text-sm">
          <p className="font-medium">其他未核销调整</p>
          <ul className="space-y-1">{separation.other_outstanding_adjustments.map(item => <li key={item.id} className="flex flex-wrap justify-between gap-2">
            <span className="break-all text-xs text-muted-foreground">调整 {item.id} · {item.source || item.kind}</span>
            <span className="tabular-nums">{money(item.remaining_fen)}</span>
          </li>)}</ul>
        </div>}
        {!separation.separated && blockers.length > 0 && <div role="alert" className="space-y-1 text-sm">
          <p className="font-medium">暂不能登记离职结清：</p>
          <ul className="list-disc pl-5">{blockers.map(blocker => <li key={blocker}>{blocker}</li>)}</ul>
        </div>}
        {actionError?.kind === "separation" && <p role="alert" className="text-sm text-destructive">{actionError.message}</p>}
        {!separation.separated && blockers.length === 0 && <form className="space-y-3" onSubmit={openSeparationConfirm}>
          <h5 className="text-sm font-medium">登记离职结清</h5>
          <fieldset disabled={busy || !!pendingError || separationPending || separationRead.loading || !!separationRead.error}
            className="grid grid-cols-4 items-end gap-3 disabled:opacity-60">
            <label htmlFor="salary-separation-date" className="text-sm">离职日期
              <Input id="salary-separation-date" type="date" max={todayValue} className="mt-1" value={separationEndedOn}
                onChange={event => setSeparationEndedOn(event.target.value)} />
            </label>
            <label htmlFor="salary-separation-reason" className="col-span-2 text-sm">结清原因
              <Textarea id="salary-separation-reason" maxLength={500} className="mt-1" value={separationReason}
                onChange={event => setSeparationReason(event.target.value)} />
            </label>
            <div className="flex flex-col gap-2">
              <label className="flex items-start gap-2 text-xs">
                <input type="checkbox" className="mt-0.5 size-4 accent-primary" checked={separationConfirmed}
                  onChange={event => setSeparationConfirmed(event.target.checked)} />
                <span>已核对全部月份工资、调整与未付余额</span>
              </label>
              <Button type="submit" disabled={busy || !separationEndedOn || !separationReason.trim() || !separationConfirmed}>核对并登记结清</Button>
            </div>
          </fieldset>
        </form>}
        {!separation.separated && blockers.length === 0 && separationPending && <p className="text-xs text-muted-foreground">该员工已有待核对的结清原请求，请先核对或使用原请求重试。</p>}
        {separation.separated && <p className="text-sm text-muted-foreground">该员工已完成离职结清，原工资与付款记录保留。</p>}
      </>}
    </section>
    <section className="space-y-3" aria-label="迟核补发">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-medium">迟核补发</h4>
        <Button type="button" size="sm" variant="outline" disabled={busy || supplementsLoading}
          onClick={onReloadSupplements}>刷新补发记录</Button>
      </div>
      <DataTable title="补发记录" rows={supplementPage.rows} rowKey="id" columns={supplementColumns}
        loading={supplementsLoading} error={supplementsError || undefined} retry={onReloadSupplements}
        snapshotAvailable={supplementsSnapshot}
        empty="该员工暂无迟核补发记录" emptyDescription="离职结清后可按实际依据登记迟核补发。" />
      {supplementPage.total > supplementPage.pageSize && <Pagination page={supplementPage.page} total={supplementPage.total}
        pageSize={supplementPage.pageSize} loading={supplementsLoading} snapshotAvailable={supplementsSnapshot}
        onChange={supplementPage.setPage} />}
      {actionError?.kind === "supplement" && <p role="alert" className="text-sm text-destructive">{actionError.message}</p>}
      {separated ? <form className="space-y-3" onSubmit={openSupplementConfirm}>
        <h5 className="text-sm font-medium">登记迟核补发</h5>
        <fieldset disabled={supplementLocked} className="grid grid-cols-5 items-end gap-3 disabled:opacity-60">
          <label htmlFor="salary-supplement-month" className="text-sm">原工资月份（可选）
            <Input id="salary-supplement-month" type="month" className="mt-1" value={supplementOriginalMonth}
              aria-invalid={!supplementMonthValid} onChange={event => setSupplementOriginalMonth(event.target.value)} />
          </label>
          <label htmlFor="salary-supplement-basis" className="text-sm">补发依据
            <Input id="salary-supplement-basis" maxLength={200} className="mt-1" value={supplementBasis}
              onChange={event => setSupplementBasis(event.target.value)} />
          </label>
          <label htmlFor="salary-supplement-reason" className="text-sm">补发原因
            <Input id="salary-supplement-reason" maxLength={500} className="mt-1" value={supplementReason}
              onChange={event => setSupplementReason(event.target.value)} />
          </label>
          <label htmlFor="salary-supplement-amount" className="text-sm">补发金额（元）
            <Input id="salary-supplement-amount" inputMode="decimal" className="mt-1 tabular-nums" value={supplementAmount}
              onChange={event => setSupplementAmount(event.target.value)} />
          </label>
          <Button type="submit" disabled={!supplementCanOpen || busy}>核对并登记补发</Button>
        </fieldset>
        {supplementPending && <p className="text-xs text-muted-foreground">该员工已有待核对的补发原请求，请先核对或使用原请求重试。</p>}
        {!supplementsReady && !supplementPending && <p className="text-xs text-muted-foreground">
          {supplementsError ? "补发记录读取失败，暂不能登记；请先重试读取。" : "补发记录尚未读取，暂不能登记。"}
        </p>}
      </form> : <p className="text-sm text-muted-foreground">
        {separation ? "需先完成员工离职结清，才可登记迟核补发。" : "离职结清状态尚未读取，暂不能登记迟核补发。"}
      </p>}
      {selectedSupplement && <div className="space-y-3 border-t pt-3" aria-label="补发付款">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h5 className="text-sm font-medium">补发付款 · 计入 {selectedSupplement.recognition_month}</h5>
            <p className="text-xs text-muted-foreground">补发金额 {money(selectedSupplement.amount_fen)} · 已登记支付 {money(selectedSupplement.paid_fen)} · 待付 {money(selectedSupplement.unpaid_fen)} · {selectedSupplement.reason}</p>
          </div>
          <Button type="button" size="sm" variant="outline" disabled={busy || supplementPaymentsRead.loading}
            onClick={() => void supplementPaymentsRead.reload()}>查询付款</Button>
        </div>
        <DataTable title="补发付款记录" rows={supplementPayments} rowKey="id" columns={supplementPaymentColumns}
          loading={supplementPaymentsRead.loading} error={supplementPaymentsRead.error || undefined}
          retry={supplementPaymentsRead.reload} snapshotAvailable={!!supplementPaymentsRead.data}
          empty="该补发暂无付款登记" emptyDescription="仅登记实际线下补发付款凭据。" />
        {actionError?.kind === "supplement-payment" && <p role="alert" className="text-sm text-destructive">{actionError.message}</p>}
        {selectedSupplement.unpaid_fen <= 0
          ? <p className="text-sm text-muted-foreground">该笔补发已登记全额付款。</p>
          : <form className="space-y-3" onSubmit={openSupplementPaymentConfirm}>
            <h6 className="text-sm font-medium">登记补发付款</h6>
            <fieldset disabled={supplementPaymentLocked} className="grid grid-cols-4 items-end gap-3 disabled:opacity-60">
              <label htmlFor="salary-supplement-pay-amount" className="text-sm">本次付款金额（元）
                <Input id="salary-supplement-pay-amount" inputMode="decimal" className="mt-1 tabular-nums" value={supplementPaidAmount}
                  aria-invalid={supplementPaidAmountError} onChange={event => setSupplementPaidAmount(event.target.value)} />
              </label>
              <label htmlFor="salary-supplement-pay-date" className="text-sm">付款日期
                <Input id="salary-supplement-pay-date" type="date" max={todayValue} className="mt-1" value={supplementPaidOn}
                  onChange={event => setSupplementPaidOn(event.target.value)} />
              </label>
              <label htmlFor="salary-supplement-pay-reference" className="text-sm">付款凭证编号
                <Input id="salary-supplement-pay-reference" maxLength={200} className="mt-1" value={supplementReference}
                  onChange={event => setSupplementReference(event.target.value)} />
              </label>
              <Button type="submit" disabled={!supplementPaymentCanOpen || busy}>核对并登记付款</Button>
            </fieldset>
            {supplementPaidAmountError && <p role="alert" className="text-xs text-destructive">
              {selectedSupplementUnpaid !== null && supplementPaidAmountFen !== null && supplementPaidAmountFen > selectedSupplementUnpaid
                ? "本次补发付款金额超过待付余款。" : "请输入大于零的人民币金额，最多两位小数。"}
            </p>}
            {supplementPaymentPending(selectedSupplement.id) && <p className="text-xs text-muted-foreground">该补发已有待核对的付款原请求，请先核对或使用原请求重试。</p>}
            {!supplementPaymentsReady && !supplementPaymentPending(selectedSupplement.id) && <p className="text-xs text-muted-foreground">
              {supplementPaymentsRead.error ? "补发付款记录读取失败，暂不能登记；请先重试读取。" : "补发付款记录尚未读取，暂不能登记。"}
            </p>}
            {!supplementsReady && !supplementPaymentPending(selectedSupplement.id) && <p className="text-xs text-muted-foreground">
              {supplementsError ? "补发记录读取失败，暂不能登记；请先重试读取。" : "补发记录尚未读取，暂不能登记。"}
            </p>}
          </form>}
      </div>}
    </section>
    {confirm && <Dialog open onOpenChange={value => { if (!value && !busy) setConfirm(null) }}>
      <DialogContent closeDisabled={busy}>
        <DialogHeader>
          <DialogTitle>{confirm.title}</DialogTitle>
          <DialogDescription>请核对对象、月份、金额和结果；结果以服务端回执为准，未知时先核对原请求。</DialogDescription>
        </DialogHeader>
        <dl className="space-y-2 text-sm">
          {confirm.details.map(([label, value]) => <div key={label} className="grid grid-cols-[88px_1fr] gap-3">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="break-words">{value}</dd>
          </div>)}
        </dl>
        {confirm.ackLabel && <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-0.5 size-4 accent-primary" checked={confirm.ack}
            disabled={busy} onChange={event => setConfirm(old => old ? { ...old, ack: event.target.checked } : old)} />
          <span>{confirm.ackLabel}</span>
        </label>}
        <DialogFooter>
          <DialogClose asChild><Button type="button" variant="outline" disabled={busy}>返回修改</Button></DialogClose>
          <Button type="button" disabled={busy || (!!confirm.ackLabel && !confirm.ack)}
            onClick={() => void sendWrite(confirm.pending, false)}>{busy ? "提交中…" : "确认登记"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>}
  </div>
}
