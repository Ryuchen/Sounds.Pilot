import { useState } from "react"
import { getStoreSlug, useCurrentStore, useSession } from "@pilot/shared"
import { Link } from "react-router"
import { Sparkles } from "lucide-react"
import { Button } from "@pilot/shared/ui/button"
import { Textarea } from "@pilot/shared/ui/textarea"
import { ProviderName } from "./provider-name"
import { h5OrderGateBlocks } from "./h5-module"
import {
  api, Choice, date, queryUrl, readIntent, requestId, rows, State, storeIntent,
  submitIntent, useAction, useLoad, type Intent, type Row,
} from "./ui"

const feedPath = "/club/provider-feed"

export type Publication = {
  id: number
  text: string
  published_at: string
  published_version: number
  author: { id: number; nickname: string }
}

type Page<T> = { list: T[]; next_before_id: number | null }
type Evaluation = { id: number; content: string; submitted_at: string }
type EvaluationReceipt = Evaluation & { order_id: number; status: "PENDING_REVIEW"; orderNumber?: string }

export function publicationPath(id: string | number) {
  return `${feedPath}/publications/${id}/`
}

function accountId(value: unknown) {
  const id = typeof value === "number"
    ? value
    : typeof value === "string" && /^[1-9]\d*$/.test(value) ? Number(value) : NaN
  return Number.isSafeInteger(id) && id > 0 ? id : null
}

function servedByAuthor(order: Row, authorId: number) {
  const participants = rows(order.participants)
  if (participants.length) return participants.some(participant => accountId(participant?.id) === authorId)
  const provider = order.provider
  return !!provider && typeof provider === "object" && accountId(provider.account_id) === authorId
}

function Pagination({ before, next, setBefore }: {
  before: string
  next?: number | null
  setBefore: (value: string) => void
}) {
  if (!before && next == null) return null
  return <div className="boss-message-pagination">
    {before && <Button variant="outline" onClick={() => setBefore("")}>返回最新</Button>}
    {next != null && <Button variant="outline" onClick={() => setBefore(String(next))}>查看更多</Button>}
  </div>
}

// This claim only scopes browser storage. The server verifies the token on each request.
export function accountCycle(token: string): number | undefined {
  try {
    const encoded = token.split(".")[1] ?? ""
    const payload = JSON.parse(atob(encoded.replace(/-/g, "+").replace(/_/g, "/")))
    const cycle = payload.business_cycle
    return Number.isSafeInteger(cycle) && cycle > 0 ? cycle : undefined
  } catch {
    return undefined
  }
}

export function feedGiftScope(cycle?: number) {
  return cycle ? `feed-gift:${cycle}` : ""
}

export function readPendingGift(cycle?: number) {
  const current = readIntent(cycle ? `gift:${cycle}` : "gift")
  if (current) return current
  const feed = feedGiftScope(cycle)
  if (feed) {
    const pending = readIntent(feed)
    if (pending) return pending
  }
  return cycle ? readIntent("gift") : null
}

export function ProviderFeed({ publicationId, serviceOrderId }: {
  publicationId: string | null
  serviceOrderId: string | null
}) {
  const session = useSession("boss")
  const cycle = accountCycle(session.token)
  const messages = queryUrl("/messages", { tab: "providers", service_order_id: serviceOrderId })
  return <FeedView key={[getStoreSlug(), session.user?.id, cycle].join(":")}
    publicationId={publicationId} serviceOrderId={serviceOrderId} messages={messages} cycle={cycle} />
}

function FeedView({ publicationId, serviceOrderId, messages, cycle }: {
  publicationId: string | null
  serviceOrderId: string | null
  messages: string
  cycle?: number
}) {
  const [favorites, setFavorites] = useState(false)
  const [before, setBefore] = useState("")
  if (publicationId && /^\d+$/.test(publicationId))
    return <PublicationDetail key={publicationId} id={publicationId} serviceOrderId={serviceOrderId} messages={messages} cycle={cycle} />

  return <>
    <div className="boss-message-filters"><div className="boss-tabs" role="group" aria-label="陪玩动态视图">
      {[false, true].map(saved => <Button key={String(saved)} aria-pressed={favorites === saved}
        variant={favorites === saved ? "secondary" : "ghost"}
        onClick={() => { setFavorites(saved); setBefore("") }}>
        {saved ? "我的收藏" : "全部动态"}
      </Button>)}
    </div></div>
    <PublicationList favorites={favorites} before={before} setBefore={setBefore} messages={messages} />
  </>
}

