import { feedGiftReceiptScope } from "./gifts"
import { accountCycle, readPendingGift } from "./provider-feed"
import { h5OrderGateBlocks } from "./h5-module"
import { AddonRefundProposals, coinText, coinUnit, HUNDREDTH_COIN_UNIT, TRIAL_ORDER_PATHS, useCurrentStore, PrivateAudio, NegotiationProposalPanel, OrderJourney, OrderSource, OrderSyncBar, DualHourlyCompletion, SingleEarlyCompletion, useSession } from "@pilot/shared"
import { formatProviderName, ProviderName } from "./provider-name"
import { RoomCompletionPanel } from "./room-completion"
import { matchesWalletCancellation } from "./wallet-cancellation"
import {
  bossOrderPresentation,
  orderBusinessDetails,
  bossOrderStatusText,
  afterSaleHistoryKey,
  orderStatusLabel,
  orderStatusText,
  paymentStatusLabel,
  schedulePendingOrderRefresh,
} from "@pilot/shared"
import { useEffect, useMemo, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { ChevronRight, Gift, Copy, UsersRound, Clock3, Gamepad2, Headphones, ShieldCheck, Star, MessageSquareText, WalletCards, Heart, ReceiptText } from "lucide-react"
import { Button } from "@pilot/shared/ui/button"
import { Badge } from "@pilot/shared/ui/badge"
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from "@/components/ui/dialog"
import { Switch } from "@pilot/shared/ui/switch"
import {
  api,
  Choice,
  date,
  Field,
  Info,
  label,
  money,
  Panel,
  queryUrl,
  readIntent,
  requestId,
  rows,
  State,
  StatusBadge,
  BackLink,
  storeIntent,
  Title,
  useAction,
  useConfirm,
  useLoad,
  useQuery,
  type Row,
} from "./ui"

const orderStates = [
  { value: "", label: "全部" },
  { value: "pending", label: orderStatusText("PENDING", "boss") },
  { value: "grabbed", label: orderStatusText("GRABBED", "boss") },
  { value: "in_progress", label: orderStatusText("IN_SERVICE", "boss") },
  { value: "completed", label: orderStatusText("COMPLETED", "boss") },
  { value: "cancelled", label: orderStatusText("CANCELLED", "boss") },
]
export function cancelErrorIsDefiniteRejection(error: any): boolean {
  const status = typeof error?.status === "number" ? error.status
    : typeof error?.code === "number" ? error.code : 0
  return status === 400 || status === 403
}
export function abandonCancelIntent(scope: string): void {
  storeIntent(scope, null)
}
export function clearRejectedCancelIntent(scope: string, originalId: string, error: any): boolean {
  if (!cancelErrorIsDefiniteRejection(error) || readIntent(scope)?.id !== originalId) return false
  abandonCancelIntent(scope)
  return true
}
export function bossRefundLabels(order: Row) {
  const summary = order.refund_summary
  const summaryUnits = summary?.coin_units_per_coin ?? order.coin_units_per_coin
  const { isUnconfirmed: paymentUnconfirmed, refundAmount, refundRemaining, refundRecords } = bossOrderPresentation(order)
  // The original-seat summary supplies explicit nulls even if the reservation origin is unavailable.
  const needsReview = order.escort_mode === "DOUBLE" &&
    ["小时", "时", "hour", "人·小时", "份"].includes(order.quantity_unit) &&
    summary?.amount === null && summary.remaining_amount === null &&
    refundRecords.some(record => record.amount === null && record.wallet_credit === null)
  const format = (amount: unknown, review = needsReview) =>
    review && amount === null ? "待核对" : money(amount, summaryUnits) + coinText(" 浪花")
  const refundVisible = order.payment_status === "REFUNDED" ||
    order.payment_status === "PARTIALLY_REFUNDED" || !!summary
  const verified = (amount: unknown) =>
    typeof amount === "number" && Number.isSafeInteger(amount) && amount >= 0
      ? format(amount, false)
      : "待核对"

  return {
    card: needsReview ? "退款待核对" : `已退 ${format(refundAmount)}`,
    total: format(summary?.amount),
    remaining: format(refundRemaining),
    records: refundRecords.map((record): Row & { amountLabel: string } => ({
      ...record,
      amountLabel: format(record.amount, needsReview && record.wallet_credit === null),
    })),
    amountLabel: paymentUnconfirmed ? "待核对金额" : refundVisible ? "原实付" : "本单实付",
    heroSummary: !paymentUnconfirmed && refundVisible
      ? `已退 ${verified(summary?.amount)} · 退款后保留 ${verified(summary?.remaining_amount)}`
      : null,
  }
}
function isUnconfirmed(order: Row) {
  return bossOrderPresentation(order).isUnconfirmed
}
function statusText(order: Row) {
  return bossOrderStatusText(
    order,
    orderStatusLabel(order.status, "boss", order.status),
  )
}
function paymentText(order: Row) {
  return order.fully_waived === true
    ? "已全额免单"
    : paymentStatusLabel(order.payment_status, "boss", order.payment_status)
}
function providerNames(order: Row, prefix: unknown) {
  if (isUnconfirmed(order)) return "付款状态待确认"
  return (
    rows(order.participants)
      .map((item) => formatProviderName(item.nickname, prefix))
      .join("、") ||
    formatProviderName(order.provider_name_snapshot || order.provider?.nickname, prefix) ||
    (order.status === "CANCELLED"
      ? "未安排陪玩"
      : order.dispatch_route === "STAFF"
        ? "等待客服指定陪玩"
        : "等待陪玩接单")
  )
}
export function OrdersPage() {
  const store = useCurrentStore()
  const session = useSession("boss")
  const cycle = accountCycle(session.token)
  const pendingGift = session.user?.id ? readPendingGift(cycle) : null
  const query = useQuery(),
    [status, setStatus] = useState(query.get("status") || ""),
    [giftsOnly, setGiftsOnly] = useState(query.get("type") === "gift"),
    load = useLoad(
      () =>
        api.get<any>(queryUrl(TRIAL_ORDER_PATHS.list, { status: status || "all" })),
      [status]
    )
  const visible = useMemo(
    () =>
      rows(load.data).filter(
        (item) =>
          !giftsOnly ||
          !!item.source_order ||
          (item.is_gift_snapshot ?? item.service?.is_gift)
      ),
    [load.data, giftsOnly]
  )
  const hasFilters = Boolean(status || giftsOnly)
  useEffect(
    () => schedulePendingOrderRefresh("boss", visible, load.reload),
    [load.reload, visible]
  )
  return (
    <>
      <Title
        title="我的订单"
        description="查看接单、履约、评价与退款进度。"
        support
        action={pendingGift ? <Button asChild variant="outline"><Link to="/gifts">核对赠礼</Link></Button> : undefined}
      />
      <OrderSyncBar loading={load.loading} error={load.error} snapshot={load.data} reload={load.reload} />
      <div className="boss-tabs boss-order-filters" role="group" aria-label="订单状态筛选">{orderStates.map(item => <Button key={item.value} variant={item.value === status ? "secondary" : "ghost"} aria-pressed={item.value === status} onClick={() => setStatus(item.value)}>{item.label}</Button>)}</div>
      <div className="boss-order-filter-summary"><Button variant={giftsOnly ? "secondary" : "outline"} className="boss-choice-button" aria-pressed={giftsOnly} onClick={() => setGiftsOnly(!giftsOnly)}><Gift size={16} />只看礼物单{giftsOnly && " ✓"}</Button>{!load.loading && !load.error && <span>{visible.length} 笔订单</span>}</div>
      <State
        {...load}
        empty={!visible.length}
        emptyTitle={hasFilters ? "没有符合当前条件的订单" : "还没有订单"}
        emptyDescription={hasFilters ? "清除筛选可查看全部订单。" : "当前没有可展示的订单记录。"}
        emptyAction={hasFilters && <Button variant="outline" onClick={() => {
          setStatus("")
          setGiftsOnly(false)
        }}>清除筛选</Button>}
      >
        <div className="boss-orders-list">{visible.map(order => <article className="boss-order-card" key={order.id}>
          <div className="boss-order-card-number"><span>{(order.entity_no || order.order_no)}</span><StatusBadge status={isUnconfirmed(order) ? "UNPAID" : order.status}>{statusText(order)}</StatusBadge></div>
          <div className="boss-order-card-service"><div><p>{order.game_category_name || order.service?.game_category_name}</p><h2><Link className="inline-flex min-h-11 items-center" to={queryUrl("/order-detail", { id: order.id, status, type: giftsOnly ? "gift" : "" })}>{order.service_name_snapshot || order.service?.name || "服务订单"}</Link></h2></div><div><p>{isUnconfirmed(order) ? "待核实金额" : "实付"}</p><strong>{money(order.amount, order.coin_units_per_coin)}<small>{coinUnit()}</small></strong><p>{paymentText(order)}</p></div></div>
          <OrderSource order={order} />
          <div className="boss-order-card-meta"><div><span>陪玩安排</span><strong>{providerNames(order, store.provider_name_prefix)}</strong></div><div><span>下单时间</span><strong>{date(order.created_at)}</strong></div></div>
          {order.aftersale_status === "OPEN" && !isUnconfirmed(order) && <p className="boss-order-card-note">售后处理中</p>}
          {order.refund_summary && !isUnconfirmed(order) && <p className="boss-order-card-refund">{bossRefundLabels(order).card}</p>}
          <div className="boss-order-card-footer"><p>{!isUnconfirmed(order) ? order.fulfillment : paymentStatusLabel(order.payment_status, "boss", order.payment_status)}</p><div className="boss-actions"><Link to={queryUrl("/order-detail", { id: order.id, status, type: giftsOnly ? "gift" : "" })}>查看详情<ChevronRight size={16} /></Link>{(order.allowed_actions || []).includes("SELECT_PROVIDER") && !isUnconfirmed(order) && <Button asChild><Link to={queryUrl("/order-detail", { id: order.id, status, type: giftsOnly ? "gift" : "" })}>查看报名</Link></Button>}</div></div>
        </article>)}</div>
      </State>
    </>
  )
}

export function OrderPage() {
  const store = useCurrentStore()
  const session = useSession("boss")
  const query = useQuery(),
    id = query.get("id"),
    addonPaymentId = Number(query.get("addon_payment_id")) || null,
    addonProposalId = Number(query.get("addon_proposal_id")) || null,
    [reason, setReason] = useState(""),
    [aftersaleProvider, setAftersaleProvider] = useState("ALL"),
    [cancelReason, setCancelReason] = useState(""),
    [orderDialog, setOrderDialog] = useState<"cancel" | "aftersale" | null>(null),
    [editedTarget, setEditedTarget] = useState(""),
    // 评价草稿按对象区分，切换对象直接读对应草稿，不再用 effect 往表单状态里回填。
    [drafts, setDrafts] = useState<Record<string, Row>>({}),
    { busy, run, error: actionError, clearError } = useAction(),
    { confirm, dialog } = useConfirm()
  const load = useLoad(async () => {
    if (!id) throw new Error("缺少订单编号，请从订单列表重新进入")
    const order = await api.get<any>(TRIAL_ORDER_PATHS.detail(id))
    let aftersale = null,
      aftersaleError = ""
    if (order.aftersale_status)
      try {
        aftersale = await api.get<any>(`${TRIAL_ORDER_PATHS.detail(id)}aftersale/`)
      } catch (error: any) {
        aftersaleError = error.message
      }
    return { order, aftersale, aftersaleError }
  }, [id, store.slug, session.revision])
  const order = load.data?.order,
    refundLabels = order ? bossRefundLabels(order) : null,
    details = orderBusinessDetails(order || {}, "boss"),
    giftOrder = !!(order?.is_gift_snapshot ?? order?.service?.is_gift),
    can = (action: string) =>
      !!order &&
      !isUnconfirmed(order) &&
      (order.allowed_actions || []).includes(action),
    targets = rows(order?.evaluation_targets),
    confirmedTerminationIds = Array.isArray(load.data?.aftersale?.confirmed_termination_provider_ids)
      ? load.data.aftersale.confirmed_termination_provider_ids.map(Number) : [],
    aftersaleTargets = targets.filter(item => item.provider_account_id &&
      !confirmedTerminationIds.includes(Number(item.provider_account_id))),
    needsAftersaleScopeReview = order?.status === "COMPLETED" && !!order?.aftersale_status &&
      (!Array.isArray(load.data?.aftersale?.confirmed_termination_provider_ids) || !!load.data?.aftersaleError),
    targetKey = (item: Row) =>
      item.provider_account_id
        ? "a:" + item.provider_account_id
        : "u:" + item.provider_legacy_id
  const cycle = accountCycle(session.token)
  const giftReceipt = cycle && id && giftOrder ? readIntent(feedGiftReceiptScope(cycle, id)) : null
  const giftBlocked = h5OrderGateBlocks(store)
  const cancelScope = "cancel-order-" + id
  const cancelIntent = id && order ? readIntent(cancelScope) : null
  const pointsGrab = order?.points_payment?.state === "CONFIRMED" && order.commission_allocation_pending === true &&
    order.required_provider_count === 1 && order.dispatch_route === "PUBLIC"
  const walletCancel = order?.wallet_cancel_receipt_available === true
  const canCancel = can("CANCEL") || Boolean(cancelIntent)
  useEffect(
    () =>
      schedulePendingOrderRefresh("boss", order ? [order] : [], load.reload),
    [order, id, load.reload]
  )
  // 当前评价对象：手动选过且仍未评价就用它，否则落到第一个未评价的陪玩。
  const pendingTarget = targets.find((item) => !item.reviewed)
  const target =
    editedTarget && targets.some((item) => targetKey(item) === editedTarget && !item.reviewed)
      ? editedTarget
      : pendingTarget
        ? targetKey(pendingTarget)
        : ""
  const draft = drafts[target] ?? {}
  const score = String(draft.score || "")
  const content = String(draft.content || "")
  const anonymous = !!draft.anonymous
  const dimensions: Row = {
    skill_score: draft.skill_score || "",
    attitude_score: draft.attitude_score || "",
    communication_score: draft.communication_score || "",
  }
  const editEvaluation = (patch: Row) => {
    if (!target) return
    setDrafts((value) => ({
      ...value,
      [target]: { score, content, anonymous, ...dimensions, ...patch },
    }))
  }
  async function mutation(path: string, payload: Row = {}) {
    try {
      await api.post(path, payload)
    } catch (error) {
      load.reload()
      throw error
    }
    load.reload()
  }
  function openOrderDialog(kind: "cancel" | "aftersale") {
    clearError()
    if (kind === "aftersale" && confirmedTerminationIds.length && aftersaleTargets.length)
      setAftersaleProvider(String(aftersaleTargets[0]?.provider_account_id))
    setOrderDialog(kind)
  }
  function cancel() {
    if (!order || !canCancel || cancelIntent?.blocked || busy || load.loading || load.error) return
    const path = `${TRIAL_ORDER_PATHS.detail(id!)}cancel/`
    if (pointsGrab || walletCancel || cancelIntent) {
      const original = cancelIntent || {id: requestId("order-cancel"), path, payload: {reason: cancelReason.trim()},
        display: {coin_units_per_coin: order.coin_units_per_coin, wallet_cancel: walletCancel && !pointsGrab}}
      if (original.path !== path || !original.id || typeof original.payload.reason !== "string") {
        toast.error("原取消凭证无法读取，请联系订单客服核对。")
        return
      }
      void run(async () => {
        storeIntent(cancelScope, original)
        try {
          const result = await api.post<Row>(path, {reason: original.payload.reason, client_request_id: original.id})
          if (result.status === "PENDING") {
            toast.info("已登记取消请求，退款结果待确认。")
          } else {
            const credit = result.wallet_credit
            const precise = original.display?.coin_units_per_coin === HUNDREDTH_COIN_UNIT
            const verified = original.display?.wallet_cancel === true
              ? matchesWalletCancellation(result, order.id, original.id)
              : result.status === "CANCELLED" && (!(precise || credit) || (
                result.client_request_id === original.id && credit?.coin_units_per_coin === HUNDREDTH_COIN_UNIT &&
                Number.isSafeInteger(credit.amount) && credit.amount > 0 &&
                Number.isSafeInteger(credit.transaction_id) && credit.transaction_id > 0 &&
                Number.isSafeInteger(result.points_return_hundredths) && result.points_return_hundredths > 0))
            if (!verified)
              throw new Error("取消退款回执待核对，请保留原请求。")
            storeIntent(cancelScope, null)
            toast.success("订单已取消")
          }
          setOrderDialog(null)
        } catch (error) {
          if (clearRejectedCancelIntent(cancelScope, original.id, error))
            toast.info("取消请求未被受理，已清除本地核对记录。")
          throw error
        } finally {
          load.reload()
        }
      }, "").catch(() => {})
      return
    }
    void run(async () => {
      await mutation(path, { reason: cancelReason.trim() })
      setOrderDialog(null)
    }, "订单已取消").catch(() => {})
  }
  function applyAftersale() {
    if (!order) return
    const pending = readIntent("aftersale-" + id)
    if (pending?.blocked) {
      toast.error("原售后申请凭证无法读取，请联系客服核对。")
      return
    }
    if (!pending && (needsAftersaleScopeReview || (confirmedTerminationIds.length > 0 &&
        !aftersaleTargets.some(item => String(item.provider_account_id) === aftersaleProvider)))) {
      toast.error("售后范围暂无法确认，请刷新订单或联系客服。")
      return
    }
    const original = pending || {
      id: requestId("aftersale"),
      path: `${TRIAL_ORDER_PATHS.detail(id!)}aftersale/`,
      payload: { reason: reason.trim(),
        affected_provider_account_ids: order.aftersale_scope_selection_available === true && aftersaleProvider !== "ALL"
          ? [Number(aftersaleProvider)] : null },
    }
    if (typeof original.payload.reason !== "string" || Array.from(original.payload.reason).length < 2) {
      toast.error("请填写至少 2 字问题说明")
      return
    }
    if (busy || load.loading || load.error) return
    void run(async () => {
      storeIntent("aftersale-" + id, original)
      try {
        await api.post(original.path, {
          ...original.payload,
          client_request_id: original.id,
        })
        storeIntent("aftersale-" + id, null)
        setReason("")
        setAftersaleProvider("ALL")
        setOrderDialog(null)
      } catch (error: any) {
        if (["AFTERSALE_ALREADY_OPEN", "AFTERSALE_REQUEST_CONFLICT", "AFTERSALE_REQUEST_PREVIOUS"].includes(error.errorCode))
          storeIntent("aftersale-" + id, null)
        throw error
      } finally {
        load.reload()
      }
    }, "售后问题已提交").catch(() => {})
  }
  async function evaluate() {
    const selected = targets.find(
      (item) => targetKey(item) === target && !item.reviewed
    )
    if (targets.length && !selected) throw new Error("请选择尚未评价的陪玩")
    if (!score || ["skill_score", "attitude_score", "communication_score"].some(key => !dimensions[key]))
      throw new Error("请选择综合、技术、态度和沟通四项评分")
    const identity = selected
      ? selected.provider_account_id
        ? { provider_account_id: selected.provider_account_id }
        : { provider_legacy_id: selected.provider_legacy_id }
      : {}
    await mutation(TRIAL_ORDER_PATHS.evaluate, {
      order_id: Number(id),
      ...identity,
      score: Number(score),
      ...Object.fromEntries(
        Object.entries(dimensions)
          .filter(([, value]) => value !== "")
          .map(([key, value]) => [key, Number(value)])
      ),
      content: content.trim(),
      is_anonymous: anonymous,
    })
    setDrafts((value) => {
      const next = { ...value }
      delete next[target]
      return next
    })
  }
  const aftersaleIntent = readIntent("aftersale-" + id)
  const canAftersale =
    order &&
    !isUnconfirmed(order) &&
    (!!aftersaleIntent || (order.can_aftersale === true &&
      ["IN_SERVICE", "COMPLETED"].includes(order.status) &&
      ["PAID", "PARTIALLY_REFUNDED"].includes(order.payment_status) &&
      order.aftersale_status !== "REFUNDED"))
  return (
    <>
      <BackLink to={queryUrl("/orders", { status: query.get("status"), type: query.get("type") })}>我的订单</BackLink>
      <OrderSyncBar loading={load.loading} error={load.error} snapshot={order} reload={load.reload} />
      <Title
        title="订单详情"
        description="核对服务进度、费用明细与可执行操作。"
      />
      <State {...load}>
        {order && (
          <div className="boss-order-detail">
            <Panel className="boss-order-summary-panel">
              <section className={"boss-order-status-hero" + (isUnconfirmed(order) ? " payment-unknown" : order.status !== "CANCELLED" ? " dark-summary" : "")} aria-label="订单金额与状态摘要">
                <div className="boss-order-status-main"><div className="boss-order-status-label"><span>{refundLabels?.amountLabel || (isUnconfirmed(order) ? "待核对金额" : "本单实付")}</span><Badge variant="outline">{statusText(order)}</Badge></div><p className="boss-order-status-amount">{money(order.amount, order.coin_units_per_coin)}<small>{coinUnit()}</small></p>{refundLabels?.heroSummary && <p className="boss-order-status-progress" style={{ marginTop: 8 }}>{refundLabels.heroSummary}</p>}<p className="boss-order-status-progress">{isUnconfirmed(order) ? "付款情况待确认，请核对钱包流水或联系客服。" : order.fulfillment}</p>{order.pending_deadline_expired && !isUnconfirmed(order) && <p className="boss-order-status-deadline">已到接单期限，等待平台处理。长时间未更新请联系客服。</p>}</div>
                <div className="boss-order-status-meta"><div><div><p>订单编号</p><strong>{(order.entity_no || order.order_no)}</strong></div><Button variant="ghost" onClick={() => void navigator.clipboard.writeText((order.entity_no || order.order_no)).then(() => toast.success("订单编号已复制")).catch(() => toast.error("复制失败，请长按订单编号复制"))}><Copy size={16} />复制</Button></div><p><span>下单时间</span><time>{date(order.created_at)}</time></p></div>
              </section>
            </Panel>
            <OrderJourney order={order} audience="boss" />
            <div className="boss-order-detail-columns">
              <div className="boss-order-detail-main">
                <AddonRefundProposals key={`${order.id}:${addonPaymentId || ""}:${addonProposalId || ""}`} role="boss" orderId={order.id} initialPaymentId={addonPaymentId} initialProposalId={addonProposalId} api={api} />
                {order.room_required_snapshot === true && <RoomCompletionPanel key={order.id} orderId={order.id} status={order.status} onSaved={load.reload} />}
            {can("SELECT_PROVIDER") && !order.pending_deadline_expired && (
              <Panel icon={UsersRound} title="挑选接单陪玩" className="boss-order-provider-selection">
                <p className="boss-muted">
                  按本单已付总金额服务，组队报名需等待队友确认。
                </p>
                {rows(order.applications).map((item) => (
                  <div className="boss-list-row boss-order-applicant" key={item.id}>
                    <div className="boss-order-applicant-identity"><div className="boss-order-applicant-avatars" aria-hidden="true">{rows(item.members).map((member, index) => <span key={member.id || member.provider_id || index}>{String(member.nickname || "陪玩").slice(0, 1)}</span>)}</div><div><div className="boss-order-applicant-heading"><strong>{rows(item.members).map(member => formatProviderName(member.nickname, store.provider_name_prefix)).filter(Boolean).join(" + ")}</strong><Badge variant="outline" className={item.ready ? "ready" : "not-ready"}>{item.ready ? "可选择" : "暂不可选择"}</Badge></div><p className="boss-muted">{rows(item.members).map(member => member.level).filter(Boolean).join(" / ")}{item.team_size != null && ` · ${item.team_size}人服务`}</p></div></div>
                    {rows(item.members).map(member => member.recording?.audio_url && <div key={member.id} className="boss-order-audition-audio"><span>{formatProviderName(member.nickname, store.provider_name_prefix)} · {member.recording.title}</span><PrivateAudio role="boss" src={member.recording.audio_url} label={`试听${formatProviderName(member.nickname, store.provider_name_prefix)}的报名录音`} /></div>)}
                    {!item.ready && <p className="boss-order-applicant-reason">{item.not_ready_reason || "等待队友确认"}</p>}
                    <Button
                      variant="outline"
                      className="right"
                      disabled={
                        !item.ready || busy || load.loading || !!load.error
                      }
                      onClick={() =>
                        confirm({
                          title: `选择 ${item.team_size} 名陪玩`,
                          description:
                            rows(item.members)
                              .map((member) => formatProviderName(member.nickname, store.provider_name_prefix))
                              .join("、") +
                            `，按本单实付 ${money(order.amount, order.coin_units_per_coin)} ${coinUnit()}提供服务。`,
                          confirm: "确认选择",
                          action: () =>
                            mutation(
                              `${TRIAL_ORDER_PATHS.detail(id!)}applications/${item.id}/select/`
                            ),
                        })
                      }
                    >
                      选择本组
                    </Button>
                  </div>
                ))}
                {!rows(order.applications).length && (
                  <p>正在等待陪玩报名，可稍后刷新。</p>
                )}
              </Panel>
            )}
                <Panel icon={Clock3} title={giftOrder ? "赠礼记录" : "服务进度"}>
                  <ol className="boss-timeline">
                    {(isUnconfirmed(order) ? [["订单已创建", order.created_at]] : giftOrder ? [
                      [order.status === "COMPLETED" ? "礼物已送达" : "礼物订单已创建", order.completed_at || order.created_at],
                      ["订单已取消", order.cancelled_at],
                      ["退款入账", order.refunded_at],
                    ] : [
                      ["下单成功", order.created_at],
                      ...(!isUnconfirmed(order)
                        ? [
                            ["陪玩已接单", order.grabbed_at],
                            ["服务已开始", order.in_service_at],
                            ["服务已完成", order.completed_at],
                            ["订单已取消", order.cancelled_at],
                            ["退款入账", order.refunded_at],
                          ]
                        : []),
                    ])
                      .filter(([, value]) => value)
                      .map(([name, value]) => (
                        <li key={name}>
                          <span>{name}</span>
                          <time>{date(value)}</time>
                        </li>
                      ))}
                  </ol>
                </Panel>
                {bossOrderPresentation(order).teamProgressNeedsReview && (
                  <Panel icon={Headphones} title="双陪履约进度">
                    <p>
                      历史双陪订单尚无逐人凭证进度，请联系客服核对后继续履约。
                    </p>
                  </Panel>
                )}
                {bossOrderPresentation(order).zeroPaymentCancelled && (
                  <p className="boss-muted">实付为 0，无需退回余额。</p>
                )}
                {order.team_progress && !isUnconfirmed(order) && (
                  <Panel icon={Headphones} title="双陪履约进度">
                    <p>
                      {order.team_progress.stage === "ENTRY" ? "入队" : "结单"}
                      截图：{order.team_progress.submitted_count} /{" "}
                      {order.team_progress.total_count}
                    </p>
                    {rows(order.team_progress.members).map((item) => (
                      <div
                        className="boss-list-row"
                        key={item.id || item.provider_id}
                      >
                        <div>
                          <strong><ProviderName value={item.nickname || item.provider_name} /></strong>
                          <p className="boss-muted">
                            {item.submitted ? "已提交凭证" : "等待提交"}
                          </p>
                        </div>
                      </div>
                    ))}
                  </Panel>
                )}
                {!isUnconfirmed(order) && <DualHourlyCompletion role="boss" order={order} Button={Button} onChanged={load.reload} />}
                {!isUnconfirmed(order) && !giftOrder && !order.source_order && <SingleEarlyCompletion role="boss" order={order} Button={Button} onChanged={load.reload} />}
                {giftReceipt && !giftReceipt.blocked && (
                  <Button asChild variant="outline"><Link to={queryUrl("/gifts", { receipt_order: order.id })}>核对动态赠礼</Link></Button>
                )}
                {order.status === "COMPLETED" && !giftOrder && (
                  <Button asChild variant="outline"><Link to={queryUrl("/messages", { tab: "providers", service_order_id: order.id })}>去陪玩动态评价</Link></Button>
                )}
                {can("EVALUATE") && (
                  <Panel icon={Star} title="评价本次服务">
                    <form
                      className="boss-form"
                      onSubmit={(event) => {
                        event.preventDefault()
                        void run(evaluate, "评价已提交").catch(() =>
                          load.reload()
                        )
                      }}
                    >
                      {targets.length > 0 && <div><p className="boss-order-evaluation-label">选择评价对象</p><div className="boss-order-evaluation-targets">{targets.map(item => <Button type="button" key={targetKey(item)} variant={targetKey(item) === target && !item.reviewed ? "default" : "outline"} disabled={item.reviewed || busy} aria-pressed={targetKey(item) === target && !item.reviewed} onClick={() => setEditedTarget(targetKey(item))}>{item.name || item.provider_name || item.nickname ? <ProviderName value={item.name || item.provider_name || item.nickname} /> : "本次陪玩"}{item.reviewed && " · 已评价"}</Button>)}</div></div>}
                      <Choice label="综合评分" value={score} disabled={busy}
                        onChange={value => editEvaluation({ score: value })}
                        options={[{ value: "", label: "请选择" }, ...[5, 4, 3, 2, 1].map(value => ({ value, label: value + " 分" }))]} />
                      <Field
                        label="评价内容"
                        value={content}
                        onChange={(value) => editEvaluation({ content: value })}
                        multiline
                        maxLength={500}
                        disabled={busy}
                        placeholder="分享你的真实体验（选填）"
                      />
                      <div className="boss-form-grid">
                        {[
                          ["skill_score", "技术表现"],
                          ["attitude_score", "服务态度"],
                          ["communication_score", "沟通体验"],
                        ].map(([key = "", title = ""]) => (
                          <Choice
                            key={key}
                            label={title}
                            value={dimensions[key]}
                            disabled={busy}
                            onChange={(value) =>
                              editEvaluation({ [key]: value })
                            }
                            options={[
                              { value: "", label: "请选择" },
                              ...[5, 4, 3, 2, 1].map((value) => ({
                                value,
                                label: value + " 分",
                              })),
                            ]}
                          />
                        ))}
                      </div>
                      <label className="boss-order-evaluation-anonymous" htmlFor="boss-order-anonymous">匿名评价<Switch id="boss-order-anonymous" checked={anonymous} disabled={busy} onCheckedChange={value => editEvaluation({ anonymous: value })} /></label>
                      <Button className="boss-order-evaluation-submit" aria-busy={busy} disabled={busy || load.loading || !!load.error}>
                        {busy ? "正在提交…" : "提交评价"}
                      </Button>
                    </form>
                  </Panel>
                )}
                {rows(order.evaluations).length > 0 && (
                  <Panel icon={MessageSquareText} title="我的评价">
                    {rows(order.evaluations).map((item) => (
                      <article key={item.id} className="boss-order-review-entry">
                          <header><p>{item.provider_name ? <ProviderName value={item.provider_name} /> : "本次陪玩"}</p><Badge variant="secondary">{item.score} 分</Badge></header>
                          <p className="boss-order-review-content">{item.content || "未填写文字评价"}</p>
                          <p className="boss-order-review-dimensions">
                            {[
                              ["skill_score", "技术"],
                              ["attitude_score", "态度"],
                              ["communication_score", "沟通"],
                            ]
                              .filter(([key]) => key != null && item[key] != null)
                              .map(([key, title]) => `${title} ${item[key ?? ""] ?? ""} 分`)
                              .join(" · ")}
                          </p>
                          {item.reply_content && (
                            <p className="boss-order-review-reply">
                              <span>{item.reply_author === "PROVIDER" ? "陪玩回复：" : item.reply_author ? "客服回复：" : "回复："}</span>{item.reply_content}
                            </p>
                          )}
                      </article>
                    ))}
                  </Panel>
                )}
              </div>
              <aside className="boss-order-detail-aside" aria-label="订单资料与售后">
                <Panel icon={ReceiptText} title="服务与费用">
                  <h3 className="boss-order-service-name">{order.service_name_snapshot || order.service?.name || "服务订单"}</h3>
                  {(order.game_category_name || order.service?.game_category_name) && <p className="boss-order-service-category">{order.game_category_name || order.service?.game_category_name}</p>}
                  <Info entries={[
                    ["购买数量", order.game_rounds == null ? undefined : order.game_rounds + " " + (order.quantity_unit || "份")],
                    ["原价", money(order.original_amount, order.coin_units_per_coin) + " " + coinUnit()],
                    ["会员优惠", giftOrder && Number(order.boss_discount) === 0 ? undefined : money(order.boss_discount, order.coin_units_per_coin) + " " + coinUnit()],
                    ["活动优惠", giftOrder && Number(order.promo_discount) === 0 ? undefined : money(order.promo_discount, order.coin_units_per_coin) + " " + coinUnit()],
                    ["优惠券抵扣", giftOrder && Number(order.coupon_discount) === 0 ? undefined : money(order.coupon_discount, order.coin_units_per_coin) + " " + coinUnit()],
                    [refundLabels?.amountLabel || (isUnconfirmed(order) ? "待核对金额" : "本单实付"), money(order.amount, order.coin_units_per_coin) + " " + coinUnit()],
                    ["支付状态", paymentText(order)],
                    ["接单截止", !isUnconfirmed(order) && order.status === "PENDING" ? date(order.auto_cancel_at) : undefined],
                    [details.cancelReasonLabel, details.cancelReason],
                  ]} />
                  {giftOrder && order.remark && <div className="boss-order-detail-note"><p>赠礼备注</p><div>{order.remark}</div></div>}
                  {order.roulette_result?.name && <div className="boss-order-detail-note"><strong>本次抽签结果：{order.roulette_result.name}</strong><p>{order.roulette_result.description}</p></div>}
                  {order.source_order && <Button asChild variant="outline" className="boss-order-section-action"><Link to={"/order-detail?id=" + order.source_order}>查看关联服务订单</Link></Button>}
                  {order.reservation_origin && <div className="boss-order-detail-note"><p>原预约时段：{date(details.reservation?.startTime)} 至 {date(details.reservation?.endTime)}</p><Button asChild variant="outline" className="boss-order-section-action"><Link to={details.reservation!.destination}>查看原预约</Link></Button></div>}
                </Panel>
                <Panel icon={Headphones} title={giftOrder ? "赠礼对象" : "陪玩安排"}>
                  <Info entries={[[giftOrder ? "赠礼对象" : "陪玩", providerNames(order, store.provider_name_prefix)]]} />
                </Panel>
                {!giftOrder && <Panel icon={Gamepad2} title="游戏信息">
                  <Info entries={[["游戏大区", details.gameRegion], ["游戏昵称", details.gameNickname], ["游戏 UID", details.gameUid]]} />
                  {order.remark && <div className="boss-order-detail-note"><p>服务备注</p><div>{order.remark}</div></div>}
                </Panel>}
                {!isUnconfirmed(order) && (
                  <Panel icon={ShieldCheck} title="售后与实销进度">
                    <Info
                      entries={[
                        [
                          "售后状态",
                          order.aftersale_status
                            ? label(order.aftersale_status)
                            : "无进行中售后",
                        ],
                        [
                          "实销确认",
                          order.consumption_confirmed_at
                            ? date(order.consumption_confirmed_at)
                            : "尚未确认",
                        ],
                        [
                          "计时节点",
                          order.consumption_ready_at
                            ? date(order.consumption_ready_at)
                            : undefined,
                        ],
                        ["售后范围", load.data?.aftersale ? (load.data.aftersale.affected_provider_account_ids?.length
                          ? (load.data.aftersale.affected_provider_names || []).map((name: string) => formatProviderName(name, store.provider_name_prefix)).join("、") || "陪玩信息待核对" : "整单") : undefined],
                        ["售后申请", load.data?.aftersale?.reason],
                        ["处理说明", load.data?.aftersale?.resolution],
                      ]}
                    />
                    {order.aftersale_status === "OPEN" && (
                      <p className="boss-muted">
                        售后处理中，请等待平台处理结果。
                      </p>
                    )}
                    {order.aftersale_status === "OPEN" && ["IN_SERVICE", "COMPLETED"].includes(order.status) &&
                      <NegotiationProposalPanel role="boss" orderId={order.id}
                        names={Object.fromEntries((load.data?.aftersale?.affected_provider_account_ids || []).map((id: number, index: number) =>
                          [Number(id), <ProviderName value={load.data?.aftersale?.affected_provider_names?.[index] || "陪玩"} />]))} />}
                    {rows(load.data?.aftersale?.history).map((item, index) => (
                      <div
                        className="boss-list-row"
                        key={afterSaleHistoryKey(item, index)}
                      >
                        <div>
                          <strong>
                            {label(item.status)} ·{" "}
                            {date(item.resolved_at || item.created_at)}
                          </strong>
                          <p>{item.reason}</p>
                          <p className="boss-muted">{item.resolution}</p>
                        </div>
                      </div>
                    ))}
                    {load.data?.aftersaleError && (
                      <div className="boss-feedback error">
                        <p>{load.data.aftersaleError}</p>
                        <Button variant="outline" onClick={load.reload}>
                          重新读取售后详情
                        </Button>
                      </div>
                    )}
                    {canAftersale && <Button variant="outline" className="boss-order-section-action" onClick={() => openOrderDialog("aftersale")} disabled={busy || load.loading || !!load.error}>提交或核对售后申请</Button>}
                  </Panel>
                )}
                {!isUnconfirmed(order) && order.refund_summary && refundLabels && (
                  <Panel icon={WalletCards} title="退款记录">
                    <Info
                      entries={[
                        ["累计退款", refundLabels.total],
                        ["退款后保留金额", refundLabels.remaining],
                      ]}
                    />
                    {refundLabels.records.map((item) => (
                      <div key={item.id} className="boss-list-row">
                        <div>
                          <strong>{item.amountLabel}</strong>
                          <p>{item.reason}</p>
                          {item.wallet_credit === null ? <p>原路入账待核对</p> : item.wallet_credit && (
                            <p>实际退回 {money(item.wallet_credit.amount, item.wallet_credit.coin_units_per_coin)} {coinUnit()}</p>
                          )}
                          {item.points_return_hundredths === null ? <p>积分退回待核对</p> :
                            typeof item.points_return_hundredths === "number" && <p>退回 {item.points_return_hundredths / 100} 积分</p>}
                          <small className="boss-muted">
                            {date(item.created_at)}
                          </small>
                          {rows(item.coupon_results).map((coupon) => (
                            <p key={coupon.id || coupon.name}>
                              {coupon.name || "优惠券"}：{coupon.label}
                            </p>
                          ))}
                          {rows(item.gift_claim_results).map((claim) => (
                            <p key={claim.id}>
                              <Link to={"/reward-claim?id=" + claim.id}>
                                {claim.name || "关联权益"}：
                                {claim.outcome === "CANCELLED"
                                  ? "未交付，已撤销"
                                  : "已交付，保留记录"}
                              </Link>
                            </p>
                          ))}
                          {item.gift_rights_preserved && (
                            <p className="boss-muted">如已获得赠礼权益，将继续保留；未交付权益继续交付</p>
                          )}
                          {item.safety_box_replenishment && (
                            <p className="boss-muted">
                              {item.safety_box_replenishment ===
                              "WAITING_SETTLEMENT"
                                ? "报酬结算后，按会员权益发放下一张券"
                                : item.safety_box_replenishment === "SETTLED"
                                  ? "会员权益请在我的券查看"
                                  : ""}
                            </p>
                          )}
                          {item.gift_naming_result && (
                            <p className="boss-muted">
                              本次处理后冠名截止：
                              {date(item.gift_naming_result.expires_at)}
                            </p>
                          )}
                        </div>
                      </div>
                    ))}
                    <Button asChild variant="outline">
                      <Link to="/wallet?tx_type=REFUND">查看钱包流水</Link>
                    </Button>
                  </Panel>
                )}
                {can("TIP") && !giftBlocked && (
                  <Panel icon={Heart} title="把欣赏送给 TA">
                    <p className="boss-muted">
                      选择本次订单的陪玩，送出一份心意。
                    </p>
                    <Button asChild variant="outline" className="boss-order-section-action">
                      <Link to={"/gifts?order_id=" + id}><Gift size={16} />挑选礼物</Link>
                    </Button>
                  </Panel>
                )}
              </aside>
            </div>
            <div className="boss-order-detail-actions">
              <div><p>当前状态</p><strong>{statusText(order)}</strong></div>
              <div className="boss-order-detail-action-buttons">
                {canCancel && <Button type="button" variant="outline" className="boss-order-cancel" disabled={busy || load.loading || !!load.error} onClick={() => openOrderDialog("cancel")}>{cancelIntent ? "核对原取消" : "取消订单"}</Button>}
                {!isUnconfirmed(order) && order.refund_summary && <Button asChild variant="outline"><Link to="/wallet?tx_type=REFUND">退款流水</Link></Button>}
                <Button asChild><Link to={"/support?order_id=" + id}><MessageSquareText size={16} />联系订单客服</Link></Button>
              </div>
            </div>
          </div>
        )}
      </State>
      <Dialog open={!!orderDialog} onOpenChange={open => { if (!busy && !open) setOrderDialog(null) }}>
        <DialogContent className={"boss-order-form-dialog " + (orderDialog === "cancel" ? "boss-order-cancel-dialog" : "boss-order-aftersale-dialog")} closeDisabled={busy}>
          <DialogHeader>
            <DialogTitle>{orderDialog === "cancel" ? (cancelIntent ? "核对原取消" : "确认取消订单？") : aftersaleIntent ? "核对原售后申请" : "提交订单售后"}</DialogTitle>
            <DialogDescription>{orderDialog === "cancel" ? <>本单实付 {money(order?.amount, order?.coin_units_per_coin)} {coinUnit()}。{order?.points_payment?.state === "CONFIRMED" ? `另使用 ${order.points_payment.points_hundredths / 100} 积分抵扣 ${money(order.points_payment.discount_units, order.points_payment.coin_units_per_coin)} ${coinUnit()}。符合取消条件时，店币和积分将分别退回。` : order?.points_payment?.state === "REVIEW" ? "积分付款信息待核对，请联系订单客服。" : bossOrderPresentation(order || {}).zeroPayment ? "实付为 0，无需退回余额。" : "符合取消条件时，已付金额将退回余额。"}{order?.cancel_coupon_nonrefundable ? "本单已核销的券取消后不返还。" : ""}</> : "请说明遇到的问题，提交后可在订单中查看处理进度。"}</DialogDescription>
          </DialogHeader>
          {orderDialog === "cancel" ? <>
            <Field label="取消原因（选填）" value={cancelIntent?.payload.reason ?? cancelReason} onChange={setCancelReason} multiline maxLength={255} disabled={busy || !!cancelIntent} placeholder="可填写取消原因" />
            {cancelIntent && <p role={cancelIntent.blocked ? "alert" : "status"}>{cancelIntent.blocked ? "原取消凭证无法读取，请联系订单客服核对。" : "退款结果待确认，将沿原取消请求核对。"}</p>}
            {cancelIntent && <p className="boss-muted">仅清除本机待核对标记，不代表已退款，请先核对订单状态。</p>}
          </> : <>
            <p className="boss-muted">{order?.entity_no || order?.order_no}</p>
            {confirmedTerminationIds.length > 0 && <p className="boss-muted">{aftersaleTargets.length
              ? "已确认终止的陪玩不能再次申请售后，请选择其他陪玩。"
              : "当前没有可选择的陪玩，请联系客服核对。"}</p>}
            {needsAftersaleScopeReview && !aftersaleIntent && <p role="alert" className="text-destructive">售后范围暂无法核对，请刷新订单或联系客服。</p>}
            {order?.aftersale_scope_selection_available === true && (confirmedTerminationIds.length > 0 || targets.filter(item => item.provider_account_id).length > 1) && aftersaleTargets.length > 0 && <Choice
              label="涉及的陪玩"
              value={aftersaleIntent ? String(aftersaleIntent.payload.affected_provider_account_ids?.[0] ?? "ALL") : aftersaleProvider}
              onChange={setAftersaleProvider}
              options={[...(confirmedTerminationIds.length ? [] : [{ value: "ALL", label: "整单或无法确定" }]), ...aftersaleTargets
                .map(item => ({ value: String(item.provider_account_id), label: formatProviderName(item.name, store.provider_name_prefix) || "陪玩" }))]}
              disabled={busy || !!aftersaleIntent}
            />}
            <Field label="问题说明" value={aftersaleIntent?.payload.reason ?? reason} onChange={setReason} multiline maxLength={1000} disabled={busy || !!aftersaleIntent} placeholder="请描述至少 2 字的问题，便于客服核对" />
            {aftersaleIntent && <p role={aftersaleIntent.blocked ? "alert" : undefined} className={aftersaleIntent.blocked ? "text-destructive" : "boss-muted"}>{aftersaleIntent.blocked ? "原售后申请凭证无法读取，请联系客服核对。" : "原申请结果尚待核对，将使用原请求再次查询，避免重复提交。"}</p>}
          </>}
          {actionError && <p role="alert" className="text-destructive">{actionError}</p>}
          {(load.loading || load.error) && <p role="status" className="boss-muted">{load.error ? "订单状态读取失败，请关闭弹窗后刷新状态。" : "正在核对最新订单状态…"}</p>}
          <DialogFooter>
            {orderDialog === "cancel" && cancelIntent && <Button type="button" variant="ghost" disabled={busy} onClick={() => {
              abandonCancelIntent(cancelScope)
              setCancelReason("")
              setOrderDialog(null)
              load.reload()
              toast.info("已清除本地核对记录，请按最新订单状态处理")
            }}>放弃本地核对记录</Button>}
            <Button type="button" variant="outline" disabled={busy} onClick={() => setOrderDialog(null)}>{orderDialog === "cancel" ? "保留订单" : "取消"}</Button>
            <Button type="button" variant={orderDialog === "cancel" ? "destructive" : "default"} disabled={busy || load.loading || !!load.error || (orderDialog === "cancel" ? !canCancel || !!cancelIntent?.blocked || (!cancelIntent && order?.points_payment?.state === "REVIEW") : !canAftersale || !!aftersaleIntent?.blocked || (!aftersaleIntent && (needsAftersaleScopeReview || (confirmedTerminationIds.length > 0 && aftersaleTargets.length === 0))))} aria-busy={busy} onClick={orderDialog === "cancel" ? cancel : applyAftersale}>{busy ? "正在提交…" : orderDialog === "cancel" ? (cancelIntent ? "核对原取消" : "确认取消") : aftersaleIntent ? "核对原申请" : "提交问题"}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {dialog}
    </>
  )
}
