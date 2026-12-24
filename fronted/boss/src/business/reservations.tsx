import {
  ApiError,
  COIN_UNIT,
  HUNDREDTH_COIN_UNIT,
  coinText,
  coinUnit,
  createReservationRequest,
  discardReservationRequest,
  executeReservationRequest,
  getSession,
  getStoreSlug,
  legacyServiceUnitPrice,
  matchesReservationPayment,
  readReservationRequest,
  reservationRebookTarget,
  reservationRequestActionLabel,
  reservationRequestNotice,
  reservationRequestStorageKey,
  SAAS_CAPABILITIES,
  serviceFundingSelection,
  serviceQuoteUnits,
  useCurrentStore,
  type CoinUnitsPerCoin,
  type ReservationRequestIntent,
  type ReservationRequestSnapshot,
  type StoreInfo,
} from "@pilot/shared"
import { formatProviderName, ProviderName } from "./provider-name"
import { ReservationReplacementPanel } from "./reservation-replacement"
import { requiredAccountFields, validateAccountFields } from "./account-fields"
import { useLayoutEffect, useRef, useState } from "react"
import { Link, useNavigate } from "react-router"
import { toast } from "sonner"
import { CalendarClock, ChevronRight, Gamepad2, WalletCards, ShieldCheck, Check, Copy, CalendarCheck2 } from "lucide-react"
import { Button } from "@pilot/shared/ui/button"
import { Avatar, AvatarFallback } from "@pilot/shared/ui"
import { ArrowRight, Clock3, CheckCircle2, XCircle } from "lucide-react"
import {
  api,
  Choice,
  date,
  Field,
  Info,
  Image,
  LinkButton,
  label,
  money,
  Panel,
  queryUrl,
  readIntent,
  requestId,
  rows,
  State,
  StatusBadge,
  BackLink,
  storeIntent,
  Title,
  useAction,
  useConfirm,
  useExpiryReload,
  useLoad,
  useQuery,
  type Intent,
  type Row,
} from "./ui"

const reservationStatus = (value: string) =>
  value === "PENDING" ? "待陪玩确认" : label(value)

function samePaymentRequest(a: Intent | null, b: Intent | null) {
  return a?.id === b?.id && a?.path === b?.path &&
    a?.attempted === b?.attempted && JSON.stringify(a?.payload) === JSON.stringify(b?.payload)
}

// 报价及其资金选项：只对生成它的预约有效，切到别的预约时整体回落到空值。
type QuoteCache = {
  quote: Row | null
  units: CoinUnitsPerCoin | undefined
  loading: boolean
  enabled: boolean
  options: Row[]
  selection: string
}
const emptyQuoteCache: QuoteCache = { quote: null, units: undefined, loading: false, enabled: false, options: [], selection: "" }

async function postReservationPayment(original: Intent): Promise<Row> {
  try {
    return await api.post<Row>(original.path, { ...original.payload, client_request_id: original.id })
  } catch (error) {
    if (error instanceof ApiError && error.errorCode === "FUND_ALREADY_PROCESSED" && error.fundResult?.code === 0)
      return error.fundResult.data
    throw error
  }
}

const unavailableOrdering = "暂时无法核验本店预约权限"

function reservationOrderingIssue(store: StoreInfo) {
  const entitlement = store.boss_h5?.entitlement
  if (!store.boss_h5 && !store.capabilities?.includes(SAAS_CAPABILITIES.modules)) return ""
  if (entitlement?.can_create_order === true) return ""
  if (entitlement?.status === "EXPIRED") return "本店 H5 年度服务已到期"
  return entitlement ? "本店暂未开放自主预约" : unavailableOrdering
}

function refreshStoreOrdering() {
  window.dispatchEvent(new Event("pilot:store-updated"))
}

function useReservationOrdering(store: StoreInfo) {
  const [checked, setChecked] = useState<{ source: StoreInfo; issue: string }>()
  const issue = checked?.source === store ? checked.issue : reservationOrderingIssue(store)
  useExpiryReload([issue ? null : store.boss_h5?.entitlement?.ends_at], refreshStoreOrdering)

  async function checkBeforeSubmit() {
    let issue: string
    try {
      const current = await api.get<StoreInfo>("/stores/current/")
      issue = current.slug === store.slug && (!store.boss_h5 || current.boss_h5)
        ? reservationOrderingIssue(current)
        : unavailableOrdering
    } catch {
      issue = unavailableOrdering
    }
    setChecked({ source: store, issue })
    if (issue) throw new Error(issue)
  }

  function showDenial(error: unknown) {
    if (!(error instanceof ApiError)) return
    if (error.errorCode === "H5_ORDER_NOT_ALLOWED" || error.errorCode === "H5_ENTITLEMENT_UNAVAILABLE") {
      setChecked({ source: store, issue: error.message })
      refreshStoreOrdering()
    }
  }

  return { issue, checkBeforeSubmit, showDenial }
}

function ReservationOrderingNotice({ issue }: { issue: string }) {
  return (
    <div className="boss-feedback" role="status">
      <strong>{issue}</strong>
      <p>新预约和未付预约的成单付款暂不可提交。</p>
      <div className="boss-actions">
        <Button asChild variant="outline"><Link to="/reservations">查看我的预约</Link></Button>
        <Button asChild variant="ghost"><Link to="/support">联系客服</Link></Button>
      </div>
    </div>
  )
}

function ReservationRequestRecovery({
  snapshot,
  busy,
  summary,
  retry,
  refresh,
  discard,
}: {
  snapshot: ReservationRequestSnapshot
  busy: boolean
  summary?: string
  retry?: () => void
  refresh?: () => void
  discard?: () => void
}) {
  const original = snapshot.intent
  if (!original && !snapshot.error) return null
  const blocked = !!snapshot.error || !!original?.review || !!original?.blocked
  return (
    <div className="boss-feedback" role="alert">
      <strong>{blocked ? "预约结果待核对" : "预约结果未知"}</strong>
      {original && <p>原操作：{reservationRequestActionLabel(original.action)}；请求编号 {original.decisionKey}</p>}
      {summary && <p>{summary}</p>}
      <p>{snapshot.error || (blocked
        ? "原请求已保留，不能换号或修改决定。请刷新预约记录或联系客服核对。"
        : retry
          ? "原请求已保留，可同号重试；刷新或回包丢失不会改变原决定。"
          : "原请求已保留，请先核对已有预约记录。")}</p>
      <div className="boss-actions">
        {original && !blocked && retry && <Button disabled={busy} onClick={retry}>同号重试原请求</Button>}
        {refresh && <Button variant="outline" disabled={busy} onClick={refresh}>刷新预约记录</Button>}
        <Button asChild variant="outline"><Link to="/reservations">核对预约列表</Link></Button>
        {discard && !original?.review && <Button variant="ghost" disabled={busy} onClick={discard}>已核对，继续填写</Button>}
        <Button asChild variant="ghost"><Link to="/support">联系客服</Link></Button>
      </div>
    </div>
  )
}

