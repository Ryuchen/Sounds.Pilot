import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react"
import { ApiError, getStoreSlug } from "@pilot/shared"
import { toast } from "sonner"
import { errorMessage, request, requestId } from "@/api/request"
import { DataTable, Feedback, Field, Pagination, ReadOnlyNotice, Status, useLoad, type Column } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"

const CODE_PATTERN = /^[a-z][a-z0-9-]{0,31}$/
const VALIDITY_MIN = 1
const VALIDITY_MAX = 32767
const VERSION_MAX = 2147483646
const ACTION_SELECTOR = "button, input, textarea, select, a"
const FIELD_SELECTOR = "input, textarea, select"
const EMPTY_NOTICES = { conflict: "", feedback: "", notice: "" }

type RecruitmentRule = {
  code: string; version: number; title: string; training_standard: string; assessment_standard: string;
  validity_days: number; accepting: boolean; operator_account_id: number; created_at: string
}
type RulePayload = {
  title: string; training_standard: string; assessment_standard: string;
  validity_days: number; accepting: boolean; expected_version: number; client_request_id: string
}
type RuleList = { list: RecruitmentRule[]; total: number; page: number; page_size: number }
type RuleDraft = {
  mode: "create" | "edit" | "stop"; code: string; base: RecruitmentRule | null; title: string;
  trainingStandard: string; assessmentStandard: string; validityDays: string; accepting: boolean
}
type PendingIntent = { mode: RuleDraft["mode"]; code: string; base: RecruitmentRule | null; payload: RulePayload }
type View = "list" | "form" | "stop"

