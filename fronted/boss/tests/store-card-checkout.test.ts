import assert from "node:assert/strict"
import test from "node:test"
import {
  buildStoreCardOrderPayload,
  checkoutResolvePath,
  evaluateStoreCard,
  evaluateStoreCardOrder,
  evaluateStoreCards,
  isCheckoutCreatePath,
  parseStoreCardList,
  STORE_CARD_BALANCE_UNITS,
  STORE_CARD_CREATE_PATH,
  STORE_CARD_LIST_PATH,
  STORE_CARD_ORDER_UNITS,
  storeCardPrice,
  storeCardReceiptMatches,
  storeCardRequiredHundredths,
  type StoreCardData,
  type StoreCardOrderInput,
} from "../src/business/store-card-checkout.ts"

const COIN_UNIT = 10

function service(overrides: Record<string, unknown> = {}) {
  return {
    id: 11,
    service_type: "COMPANION",
    provider_kind: "COMPANION",
    billing_provider_count: 1,
    fulfillment_provider_count: 1,
    purchase_mode: "DIRECT",
    is_addon: false,
    is_gift: false,
    experience_kind: "",
    gameplay_theme: "ranked",
    ...overrides,
  }
}

function quote(overrides: Record<string, unknown> = {}) {
  return {
    original_amount: 1100,
    amount: 1100,
    boss_discount: 0,
    promo_discount: 0,
    coupon_discount: 0,
    promotion: null,
    user_coupon_id: null,
    coin_units_per_coin: 10,
    balance_sufficient: false,
    ...overrides,
  }
}

function orderInput(overrides: Partial<StoreCardOrderInput> = {}): StoreCardOrderInput {
  return {
    service: service(),
    serviceId: 11,
    providerCount: 1,
    quote: quote(),
    quoteUnits: COIN_UNIT,
    discountOptions: [
      {
        key: "none",
        boss_discount: 0,
        promo_discount: 0,
        coupon_discount: 0,
        promotion_id: null,
        coupon_id: null,
      },
    ],
    couponSelected: false,
    fundingSelected: false,
    pointsSelected: false,
    ...overrides,
  }
}

function card(overrides: Record<string, unknown> = {}): StoreCardData {
  return {
    card_id: 7,
    status: "ACTIVE",
    balance: 10500,
    coin_units_per_coin: 100,
    opening_terms: {
      tier_id: 1,
      tier_version: 1,
      price_rate: 95,
      eligible_service_ids: [11],
    },
    ...overrides,
  } as StoreCardData
}

function evaluated(overrides: Record<string, unknown> = {}, order = evaluateStoreCardOrder(orderInput())) {
  return evaluateStoreCard(card(overrides), order, 11)
}

test("卡价严格按服务端 _rounded_price 向上取整到订单十分位", () => {
  assert.equal(STORE_CARD_ORDER_UNITS, 10)
  assert.equal(STORE_CARD_BALANCE_UNITS, 100)
  assert.equal(storeCardPrice(1100, 95), 1050)
  assert.equal(storeCardPrice(1000, 95), 950)
  assert.equal(storeCardPrice(1001, 95), 960)
  assert.equal(storeCardPrice(1000, 99), 990)
  assert.equal(storeCardPrice(10, 1), 10)
  assert.equal(storeCardPrice(1100, 100), 1100)
  for (const [original, rate] of [
    [1000, 0],
    [1000, 101],
    [1000, -1],
    [1000, 95.5],
    [1000, "95"],
    [0, 95],
    [-10, 95],
    [10.5, 95],
    ["1000", 95],
    [Number.MAX_SAFE_INTEGER, 99],
  ] as const) {
    assert.equal(storeCardPrice(original, rate), null, `${original}/${rate}`)
  }
})

test("卡余额按百分位与订单十分位原文核对，差百分之一也不足", () => {
  assert.equal(storeCardRequiredHundredths(1050), 10500)
  assert.equal(storeCardRequiredHundredths(0), null)
  assert.equal(storeCardRequiredHundredths(10.5), null)
  const enough = evaluated({ balance: 10500 }, evaluateStoreCardOrder(orderInput()))
  assert.deepEqual(
    [enough.eligible, enough.reason, enough.amount, enough.balanceHundredths],
    [true, "", 1050, 10500],
  )
  const short = evaluated({ balance: 10499 })
  assert.equal(short.eligible, false)
  assert.equal(short.reason, "卡余额不足")
  assert.equal(short.amount, 1050)
  for (const balance of [10500.5, -1, "10500", null]) {
    const invalid = evaluated({ balance })
    assert.equal(invalid.eligible, false)
    assert.equal(invalid.reason, "卡余额待核，暂不可付款")
  }
  const wrongUnits = evaluated({ coin_units_per_coin: 10 })
  assert.equal(wrongUnits.eligible, false)
  assert.equal(wrongUnits.reason, "卡余额待核，暂不可付款")
})