export function ReservationsPage() {
  const store = useCurrentStore()
  const [status, setStatus] = useState(""),
    [before, setBefore] = useState<Row | null>(null),
    load = useLoad(
      async () => {
        const [list, pending, confirmed] = await Promise.all([
          api.get<any>(
          queryUrl("/orders/reservations/", {
            cursor: 1,
            page_size: 20,
            status,
            before_time: before?.start_time,
            before_id: before?.id,
          })),
          api.get<any>(queryUrl("/orders/reservations/", { status: "PENDING", sort_start: "asc", page_size: 1 })),
          api.get<any>(queryUrl("/orders/reservations/", { status: "CONFIRMED", sort_start: "asc", page_size: 1 })),
        ])
        const upcoming = [...rows(pending), ...rows(confirmed)].sort((a, b) => Date.parse(a.start_time) - Date.parse(b.start_time))
        return { ...list, nextReservation: upcoming[0] || null, activeCount: Number(pending.total) + Number(confirmed.total) }
      },
      [status, JSON.stringify(before)],
    )
  const data = load.data,
    items = rows(data)
  const upcoming = data?.nextReservation
  return (
    <>
      <BackLink to="/mine">个人中心</BackLink>
      <Title title="我的预约" description="查看服务时段与确认进度，核对报价后再决定是否成单。" />
      <State {...load} errorAction={before ? <Button variant="outline" onClick={() => setBefore(null)}>返回最新预约</Button> : undefined}>
        {data && <div className="boss-reservations-content">
        {upcoming && <section className="boss-next-reservation" data-status={upcoming.status} aria-labelledby="next-reservation-title"><div className="boss-next-reservation-main"><span><CalendarClock size={20} /></span><div><div className="boss-actions"><h2 id="next-reservation-title">下一次预约</h2><StatusBadge status={upcoming.status}>{reservationStatus(upcoming.status)}</StatusBadge></div><strong>{date(upcoming.start_time)}</strong><p title={[upcoming.service?.name || upcoming.service_name, formatProviderName(upcoming.provider?.nickname || upcoming.provider?.name || upcoming.provider?.display_name, store.provider_name_prefix)].filter(Boolean).join(" · ")}>{upcoming.service?.name || upcoming.service_name} · {formatProviderName(upcoming.provider?.nickname || upcoming.provider?.name || upcoming.provider?.display_name, store.provider_name_prefix)}</p></div></div><div className="boss-next-reservation-side"><div><strong>{data.activeCount}</strong><p>进行中预约</p></div><Button asChild variant="outline"><Link to={"/reservation-detail?id=" + upcoming.id}>查看安排<ArrowRight size={16} /></Link></Button></div></section>}
        <div className="boss-reservations-records-heading"><div><h2>预约记录</h2><p>共 {data.total} 条{status ? "当前状态" : ""}记录</p></div><span>预约不扣款</span></div>
        <div className="boss-tabs boss-reservations-status-tabs" role="group" aria-label="预约状态筛选">{["", "PENDING", "CONFIRMED", "CONVERTED", "REJECTED", "CANCELLED", "EXPIRED"].map(value => <Button key={value} aria-label={value ? reservationStatus(value) : "全部预约"} aria-pressed={status === value} variant={status === value ? "secondary" : "ghost"} onClick={() => { setStatus(value); setBefore(null) }}>{value === "PENDING" ? "待确认" : value ? reservationStatus(value) : "全部"}</Button>)}</div>
        <State compact empty={!items.length} emptyAction={before ? <Button variant="outline" onClick={() => setBefore(null)}>返回最新预约</Button> : undefined}>
        <div className="boss-reservations-list">{items.map(item => <Link to={"/reservation-detail?id=" + item.id} className="boss-reservation-card" data-status={item.status} key={item.id}>
          <div className="boss-reservation-service"><div className="boss-reservation-number-row"><span className="boss-reservation-number" title={item.reservation_no}>{item.reservation_no}</span><span className="boss-reservation-mobile-status"><StatusBadge status={item.status}>{reservationStatus(item.status)}</StatusBadge></span></div><div className="boss-actions"><h2>{item.service?.name || item.service_name}</h2><span className="boss-reservation-desktop-status"><StatusBadge status={item.status}>{item.status === "CONVERTED" ? <CheckCircle2 size={12} /> : ["REJECTED", "CANCELLED", "EXPIRED"].includes(item.status) ? <XCircle size={12} /> : <Clock3 size={12} />}{reservationStatus(item.status)}</StatusBadge></span></div><p className="boss-reservation-provider"><Avatar><AvatarFallback>{(item.provider?.name || item.provider?.nickname || item.provider?.display_name || "陪玩").slice(0, 1)}</AvatarFallback></Avatar><span>{item.status === "CONVERTED" ? "原预约：" : ""}<ProviderName value={item.provider?.name || item.provider?.nickname || item.provider?.display_name} /></span>{item.game_rounds != null && <span>· {item.game_rounds} 份服务</span>}</p>{item.status === "CONVERTED" && item.current_providers?.length > 0 && <p>当前履约：{item.current_providers.map((person: Row) => formatProviderName(person.name, store.provider_name_prefix)).join("、")}</p>}</div>
          <div className="boss-reservation-time"><span>预约时间 · 北京时间</span><strong>{date(item.start_time)}</strong><small>至 {date(item.end_time)}</small><small className="boss-reservation-mobile-hint">{item.status === "CONFIRMED" ? "核对实时报价后可成单" : item.status === "PENDING" ? "等待陪玩确认，暂不会扣款" : item.status === "CONVERTED" ? "已生成订单，可查看服务进度" : item.status === "EXPIRED" ? "可沿用原服务重新预约" : "查看处理说明"}</small></div>
          <div className="boss-reservation-amount"><div><span>预约时预估</span><strong>{money(item.estimated_amount, item.estimated_amount_coin_units_per_coin)} <small>{coinUnit()}</small></strong></div><span className="boss-reservation-mobile-more">查看详情<ChevronRight size={16} /></span></div><ChevronRight className="boss-reservation-arrow" size={20} />
        </Link>)}</div>
        <div className="boss-reservations-pagination">{before && <Button variant="outline" onClick={() => setBefore(null)} disabled={load.loading}>返回最新</Button>}{data.next_cursor ? <Button variant="outline" onClick={() => setBefore(data.next_cursor)} disabled={load.loading}>查看更多预约</Button> : <p>{before ? "已显示至最早一页" : "已显示当前筛选下的全部预约"}</p>}</div>
        </State>
        </div>}
      </State>
    </>
  )
}

