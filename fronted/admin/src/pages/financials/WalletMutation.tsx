import {
  COIN_UNIT,
  HUNDREDTH_COIN_UNIT,
  coinText,
  coinUnit,
  formatRmbFen,
  parseCoinAmount,
  parseRmbFen,
  type CoinUnitsPerCoin,
} from "@pilot/shared"
import { useEffect, useState } from "react"
import { toast } from "sonner"
import { Label } from "@pilot/shared/ui"
import { request, requestId, reviewedFundRequest } from "@/api/request"
import { PendingResult } from "@/components/PayrollFields"
import { MutationDialog, Status, type Row } from "@/components/business"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { amountToCoinNumber, amountToPilotCoin, pilotCoinToAmount } from "@/lib/format"
import { hasMoneyAmount } from "@/lib/payroll"
import { pendingReviews, storeReviewKey } from "@/lib/reviews"

export function WalletMutation({
  kind,
  locked = false,
  wallet,
  platformUnits,
  onClose,
  onSaved,
}: {
  kind: string
  locked?: boolean
  wallet?: Row
  platformUnits?: CoinUnitsPerCoin
  onClose: () => void
  onSaved: () => void
}) {
  const units: CoinUnitsPerCoin =
    (kind === "platform" ? platformUnits : wallet?.coin_units_per_coin) ?? COIN_UNIT
  const preciseAdjustment = kind === "adjust" && units === HUNDREDTH_COIN_UNIT
  const recoverable = kind === "adjust" || kind === "platform"
  const adjustmentPath = `/admin/wallets/${wallet?.id}/adjust/`
  const writePath = kind === "platform" ? "/admin/wallets/platform-topup/" : adjustmentPath
  const reviewKey = storeReviewKey(writePath)
  const [pendingWrite, setPendingWrite] = useState(() => {
    if (!recoverable) return null
    const review = pendingReviews().find((item) => item.key === reviewKey)
    const payload = review?.originalPayload
    if (
      !review?.requestId ||
      payload?.client_request_id !== review.requestId ||
      (payload.coin_units_per_coin !== COIN_UNIT &&
        payload.coin_units_per_coin !== HUNDREDTH_COIN_UNIT) ||
      !Number.isSafeInteger(payload.amount)
    )
      return null
    if (kind === "platform") {
      return Number(payload.amount) > 0 &&
        Number(payload.amount) % (payload.coin_units_per_coin / COIN_UNIT) === 0 &&
        typeof payload.reference === "string" &&
        payload.reference.trim().length > 0
        ? payload
        : null
    }
    return Number(payload.amount) !== 0 &&
      typeof payload.remark === "string" &&
      ["PREPAID", "GIFT", "COMPENSATION"].includes(String(payload.balance_kind))
      ? payload
      : null
  })
  const [amount, setAmount] = useState("")
  const pendingUnits =
    pendingWrite?.coin_units_per_coin === HUNDREDTH_COIN_UNIT ? HUNDREDTH_COIN_UNIT : COIN_UNIT
  const shownAmount = pendingWrite
    ? kind === "platform"
      ? formatRmbFen(Number(pendingWrite.amount) / (pendingUnits / COIN_UNIT))
      : String(Math.floor(amountToCoinNumber(Number(pendingWrite.amount), pendingUnits)))
    : amount
  const [balanceKind, setBalanceKind] = useState(() =>
    String(pendingWrite?.balance_kind ?? "PREPAID"),
  )
  const [gift, setGift] = useState("0")
  const [bonusQuote, setBonusQuote] = useState<{
    amount: number
    gift_amount: number
    version: string
    matches: Array<{ amount: number; count: number; gift_total: number }>
  } | null>(null)
  const [quoteError, setQuoteError] = useState("")
  const [reference, setReference] = useState(() => String(pendingWrite?.reference ?? ""))
  const [remark, setRemark] = useState(() => String(pendingWrite?.remark ?? ""))
  const [file, setFile] = useState<File | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [intent] = useState(() => requestId(kind))
  const unitsPerFen = units / COIN_UNIT
  const enteredAmount = parseRmbFen(amount) * unitsPerFen
  const hasValidAmount =
    Number.isSafeInteger(enteredAmount) &&
    enteredAmount > 0 &&
    enteredAmount <= 2147483647 * unitsPerFen
  const giftUnits = parseCoinAmount(gift, units)
  useEffect(() => {
    if (kind !== "recharge" || !hasValidAmount) return
    let active = true
    // 请求回来时再清空上一次试算，effect 本体不直接改状态。
    void Promise.resolve().then(() => {
      if (!active) return
      setBonusQuote(null)
      setQuoteError("")
      request<{
        amount: number
        gift_amount: number
        version: string
        coin_units_per_coin?: CoinUnitsPerCoin
        matches: Array<{ amount: number; count: number; gift_total: number }>
      }>({
        url: "/wallets/recharge-quote/",
        params: {
          amount: enteredAmount,
          ...(units === COIN_UNIT ? {} : { coin_units_per_coin: units }),
        },
      })
        .then((result) => {
          if (!active) return
          if ((result.data.coin_units_per_coin ?? COIN_UNIT) !== units) {
            setQuoteError("试算单位与钱包不一致，请重新打开充值窗口。")
            return
          }
          setBonusQuote(result.data)
          setGift(String(amountToCoinNumber(result.data.gift_amount, units)))
        })
        .catch(() => {
          if (active) setQuoteError("预存试算暂不可用，请检查后台版本和门店档位后重试。")
        })
    })
    return () => {
      active = false
    }
  }, [enteredAmount, hasValidAmount, kind, units])
  const currentQuote =
    hasValidAmount && bonusQuote?.amount === enteredAmount && hasMoneyAmount(bonusQuote.gift_amount)
      ? bonusQuote
      : null
  const title =
    kind === "recharge"
      ? "确认收款并充值"
      : kind === "adjust"
        ? "钱包调账"
        : "登记平台线下补入"
  const confirmationText =
    kind === "adjust"
      ? "已核对账户身份、变动金额和调账原因"
      : "已核对账户身份、金额、收款凭据与备注"
  return (
    <MutationDialog
      contentClassName="fin-dialog sm:max-w-2xl"
      title={title}
      readOnly={locked}
      description={
        wallet
          ? `${wallet.nickname || wallet.username} · ${wallet.username} · 编号 ${wallet.boss_no || "未记录"} · 钱包 #${wallet.id}`
          : "确认已经核实线下资金与凭据后登记。"
      }
      onClose={onClose}
      disabled={
        !pendingWrite &&
        (!confirmed ||
          unknown ||
          !amount ||
          (kind !== "adjust" && !reference.trim()) ||
          (kind === "platform" && !hasValidAmount) ||
          (kind === "recharge" && !file) ||
          (kind === "recharge" && !currentQuote) ||
          (kind === "adjust" && !remark.trim()))
      }
      submitText={
        pendingWrite ? (kind === "platform" ? "重试原补入" : "重试原调账") : "确认入账"
      }
      onSubmit={async () => {
        if (pendingWrite) {
          await reviewedFundRequest(writePath, pendingWrite, "resume")
          toast.success("已恢复原入账回执，请核对流水")
          onSaved()
          return
        }
        if (kind === "recharge") {
          if (!currentQuote || (giftUnits === 0 && !/^0(?:\.0{1,2})?$/.test(gift)) || !file)
            throw new Error(coinText("请检查实收金额、赠送浪花及凭证。"))
          const data = new FormData()
          data.append(
            wallet?.account_id ? "account_id" : "user_id",
            String(wallet?.account_id || wallet?.user),
          )
          data.append("amount", String(enteredAmount))
          data.append("gift_amount", String(giftUnits))
          data.append("bonus_version", currentQuote.version)
          if (units !== COIN_UNIT) data.append("coin_units_per_coin", String(units))
          data.append("remark", remark)
          data.append("trade_no", reference.trim())
          data.append("client_request_id", intent)
          data.append("proof_image", file)
          try {
            const response = await request<Row>({ url: "/wallets/recharge/", method: "POST", data })
            toast.success(
              response.data?.gift_approval_pending
                ? "本金已到账，赠送待门店管理员审批"
                : "已完成入账，请核对流水",
            )
          } catch (cause: any) {
            if (!cause.status || cause.status >= 500) setUnknown(true)
            throw cause
          }
        } else {
          const negative = amount.startsWith("-")
          const raw =
            kind === "platform"
              ? enteredAmount
              : preciseAdjustment
                ? parseCoinAmount(negative ? amount.slice(1) : amount, units) * (negative ? -1 : 1)
                : pilotCoinToAmount(amount)
          if (!Number.isSafeInteger(raw) || raw === 0 || (kind === "platform" && raw < 0))
            throw new Error(
              kind === "platform"
                ? "请输入精确到分的实收人民币金额。"
                : coinText(`请输入有效金额，浪花最多${preciseAdjustment ? "两" : "一"}位小数。`),
            )
          const data =
            kind === "platform"
              ? {
                  amount: raw,
                  reference: reference.trim(),
                  client_request_id: intent,
                  coin_units_per_coin: units,
                }
              : {
                  amount: raw,
                  balance_kind: balanceKind,
                  remark: remark.trim(),
                  client_request_id: intent,
                  coin_units_per_coin: units,
                }
          try {
            await reviewedFundRequest(writePath, data, recoverable ? "capture" : undefined)
          } catch (cause: any) {
            if (!cause.status || cause.status >= 500) {
              setUnknown(true)
              if (
                recoverable &&
                pendingReviews().some((item) => item.key === reviewKey && item.requestId === intent)
              )
                setPendingWrite(data)
            }
            throw cause
          }
        }
        if (kind !== "recharge") toast.success("已完成入账，请核对流水")
        onSaved()
      }}
    >
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="wallet-amount">
            {kind !== "adjust" ? "实收人民币（元）" : coinText("变动金额（浪花）")}
          </Label>
          <Input
            id="wallet-amount"
            type="number"
            step={kind !== "adjust" || preciseAdjustment ? ".01" : ".1"}
            disabled={!!pendingWrite}
            value={shownAmount}
            onChange={(event) => {
              setAmount(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        {kind === "adjust" && wallet?.user_role !== "PROVIDER" && (
          <div className="space-y-2">
            <Label htmlFor="wallet-balance-kind">正向入账资金类型</Label>
            <Select
              autoComplete="off"
              name="balance_kind"
              value={balanceKind}
              disabled={!!pendingWrite}
              onValueChange={(value) => {
                setBalanceKind(value)
                setConfirmed(false)
              }}
            >
              <SelectTrigger id="wallet-balance-kind" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="PREPAID">预存</SelectItem>
                <SelectItem value="GIFT">赠送</SelectItem>
                <SelectItem value="COMPENSATION">赔款</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}
        {kind === "recharge" && (
          <div className="space-y-2">
            <Label htmlFor="wallet-gift">{coinText("赠送浪花")}</Label>
            <Input
              id="wallet-gift"
              type="number"
              min="0"
              step={units === HUNDREDTH_COIN_UNIT ? ".01" : ".1"}
              value={gift}
              onChange={(event) => {
                setGift(event.target.value)
                setConfirmed(false)
              }}
            />
            <p className="text-xs text-muted-foreground">
              标准赠送按本店档位从高到低组合；修改后本金先到账，赠送待门店管理员审批。
            </p>
            {currentQuote && (
              <p className="text-xs text-muted-foreground">
                {currentQuote.matches.length
                  ? currentQuote.matches
                      .map((item) => `${amountToPilotCoin(item.amount, units)} × ${item.count}`)
                      .join(" + ")
                  : "未匹配充值档位"}
              </p>
            )}
            {quoteError && (
              <p role="alert" className="text-xs text-destructive">
                {quoteError}
              </p>
            )}
          </div>
        )}
        {kind !== "adjust" && (
          <div className="col-span-2 space-y-2">
            <Label htmlFor="wallet-reference">
              {kind === "platform" ? "线下凭据编号" : "收款流水号"}
            </Label>
            <Input
              id="wallet-reference"
              value={reference}
              disabled={!!pendingWrite}
              onChange={(event) => {
                setReference(event.target.value)
                setConfirmed(false)
              }}
              maxLength={64}
            />
          </div>
        )}
        {kind === "recharge" && (
          <div className="col-span-2 space-y-2">
            <Label htmlFor="recharge-proof">收款凭证</Label>
            <Input
              id="recharge-proof"
              type="file"
              accept="image/*"
              onChange={(event) => {
                setFile(event.target.files?.[0] || null)
                setConfirmed(false)
              }}
            />
          </div>
        )}
        <div className="col-span-2 space-y-2">
          <Label htmlFor="wallet-remark">
            {kind === "adjust" ? "调账原因（必填）" : "备注"}
          </Label>
          <Textarea
            id="wallet-remark"
            value={remark}
            onChange={(event) => {
              setRemark(event.target.value)
              setConfirmed(false)
            }}
            maxLength={255}
            disabled={!!pendingWrite}
          />
        </div>
      </div>
      {kind === "adjust" && (
        <p className="text-sm text-muted-foreground">
          正数按所选类型入账；负数按资金批次顺序冲减，不单独指定扣款类型。操作将记录经办人和原因。
        </p>
      )}
      {kind === "recharge" && (
        <p className="rounded-lg border bg-muted/40 p-4 text-sm">
          {currentQuote && giftUnits !== currentQuote.gift_amount ? "先到账本金：" : "预计到账："}
          {currentQuote ? (
            `${amountToPilotCoin(enteredAmount + (giftUnits === currentQuote.gift_amount ? currentQuote.gift_amount : 0), units)} ${coinUnit()}`
          ) : (
            <Status
              readState={quoteError ? "error" : hasValidAmount && !bonusQuote ? "loading" : "unread"}
            />
          )}{" "}
          {coinText("1 元 = 10 浪花。")}
        </p>
      )}
      <label className="flex items-start gap-2 text-sm">
        <Checkbox
          name={confirmationText}
          className="mt-1 shrink-0"
          checked={confirmed}
          disabled={!!pendingWrite}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        {confirmationText}
      </label>
      {(unknown || pendingWrite) && (
        <PendingResult>
          {pendingWrite
            ? "可按原金额和请求号重试，系统会核对原入账流水。"
            : "请核对钱包余额和资金流水，避免重复入账。"}
        </PendingResult>
      )}
    </MutationDialog>
  )
}
