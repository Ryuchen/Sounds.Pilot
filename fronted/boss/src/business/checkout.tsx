import { COIN_UNIT, HUNDREDTH_COIN_UNIT, coinText, coinUnit, legacyServiceUnitPrice, useCurrentStore, type CoinUnitsPerCoin } from "@pilot/shared"
import { getStoreSlug } from "@pilot/shared"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Link, useNavigate } from "react-router"
import { toast } from "sonner"
import { getSession, useSession } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Ticket, Gamepad2 } from "lucide-react"
import {
  api,
  Choice,
  Field,
  Explanation,
  Info,
  Image,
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
  type Row,
} from "./ui"
import { providerIds, providerLimit } from "./commerce"
import { formatProviderName, ProviderName } from "./provider-name"
import { requiredAccountFields, validateAccountFields } from "./account-fields"
import { checkoutReceiptMatches, createOrderPath, readSubmittedCheckoutIntent, resolveCheckoutRequest, type Intent } from "./trial-flow"
import {
  buildStoreCardOrderPayload,
  checkoutIntentMatchesPath,
  evaluateStoreCardOrder,
  evaluateStoreCards,
  parseStoreCardList,
  STORE_CARD_CREATE_PATH,
  STORE_CARD_LIST_PATH,
  type StoreCardOption,
} from "./store-card-checkout"
import { StoreCardPicker } from "./store-card-picker"

const serviceTerms = [
  "name",
  "price_unit",
  "service_type",
  "game_category",
  "gameplay",
  "platform",
  "security_level",
  "provider_kind",
  "provider_grade",
  "required_level",
  "service_category",
  "purchase_mode",
  "is_addon",
  "experience_kind",
  "allows_discount_coupons",
]
export const fixedRounds = (service: Row) =>
  !!service.experience_kind ||
  service.gameplay_kind === "ROULETTE" ||
  (providerLimit(service) === 2 &&
    ["小时", "时", "hour"].includes(service.price_unit))
export const checkoutProviderFields = (ids: number[], limit: number) =>
  ids.length
    ? limit === 2
      ? { provider_ids: ids }
      : { provider_id: ids[0] }
    : {}
export const expectedServiceTerms = (current: Row, unitPrice: number): Row => {
  const expectedService: Row = {
    name: current.name,
    price_unit: current.price_unit,
    service_type: current.service_type,
    game_category: current.game_category,
    billing_provider_count: Number(current.billing_provider_count),
    unit_price: unitPrice,
  }
  for (const key of serviceTerms)
    if (current[key] !== undefined) expectedService[key] = current[key]
  return expectedService
}
const validTimeout = (value: unknown) =>
  Number.isInteger(value) && Number(value) >= 1 && Number(value) <= 1440
function checkoutScopeKey() {
  const session = getSession("boss")
  return `${getStoreSlug()}:${String(session.user?.id ?? "")}:${session.revision}`
}
function storedDraft(key: string) {
  try {
    return JSON.parse(sessionStorage.getItem(key) || "{}")
  } catch {
    return {}
  }
}

export function CheckoutReceiptRecovery() {
  const navigate = useNavigate()
  const [intent, setIntent] = useState(readSubmittedCheckoutIntent)
  const [sealed, setSealed] = useState(false)
  const { confirm, dialog } = useConfirm()

  async function resolve(requestId: string) {
    const original = readSubmittedCheckoutIntent()
    if (original?.id !== requestId) {
      setIntent(original)
      throw new Error("原请求记录已变化，请重新核对")
    }
    const orderId = await resolveCheckoutRequest(original)
    if (readSubmittedCheckoutIntent()?.id === original.id) storeIntent("order", null)
    setIntent(readSubmittedCheckoutIntent())
    if (orderId === null) setSealed(true)
    else void navigate("/order-detail?id=" + orderId)
  }

  if (!intent) return sealed ? (
    <p className="boss-feedback" role="status">已核实原请求未扣款，系统已停止该请求。</p>
  ) : null
  const storeCard = intent.path === STORE_CARD_CREATE_PATH

  return (
    <>
      <section className="boss-feedback boss-pending-operation" role="alert">
        <strong>{storeCard ? "上次店存卡下单结果待核对" : "上次下单结果待核对"}</strong>
        <p className="break-all">原请求编号 {intent.id}</p>
        <div className="boss-actions">
          <Button type="button" onClick={() => confirm({
            title: storeCard ? "核对上次店存卡下单" : "核对上次下单",
            description: storeCard
              ? "将按原店存卡请求和请求编号核对结果，不会改用钱包余额重复付款。若已生成订单，将打开原订单。"
              : "若已生成订单，将打开原订单。若原请求尚未提交成功，系统会停止该请求。",
            confirm: "确认核对",
            action: () => resolve(intent.id),
          })}>
            核对原请求
          </Button>
        </div>
      </section>
      {dialog}
    </>
  )
}