export function ReservationPage() {
  const store = useCurrentStore()
  const ordering = useReservationOrdering(store)
  const query = useQuery(),
    id = query.get("id"),
    reservationId = Number(id),
    session = getSession("boss"),
    owner = session.user?.id,
    navigate = useNavigate(),
    paymentScope = "reservation-convert-" + id,
    paidScope = paymentScope + "-paid",
    paymentPath = `/orders/reservations/${id}/convert/`,
    cancelRequestKey = reservationRequestStorageKey("boss", owner, reservationId || "create"),
    load = useLoad(() => {
      if (!id) throw new Error("缺少预约编号，请返回预约列表")
      return api.get<any>(`/orders/reservations/${id}/`)
    }, [id, owner]),
    [quoteCache, setQuoteCache] = useState<{ scope: string; value: QuoteCache }>({ scope: paymentScope, value: emptyQuoteCache }),
    [giftBalance, setGiftBalance] = useState(""),
    [compensationBalance, setCompensationBalance] = useState(""),
    quoteScope = useRef(id),
    mounted = useRef(false),
    [reason, setReason] = useState(""),
    [intentState, setIntentState] = useState<{ scope: string; value: Intent | null }>({ scope: paymentScope, value: readIntent(paymentScope) }),
    [paidIntentState, setPaidIntentState] = useState<{ scope: string; value: Intent | null }>({ scope: paidScope, value: readIntent(paidScope) }),
    [cancelState, setCancelState] = useState<{ key: string; value: ReservationRequestSnapshot }>({ key: cancelRequestKey, value: cancelSnapshotFor(owner, reservationId, cancelRequestKey) }),
    [operationNotice, setOperationNotice] = useState(""),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  // 支付请求与请求快照都按存储位置绑定：换了预约或登录账号，旧值在渲染期自然失效，不必在 effect 里同步清空。
  // 支付请求与操作提示都按存储位置绑定：换了预约或登录账号，旧值在渲染期自然失效，不必在 effect 里同步清空。
  const intent = intentState.scope === paymentScope ? intentState.value : readIntent(paymentScope)
  const paidIntent = paidIntentState.scope === paidScope ? paidIntentState.value : readIntent(paidScope)
  // 取消请求快照只对当前预约或账号有效：换了预约就回落到空快照，等新预约自己的操作重新写入。
  const cancelSnapshot = cancelState.key === cancelRequestKey ? cancelState.value : { intent: null, error: "" }
  const setIntent = (value: Intent | null) => setIntentState({ scope: paymentScope, value })
  const setPaidIntent = (value: Intent | null) => setPaidIntentState({ scope: paidScope, value })
  const setCancelSnapshot = (value: ReservationRequestSnapshot) => setCancelState({ key: cancelRequestKey, value })
  // 报价缓存只对当前预约有效：换了预约就整体回落到空值，不必在 effect 里同步清空。
  const quoteState = quoteCache.scope === paymentScope ? quoteCache.value : emptyQuoteCache
  const quote = quoteState.quote, fundingUnits = quoteState.units, quoteLoading = quoteState.loading,
    fundingEnabled = quoteState.enabled, discountOptions = quoteState.options, discountSelection = quoteState.selection
  const setQuoteState = (change: Partial<QuoteCache>) => setQuoteCache({
    scope: paymentScope,
    value: { ...(quoteCache.scope === paymentScope ? quoteCache.value : emptyQuoteCache), ...change },
  })
  const setQuote = (value: Row | null) => setQuoteState({ quote: value })
  const setQuoteLoading = (value: boolean) => setQuoteState({ loading: value })
  const setFundingUnits = (value: CoinUnitsPerCoin) => setQuoteState({ units: value })
  const setFundingEnabled = (value: boolean) => setQuoteState({ enabled: value })
  const setDiscountOptions = (value: Row[]) => setQuoteState({ options: value })
  const setDiscountSelection = (value: string) => setQuoteState({ selection: value })
  const reservation = load.data,
    allowed = reservation?.allowed_actions || [],
    confirmedDescription = ordering.issue ? "陪玩已确认时段，当前无法提交成单付款。" : "陪玩已确认时段，核对实时报价后即可成单。",
    submittedPayment = intent?.attempted === true && intent.path === paymentPath && intent.id
      ? intent : null,
    priorPayment = reservation?.status === "CONVERTED" && reservation.order &&
      paidIntent?.attempted === true && paidIntent.path === paymentPath && paidIntent.id &&
      !samePaymentRequest(paidIntent, submittedPayment) ? paidIntent : null,
    operationPending = !!submittedPayment || !!intent?.blocked || !!cancelSnapshot.intent || !!cancelSnapshot.error
  useLayoutEffect(() => {
    quoteScope.current = id
    mounted.current = true
    return () => { mounted.current = false }
  }, [id])

  function paymentSessionIsCurrent() {
    const current = getSession("boss")
    return !!owner && current.user?.id === owner && current.revision === session.revision && getStoreSlug() === store.slug
  }
  function paymentPageIsCurrent() {
    return mounted.current && quoteScope.current === id && paymentSessionIsCurrent()
  }
  function checkPaymentScope() {
    if (!paymentPageIsCurrent())
      throw new Error("登录账号或预约已变化，请重新打开预约核对")
  }
  function refreshPayments() {
    setIntent(readIntent(paymentScope))
    setPaidIntent(readIntent(paidScope))
  }
  function cancelSnapshotFor(account: string | number | undefined, id: number, key: string): ReservationRequestSnapshot {
    return account && id ? readReservationRequest(localStorage, key) : { intent: null, error: "" }
  }
  function resetQuoteFunding() {
    setQuoteState({ units: undefined, enabled: false })
    setGiftBalance("")
    setCompensationBalance("")
  }
  function quoteUrl(selected?: ReturnType<typeof serviceFundingSelection>, token = discountSelection) {
    return queryUrl(`/orders/reservations/${id}/quote/`, {
      ...selected,
      ...(token ? {discount_selection_token: token} : {}),
    })
  }
  async function readQuote() {
    setQuote(null)
    setQuoteLoading(true)
    try {
      const selected = fundingEnabled && fundingUnits
        ? serviceFundingSelection(giftBalance, compensationBalance, fundingUnits) : undefined
      const latest = await api.get<any>(quoteUrl(selected)),
        service = await api.get<any>(`/orders/services/${reservation.service.id}/`)
      const unitPrice = legacyServiceUnitPrice(service.unit_price, service.coin_units_per_coin)
      if (Object.entries(latest.service || {}).some(([key, value]) =>
        (key === "unit_price" ? unitPrice : service[key]) !== value))
        throw new Error("商品信息已变化，请重新获取报价")
      const units = serviceQuoteUnits(latest.coin_units_per_coin)
      if (quoteScope.current === id) {
        setFundingUnits(units)
        setFundingEnabled(latest.funding_selection_enabled === true)
        setDiscountOptions((latest.discount_options || []).map((item: Row) =>
          ({ ...item, coin_units_per_coin: units })))
        setDiscountSelection(latest.discount_selection_token || "")
        setQuote({ ...latest, coin_units_per_coin: units, serviceDisplay: service,
          selected: selected ?? serviceFundingSelection(0, 0, units) })
      }
    } catch (error) {
      if (quoteScope.current === id) {
        if (error instanceof ApiError && error.errorCode === "WALLET_UNIT_CHANGED") resetQuoteFunding()
        setDiscountOptions([]); setDiscountSelection("")
      }
      throw error
    } finally {
      if (quoteScope.current === id) setQuoteLoading(false)
    }
  }
  function finishPayment(original: Intent, orderId: number, scope = paymentScope, pending: Intent | null = original) {
    if (!paymentSessionIsCurrent()) return
    const current = readIntent(paymentScope)
    if (paymentPageIsCurrent() && samePaymentRequest(readIntent(scope), original) &&
      samePaymentRequest(current, pending)) {
      storeIntent(scope, null)
      if (scope === paymentScope && samePaymentRequest(readIntent(paidScope), original)) storeIntent(paidScope, null)
      refreshPayments()
      void navigate("/order-detail?id=" + orderId)
      return
    }
    // Keep a verified payment available after the current request or page changes.
    if (!samePaymentRequest(current, original)) storeIntent(paidScope, original)
    if (paymentPageIsCurrent()) refreshPayments()
  }

  async function recoverPayment(request: Intent, scope = paymentScope) {
    checkPaymentScope()
    const original = readIntent(scope)
    const pending = readIntent(paymentScope)
    if (!original || !samePaymentRequest(original, request) || original.path !== paymentPath || original.attempted !== true)
      throw new Error("原付款请求已变化，请刷新预约后核对")
    const latest = await api.get<Row>(`/orders/reservations/${id}/`)
    checkPaymentScope()
    load.setData(latest)
    // CONVERTED is terminal. Only replay on an already paid booking.
    if (latest.id !== reservationId || latest.status !== "CONVERTED" || !latest.order)
      throw new Error("预约尚无可核对的已付款订单，请保留原请求编号")
    if (!samePaymentRequest(readIntent(scope), original) || !samePaymentRequest(readIntent(paymentScope), pending))
      throw new Error("原付款请求已变化，请刷新预约后核对")
    const result = await postReservationPayment(original)
    if (!matchesReservationPayment(result, reservationId, original.payload) || result.order.id !== latest.order)
      throw new Error("原付款回执仍待核对，请保留请求编号")
    finishPayment(original, latest.order, scope, pending)
  }

  async function convert(original: Intent, pending: Intent | null) {
    checkPaymentScope()
    if (original.path !== paymentPath) throw new Error("原付款请求与当前预约不一致")
    if (!samePaymentRequest(readIntent(paymentScope), pending)) {
      refreshPayments()
      throw new Error("原付款请求已变化，请刷新预约后核对")
    }
    const attempted = { ...original, attempted: true }
    storeIntent(paymentScope, attempted)
    try {
      const result = await postReservationPayment(attempted)
      if (!matchesReservationPayment(result, reservationId, attempted.payload))
        throw new Error("原付款回执待核对，请保留请求编号。")
      finishPayment(attempted, result.order.id)
    } catch (error) {
      const notice = reservationRequestNotice(error)
      const apiError = error instanceof ApiError ? error : null
      const errorCode = apiError?.errorCode || ""
      if (paymentSessionIsCurrent() && samePaymentRequest(readIntent(paymentScope), attempted)) {
        const code = typeof apiError?.code === "number" ? apiError.code : apiError?.status ?? 0
        const definite = apiError?.status !== 0 &&
          code >= 400 && code < 500 && ![409, 429].includes(code)
        if (notice.kind === "expired" || (!original.attempted && definite) ||
          ["WALLET_UNIT_CHANGED", "PRICE_CHANGED", "SERVICE_CHANGED"].includes(errorCode))
          storeIntent(paymentScope, null)
        else if (definite || ["REQUEST_ID_CONFLICT", "FUND_RESULT_UNAVAILABLE"].includes(errorCode))
          storeIntent(paymentScope, { ...attempted, blocked: true })
      }
      if (paymentPageIsCurrent()) {
        ordering.showDenial(error)
        if (errorCode === "WALLET_UNIT_CHANGED") resetQuoteFunding()
        setOperationNotice(`${notice.title}：${notice.detail}`)
        throw error
      }
    } finally {
      if (paymentPageIsCurrent()) {
        refreshPayments()
        setQuote(null)
        load.reload()
      }
    }
  }
  async function retryPayment(request: Intent) {
    await ordering.checkBeforeSubmit()
    checkPaymentScope()
    const original = readIntent(paymentScope)
    if (!original || !samePaymentRequest(original, request) || original.blocked)
      throw new Error("原付款请求已变化，请刷新预约后核对")
    await convert(original, original)
  }
  async function cancelReservation(original?: ReservationRequestIntent) {
    if (!owner || !reservationId) throw new Error("请先登录并重新读取预约")
    const request = original || createReservationRequest({
      role: "boss",
      accountId: owner,
      action: "cancel",
      reservationId,
      payload: { reason: reason.trim() },
    })
    try {
      await executeReservationRequest({
        storage: localStorage,
        key: cancelRequestKey,
        request,
        post: (path, payload) => api.post<Row>(path, payload),
        acceptsResult: (result) => result?.id === reservationId,
      })
      setOperationNotice("预约已取消。")
      setReason("")
    } catch (error) {
      const notice = reservationRequestNotice(error)
      setOperationNotice(`${notice.title}：${notice.detail}`)
      throw error
    } finally {
      setCancelSnapshot(readReservationRequest(localStorage, cancelRequestKey))
      setQuote(null)
      load.reload()
    }
  }
  async function refreshReservation() {
    if (!id) return null
    const latest = await api.get<Row>(`/orders/reservations/${id}/`)
    load.setData(latest)
    return latest
  }
  function prepareConvert() {
    if (ordering.issue || !quote || !reservation) return
    const approved = quote
    confirm({
      title: "确认预约成单",
      description: (
        <>
          <p>{approved.serviceDisplay.name}</p>
          <p>
            将支付 {money(approved.amount, approved.coin_units_per_coin)} {coinText(" 浪花，并立即指派给")}{" "}
            <ProviderName value={reservation.provider?.nickname ||
              reservation.provider?.display_name || reservation.provider?.name} />
            。
          </p>
          {approved.funding_selection_enabled && <p>其中本金 {money(approved.amount - approved.selected.gift_balance_amount - approved.selected.compensation_balance_amount, approved.coin_units_per_coin)}、赠送 {money(approved.selected.gift_balance_amount, approved.coin_units_per_coin)}、赔付 {money(approved.selected.compensation_balance_amount, approved.coin_units_per_coin)} {coinUnit()}。</p>}
        </>
      ),
      confirm: "确认成单",
      action: async () => {
        const pending = readIntent(paymentScope)
        if (pending?.attempted || pending?.blocked)
          throw new Error("原付款请求已变化，请刷新预约后核对")
        await ordering.checkBeforeSubmit()
        checkPaymentScope()
        const current = await api.get<any>(quoteUrl(approved.funding_selection_enabled ? approved.selected : undefined,
          approved.discount_selection_token || "")).catch(error => {
          if (error instanceof ApiError && error.errorCode === "WALLET_UNIT_CHANGED") {
            resetQuoteFunding()
            setQuote(null)
          }
          throw error
        })
        if (
          current.amount !== approved.amount ||
          serviceQuoteUnits(current.coin_units_per_coin) !== approved.coin_units_per_coin ||
          current.funding_selection_enabled !== approved.funding_selection_enabled ||
          current.discount_option_key !== approved.discount_option_key ||
          !current.balance_sufficient ||
          JSON.stringify(current.service) !== JSON.stringify(approved.service)
        ) {
          setQuote(null)
          throw new Error("预约报价或套餐内容已变化，请重新获取报价")
        }
        checkPaymentScope()
        const originalId = requestId("reservation")
        const original = {
          id: originalId,
          path: paymentPath,
          payload: {
            expected_amount: approved.amount,
            ...(approved.coin_units_per_coin === HUNDREDTH_COIN_UNIT
              ? {coin_units_per_coin: approved.coin_units_per_coin} : {}),
            expected_service: approved.service,
            decision_key: originalId,
            ...(approved.discount_selection_enabled ? {discount_selection_token: approved.discount_selection_token} : {}),
            ...(approved.funding_selection_enabled ? approved.selected : {}),
          },
        }
        await convert(original, pending)
      },
    })
  }
  return (
    <>
      <BackLink to="/reservations">我的预约</BackLink>
      <Title
        title="预约详情"
        description={reservation?.reservation_no}
      />
      {(submittedPayment || priorPayment) && reservation?.id === reservationId && !load.error && <div className="boss-feedback boss-pending-operation" role="alert">
        <strong>预约付款核对</strong>
        {submittedPayment && <>
          <p className="break-all">原付款请求编号 {submittedPayment.id}</p>
          <div className="boss-actions">
            <Button disabled={busy} onClick={() => void run(() => recoverPayment(submittedPayment), "").catch(() => {})}>
              核对原付款
            </Button>
            {!ordering.issue && allowed.includes("convert") && !submittedPayment.blocked &&
              <Button variant="outline" disabled={busy} onClick={() => void run(() => retryPayment(submittedPayment), "").catch(() => {})}>
                重试原付款
              </Button>}
          </div>
        </>}
        {priorPayment && <>
          <p className="break-all">已付原请求编号 {priorPayment.id}</p>
          <Button variant="outline" disabled={busy} onClick={() => void run(() => recoverPayment(priorPayment, paidScope), "").catch(() => {})}>
            核对已付原号
          </Button>
        </>}
      </div>}
      {intent?.blocked && !submittedPayment && <p className="boss-feedback" role="alert">
        原付款凭证暂不可读取，请联系本店客服核对。
      </p>}
      {operationNotice && <div className="boss-feedback" role={/^(预约已取消|已邀请)/.test(operationNotice) ? "status" : "alert"}><p>{operationNotice}</p></div>}
      {cancelSnapshot.intent?.action !== "replace_provider" && <ReservationRequestRecovery
        snapshot={cancelSnapshot}
        busy={busy}
        retry={() => {
          if (cancelSnapshot.intent?.action === "cancel") void run(() => cancelReservation(cancelSnapshot.intent!), "").catch(() => {})
        }}
        refresh={() => {
          setCancelSnapshot(readReservationRequest(localStorage, cancelRequestKey))
          load.reload()
        }}
      />}
      <ReservationReplacementPanel
        key={cancelRequestKey}
        reservation={reservation}
        requestKey={cancelRequestKey}
        owner={owner}
        snapshot={cancelSnapshot}
        busy={busy}
        operationPending={operationPending}
        storePrefix={store.provider_name_prefix}
        run={run}
        onSnapshot={setCancelSnapshot}
        onNotice={setOperationNotice}
        onRefresh={refreshReservation}
      />
      <State {...load}>
        {reservation && (
          <div className="boss-reservation-detail-layout">
            <div>
              <section className="boss-reservation-status"><div className="boss-section-heading"><StatusBadge status={reservation.status}>{reservationStatus(reservation.status)}</StatusBadge><span>预约不扣款</span></div><h2>{reservation.service?.name}</h2><div className="boss-reservation-provider"><Image src={reservation.provider?.avatar} alt={reservation.provider?.nickname || "预约陪玩"} className="boss-avatar" /><span>{reservation.status === "CONVERTED" ? "原预约：" : ""}<ProviderName value={reservation.provider?.nickname || reservation.provider?.display_name || reservation.provider?.name} /></span><small>· {reservation.game_rounds} 份服务</small></div>{reservation.status === "CONVERTED" && reservation.current_providers?.length > 0 && <p>当前履约：{reservation.current_providers.map((person: Row) => formatProviderName(person.name, store.provider_name_prefix)).join("、")}</p>}<p>{reservation.status === "CONFIRMED" ? confirmedDescription : reservation.status === "PENDING" ? "正在等待陪玩确认，当前不会扣款。" : reservation.status === "CONVERTED" ? "预约已转为订单，后续服务进度在订单详情查看。" : reservation.status === "EXPIRED" ? "这个时段已结束，请重新安排服务。" : "查看预约处理记录"}</p>{reservation.reservation_no && <div className="boss-reservation-copy-row"><div><p>预约编号</p><strong>{reservation.reservation_no}</strong></div><Button variant="ghost" onClick={() => void navigator.clipboard.writeText(reservation.reservation_no).then(() => toast.success("预约编号已复制")).catch(() => toast.error("复制失败，请手动复制预约编号"))}><Copy size={16} />复制</Button></div>}</section>
              <Panel icon={CalendarClock} title="预约安排"><div className="boss-reservation-time-grid"><div><p>开始时间</p><strong>{date(reservation.start_time)}</strong></div><div><p>预计结束</p><strong>{date(reservation.end_time)}</strong></div></div><div className="boss-reservation-estimate"><span>预约时预估</span><strong>{money(reservation.estimated_amount, reservation.estimated_amount_coin_units_per_coin)}<small>{coinUnit()}</small></strong></div><p className="boss-reservation-estimate-note">预估仅供参考，陪玩确认后以实时报价成单。</p></Panel>
              <Panel icon={Gamepad2} title="游戏与备注"><Info entries={[["游戏大区", reservation.game_region], ["游戏昵称", reservation.game_nickname], ["游戏 UID", reservation.game_uid], ["备注", reservation.remark], ["拒绝原因", reservation.reject_reason], ["取消原因", reservation.cancel_reason]]} /></Panel>
              <Panel title="预约操作">
              <div className="boss-actions" style={{ marginTop: 20 }}>
                {reservation.reservation_no && (
                  <Button
                    variant="outline"
                    onClick={() =>
                      void navigator.clipboard
                        .writeText(reservation.reservation_no)
                        .then(() => toast.success("预约编号已复制"))
                        .catch(() =>
                          toast.error("复制失败，请手动复制预约编号"),
                        )
                    }
                  >
                    复制预约编号
                  </Button>
                )}
                {reservation.order && (
                  <Button asChild>
                    <Link to={"/order-detail?id=" + reservation.order}>
                      查看关联订单
                    </Link>
                  </Button>
                )}
                {allowed.includes("cancel") && (
                  <Button
                    variant="destructive"
                    disabled={busy || load.loading || !!load.error || operationPending}
                    onClick={() =>
                      confirm({
                        title: "取消预约",
                        description:
                          "取消后本次时段将不再保留。" +
                          (reason.trim() ? `取消原因：${reason.trim()}` : ""),
                        confirm: "确认取消预约",
                        variant: "destructive",
                        action: () => cancelReservation(),
                      })
                    }
                  >
                    取消预约
                  </Button>
                )}
                {reservation.status === "EXPIRED" && !ordering.issue && (
                  <Button asChild variant="outline">
                    <Link to={reservationRebookTarget(reservation)}>
                      重新预约
                    </Link>
                  </Button>
                )}
                <Button asChild variant="outline">
                  <Link to="/support">联系客服</Link>
                </Button>
              </div>
              {allowed.includes("cancel") && (
                <div style={{ marginTop: 16 }}>
                  <Field
                    label="取消原因（选填）"
                    value={reason}
                    onChange={setReason}
                    disabled={operationPending}
                    multiline
                    maxLength={255}
                  />
                </div>
              )}
              </Panel>
            </div>
            <aside>
            {allowed.includes("convert") && (ordering.issue ? <ReservationOrderingNotice issue={ordering.issue} /> : (
              <Panel icon={WalletCards} title="实时报价" className="boss-reservation-quote">
                {discountOptions.length > 0 && <label className="boss-field">优惠组合
                  <select autoComplete="off" name="优惠组合" aria-label="优惠组合" value={discountSelection} disabled={quoteLoading}
                    onChange={event => {setDiscountSelection(event.target.value); setQuote(null)}}>
                    {discountOptions.map((item, index) => <option key={item.key} value={item.selection_token}>
                      {item.label} · 实付 {money(item.amount, item.coin_units_per_coin)} {coinUnit()}{index === 0 ? "（推荐）" : ""}
                    </option>)}
                  </select>
                </label>}
                {fundingEnabled && <div className="boss-form-grid">
                  <Field label={`使用赠送（${coinUnit()}）`} value={giftBalance} onChange={value => {setGiftBalance(value); setQuote(null)}} inputMode="numeric" disabled={quoteLoading || busy} />
                  <Field label={`使用赔付（${coinUnit()}）`} value={compensationBalance} onChange={value => {setCompensationBalance(value); setQuote(null)}} inputMode="numeric" disabled={quoteLoading || busy} />
                  <p className="boss-muted">默认不使用赠送和赔付，剩余金额由本金支付；调整后请重新报价。</p>
                </div>}
                {!quote && !quoteLoading && <div className="boss-reservation-quote-intro"><ShieldCheck size={24} /><p>获取实时价格后再决定是否成单，此步骤不会扣款。</p></div>}
                {quoteLoading && <State compact loading><span className="sr-only">正在核对服务与钱包余额</span></State>}
                <Button
                  variant={quote ? "ghost" : "default"}
                  style={{ marginTop: 16 }}
                  disabled={busy || load.loading || !!load.error || operationPending}
                  onClick={() => void run(readQuote, "").catch(() => {})}
                >
                  获取最新报价
                </Button>
                {quote && (
                  <div className="boss-form" style={{ marginTop: 16 }}>
                    <Info
                      entries={[
                        ["当前套餐", quote.serviceDisplay.name],
                        [
                          "套餐规格",
                          [
                            quote.serviceDisplay.platform_name,
                            quote.serviceDisplay.security_level_name,
                            quote.serviceDisplay.provider_requirement?.label ||
                              quote.serviceDisplay.required_level_name,
                          ]
                            .filter(Boolean)
                            .join(" · "),
                        ],
                        ["可用余额", money(quote.wallet_balance, quote.coin_units_per_coin) + coinText(" 浪花")],
                        ...(quote.funding_selection_enabled ? [
                          ["本金余额", money(quote.prepaid_balance, quote.coin_units_per_coin) + " " + coinUnit()],
                          ["赠送余额", money(quote.gift_balance, quote.coin_units_per_coin) + " " + coinUnit()],
                          ["赔付余额", money(quote.compensation_balance, quote.coin_units_per_coin) + " " + coinUnit()],
                        ] as [string, string][] : []),
                      ]}
                    />
                    <div className="boss-quote-total boss-reservation-quote-total"><span>当前应付</span><strong>{money(quote.amount, quote.coin_units_per_coin)}<small>{coinUnit()}</small></strong></div>
                    {quote.amount * (reservation.estimated_amount_coin_units_per_coin ?? COIN_UNIT) !==
                      reservation.estimated_amount * (quote.coin_units_per_coin ?? COIN_UNIT) && (
                      <p className="boss-reservation-quote-change" role="status">
                        当前报价与预约预估金额不同，请核对后确认。
                      </p>
                    )}
                    <Button
                      disabled={busy || !quote.balance_sufficient || operationPending}
                      onClick={prepareConvert}
                    >
                      确认成单
                    </Button>
                    {!quote.balance_sufficient && <p role="alert">所选余额不足，请调整金额或联系客服核对。</p>}
                  </div>
                )}
              </Panel>
            ))}
            </aside>
          </div>
        )}
      </State>
      {dialog}
    </>
  )
}

