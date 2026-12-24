import { accountCycle, feedGiftScope, publicationPath, readPendingGift, type Publication } from "./provider-feed"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT, coinText, coinUnit, useCurrentStore, useSession, type CoinUnitsPerCoin } from "@pilot/shared"
import { h5OrderGateBlocks } from "./h5-module"
import { formatProviderName, ProviderName } from "./provider-name"
import { useState } from "react"
import { Link } from "react-router"
import { Button } from "@pilot/shared/ui/button"
import {
  Check,
  Crown,
  Gift,
  Heart,
  Minus,
  Plus,
  UsersRound,
} from "lucide-react"
import { Badge } from "@pilot/shared/ui/badge"
import { Input } from "@pilot/shared/ui/input"
import { Label } from "@pilot/shared/ui"
import {
  api,
  Choice,
  SearchField,
  Explanation,
  Image,
  Info,
  money,
  Panel,
  Pending,
  queryUrl,
  readIntent,
  requestId,
  rows,
  State,
  storeIntent,
  submitIntent,
  BackLink,
  Title,
  useAction,
  useConfirm,
  useLoad,
  useQuery,
  type Intent,
  type Row,
} from "./ui"

const feedGiftRoute = /^\/club\/provider-feed\/publications\/([1-9]\d*)\/gifts\/$/
const orderGiftRoute = /^\/orders\/orders\/([1-9]\d*)\/tip\/$/
const directGiftPath = "/orders/gifts/send/"
const giftRequestId = /^[a-zA-Z0-9_-]{8,64}$/

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function positiveId(value: unknown): number | null {
  if (typeof value === "number")
    return Number.isSafeInteger(value) && value > 0 ? value : null
  if (typeof value === "string" && /^[1-9]\d*$/.test(value)) {
    const id = Number(value)
    return Number.isSafeInteger(id) && id > 0 ? id : null
  }
  return null
}

function positiveInt(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
    ? value
    : null
}

function expectedAmount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null
}

function expectedUnits(intent: Intent): CoinUnitsPerCoin | null {
  const value = Object.hasOwn(intent.payload, "coin_units_per_coin")
    ? intent.payload.coin_units_per_coin
    : intent.display?.coin_units_per_coin
  if (value === undefined) return COIN_UNIT
  return value === COIN_UNIT || value === HUNDREDTH_COIN_UNIT ? value : null
}

function intentAmount(intent: Intent): number | null {
  return expectedAmount(intent.payload.expected_amount)
}

function intentRecipient(intent: Intent): number | null {
  return feedGiftRoute.test(intent.path)
    ? positiveId(intent.display?.provider_id) ?? positiveId(intent.payload.provider_id)
    : positiveId(intent.payload.provider_id) ?? positiveId(intent.display?.provider_id)
}

function validGiftIntent(intent: Intent | null): intent is Intent {
  if (!intent || intent.blocked) return false
  if (typeof intent.id !== "string" || !giftRequestId.test(intent.id)) return false
  if (typeof intent.path !== "string") return false
  const feed = feedGiftRoute.test(intent.path)
  const order = orderGiftRoute.test(intent.path)
  if (!feed && !order && intent.path !== directGiftPath) return false
  if (!isRecord(intent.payload) || Object.hasOwn(intent.payload, "client_request_id")) return false
  if (intentAmount(intent) === null || expectedUnits(intent) === null) return false
  if (intentRecipient(intent) === null) return false
  if (Object.hasOwn(intent.payload, "naming_title") && typeof intent.payload.naming_title !== "string") return false
  if (feed) {
    if (positiveInt(intent.payload.published_version) === null) return false
    if (positiveId(intent.payload.gift_service_id) === null) return false
    if (positiveInt(intent.payload.quantity) === null) return false
  } else {
    if (positiveId(intent.payload.provider_id) === null) return false
    if (Object.hasOwn(intent.payload, "items")) {
      if (!Array.isArray(intent.payload.items) || !intent.payload.items.length || intent.payload.items.length > 30)
        return false
      const items: unknown[] = intent.payload.items
      for (const item of items) {
        if (
          !isRecord(item) ||
          positiveId(item.gift_service_id) === null ||
          positiveInt(item.quantity) === null
        )
          return false
      }
    } else {
      if (positiveId(intent.payload.gift_service_id) === null) return false
      if (Object.hasOwn(intent.payload, "quantity") && positiveInt(intent.payload.quantity) === null)
        return false
    }
  }
  return true
}

function giftIntentScopes(cycle?: number) {
  return cycle ? [`gift:${cycle}`, "gift"] : ["gift"]
}

