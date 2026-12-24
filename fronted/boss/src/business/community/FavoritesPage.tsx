import { coinText } from "@pilot/shared"
import { ChevronRight, Heart } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import {
  api,
  BackLink,
  Image,
  LinkButton,
  money,
  rows,
  State,
  Title,
  useAction,
  useLoad,
  type Row,
} from "../ui"

export function FavoritesPage() {
  const load = useLoad(() => api.get<any>("/orders/favorites/")),
    [undoItem, setUndoItem] = useState<Row | null>(null),
    { busy, run } = useAction()
  async function undo() {
    if (!undoItem) return
    const original = undoItem
    setUndoItem(null)
    try {
      const latest = rows(await api.get("/orders/favorites/"))
      if (!latest.some((item) => item.id === original.id)) {
        const result = await api.post<any>("/orders/favorites/toggle/", {
          service_id: original.id,
        })
        if (!result.favorited) throw new Error("收藏状态已变化，请刷新列表核对")
      }
    } finally {
      load.reload()
    }
  }
  return <><BackLink to="/mine">个人中心</BackLink><Title title="我的收藏" description="进入服务详情后可选择陪玩并下单" action={<Heart size={22} className="text-primary" />} />{undoItem && <div className="boss-favorite-undo" role="status"><Heart size={18} /><div><h2>已取消收藏</h2><p>{undoItem.name}</p>{undoItem.available === false && <small>服务暂不可购买，无法恢复</small>}</div>{undoItem.available !== false && <Button variant="outline" disabled={busy} onClick={() => void run(undo, "已恢复收藏").catch(() => {})}>{busy ? "恢复中…" : "撤销"}</Button>}</div>}
    <State {...load} empty={!rows(load.data).length}><div className="boss-favorites-count"><p><strong>{rows(load.data).length}</strong> 个收藏服务</p><span>价格以详情页实时报价为准</span></div><div className="boss-favorites-list">{rows(load.data).map(item => <article className="boss-favorite-card" key={item.id}><LinkButton variant="ghost" to={"/service?id=" + item.id} disabled={item.available === false}><Image src={item.cover_url || item.gameplay_cover_url} alt={item.name} className="boss-favorite-thumb" /><span><span className="boss-favorite-name">{item.name}{item.available === false && <Badge variant="secondary">暂不可购买</Badge>}</span><span className="boss-favorite-description">{item.description}</span><span className="boss-price">{item.price == null ? "—" : money(item.price, item.coin_units_per_coin)} <small>{coinText("浪花 / ")}{item.price_unit || "份"}</small></span></span><ChevronRight size={16} /></LinkButton><footer><span><Heart size={12} />{item.available === false ? "服务状态已变化" : "已收藏 · 可查看详情"}</span><Button variant="ghost" disabled={busy} onClick={() => void run(async () => { try { await api.delete(`/orders/favorites/${item.id}/`); setUndoItem(item) } finally { load.reload() } }, "已取消收藏").catch(() => {})}>{busy ? "处理中…" : "取消收藏"}</Button></footer></article>)}</div><Button asChild variant="outline"><Link to="/catalog">探索更多服务<ChevronRight size={16} /></Link></Button></State>
  </>
}