function isRecord(value: unknown): value is Record<string, unknown> { return typeof value === "object" && value !== null && !Array.isArray(value) }
function integerInRange(value: unknown, min: number, max: number): value is number { return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max }
function parseRule(value: unknown): RecruitmentRule {
  if (!isRecord(value) || typeof value.code !== "string" || !CODE_PATTERN.test(value.code)
    || !integerInRange(value.version, 1, VERSION_MAX + 1) || typeof value.title !== "string"
    || typeof value.training_standard !== "string" || typeof value.assessment_standard !== "string"
    || !integerInRange(value.validity_days, VALIDITY_MIN, VALIDITY_MAX) || typeof value.accepting !== "boolean"
    || !integerInRange(value.operator_account_id, 1, Number.MAX_SAFE_INTEGER))
    throw new Error("岗位规则读取异常，请刷新重试。")
  return { code: value.code, version: value.version, title: value.title, training_standard: value.training_standard,
    assessment_standard: value.assessment_standard, validity_days: value.validity_days, accepting: value.accepting,
    operator_account_id: value.operator_account_id, created_at: typeof value.created_at === "string" ? value.created_at : "" }
}
function parseList(value: unknown): RuleList {
  if (!isRecord(value) || !Array.isArray(value.list) || !integerInRange(value.total, 0, Number.MAX_SAFE_INTEGER)
    || !integerInRange(value.page, 1, Number.MAX_SAFE_INTEGER) || !integerInRange(value.page_size, 1, 100))
    throw new Error("招聘岗位列表读取异常，请刷新重试。")
  return { list: value.list.map(parseRule), total: value.total, page: value.page, page_size: value.page_size }
}
function parseValidityDays(value: string): number | null {
  const days = /^\d+$/.test(value) ? Number(value) : NaN
  return integerInRange(days, VALIDITY_MIN, VALIDITY_MAX) ? days : null
}
function sameTerms(rule: RecruitmentRule, payload: RulePayload) {
  return rule.version === payload.expected_version + 1 && rule.title === payload.title
    && rule.training_standard === payload.training_standard && rule.assessment_standard === payload.assessment_standard
    && rule.validity_days === payload.validity_days && rule.accepting === payload.accepting
}
function sameDraftTerms(draft: RuleDraft, base: RecruitmentRule) {
  return draft.title.trim() === base.title && draft.trainingStandard.trim() === base.training_standard
    && draft.assessmentStandard.trim() === base.assessment_standard
    && parseValidityDays(draft.validityDays) === base.validity_days && draft.accepting === base.accepting
}
function draftFromPending(pending: PendingIntent): RuleDraft {
  return { mode: pending.mode, code: pending.code, base: pending.base, title: pending.payload.title,
    trainingStandard: pending.payload.training_standard, assessmentStandard: pending.payload.assessment_standard,
    validityDays: String(pending.payload.validity_days), accepting: pending.payload.accepting }
}
function buildPayload(draft: RuleDraft, valid: boolean, clientRequestId: string): RulePayload | null {
  if (!valid) return null
  const title = draft.title.trim(), training = draft.trainingStandard.trim(), assessment = draft.assessmentStandard.trim()
  const validity = parseValidityDays(draft.validityDays)
  if (validity === null || (draft.base && draft.base.code !== draft.code)) return null
  return { title, training_standard: training, assessment_standard: assessment, validity_days: validity,
    accepting: draft.accepting, expected_version: draft.base ? draft.base.version : 0,
    client_request_id: clientRequestId }
}
function buildStopPayload(rule: RecruitmentRule, clientRequestId: string): RulePayload | null {
  if (rule.version > VERSION_MAX) return null
  return { title: rule.title, training_standard: rule.training_standard, assessment_standard: rule.assessment_standard,
    validity_days: rule.validity_days, accepting: false, expected_version: rule.version,
    client_request_id: clientRequestId }
}
function textError(value: string, raw: string, label: string, max: number) {
  if (!value && raw !== "") return `请填写${label}。`
  return value.length > max ? `${label}最多 ${max} 字。` : ""
}
function draftErrors(draft: RuleDraft) {
  const validity = parseValidityDays(draft.validityDays)
  const code = draft.code && !CODE_PATTERN.test(draft.code) ? "岗位代码须以小写字母开头，仅含小写字母、数字和连字符，最多 32 位。" : ""
  const title = textError(draft.title.trim(), draft.title, "岗位名称", 80)
  const training = textError(draft.trainingStandard.trim(), draft.trainingStandard, "培训标准", 3000)
  const assessment = textError(draft.assessmentStandard.trim(), draft.assessmentStandard, "考核标准", 3000)
  const validityError = draft.validityDays !== "" && validity === null ? "有效天数须为 1–32767 的整数。" : ""
  const version = !!draft.base && draft.base.version > VERSION_MAX ? "当前版本号已达上限，无法继续保存。" : ""
  return {
    code, title, training, assessment, validity: validityError, version,
    valid: !code && !title && !training && !assessment && !validityError && !version,
  }
}
function focusControl(element: HTMLElement | null) { if (element && typeof element.focus === "function") element.focus({ preventScroll: true }) }
function focusFirst(container: HTMLElement | null, selector: string) {
  if (!container) return false
  const target = Array.from(container.querySelectorAll<HTMLElement>(selector))
    .find((element) => !element.hasAttribute("disabled") && element.getAttribute("aria-disabled") !== "true"
      && element.getAttribute("tabindex") !== "-1")
  if (!target) return false
  focusControl(target)
  return true
}
async function fetchRule(code: string, version?: number) {
  const result = await request<unknown>({ url: `/recruitment/positions/${code}/`, params: version === undefined ? undefined : { version } })
  return parseRule(result.data)
}
function PendingNotice({ pending, missing, canEdit, action }: {
  pending: PendingIntent; missing?: boolean; canEdit?: boolean; action?: ReactNode
}) {
  const current = pending.payload.expected_version
  return <section role="alert" className={`${action ? "flex flex-wrap items-start justify-between gap-3" : ""} space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 text-sm`}>
    <div className="min-w-0 space-y-2">
      <strong className="block">保存结果待核对</strong>
      <p className="text-xs leading-5 text-muted-foreground">原请求和输入已保留，请先核对原请求，不会自动重发。</p>
      {missing && <p role="status" className="text-xs leading-5 text-muted-foreground">未查到原请求结果；确认未生效后可用原请求重试。</p>}
      {canEdit === false && <p className="text-xs leading-5 text-muted-foreground">当前为仅查看权限，恢复编辑权限后再重试保存。</p>}
      <details className="text-xs"><summary className="w-fit cursor-pointer rounded-sm select-none text-muted-foreground outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">查看详情</summary>
        <p className="mt-2 text-muted-foreground">岗位 {pending.code} · 基于 v{current} 生成 v{current + 1}</p><p className="mt-1 break-all font-mono text-muted-foreground">请求编号 {pending.payload.client_request_id}</p></details>
    </div>
    {action}
  </section>
}
/** 招聘岗位配置入口：自带次按钮与弹窗，需 recruitment:view 可见，改写另需 recruitment:config。 */
export function RecruitmentPositions() {
  const auth = useAdminAuth()
  const scope = `${getStoreSlug()}:${auth.sessionId}:${String(auth.profile?.id ?? "")}`
  if (!auth.hasPerm("recruitment:view")) return null
  return <RecruitmentPositionsPanel key={scope} accountId={auth.profile?.id} canEdit={auth.hasPerm("recruitment:config")} />
}
function RecruitmentPositionsPanel({ accountId, canEdit }: { accountId: string | number | undefined; canEdit: boolean }) {
  const [open, setOpen] = useState(false)
  const [view, setView] = useState<View>("list")
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(10)
  const [draft, setDraft] = useState<RuleDraft | null>(null)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<PendingIntent | null>(null)
  const [pendingCheck, setPendingCheck] = useState<"unchecked" | "missing">("unchecked")
  const [notices, setNotices] = useState(EMPTY_NOTICES)
  const { feedback, notice, conflict } = notices
  const listRef = useRef<HTMLDivElement>(null)
  const viewRef = useRef<HTMLDivElement>(null)
  const createRef = useRef<HTMLButtonElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const backRef = useRef<HTMLButtonElement>(null)
  const verifyRef = useRef<HTMLButtonElement>(null)
  const list = useLoad<RuleList | null>(async () => {
    if (!open) return null
    const result = await request<unknown>({ url: "/recruitment/positions/", params: { page, page_size: pageSize } })
    return parseList(result.data)
  }, [open, page, pageSize])

  useEffect(() => {
    if (!open) return
    if (view === "list") {
      if (list.loading) return
      if (!focusFirst(listRef.current, ACTION_SELECTOR))
        focusControl(createRef.current && !createRef.current.hasAttribute("disabled") ? createRef.current : closeRef.current)
      return
    }
    if (pending) {
      focusControl(verifyRef.current)
      return
    }
    if (conflict) {
      if (!focusFirst(viewRef.current, ACTION_SELECTOR)) focusControl(backRef.current)
      return
    }
    if (view === "stop" || !focusFirst(viewRef.current, FIELD_SELECTOR)) focusControl(backRef.current)
  }, [open, view, pending, conflict, list.loading])

  const rules = list.data?.list ?? []
  const total = list.data?.total ?? 0
  const ruleByCode = new Map(rules.map((rule) => [rule.code, rule]))
  const base = draft?.base ?? null
  const errors = draft ? draftErrors(draft) : null
  const unchanged = !!(base && draft && draft.mode !== "stop" && sameDraftTerms(draft, base))
  const canSubmitForm = canEdit && !!errors?.valid && !busy && !pending && !conflict && !unchanged
  const canConfirmStop = canEdit && !!base && base.accepting && base.version <= VERSION_MAX && !busy && !pending && !conflict
  const fieldsDisabled = busy || !canEdit || !!pending || !!conflict
  const stopMode = view === "stop" && !!base
  const formTitle = stopMode ? "停招岗位" : !canEdit ? "查看岗位" : base ? "编辑岗位" : "新建岗位"
  const submitText = busy ? (stopMode ? "提交中…" : "保存中…") : stopMode ? "确认停招" : base ? "保存新版本" : "保存岗位"
  const submitDisabled = busy || (stopMode ? !canConfirmStop : !canSubmitForm)
  const description = stopMode && base
    ? base.accepting
      ? `停招后不再开放报名；原版本 v${base.version} 保留，保存后生成 v${base.version + 1}。`
      : "该岗位已停招，无需重复操作。"
    : base ? (canEdit ? `当前版本 v${base.version} 保留，保存后生成 v${base.version + 1}。` : `当前版本 v${base.version}。`) : ""

  function updateNotice(key: "conflict" | "feedback" | "notice", value: string) {
    setNotices((old) => ({ conflict: key === "conflict" ? value : old.conflict,
      feedback: key === "feedback" ? value : old.feedback, notice: key === "notice" ? value : old.notice }))
  }
  function showView(nextView: View, nextDraft: RuleDraft | null) {
    setView(nextView)
    setDraft(nextDraft)
    setNotices(EMPTY_NOTICES)
  }
  function applyPending(value: PendingIntent | null) {
    setPending(value)
    setPendingCheck("unchecked")
  }
  function openDialog() {
    if (pending) showView(pending.mode === "stop" ? "stop" : "form", draftFromPending(pending))
    else showView("list", null)
    setOpen(true)
  }
  function closeDialog() {
    if (busy) return
    setOpen(false)
    showView("list", null)
    if (pending) setPendingCheck("unchecked")
  }
  function backToList() {
    if (busy) return
    showView("list", null)
    if (!pending) void list.reload()
  }
  function openCreate() {
    if (!canEdit || pending || busy) return
    showView("form", { mode: "create", code: "", base: null, title: "", trainingStandard: "", assessmentStandard: "",
      validityDays: "", accepting: true })
  }
  function openEdit(rule: RecruitmentRule, stop = false) {
    if (busy || pending || (stop && (!canEdit || !rule.accepting))) return
    showView(stop ? "stop" : "form", { mode: stop ? "stop" : "edit", code: rule.code, base: rule, title: rule.title,
      trainingStandard: rule.training_standard, assessmentStandard: rule.assessment_standard,
      validityDays: String(rule.validity_days), accepting: stop ? false : rule.accepting })
  }
  function completeWrite(mode: RuleDraft["mode"], version: number, payload: RulePayload, replayed: boolean) {
    applyPending(null)
    showView("list", null)
    const saved = mode === "stop" ? `已停招，保存为 v${version}` : `已保存为 v${version}`
    toast.success(replayed ? `已核对原请求，${saved}` : saved)
    if (payload.expected_version === 0 && page !== 1) setPage(1)
    else void list.reload()
  }
  async function submitWrite(value: RuleDraft, payload: RulePayload, fromPending: boolean) {
    setBusy(true)
    setNotices((old) => ({ ...old, feedback: "", notice: "" }))
    try {
      const response = await request<unknown>({ url: `/recruitment/positions/${value.code}/`, method: "PUT", data: payload })
      let saved: RecruitmentRule | null = null
      try {
        saved = parseRule(response.data)
      } catch {
        saved = null
      }
      const body = isRecord(response.data) ? response.data : null
      const rawVersion = body ? body.version : null, rawCode = body ? body.code : null
      const version = saved?.version ?? (integerInRange(rawVersion, 1, VERSION_MAX + 1) ? rawVersion : null)
      const code = saved?.code ?? (typeof rawCode === "string" ? rawCode : null)
      if (version !== payload.expected_version + 1 || (code !== null && code !== value.code) || (saved && !sameTerms(saved, payload))) {
        applyPending({ mode: value.mode, code: value.code, base: value.base, payload })
        updateNotice("feedback", "保存回执与提交内容不一致；请核对原请求，原输入已保留。")
        return
      }
      const replayed = body?.replayed === true
      completeWrite(value.mode, version, payload, replayed || fromPending)
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        applyPending(null)
        updateNotice("conflict", errorMessage(cause) || "岗位配置已变化，请重新读取后再保存。")
        return
      }
      if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500 && cause.status !== 408 && cause.status !== 429) {
        if (fromPending) {
          setPendingCheck("unchecked")
          updateNotice("feedback", `${errorMessage(cause)}；原请求和输入已保留，请先核对原请求结果。`)
        } else updateNotice("feedback", errorMessage(cause))
        return
      }
      applyPending({ mode: value.mode, code: value.code, base: value.base, payload })
      if (fromPending) updateNotice("feedback", "")
    } finally {
      setBusy(false)
    }
  }
  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!draft || busy || pending || conflict || !canEdit) return
    const payload = draft.mode === "stop"
      ? (draft.base && draft.base.accepting ? buildStopPayload(draft.base, requestId("recruitment-position")) : null)
      : buildPayload(draft, !!errors?.valid, requestId("recruitment-position"))
    if (payload) await submitWrite(draft, payload, false)
  }
  async function verifyPending() {
    if (!pending || busy) return
    setBusy(true)
    setNotices((old) => ({ ...old, feedback: "", notice: "" }))
    try {
      const rule = await fetchRule(pending.code, pending.payload.expected_version + 1)
      const codeMatches = rule.code === pending.code
      const termsMatch = sameTerms(rule, pending.payload)
      if (codeMatches && termsMatch && accountId != null && String(rule.operator_account_id) === String(accountId)) {
        completeWrite(pending.mode, rule.version, pending.payload, true)
        return
      }
      applyPending(null)
      updateNotice("conflict", !codeMatches ? "读取到的岗位与本次提交不一致，请重新读取当前配置。"
        : termsMatch ? "该版本由其他账号保存，不能视为本次请求成功，请重新读取。"
        : "当前版本内容与本次提交不一致，原请求未生效，请重新读取。")
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 404) {
        setPendingCheck("missing")
        return
      }
      updateNotice("feedback", `核对失败：${errorMessage(cause)}。原请求和输入已保留，请稍后再次核对。`)
    } finally {
      setBusy(false)
    }
  }
  async function retryPending() {
    if (!pending || busy || !canEdit || pendingCheck !== "missing") return
    await submitWrite(draftFromPending(pending), pending.payload, true)
  }
  async function reloadLatest() {
    if (!draft || busy) return
    setBusy(true)
    setNotices((old) => ({ ...old, feedback: "", notice: "" }))
    try {
      const latest = await fetchRule(draft.code)
      if (latest.code !== draft.code) {
        updateNotice("conflict", "读取到的岗位不一致，请返回列表重新读取。")
        return
      }
      setDraft((old) => (old ? { ...old, base: latest, mode: old.mode === "create" ? "edit" : old.mode } : old))
      updateNotice("conflict", "")
      updateNotice("notice", draft.mode === "stop" && !latest.accepting
        ? "该岗位已停招，无需重复操作。" : `已读取当前版本 v${latest.version}，请核对后再保存。`)
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 404) {
        const missing = !draft.base
        if (missing) setDraft((old) => (old ? { ...old, base: null } : old))
        updateNotice("conflict", missing ? "" : "当前岗位或规则版本不存在，请返回列表重新读取。")
        if (missing) updateNotice("notice", "当前仍未查到该岗位，请核对岗位代码后重新保存。")
        return
      }
      updateNotice("feedback", `读取当前配置失败：${errorMessage(cause)}。`)
    } finally {
      setBusy(false)
    }
  }

  const columns: Column[] = [
    { key: "title", label: "岗位", render: (row) => <div className="min-w-0"><p className="font-medium break-words">
      {String(row.title ?? "")}</p><p className="mt-0.5 font-mono text-xs text-muted-foreground">{String(row.code ?? "")}</p></div> },
    { key: "version", label: "当前版本", render: (row) => <span className="tabular-nums">v{String(row.version ?? "")}</span> },
    { key: "validity_days", label: "有效期", align: "right", render: (row) => `${String(row.validity_days ?? "")} 天` },
    { key: "accepting", label: "报名状态", render: (row) => <Status value={row.accepting === true}
      label={row.accepting === true ? "开放报名" : "已停招"} tone={row.accepting === true ? "success" : "muted"} /> },
    { key: "created_at", label: "更新时间", render: (row) => formatDateTime(String(row.created_at ?? "")) },
    { key: "actions", label: "操作", render: (row) => {
      const rule = ruleByCode.get(String(row.code ?? ""))
      if (!rule) return null
      return canEdit ? (<>
        <Button type="button" size="sm" variant="ghost" actionTone="edit" disabled={busy || !!pending} onClick={() => openEdit(rule)}>编辑</Button>
        {rule.accepting && <Button type="button" size="sm" variant="ghost" actionTone="reject" disabled={busy || !!pending} onClick={() => openEdit(rule, true)}>停招</Button>}
      </>) : <Button type="button" size="sm" variant="ghost" disabled={busy || !!pending} onClick={() => openEdit(rule)}>查看</Button>
    } },
  ]

  return (
    <>
      <Button type="button" variant="outline" aria-haspopup="dialog" aria-expanded={open} onClick={openDialog}>招聘岗位</Button>
      <Dialog open={open} onOpenChange={(next) => { if (next) setOpen(true); else closeDialog() }}>
        <DialogContent className="admin-recruitment-positions-dialog max-h-[88dvh] sm:max-w-[760px]" closeDisabled={busy}>
          {view === "list" ? (
            <>
              <DialogHeader><DialogTitle>招聘岗位</DialogTitle><DialogDescription className="sr-only">本店招聘岗位列表</DialogDescription></DialogHeader>
              <div ref={listRef} className="min-w-0 space-y-4">
                {pending && <PendingNotice pending={pending} action={<Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => {
                  if (pending) showView(pending.mode === "stop" ? "stop" : "form", draftFromPending(pending))
                }}>查看原请求</Button>} />}
                <ReadOnlyNotice canEdit={canEdit} subject="招聘岗位配置" />
                <DataTable snapshotAvailable={!!list.data} empty="暂无招聘岗位" emptyDescription="新建岗位后显示在这里。"
                  rowKey="code" rows={rules} columns={columns} loading={list.loading} error={list.error}
                  retry={() => { void list.reload() }} minWidth={720} />
                {total > 0 && <Pagination snapshotAvailable={!!list.data} page={page} total={total} loading={list.loading}
                  onChange={(next) => setPage(next)} pageSize={pageSize}
                  onPageSizeChange={(value) => {
                    setPageSize(value)
                    setPage(1)
                  }} />}
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" ref={closeRef} disabled={busy} onClick={closeDialog}>关闭</Button>
                {canEdit && <Button type="button" ref={createRef} disabled={busy || !!pending}
                  title={pending ? "请先核对原请求" : undefined} onClick={openCreate}>新建岗位</Button>}
              </DialogFooter>
            </>
          ) : draft && errors ? (
            <>
              <DialogHeader><DialogTitle>{formTitle}</DialogTitle>{description ? <DialogDescription>{description}</DialogDescription>
                : <DialogDescription className="sr-only">岗位配置</DialogDescription>}</DialogHeader>
              <form className="min-h-0" noValidate onSubmit={(event) => { void handleSubmit(event) }}>
                <div ref={viewRef} className="space-y-4">
                  {pending && <PendingNotice pending={pending} missing={pendingCheck === "missing"} canEdit={canEdit} />}
                  {conflict && <section role="alert" className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm">
                    <div className="min-w-0"><strong className="block">配置已变化</strong>
                      <p className="mt-1 text-xs leading-5 break-words text-muted-foreground">{conflict}</p></div>
                    <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => { void reloadLatest() }}>重新读取</Button>
                  </section>}
                  <Feedback message={feedback} />
                  {notice && <p role="status" className="rounded-lg border bg-muted/20 px-3 py-2 text-xs leading-5 text-muted-foreground">{notice}</p>}
                  <ReadOnlyNotice canEdit={canEdit} subject="招聘岗位配置" />
                  {stopMode && base ? (
                    <div className="space-y-2 text-sm">
                      <p>停招「<strong className="font-medium break-words">{base.title}</strong>」后，该岗位不再开放报名。</p>
                      <p className="text-xs leading-5 text-muted-foreground">状态：{base.accepting ? "开放报名 → 已停招" : "已停招"}；标题、培训/考核标准和有效期（{base.validity_days} 天）保持不变。</p>
                      <p className="text-xs text-muted-foreground">岗位代码 <span className="font-mono">{base.code}</span></p>
                    </div>
                  ) : (
                    <>
                      {base && <details className="text-xs">
                        <summary className="w-fit cursor-pointer rounded-sm select-none text-muted-foreground outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">查看当前版本标准</summary>
                        <div className="mt-2 grid grid-cols-2 gap-3"><div><p className="font-medium">培训标准</p><p className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">{base.training_standard}</p></div>
                          <div><p className="font-medium">考核标准</p><p className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">{base.assessment_standard}</p></div></div>
                      </details>}
                      <fieldset disabled={fieldsDisabled} className="min-w-0">
                        <div className="grid grid-cols-2 gap-x-4 gap-y-3">
                          <Field field={{ key: "code", label: "岗位代码", required: true, maxLength: 32, disabled: !!base,
                            hint: errors.code ? undefined : base ? "岗位代码不可修改。" : "小写字母开头，仅限小写字母、数字和连字符，最多 32 位。" }}
                            value={draft.code} disabled={fieldsDisabled} error={errors.code || undefined} onChange={(value) => setDraft((old) => (old ? { ...old, code: String(value) } : old))} />
                          <Field field={{ key: "title", label: "岗位名称", required: true, maxLength: 80 }}
                            value={draft.title} disabled={fieldsDisabled} error={errors.title || undefined} onChange={(value) => setDraft((old) => (old ? { ...old, title: String(value) } : old))} />
                          <Field field={{ key: "validity_days", label: "合格凭证有效期（天）", required: true, inputMode: "numeric",
                            maxLength: 5, hint: errors.validity ? undefined : base ? "修改有效期仅影响之后的新申请。" : "1–32767 天的整数。" }}
                            value={draft.validityDays} disabled={fieldsDisabled} error={errors.validity || undefined} onChange={(value) => setDraft((old) => (old ? { ...old, validityDays: String(value) } : old))} />
                          {(!base || !base.accepting) && <Field field={{ key: "accepting", label: "开放报名", type: "boolean" }} value={draft.accepting} disabled={fieldsDisabled} onChange={(value) => setDraft((old) => (old ? { ...old, accepting: value === true } : old))} />}
                          <Field field={{ key: "training_standard", label: "培训标准", type: "textarea", required: true,
                            maxLength: 3000, full: true }} value={draft.trainingStandard} disabled={fieldsDisabled}
                            error={errors.training || undefined} onChange={(value) => setDraft((old) => (old ? { ...old, trainingStandard: String(value) } : old))} />
                          <Field field={{ key: "assessment_standard", label: "考核标准", type: "textarea", required: true,
                            maxLength: 3000, full: true }} value={draft.assessmentStandard} disabled={fieldsDisabled}
                            error={errors.assessment || undefined} onChange={(value) => setDraft((old) => (old ? { ...old, assessmentStandard: String(value) } : old))} />
                        </div>
                      </fieldset>
                    </>
                  )}
                  {errors.version && <p role="alert" className="text-xs text-destructive">{errors.version}</p>}
                </div>
                <DialogFooter>
                  <Button type="button" variant="outline" ref={backRef} disabled={busy} onClick={backToList}>返回列表</Button>
                  {pending ? (
                    <>
                      {pendingCheck === "missing" && canEdit && <Button type="button" variant="outline" disabled={busy}
                        onClick={() => { void retryPending() }}>使用原请求重试</Button>}
                      <Button type="button" ref={verifyRef} disabled={busy} aria-busy={busy}
                        onClick={() => { void verifyPending() }}>{busy ? "核对中…" : "核对原请求"}</Button>
                    </>
                  ) : canEdit && <Button type="submit" variant={stopMode ? "destructive" : "default"} disabled={submitDisabled} aria-busy={busy}>{submitText}</Button>}
                </DialogFooter>
              </form>
            </>
          ) : null}
        </DialogContent>
      </Dialog>
    </>
  )
}