export function ReservationCreatePage() {
  const store = useCurrentStore()
  const ordering = useReservationOrdering(store)
  const query = useQuery(),
    navigate = useNavigate(),
    providerId = query.get("provider_id"),
    serviceId = query.get("service_id"),
    owner = getSession("boss").user?.id,
    pendingKey = `pilot:store:${getStoreSlug()}:pilot:boss:web:reservation-pending:${owner}`,
    requestKey = reservationRequestStorageKey("boss", owner, "create"),
    [pendingState, setPendingState] = useState(() => ({
      key: pendingKey,
      value: sessionStorage.getItem(pendingKey) || "",
    })),
    [requestState, setRequestState] = useState<{ key: string; value: ReservationRequestSnapshot }>(() => ({
      key: requestKey,
      value: owner ? readReservationRequest(localStorage, requestKey) : { intent: null, error: "" },
    })),
    [requestNoticeState, setRequestNoticeState] = useState<{ key: string; text: string }>({ key: requestKey, text: "" }),
    [start, setStart] = useState(""),
    [duration, setDuration] = useState("60"),
    [form, setForm] = useState<Row>({
      rounds: "1",
      region: "",
      nickname: "",
      uid: "",
      remark: "",
    }),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  // 待提交摘要与请求快照都按存储位置绑定：换了账号或门店，旧值在渲染期自然失效。
  const pending = pendingState.key === pendingKey ? pendingState.value : sessionStorage.getItem(pendingKey) || ""
  const requestSnapshot = requestState.key === requestKey ? requestState.value
    : owner ? readReservationRequest(localStorage, requestKey) : { intent: null, error: "" }
  const requestNotice = requestNoticeState.key === requestKey ? requestNoticeState.text : ""
  const setRequestNotice = (text: string) => setRequestNoticeState({ key: requestKey, text })
  const setPending = (value: string) => setPendingState({ key: pendingKey, value })
  const setRequestSnapshot = (value: ReservationRequestSnapshot) => setRequestState({ key: requestKey, value })
  const hasPending = !!pending || !!requestSnapshot.intent || !!requestSnapshot.error
  const load = useLoad(
    async () => {
      if (ordering.issue) return null
      if (!serviceId || !providerId)
        throw new Error("请先在服务详情选择要预约的陪玩")
      const [service, provider, profile] = await Promise.all([
        api.get<any>(`/orders/services/${serviceId}/`),
        api.get<any>(`/users/escorts/${providerId}/?service_item=${serviceId}`),
        api.get<any>("/users/me/"),
      ])
      return { service, provider, profile }
    },
    [serviceId, providerId, ordering.issue],
    false,
  )
  function createSummary(intent: ReservationRequestIntent) {
    const from = Date.parse(String(intent.payload.start_time || ""))
    const to = Date.parse(String(intent.payload.end_time || ""))
    return Number.isFinite(from) && Number.isFinite(to) && to > from
      ? `${date(new Date(from).toISOString())}，${Math.round((to - from) / 60000)} 分钟`
      : "原预约时段无法读取，请先核对预约记录"
  }
  async function sendCreate(request: ReservationRequestIntent, summary: string) {
    await ordering.checkBeforeSubmit()
    if (!owner || getSession("boss").user?.id !== owner || getStoreSlug() !== store.slug)
      throw new Error("登录账号已变化，请重新打开预约")
    sessionStorage.setItem(pendingKey, summary)
    setPending(summary)
    try {
      const result = await executeReservationRequest({
        storage: localStorage,
        key: requestKey,
        request,
        post: (path, body) => api.post<Row>(path, body),
        acceptsResult: (value) => Number.isSafeInteger(value?.id) && value.id > 0,
      })
      sessionStorage.removeItem(pendingKey)
      setPending("")
      setRequestSnapshot(readReservationRequest(localStorage, requestKey))
      setRequestNotice("")
      void navigate("/reservation-detail?id=" + result.id, { replace: true })
    } catch (error) {
      ordering.showDenial(error)
      const latest = readReservationRequest(localStorage, requestKey)
      setRequestSnapshot(latest)
      if (!latest.intent && !latest.error) {
        sessionStorage.removeItem(pendingKey)
        setPending("")
      }
      const notice = reservationRequestNotice(error)
      setRequestNotice(`${notice.title}：${notice.detail}`)
      throw error
    }
  }
  function confirmDiscardPending() {
    confirm({
      title: "确认已核对上次预约",
      description: "请确认已查看预约列表并与客服核对，上次预约不存在后再提交新的预约。",
      confirm: "已核对，继续填写",
      action: async () => {
        discardReservationRequest(localStorage, requestKey)
        sessionStorage.removeItem(pendingKey)
        setPending("")
        setRequestSnapshot({ intent: null, error: "" })
        setRequestNotice("")
      },
    })
  }
  async function submit() {
    if (ordering.issue || !load.data || hasPending) return
    validateAccountFields(load.data.service, { game_region: String(form.region), game_nickname: String(form.nickname), game_uid: String(form.uid) })
    const dateValue = new Date(start + ":00+08:00"),
      roundsValue = Number(form.rounds)
    if (
      !Number.isFinite(dateValue.getTime()) ||
      dateValue.getTime() <= Date.now()
    )
      throw new Error("请选择未来的预约时间（北京时间）")
    if (Number(start.slice(-2)) % 15)
      throw new Error("开始时间请按 15 分钟选择")
    if (!Number.isInteger(roundsValue) || roundsValue < 1)
      throw new Error("请填写有效的服务数量")
    const payload = {
      provider_account_id: Number(providerId),
      service_id: Number(serviceId),
      start_time: dateValue.toISOString(),
      end_time: new Date(
        dateValue.getTime() + Number(duration) * 60000,
      ).toISOString(),
      game_rounds: roundsValue,
      game_region: form.region.trim(),
      game_nickname: form.nickname.trim(),
      game_uid: form.uid.trim(),
      remark: form.remark.trim(),
    }
    const summary = `${start.replace("T", " ")}（北京时间），${duration} 分钟`
    confirm({
      title: "确认提交预约",
      description: (
        <>
          <p>
            {load.data.service.name} · <ProviderName value={load.data.provider.nickname} />
          </p>
          <p>{summary}</p>
          <p>提交后等待陪玩确认，成单时再核对报价。</p>
        </>
      ),
      action: async () => {
        if (!owner) throw new Error("请先登录后再提交预约")
        const request = createReservationRequest({
          role: "boss",
          accountId: owner,
          action: "create",
          targetProviderAccountId: Number(providerId),
          payload,
        })
        await sendCreate(request, summary)
      },
    })
  }
  const previewStart = new Date(start + ":00+08:00"),
    previewEnd = Number.isFinite(previewStart.getTime()) ? new Date(previewStart.getTime() + Number(duration) * 60000) : null,
    scheduleText = previewEnd ? `${start.replace("T", " ")} — ${date(previewEnd.toISOString())}（北京时间）` : "请选择有效时间"
  return (
    <>
      <BackLink to="/companions">陪玩列表</BackLink>
      <Title title="预约陪玩" description={ordering.issue ? undefined : "先锁定时间，陪玩确认后再核对价格。"} />
      {ordering.issue
        ? <ReservationOrderingNotice issue={ordering.issue} />
        : <nav className="boss-reservation-steps" aria-label="预约流程：选择时间、等待确认、转成订单">{["选择时间", "等待确认", "转成订单"].map((text, index) => <div key={text} aria-current={index === 0 ? "step" : undefined}><span>{index === 0 ? <Check size={14} /> : index + 1}</span>{text}</div>)}</nav>}
      {requestNotice && <div className="boss-feedback" role="alert"><p>{requestNotice}</p></div>}
      <ReservationRequestRecovery
        snapshot={requestSnapshot}
        busy={busy}
        summary={requestSnapshot.intent ? createSummary(requestSnapshot.intent) : pending}
        retry={ordering.issue ? undefined : () => {
          const original = requestSnapshot.intent
          if (original) void run(() => sendCreate(original, createSummary(original)), "").catch(() => {})
        }}
        discard={ordering.issue ? undefined : confirmDiscardPending}
      />
      {pending && !requestSnapshot.intent && !requestSnapshot.error && (
        <div className="boss-feedback" role="alert">
          <strong>上次预约结果待确认</strong>
          <p>{pending}。请先查看预约列表，避免重复提交。</p>
          <div className="boss-actions">
            <Button asChild><Link to="/reservations">核对预约列表</Link></Button>
            {!ordering.issue && <Button variant="outline" onClick={confirmDiscardPending}>我已完成核对</Button>}
          </div>
        </div>
      )}
      {!ordering.issue && <State {...load}>
        {load.data && (
            <form
              id="boss-reservation-create-form"
              className="boss-reservation-create-layout"
              style={{ marginTop: 20 }}
              onSubmit={(event) => {
                event.preventDefault()
                void run(submit, "").catch(() => {})
              }}
            >
              <section className="boss-reservation-context"><Image src={load.data.provider.avatar} alt={load.data.provider.nickname} className="boss-avatar" /><div><p>本次预约</p><h2>{load.data.service.name}</h2><p><ProviderName value={load.data.provider.nickname} /> · {money(load.data.service.price, load.data.service.coin_units_per_coin)} {coinUnit()} / {load.data.service.price_unit || "份"}</p></div><StatusBadge status="PENDING">待提交</StatusBadge></section>
              <div><Panel icon={CalendarClock} number="01" title="选择时间" note="按你的方便时间安排">
              <div className="boss-form-grid">
                <Field disabled={busy || hasPending}
                  label="开始时间（北京时间）"
                  type="datetime-local"
                  value={start}
                  onChange={setStart}
                  step={900}
                  required
                  hint="按 15 分钟选择，可预约未来 30 天内的时段"
                />
                <Choice disabled={busy || hasPending}
                  label="预约时长"
                  value={duration}
                  onChange={setDuration}
                  options={Array.from(
                    { length: 47 },
                    (_, index) => (index + 2) * 15,
                  ).map((value) => ({
                    value,
                    label: value + " 分钟",
                  }))}
                />

              </div><div className="boss-reservation-time-preview"><p>预计时段 · 北京时间</p><strong>{scheduleText}</strong><small>共 {duration} 分钟，{form.rounds || "0"} 份服务</small></div></Panel><Panel icon={Gamepad2} number="02" title="游戏资料" note="帮助陪玩提前做好准备">                <Field disabled={busy || hasPending}
                  label="服务数量"
                  type="number"
                  value={form.rounds}
                  onChange={(value) =>
                    setForm((current) => ({ ...current, rounds: value }))
                  }
                  min={1}
                  required
                /><div className="boss-form-grid">
                <Field disabled={busy || hasPending}
                  label="游戏大区"
                  required={requiredAccountFields(load.data.service)?.includes("game_region") === true}
                  value={form.region}
                  onChange={(value) =>
                    setForm((current) => ({ ...current, region: value }))
                  }
                  maxLength={50}
                />
                <Field disabled={busy || hasPending}
                  label="游戏昵称"
                  required={requiredAccountFields(load.data.service)?.includes("game_nickname") === true}
                  value={form.nickname}
                  onChange={(value) =>
                    setForm((current) => ({ ...current, nickname: value }))
                  }
                  maxLength={50}
                />
                <Field disabled={busy || hasPending}
                  label="游戏 UID"
                  required={requiredAccountFields(load.data.service)?.includes("game_uid") === true}
                  value={form.uid}
                  onChange={(value) =>
                    setForm((current) => ({ ...current, uid: value }))
                  }
                  maxLength={50}
                />
              </div>
              <Field disabled={busy || hasPending}
                label="预约备注"
                value={form.remark}
                onChange={(value) =>
                  setForm((current) => ({ ...current, remark: value }))
                }
                multiline
                maxLength={255}
              />
              </Panel></div><aside><Panel title="提交前确认" icon={ShieldCheck}><Info entries={[["服务", load.data.service.name], ["陪玩", formatProviderName(load.data.provider.nickname, store.provider_name_prefix)], ["时长", duration + " 分钟"], ["数量", form.rounds + " 份服务"]]} /><div className="boss-reservation-time-preview"><p>预约时段</p><strong>{scheduleText}</strong></div><p className="boss-muted">提交预约不会扣款。陪玩确认后，可查看实时报价并决定是否成单。</p><div className="boss-reservation-submit">              <Button
                disabled={busy || load.loading || !!load.error || hasPending}
              >
                <CalendarCheck2 size={16} />{busy ? "正在提交…" : "核对并提交预约"}
              </Button>
<Button asChild variant="outline"><Link to="/reservations">查看我的预约</Link></Button></div></Panel></aside>
            </form>
        )}
      </State>}
      {!ordering.issue && load.data && !load.loading && !load.error && !hasPending && <div className="boss-reservation-mobile-submit"><LinkButton variant="outline" disabled={busy} to="/reservations">我的预约</LinkButton><Button type="submit" form="boss-reservation-create-form" disabled={busy || hasPending}><CalendarCheck2 size={16} />{busy ? "正在提交…" : "提交预约"}</Button></div>}
      {dialog}
    </>
  )
}
