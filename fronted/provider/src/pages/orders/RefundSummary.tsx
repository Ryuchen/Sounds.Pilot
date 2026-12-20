import {
  coinText,
  coinUnit,
  providerRefundIncomeUnits,
  refundRoundingText,
} from "@pilot/shared"
import { money } from "@/lib/provider"
import type { Refund } from "./order-types"

export function RefundSummary({ refund }: { refund: Refund }) {
  const incomeUnits = providerRefundIncomeUnits(refund)
  return (
    <div className="space-y-1 rounded-lg border bg-muted/30 p-3 text-xs">
      <strong>退款与个人收益核对</strong>
      <p>
        已退老板 {money(refund.amount, refund.coin_units_per_coin)}{" "}
        {coinText(" 浪花")}
        {refund.remaining_amount != null &&
          ` · 订单保留 ${money(refund.remaining_amount, refund.coin_units_per_coin)} ${coinUnit()}`}
      </p>
      {(
        [
          ["negotiated_provider_burden", "本人协商承担"],
          ["negotiated_provider_retained", "协商时保留收益"],
          [
            "recovered_amount",
            refund.deposit_deduction != null
              ? "本人退款追回"
              : "本人服务收益追回",
          ],
          ["wallet_deduction", "本人可用钱包扣款"],
          ["deposit_deduction", "本人现金押金扣款"],
          ["net_income", "本人服务收益流水净额"],
          ["referral_recovered_amount", "推荐分佣追回"],
          ["referral_net_income", "推荐分佣流水净额"],
          ["remaining_frozen_amount", "本单剩余冻结"],
        ] as const
      ).map(
        ([key, label]) =>
          incomeUnits != null &&
          refund[key] != null &&
          Number.isSafeInteger(refund[key]) && (
            <p key={key}>
              {label}：{money(refund[key], incomeUnits)} {coinText(" 浪花")}
            </p>
          ),
      )}
      {refund.records?.map((record) => {
        const rounding = refundRoundingText(
          record.rounding_to_store_amount,
          refund.income_coin_units_per_coin,
        )
        return (
          rounding !== null && (
            <p key={record.id}>
              退款 #{record.id} · 本人承担的取整差额归门店 {rounding}
            </p>
          )
        )
      })}
      {(incomeUnits == null || refund.income_breakdown_unavailable) && (
        <p>收益明细待核对，请查看钱包流水或联系客服。</p>
      )}
    </div>
  )
}
