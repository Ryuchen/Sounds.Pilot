import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import { Feedback, MutationDialog, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { parseRuleCoinAmount } from "@/lib/format"

const url = "/config/payment-rules"
interface Rule {
  revision: number
  refund_compensation_bps: number | null
  referral_bps: number
  referral_rounding: string
  fee_phase: string
  platform_bps: number
  can_publish: boolean
}
interface Breakdown {
  account_id: number
  refunded: number
  income_return: number
  extra_compensation: number
  provider_due: number
  shop_return: number
}
function decimal(units: number) {
  const digits = String(units).padStart(3, "0")
  return digits.slice(0, -2) + "." + digits.slice(-2)
}
function units(value: string) {
  const n = parseRuleCoinAmount(value, 100)
  if (n == null) throw new Error("请填写非负数，最多两位小数。")
  return n
}
const selectStyle =
  "h-9 w-full rounded-md border border-input bg-background px-2 text-sm"
export function PaymentRules({ onClose }: { onClose: () => void }) {
  const result = useLoad(async () => (await request<Rule>({ url })).data)
  if (!result.data)
    return (
      <MutationDialog
        title="资金规则"
        description="读取本店资金版本"
        disabled
        onClose={onClose}
        onSubmit={async () => {}}
      >
        <Feedback message={result.error} retry={result.reload} />
      </MutationDialog>
    )
  return <PaymentRuleForm source={result.data} onClose={onClose} />
}

export function PaymentRuleForm({
  source,
  onClose,
}: {
  source: Rule
  onClose: () => void
}) {
  const [rate, setRate] = useState(decimal(source.refund_compensation_bps ?? 0))
  const [commission, setCommission] = useState(decimal(source.referral_bps))
  const [phase, setPhase] = useState(source.fee_phase)
  const [rounding, setRounding] = useState(source.referral_rounding)
  const [seats, setSeats] = useState([
    { original: "1010.00", kind: "PERCENT", cut: "20", liable: true },
  ])
  const [paid, setPaid] = useState("909.00")
  const [refund, setRefund] = useState("909.00")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [preview, setPreview] = useState<{ rows: Breakdown[]; id: string }>()
  function rules() {
    return {
      refund_compensation_bps: units(rate),
      referral_bps: units(commission),
      fee_phase: phase,
      referral_rounding: rounding,
    }
  }
  async function check() {
    setBusy(true)
    setError("")
    setPreview(undefined)
    try {
      const data = {
        ...rules(),
        paid: units(paid),
        refund: units(refund),
        seats: seats.map((s) => {
          if (s.kind === "PERCENT" && !/^\d{1,3}$/.test(s.cut))
            throw new Error("比例抽成请填写 0 至 100 的整数。")
          return {
            ...s,
            original: units(s.original),
            cut: s.kind === "FIXED" ? units(s.cut) : Number(s.cut),
          }
        }),
      }
      const res = await request<{ seats: Breakdown[] }>({
        url,
        method: "POST",
        data,
        silent: true,
      })
      setPreview({ rows: res.data.seats, id: crypto.randomUUID() })
    } catch (e) {
      setError(e instanceof Error ? e.message : "试算失败，请检查输入。")
    } finally {
      setBusy(false)
    }
  }
  return (
    <MutationDialog
      title="资金规则"
      description={`本店${source.revision ? "版本 " + source.revision : "尚未发布"} · ${source.can_publish ? "仅隔离环境的新付款采用新版本，历史付款沿用原规则。" : "当前环境仅可试算。"}`}
      contentClassName="sm:max-w-3xl"
      onClose={onClose}
      confirmDiscard
      submitText="发布新版本"
      disabled={!preview || busy || !source.can_publish}
      onSubmit={async () => {
        if (!preview || !source.can_publish) throw new Error("请先试算。")
        await request({
          url,
          method: "PUT",
          data: {
            ...rules(),
            expected_revision: source.revision,
            request_id: preview.id,
          },
        })
        toast.success("资金规则已发布")
      }}
    >
      <fieldset
        disabled={busy}
        className="space-y-4 text-sm"
        onChange={() => {
          setPreview(undefined)
          setError("")
        }}
      >
        <div className="grid grid-cols-4 gap-3">
          <label>
            退单额外赔偿（%）
            <Input value={rate} onChange={(e) => setRate(e.target.value)} />
          </label>
          <label>
            推荐佣金（%）
            <Input
              value={commission}
              onChange={(e) => setCommission(e.target.value)}
            />
          </label>
          <label>
            佣金取整
            <select
              className={selectStyle}
              value={rounding}
              onChange={(e) => setRounding(e.target.value)}
            >
              <option value="FLOOR">向下取整</option>
              <option value="HALF_UP">四舍五入</option>
            </select>
          </label>
          <label>
            平台服务费扣除
            <select
              className={selectStyle}
              value={phase}
              onChange={(e) => setPhase(e.target.value)}
            >
              <option value="BEFORE">计算佣金前</option>
              <option value="AFTER">计算佣金后</option>
            </select>
          </label>
        </div>
        <p className="text-muted-foreground">
          平台按原价收取 {decimal(source.platform_bps)}
          %。佣金按门店收益计算。额外赔偿按各席实际抽成比例封顶，未勾选的席位不扣款。
        </p>
        <div className="flex items-center justify-between border-t pt-4">
          <strong>退款试算（店币）</strong>
          <label>
            <input
              type="checkbox"
              checked={seats.length === 2}
              onChange={(e) =>
                setSeats(
                  e.target.checked
                    ? seats.concat(seats.slice(0, 1))
                    : seats.slice(0, 1)
                )
              }
            />{" "}
            双陪订单
          </label>
        </div>
        {seats.map((s, i) => {
          const patch = (v: Partial<typeof s>) =>
            setSeats(seats.map((row, k) => (k === i ? { ...row, ...v } : row)))
          return (
            <div key={i} className="grid grid-cols-4 items-end gap-3">
              <label>
                席位 {i + 1} 原价
                <Input
                  value={s.original}
                  onChange={(e) => patch({ original: e.target.value })}
                />
              </label>
              <label>
                抽成方式
                <select
                  className={selectStyle}
                  value={s.kind}
                  onChange={(e) => patch({ kind: e.target.value, cut: "" })}
                >
                  <option value="PERCENT">按比例</option>
                  <option value="FIXED">固定金额</option>
                </select>
              </label>
              <label>
                {s.kind === "PERCENT" ? "抽成比例（%）" : "固定抽成（店币）"}
                <Input
                  value={s.cut}
                  onChange={(e) => patch({ cut: e.target.value })}
                />
              </label>
              <label className="py-2">
                <input
                  type="checkbox"
                  checked={s.liable}
                  onChange={(e) => patch({ liable: e.target.checked })}
                />{" "}
                席位 {i + 1} 承担责任
              </label>
            </div>
          )
        })}
        <div className="grid grid-cols-4 items-end gap-3">
          <label>
            老板实付
            <Input value={paid} onChange={(e) => setPaid(e.target.value)} />
          </label>
          <label>
            申请退款
            <Input value={refund} onChange={(e) => setRefund(e.target.value)} />
          </label>
          <Button type="button" variant="outline" onClick={check}>
            {busy ? "试算中…" : "试算退款"}
          </Button>
        </div>
        <Feedback message={error} />
        {preview && (
          <table className="w-full text-right tabular-nums">
            <thead className="bg-muted text-muted-foreground">
              <tr>
                {[
                  "责任席位",
                  "分摊退款",
                  "冲回收益",
                  "额外赔偿",
                  "陪玩承担",
                  "门店冲回",
                ].map((t) => (
                  <th className="p-2 font-medium" key={t}>
                    {t}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {preview.rows.map((r) => (
                <tr key={r.account_id} className="border-b">
                  <td className="p-2">{r.account_id}</td>
                  {[
                    r.refunded,
                    r.income_return,
                    r.extra_compensation,
                    r.provider_due,
                    r.shop_return,
                  ].map((v, i) => (
                    <td key={i} className="p-2">
                      {decimal(v)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </fieldset>
    </MutationDialog>
  )
}
