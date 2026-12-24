import { coinUnit, formatRmbFen, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import { ChevronDown, ChevronUp } from "lucide-react"
import { useId, useState } from "react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { api, Info, money, Panel, State, useLoad } from "./ui"
import "./wallet-store-cards.css"

const cardsPath = "/wallet/store-cards/"
const statuses = { ACTIVE: "已激活", FROZEN: "已冻结", CLOSED: "已退卡" }
const paymentKinds = { OPENING: "开卡购买", RENEWAL: "续充" }

type StoreCard = {
  card_id: number
  status: keyof typeof statuses
  balance: number
  coin_units_per_coin: typeof HUNDREDTH_COIN_UNIT
}

type StoreCardDetail = StoreCard & {
  opening_terms: { tier_id: number; tier_version: number; price_rate: number; eligible_service_ids: number[] }
  received_fen: number | null
  payment_verification_status: string
  payments: { kind: keyof typeof paymentKinds; received_fen: number | null }[]
}

function cashAmount(fen: number | null) {
  return typeof fen === "number" && Number.isSafeInteger(fen) && fen >= 0 ? `¥${formatRmbFen(fen)}` : "待核"
}

function StoreCardDetails({ cardId }: { cardId: number }) {
  const load = useLoad(async () => {
    const detail = await api.get<StoreCardDetail>(`${cardsPath}${cardId}/`)
    if (detail?.card_id !== cardId || !Array.isArray(detail.opening_terms?.eligible_service_ids) || !Array.isArray(detail.payments)) {
      throw new Error("暂时无法核对这张店存卡的详情，请重试。")
    }
    return detail
  }, [cardId])
  const detail = load.error ? null : load.data
  const terms = detail?.opening_terms

  return <State {...load} data={detail} compact>
    {detail && terms && <>
      <h4>开卡时条款</h4>
      <Info entries={[
        ["档位", `${terms.tier_id} · 第 ${terms.tier_version} 版`],
        ["计费比例", `按原价的 ${terms.price_rate}% 计费`],
        ["适用服务编号", terms.eligible_service_ids.join("、") || "无"],
      ]} />
      <h4>购买与续充记录</h4>
      <Info entries={[["实收合计", cashAmount(detail.payment_verification_status === "UNVERIFIED" ? null : detail.received_fen)]]} />
      {detail.payments.length ? <ul className="boss-store-card-payments">
        {detail.payments.map((payment, index) => <li key={index}>
          <span>{paymentKinds[payment.kind] || "付款"}</span><strong>{cashAmount(payment.received_fen)}</strong>
        </li>)}
      </ul> : <p>暂无可查证的购买或续充记录。</p>}
    </>}
  </State>
}

function StoreCardRow({ card, open, onToggle }: { card: StoreCard; open: boolean; onToggle: () => void }) {
  const detailId = useId()
  const canDisplayBalance = card.coin_units_per_coin === HUNDREDTH_COIN_UNIT && Number.isSafeInteger(card.balance) && card.balance >= 0
  return <li className="boss-store-card">
    <div className="boss-store-card-heading">
      <h3>卡号 {card.card_id}</h3>
      <Badge variant="outline">{statuses[card.status] || "状态待核"}</Badge>
    </div>
    <div className="boss-store-card-actions">
      <div><span>受限本金</span><strong>{canDisplayBalance ? `${money(card.balance, card.coin_units_per_coin)} ${coinUnit()}` : "待核"}</strong></div>
      <Button type="button" variant="outline" className="boss-store-card-toggle" aria-expanded={open} aria-controls={detailId}
        aria-label={`${open ? "收起详情" : "展开详情"} · 卡号 ${card.card_id}`} onClick={onToggle}>
        {open ? <>收起详情 <ChevronUp aria-hidden="true" /></> : <>展开详情 <ChevronDown aria-hidden="true" /></>}
      </Button>
    </div>
    <div id={detailId} className="boss-store-card-detail" hidden={!open}>
      {open && <StoreCardDetails cardId={card.card_id} />}
    </div>
  </li>
}

export function WalletStoreCards() {
  const [selected, setSelected] = useState<number | null>(null)
  const load = useLoad(async () => {
    const cards = await api.get<StoreCard[]>(cardsPath)
    if (!Array.isArray(cards) || cards.some(card => !Number.isSafeInteger(card?.card_id) || card.card_id <= 0)) {
      throw new Error("暂时无法核对店存卡列表，请重试。")
    }
    return cards
  })
  const cards = load.error ? null : load.data

  return <Panel title="我的店存卡" className="boss-store-cards">
    <State {...load} data={cards} compact empty={cards?.length === 0}
      emptyTitle="暂无店存卡" emptyDescription="这里会显示你在本店已购买的店存卡。">
      {cards && <ul className="boss-store-card-list">
        {cards.map(card => <StoreCardRow key={card.card_id} card={card} open={selected === card.card_id}
          onToggle={() => setSelected(value => value === card.card_id ? null : card.card_id)} />)}
      </ul>}
    </State>
  </Panel>
}