function resolveGiftScope(original: Intent, cycle?: number) {
  if (feedGiftRoute.test(original.path)) {
    const feed = feedGiftScope(cycle)
    if (feed && readIntent(feed)?.id === original.id) return feed
    if (readIntent("gift")?.id === original.id) return "gift"
    return feed
  }
  const current = cycle ? `gift:${cycle}` : "gift"
  if (readIntent(current)?.id === original.id) return current
  if (cycle && readIntent("gift")?.id === original.id) return "gift"
  return current
}

function clearGiftIntent(original: Intent, fromPublication: boolean, cycle?: number) {
  const scopes = fromPublication
    ? [...(feedGiftScope(cycle) ? [feedGiftScope(cycle)] : []), ...giftIntentScopes(cycle)]
    : giftIntentScopes(cycle)
  for (const scope of scopes) {
    if (readIntent(scope)?.id === original.id) storeIntent(scope, null)
  }
}

function receiptMatchesRecipient(intent: Intent, value: Record<string, unknown>) {
  const recipient = intentRecipient(intent)
  if (recipient === null) return false
  if (!isRecord(value.provider) || positiveId(value.provider.account_id) !== recipient) return false
  if (!Array.isArray(value.participants)) return false
  const participants: unknown[] = value.participants
  return participants.every(
    (participant) => isRecord(participant) && positiveId(participant.id) === recipient,
  )
}

function receiptPayment(value: Record<string, unknown>) {
  const payment = isRecord(value.gift_payment) ? value.gift_payment : null
  return {
    amount: payment ? payment.amount : value.amount,
    units: payment ? payment.coin_units_per_coin : value.coin_units_per_coin ?? COIN_UNIT,
  }
}

function matchesGiftOrderReceipt(
  intent: Intent,
  value: Record<string, unknown>,
  sourceOrder: number | null,
) {
  if (positiveId(value.id) === null) return false
  if (value.source_publication != null) return false
  if (sourceOrder === null) {
    if (value.source_order != null) return false
  } else if (positiveId(value.source_order) !== sourceOrder) {
    return false
  }
  return receiptMatchesRecipient(intent, value)
}

function matchesGiftReceipt(intent: Intent, value: Record<string, unknown>): value is Row {
  if (!validGiftIntent(intent)) return false
  const amount = intentAmount(intent)
  const units = expectedUnits(intent)
  if (amount === null || units === null) return false
  const feed = feedGiftRoute.exec(intent.path)
  const order = orderGiftRoute.exec(intent.path)
  if (feed) {
    const publication = value.source_publication
    if (!isRecord(publication)) return false
    if (positiveId(publication.id) !== Number(feed[1])) return false
    if (publication.published_version !== intent.payload.published_version) return false
    if (value.source_order != null) return false
    const payment = value.gift_payment
    if (!isRecord(payment)) return false
    if (payment.amount !== amount || payment.coin_units_per_coin !== units) return false
    if (positiveId(value.id) === null) return false
    return receiptMatchesRecipient(intent, value)
  }
  if (value.source_publication != null) return false
  const sourceOrder = order ? Number(order[1]) : null
  if (Array.isArray(value.orders)) {
    const orders: unknown[] = value.orders
    if (!orders.length) return false
    if (!orders.every(
      (item) => isRecord(item) && matchesGiftOrderReceipt(intent, item, sourceOrder),
    ))
      return false
  } else if (!matchesGiftOrderReceipt(intent, value, sourceOrder)) {
    return false
  }
  const payment = receiptPayment(value)
  if (payment.amount !== amount || payment.units !== units) return false
  return true
}

export function feedGiftReceiptScope(cycle: number, orderId: string | number) {
  return `feed-gift-receipt:${cycle}:${orderId}`
}

export function GiftsPage() {
  const store = useCurrentStore()
  const session = useSession("boss")
  const cycle = accountCycle(session.token)
  const rawReceiptOrder = useQuery().get("receipt_order")
  const receiptOrder = rawReceiptOrder && /^[1-9]\d*$/.test(rawReceiptOrder) ? rawReceiptOrder : null
  const blocked = h5OrderGateBlocks(store)
  return <GiftCheckout key={JSON.stringify([store.slug, session.user?.id, cycle, receiptOrder, blocked])}
    cycle={cycle} receiptOrder={receiptOrder} />
}

