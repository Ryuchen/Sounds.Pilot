import { coinUnit } from "@pilot/shared"
import { ChevronDown, ChevronUp } from "lucide-react"
import { useId, useState } from "react"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { api, Info, Panel, State, useLoad } from "./ui"
import {
  storeCardAmountRows,
  storeCardCashAmount,
  storeCardPaymentKind,
  storeCardStatus,
  storeCardTotalCash,
  type StoreCard,
  type StoreCardDetail,
} from "./wallet-store-card-rules"
import "./wallet-store-cards.css"
import { StoreCardPerks } from "./wallet-store-card-perks"

const cardsPath = "/wallet/store-cards/"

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
      <h4>开卡与续充实收（人民币）</h4>
      <Info entries={[["实收合计", storeCardTotalCash(detail.received_fen, detail.payment_verification_status)]]} />
      {detail.payments.length ? <ul className="boss-store-card-payments">
        {detail.payments.map((payment, index) => <li key={index}>
          <span>{storeCardPaymentKind(payment.kind)}</span><strong>{storeCardCashAmount(payment.received_fen)}</strong>
        </li>)}
      </ul> : <p>暂无可查证的购买或续充记录。</p>}
      <StoreCardPerks cardId={cardId} />
    </>}
  </State>
}

function StoreCardRow({ card, open, onToggle }: { card: StoreCard; open: boolean; onToggle: () => void }) {
  const detailId = useId()
  const unit = coinUnit()
  const amounts = storeCardAmountRows(card, unit)
  return <li className="boss-store-card">
    <div className="boss-store-card-heading">
      <h3>卡号 {card.card_id}</h3>
      <Badge variant="outline">{storeCardStatus(card.status)}</Badge>
    </div>
    <dl className="boss-store-card-amounts">
      {amounts.map(amount => <div key={amount.label}>
        <dt>{amount.label}</dt>
        <dd>{amount.value}</dd>
      </div>)}
    </dl>
    <div className="boss-store-card-actions">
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
