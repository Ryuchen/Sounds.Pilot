import { useEffect, useState } from "react"
import { ApiError, COIN_UNIT, HUNDREDTH_COIN_UNIT, coinUnit, formatMoney, getSession, getStoreSlug, readFundMarker, updateFundMarker } from "@pilot/shared"
import { Button } from "@/components/ui/button"
import { Feedback, MutationDialog, useLoad, type Row } from "@/components/business"
import { request, requestId } from "@/api/request"
import { completedNegotiationMarker, matchesPreciseNegotiationReceipt, nativeRefundAmounts, negotiationExecutionPayload, reserveNegotiationIntent, type NegotiationIntent } from "@/lib/negotiation-receipt"
import { canExecuteFundingPreview, fundingQuery, matchesFundingPreview } from "@/lib/negotiation-funding"
import { clearReview, reviewActive } from "@/lib/reviews"
import { toast } from "sonner"

const path = (id: number) => `/aftersales/${id}/negotiation-execution/`
function storageKey(id: number) {
  return `pilot:negotiation-refund:${getStoreSlug()}:${getSession("admin").user?.id}:${id}`
}
function readIntent(key: string): NegotiationIntent | "invalid" | null {
  try {
    const saved = localStorage.getItem(key)
    if (!saved) return null
    const value = JSON.parse(saved)
    return value && Number.isSafeInteger(value.proposal_id) && value.proposal_id > 0 &&
      typeof value.client_request_id === "string" && value.client_request_id.length > 0 &&
      value.client_request_id.length <= 64 && (value.coin_units_per_coin === undefined ? value.refund_units === undefined :
        value.coin_units_per_coin === HUNDREDTH_COIN_UNIT && Number.isSafeInteger(value.refund_units) && value.refund_units > 0) &&
      (value.points_only_hundredths === undefined || (value.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
        Number.isSafeInteger(value.points_only_hundredths) && value.points_only_hundredths >= 0)) &&
      (value.native_points_refund === undefined || (value.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
        value.points_only_hundredths === undefined && nativeRefundAmounts(value.native_points_refund, value.refund_units)))
      ? value : "invalid"
  } catch { return "invalid" }
}

function clearIntent(key: string, intent: NegotiationIntent) {
  const saved = readIntent(key)
  if (saved && saved !== "invalid" && saved.proposal_id === intent.proposal_id && saved.client_request_id === intent.client_request_id)
    localStorage.removeItem(key)
}

export function NegotiationExecutionEntry({ ticket, open }: { ticket: Row; open: (proposal: Row | null) => void }) {
  const [state, setState] = useState<"loading" | "ready" | "hidden" | "error">("loading")
  const [proposal, setProposal] = useState<Row | null>(null)
  const pending = readIntent(storageKey(ticket.id))
  // 挂起标记只用于 404 时决定隐藏还是正常展示，取首次渲染的快照避免重复请求
  const [pendingAtLoad] = useState(() => pending)
  useEffect(() => {
    let active = true
    const intent = pendingAtLoad
    request<Row>({ url: path(ticket.id), silent: true }).then(result => {
      if (!active) return
      setProposal(result.data.proposal ? { ...result.data.proposal,
        funding_coin_units_per_coin: result.data.funding_coin_units_per_coin,
        native_points_refund: result.data.native_points_refund === true,
        execution_enabled: result.data.execution_enabled === true,
        zero_execution_enabled: result.data.zero_execution_enabled === true } : null)
      setState("ready")
    }).catch((error: any) => {
      if (active) {
        if (error.status === 404 && intent) { setProposal(null); setState("ready") }
        else setState(error.status === 404 ? "hidden" : "error")
      }
    })
    return () => { active = false }
  }, [pendingAtLoad, ticket.id])
  if (state === "error") return <p role="alert" className="text-xs text-destructive">协商处理暂时无法核对，请稍后重试。</p>
  if (state !== "ready" || (!pending && (ticket.status !== "OPEN" || proposal?.status !== "ACCEPTED"))) return null
  return <Button size="sm" variant="outline" onClick={() => open(proposal)}>
    {pending ? "核对协商处理" : proposal?.refund_units === 0 ? "执行协商终止" : "执行协商退款"}
  </Button>
}

