import { coinText } from "@pilot/shared"
import { Award, ChevronRight, ReceiptText, Sparkles, Trophy } from "lucide-react"
import { Link } from "react-router"
import { Badge } from "@/components/ui/badge"
import { Progress } from "@pilot/shared/ui"
import { api, BackLink, money, rows, State, Title, useLoad } from "../ui"

export function AchievementsPage() {
  const load = useLoad(() => api.get<any>("/users/achievements/"))
  const items = rows(load.data), active = items.filter(item => !item.unlocked).sort((a, b) => Number(b.current || 0) / Math.max(1, Number(b.target || 1)) - Number(a.current || 0) / Math.max(1, Number(a.target || 1))), unlocked = items.filter(item => item.unlocked)
  return <><BackLink to="/mine">个人中心</BackLink><Title title="我的成就" description="每一次并肩，都值得被记住" /><State {...load} empty={!items.length}>
    {items.length > 0 && <section className="boss-achievement-summary"><div><p>成就收集进度</p><strong>{unlocked.length}<small> / {items.length}</small></strong><span>已点亮 {unlocked.length} 枚俱乐部印记</span></div><Trophy size={28} /><Progress value={unlocked.length / items.length * 100} aria-label="成就收集进度" /><div className="boss-achievement-summary-stats"><div><strong>{active.length}</strong><span>进行中</span></div><div><strong>{unlocked.length}</strong><span>已达成</span></div></div></section>}
    {active.length > 0 && <section className="boss-achievement-group"><div className="boss-section-heading"><h2>继续点亮</h2><Badge variant="secondary">{active.length} 项进行中</Badge></div><div className="boss-achievement-active">{active.map((item, index) => <article className={index === 0 ? "boss-achievement-card nearest" : "boss-achievement-card"} key={item.code || item.id}><div className="boss-achievement-card-title"><Award size={22} /><div><h3>{item.title || item.name}</h3><p>{item.desc || item.description}</p></div><Badge variant={index === 0 ? "default" : "secondary"}>{index === 0 ? "最近目标" : "进行中"}</Badge></div><div className="boss-achievement-progress-label"><span>{item.metric === "amount" ? "累计净消费" : "完成订单"}</span><strong>{item.metric === "amount" ? money(item.current, item.coin_units_per_coin) : item.current}<small> / {item.metric === "amount" ? money(item.target, item.coin_units_per_coin) : item.target}{item.metric === "amount" ? coinText(" 浪花") : " 单"}</small></strong></div><Progress value={Math.min(100, Number(item.current || 0) / Math.max(1, Number(item.target || 1)) * 100)} aria-label={(item.title || item.name) + "完成进度"} /></article>)}</div></section>}
    {unlocked.length > 0 && <section className="boss-achievement-group"><h2>已达成</h2><div className="boss-achievement-unlocked">{unlocked.map(item => <article key={item.code || item.id}><Award size={20} /><h3>{item.title || item.name}</h3><span>已达成</span><p>{item.metric === "amount" ? money(item.current, item.coin_units_per_coin) + coinText(" 浪花") : item.current + " 单"}</p></article>)}</div></section>}
    <section className="boss-achievement-links"><Link to="/orders?status=completed"><ReceiptText size={18} /><span><strong>查看完成订单</strong><small>订单状态与净消费以实际记录为准</small></span><ChevronRight size={16} /></Link><Link to="/membership"><Sparkles size={18} /><span><strong>设置会员名片标签</strong><small>已达成成就可以展示在个人名片</small></span><ChevronRight size={16} /></Link></section>
  </State></>
}
