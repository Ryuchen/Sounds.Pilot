import { useEffect, useRef, useState } from "react"
import { Link, useParams } from "react-router"
import { useSession } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Input } from "@pilot/shared/ui/input"
import { Confirm, Field, LoadState, Notice, PageHeader, Status } from "@/components/provider-ui"
import { VoicePicker } from "@/components/VoicePicker"
import { api, date, message, useLoad, useRefresh, useViewGuard } from "@/lib/provider"
import {
  checkStaffAuditionAction,
  classifyStaffAuditionFailure,
  decideStaffAuditionConflict,
  decideStaffAuditionRecovery,
  isStaffAuditionWaiting,
  matchesStaffAuditionResult,
  resolveStaffAuditionStatus,
  type StaffAuditionAction,
  type StaffAuditionCandidate,
  type StaffAuditionDetail,
  type StaffAuditionOperation,
  type StaffAuditionSummary,
  type StaffAuditionTeammate,
} from "./staff-audition-recovery"

const entry = "/orders/staff-auditions/"

const statusLabels: Record<string, string> = {
  REQUESTED: "待客服开启",
  OPEN: "报名开放",
  CONFIRMED: "待客服派单",
  EXECUTED: "已派单",
  CANCELLED: "委托已撤回",
  EXPIRED: "委托已超时",
}

type Feedback = { text: string; error?: boolean }
type Review =
  | { kind: "uncertain"; operation: StaffAuditionOperation; cause: string }
  | { kind: "definite"; action: StaffAuditionAction; cause: string }

function trimEnd(text: string) {
  return text.replace(/[。；;\s]+$/, "")
}

function appendNote(text: string, note: string) {
  const base = trimEnd(text)
  return base ? `${base}；${note}` : note
}

function correctableText(text: string) {
  return appendNote(text, "可调整选择后重试。")
}

function reviewMessage(review: Review) {
  if (review.kind === "uncertain")
    return "操作结果未确认，原委托读取失败；请先刷新核对，暂勿重复提交。"
  return appendNote(review.cause, "委托最新状态读取失败，请先刷新核对后再操作。")
}

function buildOperation(
  action: StaffAuditionAction,
  recording: number | null,
  partner: StaffAuditionTeammate | null,
  double: boolean,
): StaffAuditionOperation | null {
  if (action.kind === "withdraw")
    return { kind: "withdraw", candidateId: action.id }
  if (recording === null) return null
  if (action.kind === "confirm")
    return { kind: "confirm", candidateId: action.id, recordingId: recording }
  if (double)
    return partner
      ? { kind: "apply", recordingId: recording, partnerId: partner.account_id }
      : null
  return { kind: "apply", recordingId: recording, partnerId: null }
}

export function StaffAuditionsPage() {
  const { sessionId } = useSession("provider")
  const load = useLoad(() => api<StaffAuditionSummary[]>(entry), [sessionId])
  useRefresh(load.reload, ["site_message_update"])
  const rows = load.error ? null : load.data
  return (
    <div className="space-y-5">
      <PageHeader title="代派试音" back="/orders">
        <Button variant="outline" asChild><Link to="/messages">查看组队邀请</Link></Button>
        <Button variant="outline" disabled={load.loading} onClick={() => void load.reload().catch(() => {})}>刷新</Button>
      </PageHeader>
      <LoadState loading={load.loading} error={load.error} hasData={!!rows} empty={rows?.length === 0}
        emptyTitle="暂无可报名委托" emptyDescription="可稍后刷新，已收到的组队邀请可从消息中心打开。"
        reload={() => load.reload().catch(() => {})}>
        {rows?.length ? <ul className="divide-y rounded-[12px] border bg-card">
          {rows.map(row => <li key={row.id} className="flex flex-wrap items-center justify-between gap-3 p-4">
            <div className="min-w-0 space-y-1">
              <h2 className="break-words font-semibold">{row.service.name}</h2>
              <p className="text-sm text-muted-foreground">
                {row.service.fulfillment_provider_count === 2 ? "双陪" : "单陪"} · 截止 {date(row.expires_at)}
              </p>
            </div>
            <Button asChild variant="outline"><Link to={`/staff-auditions/${row.id}`}>查看委托</Link></Button>
          </li>)}
        </ul> : null}
      </LoadState>
    </div>
  )
}

