import { useRef, useState, type FormEvent } from "react"
import { apiErrorMessage, formatRmbFen, getSession, getStoreSlug, useSession } from "@pilot/shared"
import { request } from "@/api/request"
import { formatDateTime } from "@/lib/format"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { DataTable, Feedback, Pagination, Status, useLoad } from "@/components/business"

const receipts = "/wallets/wechat-recharge-receipts/"
const originalPath = (id: string | number) => `/wallets/wechat-recharge-orders/${id}/reconcile/`

type OrderStatus = "UNSUBMITTED" | "PENDING" | "UNPAID" | "RETRYABLE" | "AWAITING_STAFF" | "POSTED" | "REFUNDED" | "CLOSED" | "REVIEW"
type Original = {
  id: number; amount_fen: number; paid_fen: number | null; buyer_account_no: string
  wechat_transaction_id: string | null; status: OrderStatus
}
type PendingReceipt = {
  intent_id: number; paid_fen: number | null; buyer_account_no: string
  wechat_transaction_id: string | null; paid_at: string | null; status: OrderStatus
}
type ReceiptPage = { page: number; total: number; results: PendingReceipt[] }
type ChannelResult = Pick<Original, "id" | "status" | "amount_fen">
type Posted = { id: number; wechat_intent_id: number; paid_fen: number | null }

const statusText: Record<OrderStatus, string> = {
  UNSUBMITTED: "尚未向微信提交", PENDING: "待核对", UNPAID: "微信确认未付款", RETRYABLE: "原单可继续",
  AWAITING_STAFF: "实收待入账", POSTED: "已入账", REFUNDED: "已原路退款", CLOSED: "原单已关闭", REVIEW: "凭证待核对",
}
const knownCash = (fen: unknown): fen is number => typeof fen === "number" && Number.isSafeInteger(fen) && fen > 0
const cash = (fen: unknown) => knownCash(fen) ? `¥${formatRmbFen(fen)}` : "待核对"

export function WeChatRechargeReview({ onPosted }: { onPosted: () => void }) {
  const { revision } = useSession("admin")
  const store = getStoreSlug()
  return <ReviewDialog key={`${store}:${revision}`} store={store} revision={revision} onPosted={onPosted} />
}