function PublicationList({ favorites, before, setBefore, messages }: {
  messages: string
  favorites: boolean; before: string; setBefore: (value: string) => void
}) {
  const path = queryUrl(`${feedPath}/${favorites ? "favorites" : "publications"}/`, { before_id: before })
  const load = useLoad(() => api.get<Page<Publication>>(path), [path])
  return <>
    <State {...load} empty={!load.data?.list.length} emptyTitle={favorites ? "暂无收藏" : "暂无陪玩动态"}>
      {load.data?.list.map(item => <article className="boss-feed-row" key={item.id}>
        <span className="boss-feed-icon"><Sparkles size={16} /></span>
        <div>
          <header><h2><ProviderName value={item.author.nickname} /></h2><time>{date(item.published_at)}</time></header>
          <p className="whitespace-pre-wrap break-words">{item.text}</p>
          <div className="boss-actions">
            <Button asChild variant="outline"><Link to={`${messages}&publication_id=${item.id}`}>查看动态</Link></Button>
            <FavoriteButton key={String(favorites)} id={item.id} favorited={favorites} onChange={favorites ? load.reload : undefined} />
          </div>
        </div>
      </article>)}
    </State>
    <Pagination before={before} next={load.data?.next_before_id} setBefore={setBefore} />
  </>
}

function FavoriteButton({ id, favorited, onChange }: { id: number; favorited: boolean; onChange?: () => void }) {
  const [saved, setSaved] = useState(favorited)
  const [original, setOriginal] = useState<{ favorited: boolean; client_request_id: string }>()
  const { busy, run } = useAction()
  return <Button variant="outline" disabled={busy} onClick={() => void run(async () => {
    const payload = original ?? { favorited: !saved, client_request_id: requestId("feed-favorite") }
    setOriginal(payload)
    const result = await api.put<{ favorited: boolean }>(`${feedPath}/favorites/${id}/`, payload)
    setOriginal(undefined)
    setSaved(result.favorited)
    onChange?.()
  }, saved ? "已取消收藏" : "已收藏").catch(() => {})}>{saved ? "取消收藏" : "收藏"}</Button>
}

function PublicationDetail({ id, serviceOrderId, messages, cycle }: {
  id: string
  serviceOrderId: string | null
  messages: string
  cycle?: number
}) {
  const store = useCurrentStore()
  const session = useSession("boss")
  const pendingGift = session.user?.id ? readPendingGift(cycle) : null
  const giftBlocked = h5OrderGateBlocks(store)
  const path = publicationPath(id)
  const load = useLoad(() => api.get<Publication>(path), [path])
  const item = load.data
  return <>
    <div className="boss-message-filters"><div className="boss-actions">
      <Button asChild variant="ghost"><Link to={messages}>返回陪玩动态</Link></Button>
      {pendingGift && <Button asChild variant="outline"><Link to="/gifts">核对赠礼</Link></Button>}
    </div></div>
    <State {...load}>
      {item && <article className="boss-feed-row">
        <span className="boss-feed-icon"><Sparkles size={16} /></span>
        <div>
          <header><h2><ProviderName value={item.author.nickname} /></h2><time>{date(item.published_at)}</time></header>
          <p className="whitespace-pre-wrap break-words">{item.text}</p>
          {!giftBlocked && <Button asChild variant="outline"><Link to={queryUrl("/gifts", {
            publication_id: item.id, published_version: item.published_version, provider_id: item.author.id,
          })}>送礼物</Link></Button>}
        </div>
      </article>}
    </State>
    <Evaluations key={serviceOrderId} id={id} authorId={item?.author.id} available={!!item && !load.error && !load.loading} serviceOrderId={serviceOrderId} cycle={cycle} />
  </>
}