test("仅单人指定、卡可用范围、无券或其它优惠、无积分且原价单位匹配时可选卡", () => {
  const base = evaluateStoreCardOrder(orderInput())
  assert.deepEqual(base, { eligible: true, reason: "", originalAmount: 1100 })
  assert.equal(evaluateStoreCardOrder(orderInput({ providerCount: 0 })).reason, "请先指定一名陪玩")
  assert.equal(evaluateStoreCardOrder(orderInput({ providerCount: 2 })).reason, "店存卡仅支持指定一名陪玩")
  for (const [patch, reason] of [
    [{ service_type: "EXPERIENCE" }, "店存卡仅支持本店陪玩服务"],
    [{ provider_kind: "STAFF" }, "店存卡仅支持本店陪玩服务"],
    [{ billing_provider_count: 2 }, "店存卡仅支持单人服务"],
    [{ fulfillment_provider_count: 2 }, "店存卡仅支持单人服务"],
    [{ purchase_mode: "SELECT" }, "该服务暂不支持店存卡付款"],
    [{ is_addon: true }, "该服务暂不支持店存卡付款"],
    [{ is_gift: true }, "该服务暂不支持店存卡付款"],
    [{ room_enabled: true }, "该服务暂不支持店存卡付款"],
    [{ experience_kind: "NEW_VALUE" }, "体验单暂不支持店存卡付款"],
    [{ gameplay_theme: "EXPERIENCE" }, "体验单暂不支持店存卡付款"],
  ] as const) {
    assert.equal(evaluateStoreCardOrder(orderInput({ service: service(patch) })).reason, reason, JSON.stringify(patch))
  }
  for (const patch of [
    { boss_discount: 10 },
    { promo_discount: 10 },
    { coupon_discount: 10 },
    { promotion: { id: 1 } },
    { user_coupon_id: 2 },
  ]) {
    const result = evaluateStoreCardOrder(orderInput({ quote: quote(patch) }))
    assert.equal(result.eligible, false)
    assert.equal(result.reason, "当前订单含优惠券或其他优惠，暂不可使用店存卡")
  }
  assert.equal(evaluateStoreCardOrder(orderInput({ quote: quote({ amount: 1090 }) })).reason, "报价原价待核对")
  assert.equal(evaluateStoreCardOrder(orderInput({ quote: quote({ original_amount: 0, amount: 0 }) })).reason, "报价原价待核对")
  assert.equal(evaluateStoreCardOrder(orderInput({ quote: quote({ coin_units_per_coin: 100 }) })).reason, "当前订单金额单位暂不支持店存卡付款")
  assert.equal(evaluateStoreCardOrder(orderInput({ quoteUnits: 100 })).reason, "当前订单金额单位暂不支持店存卡付款")
  assert.equal(evaluateStoreCardOrder(orderInput({ couponSelected: true })).reason, "当前订单已选择优惠券，暂不可使用店存卡")
  assert.equal(evaluateStoreCardOrder(orderInput({ fundingSelected: true })).reason, "当前订单已选择赠送或赔付余额，暂不可使用店存卡")
  assert.equal(evaluateStoreCardOrder(orderInput({ pointsSelected: true })).reason, "含积分抵扣的订单暂不支持店存卡")
  assert.equal(evaluateStoreCardOrder(orderInput({ quote: quote({ points_preview: { applicable: true } }) })).reason, "含积分抵扣的订单暂不支持店存卡")
  const availableCoupon = evaluateStoreCardOrder(orderInput({
    discountOptions: [
      { key: "none", boss_discount: 0, promo_discount: 0, coupon_discount: 0, promotion_id: null, coupon_id: null },
      { key: "none|coupon:2", boss_discount: 0, promo_discount: 0, coupon_discount: 100, promotion_id: null, coupon_id: 2 },
    ],
  }))
  assert.equal(availableCoupon.eligible, true)
  for (const option of [
    { key: "vip", boss_discount: 10, promo_discount: 0, coupon_discount: 0, promotion_id: null, coupon_id: null },
    { key: "promotion:1", boss_discount: 0, promo_discount: 10, coupon_discount: 0, promotion_id: 1, coupon_id: null },
  ]) {
    const blocked = evaluateStoreCardOrder(orderInput({ discountOptions: [option] }))
    assert.equal(blocked.eligible, false)
    assert.equal(blocked.reason, "当前套餐存在会员或活动优惠，暂不可使用店存卡")
  }
  assert.equal(evaluateStoreCardOrder(orderInput({ service: null })).reason, "服务信息尚未读取")
  assert.equal(evaluateStoreCardOrder(orderInput({ quote: null })).reason, "正在核对待支付金额")
})

