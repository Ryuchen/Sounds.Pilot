import {
  ApiError,
  COIN_UNIT,
  HUNDREDTH_COIN_UNIT,
  coinText,
  coinUnit,
  parseCoinAmount,
  refundRoundingText,
  type CoinUnitsPerCoin,
} from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { request, requestId, reviewedFundRequest } from "@/api/request"
import {
  Feedback,
  Field,
  MutationDialog,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { pilotCoinToAmount } from "@/lib/format"
import {
  pendingDepositRefund,
  pendingEscortActionReview,
} from "./people-helpers"

export function EscortMutation({
  kind,
  row,
  onClose,
  onSaved,
}: {
  kind: string
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({
    amount: "",
    reason: "",
    dispose_type: "REWARD",
    refund_all: false,
  })
  const [confirmed, setConfirmed] = useState(false)
  const [intent] = useState(() => requestId(kind))
  const actionPath = `/admin/escorts/${row.id}/${kind}/`
  const refundingDeposit = kind === "deposit-refund"
  const loadPendingReview = () =>
    refundingDeposit
      ? pendingDepositRefund(row.id)
      : kind === "verify"
        ? undefined
        : pendingEscortActionReview(actionPath)
  const [pendingReview, setPendingReview] = useState(loadPendingReview)
  const pendingFund = pendingReview?.originalPayload
  const opaqueDepositReview =
    refundingDeposit && !!pendingReview && !pendingFund
  const originalUnits =
    pendingFund?.coin_units_per_coin === undefined
      ? COIN_UNIT
      : pendingFund.coin_units_per_coin
  const originalAmount = pendingFund?.amount
  const eligibility = useLoad<{
    can_refund: boolean
    reasons: string[]
    deposit_paid: number | null
    coin_units_per_coin?: CoinUnitsPerCoin
  } | null>(
    async () =>
      kind === "deposit-refund"
        ? (
            await request<{
              can_refund: boolean
              reasons: string[]
              deposit_paid: number | null
              coin_units_per_coin?: CoinUnitsPerCoin
            }>({ url: `/escorts/${row.id}/deposit-refund/` })
          ).data
        : null,
    [kind, row.id],
  )
  const disposal = useLoad<{
    profile_id: number
    coin_units_per_coin: CoinUnitsPerCoin
  } | null>(
    async () =>
      kind === "dispose"
        ? (
            await request<{
              profile_id: number
              coin_units_per_coin: CoinUnitsPerCoin
            }>({ url: actionPath })
          ).data
        : null,
    [actionPath],
  )
  const depositPaid = eligibility.data?.deposit_paid
  const depositUnits = eligibility.data?.coin_units_per_coin ?? COIN_UNIT
  const units =
    kind === "dispose"
      ? (disposal.data?.coin_units_per_coin ?? COIN_UNIT)
      : depositUnits
  const disposalReady =
    disposal.data?.profile_id === row.id &&
    !disposal.loading &&
    !disposal.error
  async function submitFunds(
    payload: Record<string, unknown>,
    recovery?: "capture" | "resume",
  ) {
    try {
      return await reviewedFundRequest<Row>(actionPath, payload, recovery)
    } catch (cause) {
      if (cause instanceof ApiError) {
        if (refundingDeposit && cause.errorCode === "DEPOSIT_REFUND_REFUSED") {
          setConfirmed(false)
          void eligibility.reload().catch(() => {})
        } else if (
          kind === "dispose" &&
          cause.errorCode === "WALLET_UNIT_CHANGED"
        ) {
          setConfirmed(false)
          void disposal.reload().catch(() => {})
        }
      }
      throw cause
    } finally {
      if (recovery) setPendingReview(loadPendingReview())
    }
  }
  const title =
    kind === "verify"
      ? row.is_verified
        ? "取消认证"
        : "认证陪玩"
      : kind === "dispose"
        ? "奖励与处罚"
        : "退还押金"
  return (
    <MutationDialog
      title={title}
      description={`${row.display_name} · ${row.escort_no} · ${row.username}`}
      onClose={onClose}
      submitText={
        pendingFund
          ? "核对原请求"
          : opaqueDepositReview
            ? "待核对原流水"
            : undefined
      }
      disabled={
        opaqueDepositReview ||
        (!pendingFund &&
          kind !== "verify" &&
          (!confirmed ||
            !form.reason.trim() ||
            (!form.amount && !form.refund_all) ||
            (refundingDeposit &&
              (eligibility.loading ||
                !!eligibility.error ||
                !eligibility.data?.can_refund ||
                (depositUnits !== COIN_UNIT &&
                  depositUnits !== HUNDREDTH_COIN_UNIT))) ||
            (kind === "dispose" && !disposalReady)))
      }
      onSubmit={async () => {
        let refundReceipt: Row | undefined
        if (pendingFund) {
          const result = await submitFunds(pendingFund, "resume")
          if (refundingDeposit) refundReceipt = result
        } else if (kind === "verify")
          await request({
            url: `/escorts/${row.id}/verify/`,
            method: "POST",
            data: { is_verified: !row.is_verified },
          })
        else {
          if (opaqueDepositReview) throw new Error("请先核对原退押金流水。")
          if (kind === "dispose" && !disposalReady)
            throw new Error("请刷新并核对陪玩钱包。")
          if (
            ((refundingDeposit && !form.refund_all) ||
              (kind === "dispose" && units === HUNDREDTH_COIN_UNIT)) &&
            !/^[1-9]\d*$/.test(String(form.amount))
          )
            throw new Error(`请输入整数${coinUnit()}。`)
          const amount =
            kind === "deposit-refund" && form.refund_all
              ? depositPaid
              : units === COIN_UNIT && kind === "dispose"
                ? pilotCoinToAmount(form.amount)
                : parseCoinAmount(String(form.amount), units)
          if (
            amount == null ||
            !Number.isSafeInteger(amount) ||
            amount <= 0 ||
            (kind === "deposit-refund" &&
              (depositPaid == null || amount > depositPaid))
          )
            throw new Error(
              kind === "deposit-refund"
                ? "请检查金额，退还不得超过已缴押金。"
                : "请填写有效的奖罚金额。",
            )
          const precise = units !== COIN_UNIT
          const recoverable = refundingDeposit || precise
          const payload = {
            amount,
            reason: form.reason.trim(),
            client_request_id: refundingDeposit ? requestId(kind) : intent,
            ...(kind === "dispose" ? { dispose_type: form.dispose_type } : {}),
            ...(precise ? { coin_units_per_coin: units } : {}),
          }
          const result = await submitFunds(
            payload,
            recoverable ? "capture" : undefined,
          )
          if (refundingDeposit) refundReceipt = result
        }
        if (refundReceipt)
          toast.success(
            `已退还押金 ${refundRoundingText(refundReceipt.refunded_amount, refundReceipt.coin_units_per_coin)}`,
            {
              description: `退款流水 #${refundReceipt.refund_transaction_id} · ${refundReceipt.coin_units_per_coin === COIN_UNIT ? "十分位账本" : "百分位账本"}`,
            },
          )
        else toast.success("已完成处理")
        onSaved()
      }}
    >
      {pendingFund && (
        <Feedback message="原请求结果待核对，系统将用同一编号恢复原回执。" />
      )}
      {pendingFund &&
        refundingDeposit &&
        typeof originalAmount === "number" &&
        Number.isSafeInteger(originalAmount) &&
        (originalUnits === COIN_UNIT ||
          originalUnits === HUNDREDTH_COIN_UNIT) && (
          <p className="text-sm">
            原请求 {pendingReview?.requestId} ·{" "}
            {refundRoundingText(originalAmount, originalUnits)} ·{" "}
            {originalUnits === COIN_UNIT ? "十分位账本" : "百分位账本"}
          </p>
        )}
      {opaqueDepositReview && (
        <Feedback message="本浏览器有一笔旧退押金请求待核对。请先核对本店陪玩钱包流水，确认结果后在页面上方解除本店限制。" />
      )}
      {kind !== "verify" && !pendingFund && !opaqueDepositReview && (
        <>
          {kind === "deposit-refund" && (
            <div className="space-y-2 rounded-md border p-3 text-sm">
              {eligibility.loading && <p>正在核对订单、售后和收益…</p>}
              <Feedback message={eligibility.error} retry={eligibility.reload} />
              {eligibility.data &&
                (eligibility.data.can_refund ? (
                  <p>
                    当前没有发现阻止退押金的订单、售后或收益冻结。提交时将再次核对。
                  </p>
                ) : (
                  <>
                    <p>暂不能退还押金：</p>
                    <ul className="list-disc pl-5">
                      {eligibility.data.reasons.map((reason) => (
                        <li key={reason}>{reason}</li>
                      ))}
                    </ul>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => void eligibility.reload()}
                    >
                      重新核对
                    </Button>
                  </>
                ))}
            </div>
          )}
          {kind === "dispose" && (
            <>
              {disposal.loading && (
                <p role="status" className="text-sm">
                  正在核对陪玩钱包…
                </p>
              )}
              <Feedback message={disposal.error} retry={disposal.reload} />
              <Field
                field={{
                  key: "dispose_type",
                  label: "类型",
                  type: "select",
                  options: [
                    ["REWARD", "奖励"],
                    ["PENALTY", "处罚"],
                  ],
                }}
                value={form.dispose_type}
                onChange={(value) => {
                  setForm((old) => ({ ...old, dispose_type: value }))
                  setConfirmed(false)
                }}
              />
            </>
          )}
          {kind === "deposit-refund" &&
            depositPaid != null &&
            depositPaid > 0 && (
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={form.refund_all}
                  onChange={(event) => {
                    setForm((old) => ({
                      ...old,
                      refund_all: event.target.checked,
                    }))
                    setConfirmed(false)
                  }}
                />
                退还全部已缴押金
              </label>
            )}
          {!form.refund_all && (
            <Field
              field={{
                key: "escort-amount",
                label: coinText("金额（浪花）"),
                type: "number",
                min:
                  kind === "deposit-refund" || units === HUNDREDTH_COIN_UNIT
                    ? 1
                    : 0.1,
                step:
                  kind === "deposit-refund" || units === HUNDREDTH_COIN_UNIT
                    ? 1
                    : 0.1,
              }}
              value={form.amount}
              onChange={(value) => {
                setForm((old) => ({ ...old, amount: value }))
                setConfirmed(false)
              }}
            />
          )}
          <Field
            field={{
              key: "escort-reason",
              label: "原因",
              type: "textarea",
              required: true,
            }}
            value={form.reason}
            onChange={(value) => {
              setForm((old) => ({ ...old, reason: value }))
              setConfirmed(false)
            }}
          />
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4 accent-blue-600"
              checked={confirmed}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            已核对陪玩身份、金额及处理原因。
            {kind === "deposit-refund"
              ? "押金退回陪玩钱包。"
              : "奖惩将改变陪玩钱包余额。"}
          </label>
        </>
      )}
    </MutationDialog>
  )
}