function Evaluations({ id, authorId, available, serviceOrderId, cycle }: {
  id: string
  authorId?: number
  available: boolean
  serviceOrderId: string | null
  cycle?: number
}) {
  const path = publicationPath(id) + "evaluations/"
  const scope = `feed-evaluation:${cycle}:${id}`
  const receiptScope = scope + ":receipt"
  const [before, setBefore] = useState("")
  const [orderId, setOrderId] = useState(serviceOrderId || "")
  const [content, setContent] = useState("")
  const [pending, setPending] = useState(() => cycle ? readIntent(scope) : null)
  const [receipts, setReceipts] = useState<EvaluationReceipt[]>(() =>
    cycle ? readIntent(receiptScope)?.display?.receipts ?? [] : []
  )
  const { busy, run } = useAction()
  const load = useLoad(() => available
    ? api.get<Page<Evaluation>>(queryUrl(path, { before_id: before }))
    : Promise.resolve(null), [path, before, available])

  const authorAccountId = accountId(authorId)
  const orders = useLoad(() => available && cycle && authorAccountId !== null
    ? api.get<unknown>("/orders/orders/?status=completed")
    : Promise.resolve(null), [available, cycle, authorAccountId])
  const serviceOrders = authorAccountId === null ? [] : rows(orders.data).filter(order =>
    !(order.is_gift_snapshot ?? order.service?.is_gift) && servedByAuthor(order, authorAccountId))
  const selectedOrder = serviceOrders.find(order => String(order.id) === orderId)

  async function send(original: Intent) {
    try {
      await submitIntent(scope, original, result => {
        if (result.status !== "PENDING_REVIEW" || String(result.publication_id) !== id ||
            result.order_id !== original.payload.order_id) throw new Error("评价回执尚未核实，请保留原请求。")
        const saved: EvaluationReceipt[] = readIntent(receiptScope)?.display?.receipts ?? []
        const receipts = [{ ...result, orderNumber: original.display?.orderNumber } as EvaluationReceipt, ...saved.filter(item => item.id !== result.id)]
        storeIntent(receiptScope, { id: original.id, path, payload: {}, display: { receipts } })
        setReceipts(receipts)
        return true
      })
      setOrderId("")
      setContent("")
    } finally {
      setPending(readIntent(scope))
    }
  }

  return <>
    {receipts.length > 0 && <div className="boss-message-filters" role="status">
      <p>此设备的评价受理回执</p>
      {receipts.map(receipt => <p className="boss-muted" key={receipt.id}>
        评价回执 #{receipt.id}{receipt.orderNumber ? ` · ${receipt.orderNumber}` : ""} · {date(receipt.submitted_at)} · 提交时待审核
      </p>)}
    </div>}
    {pending && <div className="boss-message-filters"><div className="boss-actions">
      <p>评价提交结果待核对 {pending.id}</p>
      <Button variant="outline" disabled={busy || pending.blocked || !available}
        onClick={() => void run(() => send(pending), "评价已受理").catch(() => {})}>核对原评价</Button>
    </div></div>}
    {available && <>
      <State {...load} empty={!load.data?.list.length} emptyTitle="暂无公开评价" emptyDescription="审核通过的动态评价会在这里展示。" compact>
        {load.data?.list.map(item => <article className="boss-feed-row" key={item.id}>
          <div><time>{date(item.submitted_at)}</time><p className="whitespace-pre-wrap break-words">{item.content}</p></div>
        </article>)}
      </State>
      <Pagination before={before} next={load.data?.next_before_id} setBefore={setBefore} />
      {!cycle && <p>请重新登录后提交动态评价。</p>}
      {cycle && !pending && <State {...orders} compact empty={!serviceOrders.length} emptyTitle="暂无已完成的服务订单">
      <form className="boss-message-filters grid gap-3" onSubmit={event => {
        event.preventDefault()
        if (busy) return
        void run(async () => {
          if (!selectedOrder) throw new Error("请选择已完成的服务订单")
          const existing = readIntent(scope)
          if (existing) { setPending(existing); return }
          await send({
            path, id: requestId("feed-eval"),
            payload: { order_id: selectedOrder.id, content: content.trim() },
            display: { orderNumber: selectedOrder.entity_no || selectedOrder.order_no },
          })
        }, "").catch(() => {})
      }}>
        <p>请选择该陪玩的已完成服务订单。</p>
        <Choice label="已完成的服务订单" value={selectedOrder?.id} onChange={setOrderId} options={[
          { value: "", label: "请选择服务订单" },
          ...serviceOrders.map(order => ({
            value: order.id,
            label: [order.entity_no || order.order_no, order.service_name_snapshot || order.service?.name].filter(Boolean).join(" · "),
          })),
        ]} />
        <label>评价内容<Textarea className="block w-full" required maxLength={500}
          value={content} onChange={event => setContent(event.target.value)} /></label>
        <Button type="submit" disabled={busy || !selectedOrder || !content.trim()}>提交评价</Button>
      </form></State>}
    </>}
  </>
}