test("不适用卡保持禁用并逐项给出原因", () => {
  const order = evaluateStoreCardOrder(orderInput())
  assert.equal(evaluated({}, order).eligible, true)
  for (const [patch, reason] of [
    [{ status: "FROZEN" }, "卡已冻结，暂不可付款"],
    [{ status: "CLOSED" }, "卡已退卡，不可付款"],
    [{ status: "" }, "卡状态待核，暂不可付款"],
    [{ status: "UNKNOWN" }, "卡状态待核，暂不可付款"],
    [{ opening_terms: null }, "开卡条款待核，暂不可付款"],
    [{ opening_terms: { price_rate: 95, eligible_service_ids: "11" } }, "开卡条款待核，暂不可付款"],
    [{ opening_terms: { price_rate: 95, eligible_service_ids: [12] } }, "本卡不适用于当前服务"],
    [{ opening_terms: { price_rate: 0, eligible_service_ids: [11] } }, "本卡无法按开卡条款支付该服务"],
  ] as const) {
    const result = evaluated(patch, order)
    assert.equal(result.eligible, false, JSON.stringify(patch))
    assert.equal(result.reason, reason, JSON.stringify(patch))
  }
  const disabledOrder = evaluateStoreCardOrder(orderInput({ providerCount: 0 }))
  const cards = evaluateStoreCards([card(), card({ card_id: 8, status: "FROZEN" })], disabledOrder, 11)
  assert.deepEqual(cards.map((item) => [item.eligible, item.reason]), [
    [false, "请先指定一名陪玩"],
    [false, "请先指定一名陪玩"],
  ])
})

test("店存卡提交只含后端白名单字段、原价报价与支付单位", () => {
  const payload = buildStoreCardOrderPayload({
    clientRequestId: "card-request-1",
    cardId: 7,
    expectedAmount: 1050,
    serviceId: 11,
    providerId: 21,
    gameRounds: 2,
    expectedService: { name: "陪玩", price_unit: "局", unit_price: 550 },
    expectedQuote: { original_amount: 1100, boss_discount: 0, promo_discount: 0, coupon_discount: 0 },
    supportContactId: 3,
    providerGender: "FEMALE",
    gameRegion: "微信",
    gameNickname: "老板",
    gameUid: "1001",
    remark: "备注",
  })
  assert.deepEqual(Object.keys(payload).sort(), [
    "card_id",
    "client_request_id",
    "coin_units_per_coin",
    "dispatch_mode",
    "expected_amount",
    "expected_quote",
    "expected_service",
    "game_nickname",
    "game_region",
    "game_rounds",
    "game_uid",
    "provider_gender",
    "provider_id",
    "remark",
    "service_id",
    "support_contact_id",
  ])
  assert.equal(payload.card_id, 7)
  assert.equal(payload.client_request_id, "card-request-1")
  assert.equal(payload.dispatch_mode, "BOSS_SELECT")
  assert.equal(payload.expected_amount, 1050)
  assert.equal(payload.coin_units_per_coin, 10)
  assert.equal("dispatch_route" in payload, false)
  assert.equal("provider_ids" in payload, false)
  assert.equal("user_coupon_id" in payload, false)
  assert.equal("discount_selection_token" in payload, false)
  assert.equal("gift_balance_amount" in payload, false)
  assert.equal("compensation_balance_amount" in payload, false)
  assert.equal("points_checkout_test_token" in payload, false)
  const minimal = buildStoreCardOrderPayload({
    clientRequestId: "card-request-2",
    cardId: 7,
    expectedAmount: 1050,
    serviceId: 11,
    providerId: 21,
    gameRounds: 1,
    expectedService: { name: "陪玩" },
  })
  assert.equal("support_contact_id" in minimal, false)
  assert.equal("expected_quote" in minimal, false)
  assert.equal(minimal.provider_gender, "ANY")
  for (const bad of [
    { clientRequestId: "" },
    { clientRequestId: " padded " },
    { clientRequestId: "auto:reserved" },
    { clientRequestId: "a".repeat(65) },
    { cardId: 0 },
    { expectedAmount: 0 },
    { expectedAmount: 10.5 },
    { providerId: 0 },
    { gameRounds: 100 },
    { expectedQuote: { original_amount: 1100, boss_discount: 10, promo_discount: 0, coupon_discount: 0 } },
    { providerGender: "OTHER" },
  ]) {
    assert.throws(() => buildStoreCardOrderPayload({
      clientRequestId: "card-request-3",
      cardId: 7,
      expectedAmount: 1050,
      serviceId: 11,
      providerId: 21,
      gameRounds: 1,
      expectedService: { name: "陪玩" },
      ...bad,
    }))
  }
})

