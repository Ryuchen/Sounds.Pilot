import { useEffect, useRef, useState, type FormEvent } from "react"
import { apiErrorMessage, formatRmbFen, requestId } from "@pilot/shared"
import { platformRequest, platformSession, type PlatformStore } from "@/lib/platform-session"
import { checkedRefundProgress, matchingRefundDraft, refundReason, type RefundProgress, type RefundStatus } from "@/lib/platform-wechat-refund"
import { formatDateTime } from "@/lib/format"
import { DataTable, Feedback, Pagination, RefreshButton, Status, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@pilot/shared/ui"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Textarea } from "@/components/ui/textarea"

type Receipt = Omit<RefundProgress, "status" | "amount_fen"> & {
  intent_id: number; buyer_account_no: string; status: RefundStatus | "REVIEW"; amount_fen: number | null
  wechat_transaction_id: string | null; paid_at: string | null
}
type Queue = { page: number; total: number; results: Receipt[] }
type RefundAction = { action: "SUBMIT"; client_request_id: string; reason: string; previous_merchant_refund_no: string | null }
  | { action: "RECONCILE" } | { action: "RESUME" | "VERIFY_EXTERNAL"; merchant_refund_no: string }

const labels: Record<Receipt["status"], string> = {
  READY: "待发起", PENDING: "结果待核对", PROCESSING: "微信处理中", ABNORMAL: "渠道异常待核对",
  CLOSED: "退款申请已关闭", SUCCESS: "已原路退款", SUPERSEDED: "已按其他原退款号结清", REVIEW: "收款凭证待核对",
}
const cash = (fen: unknown) => typeof fen === "number" && Number.isSafeInteger(fen) && fen > 0 ? `¥${formatRmbFen(fen)}` : "待核对"

export function PlatformWeChatRechargeRefunds({ stores, revision }: { stores: PlatformStore[]; revision: number }) {
  const [slug, setSlug] = useState("")
  const store = stores.find(row => row.slug === slug) ?? stores[0]
  if (!store) return null
  return <Card>
    <CardHeader><CardTitle>闭店微信原路退款</CardTitle></CardHeader>
    <CardContent className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <Label htmlFor="closure-refund-store">门店</Label>
        <select id="closure-refund-store" className="rounded-md border bg-background px-3 py-2 text-sm"
          value={store.slug} onChange={event => setSlug(event.target.value)}>
          {stores.map(row => <option value={row.slug} key={row.slug}>{row.name}</option>)}
        </select>
      </div>
      <StoreRefunds key={`${store.slug}:${revision}`} store={store} />
    </CardContent>
  </Card>
}

function StoreRefunds({ store }: { store: PlatformStore }) {
  const base = `wechat-recharge-refunds/${encodeURIComponent(store.slug)}` as const
  const [page, setPage] = useState(1)
  const [receipt, setReceipt] = useState<Receipt | null>(null)
  const [progress, setProgress] = useState<RefundProgress | null>(null)
  const [reason, setReason] = useState("")
  const [external, setExternal] = useState("")
  const [externalReview, setExternalReview] = useState("")
  const [confirm, setConfirm] = useState<"SUBMIT" | "RESUME">()
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const mounted = useRef(false)
  const trigger = useRef<HTMLButtonElement | null>(null)
  const session = platformSession()
  const active = () => mounted.current && !!session && platformSession()?.sessionId === session.sessionId
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const result = useLoad(() => platformRequest<Queue>(`${base}?page=${page}`), [base, page])
  const intentKey = (id: number) => `pilot:closed-wechat-refund:${session?.profile.id}:${store.slug}:${id}`
  const externalKey = (id: number) => `${intentKey(id)}:external`

  function run(action: () => Promise<void>) {
    if (working.current || !active()) return
    working.current = true
    setBusy(true)
    setError("")
    void action().catch(cause => {
      if (active()) setError(apiErrorMessage(cause))
    }).finally(() => {
      working.current = false
      if (active()) setBusy(false)
    })
  }

  function receive(data: RefundProgress) {
    setProgress(data)
    const saved = matchingRefundDraft(sessionStorage.getItem(intentKey(data.receipt_id)), data)
    if (saved) setReason(saved.reason)
  }

  function select(row: Receipt) {
    if (row.amount_fen === null || row.status === "REVIEW") return
    const original = { receipt_id: row.receipt_id, amount_fen: row.amount_fen }
    setReceipt(row)
    setProgress(null)
    setConfirm(undefined)
    setReason("")
    run(async () => {
      const prior = sessionStorage.getItem(externalKey(row.receipt_id)) || ""
      setExternal(prior)
      setExternalReview(prior)
      const data = await platformRequest<RefundProgress>(`${base}/${row.receipt_id}`)
      if (active()) receive(checkedRefundProgress(original, data))
    })
  }

  async function act(original: RefundProgress, body: RefundAction) {
    if (!active()) return
    const path = `${base}/${original.receipt_id}` as const
    const exact = body.action === "RESUME" || body.action === "VERIFY_EXTERNAL" ? body.merchant_refund_no : undefined
    const reply = checkedRefundProgress(original, await platformRequest<RefundProgress>(path, { method: "POST", data: body }), exact)
    if (!active()) return
    if (body.action === "VERIFY_EXTERNAL") {
      // An inconclusive external query can echo its number without changing the store's canonical application.
      const latest = checkedRefundProgress(original, await platformRequest<RefundProgress>(path))
      if (!active()) return
      if (reply.status !== "PENDING" || latest.merchant_refund_no === exact) {
        sessionStorage.removeItem(externalKey(original.receipt_id))
        setExternalReview("")
      }
      receive(latest)
    } else {
      if (body.action === "SUBMIT" && reply.merchant_refund_no) sessionStorage.removeItem(intentKey(original.receipt_id))
      receive(reply)
    }
    setConfirm(undefined)
    void result.reload()
  }

  function submit(original: RefundProgress) {
    if (externalReview || (original.status !== "READY" && original.status !== "CLOSED")) return
    const normalized = refundReason(reason)
    if (!normalized) { setError("请填写退款原因，最多 80 字节"); return }
    run(async () => {
      const key = intentKey(original.receipt_id)
      const saved = matchingRefundDraft(sessionStorage.getItem(key), original)
      if (saved && saved.reason !== normalized) throw new Error("请按原申请原因重试")
      const draft = saved ?? { amount_fen: original.amount_fen, previous: original.merchant_refund_no,
        client_request_id: requestId("wx-refund"), reason: normalized }
      sessionStorage.setItem(key, JSON.stringify(draft))
      await act(original, { action: "SUBMIT", client_request_id: draft.client_request_id, reason: draft.reason,
        previous_merchant_refund_no: draft.previous })
    })
  }

  function verifyExternal(event: FormEvent<HTMLFormElement>, original: RefundProgress) {
    event.preventDefault()
    if (!/^[A-Za-z0-9_*@|\-]{1,64}$/.test(external) || (externalReview && external !== externalReview)) return
    run(async () => {
      sessionStorage.setItem(externalKey(original.receipt_id), external)
      setExternalReview(external)
      await act(original, { action: "VERIFY_EXTERNAL", merchant_refund_no: external })
    })
  }

  const canSubmit = !!progress && !externalReview && (progress.status === "READY" || progress.status === "CLOSED")
  const canResume = progress?.status === "PENDING" && !!progress.merchant_refund_no && !externalReview
  return <div className="space-y-3">
    <DataTable title="闭店后实收" rows={result.data?.results ?? []} rowKey="receipt_id"
      loading={result.loading} error={result.error} retry={result.reload} snapshotAvailable={!!result.data}
      toolbar={<RefreshButton loading={result.loading} reload={result.reload} />}
      empty="暂无闭店后实收" emptyDescription="公示前创建、之后实收且尚未入账的充值将出现在这里。"
      columns={[
        { key: "intent_id", label: "原充值编号" },
        { key: "buyer_account_no", label: "老板编号" },
        { key: "amount_fen", label: "人民币实收", render: row => cash(row.amount_fen) },
        { key: "paid_at", label: "收款时间", render: row => row.paid_at ? formatDateTime(row.paid_at) : "待核对" },
        { key: "status", label: "退款状态", render: row => <Status value={row.status} label={labels[row.status as Receipt["status"]]} /> },
        { key: "action", label: "操作", render: row => <Button type="button" variant="outline" size="sm"
          disabled={busy || row.status === "REVIEW"} onClick={event => {
            trigger.current = event.currentTarget
            select(row as Receipt)
          }}>核对退款</Button> },
      ]} />
    <Pagination page={result.data?.page ?? page} total={result.data?.total ?? 0} pageSize={30}
      loading={result.loading || busy} snapshotAvailable={!!result.data} onChange={setPage} />
    <Dialog open={!!receipt} onOpenChange={value => { if (!value && !working.current) setReceipt(null) }}>
      <DialogContent closeDisabled={busy} onCloseAutoFocus={event => {
        if (trigger.current?.isConnected) { event.preventDefault(); trigger.current.focus() }
      }}>
        <DialogHeader><DialogTitle>原路退款 · {store.name}</DialogTitle>
          <DialogDescription>原充值 #{receipt?.intent_id} · 老板 {receipt?.buyer_account_no || "—"}</DialogDescription></DialogHeader>
        <Feedback message={error} />
        {!progress && busy && <p role="status">正在读取原收款。</p>}
        {progress && <div className="space-y-4">
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <div><dt>原路退回金额</dt><dd>{cash(progress.amount_fen)}</dd></div>
            <div><dt>退款状态</dt><dd><Status value={progress.status} label={labels[progress.status]} /></dd></div>
            <div><dt>微信交易号</dt><dd className="break-all">{receipt?.wechat_transaction_id || "—"}</dd></div>
            <div><dt>原退款号</dt><dd className="break-all">{progress.merchant_refund_no || "—"}</dd></div>
            {progress.status === "SUCCESS" && <div><dt>退款时间</dt><dd>{formatDateTime(progress.refunded_at)}</dd></div>}
          </dl>
          {canSubmit && <div className="space-y-2"><Label htmlFor="closed-wechat-refund-reason">退款原因</Label>
            <Textarea id="closed-wechat-refund-reason" value={reason} maxLength={80} disabled={busy || !!confirm}
              onChange={event => setReason(event.target.value)} />
          </div>}
          {confirm && <p role="status">{confirm === "SUBMIT" ? `确认将 ${cash(progress.amount_fen)} 按原微信交易全额退回。` : "确认沿用已保存的原退款申请和退款号。"}</p>}
          {externalReview && <p role="status">商户退款号 {externalReview} 的结果待核对。</p>}
          {progress.status !== "SUCCESS" && !confirm && <form className="space-y-2 border-t pt-3" onSubmit={event => verifyExternal(event, progress)}>
            <Label htmlFor="closed-wechat-external-no">微信商户端已办理的原退款号</Label>
            <div className="flex flex-wrap gap-2">
              <Input id="closed-wechat-external-no" className="flex-1" value={external} maxLength={64} required disabled={busy} readOnly={!!externalReview}
                autoComplete="off" onChange={event => setExternal(event.target.value)} />
              <Button type="submit" variant="outline" disabled={busy}>查证商户端退款</Button>
            </div>
          </form>}
        </div>}
        <DialogFooter>
          <DialogClose asChild><Button type="button" variant="outline" disabled={busy}>关闭</Button></DialogClose>
          {progress && !confirm && progress.merchant_refund_no && progress.status !== "SUCCESS" &&
            <Button type="button" variant="outline" disabled={busy} onClick={() => run(() => act(progress, { action: "RECONCILE" }))}>查证原退款</Button>}
          {canSubmit && !confirm && <Button type="button" disabled={busy || !refundReason(reason)} onClick={() => setConfirm("SUBMIT")}>发起全额原路退款</Button>}
          {canResume && !confirm && <Button type="button" disabled={busy} onClick={() => setConfirm("RESUME")}>继续原退款申请</Button>}
          {confirm && <Button type="button" variant="outline" disabled={busy} onClick={() => setConfirm(undefined)}>返回核对</Button>}
          {progress && confirm === "SUBMIT" && <Button type="button" disabled={busy} onClick={() => submit(progress)}>确认退款</Button>}
          {progress && confirm === "RESUME" && progress.merchant_refund_no && <Button type="button" disabled={busy}
            onClick={() => run(() => act(progress, { action: "RESUME", merchant_refund_no: progress.merchant_refund_no! }))}>确认继续原申请</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
}
