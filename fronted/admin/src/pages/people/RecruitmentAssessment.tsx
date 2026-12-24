import { useEffect, useId, useRef, useState, type FormEvent } from "react"
import { ApiError, getStoreSlug } from "@pilot/shared"
import { errorMessage, request, requestId } from "@/api/request"
import { Feedback, Pagination, Status, useLoad } from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"
type Stage = "TRAINING" | "ASSESSMENT"
type Rule = { code: string; version: number; title: string; trainingStandard: string; assessmentStandard: string; validityDays: number }
type ResultRow = { id: number; revision: number; stage: Stage; passed: boolean; sourceReference: string; trainingResultId: number | null; occurredAt: string; validUntil: string | null }
type ProgressResult = { id: number; passed: boolean; validUntil: string | null }
type Progress = { id: number; revision: number; positionCode: string; positionVersion: number; status: "PENDING" | "APPROVED"; training: ProgressResult | null; assessment: ProgressResult | null }
type SourceData = { kind: "unreadable" } | { kind: "initial"; pages: ResultRow[][]; total: number; pageSize: number } | { kind: "progress"; progress: Progress } | { kind: "empty" }
type ResultPayload = { stage: Stage; passed: boolean; revision: number; source_reference: string; occurred_at: string; client_request_id: string; reentry_application_id?: number }
type Uncertain = { signature: string; payload: ResultPayload; message: string }
type Usability = { id: number | null; reason: string; validUntil: string | null }
type FieldErrors = { source_reference?: string; occurred_at?: string }
type ResultLike = { passed: boolean; validUntil: string | null }
type StatusTone = "warning" | "muted" | undefined
const PAGE_SIZE = 10
const DAY_MS = 86_400_000
const SOURCE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/
const SELECT_CLASS = "h-10 w-full rounded-lg border border-input bg-background px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:opacity-50"
function isRecord(value: unknown): value is Record<string, unknown> { return typeof value === "object" && value !== null && !Array.isArray(value) }
function isStage(value: unknown): value is Stage { return value === "TRAINING" || value === "ASSESSMENT" }
function isStatus(value: unknown): value is "PENDING" | "APPROVED" { return value === "PENDING" || value === "APPROVED" }
function isList(value: unknown): value is unknown[] { return Array.isArray(value) }
function positiveInt(value: unknown): value is number { return typeof value === "number" && Number.isSafeInteger(value) && value > 0 }
function nonNegativeInt(value: unknown): value is number { return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 }
function dateText(value: unknown): string | null { return typeof value === "string" && value.length > 0 && Number.isFinite(Date.parse(value)) ? value : null }
function parseRule(data: unknown, positionCode: string, version: number): Rule {
  if (!isRecord(data)) throw new Error("岗位规则版本与当前申请不一致或内容缺失，请重新读取。")
  const { code, version: ruleVersion, validity_days: validityDays, title, training_standard: trainingStandard, assessment_standard: assessmentStandard } = data
  if (typeof code !== "string" || code !== positionCode || typeof ruleVersion !== "number" || ruleVersion !== version || !positiveInt(validityDays) || typeof title !== "string" || typeof trainingStandard !== "string" || typeof assessmentStandard !== "string") throw new Error("岗位规则版本与当前申请不一致或内容缺失，请重新读取。")
  return { code, version: ruleVersion, title, trainingStandard, assessmentStandard, validityDays }
}
function parseResultRow(value: unknown): ResultRow {
  if (!isRecord(value)) throw new Error("实绩记录格式异常，请重新读取。")
  const { id, revision, stage, passed, source_reference: sourceReference, occurred_at: occurredRaw, valid_until: validRaw, training_result_id: trainingRaw } = value
  if (!positiveInt(id) || !positiveInt(revision) || !isStage(stage) || typeof passed !== "boolean" || typeof sourceReference !== "string" || !sourceReference) throw new Error("实绩记录格式异常，请重新读取。")
  const occurredAt = dateText(occurredRaw)
  const validUntil = validRaw == null ? null : dateText(validRaw)
  const trainingResultId = trainingRaw == null ? null : positiveInt(trainingRaw) ? trainingRaw : NaN
  if (!occurredAt || (validRaw != null && !validUntil) || Number.isNaN(trainingResultId)) throw new Error("实绩记录时间或关联格式异常，请重新读取。")
  return { id, revision, stage, passed, sourceReference, trainingResultId, occurredAt, validUntil }
}
function parseResultPage(data: unknown): { rows: ResultRow[]; total: number; pageSize: number } {
  if (!isRecord(data)) throw new Error("实绩记录分页数据异常，请重新读取。")
  const { list, total, page, page_size: pageSize } = data
  if (!isList(list) || !nonNegativeInt(total) || !positiveInt(page) || !positiveInt(pageSize)) throw new Error("实绩记录分页数据异常，请重新读取。")
  return { rows: list.map((row) => parseResultRow(row)), total, pageSize }
}
function parseProgressResult(value: unknown): ProgressResult | null {
  if (value === null || value === undefined) return null
  if (!isRecord(value)) throw new Error("本期实绩记录格式异常，请重新读取。")
  const { id, passed, valid_until: validRaw } = value
  if (!positiveInt(id) || typeof passed !== "boolean") throw new Error("本期实绩记录格式异常，请重新读取。")
  const validUntil = validRaw == null ? null : dateText(validRaw)
  if (validRaw != null && !validUntil) throw new Error("本期实绩有效期格式异常，请重新读取。")
  return { id, passed, validUntil }
}
function parseProgress(data: unknown): SourceData {
  if (data === null) return { kind: "empty" }
  if (!isRecord(data)) throw new Error("本期重入申请记录格式异常，请重新读取。")
  const { id, revision, position_code: positionCode, position_version: positionVersion, status, training, assessment } = data
  if (!positiveInt(id) || !positiveInt(revision) || typeof positionCode !== "string" || !positiveInt(positionVersion) || !isStatus(status)) throw new Error("本期重入申请记录格式异常，请重新读取。")
  return { kind: "progress", progress: { id, revision, positionCode, positionVersion, status, training: parseProgressResult(training), assessment: parseProgressResult(assessment) } }
}
async function loadRule(positionCode: string, version: number) {
  const response = await request<unknown>({ url: `/recruitment/positions/${encodeURIComponent(positionCode)}/`, params: { version } })
  return parseRule(response.data, positionCode, version)
}
async function fetchResultsPage(applicationId: number, page: number, pageSize: number) {
  const response = await request<unknown>({ url: `/recruitment/applications/${applicationId}/results/`, params: { page, page_size: pageSize } })
  return parseResultPage(response.data)
}
function hasCurrentPair(rows: ResultRow[], revision: number) {
  let training = false
  let assessment = false
  for (const row of rows) {
    if (row.revision !== revision) continue
    if (row.stage === "TRAINING") training = true
    else assessment = true
    if (training && assessment) return true
  }
  return false
}
async function loadInitialResults(applicationId: number, revision: number) {
  const first = await fetchResultsPage(applicationId, 1, PAGE_SIZE)
  const pages: ResultRow[][] = [first.rows]
  let total = first.total
  const pageSize = first.pageSize
  let page = 1
  while (page * pageSize < total && !hasCurrentPair(pages.flat(), revision)) {
    page += 1
    const next = await fetchResultsPage(applicationId, page, pageSize)
    total = next.total
    pages.push(next.rows)
    if (next.rows.length === 0) break
  }
  return { pages, total, pageSize }
}
function initialEvidence(source: SourceData | null, revision: number): { training: ResultRow | null; assessment: ResultRow | null } {
  if (!source || source.kind !== "initial") return { training: null, assessment: null }
  const rows = source.pages.flat()
  return {
    training: rows.find((row) => row.revision === revision && row.stage === "TRAINING") ?? null,
    assessment: rows.find((row) => row.revision === revision && row.stage === "ASSESSMENT") ?? null,
  }
}
function evaluateInitial(rule: Rule | null, training: ResultRow | null, assessment: ResultRow | null, now: number): Usability {
  if (!training) return { id: null, reason: "尚未登记本版培训", validUntil: null }
  if (!training.passed) return { id: null, reason: "本版最新培训未通过", validUntil: null }
  if (!assessment) return { id: null, reason: "尚未登记本版考核", validUntil: null }
  if (!assessment.passed) return { id: null, reason: "本版最新考核未通过", validUntil: null }
  if (assessment.trainingResultId !== training.id) return { id: null, reason: "最新考核未关联本版最新通过的培训", validUntil: null }
  const trainingAt = Date.parse(training.occurredAt)
  const assessmentAt = Date.parse(assessment.occurredAt)
  if (!(trainingAt <= assessmentAt) || assessmentAt > now) return { id: null, reason: "培训与考核发生时间顺序无效", validUntil: null }
  if (!assessment.validUntil || !rule) return { id: null, reason: "考核有效期待核对", validUntil: null }
  const until = Date.parse(assessment.validUntil)
  if (until !== assessmentAt + rule.validityDays * DAY_MS) return { id: null, reason: "考核有效期与当前岗位规则不一致", validUntil: null }
  if (now >= until) return { id: null, reason: "考核已过有效期", validUntil: null }
  return { id: assessment.id, reason: "", validUntil: assessment.validUntil }
}
function evaluateProgress(progress: Progress, now: number): Usability {
  if (!progress.training) return { id: null, reason: "尚未登记本期培训", validUntil: null }
  if (!progress.training.passed) return { id: null, reason: "本期最新培训未通过", validUntil: null }
  if (!progress.assessment) return { id: null, reason: "尚未登记本期考核", validUntil: null }
  if (!progress.assessment.passed) return { id: null, reason: "本期最新考核未通过", validUntil: null }
  if (!progress.assessment.validUntil) return { id: null, reason: "本期考核有效期待核对", validUntil: null }
  const until = Date.parse(progress.assessment.validUntil)
  if (now >= until) return { id: null, reason: "本期考核已过有效期", validUntil: null }
  return { id: progress.assessment.id, reason: "", validUntil: progress.assessment.validUntil }
}
function resultStatus(result: ResultLike | null, now: number): { value: string; label: string; tone: StatusTone } {
  if (!result) return { value: "PENDING", label: "待登记", tone: "warning" }
  if (!result.passed) return { value: "REJECTED", label: "未通过", tone: undefined }
  if (result.validUntil && now >= Date.parse(result.validUntil)) return { value: "EXPIRED", label: "已过期", tone: "muted" }
  return { value: "APPROVED", label: "已通过", tone: undefined }
}
function savedResultId(data: unknown): number | null {
  return isRecord(data) && positiveInt(data.id) ? data.id : null
}
export function RecruitmentAssessment({
  applicationId, revision, positionCode, version, reentryApplicationId, onAssessmentChange, readOnly = false,
}: {
  applicationId: number
  revision: number
  positionCode: string
  version: number
  reentryApplicationId?: number
  onAssessmentChange: (id: number | null) => void
  readOnly?: boolean
}) {
  const auth = useAdminAuth()
  const canView = auth.hasPerm("recruitment:view") && auth.hasPerm("registration:view")
  const canAssess = auth.hasPerm("recruitment:assess")
  const reentryId = reentryApplicationId ?? null
  const reentryMode = reentryId !== null
  const scopeKey = JSON.stringify([applicationId, revision, positionCode, version, reentryId, auth.sessionId, getStoreSlug()])
  const ruleState = useLoad(async () => (canView ? loadRule(positionCode, version) : null), [canView, positionCode, version])
  const sourceState = useLoad(async (): Promise<SourceData> => {
    if (!canView) return { kind: "unreadable" }
    if (reentryId !== null) {
      const data = await request<unknown>({ url: `/provider-registrations/${applicationId}/reentry/` })
      const parsed = parseProgress(data.data)
      if (parsed.kind === "progress" && (parsed.progress.id !== reentryId || parsed.progress.revision !== revision || parsed.progress.positionCode !== positionCode || parsed.progress.positionVersion !== version)) {
        throw new Error("当前重入申请期次或岗位版本与页面不一致，请刷新后重试。")
      }
      return parsed
    }
    return { kind: "initial", ...(await loadInitialResults(applicationId, revision)) }
  }, [canView, applicationId, revision, positionCode, version, reentryId])
  const rule = ruleState.data
  const sourceData = sourceState.data
  const progress = sourceData?.kind === "progress" ? sourceData.progress : null
  const initialSource = sourceData?.kind === "initial" ? sourceData : null
  const { training: initialTraining, assessment: initialAssessment } = initialEvidence(initialSource, revision)
  const [, refreshClock] = useState(0)
  const now = Date.now()
  let usable: Usability
  if (!canView) usable = { id: null, reason: "当前角色没有查看权限", validUntil: null }
  else if (ruleState.loading || sourceState.loading) usable = { id: null, reason: "正在读取岗位规则与实绩记录", validUntil: null }
  else if (ruleState.error || sourceState.error || !rule || !sourceData) usable = { id: null, reason: "岗位规则或实绩记录未读取", validUntil: null }
  else if (sourceData.kind === "initial") usable = evaluateInitial(rule, initialTraining, initialAssessment, now)
  else if (sourceData.kind === "progress") usable = evaluateProgress(sourceData.progress, now)
  else usable = { id: null, reason: "本期暂无重入申请", validUntil: null }
  const trainingLike = initialSource
    ? initialTraining ? { passed: initialTraining.passed, validUntil: initialTraining.validUntil } : null
    : progress?.training ? { passed: progress.training.passed, validUntil: progress.training.validUntil } : null
  const assessmentLike = initialSource
    ? initialAssessment ? { passed: initialAssessment.passed, validUntil: initialAssessment.validUntil } : null
    : progress?.assessment ? { passed: progress.assessment.passed, validUntil: progress.assessment.validUntil } : null
  const trainingStatus = resultStatus(trainingLike, now)
  const assessmentStatus = resultStatus(assessmentLike, now)
  const onChangeRef = useRef(onAssessmentChange)
  onChangeRef.current = onAssessmentChange
  const emittedRef = useRef<{ scope: string; value: number | null } | null>(null)
  useEffect(() => {
    const previous = emittedRef.current
    if (previous && previous.scope === scopeKey && previous.value === usable.id) return
    emittedRef.current = { scope: scopeKey, value: usable.id }
    onChangeRef.current(usable.id)
  }, [scopeKey, usable.id])
  useEffect(() => () => { emittedRef.current = null; onChangeRef.current(null) }, [])
  useEffect(() => {
    const validUntil = usable.validUntil
    if (!validUntil) return
    const delay = Date.parse(validUntil) - Date.now()
    if (!(delay > 0)) return
    const timer = globalThis.setTimeout(() => refreshClock((value) => value + 1), Math.min(delay + 50, 2_147_483_647))
    return () => globalThis.clearTimeout(timer)
  }, [usable.validUntil, refreshClock])
  const [pageChoice, setPageChoice] = useState<{ scope: string; page: number }>({ scope: "", page: 1 })
  const page = pageChoice.scope === scopeKey ? pageChoice.page : 1
  const [extraPage, setExtraPage] = useState<{ scope: string; page: number; rows: ResultRow[]; loading: boolean; error: string } | null>(null)
  const [pageRetry, setPageRetry] = useState(0)
  const totalPages = initialSource ? Math.max(1, Math.ceil(initialSource.total / initialSource.pageSize)) : 1
  const cachedRows = initialSource && page <= initialSource.pages.length ? (initialSource.pages[page - 1] ?? null) : null
  const activeExtra = extraPage && extraPage.scope === scopeKey && extraPage.page === page ? extraPage : null
  const pageNeedsFetch = !!initialSource && cachedRows === null && page <= totalPages
  useEffect(() => {
    if (!pageNeedsFetch || !initialSource || !canView) return
    let cancelled = false
    setExtraPage({ scope: scopeKey, page, rows: [], loading: true, error: "" })
    fetchResultsPage(applicationId, page, initialSource.pageSize).then((result) => {
      if (!cancelled) setExtraPage({ scope: scopeKey, page, rows: result.rows, loading: false, error: "" })
    }).catch((cause) => {
      if (!cancelled) setExtraPage({ scope: scopeKey, page, rows: [], loading: false, error: errorMessage(cause) })
    })
    return () => { cancelled = true }
  }, [pageNeedsFetch, initialSource, scopeKey, page, applicationId, canView, pageRetry])
  useEffect(() => {
    if (initialSource && page > totalPages) setPageChoice({ scope: scopeKey, page: totalPages })
  }, [initialSource, page, totalPages, scopeKey])
  const pageRows = cachedRows ?? activeExtra?.rows ?? []
  const pageLoading = pageNeedsFetch && (!activeExtra || activeExtra.loading)
  const pageError = pageNeedsFetch && activeExtra?.error ? activeExtra.error : ""
  const [stage, setStage] = useState<Stage>("TRAINING")
  const [passed, setPassed] = useState(true)
  const [sourceReference, setSourceReference] = useState("")
  const [occurredAt, setOccurredAt] = useState("")
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({})
  const [formError, setFormError] = useState("")
  const [notice, setNotice] = useState("")
  const [busy, setBusy] = useState(false)
  const [uncertain, setUncertain] = useState<Uncertain | null>(null)
  const busyRef = useRef(false)
  const intentRef = useRef<{ signature: string; id: string } | null>(null)
  const mountedRef = useRef(true)
  const scopeRef = useRef(scopeKey)
  scopeRef.current = scopeKey
  const seenScopeRef = useRef(false)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  useEffect(() => {
    if (!seenScopeRef.current) { seenScopeRef.current = true; return }
    setStage("TRAINING"); setPassed(true); setSourceReference(""); setOccurredAt("")
    setFieldErrors({}); setFormError(""); setNotice(""); setUncertain(null); setExtraPage(null)
    intentRef.current = null
  }, [scopeKey])
  const fieldId = useId()
  const sourcesReady = !ruleState.loading && !ruleState.error && !!rule && !sourceState.loading && !sourceState.error && sourceData !== null && sourceData.kind !== "unreadable"
  const blockedReason = readOnly
    ? "申请状态不可登记实绩，仅查看记录。"
    : !canAssess ? "当前角色可查看，登记培训和考核实绩需要招聘考核权限。"
      : reentryMode && !progress
        ? sourceState.loading ? "本期重入申请读取中，暂不能登记实绩。" : sourceState.error ? "本期重入申请未读取，暂不能登记实绩。" : "本期暂无重入申请，不能登记实绩。"
        : progress && progress.status !== "PENDING" ? "本期申请已录取，不可再登记实绩。" : ""
  const canRecord = canView && !readOnly && canAssess && !blockedReason
  const formDisabled = busy || !sourcesReady
  function clearMessages() {
    setFormError(""); setNotice(""); setUncertain(null)
  }
  async function submitPayload(payload: ResultPayload, signature: string) {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true); setFormError(""); setNotice("")
    const scopeAtSubmit = scopeRef.current
    try {
      const response = await request<unknown>({ url: `/recruitment/applications/${applicationId}/results/`, method: "POST", data: payload })
      if (!mountedRef.current || scopeRef.current !== scopeAtSubmit) return
      const saved = savedResultId(response.data), label = payload.stage === "TRAINING" ? "培训" : "考核"
      setUncertain(null); intentRef.current = null; setFieldErrors({}); setSourceReference(""); setOccurredAt("")
      if (payload.stage === "TRAINING") { setStage("ASSESSMENT"); setPassed(true) }
      setNotice(saved ? `${label}实绩已登记（#${saved}），已重新读取记录。` : `${label}实绩已登记，已重新读取记录。`)
      await sourceState.reload()
    } catch (cause) {
      if (!mountedRef.current || scopeRef.current !== scopeAtSubmit) return
      const error = cause instanceof ApiError ? cause : null
      if (!error) {
        setUncertain(null)
        setFormError(errorMessage(cause))
        return
      }
      const status = error.status
      if (!status || status >= 500) {
        setUncertain({ signature, payload, message: "登记结果尚未确认，已重新读取记录；请核对后按原请求编号重试。" })
        setFormError("登记结果尚未确认，请核对当前记录后按原请求编号重试。"); setNotice("")
        void sourceState.reload()
      } else if (status === 409) {
        setUncertain(null); intentRef.current = null
        setFormError(error?.message || "申请资料或状态已变化，请刷新后登记。")
        void sourceState.reload()
      } else {
        setUncertain(null); setFormError(errorMessage(cause))
      }
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }
  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busyRef.current || !canRecord || !sourcesReady) return
    const reference = sourceReference.trim()
    const errors: FieldErrors = {}
    let occurredIso = ""
    let generalError = ""
    if (!reference) errors.source_reference = "请填写凭证来源编号。"
    else if (!SOURCE_PATTERN.test(reference)) errors.source_reference = "来源编号须以字母或数字开头，仅含字母、数字及 . _ : / -，最长 128 位。"
    if (!occurredAt) errors.occurred_at = "请填写发生时间。"
    else {
      const time = new Date(occurredAt)
      if (!Number.isFinite(time.getTime())) errors.occurred_at = "发生时间格式无效。"
      else if (time.getTime() > Date.now()) errors.occurred_at = "发生时间不可晚于当前时间。"
      else {
        occurredIso = time.toISOString()
        if (stage === "ASSESSMENT") {
          if (reentryMode) {
            if (!progress?.training) generalError = "请先登记本期培训实绩，再登记考核。"
            else if (!progress.training.passed) generalError = "本期最新培训未通过，请先重新登记并通过培训。"
          } else if (!initialTraining) generalError = "请先登记本版培训实绩，再登记考核。"
          else if (!initialTraining.passed) generalError = "本版最新培训未通过，请先重新登记并通过培训。"
          else if (time.getTime() < Date.parse(initialTraining.occurredAt)) errors.occurred_at = "考核时间不得早于本版最新培训时间。"
        }
      }
    }
    if (errors.source_reference || errors.occurred_at || generalError) {
      setFieldErrors(errors); setFormError(generalError); setNotice("")
      return
    }
    const signature = JSON.stringify([scopeKey, stage, passed, revision, reference, occurredIso, reentryId])
    const reused = uncertain && uncertain.signature === signature ? uncertain.payload : null
    if (reused) { setFieldErrors({}); void submitPayload(reused, signature); return }
    const requestKey = intentRef.current?.signature === signature ? intentRef.current.id : requestId("recruitment-result")
    intentRef.current = { signature, id: requestKey }
    const base: ResultPayload = { stage, passed, revision, source_reference: reference, occurred_at: occurredIso, client_request_id: requestKey }
    const payload: ResultPayload = reentryId !== null ? { ...base, reentry_application_id: reentryId } : base
    if (uncertain) setUncertain(null)
    setFieldErrors({})
    void submitPayload(payload, signature)
  }
  function retryUncertain() {
    if (!uncertain || busyRef.current) return
    void submitPayload(uncertain.payload, uncertain.signature)
  }
  if (!canView) {
    return (
      <FormSection title="招聘培训与考核" note="需要招聘查看与注册查看权限">
        <div role="status" className="rounded-md bg-muted/20 px-3 py-2 text-xs text-muted-foreground">当前角色没有查看招聘培训与考核实绩的权限。</div>
      </FormSection>
    )
  }
  const uncertainBanner = uncertain && (
    <div role="alert" className="space-y-1 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-xs">
      <p>{uncertain.message}</p>
      <p className="font-mono break-all text-[11px] text-muted-foreground">原请求编号：{uncertain.payload.client_request_id}</p>
      <div className="flex flex-wrap gap-2 pt-1">
        <Button type="button" variant="outline" size="sm" onClick={() => void sourceState.reload()} disabled={sourceState.loading || busy}>重新读取</Button>
        <Button type="button" variant="outline" size="sm" onClick={retryUncertain} disabled={busy}>按原请求重试</Button>
      </div>
    </div>
  )
  return (
    <FormSection title="招聘培训与考核" note={`岗位 ${positionCode} · 规则 v${version} · 资料 v${revision}${reentryMode ? " · 本期重入" : ""}`}>
      <div className="space-y-3">
        <DataRegion label="冻结岗位规则" loading={ruleState.loading} hasSnapshot={!!rule} error={ruleState.error} retry={ruleState.reload}>
          {rule && (
            <dl className="grid grid-cols-[72px_minmax(0,1fr)] gap-x-4 gap-y-2 text-xs">
              <dt className="text-muted-foreground">岗位规则</dt>
              <dd className="break-words">{rule.title} · 规则 v{rule.version} · 有效 {rule.validityDays} 天</dd>
              <dt className="text-muted-foreground">培训要求</dt>
              <dd className="whitespace-pre-wrap break-words">{rule.trainingStandard || "—"}</dd>
              <dt className="text-muted-foreground">考核要求</dt>
              <dd className="whitespace-pre-wrap break-words">{rule.assessmentStandard || "—"}</dd>
            </dl>
          )}
        </DataRegion>
        <DataRegion label={reentryMode ? "本期实绩" : "实绩记录"} loading={sourceState.loading} hasSnapshot={!!sourceData} error={sourceState.error} retry={sourceState.reload}>
          {sourceData?.kind === "empty" && <p className="text-xs text-muted-foreground">本期暂无重入申请记录。</p>}
          {sourceData?.kind === "progress" && (
            <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs sm:grid-cols-4">
              <div><dt className="text-muted-foreground">本期申请</dt><dd className="mt-1"><Status value={sourceData.progress.status} label={sourceData.progress.status === "APPROVED" ? "已录取" : "待处理"} /></dd></div><div><dt className="text-muted-foreground">本期培训</dt><dd className="mt-1"><Status {...trainingStatus} /></dd></div><div><dt className="text-muted-foreground">本期考核</dt><dd className="mt-1"><Status {...assessmentStatus} /></dd></div><div><dt className="text-muted-foreground">考核有效至</dt><dd className="mt-1 break-words">{sourceData.progress.assessment?.validUntil ? formatDateTime(sourceData.progress.assessment.validUntil) : "—"}</dd></div>
            </dl>
          )}
          {initialSource && (
            <>
              <div className="overflow-x-auto">
                <table className="w-full min-w-[620px] text-left text-xs">
                  <caption className="sr-only">招聘培训与考核实绩记录</caption>
                  <thead>
                    <tr className="border-b text-muted-foreground">
                      <th scope="col" className="py-2 pr-3 font-medium">阶段</th><th scope="col" className="py-2 pr-3 font-medium">结果</th><th scope="col" className="py-2 pr-3 font-medium">来源编号</th><th scope="col" className="py-2 pr-3 font-medium">发生时间</th><th scope="col" className="py-2 pr-3 font-medium">有效至</th><th scope="col" className="py-2 font-medium">资料版本</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pageRows.map((row) => (
                      <tr key={row.id} className="border-b last:border-0">
                        <td className="py-2 pr-3 whitespace-nowrap">{row.stage === "TRAINING" ? "培训" : "考核"}</td><td className="py-2 pr-3 whitespace-nowrap"><Status value={row.passed ? "APPROVED" : "REJECTED"} label={row.passed ? "已通过" : "未通过"} /></td><td className="max-w-56 py-2 pr-3 font-mono break-all">{row.sourceReference}</td><td className="py-2 pr-3 whitespace-nowrap">{formatDateTime(row.occurredAt)}</td><td className="py-2 pr-3 whitespace-nowrap">{row.validUntil ? formatDateTime(row.validUntil) : "—"}</td><td className="py-2 whitespace-nowrap tabular-nums">v{row.revision}{row.revision === revision ? "（本版）" : ""}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {!pageLoading && !pageError && pageRows.length === 0 && <p className="text-xs text-muted-foreground">暂无培训或考核记录。</p>}
              {pageLoading && <p role="status" className="text-xs text-muted-foreground">正在读取本页实绩记录…</p>}
              {pageError && <Feedback message={pageError} retry={() => setPageRetry((value) => value + 1)} />}
              <Pagination snapshotAvailable page={page} total={initialSource.total} loading={sourceState.loading || pageLoading} onChange={(next) => setPageChoice({ scope: scopeKey, page: next })} pageSize={initialSource.pageSize} />
            </>
          )}
        </DataRegion>
        <div className="rounded-md bg-muted/20 px-3 py-2 text-xs">
          {ruleState.loading || sourceState.loading ? (
            <p role="status" className="text-muted-foreground">正在读取岗位规则与实绩记录…</p>
          ) : ruleState.error || sourceState.error || !rule || !sourceData ? (
            <p className="text-muted-foreground">岗位规则或实绩记录未读取，暂不可判定可录取考核。</p>
          ) : (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
              <span>本版培训：<Status {...trainingStatus} /></span>
              <span>本版考核：<Status {...assessmentStatus} /></span>
              {usable.id !== null ? (
                <span className="font-medium text-foreground">当前可录取考核 #{usable.id}{usable.validUntil ? ` · 有效至 ${formatDateTime(usable.validUntil)}` : ""}</span>
              ) : (
                <span className="text-muted-foreground">当前不可录取：{usable.reason}</span>
              )}
            </div>
          )}
        </div>
        {canRecord ? (
          <form className="space-y-3 border-t pt-3" onSubmit={handleSubmit} noValidate aria-busy={busy}>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-xs font-medium">登记实绩</h3>
            </div>
            {uncertainBanner}
            {!sourcesReady && <p role="status" className="text-xs text-muted-foreground">岗位规则与当前实绩尚未读取，暂不能登记。</p>}
            <fieldset disabled={formDisabled} className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label htmlFor={`${fieldId}-stage`} className="block text-xs text-muted-foreground">实绩阶段</label>
                <select id={`${fieldId}-stage`} name="stage" value={stage} className={SELECT_CLASS} onChange={(event) => {
                  const value = event.target.value
                  if (value === "TRAINING" || value === "ASSESSMENT") { setStage(value); clearMessages() }
                }}>
                  <option value="TRAINING">培训</option>
                  <option value="ASSESSMENT">考核</option>
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${fieldId}-passed`} className="block text-xs text-muted-foreground">核验结果</label>
                <select id={`${fieldId}-passed`} name="passed" value={passed ? "true" : "false"} className={SELECT_CLASS} onChange={(event) => { setPassed(event.target.value === "true"); clearMessages() }}>
                  <option value="true">通过</option>
                  <option value="false">未通过</option>
                </select>
              </div>
              <div className="space-y-1 sm:col-span-2">
                <label htmlFor={`${fieldId}-source`} className="block text-xs text-muted-foreground">来源编号</label>
                <Input id={`${fieldId}-source`} name="source_reference" value={sourceReference} maxLength={128} placeholder="凭证索引，如 training-record/314" aria-invalid={fieldErrors.source_reference ? true : undefined} aria-describedby={fieldErrors.source_reference ? `${fieldId}-source-error` : undefined} onChange={(event) => {
                  setSourceReference(event.target.value); setFieldErrors((old) => ({ ...old, source_reference: undefined })); clearMessages()
                }} />
                {fieldErrors.source_reference && <p id={`${fieldId}-source-error`} className="text-xs text-destructive">{fieldErrors.source_reference}</p>}
              </div>
              <div className="space-y-1 sm:col-span-2">
                <label htmlFor={`${fieldId}-occurred`} className="block text-xs text-muted-foreground">发生时间（本机时区）</label>
                <Input id={`${fieldId}-occurred`} name="occurred_at" type="datetime-local" value={occurredAt} aria-invalid={fieldErrors.occurred_at ? true : undefined} aria-describedby={fieldErrors.occurred_at ? `${fieldId}-occurred-error` : undefined} onChange={(event) => {
                  setOccurredAt(event.target.value); setFieldErrors((old) => ({ ...old, occurred_at: undefined })); clearMessages()
                }} />
                {fieldErrors.occurred_at && <p id={`${fieldId}-occurred-error`} className="text-xs text-destructive">{fieldErrors.occurred_at}</p>}
              </div>
              <div className="flex flex-wrap items-center gap-2 sm:col-span-2">
                <Button type="submit" disabled={formDisabled} aria-busy={busy}>{busy ? "正在登记…" : "登记实绩"}</Button>
                <p className="text-[11px] text-muted-foreground">仅填写凭证索引，不录入证件、手机号等敏感资料。</p>
              </div>
            </fieldset>
            {formError && <Feedback message={formError} />}
            {notice && <p role="status" className="text-xs text-muted-foreground">{notice}</p>}
          </form>
        ) : blockedReason ? (
          <div role="status" className="rounded-md bg-muted/20 px-3 py-2 text-xs text-muted-foreground">{blockedReason}</div>
        ) : null}
      </div>
    </FormSection>
  )
}