function GiftCheckout({ cycle, receiptOrder }: { cycle?: number; receiptOrder: string | null }) {
  const receiptOnly = receiptOrder !== null
  const store = useCurrentStore()
  const blocked = h5OrderGateBlocks(store)
  const feedScope = feedGiftScope(cycle)
  function pendingGift() {
    return readPendingGift(cycle)
  }
  const query = useQuery(),
    orderId = query.get("order_id"),
    providerId = query.get("provider_id"),
    [search, setSearch] = useState(""),
    [keyword, setKeyword] = useState(""),
    [category, setCategory] = useState(""),
    [recipientId, setRecipientId] = useState(providerId || ""),
    [basket, setBasket] = useState<Record<number, number>>({}),
    [naming, setNaming] = useState(""),
    [receipt, setReceipt] = useState<Row | null>(null),
    [intent, setIntent] = useState<Intent | null>(() => receiptOnly ? null : pendingGift()),
    [lookupError, setLookupError] = useState(""),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const savedReceipt = cycle && receiptOrder ? readIntent(feedGiftReceiptScope(cycle, receiptOrder)) : null
  const lookupReceipt = savedReceipt && validGiftIntent(savedReceipt) && feedGiftRoute.test(savedReceipt.path)
    ? savedReceipt
    : null
  const publicationId = query.get("publication_id")
  const publishedVersion = query.get("published_version")
  const sourcePath = publicationId && /^[1-9]\d*$/.test(publicationId) ? publicationPath(publicationId) : ""
  async function checkPublication() {
    if (!sourcePath) throw new Error("动态编号无效")
    const source = await api.get<Publication>(sourcePath)
    const version = Number(publishedVersion)
    if (!Number.isSafeInteger(version) || version <= 0 || source.published_version !== version || String(source.author.id) !== providerId)
      throw new Error("原动态版本或收礼陪玩已变化，请返回动态重新确认")
  }
  const contextPath = queryUrl(
    "/orders/gifts/context/",
    orderId
      ? { order_id: orderId }
      : providerId
        ? { provider_id: providerId }
        : { browse: 1, search: keyword }
  )
  const load = useLoad(async () => {
    if (blocked || receiptOnly) return null
    if (publicationId !== null) await checkPublication()
    return api.get<Row>(contextPath)
  }, [contextPath, publicationId, publishedVersion, receiptOrder, blocked]),
    context = load.data
  const gifts = rows(context?.gifts),
    visibleGifts = gifts.filter(
      (item) =>
        !category || (item.service_category_name || "常规礼物") === category
    ),
    recipients = rows(context?.recipients),
    selected = gifts
      .filter((item) => Number(basket[item.id]) > 0)
      .map<Row>((item) => ({ ...item, quantity: basket[item.id] })),
    total = selected.reduce((sum, item) => sum + item.price * item.quantity, 0),
    count = selected.reduce((sum, item) => sum + item.quantity, 0),
    namingDays = selected.reduce(
      (sum, item) => sum + Number(item.gift_naming_days || 0) * item.quantity,
      0
    ),
    recipient =
      recipients.find((item) => String(item.id) === recipientId) ||
      ((orderId || providerId) && recipients.length === 1
        ? recipients[0]
        : null)
  const units = context?.coin_units_per_coin ?? COIN_UNIT
  const recognizedUnits = units === COIN_UNIT || units === HUNDREDTH_COIN_UNIT
  const debit = recognizedUnits && Number.isSafeInteger(total) ? total : null
  const balanceKnown = recognizedUnits && Number.isSafeInteger(context?.prepaid_balance)
  function refreshIntent() {
    setIntent(pendingGift())
  }
  function rememberReceipt(original: Intent, result: Row) {
    if (cycle && positiveId(result.id) !== null && feedGiftRoute.test(original.path))
      storeIntent(feedGiftReceiptScope(cycle, result.id), original)
  }
  function change(id: number, amount: number) {
    setBasket((values) => ({
      ...values,
      [id]: Math.max(0, Math.min(Number(context?.max_quantity || 1), amount)),
    }))
  }
  async function send(original: Intent) {
    if (blocked) throw new Error("自主下单暂未开放，仅可核对原赠礼结果")
    if (!validGiftIntent(original)) throw new Error("原赠送凭证无法核对，请返回订单或联系客服核对")
    const fromPublication = feedGiftRoute.test(original.path)
    const scope = resolveGiftScope(original, cycle)
    if (!scope) throw new Error("请重新登录后从动态赠礼")
    try {
      const result = await submitIntent(scope, original, data => {
        if (!matchesGiftReceipt(original, data)) return false
        rememberReceipt(original, data)
        return true
      })
      setReceipt(result)
      setBasket({})
      setNaming("")
      load.reload()
    } catch (error) {
      if ((error as {errorCode?: string})?.errorCode === "WALLET_UNIT_CHANGED") {
        clearGiftIntent(original, fromPublication, cycle)
        load.reload()
      }
      throw error
    } finally {
      refreshIntent()
    }
  }
  async function lookup(original: Intent) {
    if (!validGiftIntent(original))
      throw new Error("原赠送凭证无法核对，请返回订单或联系客服核对")
    const fromPublication = feedGiftRoute.test(original.path)
    if (fromPublication && !feedScope) throw new Error("请重新登录后核对原动态赠礼")
    if (receiptOnly && !fromPublication) throw new Error("原动态赠礼凭证无法核对，请返回订单核对")
    const result = await api.post<unknown>(fromPublication ? original.path + "receipt/" : "/orders/gifts/receipt/", {
      ...(!fromPublication ? { path: original.path } : {}),
      payload: original.payload,
      client_request_id: original.id,
    })
    const envelope = isRecord(result) ? result : null
    const fundResult = envelope && isRecord(envelope.fundResult) ? envelope.fundResult : null
    const data = fundResult && isRecord(fundResult.data) ? fundResult.data : null
    const errorMessage = receiptOnly ? "暂未查到本单的确定回执，请返回订单核对" :
      blocked ? "暂未查到确定结果，请保留凭证并联系客服核对" :
        "暂未查到确定结果，请保留凭证，稍后重试原请求或联系客服核对"
    if (envelope?.status !== "COMMITTED" || fundResult?.code !== 0 || !data)
      throw new Error(errorMessage)
    if (receiptOnly && String(data.id) !== receiptOrder)
      throw new Error("赠礼回执与本单编号不匹配，请返回订单核对")
    if (!matchesGiftReceipt(original, data)) throw new Error(errorMessage)
    if (receiptOnly) {
      setReceipt(data)
      return
    }

    rememberReceipt(original, data)
    clearGiftIntent(original, fromPublication, cycle)
    setReceipt(data)
    refreshIntent()
    if (!blocked) load.reload()
  }
  async function lookupOnly(original: Intent) {
    setLookupError("")
    try {
      await lookup(original)
    } catch (error) {
      setLookupError(error instanceof Error ? error.message : "核对失败，请稍后重试")
      throw error
    }
  }
  async function prepare() {
    if (blocked) throw new Error("自主下单暂未开放，仅可核对原赠礼结果")
    if (!context || !recipient || !selected.length)
      throw new Error("请选择收礼陪玩与礼物")
    if (pendingGift()) {
      refreshIntent()
      throw new Error("请先核对上次赠送")
    }
    if (publicationId !== null && selected.length !== 1) throw new Error("每次动态赠礼请选择一款礼物")
    if (selected.length > 30) throw new Error("一次最多选择 30 款礼物")
    if (namingDays && !naming.trim()) throw new Error("请填写想展示的冠名")
    if (!context.wallet_active || !balanceKnown || debit === null || debit > context.prepaid_balance)
      throw new Error("本金余额不足或暂不可用，礼物只能使用本金支付")
    if (publicationId !== null) {
      if (!feedScope) throw new Error("请重新登录后从动态赠礼")
      await checkPublication()
    }
    const current = await api.get<Row>(contextPath),
      currentRecipient = rows(current.recipients).find(
        (item) => item.id === recipient.id
      )
    if (!currentRecipient)
      throw new Error("收礼陪玩状态已变化，请刷新后重新选择")
    if ((current.coin_units_per_coin ?? COIN_UNIT) !== units) {
      load.reload()
      throw new Error("钱包记账单位已变化，请刷新后重新确认")
    }
    if (!current.wallet_active || !Number.isSafeInteger(current.prepaid_balance) || current.prepaid_balance < debit)
      throw new Error("本金余额不足或暂不可用，请联系客服核对")
    if (
      selected.some((item) => {
        const fresh = rows(current.gifts).find((row) => row.id === item.id)
        return (
          !fresh ||
          fresh.price !== item.price ||
          fresh.gift_naming_days !== item.gift_naming_days
        )
      })
    ) {
      load.reload()
      throw new Error("礼物信息已更新，请重新核对后再赠送")
    }
    const regularPayload = {
      items: selected.map((item) => ({
        gift_service_id: item.id,
        quantity: item.quantity,
      })),
      provider_id: recipient.id,
      expected_amount: debit,
      ...(units === HUNDREDTH_COIN_UNIT ? { coin_units_per_coin: units } : {}),
      naming_title: naming.trim(),
    }
    confirm({
      title: "确认赠送礼物",
      description: (
        <>
          <p>
            送给 <ProviderName value={recipient.nickname} />：
            {selected
              .map((item) => `${item.name} × ${item.quantity}`)
              .join("、")}
            。
          </p>
          <p>
            共 {count} 件，将从本金余额扣除 {money(total, units)} {coinText(" 浪花。")}
          </p>
          {namingDays > 0 && (
            <p>
              冠名「{naming.trim()}」 · {namingDays}{" "}
              天，最终有效时间以赠送结果为准。
            </p>
          )}
        </>
      ),
      confirm: "确认赠送",
      action: async () => {
        if (pendingGift()) throw new Error("请先核对上次赠送")
        const original = {
          id: requestId("gift"),
          path: sourcePath ? sourcePath + "gifts/" : orderId
            ? `/orders/orders/${orderId}/tip/`
            : "/orders/gifts/send/",
          display: {
            name: `赠送给 ${formatProviderName(recipient.nickname, store.provider_name_prefix)}`,
            provider_id: recipient.id,
            details: selected
              .map((item) => `${item.name} × ${item.quantity}`)
              .join("、"),
            amount: total,
            coin_units_per_coin: units,
          },
          payload: sourcePath ? {
            published_version: Number(publishedVersion),
            gift_service_id: selected[0]?.id,
            quantity: selected[0]?.quantity,
            expected_amount: debit,
            coin_units_per_coin: units,
            naming_title: naming.trim(),
          } : regularPayload,
        }
        const scope = sourcePath ? feedScope : (cycle ? `gift:${cycle}` : "gift")
        if (!scope) throw new Error("请重新登录后从动态赠礼")
        storeIntent(scope, original)
        setIntent(original)
        await send(original)
      },
    })
  }
  const categories = [
    "",
    ...new Set(gifts.map((item) => item.service_category_name || "常规礼物")),
  ]
  const draftLocked = busy || !!intent || load.loading || !!load.error
  const canSend =
    !draftLocked &&
    !!recipient &&
    (publicationId === null || selected.length === 1) &&
    selected.length > 0 &&
    context?.wallet_active &&
    balanceKnown && debit !== null && debit <= context.prepaid_balance &&
    !(namingDays > 0 && !naming.trim())
  const recoveryAmount = intent ? intentAmount(intent) : null
  const recoveryUnits = intent ? expectedUnits(intent) : null
  const recoveryReady = intent ? validGiftIntent(intent) : false
  if (blocked && !receiptOnly && !intent && !receipt) return null
  return (
    <div className="boss-gifts-page">
      <BackLink to={receiptOrder || orderId ? "/order-detail?id=" + (receiptOrder || orderId) : "/mine"}>
        {receiptOrder || orderId ? "返回订单" : "个人中心"}
      </BackLink>
      <Title
        title={receiptOnly ? "动态赠礼回执" : blocked ? "核对原赠礼" : "把心意，送给 TA"}
        description={receiptOnly ? "核对原动态赠礼回执。" : blocked ? "仅核对已提交的原赠礼结果。" : "挑选常规好礼、节日限定或专属冠名。"}
        action={
          <Button asChild variant="outline">
            <Link to="/orders?type=gift">查看礼物单</Link>
          </Button>
        }
      />
      {!receiptOnly && !blocked && <Pending
        busy={busy}
        intent={intent}
        retry={() => {
          if (intent) void run(() => send(intent), "").catch(() => {})
        }}
        resolve={() => { if (intent) void run(() => lookup(intent), "").catch(() => {}) }}
        usesOrderRecords
      />}
      {receiptOnly && !receipt && (lookupReceipt ? (
        <>
          <Button variant="outline" disabled={busy}
            onClick={() => void run(() => lookupOnly(lookupReceipt), "").catch(() => {})}>{busy ? "正在核对…" : "查询原动态赠礼回执"}</Button>
          {lookupError && <p className="boss-gift-error" role="alert">{lookupError}</p>}
        </>
      ) : <p>此设备没有本单的动态赠礼凭证，可返回订单查看付款记录。</p>)}
      {blocked && !receiptOnly && !receipt && intent && (
        <Panel className="boss-gift-recovery" title="原赠礼结果待核对">
          {recoveryReady ? <>
            {intent.display?.name && <p>原申请：{String(intent.display.name)}</p>}
            {intent.display?.details && <p>{String(intent.display.details)}</p>}
            {recoveryAmount !== null && (
              <p>原应付：{money(recoveryAmount, recoveryUnits ?? COIN_UNIT)} {coinText(" 浪花")}</p>
            )}
            <p>仅核对已提交的原请求，不会发起新的赠礼。</p>
            <div className="boss-actions">
              <Button variant="outline" disabled={busy}
                onClick={() => void run(() => lookupOnly(intent), "").catch(() => {})}>
                {busy ? "正在核对…" : "核对原请求"}
              </Button>
              <Button asChild variant="ghost"><Link to="/orders?type=gift">查看礼物单</Link></Button>
              <Button asChild variant="ghost"><Link to="/support">联系客服</Link></Button>
            </div>
            {lookupError && <p className="boss-gift-error" role="alert">{lookupError}</p>}
          </> : <>
            <p role="alert">原赠礼凭证不完整或暂不可读取，请先查看订单记录或联系客服核对。</p>
            <div className="boss-actions">
              <Button asChild variant="ghost"><Link to="/orders?type=gift">查看礼物单</Link></Button>
              <Button asChild variant="ghost"><Link to="/support">联系客服</Link></Button>
            </div>
          </>}
        </Panel>
      )}
      {receipt && (
        <Panel className="boss-gift-receipt">
          <span className="boss-gift-receipt-icon">
            <Check size={28} />
          </span>
          <h2>心意已送达</h2>
          <p className="boss-gift-receipt-amount">
            {money(receipt.gift_payment?.amount ?? receipt.amount, receipt.gift_payment?.coin_units_per_coin ?? receipt.coin_units_per_coin)}
            <small>{coinUnit()}</small>
          </p>
          {receipt.quantity != null && (
            <p className="boss-muted">共 {receipt.quantity} 件心意</p>
          )}
          <Info
            entries={[
              [
                "订单",
                receipt.order_no ||
                  (Array.isArray(receipt.orders)
                    ? `已生成 ${receipt.orders.length} 笔礼物单`
                    : ""),
              ],
              [
                "来源动态",
                receipt.source_publication
                  ? `#${receipt.source_publication.id} · 版本 ${receipt.source_publication.published_version}`
                  : undefined,
              ],
              [
                "冠名时长",
                receipt.naming_days ? receipt.naming_days + " 天" : undefined,
              ],
            ]}
          />
          <div className="boss-actions" style={{ marginTop: 16 }}>
            {receipt.id ? (
              <Button asChild>
                <Link to={"/order-detail?id=" + receipt.id}>查看礼物单</Link>
              </Button>
            ) : (
              <Button asChild>
                <Link to="/orders?type=gift">查看礼物单</Link>
              </Button>
            )}
            <Button asChild variant="outline">
              <Link to="/points?tab=claims">查看赠礼权益</Link>
            </Button>
            {!receiptOnly && !blocked && <Button variant="ghost" onClick={() => setReceipt(null)}>
              继续挑选
            </Button>}
          </div>
        </Panel>
      )}
      {!receipt && !receiptOnly && !blocked && (
        <State {...load}>
          {context && (
            <>
              <div className="boss-gifts-layout boss-gifts-source-layout">
                <section
                  className="boss-gift-recipient-card"
                  aria-labelledby="gift-recipient-heading"
                >
                  <header>
                    <h2 id="gift-recipient-heading">
                      <UsersRound size={16} />
                      收礼陪玩
                    </h2>
                    <span>这份心意，送给谁</span>
                  </header>
                  <div className="boss-gift-recipient-row">
                    {!orderId && !providerId && (
                      <form
                        className="boss-gift-recipient-search"
                        onSubmit={(event) => {
                          event.preventDefault()
                          if (!draftLocked) setKeyword(search)
                        }}
                      >
                        <fieldset
                          disabled={draftLocked}
                          className="boss-gift-recipient-search-fields"
                        >
                          <SearchField
                            value={search}
                            onChange={setSearch}
                            placeholder="搜索陪玩昵称"
                            label="搜索收礼陪玩昵称"
                          />
                          <Button
                            type="submit"
                            variant="outline"
                            disabled={draftLocked}
                          >
                            搜索
                          </Button>
                        </fieldset>
                      </form>
                    )}
                    <div className="boss-gift-recipient-choice">
                      {recipients.length ? (
                        <Choice
                          label="收礼陪玩"
                          value={recipient?.id || recipientId}
                          onChange={setRecipientId}
                          disabled={draftLocked}
                          options={[
                            { value: "", label: "请选择收礼陪玩" },
                            ...recipients.map((item) => ({
                              value: item.id,
                              label: formatProviderName(item.nickname, store.provider_name_prefix),
                            })),
                          ]}
                        />
                      ) : (
                        <div className="boss-gift-recipient-empty">
                          {keyword
                            ? "没有找到该昵称的陪玩，请更换关键词。"
                            : "暂无可收礼的陪玩，请稍后刷新查看。"}
                        </div>
                      )}
                    </div>
                  </div>
                  {context.source_order && (
                    <p className="boss-gift-source-order">
                      来自服务订单 {context.source_order.order_no}
                    </p>
                  )}
                </section>
                <section
                  className="boss-gift-catalog"
                  aria-labelledby="gift-catalog-heading"
                >
                  <header className="boss-gift-catalog-heading">
                    <div>
                      <h2 id="gift-catalog-heading">挑选心意</h2>
                      <p>{sourcePath ? "一次选择一款礼物" : "可跨款多选"}，每款最多 {context.max_quantity} 件</p>
                    </div>
                    <Badge variant="secondary">{count} 件已选</Badge>
                  </header>
                  <nav className="boss-gift-filterbar" aria-label="礼物分类">
                    <div
                      style={
                        {
                          "--gift-filter-columns": categories.length,
                        } as React.CSSProperties
                      }
                    >
                      {categories.map((value) => (
                        <button
                          type="button"
                          key={value || "all"}
                          title={value || "全部"}
                          aria-pressed={category === value}
                          onClick={() => setCategory(value)}
                        >
                          <span>{value || "全部"}</span>
                        </button>
                      ))}
                    </div>
                  </nav>
                  <State
                    compact
                    empty={!visibleGifts.length}
                    loading={load.loading}
                    emptyTitle={
                      category ? "当前分类暂无礼物" : "礼物正在准备中"
                    }
                    emptyDescription={
                      category
                        ? "可以切换其他分类，继续挑选心意。"
                        : "上架后即可挑选并赠送，当前不会产生消费。"
                    }
                    emptyAction={
                      category ? (
                        <Button
                          variant="outline"
                          onClick={() => setCategory("")}
                        >
                          查看全部礼物
                        </Button>
                      ) : undefined
                    }
                  >
                    <div
                      className="boss-gift-source-grid"
                      aria-label="礼物列表"
                    >
                      {visibleGifts.map((item) => {
                        const Icon =
                          item.gift_naming_days > 0
                            ? Crown
                            : item.gift_festival
                              ? Gift
                              : Heart
                        const addLocked =
                          draftLocked ||
                          (basket[item.id] || 0) >= context.max_quantity ||
                          (!basket[item.id] && selected.length >= (sourcePath ? 1 : 30))
                        return (
                          <article
                            className={
                              "boss-gift-tile" +
                              (basket[item.id] ? " selected" : "")
                            }
                            key={item.id}
                          >
                            <button
                              type="button"
                              className="boss-gift-tile-main"
                              disabled={addLocked}
                              onClick={() =>
                                change(item.id, (basket[item.id] || 0) + 1)
                              }
                              aria-label={"添加" + item.name}
                            >
                              <span className="boss-gift-art">
                                {item.cover_url ? (
                                  <Image
                                    src={item.cover_url}
                                    alt={item.name}
                                    className="boss-gift-image"
                                  />
                                ) : (
                                  <Icon size={28} aria-hidden="true" />
                                )}
                              </span>
                              {item.gift_festival && (
                                <span className="boss-gift-festival">
                                  {item.gift_festival}
                                </span>
                              )}
                              <h3>{item.name}</h3>
                              <span className="boss-price">
                                {money(item.price, units)}
                                <small>{coinUnit()}</small>
                              </span>
                              <p>
                                {item.gift_naming_days > 0
                                  ? `冠名 ${item.gift_naming_days} 天 / 件`
                                  : "送一份欣赏与心意"}
                              </p>
                            </button>
                            <div className="boss-gift-quantity">
                              <Button
                                type="button"
                                variant="ghost"
                                size="icon"
                                aria-label={"减少" + item.name}
                                disabled={draftLocked || !basket[item.id]}
                                onClick={() =>
                                  change(item.id, (basket[item.id] || 0) - 1)
                                }
                              >
                                <Minus size={16} />
                              </Button>
                              <span aria-live="polite">
                                {basket[item.id] || 0}
                              </span>
                              <Button
                                type="button"
                                variant="ghost"
                                size="icon"
                                aria-label={"增加" + item.name}
                                disabled={addLocked}
                                onClick={() =>
                                  change(item.id, (basket[item.id] || 0) + 1)
                                }
                              >
                                <Plus size={16} />
                              </Button>
                            </div>
                          </article>
                        )
                      })}
                    </div>
                  </State>
                </section>
                <aside
                  className="boss-gift-source-aside"
                  aria-label="心意清单与赠礼说明"
                >
                  {count > 0 && (
                    <section
                      className="boss-gift-checklist"
                      aria-labelledby="gift-checklist-heading"
                    >
                      <header>
                        <h2 id="gift-checklist-heading">心意清单</h2>
                        <span>已选 {count} 件</span>
                      </header>
                      <div className="boss-gift-checklist-lines">
                        {selected.map((item) => (
                          <div key={item.id}>
                            <p>
                              {item.name}
                              <span>× {item.quantity}</span>
                            </p>
                            <strong>
                              {money(item.price * item.quantity, units)} {coinUnit()}
                            </strong>
                          </div>
                        ))}
                      </div>
                      {namingDays > 0 && (
                        <div className="boss-gift-naming">
                          <div>
                            <Label htmlFor="gift-naming">
                              <Crown size={16} />
                              专属冠名
                            </Label>
                            <span>累计 {namingDays} 天</span>
                          </div>
                          <Input
                            id="gift-naming"
                            aria-label="冠名内容"
                            value={naming}
                            onChange={(event) => setNaming(event.target.value)}
                            maxLength={30}
                            required
                            placeholder="例如 擅长王者荣耀，可开黑…"
                            disabled={draftLocked}
                          />
                          {!naming.trim() && (
                            <p className="boss-gift-warning" role="alert">
                              请填写想展示的冠名
                            </p>
                          )}
                          <p>
                            每件礼物的时长按数量累加，最终有效时间以赠送结果为准。
                          </p>
                        </div>
                      )}
                      <dl className="boss-gift-totals">
                        <div>
                          <dt>可用于赠礼的本金</dt>
                          <dd>
                            {balanceKnown ? `${money(context.prepaid_balance, units)} ${coinUnit()}` : "暂不可用"}
                          </dd>
                        </div>
                        <div>
                          <dt>合计</dt>
                          <dd>
                            {money(total, units)} {coinUnit()}
                          </dd>
                        </div>
                      </dl>
                      {!recipient && (
                        <p className="boss-gift-warning">请先选择收礼陪玩</p>
                      )}
                      {!context.wallet_active && (
                        <div className="boss-gift-error" role="alert">
                          <p>当前钱包不可用，请联系客服核对后再赠送。</p>
                          <Button asChild variant="outline">
                            <Link to="/support">联系客服</Link>
                          </Button>
                        </div>
                      )}
                      {!balanceKnown && (
                        <div className="boss-gift-error" role="alert"><p>本金余额暂不可用，请稍后重试或联系客服核对。</p></div>
                      )}
                      {balanceKnown && debit !== null && debit > context.prepaid_balance && (
                        <div className="boss-gift-error" role="alert">
                          <p>本金余额不足，礼物只能使用本金支付。已选礼物会保留。</p>
                          <Button asChild variant="ghost">
                            <Link to="/support?scene=recharge">
                              联系客服充值
                            </Link>
                          </Button>
                        </div>
                      )}
                    </section>
                  )}
                  {!count && !context.wallet_active && (
                    <div className="boss-gift-error" role="alert">
                      <p>当前钱包不可用，请联系客服核对后再赠送。</p>
                      <Button asChild variant="outline">
                        <Link to="/support">联系客服</Link>
                      </Button>
                    </div>
                  )}
                  <Explanation
                    title="赠礼与冠名说明"
                    returnLabel="返回礼物商城"
                  >
                    {sourcePath ? "动态赠礼每次可选一款。" : "礼物可跨款多选。"}数量上限、限量与价格以当前礼物信息为准。冠名天数随数量累计；确认赠送前请核对收礼陪玩、冠名内容与实际应付。赠送结果未明确时，请先查询原结果并核对礼物单和钱包，避免重复赠送。
                  </Explanation>
                </aside>
              </div>
              {visibleGifts.length > 0 && (
                <section className="boss-gift-dock" aria-label="赠礼结算栏">
                  <div>
                    <div className="boss-gift-dock-amount">
                      <p>已选 {count} 件 · 合计</p>
                      <strong>
                        {money(total, units)}
                        <small>{coinUnit()}</small>
                      </strong>
                    </div>
                    <Button
                      disabled={!canSend}
                      onClick={() => void run(prepare, "").catch(() => {})}
                    >
                      {busy ? "正在核对…" : intent ? "请先核对赠送" : "送给 TA"}
                    </Button>
                  </div>
                </section>
              )}
            </>
          )}
        </State>
      )}
      {dialog}
    </div>
  )
}
