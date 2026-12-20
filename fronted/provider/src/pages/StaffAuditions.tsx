import { useEffect, useRef, useState } from "react"
import { Link, useParams } from "react-router"
import { useSession } from "@pilot/shared"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Confirm, Field, LoadState, Notice, PageHeader, Status } from "@/components/provider-ui"
import { VoicePicker } from "@/components/VoicePicker"
import { api, date, message, useLoad, useRefresh, useViewGuard } from "@/lib/provider"

const entry = "/orders/staff-auditions/"

type Audition = {
  id: number
  status: string
  service: { name: string; fulfillment_provider_count: number }
  expires_at: string
}
type Candidate = {
  id: number
  members: { account_id: number; nickname: string; recording_submitted: boolean }[]
  ready: boolean
  withdrawn: boolean
}
type AuditionDetail = Audition & { candidates: Candidate[] }
type Teammate = { account_id: number; nickname: string }
type Action = { kind: "apply" } | { kind: "confirm" | "withdraw"; id: number }

const statusLabels: Record<string, string> = {
  REQUESTED: "待客服开启",
  OPEN: "报名开放",
  CONFIRMED: "待客服派单",
  EXECUTED: "已派单",
  CANCELLED: "委托已撤回",
  EXPIRED: "委托已超时",
}