function TeammatePicker({ path, value, onChange, disabled = false }: {
  path: string; value: StaffAuditionTeammate | null
  onChange: (value: StaffAuditionTeammate | null) => void; disabled?: boolean
}) {
  const [query, setQuery] = useState("")
  const [after, setAfter] = useState(0)
  const load = useLoad(() => api<{ items: StaffAuditionTeammate[]; next_after: number | null }>(
    `${path}teammates/?${new URLSearchParams({ q: query.trim(), after: String(after) })}`,
  ), [path, query, after])
  const choices = load.error ? [] : load.data?.items ?? []
  const locked = disabled || load.loading
  return (
    <div className="space-y-2">
      <Field label="搜索队友">
        <Input type="search" value={query} maxLength={50} placeholder="输入队友昵称" disabled={disabled} onChange={event => {
          setQuery(event.target.value)
          setAfter(0)
        }} />
      </Field>
      <Field label="选择队友">
        <select className="h-10 w-full rounded-md border bg-background px-2 text-sm" value={value?.account_id ?? ""}
          disabled={locked || !!load.error} onChange={event => {
            onChange(choices.find(row => String(row.account_id) === event.target.value) ?? null)
          }}>
          <option value="">{load.loading ? "正在读取队友…" : "请选择队友"}</option>
          {value && !choices.some(row => row.account_id === value.account_id) &&
            <option value={value.account_id}>{value.nickname}</option>}
          {choices.map(row => <option key={row.account_id} value={row.account_id}>{row.nickname}</option>)}
        </select>
      </Field>
      {load.error ? <Notice error>{load.error}{" "}<Button type="button" variant="link" className="h-auto p-0"
        disabled={disabled}
        onClick={() => void load.reload().catch(() => {})}>重试</Button></Notice>
        : !load.loading && !choices.length && <p className="text-sm text-muted-foreground">本页暂无合资格队友。</p>}
      {(after > 0 || load.data?.next_after) && <div className="flex flex-wrap gap-2">
        {after > 0 && <Button type="button" variant="outline" size="sm" disabled={locked}
          onClick={() => setAfter(0)}>回到首批</Button>}
        {load.data?.next_after != null && <Button type="button" variant="outline" size="sm" disabled={locked || !!load.error}
          onClick={() => setAfter(load.data?.next_after ?? 0)}>下一批队友</Button>}
      </div>}
    </div>
  )
}

export function StaffAuditionDetailPage() {
  const { auditionId } = useParams()
  const session = useSession("provider")
  const accountId = String(session.user?.id ?? "")
  if (!auditionId || !/^[1-9]\d*$/.test(auditionId)) return (
    <div className="space-y-5">
      <PageHeader title="代派试音" back="/staff-auditions" />
      <Notice error>委托编号无效，请返回列表查看。</Notice>
    </div>
  )
  return <StaffAuditionDetail key={`${session.sessionId}:${accountId}:${auditionId}`}
    auditionId={auditionId} accountId={accountId} />
}

