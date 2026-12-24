import { PlatformReadStatus, PlatformStoreStatus } from "@/components/PlatformStoreStatus"
import { DataRegion, DataValue } from "@/components/page-data-state"
import { useEffect, useState } from "react"
import { Button } from "@/components/ui/button"
import { formatDateTime } from "@/lib/format"
import { platformRequest, platformSession } from "@/lib/platform-session"
import { PlatformPassRepaymentRead } from "@/components/PlatformPassRepaymentRead"
import {
  formatExactCoinAmount,
  formatExactResolvedCoin,
  formatResolvedCoin,
  refundShortfallAmount,
  type ResolvedCoinAmount,
} from "@/lib/platform-order-funding"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/shared"

type ShortfallStore = {
  slug: string; name: string; currency_name: string; store_status: string
  status: "OK" | "UNAVAILABLE" | "NOT_INITIALIZED"; read_at: string | null
  data: { count: number; shortfall_amount: number | null; shortfall_coin_hundredths?: number | null } | null
}
type Summary = { complete: boolean; stores: ShortfallStore[] }
type DetailRow = {
  refund_id: number; purchase_id: number; account_no: string; tier: string
  refund_amount: number | null; refund_coin_hundredths?: number | null
  funded_amount: number | null; funded_coin_hundredths?: number | null
  shortfall_amount: number | null; shortfall_coin_hundredths?: number | null
  points_status?: "NOT_USED" | "VERIFIED" | "REVIEW"
  points_redeemed: number | null; points_returned: number | null
  point_discount_amount: number | null; point_discount_coin_hundredths?: number | null
  created_at: string
}
type Detail = {
  readKey?: string
  slug: string; name: string; currency_name: string; page: number; page_size: number; total: number
  results: DetailRow[]
}
type CoinHundredthsKey = "refund_coin_hundredths" | "funded_coin_hundredths" | "point_discount_coin_hundredths"
type CoinLegacyKey = "refund_amount" | "funded_amount" | "point_discount_amount"

function storeShortfall(row: ShortfallStore): ResolvedCoinAmount {
  return row.status === "OK" && row.data ? refundShortfallAmount(row.data) : { known: false }
}

function summaryShortfallText(amount: ResolvedCoinAmount, currency: string): string {
  if (!amount.known) return "待核对"
  if (amount.value > 0 && amount.value < amount.units) return `<1 ${currency}`
  return formatResolvedCoin(amount, currency)
}

function exactCoinField(row: DetailRow, hundredthsKey: CoinHundredthsKey, legacyKey: CoinLegacyKey) {
  const hasHundredths = Object.hasOwn(row, hundredthsKey)
  return {
    value: (hasHundredths ? row[hundredthsKey] : row[legacyKey]) ?? null,
    units: hasHundredths ? HUNDREDTH_COIN_UNIT : COIN_UNIT,
  }
}

