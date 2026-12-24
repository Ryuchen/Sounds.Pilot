import { RecordSection as FormSection } from "./OrderRecordVisual"
import { ApiError, COIN_UNIT, coinText, coinUnit, getSession, serviceFundingSelection, serviceQuoteUnits, type CoinUnitsPerCoin } from "@pilot/shared"
import { useEffect, useRef, useState } from "react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import {
  Feedback,
  Field,
  MutationDialog,
  OptionPicker,
  type Row,
} from "@/components/business"
import { dispatchPath, isDispatchQuoteConflict, request, requestId, reviewedFundRequest } from "@/api/request"
import { amountToPilotCoin } from "@/lib/format"
import { pendingReviews, storeReviewKey } from "@/lib/reviews"

function pendingDispatch() {
  return pendingReviews().find(review => review.key === storeReviewKey(dispatchPath) || review.key === dispatchPath)
}

function summaryValue(value: unknown) {
  if (typeof value === "number" && Number.isFinite(value)) return String(value)
  if (typeof value === "string" && value.trim()) return value.trim()
  return "—"
}

function summaryAmount(payload: Row) {
  let units: CoinUnitsPerCoin
  try {
    units = serviceQuoteUnits(payload.coin_units_per_coin ?? COIN_UNIT)
  } catch {
    return "—"
  }
  const amount = payload.expected_amount
  if (typeof amount !== "number" || !Number.isSafeInteger(amount) || amount < 0) return "—"
  return `${amountToPilotCoin(amount, units)} ${coinUnit()}`
}

