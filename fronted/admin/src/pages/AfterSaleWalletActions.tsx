import { useId, useState } from "react"
import { HUNDREDTH_COIN_UNIT, parseCoinAmount } from "@pilot/shared"
import { MutationDialog, useLoad, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Textarea } from "@/components/ui/textarea"
import { request, requestId } from "@/api/request"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { pendingReviews, storeReviewKey, trackReview } from "@/lib/reviews"
import { toast } from "sonner"

type Mode = "hold" | "adjust"
type IncomeSource = {
  provider_account_id: number
  provider_name: string
  income_transaction_id: number
  recoverable_amount: number
}
type Hold = { id: number; provider_account_id: number; reason: string; active: boolean }
type Adjustment = { id: number; provider_account_id: number; amount: number; status: string; adjustment_transaction_id: number | null }

const adjustmentStates: Record<string, string> = { PENDING: "待财务审核", APPROVED: "已扣账", REJECTED: "已驳回" }

export function AfterSaleWalletActions({ order, ticket, canHold, canAdjust }: {
  order: Row; ticket: Row; canHold: boolean; canAdjust: boolean
}) {
  const [mode, setMode] = useState<Mode | null>(null)
  return <>
    {canHold && <Button variant="outline" size="sm" onClick={() => setMode("hold")}>提现限制</Button>}
    {canAdjust && (ticket.addon_payment == null || (ticket.history || []).some((item: Row) =>
      item.status === "OPEN" && !item.event && item.addon_payment_id == null)) &&
      <Button variant="outline" size="sm" onClick={() => setMode("adjust")}>收益调账</Button>}
    {mode && <AfterSaleWalletDialog mode={mode} order={order} ticket={ticket} close={() => setMode(null)} />}
  </>
}

