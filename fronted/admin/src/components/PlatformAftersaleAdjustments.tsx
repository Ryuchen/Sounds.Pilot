import { useMemo, useState } from "react"
import { HUNDREDTH_COIN_UNIT, randomUuid, useResource } from "@pilot/shared"
import { MutationDialog } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { PlatformRequestError, platformRequest, platformSession, type PlatformStore } from "@/lib/platform-session"

type Status = "PENDING" | "APPROVED" | "REJECTED"
type Decision = "APPROVE" | "REJECT"
type Row = {
  id: number
  case_id: number
  order_id: number
  provider_account_id: number
  income_transaction_id: number
  adjustment_transaction_id: number | null
  amount: number
  coin_units_per_coin: number
  offline_reference: string
  reason: string
  decision_reason: string
  decided_at: string | null
  status: Status
}

type Selection = { store: string; rowId: number; decision: Decision }
type Pending = Selection & { reason: string; client_request_id: string }

const states: Record<Status, string> = { PENDING: "待审核", APPROVED: "已通过", REJECTED: "已驳回" }

function readPending(key: string): Pending[] {
  const items: unknown = JSON.parse(sessionStorage.getItem(key) ?? "[]")
  if (!Array.isArray(items) || items.some((value: Pending) => !value ||
        typeof value.store !== "string" || !/^[a-z][a-z0-9-]{0,47}$/.test(value.store)
      || !Number.isSafeInteger(value.rowId) || value.rowId < 1
      || !["APPROVE", "REJECT"].includes(value.decision) || typeof value.reason !== "string"
      || value.reason.length < 2 || value.reason.length > 255
      || typeof value.client_request_id !== "string" || !/^[a-f0-9-]{36}$/i.test(value.client_request_id)))
    throw new Error("浏览器中的原审核编号无法核对")
  return items
}

