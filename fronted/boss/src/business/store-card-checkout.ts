/**
 * 老板端即时单店存卡选择与恢复判断。
 *
 * 本文件只做无副作用的金额、资格和回执核对；最终价格、资格与扣款仍由
 * 后端 /orders/store-card/create/ 在事务锁内复算。金额单位按原接口保留：
 * 订单金额为十分位（10），店存卡余额与卡扣款为百分位（100）。
 */

export const STORE_CARD_LIST_PATH = "/wallet/store-cards/"
export const STORE_CARD_CREATE_PATH = "/orders/store-card/create/"
export const STORE_CARD_ORDER_UNITS = 10 as const
export const STORE_CARD_BALANCE_UNITS = 100 as const

const ORDINARY_CREATE_PATH = "/orders/create/"
const REASON_ORDER_DISCOUNT = "当前订单含优惠券或其他优惠，暂不可使用店存卡"
const REASON_POINTS = "含积分抵扣的订单暂不支持店存卡"

type UnknownRecord = Record<string, unknown>

export type StoreCardData = {
  card_id: number
  status: string
  balance: unknown
  coin_units_per_coin: unknown
  opening_terms: unknown
}

export type StoreCardTerms = {
  price_rate: number
  eligible_service_ids: number[]
}

export type StoreCardOrderInput = {
  service: UnknownRecord | null | undefined
  serviceId: number
  providerCount: number
  quote: UnknownRecord | null | undefined
  quoteUnits: number
  discountOptions?: readonly UnknownRecord[] | null
  couponSelected?: boolean
  fundingSelected?: boolean
  pointsSelected?: boolean
}

export type StoreCardOrderCheck = {
  eligible: boolean
  reason: string
  originalAmount: number | null
}

export type StoreCardOption = {
  cardId: number
  status: string
  balanceHundredths: number | null
  requiredHundredths: number | null
  amount: number | null
  originalAmount: number | null
  eligible: boolean
  reason: string
}

export type StoreCardPayloadInput = {
  clientRequestId: string
  cardId: number
  expectedAmount: number
  serviceId: number
  providerId: number
  gameRounds: number
  expectedService: UnknownRecord
  expectedQuote?: {
    original_amount: number
    boss_discount: number
    promo_discount: number
    coupon_discount: number
  }
  supportContactId?: number
  providerGender?: string
  gameRegion?: string
  gameNickname?: string
  gameUid?: string
  remark?: string
}

function record(value: unknown): value is UnknownRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function positiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

function nonnegativeInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

export function isCheckoutCreatePath(path: unknown): path is string {
  return path === ORDINARY_CREATE_PATH || path === STORE_CARD_CREATE_PATH
}

export function checkoutResolvePath(path: unknown): string | null {
  return isCheckoutCreatePath(path) ? `${path}resolve/` : null
}

function validCheckoutRequestId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    value.length <= 64 &&
    value === value.trim() &&
    !value.startsWith("auto:")
  )
}

/** Checks that a checkout intent's path, request number and payload belong together. */
export function checkoutIntentMatchesPath(path: unknown, id: unknown, payload: unknown): boolean {
  if (!isCheckoutCreatePath(path) || !validCheckoutRequestId(id) || !record(payload)) return false
  if (payload.client_request_id !== undefined && payload.client_request_id !== id) return false
  if (path === STORE_CARD_CREATE_PATH)
    return payload.client_request_id === id && positiveInt(payload.card_id)
  return !Object.hasOwn(payload, "card_id")
}

export function parseStoreCardList(value: unknown): StoreCardData[] | null {
  if (!Array.isArray(value)) return null
  const cards: StoreCardData[] = []
  const seen = new Set<number>()
  for (const item of value) {
    if (!record(item) || !positiveInt(item.card_id) || seen.has(item.card_id)) return null
    seen.add(item.card_id)
    cards.push({
      card_id: item.card_id,
      status: typeof item.status === "string" ? item.status : "",
      balance: item.balance,
      coin_units_per_coin: item.coin_units_per_coin,
      opening_terms: item.opening_terms,
    })
  }
  return cards
}

function parseStoreCardTerms(value: unknown): StoreCardTerms | null {
  if (
    !record(value) ||
    typeof value.price_rate !== "number" ||
    !Number.isSafeInteger(value.price_rate) ||
    value.price_rate < 0 ||
    value.price_rate > 100 ||
    !Array.isArray(value.eligible_service_ids) ||
    !value.eligible_service_ids.every((id) => positiveInt(id))
  )
    return null
  return {
    price_rate: value.price_rate,
    eligible_service_ids: [...value.eligible_service_ids],
  }
}