export function CheckoutPage() {
  const store = useCurrentStore(),
    session = useSession("boss"),
    query = useQuery(),
    navigate = useNavigate(),
    serviceId = query.get("service_id") || query.get("serviceId"),
    accountId = session.user?.id,
    checkoutScope = checkoutScopeKey(),
    draftKey = `pilot:store:${getStoreSlug()}:pilot:boss:web:checkout:${accountId}:${serviceId}`,
    draft = useMemo(() => storedDraft(draftKey), [draftKey])
  const [form, setForm] = useState<Row>(() => ({
      rounds: 1,
      region: "",
      nickname: "",
      uid: "",
      remark: "",
      gender: "ANY",
      dispatch: "PUBLIC",
      mode: "BOSS_SELECT",
      coupon: Number(query.get("coupon_id")) || 0,
      contact: 0,
      giftBalance: "",
      compensationBalance: "",
      ...draft,
    })),
    [ids, setIds] = useState<number[]>(() =>
      providerIds(
        query.get("provider_ids") ||
          query.get("provider_id") ||
          String(draft.provider_ids || "")
      )
    ),
    [quoteDraft, setQuoteDraft] = useState<{ key: string; value: Row | null } | null>(null),
    [fundingEnabled, setFundingEnabled] = useState(false),
    [fundingUnits, setFundingUnits] = useState<CoinUnitsPerCoin>(COIN_UNIT),
    [discountRead, setDiscountRead] = useState<{ key: string; state: "loading" | "legacy" | "ready" | "error"; preview: { options: Row[]; units: CoinUnitsPerCoin }; selectedKey: string; error: string }>({ key: "", state: "loading", preview: { options: [], units: COIN_UNIT }, selectedKey: "", error: "" }),
    [quoteErrorDraft, setQuoteErrorDraft] = useState<{ key: string; value: string } | null>(null),
    [quoting, setQuoting] = useState(false),
    [intent, setIntent] = useState<Intent | null>(() => readIntent("order")),
    [storageError, setStorageError] = useState(""),
    [cardPick, setCardPick] = useState<{ scope: string; cardId: number | null }>(() => ({ scope: checkoutScope, cardId: null })),
    quoteSeq = useRef(0),
    discountSeq = useRef(0),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const load = useLoad(async () => {
    if (!serviceId) throw new Error("请先在服务目录选择套餐")
    const [service, me, coupons, contacts, traffic, providers] =
      await Promise.all([
        api.get<any>(`/orders/services/${serviceId}/`),
        api.get<any>("/users/me/"),
        api.get<any>(`/coupons/mine/?usable=1&service_id=${serviceId}`),
        api.get<any>("/support/contact-cards/"),
        api.get<any>("/orders/traffic-status/"),
        Promise.all(
          ids.map((id) =>
            api.get<any>(
              queryUrl(`/users/escorts/${id}/`, {
                service_item: serviceId,
                gender: form.gender,
              })
            )
          )
        ),
      ])
    if (service.is_gift) throw new Error("请从赠礼页面购买礼物")
    return {
      service,
      me,
      coupons: rows(coupons),
      contacts: rows(contacts),
      traffic,
      providers,
    }
  }, [serviceId, ids.join(","), form.gender])
  const cardLoad = useLoad(async () => {
    const cards = parseStoreCardList(await api.get<unknown>(STORE_CARD_LIST_PATH))
    if (!cards) throw new Error("暂时无法核对店存卡列表，请重试。")
    return cards
  })
  // 优惠组合按"套餐 + 局数"这条读取 key 落位：key 一变，上一轮的组合状态在渲染期自动回落为读取中。
  const discountReadKey = `${serviceId ?? ""}:${String(form.rounds)}`
  // 报价读取只用派生值：form 整体进依赖会让每次输入重放读取。
  const quoteProviderLimit = providerLimit(load.data?.service)
  const quoteFundingEnabled = fundingEnabled
  const quoteFundingUnits = fundingUnits
  const quoteGiftBalance = form.giftBalance
  const quoteCompensationBalance = form.compensationBalance
  const quoteProviderCount = ids.length
  const activeDiscount = discountRead.key === discountReadKey ? discountRead : null
  const discountLegacy = !!load.data?.service && (!!load.data.service.experience_kind || load.data.service.service_type === "EXPERIENCE")
  const discountState = !load.data?.service ? ("loading" as const) : discountLegacy ? ("legacy" as const) : activeDiscount ? activeDiscount.state : ("loading" as const)
  const discountPreview = activeDiscount ? activeDiscount.preview : { options: [], units: COIN_UNIT }
  const discountKey = activeDiscount ? activeDiscount.selectedKey : ""
  const discountError = activeDiscount ? activeDiscount.error : ""
  // 组合状态按读取 key 落位：不同 key 的结果互不覆盖，key 没变就合并到已有状态上。
  const setDiscount = useCallback((key: string, next: Partial<{ state: "loading" | "legacy" | "ready" | "error"; preview: { options: Row[]; units: CoinUnitsPerCoin }; selectedKey: string; error: string }>) =>
    setDiscountRead((current: typeof discountRead) => ({
      ...(current.key === key ? current : { key, state: "loading" as const, preview: { options: [], units: COIN_UNIT }, selectedKey: "", error: "" }),
      ...next,
    })), [])
  const service = load.data?.service,
    limit = providerLimit(service),
    discountOptions = discountPreview.options,
    shortcutGender =
      service?.service_type === "COMPANION" ? form.gender : "ANY",
    payload = useMemo(() => {
      const result: Row = {
        dispatch_route: ids.length ? "PUBLIC" : form.dispatch,
        dispatch_mode:
          !ids.length && limit === 1 && form.dispatch === "PUBLIC"
            ? form.mode
            : "BOSS_SELECT",
        service_id: Number(serviceId),
        game_rounds: Number(form.rounds),
        game_region: String(form.region).trim(),
        game_nickname: String(form.nickname).trim(),
        game_uid: String(form.uid).trim(),
        remark: String(form.remark).trim(),
      }
      if (service?.service_type === "COMPANION")
        result.provider_gender = form.gender
      if (ids.length) Object.assign(result, checkoutProviderFields(ids, limit))
      const selectedDiscount = discountOptions.find((option) => option.key === discountKey)
      if (discountState === "ready" && selectedDiscount) result.discount_selection_token = selectedDiscount.selection_token
      else if (discountState !== "ready" && Number(form.coupon)) result.user_coupon_id = Number(form.coupon)
      if (Number(form.contact)) result.support_contact_id = Number(form.contact)
      if (fundingEnabled) {
        result.gift_balance_amount = Number(form.giftBalance || 0) * fundingUnits
        result.compensation_balance_amount = Number(form.compensationBalance || 0) * fundingUnits
        if (fundingUnits === HUNDREDTH_COIN_UNIT) result.coin_units_per_coin = fundingUnits
      }
      return result
    }, [form, ids, serviceId, service, limit, fundingEnabled, fundingUnits, discountState, discountOptions, discountKey])
  const payloadKey = useMemo(() => JSON.stringify(payload), [payload])
  // 报价、报价错误按"下单参数 + 套餐读取结果 + 优惠组合状态"这条读取 key 落位：条件一变旧结果自然回落为 null，
  // 不必在 effect 里同步清空；"取不到报价原因"（充值金额不合规等）在每个 key 内只提示一次。
  const quoteKey = `${payloadKey}|${load.data ? "1" : ""}|${load.loading}|${load.error}|${discountState}`
  const quote = quoteDraft && quoteDraft.key === quoteKey ? quoteDraft.value : null
  const quoteUnits = quote?.coin_units_per_coin ?? COIN_UNIT
  const quoteErrorState = quoteErrorDraft && quoteErrorDraft.key === quoteKey ? quoteErrorDraft.value : ""
  const quoteError = quoteErrorState
  // 报价与报价错误都按读取 key 落位：不同 key 的结果互不覆盖，key 没变就替换。
  const setQuote = useCallback((key: string, value: Row | null) => setQuoteDraft({ key, value }), [])
  const setQuoteError = useCallback((key: string, value: string | ((old: string) => string)) => setQuoteErrorDraft((current: { key: string; value: string } | null) => ({ key, value: typeof value === "function" ? value(current?.key === key ? current.value : "") : value })), [])
  const selectedCardId = cardPick.scope === checkoutScope ? cardPick.cardId : null
  const storeCards = cardLoad.error ? null : cardLoad.data
  const selectedDiscountOption = discountOptions.find((option) => option.key === discountKey)
  const cardCouponSelected = discountState === "ready"
    ? selectedDiscountOption?.coupon_id != null
    : Number(form.coupon) > 0
  const cardFundingSelected = fundingEnabled && [form.giftBalance, form.compensationBalance].some((value) => {
    const text = String(value ?? "").trim()
    if (!text) return false
    return !/^\d+$/.test(text) || Number(text) !== 0
  })
  const cardPointsSelected = ("preview_points_hundredths" in payload) ||
    ("points_checkout_test_token" in payload) ||
    (quote != null && (quote.points_preview != null || quote.points_checkout_test_token != null))
  const cardOrder = evaluateStoreCardOrder({
    service: service ?? null,
    serviceId: Number(serviceId),
    providerCount: ids.length,
    quote: quote ?? null,
    quoteUnits,
    discountOptions: discountState === "ready" ? discountOptions : undefined,
    couponSelected: cardCouponSelected,
    fundingSelected: cardFundingSelected,
    pointsSelected: cardPointsSelected,
  })
  const cardOptions = storeCards ? evaluateStoreCards(storeCards, cardOrder, Number(serviceId)) : []
  const selectedCardOption = selectedCardId == null
    ? null
    : cardOptions.find((option) => option.cardId === selectedCardId) ?? null
  const cardMode = selectedCardId != null
  const activeCard: StoreCardOption | null =
    cardMode && !cardLoad.loading && !cardLoad.error && cardOrder.eligible &&
      selectedCardOption != null && selectedCardOption.eligible
      ? selectedCardOption
      : null
  const cardReason = !cardMode || activeCard
    ? ""
    : cardLoad.loading
      ? "正在核验店存卡…"
      : cardLoad.error
        ? cardLoad.error
        : !cardOrder.eligible
          ? cardOrder.reason
          : !selectedCardOption
            ? "所选店存卡不在本店当前列表，请重新选择"
            : selectedCardOption.reason || "所选店存卡暂不可用"
  const showStoreCardPicker = cardOrder.eligible || cardMode
  function selectStoreCard(cardId: number | null) {
    setCardPick({ scope: checkoutScope, cardId })
  }
  const shortcuts = useLoad(
    () =>
      serviceId
        ? api.get<any>(
            queryUrl("/users/escorts/", {
              shortcuts: 1,
              service_item: serviceId,
              gender: shortcutGender,
            })
          )
        : Promise.resolve({ recent: [], recommended: [] }),
    [serviceId, shortcutGender]
  )
  function chooseShortcut(provider: Row) {
    if (!provider.can_order) {
      toast.error("该陪玩暂不可接此单，请重新选择")
      return
    }
    if (ids.includes(provider.id))
      setIds((current) => current.filter((id) => id !== provider.id))
    else if (limit === 1) setIds([provider.id])
    else if (ids.length < limit) setIds((current) => [...current, provider.id])
    else toast.error("已选齐两位陪玩，请先取消一位再选择")
  }
  // 读取到套餐后校正表单：读取 key 变了才填默认资料并把固定局数收为 1；性别与固定局数随时按套餐校正。
  const loadKey = load.data ? String(load.data.service.id ?? "") + ":" + ids.join(",") + ":" + form.gender : ""
  const [adjustKey, setAdjustKey] = useState("")
  const coupons = load.data?.coupons
  useEffect(() => {
    if (!load.data) return
    const current = load.data
    const switched = adjustKey !== loadKey
    if (switched) {
      // 套餐读取回来后把资料/局数/优惠券同步进本地表单，属于外部读取结果同步，没有渲染期派生写法。
      // eslint-disable-next-line react-hooks/set-state-in-effect -- 套餐读取结果同步进本地表单
      setAdjustKey(loadKey)
      const profile =
        rows(current.me.game_profiles).find(
          (item) => item.game_category === current.service.game_category
        ) || {}
      setForm((value) => ({
        ...value,
        region: value.region || profile.region || "",
        nickname: value.nickname || profile.nickname || "",
        uid: value.uid || profile.uid || "",
        rounds: fixedRounds(current.service) ? 1 : value.rounds,
      }))
    }
    if (current.service.service_type !== "COMPANION" && form.gender !== "ANY")
      setForm((value) => ({ ...value, gender: "ANY" }))
    if (!switched && fixedRounds(current.service))
      // 固定局数的套餐只允许 1 局
      setForm((value) =>
        Number(value.rounds) === 1 ? value : { ...value, rounds: 1 }
      )
    if (
      Number(form.coupon) &&
      !current.coupons.some((item) => item.id === Number(form.coupon))
    ) {
      setForm((value) => ({ ...value, coupon: 0 }))
      setQuoteErrorDraft({ key: quoteKey, value: "所选优惠券已不可用，请核对新报价" })
    }
    if (
      ["NEW_VALUE", "DAILY_VALUE"].includes(current.service.experience_kind) &&
      !Number(form.coupon) &&
      current.coupons.length
    ) {
      const firstCoupon = current.coupons[0]
      setForm((value) => ({ ...value, coupon: firstCoupon ? firstCoupon.id : "" }))
    }
    // 加进依赖的只有 loadKey/adjustKey/quoteKey/coupons：loadKey 是字符串且取值有限，
    // adjustKey 在校正后即等于 loadKey，不会自激；form 只作为 setForm 的入参读取，
    // 放进依赖会在加载后每次输入都重放校正，与改动前的行为不一致。
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 由 loadKey 驱动的一次性校正，form 只作入参
  }, [loadKey, adjustKey, quoteKey, coupons])
  useEffect(() => {
    try {
      sessionStorage.setItem(
        draftKey,
        JSON.stringify({ ...form, provider_ids: ids.join(",") })
      )
    } catch {
      /* A draft is optional; transaction credentials are persisted separately before writes. */
    }
  }, [form, ids, draftKey])
  useEffect(() => {
    // 套餐与局数已并进 discountReadKey，这里只判断有没有套餐；体验单/体验价为固定专价，读取期直接按 legacy 派生。
    if (!service) return
    const seq = ++discountSeq.current
    if (service.experience_kind || service.service_type === "EXPERIENCE") return
    api.post<any>("/orders/discount-options-preview/", {service_id:Number(discountReadKey.split(":")[0]), game_rounds:Number(discountReadKey.split(":")[1])})
      .then(result => {
        if (seq !== discountSeq.current) return
        if (!result.applicable || !result.payment_selection_enabled) { setDiscount(discountReadKey, { state: "legacy" }); return }
        if (!Array.isArray(result.options) || !result.options.some((item:Row) => item.key === result.recommended_key && item.selection_token))
          throw new Error("优惠组合无法确认，请重新进入页面")
        const units = result.coin_units_per_coin ?? COIN_UNIT
        if (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) throw new Error("优惠组合金额单位无法确认，请重试")
        setDiscount(discountReadKey, { state: "ready", preview: { options: result.options, units }, selectedKey: result.recommended_key })
      })
      .catch((error: any) => {
        if (seq !== discountSeq.current) return
        if (error?.status === 404 && (!error.errorCode || error.errorCode === "DISCOUNT_PREVIEW_DISABLED")) setDiscount(discountReadKey, { state: "legacy" })
        else setDiscount(discountReadKey, { error: error.message || "优惠组合读取失败", state: "error" })
      })
    const ownSeq = seq
    return () => { if (discountSeq.current === ownSeq) discountSeq.current += 1 }
  }, [service, discountReadKey, setDiscount])
  useEffect(() => {
    // 条件变化后 quoteKey 随之变化，上一个报价在渲染期自动回落为 null，这里不必同步清空。
    if (!service || load.loading || load.error || discountState === "loading" || discountState === "error") return
    const seq = ++quoteSeq.current
    const timer = window.setTimeout(async () => {
      setQuoting(true)
      setQuoteError(quoteKey, "")
      try {
        if (
          !Number.isInteger(payload.game_rounds) ||
          payload.game_rounds < 1 ||
          payload.game_rounds > 99
        )
          throw new Error("购买数量须为 1 至 99 的整数")
        if (quoteProviderCount && quoteProviderCount !== quoteProviderLimit)
          throw new Error(`请选齐 ${quoteProviderLimit} 位陪玩，或改为平台安排`)
        if (load.data?.providers.some((item) => !item.can_order))
          throw new Error("所选陪玩当前不可接单，请重新选择")
        if (quoteFundingEnabled && [quoteGiftBalance, quoteCompensationBalance].some((value) =>
          !/^\d*$/.test(String(value)) || !Number.isSafeInteger(Number(value || 0) * quoteFundingUnits) ||
          Number(value || 0) * quoteFundingUnits > 2147483647 * (quoteFundingUnits / COIN_UNIT)))
          throw new Error("赠送和赔付余额须填写非负整数店币")
        const result = await api.post<any>("/orders/quote/", payload)
        if (seq === quoteSeq.current) {
          setFundingUnits(result.coin_units_per_coin === HUNDREDTH_COIN_UNIT ? HUNDREDTH_COIN_UNIT : COIN_UNIT)
          setFundingEnabled(result.funding_selection_enabled === true)
        }
        if (!quoteProviderCount && !validTimeout(result.pending_timeout_minutes))
          throw new Error("待接单时限无法确认，请刷新报价")
        if (seq === quoteSeq.current) setQuote(quoteKey, result)
      } catch (error: any) {
        if (seq === quoteSeq.current) {
          if (error?.errorCode === "WALLET_UNIT_CHANGED" && quoteFundingEnabled) setFundingEnabled(false)
          setQuoteError(quoteKey, error.message)
        }
      } finally {
        if (seq === quoteSeq.current) setQuoting(false)
      }
    }, 350)
    const ownSeq = seq
    return () => {
      if (quoteSeq.current === ownSeq) quoteSeq.current += 1
      window.clearTimeout(timer)
    }
  }, [payload, payloadKey, load.data, load.loading, load.error, discountState, quoteProviderLimit, quoteFundingEnabled, quoteFundingUnits, quoteGiftBalance, quoteCompensationBalance, quoteProviderCount, service, setQuote, setQuoteError, quoteKey])
  function update(key: string, value: any) {
    setQuote(quoteKey, null)
    setForm((current) => ({ ...current, [key]: value }))
  }
  function syncIntent() {
    try {
      setIntent(readIntent("order"))
    } catch {
      setStorageError(
        "无法读取上次下单凭证，请检查浏览器存储，或联系客服核对订单"
      )
    }
  }
  async function send(original: Intent) {
    if (!checkoutIntentMatchesPath(original.path, original.id, original.payload))
      throw new Error("原请求凭证不完整，请保留原请求并联系客服")
    const stored = readIntent("order")
    if (
      !stored ||
      stored.blocked === true ||
      stored.id !== original.id ||
      stored.path !== original.path ||
      !checkoutIntentMatchesPath(stored.path, stored.id, stored.payload)
    )
      throw new Error("原请求记录已变化，请保留原请求并核对")
    try {
      const result = await submitIntent("order", original, data => checkoutReceiptMatches(original, data))
      if (!result?.id) throw new Error("已收到下单响应，请在订单列表核对结果")
      sessionStorage.removeItem(draftKey)
      void navigate("/order-detail?id=" + result.id, { replace: true })
    } catch (error) {
      const code = (error as { errorCode?: string })?.errorCode
      if (code === "H5_ORDER_NOT_ALLOWED" || code === "H5_ENTITLEMENT_UNAVAILABLE") {
        setQuote(quoteKey, null)
        window.dispatchEvent(new Event("pilot:store-updated"))
      }
      if (code === "WALLET_UNIT_CHANGED" || code === "WALLET_PAYMENT_UNAVAILABLE") {
        storeIntent("order", null)
        setQuote(quoteKey, null)
        load.reload()
      }
      if (original.path === STORE_CARD_CREATE_PATH) cardLoad.reload()
      throw error
    } finally {
      syncIntent()
    }
  }
  async function resolve() {
    if (!intent) return
    const stored = readIntent("order")
    if (!stored || stored.id !== intent.id || stored.path !== intent.path) {
      syncIntent()
      throw new Error("原请求记录已变化，请重新核对")
    }
    const orderId = await resolveCheckoutRequest(stored)
    if (readIntent("order")?.id === stored.id) storeIntent("order", null)
    syncIntent()
    if (orderId === null) load.reload()
    else void navigate("/order-detail?id=" + orderId)
  }
  async function prepare() {
    if (!service || !quote || !load.data) return
    validateAccountFields(service, { game_region: String(form.region), game_nickname: String(form.nickname), game_uid: String(form.uid) })
    if (!load.data.traffic.self_order_enabled)
      throw new Error("自主下单暂时关闭，请联系客服")
    if (readIntent("order")) {
      syncIntent()
      throw new Error("请先核对上次订单")
    }
    const scopeAtStart = checkoutScopeKey()
    const cardModeAtStart = cardMode
    const selectedCardAtStart = selectedCardId
    const [current, latest, latestCardsRaw] = await Promise.all([
      api.get<any>(`/orders/services/${serviceId}/`),
      api.post<any>("/orders/quote/", payload),
      cardModeAtStart ? api.get<unknown>(STORE_CARD_LIST_PATH) : Promise.resolve(null),
    ])
    if (checkoutScopeKey() !== scopeAtStart)
      throw new Error("门店或账号已切换，请重新核对待支付信息")
    if (JSON.stringify(current.account_fields) !== JSON.stringify(service.account_fields))
      throw new Error("游戏资料要求已变化，请刷新页面重新核对")
    validateAccountFields(current, { game_region: String(form.region), game_nickname: String(form.nickname), game_uid: String(form.uid) })
    const unitPrice = legacyServiceUnitPrice(current.unit_price, current.coin_units_per_coin)
    if (
      providerLimit(current) !== limit ||
      unitPrice !== legacyServiceUnitPrice(service.unit_price, service.coin_units_per_coin) ||
      serviceTerms.some((key) => current[key] !== service[key])
    )
      throw new Error("套餐内容已变化，请刷新报价后重新确认")
    const fields = [
      "original_amount",
      "boss_discount",
      "promo_discount",
      "coupon_discount",
    ]
    const latestUnits = latest.coin_units_per_coin ?? COIN_UNIT
    if (latestUnits !== quoteUnits)
      throw new Error("钱包记账单位已变化，请刷新后重新确认")
    if (
      latest.amount !== quote.amount ||
      latest.funding_selection_enabled !== quote.funding_selection_enabled ||
      fields.some((key) => latest[key] !== quote[key])
    )
      throw new Error("价格或优惠已变化，请刷新报价后重新确认")
    const expectedService = expectedServiceTerms(current, unitPrice)
    const arrangement = ids.length
      ? `已指定 ${load.data.providers.map((item) => formatProviderName(item.nickname, store.provider_name_prefix)).join("、")}`
      : form.dispatch === "STAFF"
        ? `等待客服指定 ${limit} 位陪玩，不进入公开接单池`
        : limit === 2
          ? "符合条件的陪玩组队报名，由你在订单详情选人"
          : form.mode === "AUTO_GRAB"
            ? "符合条件的陪玩直接接单"
            : "陪玩报名后，由你在订单详情选人"
    if (cardModeAtStart) {
      const chosenProviderId = ids[0]
      if (chosenProviderId == null) throw new Error("请先指定一名陪玩")
      if (selectedCardAtStart == null) throw new Error("请选择本人本店店存卡")
      const providerId: number = chosenProviderId
      const selectedCardIdToPay: number = selectedCardAtStart
      const freshCards = parseStoreCardList(latestCardsRaw)
      if (!freshCards) throw new Error("暂时无法核对店存卡列表，请重试。")
      const freshOrder = evaluateStoreCardOrder({
        service: current,
        serviceId: Number(serviceId),
        providerCount: ids.length,
        quote: latest,
        quoteUnits: latestUnits,
        discountOptions: discountState === "ready" ? discountOptions : undefined,
        couponSelected: cardCouponSelected,
        fundingSelected: cardFundingSelected,
        pointsSelected: cardPointsSelected,
      })
      if (!freshOrder.eligible) throw new Error(freshOrder.reason)
      const freshOption = evaluateStoreCards(freshCards, freshOrder, Number(serviceId))
        .find((option) => option.cardId === selectedCardIdToPay)
      if (!freshOption) throw new Error("所选店存卡不在本店当前列表，请重新选择")
      if (!freshOption.eligible) throw new Error(freshOption.reason || "所选店存卡暂不可用")
      const cardAmount = freshOption.amount
      const originalAmount = freshOption.originalAmount
      const cardBalance = freshOption.balanceHundredths
      if (cardAmount == null || originalAmount == null || cardBalance == null)
        throw new Error("店存卡金额待核对，请重试")
      if (activeCard && activeCard.amount !== cardAmount)
        throw new Error("店存卡预计卡价已变化，请刷新后重新确认")
      cardLoad.setData(freshCards)
      confirm({
        title: "确认店存卡支付",
        description: (
          <>
            <p>
              {current.name} · {form.rounds} {current.price_unit || "份"}
            </p>
            <p>卡号 {freshOption.cardId} · 卡内余额 {money(cardBalance, HUNDREDTH_COIN_UNIT)} {coinText(" 浪花")}</p>
            <p>原价 {money(originalAmount, COIN_UNIT)} {coinText(" 浪花")} · 预计实际卡价 {money(cardAmount, COIN_UNIT)} {coinText(" 浪花。")}</p>
            <p>{arrangement}。</p>
            <p>从店存卡本金扣款，不扣减钱包余额。</p>
          </>
        ),
        confirm: "确认店存卡支付",
        action: async () => {
          if (readIntent("order")) throw new Error("请先核对上次订单")
          const id = requestId("order")
          const cardPayload = buildStoreCardOrderPayload({
            clientRequestId: id,
            cardId: freshOption.cardId,
            expectedAmount: cardAmount,
            serviceId: Number(serviceId),
            providerId,
            gameRounds: Number(form.rounds),
            expectedService,
            expectedQuote: {
              original_amount: originalAmount,
              boss_discount: 0,
              promo_discount: 0,
              coupon_discount: 0,
            },
            supportContactId: Number(form.contact) > 0 ? Number(form.contact) : undefined,
            providerGender: String(form.gender || "ANY"),
            gameRegion: String(form.region).trim(),
            gameNickname: String(form.nickname).trim(),
            gameUid: String(form.uid).trim(),
            remark: String(form.remark).trim(),
          })
          const original: Intent = { id, path: STORE_CARD_CREATE_PATH, payload: cardPayload }
          storeIntent("order", original)
          setIntent(original)
          await send(original)
        },
      })
      return
    }
    if (!latest.balance_sufficient) throw new Error(latest.funding_error || "余额不足，请联系客服充值")
    if (
      !ids.length &&
      (!validTimeout(latest.pending_timeout_minutes) ||
        latest.pending_timeout_minutes !== quote.pending_timeout_minutes)
    )
      throw new Error("待接单时限已变化，请刷新报价后重新确认")
    const finalPayload: Row = {
      ...payload,
      expected_service: expectedService,
      expected_quote: Object.fromEntries(
        fields.map((key) => [key, latest[key]])
      ),
      expected_amount: latest.amount,
      ...(latestUnits !== COIN_UNIT ? { coin_units_per_coin: latestUnits } : {}),
      ...(!ids.length
        ? { expected_timeout_minutes: latest.pending_timeout_minutes }
        : {}),
    }
    confirm({
      title: latest.amount === 0 ? "确认下单" : "确认余额支付",
      description: (
        <>
          <p>
            {current.name} · {form.rounds} {current.price_unit || "份"}
          </p>
          <p>实付 {money(latest.amount, latestUnits)} {coinText(" 浪花。")}</p>
          {latest.funding_selection_enabled && <p>其中本金 {money(latest.amount - Number(payload.gift_balance_amount || 0) - Number(payload.compensation_balance_amount || 0), latestUnits)}、赠送 {money(payload.gift_balance_amount || 0, latestUnits)}、赔付 {money(payload.compensation_balance_amount || 0, latestUnits)} {coinUnit()}。</p>}
          <p>{arrangement}。</p>
          {!ids.length && (
            <p>
              待接单时限 {latest.pending_timeout_minutes}{" "}
              分钟。到期仍未安排将自动取消
              {latest.amount > 0 ? "并退回余额" : ""}。
            </p>
          )}
        </>
      ),
      confirm: latest.amount === 0 ? "确认下单" : "确认支付",
      action: async () => {
        if (readIntent("order")) throw new Error("请先核对上次订单")
        const original = {
          id: requestId("order"),
          path: createOrderPath,
          payload: finalPayload,
        }
        storeIntent("order", original)
        setIntent(original)
        await send(original)
      },
    })
  }
  return (
    <>
      <BackLink to={queryUrl("/service", { id: serviceId, provider_id: ids[0] || "", coupon_id: query.get("coupon_id") || "" })}>服务详情</BackLink>
      <Title title="确认下单" description="核对服务、游戏资料与实际应付金额" />
      <Pending
        busy={busy}
        intent={intent}
        retry={() => {
          if (intent) void run(() => send(intent), "").catch(() => {})
        }}
        resolve={() =>
          confirm({
            title: intent?.path === STORE_CARD_CREATE_PATH ? "核对上次店存卡下单" : "核对或停止上次下单",
            description: intent?.path === STORE_CARD_CREATE_PATH
              ? "将按原店存卡请求和请求编号核对结果，不会改用钱包余额重复付款。如已下单，将打开原订单。"
              : "如已下单，将打开原订单；如尚未下单，系统将停止原请求，随后可重新购买。",
            confirm: "确认核对",
            action: resolve,
          })
        }
      />
      {storageError && (
        <div role="alert" className="boss-feedback error">
          {storageError}
        </div>
      )}
      {load.data && !load.data.traffic.self_order_enabled && <div className="boss-feedback error" role="alert"><p>自主下单暂时关闭，请联系客服。</p><Button asChild variant="outline"><Link to="/support">联系客服</Link></Button></div>}
      <State {...load}>
        {service && (
          <div className="boss-columns boss-checkout-layout">
            <section className="boss-checkout-service-context"><div className="boss-section-heading"><div><h2>本单服务</h2><p>服务与规格来自上一步选择</p></div></div><div className="boss-checkout-service-card"><span><Gamepad2 size={24} /></span><div><h3>{service.name}</h3><p>{[service.catalog_variant, service.platform_name, service.security_level_name, service.provider_requirement?.label || service.required_level_name].filter(Boolean).join(" · ")}</p></div><strong>{money(service.price, service.coin_units_per_coin)}<small>{coinUnit()} / {service.price_unit || "份"}</small></strong></div></section>
            <div>
              <Panel title="服务与安排">
                <Info
                  entries={[
                    ["服务", service.name],
                    [
                      "规格",
                      [
                        service.platform_name,
                        service.security_level_name,
                        service.catalog_variant,
                      ]
                        .filter(Boolean)
                        .join(" · "),
                    ],
                    [
                      "接单资格",
                      service.provider_requirement?.label ||
                        service.required_level_name,
                    ],
                    ["套餐人数", limit + " 位"],
                  ]}
                />
                <div className="boss-form" style={{ marginTop: 20 }}>
                  <Field
                    label="购买数量"
                    type="number"
                    value={form.rounds}
                    onChange={(value) => update("rounds", value)}
                    min={1}
                    max={99}
                    disabled={fixedRounds(service) || busy}
                    hint={
                      fixedRounds(service)
                        ? "当前套餐按固定数量 1 购买"
                        : `单位：${service.price_unit || "份"}`
                    }
                  />
                  {service.service_type === "COMPANION" && (
                    <Choice
                      label="性别偏好"
                      value={form.gender}
                      onChange={(value) => {
                        update("gender", value)
                        setIds((current) =>
                          current.filter((id) =>
                            load.data?.providers.some(
                              (provider) =>
                                provider.id === id &&
                                (value === "ANY" || provider.gender === value)
                            )
                          )
                        )
                      }}
                      options={[
                        { value: "ANY", label: "不限" },
                        { value: "MALE", label: "男陪" },
                        { value: "FEMALE", label: "女陪" },
                      ]}
                    />
                  )}
                  <Info
                    entries={[
                      [
                        "所选陪玩",
                        load.data?.providers
                          .map((item) => formatProviderName(item.nickname, store.provider_name_prefix))
                          .join("、") || "由平台安排",
                      ],
                    ]}
                  />
                  <div className="boss-actions">
                    <Button asChild variant="outline">
                      <Link
                        to={queryUrl("/companion-picker", {
                          service_id: serviceId,
                          selected_provider_ids: ids.join(","),
                          provider_gender: form.gender,
                          coupon_id: form.coupon,
                        })}
                      >
                        挑选陪玩
                      </Link>
                    </Button>
                    {ids.length > 0 && (
                      <Button variant="ghost" onClick={() => setIds([])}>
                        取消指定陪玩
                      </Button>
                    )}
                  </div>
                  {!ids.length && (
                    <>
                      <Choice
                        label="派单方式"
                        value={form.dispatch}
                        onChange={(value) => update("dispatch", value)}
                        options={[
                          { value: "PUBLIC", label: "公开接单" },
                          { value: "STAFF", label: "客服派单" },
                        ]}
                      />
                      {form.dispatch === "PUBLIC" && limit === 1 && (
                        <Choice
                          label="公开接单方式"
                          value={form.mode}
                          onChange={(value) => update("mode", value)}
                          options={[
                            {
                              value: "BOSS_SELECT",
                              label: "陪玩报名，由我选人",
                            },
                            {
                              value: "AUTO_GRAB",
                              label: "符合条件的陪玩直接接单",
                            },
                          ]}
                        />
                      )}
                    </>
                  )}
                  {discountState === "ready" ? <Choice
                    label="优惠组合"
                    value={discountKey}
                    onChange={(value) => setDiscount(discountReadKey, { selectedKey: String(value) })}
                    options={discountOptions.map(item => ({value:item.key, label:`${item.label} · 实付 ${money(item.amount, discountPreview.units)} ${coinUnit()}${item.key === discountOptions[0]?.key ? "（推荐）" : ""}`}))}
                  /> : <Choice
                    label="优惠券"
                    value={form.coupon}
                    onChange={(value) => update("coupon", Number(value))}
                    options={[
                      ...(["NEW_VALUE", "DAILY_VALUE"].includes(
                        service.experience_kind
                      )
                        ? []
                        : [
                            {
                              value: 0,
                              label: service.experience_kind
                                ? "体验单专价，不参与活动"
                                : "不使用优惠券",
                            },
                          ]),
                      ...(load.data?.coupons || []).map((item) => ({
                        value: item.id,
                        label: `${item.name}${item.discount_type === "QUALIFICATION" ? " · 套餐资格券" : item.discount_type === "RATE" ? ` · ${item.discount_rate / 10}折` : ` · 减${money(item.amount, item.coin_units_per_coin)}${coinUnit()}`}`,
                      })),
                    ]}
                  />}
                  {discountState === "error" && <p role="alert">{discountError}</p>}
                  <Choice
                    label="订单客服"
                    value={form.contact}
                    onChange={(value) => update("contact", Number(value))}
                    options={[
                      { value: 0, label: "由平台安排客服" },
                      ...(load.data?.contacts || []).map((item) => ({
                        value: item.id,
                        label: item.name || item.nickname,
                      })),
                    ]}
                  />
                </div>
              </Panel>
              <Panel title="快捷挑选陪玩">
                <State compact {...shortcuts}>
                  {[
                    ["recent", "最近一起玩过"],
                    ["recommended", "平台推荐"],
                  ].map(([key = "", title]) => {
                    const candidates = rows(shortcuts.data?.[key])
                    return (
                    <div key={key}>
                      <h3>{title}</h3>
                      {candidates
                        .slice(0, 4)
                        .map((provider) => (
                          <div className="boss-list-row" key={provider.id}>
                            <Image
                              src={provider.avatar}
                              alt={provider.nickname}
                              className="boss-avatar"
                            />
                            <div>
                              <strong><ProviderName value={provider.nickname} /></strong>
                              <p className="boss-muted">
                                {provider.level_name || provider.rank}
                              </p>
                            </div>
                            <Button
                              className="right boss-choice-button"
                              aria-pressed={ids.includes(provider.id)}
                              variant={
                                ids.includes(provider.id)
                                  ? "secondary"
                                  : "outline"
                              }
                              disabled={
                                busy ||
                                shortcuts.loading ||
                                (!ids.includes(provider.id) &&
                                  !provider.can_order)
                              }
                              onClick={() => chooseShortcut(provider)}
                            >
                              {ids.includes(provider.id)
                                ? "已选，取消"
                                : "选择 TA"}
                            </Button>
                          </div>
                        ))}
                      {!candidates.length && (
                        <p className="boss-muted">
                          {key === "recent"
                            ? "暂无符合当前服务的最近陪玩"
                            : "暂无符合当前服务的推荐陪玩"}
                        </p>
                      )}
                    </div>
                    )
                  })}
                </State>
              </Panel>
              <Panel title="游戏资料">
                <div className="boss-form-grid">
                  <Field
                    label="游戏大区"
                    value={form.region}
                    onChange={(value) => update("region", value)}
                    required={requiredAccountFields(service)?.includes("game_region") === true}
                    maxLength={50}
                  />
                  <Field
                    label="游戏昵称"
                    value={form.nickname}
                    onChange={(value) => update("nickname", value)}
                    required={requiredAccountFields(service)?.includes("game_nickname") === true}
                    maxLength={50}
                  />
                  <Field
                    label="游戏 UID"
                    value={form.uid}
                    onChange={(value) => update("uid", value)}
                    required={requiredAccountFields(service)?.includes("game_uid") === true}
                    maxLength={50}
                  />
                  <Field
                    label="订单备注"
                    value={form.remark}
                    onChange={(value) => update("remark", value)}
                    multiline
                    maxLength={255}
                  />
                </div>
              </Panel>
            </div>
            {fundingEnabled && <Panel title="选择余额来源">
              <p className="boss-muted">赠送和赔付默认不使用，剩余金额由本金支付。</p>
              <div className="boss-form-grid">
                <Field label={`使用赠送（${coinUnit()}）`} value={form.giftBalance} onChange={(value) => update("giftBalance", value)} inputMode="numeric" />
                <Field label={`使用赔付（${coinUnit()}）`} value={form.compensationBalance} onChange={(value) => update("compensationBalance", value)} inputMode="numeric" />
              </div>
              {quote?.funding_error && <p role="status" className="text-sm">{quote.funding_error}</p>}
            </Panel>}
            <Panel icon={Ticket} title="本次报价" className="boss-checkout-quote">
              <State compact loading={quoting} error={quoteError} reload={load.reload}>
                {quote && (
                  <>
                    <Info
                      entries={[
                        ["原价", money(quote.original_amount, quoteUnits) + coinText(" 浪花")],
                        [
                          "会员优惠",
                          "−" + money(quote.boss_discount, quoteUnits) + coinText(" 浪花"),
                        ],
                        [
                          "活动优惠",
                          "−" + money(quote.promo_discount, quoteUnits) + coinText(" 浪花"),
                        ],
                        [
                          "优惠券",
                          "−" + money(quote.coupon_discount, quoteUnits) + coinText(" 浪花"),
                        ],
                        ["可用余额", money(quote.wallet_balance, quoteUnits) + coinText(" 浪花")],
                        ...(quote.funding_selection_enabled ? [
                          ["本金余额", money(quote.prepaid_balance, quoteUnits) + " " + coinUnit()],
                          ["赠送余额", money(quote.gift_balance, quoteUnits) + " " + coinUnit()],
                          ["赔付余额", money(quote.compensation_balance, quoteUnits) + " " + coinUnit()],
                        ] as [string, string][] : []),
                        [
                          "待接单时限",
                          !ids.length
                            ? quote.pending_timeout_minutes + " 分钟"
                            : undefined,
                        ],
                      ]}
                    />
                    <div className="boss-quote-total">
                      <span>{cardMode ? "店存卡预计实付" : "实付"}</span>
                      <strong>{cardMode ? (activeCard ? money(activeCard.amount, quoteUnits) : "待核") : money(quote.amount, quoteUnits)}<small>{coinUnit()}</small></strong>
                    </div>
                    {!cardMode && !quote.balance_sufficient && (
                      <p role="alert">所选余额不足，请调整赠送或赔付金额，或联系客服核对。</p>
                    )}
                  </>
                )}
              </State>
              {showStoreCardPicker && (
                <StoreCardPicker
                  order={cardOrder}
                  loading={cardLoad.loading}
                  error={cardLoad.error}
                  cards={storeCards}
                  options={cardOptions}
                  selectedCardId={selectedCardId}
                  cardReason={cardReason}
                  busy={busy}
                  onSelect={selectStoreCard}
                  onReload={cardLoad.reload}
                />
              )}
              <div className="boss-form boss-checkout-submit" style={{ marginTop: 20 }}>
                <div className="boss-checkout-submit-amount" role="status">
                  <span>{cardMode ? "店存卡预计实付" : "实际应付"}</span>
                  <strong>{quoting ? "核价中…" : cardMode ? (activeCard ? money(activeCard.amount, quoteUnits) : "待核价") : quote ? money(quote.amount, quoteUnits) : "待核价"}{(cardMode ? activeCard != null : !!quote) && !quoting && <small>{coinUnit()}</small>}</strong>
                </div>
                <Button
                  disabled={
                    busy ||
                    !quote ||
                    quoting ||
                    !!intent ||
                    !!storageError ||
                    load.loading ||
                    !!load.error ||
                    !load.data?.traffic.self_order_enabled ||
                    (cardMode ? activeCard == null : !quote.balance_sufficient)
                  }
                  onClick={() =>
                    void run(prepare, "").catch((error) => {
                      if (cardMode) cardLoad.reload()
                      setQuote(quoteKey, null)
                      setQuoteError(quoteKey, error.message)
                      syncIntent()
                    })
                  }
                >
                  {busy ? "正在核对…" : cardMode ? "核对并确认店存卡支付" : "核对并确认下单"}
                </Button>
              </div>
              <Button asChild variant={quote && !quote.balance_sufficient && !cardMode ? "default" : "ghost"} className="w-full"><Link to="/support?scene=recharge">联系客服充值</Link></Button>
              <Explanation title="余额与下单说明" returnLabel="返回确认下单">实际应付由当前服务、会员优惠、活动与优惠券共同核算，下单前请核对最新报价。余额不足时可联系客服充值。上次下单结果未确认时，请先核对原请求；不会自动重新下单。</Explanation>
            </Panel>
          </div>
        )}
      </State>
      {dialog}
    </>
  )
}
