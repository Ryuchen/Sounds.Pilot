import {
  ApiError,
  STORE_CARD_PERK_KIND_LABELS,
  STORE_CARD_PERK_STATUS_LABELS,
  apiErrorMessage,
  formatDateTime,
  parseStoreCardPerk,
  parseStoreCardPerkList,
  requestId,
  type StoreCardPerk,
} from "@pilot/shared"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { useRef, useState } from "react"
import { api, State, useLoad } from "./ui"
import {
  canClaimStoreCardPerkItem,
  parseStoreCardClaimQuantity,
  remainingClaimableQuantity,
  storeCardClaimSignature,
} from "./wallet-store-card-perk-rules"

export function StoreCardPerks({ cardId }: { cardId: number }) {
  const [quantities, setQuantities] = useState<Record<number, string>>({})
  const [busyId, setBusyId] = useState<number | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const requestIdsRef = useRef(new Map<string, string>())

  const load = useLoad(async () => {
    const rows = await api.get<unknown>(`/wallet/store-cards/${cardId}/perks/`)
    return parseStoreCardPerkList(rows)
  }, [cardId])

  const perks = load.error ? null : load.data

  const submitClaim = async (perk: StoreCardPerk) => {
    const parsed = parseStoreCardClaimQuantity(quantities[perk.id] ?? "1", perk)
    if (!parsed.ok) {
      setActionError(parsed.message)
      setNotice(null)
      return
    }
    const signature = storeCardClaimSignature(cardId, perk.id, parsed.value)
    const clientRequestId = requestIdsRef.current.get(signature) ?? requestId("perk-claim")
    requestIdsRef.current.set(signature, clientRequestId)
    setBusyId(perk.id)
    try {
      const response = await api.post<unknown>(`/wallet/store-cards/${cardId}/perks/${perk.id}/claim/`, {
        quantity: parsed.value,
        expected_version: perk.version,
        client_request_id: clientRequestId,
      })
      const updated = parseStoreCardPerk(response)
      requestIdsRef.current.delete(signature)
      load.setData((prev) => (prev ? prev.map((row) => (row.id === updated.id ? updated : row)) : prev))
      setActionError(null)
      setNotice(`「${updated.title}」申请已受理：已申请 ${updated.claimed_quantity} 份，累计核销 ${updated.redeemed_quantity} 份，请按门店安排使用。`)
    } catch (error) {
      setNotice(null)
      setActionError(apiErrorMessage(error))
      if (error instanceof ApiError && (error.status === 409 || error.status === 400)) load.reload()
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="boss-store-card-perks">
      <h4>卡面承诺权益</h4>
      {actionError && <p role="alert" className="boss-store-card-perk-error">{actionError}</p>}
      {notice && <p role="status" className="boss-store-card-perk-notice">{notice}</p>}
      <State {...load} data={perks} compact empty={perks?.length === 0}
        emptyTitle="暂无卡面承诺权益" emptyDescription="开卡时卡档未配置承诺权益，承诺权益不影响卡内本金。">
        {perks && (
          <ul className="boss-store-card-perk-list">
            {perks.map((perk) => {
              const canClaim = canClaimStoreCardPerkItem(perk)
              return (
                <li key={perk.id} className="boss-store-card-perk-item">
                  <div className="boss-store-card-perk-head">
                    <strong>{perk.title}</strong>
                    <Badge variant="outline">{STORE_CARD_PERK_STATUS_LABELS[perk.status] ?? perk.status}</Badge>
                  </div>
                  <p className="boss-store-card-perk-meta">
                    {STORE_CARD_PERK_KIND_LABELS[perk.kind]} · 共 {perk.total_quantity} 份 · 已申请 {perk.claimed_quantity} 份 · 已核销 {perk.redeemed_quantity} 份
                  </p>
                  <p className="boss-store-card-perk-meta">申请截止：{formatDateTime(perk.expires_at)}</p>
                  {canClaim && (
                    <div className="boss-store-card-perk-claim">
                      <label htmlFor={`perk-qty-${cardId}-${perk.id}`}>申请份数（剩余可申请 {remainingClaimableQuantity(perk)} 份）</label>
                      <div>
                        <input id={`perk-qty-${cardId}-${perk.id}`} type="number" min={1} max={remainingClaimableQuantity(perk)} step={1}
                          value={quantities[perk.id] ?? "1"} disabled={busyId !== null}
                          onChange={(event) => setQuantities((prev) => ({ ...prev, [perk.id]: event.target.value }))} />
                        <Button type="button" size="sm" disabled={busyId !== null} onClick={() => void submitClaim(perk)}>
                          {busyId === perk.id ? "提交中…" : "申请使用"}
                        </Button>
                      </div>
                    </div>
                  )}
                  {perk.status === "EXPIRED" && (
                    <p className="boss-store-card-perk-meta">已过申请期限，可联系门店客服按原因核实顺延；已申请份额仍可兑现。</p>
                  )}
                </li>
              )
            })}
          </ul>
        )}
      </State>
    </div>
  )
}
