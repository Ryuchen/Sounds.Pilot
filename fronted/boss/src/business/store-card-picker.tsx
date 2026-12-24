import { COIN_UNIT, coinUnit, formatMoney, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import { useId } from "react"
import { Button } from "@pilot/shared/ui/button"
import type {
  StoreCardData,
  StoreCardOption,
  StoreCardOrderCheck,
} from "./store-card-checkout"
import "./store-card-checkout.css"

function amountText(value: number | null) {
  return value == null ? "待核" : `${formatMoney(value, COIN_UNIT)} ${coinUnit()}`
}

function balanceText(value: number | null) {
  return value == null ? "待核" : `${formatMoney(value, HUNDREDTH_COIN_UNIT)} ${coinUnit()}`
}

export function StoreCardPicker({
  order,
  loading,
  error,
  cards,
  options,
  selectedCardId,
  cardReason,
  busy,
  onSelect,
  onReload,
}: {
  order: StoreCardOrderCheck
  loading: boolean
  error: string
  cards: StoreCardData[] | null
  options: StoreCardOption[]
  selectedCardId: number | null
  cardReason: string
  busy: boolean
  onSelect: (cardId: number | null) => void
  onReload: () => void
}) {
  const name = useId()
  const selected = selectedCardId == null
    ? null
    : options.find((option) => option.cardId === selectedCardId) ?? null
  const selectedActive = selectedCardId != null && order.eligible && !loading && !error &&
    selected?.eligible === true
  return (
    <fieldset className="boss-store-card-picker" disabled={busy}>
      <legend>店存卡付款</legend>
      <label className={`boss-store-card-option${selectedCardId == null ? " is-selected" : ""}`}>
        <input
          type="radio"
          name={name}
          value="wallet"
          checked={selectedCardId == null}
          disabled={busy}
          onChange={() => onSelect(null)}
        />
        <span className="boss-store-card-option-body">
          <strong>钱包余额（默认）</strong>
          <span className="boss-store-card-option-prices">不使用店存卡，按本次报价支付</span>
        </span>
      </label>
      {order.eligible && (
        <>
          {loading && !cards && <p role="status" className="boss-store-card-note">正在核验店存卡…</p>}
          {error && (
            <div role="alert" className="boss-store-card-error">
              <span>{error}</span>
              <Button type="button" variant="outline" size="sm" onClick={onReload}>
                重试
              </Button>
            </div>
          )}
          {cards && loading && (
            <p role="status" className="boss-store-card-note">正在更新店存卡信息…</p>
          )}
          {!error && !loading && !cards && (
            <p role="status" className="boss-store-card-note">正在核验店存卡…</p>
          )}
          {!error && cards && options.length === 0 && (
            <p className="boss-store-card-note">本店暂无可用店存卡。</p>
          )}
          {!error && options.length > 0 && (
            <div className="boss-store-card-options">
              {options.map((option) => {
                const reasonId = `${name}-card-${option.cardId}-reason`
                const checked = selectedCardId === option.cardId
                return (
                  <label
                    key={option.cardId}
                    className={`boss-store-card-option${checked ? " is-selected" : ""}${
                      option.eligible ? "" : " is-disabled"
                    }`}
                  >
                    <input
                      type="radio"
                      name={name}
                      value={String(option.cardId)}
                      checked={checked}
                      disabled={busy || loading || !option.eligible}
                      aria-describedby={option.eligible ? undefined : reasonId}
                      onChange={() => onSelect(option.cardId)}
                    />
                    <span className="boss-store-card-option-body">
                      <span className="boss-store-card-option-head">
                        <strong>卡号 {option.cardId}</strong>
                        <span>余额 {balanceText(option.balanceHundredths)}</span>
                      </span>
                      <span className="boss-store-card-option-prices">
                        预计卡价 {amountText(option.amount)} · 原价 {amountText(option.originalAmount)}
                      </span>
                      {!option.eligible && (
                        <small id={reasonId}>{option.reason}</small>
                      )}
                    </span>
                  </label>
                )
              })}
            </div>
          )}
        </>
      )}
      {!order.eligible && (
        <p role="alert" className="boss-store-card-alert">
          <span>当前不可使用店存卡：{order.reason}</span>
          {selectedCardId != null && (
            <Button type="button" variant="outline" size="sm" onClick={() => onSelect(null)}>
              改用钱包余额
            </Button>
          )}
        </p>
      )}
      {order.eligible && selectedCardId != null && !selectedActive && cardReason && (
        <p role="alert" className="boss-store-card-alert">
          <span>{loading ? cardReason : `所选店存卡当前不可用：${cardReason}`}</span>
          <Button type="button" variant="outline" size="sm" onClick={() => onSelect(null)}>
            改用钱包余额
          </Button>
        </p>
      )}
    </fieldset>
  )
}
