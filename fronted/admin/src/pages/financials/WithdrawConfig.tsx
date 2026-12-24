import { COIN_UNIT, coinText, type CoinUnitsPerCoin } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import { Feedback, Field, MutationDialog, useLoad, type Row } from "@/components/business"
import { amountToCoinNumber, parseRuleCoinAmount } from "@/lib/format"

export function WithdrawConfig({ onClose }: { onClose: () => void }) {
  const result = useLoad(
    async () => (await request<Row>({ url: "/config/withdraw" })).data,
  )
  const [form, setForm] = useState<Row>({})
  const units: CoinUnitsPerCoin = result.data?.coin_units_per_coin ?? COIN_UNIT
  const amountStep = units === COIN_UNIT ? 0.1 : 0.01
  // 表单初始值由 config 派生出算，不另起状态；用户输入只记增量，读取时以增量覆盖派生值。
  const source = result.data
  const derived: Row = source
    ? {
        min_amount: amountToCoinNumber(source.min_amount, units),
        balance_threshold:
          source.balance_threshold == null ? "" : amountToCoinNumber(source.balance_threshold, units),
        tax_rate: source.tax_rate,
      }
    : {}
  const values: Row = { ...derived, ...form }
  return (
    <MutationDialog
      contentClassName="fin-dialog sm:max-w-2xl"
      title="提现规则"
      description="单笔最低额和可用余额门槛分别设置，陪玩余额必须严格大于门槛。"
      onClose={onClose}
      disabled={!result.data || result.loading || !!result.error}
      onSubmit={async () => {
        const minAmount = parseRuleCoinAmount(values.min_amount, units)
        const threshold = parseRuleCoinAmount(values.balance_threshold, units)
        if (
          minAmount == null ||
          threshold == null ||
          !Number.isInteger(values.tax_rate) ||
          values.tax_rate < 0 ||
          values.tax_rate > 100
        )
          throw new Error("请检查最低金额、余额门槛和费率。")
        await request({
          url: "/config/withdraw",
          method: "PUT",
          data: {
            min_amount: minAmount,
            balance_threshold: threshold,
            tax_rate: values.tax_rate,
            coin_units_per_coin: units,
            expected_version: result.data?.version,
          },
        })
        toast.success("提现规则已保存")
      }}
    >
      <Feedback message={result.error} retry={result.reload} />
      <Field
        field={{
          key: "min_amount",
          label: coinText("最低提现金额（浪花）"),
          type: "number",
          min: 0,
          step: amountStep,
        }}
        value={values.min_amount}
        onChange={(value) => setForm({ ...form, min_amount: value })}
      />
      <Field
        field={{
          key: "balance_threshold",
          label: coinText("可用余额门槛（浪花）"),
          type: "number",
          min: 0,
          step: amountStep,
          required: true,
          hint: "可用余额须严格大于该值；等于门槛时不能申请。",
        }}
        value={values.balance_threshold}
        onChange={(value) => setForm({ ...form, balance_threshold: value })}
      />
      <Field
        field={{
          key: "tax_rate",
          label: "提现扣除费率（%）",
          type: "number",
          min: 0,
          max: 100,
          step: 1,
        }}
        value={values.tax_rate}
        onChange={(value) => setForm({ ...form, tax_rate: value })}
      />
    </MutationDialog>
  )
}