/** Matches orders.discount_options._rounded_price: ceil to the next whole order unit. */
export function storeCardPrice(originalAmount: unknown, priceRate: unknown): number | null {
  if (
    !positiveInt(originalAmount) ||
    typeof priceRate !== "number" ||
    !Number.isSafeInteger(priceRate) ||
    priceRate < 0 ||
    priceRate > 100
  )
    return null
  if (priceRate === 100) return originalAmount
  if (priceRate === 0) return null
  const numerator = originalAmount * priceRate + 100 * STORE_CARD_ORDER_UNITS - 1
  const denominator = 100 * STORE_CARD_ORDER_UNITS
  if (!Number.isSafeInteger(numerator) || !Number.isSafeInteger(denominator)) return null
  const amount = Math.floor(numerator / denominator) * STORE_CARD_ORDER_UNITS
  return Number.isSafeInteger(amount) && amount > 0 && amount <= originalAmount ? amount : null
}

export function storeCardRequiredHundredths(orderAmount: unknown): number | null {
  if (!positiveInt(orderAmount)) return null
  const factor = STORE_CARD_BALANCE_UNITS / STORE_CARD_ORDER_UNITS
  const amount = orderAmount * factor
  return Number.isSafeInteger(amount) && amount > 0 ? amount : null
}

function orderFail(reason: string): StoreCardOrderCheck {
  return { eligible: false, reason, originalAmount: null }
}

export function evaluateStoreCardOrder(input: StoreCardOrderInput): StoreCardOrderCheck {
  const service = input.service
  if (!service) return orderFail("服务信息尚未读取")
  if (service.service_type !== "COMPANION" || service.provider_kind !== "COMPANION")
    return orderFail("店存卡仅支持本店陪玩服务")
  if (
    Number(service.billing_provider_count) !== 1 ||
    Number(service.fulfillment_provider_count) !== 1
  )
    return orderFail("店存卡仅支持单人服务")
  if (
    service.purchase_mode !== "DIRECT" ||
    service.is_addon === true ||
    service.is_gift === true ||
    service.room_enabled === true
  )
    return orderFail("该服务暂不支持店存卡付款")
  if (
    Boolean(service.experience_kind) ||
    String(service.gameplay_theme || "").toLowerCase() === "experience"
  )
    return orderFail("体验单暂不支持店存卡付款")
  if (input.providerCount !== 1)
    return orderFail(input.providerCount === 0 ? "请先指定一名陪玩" : "店存卡仅支持指定一名陪玩")
  if (input.pointsSelected === true) return orderFail(REASON_POINTS)
  if (input.couponSelected === true) return orderFail("当前订单已选择优惠券，暂不可使用店存卡")
  if (input.fundingSelected === true)
    return orderFail("当前订单已选择赠送或赔付余额，暂不可使用店存卡")
  if (!record(input.quote)) return orderFail("正在核对待支付金额")
  const quote = input.quote
  if (
    input.quoteUnits !== STORE_CARD_ORDER_UNITS ||
    (quote.coin_units_per_coin !== undefined &&
      quote.coin_units_per_coin !== STORE_CARD_ORDER_UNITS)
  )
    return orderFail("当前订单金额单位暂不支持店存卡付款")
  if (quote.points_preview != null || quote.points_checkout_test_token != null)
    return orderFail(REASON_POINTS)
  if (
    quote.boss_discount !== 0 ||
    quote.promo_discount !== 0 ||
    quote.coupon_discount !== 0 ||
    quote.promotion != null ||
    quote.user_coupon_id != null
  )
    return orderFail(REASON_ORDER_DISCOUNT)
  if (
    !positiveInt(quote.original_amount) ||
    !positiveInt(quote.amount) ||
    quote.amount !== quote.original_amount
  )
    return orderFail("报价原价待核对")
  if (input.discountOptions) {
    for (const option of input.discountOptions) {
      if (!record(option)) return orderFail("优惠组合待核对")
      // 可用券本身不妨碍老板选择原价卡价，但会员或活动折扣会被后端自动带入原价单。
      if (option.coupon_id != null) continue
      if (
        (option.boss_discount !== undefined && option.boss_discount !== 0) ||
        (option.promo_discount !== undefined && option.promo_discount !== 0) ||
        (option.coupon_discount !== undefined && option.coupon_discount !== 0)
      )
        return orderFail("当前套餐存在会员或活动优惠，暂不可使用店存卡")
    }
  }
  return { eligible: true, reason: "", originalAmount: quote.original_amount }
}