const cardPayload = buildStoreCardOrderPayload({
  clientRequestId: "card-request-4",
  cardId: 7,
  expectedAmount: 1050,
  serviceId: 11,
  providerId: 21,
  gameRounds: 1,
  expectedService: { name: "陪玩" },
})

test("店存卡回执同时核对订单金额与百分位卡扣款，不把分数或错卡当成功", () => {
  const valid = {
    id: 99,
    order_no: "ORD-1",
    amount: 1050,
    original_amount: 1100,
    card_benefits: { vip_enabled: true, points_enabled: false },
    payment: {
      source: "CARD_PRINCIPAL",
      card_id: 7,
      amount: 10500,
      coin_units_per_coin: 100,
      receipt_id: 12,
    },
  }
  assert.equal(storeCardReceiptMatches(cardPayload, valid), true)
  for (const damaged of [
    { ...valid, id: 0 },
    { ...valid, id: 99.5 },
    { ...valid, amount: 1049 },
    { ...valid, amount: 1050.5 },
    { ...valid, original_amount: 1049 },
    { ...valid, original_amount: 1100.5 },
    { ...valid, payment: null },
    { ...valid, payment: { ...valid.payment, source: "WALLET" } },
    { ...valid, payment: { ...valid.payment, card_id: 8 } },
    { ...valid, payment: { ...valid.payment, amount: 10501 } },
    { ...valid, payment: { ...valid.payment, amount: 10500.5 } },
    { ...valid, payment: { ...valid.payment, coin_units_per_coin: 10 } },
    { ...valid, payment: { ...valid.payment, receipt_id: 0 } },
    { ...valid, payment: { ...valid.payment, receipt_id: 12.5 } },
    { ...valid, card_benefits: null },
    { ...valid, card_benefits: { vip_enabled: true, points_enabled: true } },
    { ...valid, card_benefits: { vip_enabled: "yes", points_enabled: false } },
  ]) {
    assert.equal(storeCardReceiptMatches(cardPayload, damaged), false, JSON.stringify(damaged))
  }
  assert.equal(storeCardReceiptMatches({ ...cardPayload, coin_units_per_coin: 100 }, valid), false)
  assert.equal(storeCardReceiptMatches({ ...cardPayload, expected_amount: 0 }, valid), false)
  assert.equal(storeCardReceiptMatches(cardPayload, { id: 99 }), false)
})

test("店存卡固走独立路径，恢复地址不回落普通创建", () => {
  assert.equal(STORE_CARD_CREATE_PATH, "/orders/store-card/create/")
  assert.equal(STORE_CARD_LIST_PATH, "/wallet/store-cards/")
  assert.equal(isCheckoutCreatePath("/orders/create/"), true)
  assert.equal(isCheckoutCreatePath(STORE_CARD_CREATE_PATH), true)
  assert.equal(isCheckoutCreatePath("/orders/create/resolve/"), false)
  assert.equal(isCheckoutCreatePath("/orders/store-card/create/resolve/"), false)
  assert.equal(isCheckoutCreatePath(""), false)
  assert.equal(checkoutResolvePath("/orders/create/"), "/orders/create/resolve/")
  assert.equal(checkoutResolvePath(STORE_CARD_CREATE_PATH), "/orders/store-card/create/resolve/")
  assert.equal(checkoutResolvePath("/orders/create/resolve/"), null)
  assert.equal(checkoutResolvePath(""), null)
})

test("店存卡列表解析拒绝坏列表与重复卡号，保留原始金额供资格核对", () => {
  assert.deepEqual(parseStoreCardList([]), [])
  assert.deepEqual(parseStoreCardList([{
    card_id: 7,
    status: "ACTIVE",
    balance: 10500,
    coin_units_per_coin: 100,
    opening_terms: { price_rate: 95, eligible_service_ids: [11] },
    consumed_amount: 0,
  }]), [{
    card_id: 7,
    status: "ACTIVE",
    balance: 10500,
    coin_units_per_coin: 100,
    opening_terms: { price_rate: 95, eligible_service_ids: [11] },
  }])
  for (const value of [
    null,
    {},
    [{}],
    [{ card_id: 0 }],
    [{ card_id: 7 }, { card_id: 7 }],
    [{ card_id: 7.5 }],
    [{ card_id: "7" }],
  ]) {
    assert.equal(parseStoreCardList(value), null, JSON.stringify(value))
  }
})