function ReviewDialog({ store, revision, onPosted }: { store: string; revision: number; onPosted: () => void }) {
  const [open, setOpen] = useState(false)
  const [page, setPage] = useState(1)
  const [input, setInput] = useState("")
  const [original, setOriginal] = useState<Original | null>(null)
  const [confirm, setConfirm] = useState(false)
  const [recordId, setRecordId] = useState<number>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const working = useRef(false)
  const active = () => getSession("admin").revision === revision && getStoreSlug() === store
  const queue = useLoad(async () => open ? (await request<ReceiptPage>({ url: receipts, params: { page } })).data : null, [open, page])

  function run(action: () => Promise<void>) {
    if (working.current || !active()) return
    working.current = true
    setBusy(true)
    setError("")
    void action().catch(reason => {
      if (active()) setError(apiErrorMessage(reason))
    }).finally(() => {
      working.current = false
      if (active()) setBusy(false)
    })
  }

  async function readOriginal(id: string | number) {
    const { data } = await request<Original>({ url: originalPath(id) })
    if (String(data.id) !== String(id)) throw new Error("原充值编号待核对")
    return data
  }

  function select(id: string | number) {
    run(async () => {
      setOriginal(null)
      setConfirm(false)
      setRecordId(undefined)
      const data = await readOriginal(id)
      if (active()) setOriginal(data)
    })
  }

  function lookup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (/^[1-9][0-9]{0,18}$/.test(input)) select(input)
  }

  function reconcile(row: Original) {
    run(async () => {
      setConfirm(false)
      setRecordId(undefined)
      const { data } = await request<ChannelResult>({ url: originalPath(row.id), method: "POST", data: {} })
      if (data.id !== row.id || data.amount_fen !== row.amount_fen) throw new Error("原充值编号或金额待核对")
      if (!active()) return
      const snapshot = await readOriginal(row.id)
      if (!active()) return
      if (snapshot.amount_fen !== row.amount_fen) throw new Error("原充值金额待核对")
      const status = snapshot.status === "PENDING" ? data.status : snapshot.status
      setOriginal({ ...snapshot, status })
      void queue.reload()
    })
  }

  function post(row: Original) {
    if (row.status !== "AWAITING_STAFF" || !knownCash(row.paid_fen) || !row.wechat_transaction_id) return
    run(async () => {
      const { data } = await request<{ record: Posted }>({ url: `${receipts}${row.id}/post/`, method: "POST", data: {} })
      const record = data.record
      if (record.wechat_intent_id !== row.id || record.paid_fen !== row.paid_fen || !record.id) {
        throw new Error("入账结果待核对，请按原充值编号重试")
      }
      if (!active()) return
      setConfirm(false)
      setRecordId(record.id)
      setOriginal({ ...row, status: "POSTED" })
      if (page > 1 && queue.data?.results.length === 1) setPage(page - 1)
      else void queue.reload()
      onPosted()
    })
  }

  return <Dialog open={open} onOpenChange={value => { if (!working.current) setOpen(value) }}>
    <DialogTrigger asChild><Button type="button" variant="outline">微信收款核对</Button></DialogTrigger>
    <DialogContent className="sm:max-w-4xl" closeDisabled={busy}>
      <DialogHeader><DialogTitle>微信收款核对</DialogTitle><DialogDescription>按老板提供的原充值编号，或从待入账收款中核对。</DialogDescription></DialogHeader>
      <form className="flex flex-wrap items-end gap-3" onSubmit={lookup}>
        <div className="space-y-2"><Label htmlFor="wechat-recharge-original">原充值编号</Label>
          <Input id="wechat-recharge-original" inputMode="numeric" pattern="[1-9][0-9]{0,18}" maxLength={19} required
            value={input} autoComplete="off" onChange={event => setInput(event.target.value)} disabled={busy} /></div>
        <Button type="submit" variant="outline" disabled={busy}>读取原充值</Button>
      </form>
      <Feedback message={error} />
      {original && <section className="space-y-3 rounded-md border p-4" aria-label="原充值详情">
        <div className="flex flex-wrap items-center gap-3"><strong>原充值 #{original.id}</strong>
          <Status value={original.status} label={statusText[original.status]} /></div>
        <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt>老板编号</dt><dd>{original.buyer_account_no || "—"}</dd></div>
          <div><dt>原应收</dt><dd>{cash(original.amount_fen)}</dd></div>
          <div><dt>微信实收</dt><dd>{cash(original.paid_fen)}</dd></div>
          <div><dt>微信交易号</dt><dd className="break-all">{original.wechat_transaction_id || "—"}</dd></div>
        </dl>
        {recordId && <p role="status">已核对入账记录 #{recordId}。</p>}
        {confirm ? <div className="space-y-2">
          <p>确认将这笔微信实收 {cash(original.paid_fen)} 按原充值入账给老板 {original.buyer_account_no}。</p>
          <div className="flex flex-wrap gap-2">
            <Button type="button" variant="outline" onClick={() => setConfirm(false)} disabled={busy}>返回核对</Button>
            <Button type="button" actionTone="credit" onClick={() => post(original)} disabled={busy}>确认入账</Button>
          </div>
        </div> : <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" onClick={() => reconcile(original)} disabled={busy}>向微信查证原单</Button>
          {original.status === "AWAITING_STAFF" && knownCash(original.paid_fen) && original.wechat_transaction_id &&
            <Button type="button" actionTone="credit" onClick={() => setConfirm(true)} disabled={busy}>核对并入账</Button>}
        </div>}
      </section>}
      <DataTable title="微信收款待入账" rows={queue.data?.results ?? []} rowKey="intent_id"
        loading={queue.loading} error={queue.error} retry={queue.reload} snapshotAvailable={!!queue.data}
        empty="暂无待入账微信收款" emptyDescription="可用原充值编号核对未显示的订单。"
        columns={[
          { key: "intent_id", label: "原充值编号" },
          { key: "buyer_account_no", label: "老板编号" },
          { key: "paid_fen", label: "微信实收", render: row => cash(row.paid_fen) },
          { key: "paid_at", label: "收款时间", render: row => row.paid_at ? formatDateTime(row.paid_at) : "待核对" },
          { key: "status", label: "状态", render: row => <Status value={row.status} label={statusText[row.status as OrderStatus]} /> },
          { key: "review", label: "操作", render: row => <Button type="button" variant="outline" size="sm"
            disabled={busy} onClick={() => select(row.intent_id)}>核对</Button> },
        ]} />
      <Pagination page={queue.data?.page ?? page} total={queue.data?.total ?? 0} pageSize={30}
        loading={busy || queue.loading} snapshotAvailable={!!queue.data} onChange={setPage} />
    </DialogContent>
  </Dialog>
}