export function evaluateStoreCard(
  card: StoreCardData,
  order: StoreCardOrderCheck,
  serviceId: number,
): StoreCardOption {
  const terms = parseStoreCardTerms(card.opening_terms)
  const originalAmount = order.originalAmount
  const amount =
    originalAmount != null && terms ? storeCardPrice(originalAmount, terms.price_rate) : null
  const requiredHundredths = amount != null ? storeCardRequiredHundredths(amount) : null
  const balanceHundredths =
    card.coin_units_per_coin === STORE_CARD_BALANCE_UNITS && nonnegativeInt(card.balance)
      ? card.balance
      : null
  const base: StoreCardOption = {
    cardId: card.card_id,
    status: card.status,
    balanceHundredths,
    requiredHundredths,
    amount,
    originalAmount,
    eligible: false,
    reason: "",
  }
  if (!order.eligible) return { ...base, reason: order.reason }
  if (!card.status) return { ...base, reason: "卡状态待核，暂不可付款" }
  if (card.status !== "ACTIVE")
    return {
      ...base,
      reason:
        card.status === "FROZEN"
          ? "卡已冻结，暂不可付款"
          : card.status === "CLOSED"
            ? "卡已退卡，不可付款"
            : "卡状态待核，暂不可付款",
    }
  if (!terms) return { ...base, reason: "开卡条款待核，暂不可付款" }
  if (!positiveInt(serviceId) || !terms.eligible_service_ids.includes(serviceId))
    return { ...base, reason: "本卡不适用于当前服务" }
  if (amount == null || requiredHundredths == null)
    return { ...base, reason: "本卡无法按开卡条款支付该服务" }
  if (balanceHundredths == null) return { ...base, reason: "卡余额待核，暂不可付款" }
  if (balanceHundredths < requiredHundredths) return { ...base, reason: "卡余额不足" }
  return { ...base, eligible: true, reason: "" }
}

export function evaluateStoreCards(
  cards: readonly StoreCardData[],
  order: StoreCardOrderCheck,
  serviceId: number,
): StoreCardOption[] {
  return cards.map((card) => evaluateStoreCard(card, order, serviceId))
}

export function buildStoreCardOrderPayload(input: StoreCardPayloadInput): UnknownRecord {
  const requestId = input.clientRequestId
  if (
    typeof requestId !== "string" ||
    !requestId ||
    requestId !== requestId.trim() ||
    requestId.length > 64 ||
    requestId.startsWith("auto:")
  )
    throw new Error("请提供有效的原交易编号")
  if (
    !positiveInt(input.cardId) ||
    !positiveInt(input.expectedAmount) ||
    !positiveInt(input.serviceId) ||
    !positiveInt(input.providerId) ||
    !positiveInt(input.gameRounds) ||
    input.gameRounds > 99
  )
    throw new Error("店存卡付款资料待核对")
  const expectedQuote = input.expectedQuote
  if (
    expectedQuote &&
    (!positiveInt(expectedQuote.original_amount) ||
      expectedQuote.boss_discount !== 0 ||
      expectedQuote.promo_discount !== 0 ||
      expectedQuote.coupon_discount !== 0)
  )
    throw new Error("店存卡原价或优惠待核对")
  const providerGender = input.providerGender || "ANY"
  if (!["ANY", "MALE", "FEMALE"].includes(providerGender))
    throw new Error("陪玩性别偏好待核对")
  if (
    input.supportContactId !== undefined &&
    (!positiveInt(input.supportContactId) || input.supportContactId > Number.MAX_SAFE_INTEGER)
  )
    throw new Error("客服资料待核对")
  return {
    card_id: input.cardId,
    client_request_id: requestId,
    service_id: input.serviceId,
    provider_id: input.providerId,
    dispatch_mode: "BOSS_SELECT",
    game_rounds: input.gameRounds,
    expected_amount: input.expectedAmount,
    coin_units_per_coin: STORE_CARD_ORDER_UNITS,
    ...(expectedQuote ? { expected_quote: expectedQuote } : {}),
    ...(input.supportContactId ? { support_contact_id: input.supportContactId } : {}),
    provider_gender: providerGender,
    game_region: input.gameRegion || "",
    game_nickname: input.gameNickname || "",
    game_uid: input.gameUid || "",
    remark: input.remark || "",
    expected_service: input.expectedService,
  }
}

export function storeCardReceiptMatches(
  payload: UnknownRecord,
  result: unknown,
): boolean {
  if (!record(result) || !positiveInt(result.id)) return false
  const cardId = payload.card_id
  const expectedAmount = payload.expected_amount
  if (
    !positiveInt(cardId) ||
    !positiveInt(expectedAmount) ||
    payload.coin_units_per_coin !== STORE_CARD_ORDER_UNITS
  )
    return false
  const debitedHundredths = storeCardRequiredHundredths(expectedAmount)
  if (debitedHundredths == null) return false
  if (result.amount !== expectedAmount) return false
  if (!positiveInt(result.original_amount) || result.original_amount < expectedAmount) return false
  const benefits = result.card_benefits
  if (
    !record(benefits) ||
    Object.keys(benefits).length !== 2 ||
    typeof benefits.vip_enabled !== "boolean" ||
    benefits.points_enabled !== false
  )
    return false
  const payment = result.payment
  if (!record(payment)) return false
  return (
    payment.source === "CARD_PRINCIPAL" &&
    payment.card_id === cardId &&
    payment.coin_units_per_coin === STORE_CARD_BALANCE_UNITS &&
    payment.amount === debitedHundredths &&
    positiveInt(payment.receipt_id)
  )
}
