import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"
import { createDomFixture, DomEvent } from "../../shared/tests/dom-fixture.ts"
import {
  buildStoreCardOrderPayload,
  evaluateStoreCard,
  evaluateStoreCardOrder,
} from "../src/business/store-card-checkout.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/checkout",
    href: "http://sl.pilot.localhost/boss/#/checkout",
  },
  globals: {
    history: { state: null, replaceState() {} },
    navigator: { onLine: true },
    CustomEvent: DomEvent,
  },
  windowProps: {
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { clearSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const ui = await server.ssrLoadModule("/src/business/ui.tsx")
const trial = await server.ssrLoadModule("/src/business/trial-flow.ts")
const { StoreCardPicker } = await server.ssrLoadModule("/src/business/store-card-picker.tsx")

const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

function loginBoss(id = 3, token = "boss-token") {
  persistSession("boss", {
    token,
    refresh: "boss-refresh",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function cardPayload() {
  return buildStoreCardOrderPayload({
    clientRequestId: "card-request-1",
    cardId: 7,
    expectedAmount: 1050,
    serviceId: 11,
    providerId: 21,
    gameRounds: 1,
    expectedService: { name: "陪玩", price_unit: "局", unit_price: 550 },
    expectedQuote: { original_amount: 1100, boss_discount: 0, promo_discount: 0, coupon_discount: 0 },
    providerGender: "FEMALE",
    gameRegion: "微信",
    gameNickname: "老板",
    gameUid: "1001",
    remark: "备注",
  })
}

function cardResult(overrides: Record<string, unknown> = {}) {
  return {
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
    ...overrides,
  }
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  })
}

test("店存卡原请求按原路径同号同内容核对，失败不回落普通下单", async () => {
  loginBoss()
  const payload = cardPayload()
  const intent = {
    id: "card-request-1",
    path: "/orders/store-card/create/",
    payload,
    attempted: true,
  }
  ui.storeIntent("order", intent)
  assert.deepEqual(trial.readSubmittedCheckoutIntent(), intent)
  assert.equal(trial.readSubmittedCheckoutIntent()?.path, "/orders/store-card/create/")

  ui.storeIntent("order", { ...intent, attempted: false })
  assert.equal(trial.readSubmittedCheckoutIntent(), null)
  ui.storeIntent("order", { ...intent, path: "/orders/create/" })
  assert.equal(trial.readSubmittedCheckoutIntent(), null)
  ui.storeIntent("order", intent)

  const calls: { url: string; body: Record<string, unknown> }[] = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    calls.push({ url, body: JSON.parse(String(init?.body)) as Record<string, unknown> })
    return jsonResponse({ code: 0, data: { status: "SEALED" } })
  }
  assert.equal(await trial.resolveCheckoutRequest(intent), null)
  assert.equal(calls.length, 1)
  assert.match(calls[0]!.url, /\/api\/orders\/store-card\/create\/resolve\/$/)
  assert.equal(calls[0]!.url.includes("/orders/create/resolve/"), false)
  assert.deepEqual(calls[0]!.body, {
    client_request_id: intent.id,
    payload: { ...payload, client_request_id: intent.id },
  })
  assert.equal(ui.readIntent("order")?.id, intent.id)

  globalThis.fetch = async () => jsonResponse({
    code: 0,
    data: { status: "COMMITTED", fundResult: { code: 0, data: cardResult() } },
  })
  assert.equal(await trial.resolveCheckoutRequest(intent), 99)

  globalThis.fetch = async () => jsonResponse({
    code: 0,
    data: {
      status: "COMMITTED",
      fundResult: { code: 0, data: cardResult({ amount: 1049 }) },
    },
  })
  await assert.rejects(trial.resolveCheckoutRequest(intent), /结果仍待核对/)
  assert.equal(ui.readIntent("order")?.id, intent.id)

  globalThis.fetch = async (input) => {
    calls.push({ url: String(input), body: {} })
    return jsonResponse({ code: 404, errorCode: "NOT_FOUND", msg: "Not found" }, 404)
  }
  const beforeMissing = calls.length
  await assert.rejects(trial.resolveCheckoutRequest(intent))
  assert.equal(calls.length, beforeMissing + 1)
  assert.match(calls.at(-1)!.url, /\/api\/orders\/store-card\/create\/resolve\/$/)
  assert.equal(ui.readIntent("order")?.id, intent.id)
})

test("错配路径、卡号或请求号在读取与核对入口都被拒绝并保留原凭证", async () => {
  loginBoss()
  const payload = cardPayload()
  const intent = {
    id: "card-request-1",
    path: "/orders/store-card/create/",
    payload,
    attempted: true,
  }
  const mismatched = [
    { ...intent, path: "/orders/create/" },
    { ...intent, payload: { ...payload, client_request_id: "card-request-2" } },
    { ...intent, payload: { ...payload, card_id: 0 } },
    {
      ...intent,
      payload: { service_id: 11, provider_id: 21, client_request_id: intent.id },
    },
  ]
  for (const bad of mismatched) {
    ui.storeIntent("order", bad)
    assert.equal(trial.readSubmittedCheckoutIntent(), null)
    assert.deepEqual(ui.readIntent("order"), bad)
    let called = false
    globalThis.fetch = async () => {
      called = true
      return jsonResponse({ code: 0, data: { status: "SEALED" } })
    }
    await assert.rejects(trial.resolveCheckoutRequest(bad), /原请求凭证不完整/)
    assert.equal(called, false)
    assert.deepEqual(ui.readIntent("order"), bad)
  }

  const ordinary = {
    id: "ordinary-request-1",
    path: "/orders/create/",
    payload: {
      service_id: 11,
      provider_id: 21,
      dispatch_mode: "BOSS_SELECT",
      game_rounds: 1,
      expected_amount: 1000,
      coin_units_per_coin: 10,
    },
    attempted: true,
  }
  ui.storeIntent("order", ordinary)
  let called = false
  globalThis.fetch = async () => {
    called = true
    return jsonResponse({ code: 0, data: { status: "SEALED" } })
  }
  await assert.rejects(
    trial.resolveCheckoutRequest({ ...ordinary, id: "ordinary-request-2" }),
    /原请求记录已变化/,
  )
  assert.equal(called, false)
  assert.deepEqual(ui.readIntent("order"), ordinary)
})

test("未选卡普通下单的核对路径和回执判断保持原样", async () => {
  loginBoss()
  const ordinary = {
    id: "ordinary-request-1",
    path: "/orders/create/",
    payload: {
      service_id: 11,
      provider_id: 21,
      dispatch_mode: "BOSS_SELECT",
      game_rounds: 1,
      expected_amount: 1000,
      coin_units_per_coin: 10,
    },
    attempted: true,
  }
  ui.storeIntent("order", ordinary)
  assert.equal(trial.readSubmittedCheckoutIntent()?.id, ordinary.id)
  const urls: string[] = []
  globalThis.fetch = async (input) => {
    urls.push(String(input))
    return jsonResponse({ code: 0, data: { status: "SEALED" } })
  }
  assert.equal(await trial.resolveCheckoutRequest(ordinary), null)
  assert.match(urls[0]!, /\/api\/orders\/create\/resolve\/$/)
  assert.equal(trial.checkoutReceiptMatches(ordinary, { id: 99 }), true)
  assert.equal(trial.checkoutReceiptMatches(ordinary, { id: 0 }), false)
  const precise = {
    ...ordinary,
    payload: { ...ordinary.payload, coin_units_per_coin: 100, expected_amount: 1000 },
  }
  assert.equal(trial.checkoutReceiptMatches(precise, { id: 99 }), false)
  assert.equal(trial.checkoutReceiptMatches(precise, {
    id: 99,
    payment: { coin_units_per_coin: 100, amount: 1000, transaction_id: 5 },
  }), true)
  assert.equal(trial.checkoutReceiptMatches(precise, {
    id: 99,
    payment: { coin_units_per_coin: 100, amount: 1000, transaction_id: 0 },
  }), false)
})

test("店存卡未知结果只重放原请求同号同内容，成功后清理并通知刷新", async () => {
  loginBoss()
  const payload = cardPayload()
  const intent = {
    id: "card-request-1",
    path: "/orders/store-card/create/",
    payload,
    attempted: true,
  }
  ui.storeIntent("order", intent)
  const calls: { url: string; body: Record<string, unknown> }[] = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    calls.push({ url, body: JSON.parse(String(init?.body)) as Record<string, unknown> })
    return jsonResponse({
      code: 409,
      errorCode: "FUND_ALREADY_PROCESSED",
      msg: "已恢复上次操作结果，本次未重复扣款",
      fundResult: { code: 0, data: cardResult() },
    }, 409)
  }
  const changed: number[] = []
  const win = fixture.window as { addEventListener: (type: string, listener: () => void) => void }
  win.addEventListener("boss:changed", () => changed.push(1))
  const result = await ui.submitIntent(
    "order",
    intent,
    (data: Record<string, unknown>) => trial.checkoutReceiptMatches(intent, data),
  )
  assert.equal(result.id, 99)
  assert.equal(calls.length, 1)
  assert.match(calls[0]!.url, /\/api\/orders\/store-card\/create\/$/)
  assert.equal(calls[0]!.body.client_request_id, intent.id)
  assert.deepEqual(calls[0]!.body, { ...payload, client_request_id: intent.id })
  assert.equal(ui.readIntent("order"), null)
  assert.equal(changed.length, 1)

  ui.storeIntent("order", intent)
  globalThis.fetch = async () => jsonResponse({
    code: 409,
    errorCode: "FUND_ALREADY_PROCESSED",
    msg: "已恢复上次操作结果，本次未重复扣款",
    fundResult: { code: 0, data: cardResult({ payment: { ...cardResult().payment, amount: 10501 } }) },
  }, 409)
  await assert.rejects(
    ui.submitIntent("order", intent, (data: Record<string, unknown>) => trial.checkoutReceiptMatches(intent, data)),
    /原付款回执待核对/,
  )
  assert.equal(ui.readIntent("order")?.id, intent.id)
  assert.equal(calls.length, 1)
})

test("店存卡选择器显示卡号、余额、卡价和原价，禁用卡给出原因", () => {
  const order = evaluateStoreCardOrder({
    service: {
      service_type: "COMPANION",
      provider_kind: "COMPANION",
      billing_provider_count: 1,
      fulfillment_provider_count: 1,
      purchase_mode: "DIRECT",
    },
    serviceId: 11,
    providerCount: 1,
    quote: {
      original_amount: 1100,
      amount: 1100,
      boss_discount: 0,
      promo_discount: 0,
      coupon_discount: 0,
      promotion: null,
      user_coupon_id: null,
      coin_units_per_coin: 10,
    },
    quoteUnits: 10,
  })
  const active = evaluateStoreCard({
    card_id: 7,
    status: "ACTIVE",
    balance: 10500,
    coin_units_per_coin: 100,
    opening_terms: { price_rate: 95, eligible_service_ids: [11] },
  }, order, 11)
  const frozen = evaluateStoreCard({
    card_id: 8,
    status: "FROZEN",
    balance: 10500,
    coin_units_per_coin: 100,
    opening_terms: { price_rate: 95, eligible_service_ids: [11] },
  }, order, 11)
  const markup = renderToStaticMarkup(createElement(StoreCardPicker, {
    order,
    loading: false,
    error: "",
    cards: [],
    options: [active, frozen],
    selectedCardId: null,
    cardReason: "",
    busy: false,
    onSelect: () => {},
    onReload: () => {},
  }))
  assert.match(markup, /卡号 7/)
  assert.match(markup, /余额 105 浪花/)
  assert.match(markup, /预计卡价 105 浪花/)
  assert.match(markup, /原价 110 浪花/)
  assert.match(markup, /卡已冻结，暂不可付款/)
  const activeInput = markup.match(/<input[^>]*value="7"[^>]*>/)?.[0] ?? ""
  const frozenInput = markup.match(/<input[^>]*value="8"[^>]*>/)?.[0] ?? ""
  const walletInput = markup.match(/<input[^>]*value="wallet"[^>]*>/)?.[0] ?? ""
  assert.ok(activeInput && !/disabled/.test(activeInput))
  assert.ok(frozenInput && /disabled/.test(frozenInput))
  assert.ok(walletInput && /checked/.test(walletInput))

  const loadingMarkup = renderToStaticMarkup(createElement(StoreCardPicker, {
    order,
    loading: true,
    error: "",
    cards: null,
    options: [],
    selectedCardId: null,
    cardReason: "",
    busy: false,
    onSelect: () => {},
    onReload: () => {},
  }))
  assert.match(loadingMarkup, /正在核验店存卡/)
  assert.doesNotMatch(loadingMarkup, /卡号 7/)

  const errorMarkup = renderToStaticMarkup(createElement(StoreCardPicker, {
    order,
    loading: false,
    error: "暂时无法核对店存卡列表，请重试。",
    cards: null,
    options: [],
    selectedCardId: null,
    cardReason: "",
    busy: false,
    onSelect: () => {},
    onReload: () => {},
  }))
  assert.match(errorMarkup, /role="alert"/)
  assert.match(errorMarkup, /暂时无法核对店存卡列表，请重试。/)
  assert.match(errorMarkup, /重试/)

  const blocked = evaluateStoreCardOrder({
    service: {
      service_type: "COMPANION",
      provider_kind: "COMPANION",
      billing_provider_count: 1,
      fulfillment_provider_count: 1,
      purchase_mode: "DIRECT",
    },
    serviceId: 11,
    providerCount: 0,
    quote: {
      original_amount: 1100,
      amount: 1100,
      boss_discount: 0,
      promo_discount: 0,
      coupon_discount: 0,
      promotion: null,
      user_coupon_id: null,
      coin_units_per_coin: 10,
    },
    quoteUnits: 10,
  })
  const blockedMarkup = renderToStaticMarkup(createElement(StoreCardPicker, {
    order: blocked,
    loading: false,
    error: "",
    cards: [],
    options: [],
    selectedCardId: 8,
    cardReason: blocked.reason,
    busy: false,
    onSelect: () => {},
    onReload: () => {},
  }))
  assert.match(blockedMarkup, /当前不可使用店存卡：请先指定一名陪玩/)
  assert.match(blockedMarkup, /改用钱包余额/)
  assert.doesNotMatch(blockedMarkup, /卡号 7/)
})
