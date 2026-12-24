import { useEffect, useRef, useState } from "react"
import { History } from "lucide-react"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT, coinUnit, type CoinUnitsPerCoin } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Notice, Panel, Status } from "@/components/provider-ui"
import { api, date, money, useLoad } from "@/lib/provider"
import { passPath } from "@/lib/pass-recovery"

export type PassPurchase = {
  id: number
  tier_display: string
  days: number
  paid_amount: number
  point_discount_amount: number
  points_hundredths: number
  points_returned: number
  refunded_amount: number | null
  created_at: string
  starts_at: string
  expires_at: string
  refundable: boolean
  refunded: boolean
  status: "PENDING" | "ACTIVE" | "EXPIRED" | "REFUNDED"
  coin_units_per_coin?: CoinUnitsPerCoin
}
const statusLabels = { PENDING: "待生效", ACTIVE: "已生效", EXPIRED: "已过期", REFUNDED: "已退款" }
type Page = { items: PassPurchase[]; next_before_id: number | null }

export function PassPurchaseHistory({ recent, units, disabled, refresh, onRefund }: {
  recent?: PassPurchase[]; units: CoinUnitsPerCoin; disabled: boolean; refresh: number; onRefund: (id: number) => void
}) {
  const [cursors, setCursors] = useState<(number | null)[]>([])
  const all = cursors.length > 0, cursor = cursors.at(-1)
  const page = useLoad(() => all
    ? api<Page>(passPath + "purchases/" + (cursor ? `?before_id=${cursor}` : ""))
    : Promise.resolve(null), [all, cursor])
  // page 是 useLoad 每轮新建的对象，放进依赖会每次都重跑；这里只取稳定的 reload。
  const reloadPage = page.reload
  // 依赖只放 refresh：它只在外部刷新（充值/退款等）后才变，reload 稳定，因此不会自激循环。
  const lastRefresh = useRef(refresh)
  useEffect(() => {
    const changed = lastRefresh.current !== refresh
    lastRefresh.current = refresh
    if (all && changed) void reloadPage().catch(() => {})
  }, [all, refresh, reloadPage])
  const rows = all ? page.data?.items : recent
  const next = page.data?.next_before_id

  return <section aria-label="采购记录"><Panel className="gap-3 p-4 md:p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="flex items-center gap-2 text-sm font-semibold"><History className="size-4 text-primary" />采购记录</h2>
      <Button type="button" variant="outline" onClick={() => setCursors(all ? [] : [null])}>
        {all ? "返回近期记录" : "查看全部记录"}
      </Button>
    </div>
    {all && page.loading && <p role="status" className="text-sm text-muted-foreground">正在读取采购记录…</p>}
    {all && page.error && <Notice error>{page.data && "本页记录尚未更新。"}{page.error} <Button type="button" variant="outline"
      onClick={() => void page.reload().catch(() => {})}>重新读取记录</Button></Notice>}
    {!all && !recent && <p className="text-sm text-muted-foreground">近期记录尚未读取</p>}
    {rows?.length === 0 && <p className="text-sm text-muted-foreground">暂无采购记录</p>}
    {rows?.map(row => {
      const originalUnits = all ? row.coin_units_per_coin : units
      const amount = (value: number | null) => originalUnits === COIN_UNIT || originalUnits === HUNDREDTH_COIN_UNIT
        ? money(value, originalUnits) : "—"
      return <article aria-label={`购买记录 #${row.id}`} key={row.id} className="space-y-1 border-t pt-3 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>{row.tier_display} · {row.days} 天</strong>
          <Status value={row.status} label={statusLabels[row.status] || "状态待核对"} />
        </div>
        <p>实付 {amount(row.paid_amount)} {coinUnit()}</p>
        {row.points_hundredths > 0 && <p>积分抵扣 {row.points_hundredths / 100} 积分，抵 {amount(row.point_discount_amount)} {coinUnit()}</p>}
        {row.refunded && <p>退回 {amount(row.refunded_amount)} {coinUnit()}{row.points_returned > 0 ? `，退回 ${row.points_returned / 100} 积分` : ""}</p>}
        <p className="text-xs text-muted-foreground">购买于 {date(row.created_at)} · #{row.id}</p>
        <p className="text-xs text-muted-foreground">{date(row.starts_at)} — {date(row.expires_at)}</p>
        {row.refundable && !row.refunded && <Button type="button" variant="outline"
          disabled={disabled || (all && (page.loading || !!page.error))} onClick={() => onRefund(row.id)}>申请退款</Button>}
      </article>
    })}
    {all && <nav aria-label="采购记录分页" className="flex items-center justify-between gap-2 text-sm">
      <Button type="button" variant="outline" disabled={cursors.length === 1}
        onClick={() => setCursors(cursors.slice(0, -1))}>上一页</Button>
      <span className="text-muted-foreground">第 {cursors.length} 页</span>
      <Button type="button" variant="outline" disabled={!next || page.loading || !!page.error}
        onClick={() => next && setCursors([...cursors, next])}>下一页</Button>
    </nav>}
  </Panel></section>
}