export function PlatformAftersaleAdjustments({ stores, revision }: { stores: PlatformStore[]; revision: number }) {
  const [store, setStore] = useState("")
  const [storageVersion, setStorageVersion] = useState(0)
  const session = platformSession()
  const canRead = stores.some(row => row.slug === store)
  const key = session && canRead ? `pilot:platform-aftersale-review:${session.profile.id}:${session.sessionId}:${store}` : ""
  const intent = useMemo(() => {
    try {
      const pending = key ? readPending(key) : []
      if (pending.some(item => item.store !== store)) throw new Error("原审核门店不匹配")
      return { pending, error: "" }
    }
    catch { return { pending: [], error: "原审核记录无法读取，请先核对已有审核结果。" } }
    // storageVersion 只用来在本地原审核记录变化后重新读取，不参与计算
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, store, storageVersion])
  const [status, setStatus] = useState<Status>("PENDING")
  const [page, setPage] = useState(1)
  const [selection, setSelection] = useState<Selection | null>(null)
  const [reason, setReason] = useState("")
  const [notice, setNotice] = useState("")
  const readKey = `${revision}:${store}:${status}:${page}`
  const load = useResource(async () => canRead ? {
    key: readKey, page: await platformRequest<{ total: number; results: Row[] }>(
      `aftersale-adjustments/${encodeURIComponent(store)}?status=${status}&page=${page}`),
  } : null, [readKey, canRead])
  const data = !load.loading && !load.error && load.data?.key === readKey ? load.data.page : null
  const original = intent.pending.find(row => row.store === selection?.store && row.rowId === selection?.rowId)
  const selectedStore = stores.find(row => row.slug === selection?.store)
  const selectedRow = selection?.store === store ? data?.results.find(row => row.id === selection.rowId) : undefined

  function open(next: Selection, initialReason = "") {
    setSelection(next)
    setReason(initialReason)
    setNotice("")
  }

  async function submit() {
    if (!selection || !selectedStore || !key) throw new Error("请重新核对财务授权")
    const previous = readPending(key)
    const saved = previous.find(row => row.store === selection.store && row.rowId === selection.rowId)
    if (saved && saved.decision !== selection.decision)
      throw new Error("已有一笔审核结果待核对")
    if (reason.trim().length < 2) throw new Error("请填写审核原因")
    const pending = saved ?? { ...selection, reason: reason.trim(), client_request_id: randomUuid() }
    if (!saved) sessionStorage.setItem(key, JSON.stringify([...previous, pending]))
    setStorageVersion(value => value + 1)
    function release() {
      const remaining = readPending(key).filter(item => item.client_request_id !== pending.client_request_id)
      if (remaining.length) sessionStorage.setItem(key, JSON.stringify(remaining))
      else sessionStorage.removeItem(key)
      setStorageVersion(value => value + 1)
    }
    let row: Row
    try {
      row = await platformRequest<Row>(`aftersale-adjustments/${encodeURIComponent(pending.store)}/${pending.rowId}/review`, {
        method: "POST", data: { decision: pending.decision, reason: pending.reason, client_request_id: pending.client_request_id },
      })
    } catch (cause) {
      if (cause instanceof PlatformRequestError && ["AFTERSALE_ADJUSTMENT_APPROVAL_REFUSED",
        "AFTERSALE_ADJUSTMENT_ALREADY_REVIEWED"].includes(cause.code ?? "")) {
        release()
        if (cause.code === "AFTERSALE_ADJUSTMENT_ALREADY_REVIEWED") void load.reload()
      }
      throw cause
    }
    const approved = pending.decision === "APPROVE"
    if (row.id !== pending.rowId || row.decision_reason !== pending.reason || row.status !== (approved ? "APPROVED" : "REJECTED")
        || (approved ? !Number.isSafeInteger(row.adjustment_transaction_id) || Number(row.adjustment_transaction_id) <= 0
          : row.adjustment_transaction_id !== null))
      throw new Error("原审核回执暂不可核对，请保留原编号")
    release()
    setNotice(approved ? `已通过，扣账流水 #${row.adjustment_transaction_id}` : "已驳回该申请")
    void load.reload()
  }

  return <section className="saas-section space-y-4" aria-label="售后收益调账审核">
    <h2 className="text-lg font-semibold">售后收益调账审核</h2>
    {intent.error && <p role="alert">{intent.error}</p>}
    {notice && <p role="status">{notice}</p>}
    {intent.pending.map(item => <div key={item.client_request_id} className="flex items-center gap-3 rounded-md border p-3">
      <span>原审核 #{item.rowId} · {item.client_request_id} 待核对</span>
      <Button variant="outline" size="sm" onClick={() => open(item, item.reason)}>重试原审核</Button>
    </div>)}
    <div className="flex flex-wrap gap-3">
      <label className="space-y-1 text-sm"><span className="block">门店</span>
        <select name="store" className="h-9 rounded-md border bg-background px-3" value={store}
          onChange={event => { setStore(event.target.value); setPage(1) }}>
          <option value="">请选择</option>
          {stores.map(row => <option key={row.slug} value={row.slug}>{row.name}</option>)}
        </select>
      </label>
      <label className="space-y-1 text-sm"><span className="block">审核状态</span>
        <select name="review_status" className="h-9 rounded-md border bg-background px-3" value={status}
          onChange={event => { setStatus(event.target.value as Status); setPage(1) }}>
          {Object.entries(states).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
    </div>
    {canRead && load.loading && <p role="status">正在读取调账申请…</p>}
    {canRead && <ReadErrorNotice error={load.error?.message || ""} hasSnapshot={false} retry={load.reload} />}
    {data?.results.length === 0 && <p>该门店暂无此状态的申请。</p>}
    {!!data?.results.length && <div className="overflow-auto rounded-md border">
      <table className="w-full text-left text-sm">
        <thead><tr className="border-b">
          <th scope="col" className="p-3">申请与原流水</th><th scope="col">拟扣店币</th>
          <th scope="col">线下凭证</th><th scope="col">审核结果</th>
        </tr></thead>
        <tbody>{data.results.map(row => <tr key={row.id} className="border-b last:border-0">
          <td className="p-3">申请 #{row.id} · 工单 #{row.case_id}<br />账号 #{row.provider_account_id} · 原流水 #{row.income_transaction_id}</td>
          <td>{row.coin_units_per_coin === HUNDREDTH_COIN_UNIT ? amountToPilotCoin(row.amount, HUNDREDTH_COIN_UNIT) : "待核对"}</td>
          <td>{row.offline_reference}<br />{row.reason}</td>
          <td>{row.status === "PENDING" ? <div className="flex gap-2">
            <Button size="sm" disabled={intent.pending.some(item => item.rowId === row.id) || !!intent.error} onClick={() => open({store, rowId: row.id, decision: "APPROVE"})}>通过</Button>
            <Button size="sm" variant="outline" disabled={intent.pending.some(item => item.rowId === row.id) || !!intent.error} onClick={() => open({store, rowId: row.id, decision: "REJECT"})}>驳回</Button>
          </div> : <>{states[row.status]} · {formatDateTime(row.decided_at)}<br />{row.decision_reason}
            {row.adjustment_transaction_id && <p>扣账流水 #{row.adjustment_transaction_id}</p>}</>}</td>
        </tr>)}</tbody>
      </table>
    </div>}
    {data && (page > 1 || page * 30 < data.total) && <div className="flex items-center gap-3">
      <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage(value => value - 1)}>上一页</Button>
      <span>第 {page} 页</span>
      <Button variant="outline" size="sm" disabled={page * 30 >= data.total} onClick={() => setPage(value => value + 1)}>下一页</Button>
    </div>}
    {selection && selectedStore && <MutationDialog title={selection.decision === "APPROVE" ? "通过收益调账" : "驳回收益调账"}
      description={`${selectedStore.name} · 申请 #${selection.rowId}${selectedRow ? ` · 账号 #${selectedRow.provider_account_id}` : ""}`}
      onClose={() => setSelection(null)} onSubmit={submit}
      submitText={original ? "重试原审核" : selection.decision === "APPROVE" ? "确认扣账" : "确认驳回"}>
      {selectedRow && <p>原流水 #{selectedRow.income_transaction_id} · 线下凭证 {selectedRow.offline_reference} · 拟扣 {amountToPilotCoin(selectedRow.amount, HUNDREDTH_COIN_UNIT)} 店币</p>}
      <label className="block space-y-2"><span className="block">审核原因</span>
        <Textarea name="reason" required minLength={2} maxLength={255} readOnly={!!original} value={reason}
          onChange={event => setReason(event.target.value)} />
      </label>
    </MutationDialog>}
  </section>
}
