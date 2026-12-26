import { useEffect, useId, useRef, useState, type FormEvent } from "react"
import { Button } from "@pilot/shared/ui/button"
import { Textarea } from "@pilot/shared/ui/textarea"
import { api, date, requestId, useLoad } from "./ui"

type RoomObjection = {
  id: number
  order_id: number
  reason: string
  status: string
  created_at: string
  resolved_at: string | null
  resolution: string | null
  confirmation_ready: boolean | null
  remaining_microseconds: number | null
  resolution_proposal_id: number | null
}
type ObjectionPage = { list: RoomObjection[]; total: number; page: number; page_size: number }

function statusText(status: string) {
  if (status === "OPEN") return "处理中"
  if (status === "RESOLVED") return "已处理"
  return status || "未知状态"
}

function remainingPhrase(microseconds: number) {
  if (!Number.isFinite(microseconds) || microseconds <= 0) return "剩余时间已到时"
  if (microseconds < 1_000_000) return "剩余不足 1 秒"
  const totalSeconds = Math.floor(microseconds / 1_000_000)
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  const duration = minutes === 0 ? `${seconds} 秒` : seconds === 0 ? `${minutes} 分钟` : `${minutes} 分 ${seconds} 秒`
  return `剩余约 ${duration}`
}

function confirmationNote(row: RoomObjection) {
  if (row.status === "OPEN") {
    if (row.remaining_microseconds === null) return ""
    return `结单确认已暂停（${remainingPhrase(row.remaining_microseconds)}）`
  }
  if (row.status !== "RESOLVED") return ""
  if (row.confirmation_ready === true)
    return row.remaining_microseconds === null
      ? "已恢复剩余确认计时"
      : `已恢复剩余确认计时（${remainingPhrase(row.remaining_microseconds)}）`
  if (row.confirmation_ready === false) return "原确认计时已失效，需陪玩重新提交结单申请核实"
  return ""
}