export function NegotiationExecutionDialog({ ticket, proposal, onClose, onSaved }: {
  ticket: Row; proposal: Row | null; onClose: () => void; onSaved: () => void
}) {
  const intentKey = storageKey(ticket.id)
  const [pending, setPending] = useState<NegotiationIntent | "invalid" | null>(() => readIntent(intentKey))
  const [reviewed, setReviewed] = useState(false)
  const matches = proposal && (!pending || (pending !== "invalid" && proposal.id === pending.proposal_id))
  const zero = proposal?.refund_units === 0
  const precise = proposal?.coin_units_per_coin === HUNDREDTH_COIN_UNIT
  const native = proposal?.native_points_refund === true
  const nativeAmounts = native && precise ? nativeRefundAmounts(proposal, proposal?.refund_units) : null
  const pointsOnly = precise && proposal?.refund_coin_units === 0 &&
    Number.isSafeInteger(proposal.refund_points_hundredths) && proposal.refund_points_hundredths > 0
  const units = precise ? HUNDREDTH_COIN_UNIT : COIN_UNIT
  const money = (value: number) => formatMoney(value, units)
  const canCheck = !pending && proposal?.status === "ACCEPTED" && ticket.status === "OPEN" &&
    proposal.execution_enabled === true && (proposal.refund_units > 0 || (zero && proposal.zero_execution_enabled === true))
  const fundingKey = canCheck ? `${getSession("admin").revision}/${ticket.id}/${proposal.id}/${units}/${proposal.refund_units}` : ""
  const estimate = useLoad(async () => {
    if (!fundingKey || !proposal) return null
    const useBookUnits = proposal.funding_coin_units_per_coin !== undefined && !zero
    let capability: unknown
    if (useBookUnits) {
      const {data: entry} = await request<Row>({url: path(ticket.id)})
      const latest = entry.proposal
      if (!latest || latest.id !== proposal.id || latest.status !== "ACCEPTED" ||
          latest.refund_units !== proposal.refund_units || (latest.coin_units_per_coin ?? COIN_UNIT) !== units ||
          (entry.native_points_refund === true) !== native ||
          latest.refund_coin_units !== proposal.refund_coin_units || latest.refund_points_hundredths !== proposal.refund_points_hundredths)
        throw new Error("原确认方案已变化，请从售后重新打开。")
      capability = entry.funding_coin_units_per_coin ?? null
    }
    const query = fundingQuery(proposal.refund_units, units, capability)
    const {data: preview, msg} = await request<Row>({url: `/aftersales/${ticket.id}/negotiation-funding/`, params: query})
    if (!matchesFundingPreview(preview, query, useBookUnits ? {terms: proposal, units} : undefined))
      throw new Error("资金核对结果与原确认方案不一致，请重试。")
    return {key: fundingKey, preview, units: query.coin_units_per_coin ?? COIN_UNIT, msg}
  }, [fundingKey])
  const response = estimate.data?.key === fundingKey && !estimate.loading && !estimate.error ? estimate.data : null
  const funding = response?.preview ?? null
  const fundingMoney = (value: number) => formatMoney(value, response?.units ?? units)
  const canStart = (!native || nativeAmounts !== null) && canExecuteFundingPreview(funding)
  const ready = pending ? pending !== "invalid" : canStart
  const fundingError = fundingKey && !estimate.loading && !funding
    ? estimate.error || "当前方案的资金核对结果不可用，请重试。" : ""
  const fundingStatus = !funding ? "" : !funding.book_amounts_sufficient ? "账面金额不足，补足后才能退款。"
    : !canStart ? response?.msg || "当前资金核对未通过，请修正后重新核对。"
    : "账面金额可覆盖，实际执行时重新核验资金与凭证。"
  return <MutationDialog title={pending ? "核对协商处理" : zero ? "确认协商终止" : "确认执行协商退款"}
    description={pending && !proposal ? "请先核对原操作结果，系统只会使用原凭证重试。" : zero ? "核对双方已确认的方案。执行后终止受影响陪玩的服务，订单付款与约定收益保持不变。" :
      pointsOnly ? "核对双方已确认的方案。执行后按原支付构成退还老板积分。" :
      "核对双方已确认的方案。执行后退还老板余额，并按约定处理受影响陪玩的收益、钱包和押金。"}
    onClose={onClose} submitText={pending ? "查询并重试原请求" : zero ? "确认终止" : "确认退款"} submitVariant="destructive"
    disabled={!reviewed || !ready}
    onSubmit={async () => {
      const revision = getSession("admin").revision
      const sameSession = () => getSession("admin").revision === revision && storageKey(ticket.id) === intentKey
      let intent = pending
      if (!intent) {
        if (!canStart || !proposal) throw new Error("请先核对方案和资金。")
        const submitted = { proposal_id: proposal.id, client_request_id: requestId("negotiation-refund"),
          ...(precise ? {refund_units: proposal.refund_units, coin_units_per_coin: HUNDREDTH_COIN_UNIT,
            ...(nativeAmounts ? {native_points_refund: nativeAmounts}
              : {points_only_hundredths: pointsOnly ? proposal.refund_points_hundredths : 0})} : {}) }
        let reservation: ReturnType<typeof reserveNegotiationIntent>
        try {
          await readFundMarker(intentKey)
          // Serialize the read and local save across tabs before either can submit.
          reservation = await updateFundMarker(intentKey, id => ({id,
            value: sameSession() ? reserveNegotiationIntent(localStorage, intentKey, submitted, id) : "pending"}))
        } catch { throw new Error("无法保存协商操作凭证，请检查浏览器存储。") }
        if (!sameSession()) throw new Error("登录门店或账号已变化，请重新核对。")
        if (reservation === "completed") throw new Error("本方案已有已核对回执，请刷新订单查看。")
        if (reservation === "pending") {
          const saved = readIntent(intentKey)
          if (!saved) throw new Error("原待核记录已变化，请刷新订单查看。")
          setPending(saved)
          setReviewed(false)
          throw new Error("本工单已有待核请求，请核对原请求。")
        }
        intent = submitted
        setPending(intent)
      }
      if (intent === "invalid") throw new Error("原操作凭证无法读取，请联系管理员核对。")
      const submitted = intent
      const reviewKey = `/admin${path(ticket.id)}`
      async function finish(result: Row) {
        if (submitted.coin_units_per_coin !== undefined && !matchesPreciseNegotiationReceipt(result, submitted, ticket.order))
          throw new Error("原退款回执待核对，请保留原请求。")
        if (submitted.native_points_refund) {
          try {
            await readFundMarker(intentKey)
            await updateFundMarker(intentKey, id => ({
              id: sameSession() ? completedNegotiationMarker(submitted.proposal_id) : id,
              value: undefined,
            }))
          } catch { throw new Error("退款已核对，请保留原请求并检查浏览器存储。") }
        }
        if (!sameSession()) throw new Error("登录门店或账号已变化，请重新核对。")
        clearIntent(intentKey, submitted)
        toast.success(result.refund_units === 0 ? "协商终止已完成" : "协商退款已完成")
        onSaved()
      }
      try {
        if (pending) {
          if (reviewActive(reviewKey)) throw new Error("原请求仍在提交，请稍后核对。")
          const result = await request<Row>({ url: path(ticket.id), params: negotiationExecutionPayload(submitted, "GET") })
          if (result.data.status === "COMPLETED") {
            await finish(result.data)
            clearReview(reviewKey, submitted.client_request_id)
            return
          }
          if (result.data.status !== "NOT_FOUND") throw new Error("协商处理结果待核对，请联系管理员。")
          clearReview(reviewKey, submitted.client_request_id)
        }
        const result = await request<Row>({ url: path(ticket.id), method: "POST", data: negotiationExecutionPayload(submitted, "POST") })
        if (result.data.status !== "COMPLETED") throw new Error("协商处理结果待核对，请联系管理员。")
        await finish(result.data)
      } catch (error) {
        if (submitted.native_points_refund || !(error instanceof ApiError) || error.status !== 409 || error.errorCode !== "REFUND_REQUEST_CONFLICT") throw error
        clearReview(reviewKey, submitted.client_request_id)
        clearIntent(intentKey, submitted)
        toast.info(error.message)
        onSaved()
      }
    }}>
    {matches && proposal && <div className="space-y-1 rounded-md border p-3 text-sm">
      <p>已确认方案第 {proposal.version} 版</p>
      {zero ? <p>协商终止</p> : proposal.refund_coin_units !== undefined || proposal.refund_points_hundredths !== undefined
        ? <p>退回 {money(proposal.refund_coin_units)} {coinUnit()}、{Number.isSafeInteger(proposal.refund_points_hundredths) &&
          proposal.refund_points_hundredths >= 0 ? proposal.refund_points_hundredths / 100 : "—"} 积分</p>
        : <p>退款 {money(proposal.refund_units)} {coinUnit()}</p>}
      <p>{proposal.explanation}</p>
      {(proposal.provider_terms || []).map((term: Row) => <p key={term.account_id}>
        {ticket.affected_provider_names?.[ticket.affected_provider_account_ids?.indexOf(term.account_id)] || `陪玩 #${term.account_id}`}：
        承担 {money(term.burden_units)}、保留 {money(term.retained_units)} {coinUnit()}
      </p>)}
    </div>}
    {!pending && zero && !proposal?.zero_execution_enabled && <Feedback message="零退款的协商终止暂未开放，请联系管理员处理。" />}
    {!pending && proposal && !proposal.execution_enabled && <Feedback message="当前协商处理暂不可执行，请联系管理员。" />}
    {fundingKey && <div className="space-y-2 text-sm">
      {estimate.loading && <p>正在核对资金来源…</p>}
      <Feedback message={fundingError} />
      {fundingError && <Button type="button" variant="outline" size="sm" onClick={estimate.reload}>重试</Button>}
      {funding?.providers.map(row => <p key={row.account_id}>
        陪玩 #{row.account_id}：待结算 {fundingMoney(row.pending_income_units)}、钱包 {fundingMoney(row.wallet_units)}、
        押金 {fundingMoney(row.deposit_units)}、缺口 {fundingMoney(row.shortfall_units)} {coinUnit()}
      </p>)}
      <p role="status">{fundingStatus}</p>
    </div>}
    {pending === "invalid" ? <Feedback message="原协商操作凭证无法读取，请联系管理员核对。" /> : pending &&
      <p role="status" className="text-sm">上次结果未确认，将先查询并只重试原操作，不会重复处理。</p>}
    <label className="flex items-start gap-2 text-sm"><input type="checkbox" className="mt-1 size-4"
      checked={reviewed} onChange={event => setReviewed(event.target.checked)} />
      已核对当事人、退款金额及保留收益，确认按该方案处理。
    </label>
  </MutationDialog>
}