export function PlatformPassRefundShortfalls({ revision }: { revision: number }) {
  const [selected, setSelected] = useState("")
  const [page, setPage] = useState(1)
  const [detailSnapshot, setDetail] = useState<Detail | null>(null)
  const [summaryReadVersion, setSummaryReadVersion] = useState(0)
  const [detailReadVersion, setDetailReadVersion] = useState(0)
  // 每次读取换一个 key，结果按 key 落位；key 对不上时在渲染期回落为 null / 读取中，不必在 effect 里同步清空。
  const [summaryRead, setSummaryRead] = useState<{ key: string; data: Summary | null; error: string }>({ key: "", data: null, error: "" })
  const summaryKey = `${revision}:${summaryReadVersion}`
  const summary = summaryRead.key === summaryKey ? summaryRead.data : null
  const error = summaryRead.key === summaryKey ? summaryRead.error : ""
  const [detailRead, setDetailRead] = useState<{ key: string; error: string }>({ key: "", error: "" })
  const detailKey = `${selected}:${page}:${revision}:${detailReadVersion}`
  const detail = detailSnapshot?.readKey === detailKey ? detailSnapshot : null
  const detailError = selected && detailRead.key === detailKey ? detailRead.error : ""
  const [summaryLoadedKey, setSummaryLoadedKey] = useState("")
  const [detailLoadedKey, setDetailLoadedKey] = useState("")
  const loading = summaryLoadedKey !== summaryKey
  const detailLoading = !!selected && (detailLoadedKey !== detailKey || detail === null) && !detailError
  const session = platformSession()
  const mayRepay = (slug: string) =>
    !!session?.profile.capabilities.includes("PLATFORM_PASS_REPAYMENT_V1") &&
    session.profile.grants.some(grant => grant.role === "FINANCE" && (grant.scope_slug === "*" || grant.scope_slug === slug))
  const showRepayment = !!session?.profile.capabilities.includes("PLATFORM_PASS_REPAYMENT_V1") &&
    session.profile.grants.some(grant => grant.role === "FINANCE")
  const selectedStore = summary?.stores.find(row => row.slug === selected)
  const currency = detail?.currency_name || selectedStore?.currency_name || ""

  useEffect(() => {
    let current = true
    platformRequest<Summary>("pass-refund-shortfalls")
      .then(data => { if (current) setSummaryRead({ key: summaryKey, data, error: "" }) })
      .catch(cause => { if (current) setSummaryRead({ key: summaryKey, data: null, error: cause instanceof Error ? cause.message : "读取失败" }) })
      .finally(() => { if (current) setSummaryLoadedKey(summaryKey) })
    return () => { current = false }
  }, [summaryKey])
  useEffect(() => {
    if (!selected) return
    let current = true
    const key = detailKey
    platformRequest<Detail>(`pass-refund-shortfalls/${encodeURIComponent(selected)}?page=${page}`)
      .then(data => {
        if (!current) return
        if (data.slug !== selected || data.page !== page) {
          throw new Error("明细响应与当前门店或页码不一致，请重新读取。")
        }
        setDetail({ ...data, readKey: key })
      })
      .catch(cause => { if (current) setDetailRead({ key, error: cause instanceof Error ? cause.message : "读取失败" }) })
      .finally(() => { if (current) setDetailLoadedKey(key) })
    return () => { current = false }
  }, [detailKey, selected, page])

  return <section className="saas-section space-y-4" aria-labelledby="pass-shortfalls-title">
    <h2 id="pass-shortfalls-title" className="text-lg font-semibold">{showRepayment ? "通行证退款缺口：到账与补资" : "通行证退款缺口"}</h2>
    <p className="text-sm text-muted-foreground">按门店显示退款时登记的店币缺口；积分返还单独核对。登记缺口不会随补款核销改变。</p>
    {import.meta.env.DEV && <p className="text-xs text-muted-foreground">开发环境中的记录包含隔离验收数据。</p>}
    {loading && <p role="status" className="text-sm text-muted-foreground">正在读取门店数据…</p>}
    {error && <p role="alert" className="rounded-md border p-3 text-sm text-destructive">{error}</p>}
    {summary && error && <p className="text-xs text-muted-foreground">刷新失败，保留上次读取结果。<Button variant="outline" size="sm" onClick={() => setSummaryReadVersion(value => value + 1)}>重试读取</Button></p>}
    {summary && !summary.complete && <p role="alert" className="rounded-md border p-3 text-sm">部分门店数据暂不可用，无法读取的金额不按零计算。</p>}
    <div className="rounded-lg border"><table className="w-full text-left text-sm">
      <thead><tr className="border-b"><th className="px-2 py-2">门店</th><th className="px-2 py-2 whitespace-nowrap">门店状态</th><th className="px-2 py-2 text-right whitespace-nowrap">资金缺口笔数</th><th className="px-2 py-2 text-right whitespace-nowrap">登记缺口</th><th className="px-2 py-2 whitespace-nowrap">读取时间</th><th scope="col" data-table-action className="w-28 px-2 py-2 text-center">明细</th></tr></thead>
      <tbody>{(summary?.stores || []).map(row => {
        const shortfall = storeShortfall(row)
        return <tr key={row.slug} className="border-b last:border-0">
          <td className="px-2 py-2">{row.name}</td><td className="px-2 py-2 whitespace-nowrap"><PlatformStoreStatus value={row.store_status}/></td>
          <td className="px-2 py-2 text-right tabular-nums"><DataValue known={row.status === "OK" && row.data?.count != null}>{row.data?.count}</DataValue></td>
          <td className="px-2 py-2 text-right tabular-nums whitespace-nowrap"><DataValue known={shortfall.known}>{summaryShortfallText(shortfall, row.currency_name)}</DataValue></td>
          <td className="px-2 py-2 whitespace-nowrap">{row.read_at ? formatDateTime(row.read_at) : row.status === "OK" ? "—" : <PlatformReadStatus value={row.status} />}</td>
          <td data-table-action className="px-2 py-2"><div className="admin-table-actions ml-auto flex flex-wrap items-center justify-end gap-1">{row.status === "OK" && <Button actionTone="read" variant="outline" size="sm" onClick={() => { setSelected(row.slug); setPage(1) }}>{mayRepay(row.slug) ? "核对与补资" : "查看明细"}</Button>}</div></td>
        </tr>
      })}{!summary?.stores.length && <tr><td colSpan={6} className="p-3"><DataRegion label="通行证退款缺口" loading={loading} hasSnapshot={!!summary} error={error} retry={() => setSummaryReadVersion(value => value + 1)}><span>暂无门店记录</span></DataRegion></td></tr>}</tbody>
    </table></div>
    {selected && <div className="space-y-3 border-t pt-4">
      <div className="flex items-center justify-between gap-3"><h3 className="font-medium">{detail?.name || selectedStore?.name || selected} · 通行证退款缺口{mayRepay(selected) ? " · 到账与补资" : ""}</h3><Button variant="outline" size="sm" onClick={() => setSelected("")}>收起</Button></div>
      {detailLoading && <p role="status" className="text-sm">正在读取明细…</p>}
      {detailError && <p role="alert" className="text-sm text-destructive">{detailError}</p>}
      <div className="overflow-x-auto"><table className="w-full min-w-[860px] text-left text-sm"><thead><tr className="border-b"><th className="px-2 py-2 whitespace-nowrap">退款编号</th><th className="px-2 py-2 whitespace-nowrap">陪玩编号</th><th className="px-2 py-2 whitespace-nowrap">通行证</th><th className="px-2 py-2 text-right whitespace-nowrap">退回店币</th><th className="px-2 py-2 text-right whitespace-nowrap">门店已出款</th><th className="px-2 py-2 text-right whitespace-nowrap">登记缺口</th><th className="px-2 py-2 whitespace-nowrap">原积分抵扣</th><th className="px-2 py-2 whitespace-nowrap">退回积分</th><th className="px-2 py-2 whitespace-nowrap">退款时间</th></tr></thead><tbody>
        {(detail?.results || []).map(row => {
          const refund = exactCoinField(row, "refund_coin_hundredths", "refund_amount")
          const funded = exactCoinField(row, "funded_coin_hundredths", "funded_amount")
          const discount = exactCoinField(row, "point_discount_coin_hundredths", "point_discount_amount")
          return <tr key={row.refund_id} className="border-b last:border-0"><td className="px-2 py-2">{row.refund_id}</td><td className="px-2 py-2">{row.account_no}</td><td className="px-2 py-2 whitespace-nowrap">{row.tier}</td><td className="px-2 py-2 text-right tabular-nums whitespace-nowrap">{formatExactCoinAmount(refund.value, refund.units, currency)}</td><td className="px-2 py-2 text-right tabular-nums whitespace-nowrap">{formatExactCoinAmount(funded.value, funded.units, currency)}</td><td className="px-2 py-2 text-right tabular-nums whitespace-nowrap">{formatExactResolvedCoin(refundShortfallAmount(row), currency)}</td><td className="px-2 py-2">{row.points_status === "NOT_USED" ? "—" : row.points_status === "VERIFIED" ? `${row.points_redeemed == null ? "—" : row.points_redeemed / 100} 积分（抵 ${formatExactCoinAmount(discount.value, discount.units, currency)}）` : "待核对"}</td><td className="px-2 py-2 whitespace-nowrap">{row.points_status === "NOT_USED" ? "—" : row.points_status === "VERIFIED" ? `${row.points_returned == null ? "—" : row.points_returned / 100} 积分` : "待核对"}</td><td className="px-2 py-2 whitespace-nowrap">{formatDateTime(row.created_at)}</td></tr>
        })}
        {!detail?.results.length && <tr><td colSpan={9} className="p-3"><DataRegion label="通行证退款缺口明细" loading={detailLoading} hasSnapshot={!!detail} error={detailError} retry={() => setDetailReadVersion(value => value + 1)}><span>本页没有记录</span></DataRegion></td></tr>}
      </tbody></table></div><div className="flex items-center gap-3 text-sm"><span>共 <DataValue known={!!detail} loading={detailLoading}>{detail?.total}</DataValue> 条 · 第 {page} 页</span><Button variant="outline" size="sm" disabled={!detail || detailLoading || page <= 1} onClick={() => setPage(page - 1)}>上一页</Button><Button variant="outline" size="sm" disabled={!detail || detailLoading || page * detail.page_size >= detail.total} onClick={() => setPage(page + 1)}>下一页</Button></div>
      <PlatformPassRepaymentRead key={selected} slug={selected} />
    </div>}
  </section>
}
