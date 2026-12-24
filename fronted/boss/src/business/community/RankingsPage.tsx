import { coinUnit } from "@pilot/shared"
import { Crown, Trophy } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { ProviderName } from "../provider-name"
import { api, BackLink, Image, money, rows, State, Title, useLoad } from "../ui"

export function RankingsPage() {
  const [period, setPeriod] = useState("month"),
    load = useLoad(
      () => api.get<any>("/orders/rankings/?period=" + period),
      [period]
    )
  return <><BackLink to="/mine">个人中心</BackLink><Title title="一起见证高光时刻" description="门店消费与陪玩接单榜单" /><div className="boss-tabs" role="group" aria-label="榜单周期">{[["day", "今日"], ["week", "本周"], ["month", "本月"]].map(([value = "", title]) => <Button key={value} variant={period === value ? "secondary" : "ghost"} aria-pressed={period === value} onClick={() => setPeriod(value)}>{title}</Button>)}</div><State {...load}>
    <section className="boss-ranking-overview"><Crown size={28} /><div><h2>每份支持，都有回响</h2><p>{period === "day" ? "今日" : period === "week" ? "本周" : "本月"}门店榜单</p></div></section>
    <div className="boss-ranking-groups">{[["consume_rank", "消费榜"], ["order_rank", "陪玩接单榜"]].map(([key = "", title]) => <section className="boss-ranking-group" key={key}><header><Trophy size={18} /><h2>{title}</h2><Badge variant="secondary">{rows(load.data?.[key]).length} 位</Badge></header>{rows(load.data?.[key]).length ? rows(load.data?.[key]).map((item, index) => <div className="boss-ranking-row" key={item.user_id || index}><span className={index < 3 ? "top" : undefined}>{index + 1}</span><Image src={item.avatar} alt={item.nickname || item.name} className="boss-ranking-avatar" /><div>{key === "order_rank" && Number(item.provider_account_id) > 0 ? <Link className="inline-flex min-h-11 items-center" to={"/companion-detail?id=" + item.provider_account_id}><ProviderName value={item.nickname || item.name} /></Link> : <strong>{key === "order_rank" ? <ProviderName value={item.nickname || item.name} /> : item.nickname || item.name}</strong>}</div><p>{money(item.total_amount)}<small>{coinUnit()}</small></p></div>) : <div className="boss-ranking-empty"><Trophy size={24} /><p>本时段暂无榜单记录</p></div>}</section>)}</div>
  </State></>
}