function StaffAuditionDetail({ auditionId, accountId }: { auditionId: string; accountId: string }) {
  const path = `${entry}${auditionId}/`
  const guard = useViewGuard()
  const load = useLoad(async () => {
    const item = await api<StaffAuditionDetail>(path)
    if (String(item.id) !== auditionId) throw new Error("委托信息已变化，请刷新核对。")
    return item
  }, [path, auditionId, accountId])
  const audition = load.data
  const [action, setAction] = useState<StaffAuditionAction | null>(null)
  const [recording, setRecording] = useState<number | null>(null)
  const [recordingBusy, setRecordingBusy] = useState(false)
  const [partner, setPartner] = useState<StaffAuditionTeammate | null>(null)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const [actionError, setActionError] = useState("")
  const [review, setReview] = useState<Review | null>(null)
  const writing = useRef(false)
  const actionRef = useRef<StaffAuditionAction | null>(null)
  const expiryRef = useRef<HTMLDivElement>(null)
  const [, updateClock] = useState(0)
  const now = Date.now()
  const deadline = Date.parse(audition?.expires_at ?? "")
  const inWindow = audition?.status === "OPEN" && deadline > now
  const waitingDeadline = audition ? isStaffAuditionWaiting(audition.status) : false
  const status = resolveStaffAuditionStatus(audition, now)
  const fresh = !load.loading && !load.error && review === null
  const canWrite = !!accountId && inWindow && fresh
  const double = audition?.service.fulfillment_provider_count === 2
  const candidates = audition?.candidates.filter(row => row.members.some(member => String(member.account_id) === accountId)) ?? []
  const isLead = (row: StaffAuditionCandidate) => String(row.members[0]?.account_id) === accountId
  const mayConfirm = (row: StaffAuditionCandidate) => String(row.members[1]?.account_id) === accountId && !row.members[1]?.recording_submitted
  const hasApplication = candidates.some(isLead)
  const actionCheck = checkStaffAuditionAction({
    audition, action, accountId, fresh, now, auditionId: Number(auditionId),
  })
  const actionAllowed = actionCheck.allowed
  const actionIssue = actionCheck.reason
  const needsVoice = action?.kind !== "withdraw"
  const disabled = !actionAllowed || (needsVoice && (!recording || recordingBusy)) ||
    (action?.kind === "apply" && double && !partner)

  function resolveReview(state: Review, value: StaffAuditionDetail) {
    if (state.kind === "uncertain") {
      const decision = decideStaffAuditionRecovery(Number(auditionId), state.operation, value, accountId, Date.now())
      setReview(null)
      if (decision.outcome === "applied") {
        setAction(null)
        setActionError("")
        setRecording(null)
        setPartner(null)
        setFeedback({ text: decision.message })
        return
      }
      if (decision.outcome === "retry") {
        if (actionRef.current) setActionError(decision.message)
        else setFeedback({ text: decision.message, error: true })
        return
      }
      setAction(null)
      setActionError("")
      setFeedback({ text: decision.message, error: true })
      return
    }
    const decision = decideStaffAuditionConflict(Number(auditionId), state.action, value, accountId, Date.now())
    setReview(null)
    if (decision.outcome === "correctable") {
      if (actionRef.current) setActionError(correctableText(state.cause))
      else setFeedback({ text: appendNote(state.cause, "最新状态已刷新，可重新操作。"), error: true })
      return
    }
    if (decision.outcome === "expired") {
      setActionError("")
      setFeedback({ text: decision.message, error: true })
      return
    }
    setAction(null)
    setActionError("")
    setFeedback({ text: appendNote(state.cause, decision.message), error: true })
  }

  async function readFresh() {
    const value = await load.reload()
    if (!value) throw new Error("委托信息正在更新，请稍后刷新核对。")
    return value
  }

  async function refresh() {
    const current = guard()
    const pending = review
    if (pending) {
      const value = await readFresh()
      if (!current()) return
      setFeedback(null)
      resolveReview(pending, value)
      return
    }
    await load.reload()
    if (!current()) return
    setFeedback(null)
    setActionError("")
  }

  async function runReview(state: Review, current: () => boolean) {
    try {
      const value = await readFresh()
      if (!current()) return
      resolveReview(state, value)
    } catch {
      if (!current()) return
      setReview(state)
      setActionError("")
    }
  }

  useRefresh(refresh, ["site_message_update"])
  useEffect(() => {
    actionRef.current = action
  }, [action])
  useEffect(() => {
    if (!waitingDeadline) return
    const remaining = deadline - Date.now()
    if (!(remaining > 0)) return
    const timer = window.setTimeout(() => updateClock(value => value + 1), remaining)
    return () => window.clearTimeout(timer)
  }, [waitingDeadline, deadline])
  useEffect(() => {
    if (!action || inWindow) return
    const timer = window.setTimeout(() => expiryRef.current?.focus(), 0)
    return () => window.clearTimeout(timer)
  }, [action, inWindow])

  function start(next: StaffAuditionAction) {
    setRecording(null)
    setPartner(null)
    setFeedback(null)
    setActionError("")
    setAction(next)
  }

  function closeAction() {
    setAction(null)
    setActionError("")
  }

  async function submit() {
    if (!action || writing.current) return
    if (!(deadline > Date.now())) {
      updateClock(value => value + 1)
      return
    }
    if (!fresh || !audition || !canWrite || !actionAllowed) {
      if (review === null) setActionError(actionIssue || "请先刷新委托并核对最新状态后再操作。")
      return
    }
    const currentAction = action
    const operation = buildOperation(currentAction, recording, partner, double)
    if (!operation) {
      setActionError(currentAction.kind === "apply" && double ? "请选择队友后再提交。" : "请选择本人录音后再提交。")
      return
    }
    if (recordingBusy) {
      setActionError("录音正在上传，请稍候再提交。")
      return
    }
    const current = guard()
    writing.current = true
    setBusy(true)
    setActionError("")
    try {
      let latest: StaffAuditionDetail
      try {
        latest = await readFresh()
      } catch (cause) {
        if (!current()) return
        const causeText = message(cause)
        setActionError(appendNote(
          causeText ? `提交前读取最新委托失败（${trimEnd(causeText)}）` : "提交前读取最新委托失败",
          "未提交本次操作，请刷新核对后再操作。",
        ))
        return
      }
      if (!current()) return
      const checkedAt = Date.now()
      const decision = decideStaffAuditionConflict(Number(auditionId), currentAction, latest, accountId, checkedAt)
      if (decision.outcome !== "correctable") {
        setReview(null)
        if (decision.outcome === "expired") {
          setActionError("")
          setFeedback({ text: appendNote(decision.message, "未提交本次操作。"), error: true })
          return
        }
        const latestDeadline = Date.parse(latest.expires_at)
        const latestOpen = latest.status === "OPEN" && Number.isFinite(latestDeadline) && latestDeadline > checkedAt
        if (latestOpen) {
          setActionError(appendNote(decision.message, "未提交本次操作。"))
        } else {
          setActionError("")
          setFeedback({ text: appendNote(decision.message, "未提交本次操作。"), error: true })
        }
        return
      }
      const suffix = currentAction.kind === "apply" ? "candidates/" : `candidates/${currentAction.id}/${currentAction.kind}/`
      const data = operation.kind === "withdraw" ? {}
        : operation.kind === "confirm" ? { recording_id: operation.recordingId }
        : { recording_id: operation.recordingId, ...(operation.partnerId === null ? {} : { partner_id: operation.partnerId }) }
      const row = await api<StaffAuditionCandidate>(`${path}${suffix}`, { method: "POST", data })
      if (!current()) return
      if (!matchesStaffAuditionResult(operation, row, accountId)) {
        await runReview({ kind: "uncertain", operation, cause: "服务返回的报名状态待核对" }, current)
        return
      }
      const text = operation.kind === "withdraw" ? "已撤回报名"
        : operation.kind === "confirm" ? "已确认并提交本人录音" : "已提交报名"
      const success = `${text} · 报名 #${row.id}`
      setReview(null)
      setAction(null)
      setActionError("")
      setRecording(null)
      setPartner(null)
      setFeedback({ text: success })
      void load.reload().catch(() => {
        if (current()) setFeedback({ text: `${success}；委托状态刷新失败，请重新加载核对，勿重复提交。` })
      })
    } catch (cause) {
      if (!current()) return
      const kind = classifyStaffAuditionFailure(cause, currentAction.kind)
      const causeText = message(cause)
      if (kind === "uncertain") {
        await runReview({ kind: "uncertain", operation, cause: causeText }, current)
        return
      }
      if (kind === "conflict") {
        await runReview({ kind: "definite", action: currentAction, cause: causeText }, current)
        return
      }
      if (kind === "expired") {
        setReview(null)
        setActionError("")
        load.setData(previous => previous && previous.id === Number(auditionId) ? { ...previous, status: "EXPIRED" } : previous)
        setFeedback({ text: appendNote(causeText || "委托已超时", "可返回查看原报名。"), error: true })
        void load.reload().catch(() => {})
        return
      }
      if (kind === "correctable") {
        setReview(null)
        setActionError(correctableText(causeText))
        void load.reload().catch(() => {})
        return
      }
      if (kind === "retryable") {
        setReview(null)
        setActionError(causeText)
        return
      }
      setReview(null)
      setAction(null)
      setActionError("")
      setFeedback({ text: causeText, error: true })
      void load.reload().catch(() => {})
    } finally {
      writing.current = false
      if (current()) setBusy(false)
    }
  }

  const title = action?.kind === "withdraw" ? "撤回报名" : action?.kind === "confirm" ? "确认组队邀请" : "提交试音报名"
  const closedNotice = status === "CONFIRMED" ? "委托已确认，等待客服派单，无法继续此操作。"
    : status === "EXECUTED" ? "委托已派单，无法继续此操作。"
    : status === "CANCELLED" ? "委托已撤回，无法继续此操作。"
    : "本次委托已结束，可返回查看原报名。"
  return (
    <div className="space-y-5">
      <PageHeader title="试音委托" back="/staff-auditions">
        <Button variant="outline" disabled={load.loading || busy} onClick={() => void refresh().catch(() => {})}>刷新委托</Button>
      </PageHeader>
      <Notice error={feedback?.error} tone="success">{feedback?.text}</Notice>
      {review && !action && <Notice error>
        {reviewMessage(review)}{" "}
        <Button type="button" variant="link" className="h-auto p-0" disabled={load.loading || busy}
          onClick={() => void refresh().catch(() => {})}>刷新核对</Button>
      </Notice>}
      <LoadState loading={load.loading} error={load.error} hasData={!!audition} reload={() => refresh().catch(() => {})}>
        {audition && <>
          <section className="space-y-2 rounded-[12px] border bg-card p-4 sm:p-5">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <h2 className="min-w-0 break-words text-lg font-semibold">{audition.service.name}</h2>
              <Status value={status ?? ""} label={statusLabels[status ?? ""] ?? "状态待核对"} tone={inWindow ? "info" : undefined} />
            </div>
            <p className="text-sm text-muted-foreground">委托 #{audition.id} · {double ? "双陪" : "单陪"} · 截止 {date(audition.expires_at)}</p>
            {inWindow && !hasApplication && <Button className="h-11" disabled={!canWrite || busy} onClick={() => start({ kind: "apply" })}>用本人录音报名</Button>}
          </section>
          {candidates.length > 0 && <ul aria-label="本人报名与组队邀请" className="divide-y rounded-[12px] border bg-card">
            {candidates.map(row => <li key={row.id} className="space-y-3 p-4 sm:p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="font-semibold">{isLead(row) ? "我的报名" : "队友邀请"} #{row.id}</h3>
                <Status value={row.withdrawn ? "WITHDRAWN" : row.ready ? "COMPLETED" : "WAITING"}
                  label={row.withdrawn ? "已撤回" : row.ready ? "录音已齐" : "录音待齐"} />
              </div>
              {!row.withdrawn && <ul className="space-y-1 text-sm text-muted-foreground">
                {row.members.map(member => <li key={member.account_id} className="break-words">
                  {String(member.account_id) === accountId ? "本人" : member.nickname || "队友"} · {member.recording_submitted ? "录音已提交" : "录音未提交"}
                </li>)}
              </ul>}
              {inWindow && !row.withdrawn && <div className="flex flex-wrap gap-2">
                {mayConfirm(row) && <Button className="h-11" disabled={!canWrite || busy} onClick={() => start({ kind: "confirm", id: row.id })}>确认并提交本人录音</Button>}
                <Button className="h-11" variant="outline" disabled={!canWrite || busy} onClick={() => start({ kind: "withdraw", id: row.id })}>撤回报名</Button>
              </div>}
            </li>)}
          </ul>}
        </>}
      </LoadState>
      {action && audition && <Confirm open title={title}
        description={action.kind === "withdraw" ? `撤回报名 #${action.id} 后，这条报名将退出本次试音。`
          : action.kind === "confirm" ? "请选择本人的录音，完成自己的报名席位。"
          : double ? "提交本人录音后，队友需从消息中心确认并提交录音。" : "请选择本人的录音提交报名。"}
        label={action.kind === "withdraw" ? "确认撤回" : action.kind === "confirm" ? "确认并提交录音" : double ? "提交并邀请队友" : "提交报名"}
        confirmVariant={action.kind === "withdraw" ? "destructive" : "default"}
        contentClassName="sm:max-w-md" busy={busy} disabled={disabled} onClose={closeAction} onConfirm={() => void submit()}>
        {!inWindow ? (
          <div ref={expiryRef} tabIndex={-1} className="outline-none">
            <Notice>{closedNotice}{" "}
              <Button type="button" variant="link" className="h-auto p-0" disabled={load.loading || busy}
                onClick={() => void refresh().catch(() => {})}>刷新核对</Button>
            </Notice>
          </div>
        ) : <>
          {review ? <Notice error>
            {reviewMessage(review)}{" "}
            <Button type="button" variant="link" className="h-auto p-0" disabled={load.loading || busy}
              onClick={() => void refresh().catch(() => {})}>刷新核对</Button>
          </Notice> : actionError ? <Notice error>{actionError}</Notice> : null}
          {!review && !actionAllowed && actionIssue && actionIssue !== actionError && (
            <Notice error>
              {actionIssue}{" "}
              {!fresh && !load.loading && <Button type="button" variant="link" className="h-auto p-0" disabled={busy}
                onClick={() => void refresh().catch(() => {})}>刷新核对</Button>}
            </Notice>
          )}
          {load.loading && <p role="status" className="text-sm text-muted-foreground">正在读取委托最新状态…</p>}
          {action.kind === "apply" && double && <TeammatePicker path={path} value={partner} onChange={setPartner}
            disabled={!actionAllowed || busy || review !== null} />}
          {needsVoice && <VoicePicker value={recording} onChange={setRecording} onBusyChange={setRecordingBusy}
            disabled={!actionAllowed || busy || review !== null} />}
        </>}
      </Confirm>}
    </div>
  )
}
