import { RecordSection as FormSection } from "./OrderRecordVisual"
import { coinText, coinUnit, COIN_UNIT, HUNDREDTH_COIN_UNIT, orderRefundRemaining, parseCoinAmount, refundRoundingText, type CoinUnitsPerCoin } from "@pilot/shared"
import { useEffect, useRef, useState } from "react"
import { ApiError, getSession } from "@pilot/shared"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Textarea } from "@/components/ui/textarea"
import {
  DataTable,
  Feedback,
  MutationDialog,
  type Row,
} from "@/components/business"
import { refundPlanChanged } from "@/lib/reviews"
import { request, requestId } from "@/api/request"
import { amountToCoinNumber, amountToPilotCoin, pilotCoinToAmount } from "@/lib/format"
import { giftWalletRefundQuote, pendingMixedRefund, reviewedMixedRefund } from "@/lib/mixed-refund-review"
import { orderRefundRecoveryView } from "@/lib/order-refund-recovery"
import { matchesSegmentRefundPreview, segmentRefundPreviewBody, segmentRefundPreviewUnits } from "@/lib/segment-refund-review"

function parseAmount(value: string, positive = false) {
  if (!/^\d+(?:\.\d)?$/.test(value.trim()))
    throw new Error(coinText("浪花金额须为非负数，最多一位小数。"))
  const amount = pilotCoinToAmount(value)
  if (!Number.isSafeInteger(amount) || (positive && amount <= 0))
    throw new Error("请填写有效的正数金额。")
  return amount
}
export default function RefundDialog({
  order,
  onClose,
  onSaved,
}: {
  order: Row
  onClose: () => void
  onSaved: () => void
}) {
  const preciseGiftOrder = order.is_gift_snapshot && order.precise_income?.coin_units_per_coin === HUNDREDTH_COIN_UNIT
  const [amount, setAmount] = useState("")
  const [reason, setReason] = useState("")
  const [quote, setQuote] = useState<Row | null>(null)
  const [negotiated, setNegotiated] = useState<Row[]>([])
  const [subsidy, setSubsidy] = useState<Row | null>(null)
  const [segmentUnits, setSegmentUnits] = useState<CoinUnitsPerCoin | null>(null)
  const segmentMode = segmentUnits !== null
  const [segmentCandidates, setSegmentCandidates] = useState<Row[]>([])
  const [affected, setAffected] = useState<number[] | null>(null)
  const [scopeLocked, setScopeLocked] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [reviewed, setReviewed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [intent, setIntent] = useState(() => requestId("refund"))
  const [pending, setPending] = useState(() => pendingMixedRefund(Number(order.id)))
  const mixedFullRefund = quote?.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT
  const giftRefund = giftWalletRefundQuote(quote, order.is_gift_snapshot === true)
  const preciseGiftRefund = giftRefund !== null || (quote?.coin_units_per_coin === HUNDREDTH_COIN_UNIT && preciseGiftOrder)
  const giftFullRefund = giftRefund?.fullRefundOnly === true
  const giftCaseRequired = giftRefund?.aftersaleId != null && giftRefund.aftersaleId !== order.ticketId
  const reviewWalletCredit = mixedFullRefund || preciseGiftRefund
  const rounding = refundRoundingText(quote?.rounding_to_store_amount, quote?.coin_units_per_coin)
  const remaining = orderRefundRemaining(order)
  const orderUnits = order.coin_units_per_coin ?? COIN_UNIT
  const refundUnits = order.refund_summary?.coin_units_per_coin ?? orderUnits
  const wholeCoinRefund = (orderUnits === HUNDREDTH_COIN_UNIT || preciseGiftOrder) &&
    !segmentMode && !subsidy && negotiated.length === 0
  const sequence = useRef(0)
  const alive = useRef(true)
  const owner = useRef(getSession("admin").revision)
  const current = (id: number) =>
    alive.current &&
    sequence.current === id &&
    getSession("admin").revision === owner.current
  function invalidate() {
    ++sequence.current
    setQuote(null)
    setReviewed(false)
    setBusy(false)
    setError("")
    setIntent(requestId("refund"))
  }
  async function readSegmentPreview(input: string, units: CoinUnitsPerCoin, scope?: number[]) {
    const body = segmentRefundPreviewBody(input, units, scope)
    const {data} = await request<Row>({url: `/orders/${order.id}/segment-refund-preview/`, method: "POST", data: body})
    if (!matchesSegmentRefundPreview(data, Number(order.id), body))
      throw new Error("逐段试算与原订单、提交金额或单位不一致，请重新读取。")
    return data
  }
  function applySegmentPreview(data: Row) {
    setSegmentCandidates(data.candidates)
    setAffected(data.scope)
    setScopeLocked(data.scope_locked)
    setQuote(data)
  }
  async function preview(initialize = false) {
    const id = ++sequence.current
    setBusy(true)
    setError("")
    setQuote(null)
    setReviewed(false)
    try {
      let response: Row
      let requested: number | null = null
      let requestedUnits: CoinUnitsPerCoin = COIN_UNIT
      if (segmentUnits !== null && !initialize) {
        const result = await readSegmentPreview(amount, segmentUnits, affected ?? undefined)
        if (current(id)) applySegmentPreview(result)
        return
      } else if (subsidy) {
        const allocations = subsidy.shares.map((row: Row) => ({
          share_id: row.share_id,
          amount: parseAmount(row.input),
        }))
        response = (
          await request<Row>({
            url: `/orders/${order.id}/subsidy-negotiation-preview/`,
            method: "POST",
            data: { allocations },
          })
        ).data
      } else if (negotiated.length) {
        requested = parseAmount(amount, true)
        const allocations = negotiated.map((row) => ({
          key: row.key,
          amount: parseAmount(row.input),
        }))
        if (allocations.reduce((sum, row) => sum + row.amount, 0) !== requested)
          throw new Error("各方承担金额合计须等于本次退款金额。")
        response = (
          await request<Row>({
            url: `/orders/${order.id}/negotiated-refund-preview/`,
            method: "POST",
            data: { refund_amount: requested, allocations },
          })
        ).data
      } else {
        if (!initialize && !mixedFullRefund && !giftFullRefund) {
          if (wholeCoinRefund && amount.trim()) {
            if (!/^\d+$/.test(amount.trim())) throw new Error(coinText("请输入整数浪花。"))
            requestedUnits = HUNDREDTH_COIN_UNIT
            requested = parseCoinAmount(amount, requestedUnits)
            if (requested <= 0) throw new Error("请填写有效的正数金额。")
          } else if (!wholeCoinRefund) {
            requested = parseAmount(amount, true)
          }
        }
        response = (
          await request<Row>({
            url: `/orders/${order.id}/refund-preview/`,
            params: requested == null ? undefined : { refund_amount: requested,
              ...(requestedUnits === HUNDREDTH_COIN_UNIT ? { coin_units_per_coin: requestedUnits } : {}) },
          })
        ).data
      }
      if (!current(id)) return
      if (segmentMode) throw new Error("本单的退款试算入口已变化，请从订单重新打开。")
      if (Number(response.order_id) !== Number(order.id))
        throw new Error("试算返回的订单不匹配，请重新读取。")
      if (response.wallet_coin_units_per_coin !== undefined &&
          (response.wallet_coin_units_per_coin !== HUNDREDTH_COIN_UNIT || !response.full_refund ||
           !Number.isSafeInteger(response.wallet_credit_amount) || response.wallet_credit_amount <= 0))
        throw new Error("试算未返回可核对的退款实退金额。")
      giftWalletRefundQuote(response, order.is_gift_snapshot === true)
      if (response.points_full_refund && (!Number.isSafeInteger(response.refund_points_hundredths) ||
          response.refund_points_hundredths <= 0))
        throw new Error("试算未返回可核对的退回积分。")
      if (requested != null && ((response.coin_units_per_coin ?? COIN_UNIT) !== requestedUnits || response.refund_amount !== requested))
        throw new Error("试算金额与输入不一致，请重新试算。")
      if (wholeCoinRefund && response.refund_amount != null && response.coin_units_per_coin !== HUNDREDTH_COIN_UNIT)
        throw new Error("退款金额单位已变化，请重新读取订单。")
      if (initialize && !wholeCoinRefund && response.coin_units_per_coin !== HUNDREDTH_COIN_UNIT && response.refund_amount != null)
        setAmount(String(amountToCoinNumber(response.refund_amount)))
      setQuote(response)
    } catch (cause) {
      if (!current(id)) return
      if (!(cause instanceof ApiError)) {
        setError(cause instanceof Error ? cause.message : "试算未完成，请核对输入后重试。")
        return
      }
      const code = cause.errorCode ?? ""
      if (!initialize && segmentMode && code === "WALLET_UNIT_CHANGED") {
        void preview(true)
      } else if (code === "SEGMENT_SETTLEMENT_REFUND_REVIEW") {
        try {
          const units = segmentRefundPreviewUnits(cause.data)
          if (units === null) throw new Error("逐段试算的金额单位待核对，请重新读取订单。", { cause })
          const initialAmount = remaining == null ? null : Math.floor(amountToCoinNumber(remaining, refundUnits))
          if (!amount.trim() && (initialAmount == null || !Number.isSafeInteger(initialAmount) || initialAmount <= 0))
            throw new Error("剩余可退金额待核对，请重新读取订单。", { cause })
          const input = amount.trim() ? amount : String(initialAmount)
          if (segmentUnits !== units) {
            setSegmentCandidates([])
            setSegmentUnits(units)
          }
          setAmount(input)
          const data = await readSegmentPreview(input, units, affected ?? undefined)
          if (current(id)) applySegmentPreview(data)
        } catch (nested) { if (current(id)) setError(nested instanceof Error && nested.message || "逐段退款核对暂不可用。") }
      } else
      if (
        initialize && !preciseGiftOrder &&
        ["SUBSIDY_NEGOTIATION_REQUIRED", "REFUND_LEDGER_INCOMPLETE"].includes(
          code
        )
      ) {
        try {
          if (code === "SUBSIDY_NEGOTIATION_REQUIRED") {
            const data = (
              await request<Row>({
                url: `/orders/${order.id}/subsidy-negotiation-options/`,
              })
            ).data
            if (!current(id)) return
            setSubsidy({
              ...data,
              shares: data.shares.map((row: Row) => ({
                ...row,
                input: String(amountToCoinNumber(row.expected_income)),
              })),
            })
            setError("请按已协商结果填写各陪玩保留报酬，再试算终止方案。")
          } else {
            const data = (
              await request<Row[]>({
                url: `/orders/${order.id}/negotiated-refund-options/`,
              })
            ).data
            if (!current(id)) return
            setNegotiated(data.map((row) => ({ ...row, input: "" })))
            setError("原始流水不完整，需要逐项核对各方承担金额后协商退款。")
          }
        } catch (nested) {
          if (current(id))
            setError(nested instanceof Error && nested.message || "核账信息读取失败，请刷新订单重试。")
        }
      } else setError(cause.message || "试算未完成，请核对输入后重试。")
    } finally {
      if (current(id)) setBusy(false)
    }
  }
  // 首次挂载时自动试算（挂起核对原退款时不发起）；preview 只在事件/异步回调里调用
  useEffect(() => {
    const started = sequence
    alive.current = true
    if (!pending) void preview(true)
    return () => {
      alive.current = false
      ++started.current
    }
  // preview 每次渲染都是新函数，且依赖大量 props/state；补进依赖会随输入反复自动试算并改变行为。
  // 这里只需要在挂载/挂起状态变化时试算一次，沿用 sequence/alive 守卫，故显式禁用本条。
  // eslint-disable-next-line react-hooks/exhaustive-deps -- 见上一行：只在挂载与挂起状态变化时试算一次
  }, [pending])
  const eligible = !segmentMode && (subsidy
    ? quote?.recovery_available
    : quote?.eligible && !quote?.evidence_error && !quote?.shortfalls?.length && !giftCaseRequired)
  return (
    <MutationDialog
      contentClassName="admin-order-refund-dialog sm:max-w-[1120px]"
      submitVariant="destructive"
      title={
        pending ? "核对原退款" : segmentMode
          ? "逐段退款分摊核对"
          : subsidy
          ? "安全箱报酬协商终止"
          : negotiated.length
            ? "协商核账退款"
            : "退款试算与确认"
      }
      description={`${order.order_no} · ${segmentMode ? "当前仅供核对，不能提交退款。" : subsidy ? "核对陪玩保留报酬、追回金额和平台补付，再确认终止。" : "退款退回老板余额，各方收益与权益按本次试算方案处理。"}`}
      onClose={onClose}
      disabled={!pending && (
        !quote ||
        !eligible ||
        !quote.plan_token ||
        busy ||
        reason.trim().length < 2 ||
        !reviewed ||
        unknown
      )}
      submitText={pending ? "核对并重试原请求" : subsidy ? "确认协商终止" : "确认退款"}
      onSubmit={async () => {
        if (pending) {
          try {
            await reviewedMixedRefund(pending, true)
            toast.success("原退款已核对")
            onSaved()
          } catch (cause) {
            const original = pendingMixedRefund(Number(order.id))
            setPending(original)
            if (!original) { invalidate(); void preview(true) }
            throw cause
          }
          return
        }
        if (!quote || !eligible || !reviewed) return
        const data: Row = {
          reason: reason.trim(),
          plan_token: quote.plan_token,
          client_request_id: intent,
        }
        let path = "refund"
        if (subsidy) {
          path = "subsidy-negotiation-confirm"
          data.allocations = quote.shares.map((row: Row) => ({
            share_id: row.share_id,
            amount: row.agreed_income,
          }))
          data.reviewed = true
        } else {
          if (!mixedFullRefund) data.refund_amount = quote.refund_amount
          if (!mixedFullRefund && quote.coin_units_per_coin === HUNDREDTH_COIN_UNIT)
            data.coin_units_per_coin = HUNDREDTH_COIN_UNIT
          if (negotiated.length) {
            path = "negotiated-refund"
            data.allocations = negotiated.map((row) => ({
              key: row.key,
              amount: parseAmount(row.input),
            }))
            data.reviewed = true
          }
        }
        const target =
          order.ticketId && path === "refund"
            ? `/aftersales/${order.ticketId}/refund/`
            : `/orders/${order.id}/${path}/`
        if (order.ticketId && path === "refund") {
          data.resolution = data.reason
          delete data.reason
        }
        try {
          if (reviewWalletCredit) {
            const giftAmount = giftRefund?.amount ?? quote.refund_amount
            await reviewedMixedRefund({path: `/admin${target}`, order_id: order.id, reason: reason.trim(),
              client_request_id: intent, plan_token: quote.plan_token,
              wallet_credit_amount: preciseGiftRefund ? giftAmount : quote.wallet_credit_amount,
              coin_units_per_coin: HUNDREDTH_COIN_UNIT,
              ...(preciseGiftRefund ? {refund_amount: giftAmount} : {}),
              ...(quote.points_full_refund ? {points_hundredths: quote.refund_points_hundredths} : {})}, false)
          } else {
            await request({url: target, method: "POST", data})
          }
          toast.success(
            subsidy ? "已协商终止，请核对报酬结算状态" : "退款已完成"
          )
          onSaved()
        } catch (cause) {
          setQuote(null)
          setReviewed(false)
          if (reviewWalletCredit) {
            const original = pendingMixedRefund(Number(order.id))
            setPending(original)
            if (!original) { invalidate(); void preview(true) }
            throw cause
          }
          if (refundPlanChanged(`/admin${target}`, cause)) {
            invalidate()
          } else if (
            !(cause instanceof ApiError) ||
            !cause.status ||
            cause.status >= 500 ||
            [408, 409].includes(cause.status)
          )
            setUnknown(true)
          throw cause
        }
      }}
    >
      <section
        className="admin-refund-original-summary"
        aria-label="订单退款金额摘要"
      >
        {[
          ["原实付", order.amount, orderUnits],
          ["累计已退", order.refund_summary ? order.refund_summary.amount : 0, refundUnits],
          ["剩余可退", remaining, refundUnits],
        ].map(([label, value, units]) => (
          <div key={String(label)}>
            <p>{label}</p>
            <strong>
              {value == null ? "待核对" : <>{amountToPilotCoin(value, units)}<small>{coinUnit()}</small></>}
            </strong>
          </div>
        ))}
      </section>
      <div className="grid items-start gap-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)]">
        <FormSection title="退款与承担方案">
          {pending && <p role="status" className="text-sm">核对原请求的退款金额 {amountToPilotCoin(pending.wallet_credit_amount, HUNDREDTH_COIN_UNIT)} {coinUnit()}。</p>}
          <fieldset disabled={Boolean(pending) || unknown || busy} className="space-y-4">
            {subsidy ? (
              <>
                <p className="text-sm">优惠券处理：{subsidy.coupon_outcome}</p>
                <DataTable
                  rows={subsidy.shares}
                  columns={[
                    { key: "provider_name", label: "陪玩" },
                    {
                      align: "right",
                      key: "expected_income",
                      label: "原预计报酬",
                      render: (row) =>
                        `${amountToPilotCoin(row.expected_income)} ${coinUnit()}`,
                    },
                    {
                      align: "right",
                      key: "paid_income",
                      label: "已支付",
                      render: (row) =>
                        `${amountToPilotCoin(row.paid_income)} ${coinUnit()}`,
                    },
                    {
                      key: "input",
                      label: coinText("协商保留报酬（浪花）"),
                      render: (row) => (
                        <Input
                          aria-label={`${row.provider_name} 协商保留报酬`}
                          type="number"
                          min="0"
                          step="0.1"
                          value={row.input}
                          onChange={(event) => {
                            invalidate()
                            setSubsidy((old) =>
                              old
                                ? {
                                    ...old,
                                    shares: old.shares.map((x: Row) =>
                                      x.share_id === row.share_id
                                        ? { ...x, input: event.target.value }
                                        : x
                                    ),
                                  }
                                : old
                            )
                          }}
                        />
                      ),
                    },
                  ]}
                />
              </>
            ) : mixedFullRefund || giftFullRefund ? (
              <p className="text-sm" role="status">
                按原资金批次全退 {amountToPilotCoin(giftFullRefund ? giftRefund.amount : quote?.wallet_credit_amount, HUNDREDTH_COIN_UNIT)} {coinUnit()}
                {quote?.points_full_refund ? `，同时退回 ${quote.refund_points_hundredths / 100} 积分` : ""}。
              </p>
            ) : (
              <div className="space-y-2">
                <Label htmlFor="refund-amount">
                  {coinText("本次退款（浪花）")}
                </Label>
                {wholeCoinRefund && <p id="refund-amount-help" className="text-xs text-muted-foreground">输入整数店币。留空时退全部可退金额。</p>}
                <Input
                  id="refund-amount"
                  name="refund_amount"
                  className="h-11"
                  type={wholeCoinRefund ? "text" : "number"}
                  inputMode={wholeCoinRefund || segmentMode ? "numeric" : "decimal"}
                  aria-describedby={wholeCoinRefund ? "refund-amount-help" : undefined}
                  pattern={wholeCoinRefund ? "[0-9]+" : undefined}
                  min={wholeCoinRefund ? undefined : segmentMode ? "1" : "0.1"}
                  step={wholeCoinRefund ? undefined : segmentMode ? "1" : "0.1"}
                  value={amount}
                  onChange={(event) => {
                    invalidate()
                    setAmount(event.target.value)
                  }}
                />
              </div>
            )}
            {negotiated.length > 0 && (
              <DataTable
                rows={negotiated}
                columns={[
                  { key: "name", label: "参与方" },
                  {
                    align: "right",
                    key: "entitlement",
                    label: "原权益金额",
                    render: (row) =>
                      `${amountToPilotCoin(row.entitlement)} ${coinUnit()}`,
                  },
                  {
                    key: "settled",
                    label: "已结算",
                    render: (row) => (row.settled ? "是" : "否"),
                  },
                  {
                    key: "input",
                    label: coinText("协商承担（浪花）"),
                    render: (row) => (
                      <Input
                        type="number"
                        min="0"
                        step="0.1"
                        aria-label={`${row.name} 承担金额`}
                        value={row.input}
                        onChange={(event) => {
                          invalidate()
                          setNegotiated((old) =>
                            old.map((x) =>
                              x.key === row.key
                                ? { ...x, input: event.target.value }
                                : x
                            )
                          )
                        }}
                      />
                    ),
                  },
                ]}
              />
            )}
            {segmentMode && segmentCandidates.length > 0 && <div className="space-y-2">
              <p className="text-sm font-medium">受影响陪玩{scopeLocked ? "（按本次售后范围）" : ""}</p>
              {segmentCandidates.map((person: Row) => <label key={person.account_id} className="flex items-center gap-2 text-sm">
                <input type="checkbox" checked={affected?.includes(person.account_id) ?? false} disabled={scopeLocked || busy || unknown}
                  onChange={event => {
                    const checked = event.target.checked
                    invalidate()
                    setAffected(previous => checked ? [...(previous ?? []), person.account_id].sort((a,b) => a-b)
                      : (previous ?? []).filter(id => id !== person.account_id))
                  }} />
                {person.name} · 原价份额 {amountToPilotCoin(person.original_share, segmentUnits ?? undefined)} {coinUnit()}
              </label>)}
            </div>}
            <Button
              type="button"
              variant="outline"
              disabled={busy || unknown || (segmentMode && affected?.length === 0)}
              onClick={() => void preview()}
            >
              {busy ? "正在试算" : "读取最新试算"}
            </Button>
          </fieldset>
          <Feedback message={error} />
        </FormSection>
        <FormSection title="资金影响试算" className="bg-muted/15">
          {!quote && (
            <p className="py-8 text-center text-sm text-muted-foreground">
              {busy
                ? "正在读取最新试算…"
                : "读取最新试算后核对资金与权益处理。"}
            </p>
          )}
          {quote && (
            <div className="space-y-4">
              <div className="grid grid-cols-3 gap-4 rounded-lg border bg-muted/40 p-4">
                {(subsidy
                  ? [
                      ["agreed_total", "保留报酬合计"],
                      ["recovery_total", "需要追回"],
                      ["unpaid_total", "需要补付"],
                      ["platform_available", "平台可用余额"],
                    ]
                  : [
                      ["original_amount", "原订单金额"],
                      ["refunded_amount", "累计已退"],
                      ["remaining_amount", "剩余可退"],
                      ["refund_amount", "本次退款"],
                      ["remaining_after_refund", "退款后剩余"],
                    ]
                ).map(([key = "", label = ""]) => {
                  const amount = quote[key]
                  return (
                  <div key={key}>
                    <p className="text-xs text-muted-foreground">{label}</p>
                    <p className="mt-1 font-semibold tabular-nums">
                      {amount == null
                        ? "待核对"
                        : `${amountToPilotCoin(amount, key === "platform_available"
                            ? quote.platform_coin_units_per_coin : quote.coin_units_per_coin)} ${coinUnit()}`}
                    </p>
                  </div>
                  )
                })}
              </div>
              {subsidy && (
                <DataTable
                  rows={quote.shares || []}
                  columns={[
                    { key: "provider_name", label: "陪玩" },
                    ...(
                      [
                        ["agreed_income", "保留报酬"],
                        ["recovery_required", "追回"],
                        ["unpaid_income", "补付"],
                      ] as const
                    ).map(([key, label]) => ({
                      key,
                      label,
                      render: (row: Row) =>
                        `${amountToPilotCoin(row[key])} ${coinUnit()}`,
                    })),
                  ]}
                />
              )}
              {segmentMode ? <>
                <p className="text-sm">每位陪玩的承担金额已向上取整。预计门店取整差额 {amountToPilotCoin(quote.rounding_to_store, quote.coin_units_per_coin)} {coinUnit()}。</p>
                <DataTable rowKey="account_id" rows={quote.burdens || []} columns={[
                  { key:"name", label:"陪玩" },
                  ...([["burden", "承担"], ["pending_income", "本单待结算"], ["wallet_amount", "钱包可用"],
                    ["deposit_amount", "押金"], ["shortfall", "仍缺"]] as const).map(([key, label]) => ({
                    key, label, render:(row: Row) => `${amountToPilotCoin(row[key], quote.coin_units_per_coin)} ${coinUnit()}`,
                  })),
                ]} />
                {quote.estimated_sufficient === false && <p className="text-sm" role="status">按账内金额核对，本次承担仍有资金缺口。</p>}
                {!!quote.payment_sources?.length && <p className="text-sm">退回来源：{quote.payment_sources.map((item: Row) =>
                  `${({ PREPAID:"本金", GIFT:"赠送", COMPENSATION:"赔付" } as Row)[item.kind] || item.kind} ${amountToPilotCoin(item.amount, quote.coin_units_per_coin)} ${coinUnit()}`).join("、")}</p>}
                {quote.payment_source_note && <p className="text-sm">{quote.payment_source_note}</p>}
                <p className="text-sm">{quote.reason}。资金和押金可用性仍需执行前重新核对。</p>
              </> : <RecoverySection quote={quote} />}
              {rounding !== null && <p className="text-sm">预计归门店的取整差额 {rounding}</p>}
              {!eligible && (
                <Feedback
                  message={
                    (giftCaseRequired ? `请从售后 #${giftRefund.aftersaleId} 的「退款并结案」继续。` : "") ||
                    (segmentMode ? quote.reason : quote.evidence_error) ||
                    "当前方案不能提交；请核对追回缺口、收益来源或平台可用余额。"
                  }
                />
              )}
            </div>
          )}
        </FormSection>
      </div>
      <div className="space-y-2">
        <Label htmlFor="refund-reason">处理原因（至少两个字）</Label>
        <Textarea
          id="refund-reason"
          maxLength={255}
          value={reason}
          disabled={unknown}
          onChange={(event) => {
            setReason(event.target.value)
            setReviewed(false)
            setIntent(requestId("refund"))
          }}
        />
      </div>
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          className="mt-1 size-4 accent-blue-600"
          checked={reviewed}
          onChange={(event) => setReviewed(event.target.checked)}
          disabled={!quote || !eligible || unknown}
        />
        已与相关参与方核对金额、收益追回、补付和权益处理方案
      </label>
      {unknown && (
        <Feedback message="提交结果未确认。请关闭后读取订单、钱包与退款记录核对；本次请求可能已完成，避免重复提交。" />
      )}
    </MutationDialog>
  )
}
function RecoverySection({ quote }: { quote: Row }) {
  const recovery = orderRefundRecoveryView(quote)
  if (recovery.kind === "rows")
    return <RecoveryTable rows={recovery.rows} units={quote.coin_units_per_coin} />
  if (recovery.kind === "none")
    return <p role="status" className="text-sm text-muted-foreground">{recovery.message}</p>
  return (
    <p role="alert" className="rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-sm">
      {recovery.message}
    </p>
  )
}
function RecoveryTable({ rows, units }: { rows: Row[]; units?: CoinUnitsPerCoin }) {
  return (
    <DataTable
      title="各方收益追回与缺口"
      minWidth={680}
      rows={rows}
      rowKey="wallet_id"
      columns={[
        {
          key: "role",
          label: "账户",
          render: (row) => (
            <span className="whitespace-nowrap">
              {(
                { PLATFORM: "平台", PROVIDER: "陪玩", INVITER: "推荐人" } as Row
              )[row.role] || row.role}
              {row.account_id ? ` · #${row.account_id}` : ""}
            </span>
          ),
        },
        ...(
          [
            ["income_amount", "原收益"],
            ["held_amount", "冻结收益"],
            ["deposit_amount", "押金追回"],
            ["available_required", "余额需扣"],
            ["available_balance", "可用余额"],
            ["shortfall", "缺口"],
          ] as const
        ).map(([key, label]) => ({
          key,
          label,
          render: (row: Row) => `${amountToPilotCoin(row[key], units)} ${coinUnit()}`,
        })),
        { key: "explanation", label: "核对说明", render: (row) => {
          const rounding = refundRoundingText(row.rounding_to_store_amount, units)
          return <>{row.explanation}{rounding !== null && <p>陪玩承担的取整差额 {rounding}</p>}</>
        } },
      ]}
    />
  )
}