export function StaffAuditionsPage() {
  const { sessionId } = useSession("provider")
  const load = useLoad(() => api<Audition[]>(entry), [sessionId])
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

function TeammatePicker({ path, value, onChange }: {
  path: string; value: Teammate | null; onChange: (value: Teammate | null) => void
}) {
  const [query, setQuery] = useState("")
  const [after, setAfter] = useState(0)
  const load = useLoad(() => api<{ items: Teammate[]; next_after: number | null }>(
    `${path}teammates/?${new URLSearchParams({ q: query.trim(), after: String(after) })}`,
  ), [path, query, after])
  const choices = load.error ? [] : load.data?.items ?? []
  return (
    <div className="space-y-2">
      <Field label="搜索队友">
        <Input type="search" value={query} maxLength={50} placeholder="输入队友昵称" onChange={event => {
          setQuery(event.target.value)
          setAfter(0)
        }} />
      </Field>
      <Field label="选择队友">
        <select className="h-10 w-full rounded-md border bg-background px-2 text-sm" value={value?.account_id ?? ""}
          disabled={load.loading || !!load.error} onChange={event => {
            onChange(choices.find(row => String(row.account_id) === event.target.value) ?? null)
          }}>
          <option value="">{load.loading ? "正在读取队友…" : "请选择队友"}</option>
          {value && !choices.some(row => row.account_id === value.account_id) &&
            <option value={value.account_id}>{value.nickname}</option>}
          {choices.map(row => <option key={row.account_id} value={row.account_id}>{row.nickname}</option>)}
        </select>
      </Field>
      {load.error ? <Notice error>{load.error}{" "}<Button type="button" variant="link" className="h-auto p-0"
        onClick={() => void load.reload().catch(() => {})}>重试</Button></Notice>
        : !load.loading && !choices.length && <p className="text-sm text-muted-foreground">本页暂无合资格队友。</p>}
      {(after > 0 || load.data?.next_after) && <div className="flex flex-wrap gap-2">
        {after > 0 && <Button type="button" variant="outline" size="sm" disabled={load.loading} onClick={() => setAfter(0)}>回到首批</Button>}
        {load.data?.next_after != null && <Button type="button" variant="outline" size="sm" disabled={load.loading || !!load.error}
          onClick={() => setAfter(load.data?.next_after ?? 0)}>下一批队友</Button>}
      </div>}
    </div>
  )
}

export function StaffAuditionDetailPage() {
  const { auditionId } = useParams()
  const session = useSession("provider")
  if (!auditionId || !/^[1-9]\d*$/.test(auditionId)) return (
    <div className="space-y-5">
      <PageHeader title="代派试音" back="/staff-auditions" />
      <Notice error>委托编号无效，请返回列表查看。</Notice>
    </div>
  )
  return <StaffAuditionDetail key={`${session.sessionId}:${auditionId}`} auditionId={auditionId} accountId={String(session.user?.id ?? "")} />
}

function StaffAuditionDetail({ auditionId, accountId }: { auditionId: string; accountId: string }) {
  const path = `${entry}${auditionId}/`
  const guard = useViewGuard()
  const load = useLoad(() => api<AuditionDetail>(path), [path])
  const audition = load.error ? null : load.data
  const [action, setAction] = useState<Action | null>(null)
  const [recording, setRecording] = useState<number | null>(null)
  const [recordingBusy, setRecordingBusy] = useState(false)
  const [partner, setPartner] = useState<Teammate | null>(null)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean } | null>(null)
  const writing = useRef(false)
  const [, updateClock] = useState(0)
  function refresh() {
    setFeedback(null)
    return load.reload()
  }
  useRefresh(refresh, ["site_message_update"])
  const deadline = Date.parse(audition?.expires_at ?? "")
  useEffect(() => {
    const remaining = deadline - Date.now()
    if (audition?.status !== "OPEN" || !(remaining > 0)) return
    const timer = window.setTimeout(() => updateClock(value => value + 1), remaining)
    return () => window.clearTimeout(timer)
  }, [audition?.status, deadline])

  const inWindow = audition?.status === "OPEN" && deadline > Date.now()
  const status = audition?.status === "OPEN" && !inWindow ? "EXPIRED" : audition?.status
  const canWrite = !!accountId && inWindow && !load.loading
  const double = audition?.service.fulfillment_provider_count === 2
  const candidates = audition?.candidates.filter(row => row.members.some(member => String(member.account_id) === accountId)) ?? []
  const isLead = (row: Candidate) => String(row.members[0]?.account_id) === accountId
  const mayConfirm = (row: Candidate) => String(row.members[1]?.account_id) === accountId && !row.members[1]?.recording_submitted
  const hasApplication = candidates.some(isLead)
  const target = action && action.kind !== "apply" ? candidates.find(row => row.id === action.id) : null
  const actionAllowed = canWrite && (action?.kind === "apply" ? !hasApplication
    : !!target && !target.withdrawn && (action?.kind === "withdraw" || mayConfirm(target)))
  const needsVoice = action?.kind !== "withdraw"
  const disabled = !actionAllowed || (needsVoice && (!recording || recordingBusy)) ||
    (action?.kind === "apply" && double && !partner)

  function start(next: Action) {
    setRecording(null)
    setPartner(null)
    setFeedback(null)
    setAction(next)
  }

  async function submit() {
    if (!action || disabled || writing.current || deadline <= Date.now()) return
    const current = guard()
    writing.current = true
    setBusy(true)
    try {
      const suffix = action.kind === "apply" ? "candidates/" : `candidates/${action.id}/${action.kind}/`
      const data = action.kind === "withdraw" ? {} : {
        recording_id: recording,
        ...(action.kind === "apply" && double ? { partner_id: partner?.account_id } : {}),
      }
      const row = await api<Candidate>(`${path}${suffix}`, { method: "POST", data })
      if (!current()) return
      setAction(null)
      const text = action.kind === "withdraw" ? "已撤回报名" : action.kind === "confirm" ? "已确认并提交本人录音"
        : "已提交报名"
      setFeedback({ text: `${text} · 报名 #${row.id}` })
    } catch (cause) {
      if (!current()) return
      setAction(null)
      setFeedback({ text: message(cause), error: true })
    } finally {
      writing.current = false
      if (current()) {
        setBusy(false)
        void load.reload().catch(() => {})
      }
    }
  }

  const title = action?.kind === "withdraw" ? "撤回报名" : action?.kind === "confirm" ? "确认组队邀请" : "提交试音报名"
  return (
    <div className="space-y-5">
      <PageHeader title="试音委托" back="/staff-auditions">
        <Button variant="outline" disabled={load.loading || busy} onClick={() => void refresh().catch(() => {})}>刷新委托</Button>
      </PageHeader>
      <Notice error={feedback?.error} tone="success">{feedback?.text}</Notice>
      <LoadState loading={load.loading} error={load.error} hasData={!!audition} reload={() => load.reload().catch(() => {})}>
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
        contentClassName="sm:max-w-md" busy={busy} disabled={disabled} onClose={() => setAction(null)} onConfirm={() => void submit()}>
        {inWindow ? <>
          {action.kind === "apply" && double && <TeammatePicker path={path} value={partner} onChange={setPartner} />}
          {needsVoice && <VoicePicker value={recording} onChange={setRecording} onBusyChange={setRecordingBusy} />}
        </> : <Notice>本次委托已结束，可返回查看原报名。</Notice>}
      </Confirm>}
    </div>
  )
}