function AfterSaleWalletDialog({ mode, order, ticket, close }: { mode: Mode; order: Row; ticket: Row; close: () => void }) {
  const adjustment = mode === "adjust"
  const base = `/admin/aftersales/${ticket.id}`
  const path = base + (adjustment ? "/income-adjustments/" : "/withdrawal-holds/")
  const [pending, setPending] = useState(() => pendingReviews().find(item => item.key === storeReviewKey(path))?.originalPayload)
  const mainEpisodes = (ticket.history || []).filter((item: Row) => item.status === "OPEN" && !item.event &&
    item.addon_payment_id == null && typeof item.client_request_id === "string" && item.created_at)
  const currentEpisode = !adjustment || ticket.addon_payment == null ? ticket.client_request_id : mainEpisodes.at(-1)?.client_request_id
  const [episode, setEpisode] = useState(String(pending?.case_request_id ?? currentEpisode ?? ""))
  const [target, setTarget] = useState(String((adjustment ? pending?.income_transaction_id : pending?.provider_account_id) ?? ""))
  const [reason, setReason] = useState(String(pending?.reason ?? ""))
  const [reference, setReference] = useState(String(pending?.offline_reference ?? ""))
  const [amount, setAmount] = useState("")
  const id = useId()
  const choices = useLoad(async () => adjustment ? {
    episode,
    rows: (await request<IncomeSource[]>({ url: base + "/income-adjustment-sources/", params: { case_request_id: episode } })).data,
  } : null, [base, episode])
  const history = useLoad(async () => (await request<Hold[] | Adjustment[]>({ url: path })).data, [path])
  const sessions = new Map<string, string>()
  if (ticket.addon_payment == null) sessions.set(String(ticket.client_request_id ?? ""), ticket.created_at)
  for (const item of mainEpisodes) sessions.set(item.client_request_id, item.created_at)
  const names = new Map<number, string>()
  if (order.provider) names.set(order.provider, order.provider_name)
  for (const row of order.providers || []) {
    if (row.provider) names.set(row.provider, row.provider_name)
  }
  const scoped: number[] = ticket.affected_provider_account_ids ?? [...names.keys()]
  const held = new Set((history.data || []).filter((item): item is Hold => "active" in item && item.active)
    .map(item => item.provider_account_id))
  const incomeSources = choices.data?.episode === episode ? choices.data.rows : []
  const source = incomeSources.find(row => String(row.income_transaction_id) === target)
  const holdsAllowed = ticket.status === "OPEN" && scoped.length > 0
  const title = adjustment ? "售后收益调账" : "售后提现限制"
  const submitText = pending ? "重试原操作" : adjustment ? "提交财务审核" : "确认限制提现"

  function label(account: number, name?: string) {
    return `${name || names.get(account) || "陪玩"} · 账号 #${account}`
  }

  async function submit() {
    const raw = parseCoinAmount(amount, HUNDREDTH_COIN_UNIT)
    if (!pending && adjustment && (!source || raw <= 0 || raw > source.recoverable_amount))
      throw new Error("请输入可核实的正数扣款金额，最多两位小数")
    if (!pending && !adjustment && (!holdsAllowed || !scoped.includes(Number(target)) || held.has(Number(target))))
      throw new Error("请选择本轮尚未限制提现的陪玩")
    if (!pending && reason.trim().length < 2) throw new Error("请填写处理原因")
    const payload: Record<string, unknown> = pending ?? {
      client_request_id: requestId(adjustment ? "aftersale-adjust" : "aftersale-hold"),
      case_request_id: episode,
      provider_account_id: adjustment ? source?.provider_account_id : Number(target),
      reason: reason.trim(),
      ...(adjustment ? { income_transaction_id: source?.income_transaction_id, amount: raw,
        coin_units_per_coin: HUNDREDTH_COIN_UNIT, offline_reference: reference.trim() }
        : { case_opened_at: ticket.created_at }),
    }
    try {
      await trackReview(path, { description: `${title} · 工单 #${ticket.id}`, path: `/orders?detail=${order.id}` },
        String(payload.client_request_id), async () => {
          const { data } = await request<Hold | Adjustment>({ url: path, method: "POST", data: payload })
          if (!data || data.provider_account_id !== payload.provider_account_id || !Number.isSafeInteger(data.id) ||
              (adjustment ? !("status" in data) || data.amount !== payload.amount : !("active" in data)))
            throw new Error("原操作结果暂不可核对，请保留原编号")
          return data
        }, { originalPayload: payload, resume: !!pending })
      toast.success(adjustment ? "已核对调账申请" : "已核对提现限制记录")
    } catch (cause) {
      setPending(pendingReviews().find(item => item.key === storeReviewKey(path))?.originalPayload)
      throw cause
    }
  }

  return <MutationDialog title={title} description={adjustment
    ? "线下核对后，选择本工单的原服务收益。财务审核通过时才扣款。"
    : "限本轮售后处理期间。结案后解除本轮限制。"}
    onClose={close} onSubmit={async () => { await submit() }}
    submitText={submitText} disabled={!pending && (history.loading || !!history.error ||
      (adjustment ? choices.loading || !!choices.error || !incomeSources.length : !holdsAllowed))}>
    {history.loading && <p role="status">正在读取处理记录…</p>}
    {history.error && <div role="alert" className="space-y-2">
      <p>{history.error}</p><Button type="button" size="sm" variant="outline" onClick={history.reload}>重试读取记录</Button>
    </div>}
    {!!history.data?.length && <ul className="space-y-2 text-sm" aria-label="处理记录">
      {history.data.map(row => <li key={row.id} className="rounded-md border p-2">
        {label(row.provider_account_id)} · {"active" in row ? (row.active ? "提现受限" : "本轮限制已解除")
          : `${amountToPilotCoin(row.amount, HUNDREDTH_COIN_UNIT)} · ${adjustmentStates[row.status] || "状态待核对"}`}
        {"adjustment_transaction_id" in row && row.adjustment_transaction_id && <p>调账流水 #{row.adjustment_transaction_id}</p>}
      </li>)}
    </ul>}
    {!adjustment && ticket.status !== "OPEN" && <p>本轮售后已结案。</p>}
    {pending ? <p role="status">原操作 #{String(pending.client_request_id)} 待核对。按原内容重试。</p>
      : (adjustment || holdsAllowed) && <>
        {adjustment && sessions.size > 1 && <div className="space-y-2">
          <Label htmlFor={id + "-episode"}>原售后轮次</Label>
          <select id={id + "-episode"} name="case_request_id" className="h-9 w-full rounded-md border bg-background px-3" value={episode}
            onChange={event => { setEpisode(event.target.value); setTarget("") }}>
            {[...sessions].map(([key, opened]) => <option key={key} value={key}>{formatDateTime(opened)}</option>)}
          </select>
        </div>}
        {adjustment && choices.loading && <p role="status">正在核对可追回的原收益…</p>}
        {adjustment && choices.error && <div role="alert" className="space-y-2">
          <p>{choices.error}</p><Button type="button" size="sm" variant="outline" onClick={choices.reload}>重试核对收益</Button>
        </div>}
        {adjustment && !choices.loading && !choices.error && !incomeSources.length && <p>本轮暂未查到可发起调账的原服务收益。</p>}
        {(!adjustment || !!incomeSources.length) && <>
          <div className="space-y-2">
            <Label htmlFor={id + "-target"}>{adjustment ? "原收益流水" : "陪玩账号"}</Label>
            <select id={id + "-target"} name={adjustment ? "income_transaction_id" : "provider_account_id"} required
              className="h-9 w-full rounded-md border bg-background px-3" value={target} onChange={event => setTarget(event.target.value)}>
              <option value="">请选择</option>
              {adjustment ? incomeSources.map(row => <option key={row.income_transaction_id} value={row.income_transaction_id}>
                {label(row.provider_account_id, row.provider_name)} · 流水 #{row.income_transaction_id}
              </option>) : scoped.map(account => <option key={account} value={account} disabled={held.has(account)}>{label(account)}</option>)}
            </select>
          </div>
          {adjustment && <>
            <div className="space-y-2">
              <Label htmlFor={id + "-amount"}>拟扣金额（店币）</Label>
              <Input id={id + "-amount"} name="amount" inputMode="decimal" required value={amount} onChange={event => setAmount(event.target.value)} />
            </div>
            <div className="space-y-2">
              <Label htmlFor={id + "-reference"}>线下核对凭证编号</Label>
              <Input id={id + "-reference"} name="offline_reference" autoComplete="off" spellCheck={false}
                required maxLength={160} value={reference} onChange={event => setReference(event.target.value)} />
            </div>
          </>}
          <div className="space-y-2">
            <Label htmlFor={id + "-reason"}>处理原因</Label>
            <Textarea id={id + "-reason"} name="reason" required minLength={2} maxLength={255} value={reason}
              onChange={event => setReason(event.target.value)} />
          </div>
        </>}
      </>}
  </MutationDialog>
}