export function RoomObjectionSection({ orderId, status, hasOpenObjection, onChanged }: {
  orderId: number
  status: string
  hasOpenObjection: boolean
  onChanged: () => void
}) {
  const [page, setPage] = useState(1)
  const [reason, setReason] = useState("")
  const [clientRequestId, setClientRequestId] = useState(() => requestId("room-objection"))
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")
  const reasonId = useId()
  const hintId = useId()
  const inFlight = useRef(false)
  const path = `/orders/orders/${orderId}/room/objections/`
  const load = useLoad(async () => {
    const result = await api.get<ObjectionPage>(`${path}?page=${page}`)
    return {
      list: Array.isArray(result?.list) ? result.list : [],
      total: typeof result?.total === "number" ? result.total : 0,
      page: typeof result?.page === "number" ? result.page : page,
      page_size:
        typeof result?.page_size === "number" && result.page_size > 0
          ? result.page_size
          : 10,
    }
  }, [orderId, page])
  const snapshot = load.data
  const rows = snapshot?.list ?? []
  const openRow = rows.find(row => row.status === "OPEN")
  const pausedRow = openRow && openRow.remaining_microseconds !== null ? openRow : null
  const hasOpen = hasOpenObjection || !!openRow
  const canSubmit = (status === "GRABBED" || status === "IN_SERVICE") && !hasOpen && !load.loading && !load.error
  const onChangedRef = useRef(onChanged)

  useEffect(() => {
    onChangedRef.current = onChanged
  }, [onChanged])
  useEffect(() => {
    if (openRow && !hasOpenObjection) onChangedRef.current()
  }, [openRow, hasOpenObjection])

  function changeReason(value: string) {
    setReason(value)
    setClientRequestId(requestId("room-objection"))
    setError("")
    setNotice("")
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (inFlight.current) return
    const trimmed = reason.trim()
    if (!trimmed) {
      setError("请填写异议原因。")
      return
    }
    if (trimmed.length > 1000) {
      setError("异议原因最多 1000 字。")
      return
    }
    inFlight.current = true
    setSubmitting(true)
    setError("")
    setNotice("")
    try {
      await api.post<RoomObjection>(path, { reason: trimmed, client_request_id: clientRequestId })
      setReason("")
      setClientRequestId(requestId("room-objection"))
      setNotice("异议已提交，等待客服处理。")
      setPage(1)
      if (page === 1) load.reload()
      onChangedRef.current()
    } catch (cause) {
      const failure = cause as { status?: number; errorCode?: string; message?: string } | null
      setError(failure?.message || "异议提交失败，请重试。")
      if (failure?.errorCode === "OBJECTION_OPEN") {
        load.reload()
        onChangedRef.current()
      } else if (failure?.errorCode === "REQUEST_CONFLICT") {
        setClientRequestId(requestId("room-objection"))
      }
    } finally {
      inFlight.current = false
      setSubmitting(false)
    }
  }

  return <section aria-label="房间异议" className="space-y-2">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h3 className="font-medium">房间异议</h3>
      <Button type="button" variant="outline" disabled={load.loading} onClick={load.reload}>刷新异议记录</Button>
    </div>
    {hasOpen && <div role="status" className="space-y-1 rounded-[8px] border p-3">
      <p className="font-medium">房间异议尚未处理，处理期间不能确认结单。</p>
      <p className="boss-muted">
        {pausedRow
          ? `结单确认已暂停（${remainingPhrase(pausedRow.remaining_microseconds ?? 0)}），请等待客服处理。`
          : "请联系订单客服处理。"}
      </p>
    </div>}
    {load.loading && !snapshot && <p role="status" className="boss-muted">正在读取房间异议记录…</p>}
    {load.loading && snapshot && <p role="status" className="boss-muted">正在更新房间异议记录…</p>}
    {load.error && <div role="alert" className="space-y-2 rounded-[8px] border p-3">
      <p className="text-destructive">{load.error}。请重新读取后核对。</p>
      <Button type="button" variant="outline" disabled={load.loading} onClick={load.reload}>重新读取异议记录</Button>
    </div>}
    {!load.loading && !load.error && snapshot && rows.length === 0 && <p className="boss-muted">暂无房间异议记录</p>}
    {rows.map(row => {
      const note = confirmationNote(row)
      return <article key={row.id} className="space-y-2 rounded-[8px] border p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="font-medium">异议 {row.id} · {statusText(row.status)}</p>
          <p className="boss-muted">提交于 {date(row.created_at)}</p>
        </div>
        <p className="whitespace-pre-wrap break-words">{row.reason}</p>
        {note && <p className={row.status === "OPEN" ? "font-medium" : "boss-muted"}>{note}</p>}
        {row.status === "RESOLVED" && row.resolution && <p className="whitespace-pre-wrap break-words">客服处理结果 · {row.resolution}</p>}
        {row.status === "RESOLVED" && row.resolved_at && <p className="boss-muted">处理于 {date(row.resolved_at)}</p>}
      </article>
    })}
    {snapshot && snapshot.total > snapshot.page_size && <nav aria-label="房间异议分页" className="flex items-center justify-between gap-3">
      <Button type="button" variant="outline" disabled={load.loading || page <= 1} onClick={() => setPage(value => value - 1)}>上一页</Button>
      <span className="boss-muted">第 {snapshot.page} 页 · 共 {snapshot.total} 条</span>
      <Button type="button" variant="outline" disabled={load.loading || page * snapshot.page_size >= snapshot.total} onClick={() => setPage(value => value + 1)}>下一页</Button>
    </nav>}
    {canSubmit && <form className="space-y-2 rounded-[8px] border p-3" onSubmit={event => { void submit(event) }}>
      <label htmlFor={reasonId} className="block font-medium">提出房间异议</label>
      <p className="boss-muted">对房间服务或结单有疑问可提交客服处理。处理期间不能确认结单，进行中的确认计时会暂停。</p>
      <Textarea
        id={reasonId}
        name="reason"
        value={reason}
        maxLength={1000}
        disabled={submitting}
        aria-describedby={`${hintId}-count ${hintId}-hint`}
        placeholder="请写明异议原因"
        onChange={event => changeReason(event.target.value)}
      />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span id={`${hintId}-count`} className="boss-muted">{reason.length}/1000</span>
        <Button type="submit" disabled={submitting}>{submitting ? "正在提交…" : "提交异议"}</Button>
      </div>
      <p id={`${hintId}-hint`} className="boss-muted">提交后客服会核对处理，处理结果会显示在异议记录中。</p>
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {notice && <p role="status" className="boss-muted">{notice}</p>}
    </form>}
  </section>
}