function PendingDispatchSummary({ payload }: { payload: Row }) {
  return (
    <FormSection title="原请求摘要">
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm">
        <div>
          <dt className="text-xs text-muted-foreground">老板账号编号</dt>
          <dd className="mt-1 font-medium tabular-nums">{summaryValue(payload.customer_id)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">服务编号</dt>
          <dd className="mt-1 font-medium tabular-nums">{summaryValue(payload.service_id)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">购买数量</dt>
          <dd className="mt-1 font-medium tabular-nums">{summaryValue(payload.game_rounds)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">预计扣款</dt>
          <dd className="mt-1 font-medium tabular-nums">{summaryAmount(payload)}</dd>
        </div>
        <div className="col-span-2">
          <dt className="text-xs text-muted-foreground">请求编号</dt>
          <dd className="mt-1">
            <code className="block select-all break-all rounded-md bg-muted px-2 py-1 font-mono text-xs">
              {summaryValue(payload.client_request_id)}
            </code>
          </dd>
        </div>
      </dl>
    </FormSection>
  )
}

export default function DispatchDialog({
  onClose,
  onSaved,
}: {
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({
    customer_id: null,
    service_id: null,
    game_rounds: 1,
    provider_gender: "ANY",
    remark: "",
    game_region: "",
    game_nickname: "",
    game_uid: "",
    giftBalance: 0,
    compensationBalance: 0,
    bossConfirmation: "",
  })
  const [service, setService] = useState<Row | null>(null)
  const [quote, setQuote] = useState<Row | null>(null)
  const [fundingUnits, setFundingUnits] = useState<CoinUnitsPerCoin>()
  const [fundingEnabled, setFundingEnabled] = useState(false)
  const [discountOptions, setDiscountOptions] = useState<Row[]>([])
  const [discountToken, setDiscountToken] = useState("")
  const [error, setError] = useState("")
  const [quoting, setQuoting] = useState(false)
  const [reviewed, setReviewed] = useState(false)
  const [originalReview] = useState(pendingDispatch)
  const [unknown, setUnknown] = useState(!!originalReview)
  // 待核对的扣款请求需要参与渲染（能否重试、提示文案），因此存成 state；逻辑内即时读写用局部变量。
  const [pending, setPending] = useState<Row | null>(originalReview?.originalPayload ?? null)
  const sequence = useRef(0)
  const alive = useRef(true)
  const owner = useRef(getSession("admin").revision)
  useEffect(() => {
    alive.current = true
    // 卸载后让仍在途的试算回执失效：只改 sequence 自身，与 cleanup 时机无关。
    const sequenceRef = sequence
    return () => {
      alive.current = false
      ++sequenceRef.current
    }
  }, [])
  const current = (id: number) =>
    alive.current &&
    sequence.current === id &&
    owner.current === getSession("admin").revision
  const fixed = quote?.commission_type === "FIXED"
  const count = Number(service?.fulfillment_provider_count ?? service?.billing_provider_count ?? 1)
  const quoteUnits = quote?.coin_units_per_coin ?? COIN_UNIT
  function resetQuoteFunding() {
    setFundingUnits(undefined)
    setFundingEnabled(false)
    setForm(old => ({ ...old, giftBalance: 0, compensationBalance: 0, bossConfirmation: "" }))
  }
  function change(patch: Row) {
    ++sequence.current
    if (["customer_id", "service_id", "game_rounds"].some(key => Object.prototype.hasOwnProperty.call(patch, key))) {
      setDiscountOptions([]); setDiscountToken("")
    }
    if ("customer_id" in patch || "service_id" in patch) resetQuoteFunding()
    setForm((old) => ({ ...old, bossConfirmation: "", ...patch }))
    setQuote(null)
    setReviewed(false)
    setQuoting(false)
  }
  async function getQuote() {
    const id = ++sequence.current
    setQuoting(true)
    setError("")
    setQuote(null)
    setReviewed(false)
    try {
      if (
        !form.customer_id ||
        !form.service_id ||
        !Number.isInteger(form.game_rounds) ||
        form.game_rounds < 1
      )
        throw new Error("请选择老板、套餐和有效整数数量。")
      const selected = fundingEnabled && fundingUnits
        ? serviceFundingSelection(form.giftBalance, form.compensationBalance, fundingUnits) : undefined
      const data = (
        await request<Row>({
          url: "/orders/dispatch-quote/",
          params: {
            customer_id: form.customer_id,
            service_id: form.service_id,
            game_rounds: form.game_rounds,
            ...(discountToken ? {discount_selection_token: discountToken} : {}),
            ...selected,
          },
        })
      ).data
      if (!current(id)) return
      const units = serviceQuoteUnits(data.coin_units_per_coin)
      setFundingUnits(units)
      setFundingEnabled(data.funding_selection_enabled === true)
      setDiscountOptions(data.discount_options || [])
      setDiscountToken(data.discount_selection_token || "")
      setQuote({ ...data, coin_units_per_coin: units, selected: selected ?? serviceFundingSelection(0, 0, units) })
    } catch (cause) {
      if (current(id)) {
        if (cause instanceof ApiError && cause.errorCode === "WALLET_UNIT_CHANGED") resetQuoteFunding()
        setDiscountOptions([]); setDiscountToken(""); setError(cause instanceof Error ? cause.message : "试算未完成，请重试。")
      }
    } finally {
      if (current(id)) setQuoting(false)
    }
  }
  const accountLabels: Record<string, string> = {game_region: "游戏大区", game_nickname: "游戏昵称", game_uid: "游戏 UID"}
  const requiredFields: string[] | null = quote?.account_fields && Array.isArray(quote.account_fields.fields) &&
    quote.account_fields.fields.every((field: string) => Object.prototype.hasOwnProperty.call(accountLabels, field))
    ? quote.account_fields.fields : null
  const invalidAccountFields = !requiredFields || requiredFields.some(field => !String(form[field] || "").trim())
  const missingPaymentConfirmation = (fundingEnabled || quote?.discount_selection_enabled) &&
    String(form.bossConfirmation).trim().length < 2
  return (
    <MutationDialog
      contentClassName="admin-order-dispatch-dialog sm:max-w-5xl"
      title="快捷派单"
      description="代老板确认扣款后，订单进入抢单池，由系统自动分配陪玩。"
      onClose={onClose}
      submitText={unknown ? "核对原扣款请求" : "确认扣款并派单"}
      disabled={unknown ? !pending : (
        !quote || !reviewed || quoting || invalidAccountFields ||
        quote.balance_sufficient === false || missingPaymentConfirmation
      )}
      onSubmit={async () => {
        let payload: Row | null = pending
        if (!unknown) {
          if (!quote || !reviewed || invalidAccountFields || quote.balance_sufficient === false || missingPaymentConfirmation)
            return
          const existing = pendingDispatch()
          if (existing) {
            setPending(existing.originalPayload ?? null)
            setUnknown(true)
            throw new Error("有一笔代下单结果待核对，请先查看原请求。")
          }
          payload = {
            client_request_id: requestId("dispatch"),
            customer_id: form.customer_id,
            service_id: form.service_id,
            game_rounds: form.game_rounds,
            expected_amount: quote.amount,
            ...(quoteUnits !== COIN_UNIT ? {coin_units_per_coin: quoteUnits} : {}),
            ...(quote.discount_selection_enabled ? {discount_selection_token: quote.discount_selection_token} : {}),
            escort_mode: count === 2 ? "DOUBLE" : "SINGLE",
            provider_gender: service?.service_type === "COMPANION" ? form.provider_gender : "ANY",
            game_region: String(form.game_region).trim(),
            game_nickname: String(form.game_nickname).trim(),
            game_uid: String(form.game_uid).trim(),
            remark: form.remark,
            ...(quote.funding_selection_enabled ? quote.selected : {}),
            ...((fundingEnabled || quote.discount_selection_enabled)
              ? {boss_confirmation: String(form.bossConfirmation).trim()} : {}),
          }
          setPending(payload)
        }
        if (!payload) return
        try {
          await reviewedFundRequest(dispatchPath, payload, unknown ? "resume" : "capture")
          setPending(null)
          toast.success("已扣款，订单等待系统分配")
          onSaved()
        } catch (cause) {
          const status = cause instanceof ApiError ? cause.status : 0
          if (isDispatchQuoteConflict(cause) ||
              (!unknown && status >= 400 && status < 500 && ![408, 409, 429].includes(status))) {
            setPending(null)
            setUnknown(false)
            setQuote(null)
            setReviewed(false)
            if (cause instanceof ApiError && cause.errorCode === "WALLET_UNIT_CHANGED") resetQuoteFunding()
          } else {
            setUnknown(true)
          }
          throw cause
        }
      }}
    >
      {!unknown && (
      <div className="grid items-start gap-5 xl:grid-cols-[minmax(0,1.25fr)_minmax(300px,1fr)]">
        <FormSection title="老板、服务与接单安排">
          <fieldset
            disabled={unknown || quoting}
            className="grid grid-cols-2 gap-4"
          >
            <OptionPicker
              resource="users"
              label="下单老板"
              value={form.customer_id}
              onChange={(value) => change({ customer_id: value })}
            />
            <OptionPicker
              resource="service-items"
              label="服务套餐"
              value={form.service_id}
              query={{ is_active: 1 }}
              onChange={(value, row) => {
                setService(row || null)
                change({
                  service_id: value,
                  provider_gender: "ANY",
                })
              }}
            />
            <Field
              field={{
                key: "dispatch-rounds",
                label: "购买数量",
                type: "number",
                min: 1,
                max: 999,
                step: 1,
              }}
              value={form.game_rounds}
              onChange={(value) => change({ game_rounds: value })}
            />
            {service?.service_type === "COMPANION" && (
              <Field
                field={{
                  key: "dispatch-gender",
                  label: "陪玩性别",
                  type: "select",
                  options: [
                    ["ANY", "不限"],
                    ["MALE", "男陪"],
                    ["FEMALE", "女陪"],
                  ],
                }}
                value={form.provider_gender}
                onChange={(value) => change({ provider_gender: value })}
              />
            )}
            <p className="col-span-2 text-sm text-muted-foreground">
              本单抽成按门店适用规则计算，不可在派单时修改。
            </p>
            {quote && requiredFields && Object.entries(accountLabels).map(([key, label]) => <Field key={key}
              field={{key: `dispatch-${key}`, label, required: requiredFields.includes(key), maxLength: 50}}
              value={form[key]} onChange={value => {setForm(old => ({...old, [key]: value})); setReviewed(false)}} />)}
            <Field
              field={{
                key: "dispatch-remark",
                label: "订单备注",
                type: "textarea",
                full: true,
              }}
              value={form.remark}
              onChange={(value) => change({ remark: value })}
            />
            {fundingEnabled && <>
              <Field field={{key:"dispatch-gift-balance", label:`使用赠送（${coinUnit()}）`, type:"number", min:0, step:1}}
                value={form.giftBalance} onChange={value => change({giftBalance:value})} />
              <Field field={{key:"dispatch-compensation-balance", label:`使用赔付（${coinUnit()}）`, type:"number", min:0, step:1}}
                value={form.compensationBalance} onChange={value => change({compensationBalance:value})} />
            </>}
            {discountOptions.length > 0 && <label className="col-span-2 grid gap-2 text-sm">优惠组合
              <select aria-label="优惠组合" className="min-h-10 rounded-md border bg-background px-3" value={discountToken}
                onChange={event => {setDiscountToken(event.target.value); change({})}}>
                {discountOptions.map((item, index) => <option key={item.key} value={item.selection_token}>
                  {item.label} · 实付 {amountToPilotCoin(item.amount, fundingUnits)} {coinUnit()}{index === 0 ? "（推荐）" : ""}
                </option>)}
              </select>
            </label>}
            {(fundingEnabled || discountOptions.length > 0) && <Field field={{key:"dispatch-boss-confirmation", label:"老板确认记录", type:"textarea", full:true, required:true, maxLength:500,
              hint:"记录老板明确告知的付款选择；未填写时不能提交。"}} value={form.bossConfirmation}
              onChange={value => {setForm(old => ({...old, bossConfirmation:value})); setReviewed(false)}} />}
          </fieldset>
          <Button
            type="button"
            variant="outline"
            disabled={
              !form.customer_id || !form.service_id || quoting || unknown
            }
            onClick={() => void getQuote()}
          >
            {quoting ? "正在试算" : "读取最新报价与抽成"}
          </Button>
          <Feedback message={error} />
          {quote && !requiredFields && <Feedback message="游戏资料要求无法确认，请重新读取报价。" />}
        </FormSection>
        <FormSection title="本次报价与分账" className="bg-muted/15">
          {!quote && (
            <p className="py-8 text-center text-sm text-muted-foreground">
              {quoting ? "正在读取报价…" : "选择老板和服务后，读取最新报价。"}
            </p>
          )}
          {quote && (
            <div className="space-y-4 rounded-lg border bg-muted/40 p-4">
              <p className="font-semibold" role="status">
                本次扣款 {amountToPilotCoin(quote.amount, quoteUnits)} {coinText(" 浪花")}
              </p>
              <p className="text-sm">游戏资料：{Object.entries(accountLabels).map(([key, label]) => `${label} ${String(form[key] || "").trim() || "未填"}`).join(" · ")}</p>
              {quote.funding_selection_enabled && <>
                <p className="text-sm">本金 {amountToPilotCoin(quote.amount - quote.selected.gift_balance_amount - quote.selected.compensation_balance_amount, quoteUnits)} · 赠送 {amountToPilotCoin(quote.selected.gift_balance_amount, quoteUnits)} · 赔付 {amountToPilotCoin(quote.selected.compensation_balance_amount, quoteUnits)} {coinUnit()}</p>
                <p className="text-xs text-muted-foreground">余额：本金 {amountToPilotCoin(quote.prepaid_balance, quoteUnits)} · 赠送 {amountToPilotCoin(quote.gift_balance, quoteUnits)} · 赔付 {amountToPilotCoin(quote.compensation_balance, quoteUnits)} {coinUnit()}</p>
                {!quote.balance_sufficient && <Feedback message="所选资金来源余额不足，请调整后重新试算。" />}
              </>}
              {!quote.funding_selection_enabled && quote.balance_sufficient === false && (
                <Feedback message="老板可用本金不足，请核对余额后重新试算。" />
              )}
              <p className="text-xs text-muted-foreground">
                原价 {amountToPilotCoin(quote.original_amount, quoteUnits)} · 老板优惠{" "}
                {amountToPilotCoin(quote.boss_discount, quoteUnits)} · 活动优惠{" "}
                {amountToPilotCoin(quote.promo_discount, quoteUnits)}
              </p>
              <p className="text-sm">
                {quote.commission_source_label || "适用规则"} ·{" "}
                {fixed
                  ? `整单固定抽成 ${amountToPilotCoin(quote.commission_fixed_total)} ${coinUnit()}`
                  : `参考抽成 ${quote.commission_rate ?? "—"}%`}
                {quote.commission_locked ? "（该规则锁定抽成）" : ""}
              </p>
              <label className="flex items-start gap-2 text-sm">
                <input
                  type="checkbox"
                  className="mt-1 size-4 accent-blue-600"
                  checked={reviewed}
                  disabled={unknown}
                  onChange={(event) => setReviewed(event.target.checked)}
                />
                已核对老板、服务、数量、抽成和本次扣款
              </label>
            </div>
          )}
        </FormSection>
      </div>
      )}
      {unknown && pending && <PendingDispatchSummary payload={pending} />}
      {unknown && (
        <Feedback message={pending
          ? "提交结果未确认。可核对原扣款请求，系统会用同一编号恢复已提交的结果。"
          : "原扣款请求无法从此窗口恢复，请核对订单和钱包流水。"} />
      )}
    </MutationDialog>
  )
}
