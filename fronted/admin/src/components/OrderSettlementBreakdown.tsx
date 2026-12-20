import { useEffect, useId, useState } from "react"
import { coinUnit, type CoinUnitsPerCoin } from "@pilot/shared"
import { errorMessage, request } from "@/api/request"
import { Feedback, type Row } from "@/components/business"
import {
  normalizeStaffSettlementBreakdown,
  settlementMoney,
  type SettlementBreakdownView,
  type StaffSettlementBreakdownView,
} from "@/lib/order-settlement-breakdown"

const statusText: Record<string, string> = {
  REVIEW: "待核对",
  PENDING: "待入账",
  PARTIAL: "部分入账",
  FROZEN: "已入账冻结",
  POSTED: "已入账",
}

function Amount({ label, value, units }: { label: string; value: number | null; units: CoinUnitsPerCoin }) {
  return <div>
    <p className="text-xs text-muted-foreground">{label}</p>
    <p className="mt-1 tabular-nums">{settlementMoney(value, units)} {value === null ? "" : coinUnit()}</p>
  </div>
}

function Unknowns({ items }: { items: SettlementBreakdownView["unknownItems"] }) {
  if (!items.length) return null
  return <ul className="space-y-1 rounded-md bg-muted/50 p-3 text-xs leading-5 text-muted-foreground">
    {items.map((item, index) => <li key={`${item.code || "unknown"}:${item.segmentId || ""}:${item.paymentId || ""}:${index}`}>
      {item.message}{item.code ? `（${item.code}）` : ""}
    </li>)}
  </ul>
}

function ProviderBreakdown({ provider }: { provider: SettlementBreakdownView }) {
  const units = provider.coinUnitsPerCoin
  return <article className="space-y-3 rounded-lg border p-4" aria-label={`陪玩 ${provider.scope || "未知"} 的逐段收益`}>
    <div className="flex flex-wrap items-start justify-between gap-2">
      <div>
        <h4 className="font-medium">陪玩 · {provider.scope || "范围待核对"}</h4>
        <p className="mt-1 text-xs text-muted-foreground">账号 #{provider.providerAccountId || "—"} · {provider.status ? statusText[provider.status] : "结算状态待核对"}</p>
      </div>
      {provider.generatedAt && <p className="text-xs text-muted-foreground">读取时间 {provider.generatedAt}</p>}
    </div>
    {provider.state === "empty" ? <p role="status" className="text-sm text-muted-foreground">没有可展示的逐段收益记录；仅保留服务端合计。</p> : <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <Amount label="主单净收益" value={provider.totals.mainNet} units={units} />
      <Amount label="加购净收益" value={provider.totals.addonNet} units={units} />
      <Amount label="待入账" value={provider.totals.pending} units={units} />
      <Amount label="已入账（含冻结）" value={provider.totals.posted} units={units} />
      <Amount label="其中冻结" value={provider.totals.frozen} units={units} />
      <Amount label="收益总额" value={provider.totals.total} units={units} />
    </div>}
    {provider.lines.map(line => <div key={line.key} className="space-y-2 rounded-md border p-3 text-sm">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div><h5 className="font-medium">{line.title}</h5>{line.detail && <p className="mt-1 text-xs text-muted-foreground">{line.detail}</p>}</div>
        <p className="text-xs text-muted-foreground">{line.status ? statusText[line.status] : "状态待核对"}</p>
      </div>
      <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        <Amount label="净收益" value={line.net} units={units} />
        <Amount label="待入账" value={line.pending} units={units} />
        <Amount label="冻结" value={line.frozen} units={units} />
        <Amount label="已入账" value={line.posted} units={units} />
      </div>
      {line.transactions.length > 0 && <ul className="space-y-1 text-xs text-muted-foreground">
        {line.transactions.map(tx => <li key={tx.key}>流水 {tx.transactionNo || tx.key} · {tx.txType || "类型待核对"} · {settlementMoney(tx.amountRaw, tx.coinUnitsPerCoin ?? undefined)} {tx.amountRaw === null ? "" : coinUnit()}</li>)}
      </ul>}
      <Unknowns items={line.unknownItems} />
    </div>)}
    <Unknowns items={provider.unknownItems} />
  </article>
}

export default function OrderSettlementBreakdown({ orderId, revision, enabled = true }: {
  orderId: number
  revision: Row
  enabled?: boolean
}) {
  const titleId = useId()
  // 逐段收益以服务端结算快照为准，订单或版本变化即作废旧展示。读取结果只能在请求返回后写入；
  // 结果与 orderId 一起保存，orderId 不一致时渲染期即回落为空，不需要 effect 先清空旧金额。
  const [snapshot, setSnapshot] = useState<{ orderId: number; view: StaffSettlementBreakdownView } | null>(null)
  const view = snapshot && snapshot.orderId === orderId ? snapshot.view : null
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    request({ url: `/orders/${orderId}/settlement-breakdown/`, signal: controller.signal })
      .then(result => setSnapshot({ orderId, view: normalizeStaffSettlementBreakdown(result.data, orderId) }))
      .catch(cause => {
        if (!controller.signal.aborted) setError(errorMessage(cause))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [orderId, revision, enabled])

  if (!enabled) return null
  return <section className="space-y-3 rounded-xl border p-4" aria-labelledby={titleId} data-testid="order-settlement-breakdown">
    <div>
      <h3 id={titleId} className="font-semibold">逐段收益</h3>
      <p className="mt-1 text-sm leading-6 text-muted-foreground">按本订单实际参与的陪玩分别展示。已入账包含冻结金额；各陪玩收益不合并为门店利润。</p>
    </div>
    {loading && <p role="status" className="text-sm text-muted-foreground">正在读取逐段收益…</p>}
    <Feedback message={error} />
    {view?.state === "unsupported" || view?.state === "mismatch"
      ? <p role="alert" className="rounded-md border p-3 text-sm">{view.unknownItems[0]?.message}</p>
      : view?.state === "empty"
        ? <p role="status" className="text-sm text-muted-foreground">订单尚未关联可读取的陪玩收益范围，未展示金额。</p>
        : view?.providers.map(provider => <ProviderBreakdown key={provider.providerAccountId || provider.scope || "unknown"} provider={provider} />)}
    {view && <Unknowns items={view.unknownItems} />}
  </section>
}
