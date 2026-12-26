/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"

function storage() {
  const values = new Map<string, string>()
  return {
    get length() { return values.size },
    key: (index: number) => [...values.keys()][index] ?? null,
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  }
}

void test("pre-service reassignment keeps its original request until participants and payment are verified", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const { pendingReviews } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 38 } })
  const path = "/admin/orders/111/transfer/"
  const intent = { reason: "开工前改派", prestart_handoff: true, coin_units_per_coin: 100,
    client_request_id: "original-prestart-handoff", transfers: [{old_provider_id: 21, new_provider_id: 34}] }
  const original = {id: 17, order_id: 111, payment_id: 83, coin_units_per_coin: 100,
    client_request_id: intent.client_request_id, old_provider_account_id: 21, new_provider_account_id: 34}
  const submitted: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      submitted.push(JSON.parse(String(init?.body)))
      const data = {id: 111, prestart_handoff_receipt: submitted.length === 1 ? {...original, new_provider_account_id: 35} : original}
      return new Response(JSON.stringify({code: 0, data}), {status: 200, headers: {"Content-Type": "application/json"}})
    }
    await assert.rejects(reviewedFundRequest(path, intent, "capture"), /暂不可核对/)
    const pending = pendingReviews()[0]
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, intent)
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), {id: 111, prestart_handoff_receipt: original})
    assert.deepEqual(pendingReviews(), [])
    assert.deepEqual(submitted, [intent, intent])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a transfer penalty preserves its request until the original seat and debit agree", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const { pendingReviews } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 38 } })
  const path = "/admin/orders/111/transfer/"
  const intent = { client_request_id: "original-transfer-penalty", penalty_coin_units_per_coin: 100,
    transfers: [{old_provider_id: 21, new_provider_id: 34, penalty_amount: 100}] }
  const original = {order_id: 111, client_request_id: intent.client_request_id, coin_units_per_coin: 100, transfer_log_id: 29,
    penalties: [{seat_event_id: 17, dispose_id: 28, transaction_id: 83, account_id: 21, new_account_id: 34, amount: 100}]}
  const submitted: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      submitted.push(JSON.parse(String(init?.body)))
      const proof = submitted.length === 1 ? {...original, penalties: [{...original.penalties[0], amount: 10}]} : original
      return new Response(JSON.stringify({code: 0, data: {id: 111, transfer_penalty_receipt: proof}}),
        {status: 200, headers: {"Content-Type": "application/json"}})
    }
    await assert.rejects(reviewedFundRequest(path, intent, "capture"), /暂不可核对/)
    const pending = pendingReviews()[0]
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, intent)
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), {id: 111, transfer_penalty_receipt: original})
    assert.deepEqual(pendingReviews(), [])
    assert.deepEqual(submitted, [intent, intent])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a percentage wallet transfer verifies the settlement and any linked penalty", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const { pendingReviews } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 38 } })
  const path = "/admin/orders/111/transfer/"
  const intent = { client_request_id: "service-transfer-original", penalty_coin_units_per_coin: 100,
    transfers: [{old_provider_id: 21, new_provider_id: 34, penalty_amount: 0}] }
  const plain = {order_id: 111, client_request_id: intent.client_request_id, transfer_log_id: 29,
    operator_cycle: 1, event_id: 18}
  const combined = {...intent, client_request_id: "service-transfer-with-penalty", native_wallet_transfer: true,
    transfers: [{...intent.transfers[0], penalty_amount: 100}]}
  const native = {...plain, client_request_id: combined.client_request_id}
  const penalty = {order_id: 111, client_request_id: combined.client_request_id, coin_units_per_coin: 100,
    transfer_log_id: 29, operator_cycle: 1,
    penalties: [{seat_event_id: 17, dispose_id: 28, transaction_id: 83, account_id: 21, new_account_id: 34, amount: 100}]}
  const confirmed = {id: 111, native_transfer_receipt: native, transfer_penalty_receipt: penalty}
  const replies = [
    {id: 111, native_transfer_receipt: plain},
    {id: 111, transfer_penalty_receipt: penalty},
    {id: 111, native_transfer_receipt: native},
    {...confirmed, transfer_penalty_receipt: {...penalty, transfer_log_id: 30}},
    confirmed,
  ]
  const submitted: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      submitted.push(JSON.parse(String(init?.body)))
      return new Response(JSON.stringify({code: 0, data: replies.shift()}),
        {status: 200, headers: {"Content-Type": "application/json"}})
    }
    assert.deepEqual(await reviewedFundRequest(path, intent, "capture"), {id: 111, native_transfer_receipt: plain})
    assert.deepEqual(pendingReviews(), [])
    await assert.rejects(reviewedFundRequest(path, combined, "capture"), /暂不可核对/)
    for (let attempt = 0; attempt < 2; attempt++) {
      const queued = pendingReviews()[0]
      assert.ok(queued, "应留下一条待核对记录")
      assert.deepEqual(queued.originalPayload, combined)
      await assert.rejects(reviewedFundRequest(path, queued.originalPayload!, "resume"), /暂不可核对/)
    }
    const resumed = pendingReviews()[0]
    assert.ok(resumed, "应留下一条待核对记录")
    assert.deepEqual(await reviewedFundRequest(path, resumed.originalPayload!, "resume"), confirmed)
    assert.deepEqual(pendingReviews(), [])
    assert.deepEqual(submitted, [intent, combined, combined, combined, combined])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a mixed refund retains its original request until the wallet credit is verified", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { pendingMixedRefund, reviewedMixedRefund } = await import("./mixed-refund-review.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 39 } })
  const intent = { path: "/admin/aftersales/12/refund/", order_id: 82,
    plan_token: "confirmed-plan", reason: "按原资金批次退款", client_request_id: "original-refund",
    wallet_credit_amount: 10000, coin_units_per_coin: 100 as const }
  const posted: unknown[] = []
  const fetchBefore = globalThis.fetch
  const envelope = (data: unknown) => new Response(JSON.stringify({ code: 0, data }), {
    status: 200, headers: { "Content-Type": "application/json" },
  })
  try {
    const other = { ...intent, path: "/admin/aftersales/13/refund/", order_id: 84, client_request_id: "other-refund" }
    const refused = (status: number) => new Response(JSON.stringify({
      code: status, errorCode: "REFUND_PLAN_CHANGED",
    }), { status, headers: { "Content-Type": "application/json" } })
    globalThis.fetch = async () => refused(409)
    await assert.rejects(reviewedMixedRefund(other, false))
    assert.equal(pendingMixedRefund(84), null)
    globalThis.fetch = async () => refused(503)
    await assert.rejects(reviewedMixedRefund(other, false))
    assert.deepEqual(pendingMixedRefund(84), other)
    globalThis.fetch = async (_input, init) => init?.method === "POST" ? envelope({ id: 13 }) : refused(409)
    await assert.rejects(reviewedMixedRefund(other, true), /原订单读取失败/)
    assert.deepEqual(pendingMixedRefund(84), other)
    globalThis.fetch = async (_input, init) => {
      if (init?.method === "POST") {
        posted.push(JSON.parse(String(init.body)))
        return envelope({ id: 12 })
      }
      if (posted.length === 1) throw new TypeError("读取原订单时断线")
      const credit = { amount: 10000, coin_units_per_coin: posted.length === 2 ? 10 : 100, transaction_id: 79 }
      return envelope({ id: 82, refund_summary: { records: [{client_request_id: "original-refund", wallet_credit: credit}] } })
    }
    await assert.rejects(reviewedMixedRefund(intent, false))
    assert.deepEqual(pendingMixedRefund(82), intent)
    await assert.rejects(reviewedMixedRefund(pendingMixedRefund(82)!, true), /入账回执待核对/)
    assert.deepEqual(pendingMixedRefund(82), intent)
    await reviewedMixedRefund(pendingMixedRefund(82)!, true)
    assert.equal(pendingMixedRefund(82), null)
    const payload = { client_request_id: intent.client_request_id, plan_token: intent.plan_token, resolution: intent.reason }
    assert.deepEqual(posted, [payload, payload, payload])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a gift after-sale recovery submits the same explicit amount and verifies the wallet credit", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { pendingMixedRefund, reviewedMixedRefund } = await import("./mixed-refund-review.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 39 } })
  const intent = { path: "/admin/aftersales/12/refund/", order_id: 82, plan_token: "gift-partial-plan",
    reason: "按礼物原本金部分退款", client_request_id: "gift-partial", coin_units_per_coin: 100 as const,
    refund_amount: 500, wallet_credit_amount: 500 }
  const submitted: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      let data: unknown
      if (init?.method === "POST") {
        submitted.push(JSON.parse(String(init.body)))
        if (submitted.length === 1) throw new TypeError("连接断开")
        data = {id: 12}
      } else {
        data = {id: 82, refund_summary: {records: [{client_request_id: intent.client_request_id,
          wallet_credit: {amount: 500, transaction_id: 79, coin_units_per_coin: submitted.length === 2 ? 10 : 100}}]}}
      }
      return new Response(JSON.stringify({code: 0, data}), {status: 200, headers: {"Content-Type": "application/json"}})
    }
    await assert.rejects(reviewedMixedRefund(intent, false))
    assert.deepEqual(pendingMixedRefund(82), intent)
    await assert.rejects(reviewedMixedRefund(pendingMixedRefund(82)!, true), /入账回执待核对/)
    assert.deepEqual(pendingMixedRefund(82), intent)
    await reviewedMixedRefund(pendingMixedRefund(82)!, true)
    assert.equal(pendingMixedRefund(82), null)
    const payload = {client_request_id: intent.client_request_id, plan_token: intent.plan_token,
      resolution: intent.reason, refund_amount: 500, coin_units_per_coin: 100}
    assert.deepEqual(submitted, [payload, payload, payload])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a cutover gift quote supplies the original case and exact amount even without a rounding entry", async () => {
  const { giftWalletRefundQuote } = await import("./mixed-refund-review.ts")
  const quote = {
    refund_amount: 15990, coin_units_per_coin: 100, full_refund: true,
    gift_wallet_refund: { full_refund_only: true, aftersale_id: 12 },
  }
  assert.deepEqual(giftWalletRefundQuote(quote, true), { amount: 15990, fullRefundOnly: true, aftersaleId: 12 })
  assert.deepEqual(giftWalletRefundQuote({ ...quote, refund_amount: 500, full_refund: false,
    gift_wallet_refund: { full_refund_only: false, aftersale_id: null } }, true),
    { amount: 500, fullRefundOnly: false, aftersaleId: null })
  assert.equal(giftWalletRefundQuote({ refund_amount: 15990, coin_units_per_coin: 100 }, true), null)
  assert.throws(() => giftWalletRefundQuote({ ...quote, full_refund: false }, true), /待核对/)
  assert.throws(() => giftWalletRefundQuote({ ...quote, coin_units_per_coin: 10 }, true), /待核对/)
  assert.throws(() => giftWalletRefundQuote(quote, false), /待核对/)
})

void test("a points refund keeps the original request until both assets are verified", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { pendingMixedRefund, reviewedMixedRefund } = await import("./mixed-refund-review.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 40 } })
  const intent = { path: "/admin/orders/83/refund/", order_id: 83, plan_token: "confirmed-points-plan",
    reason: "退回原本金与积分", client_request_id: "original-points-refund", wallet_credit_amount: 40000,
    coin_units_per_coin: 100 as const, points_hundredths: 10000 }
  const submitted: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      submitted.push(JSON.parse(String(init?.body)))
      const credit = { amount: 40000, coin_units_per_coin: 100, transaction_id: 89 }
      const refund = { client_request_id: intent.client_request_id, wallet_credit: credit,
        points_return_hundredths: submitted.length === 1 ? null : 10000 }
      return new Response(JSON.stringify({code: 0, data: {id: 83, refund_summary: {records: [refund]}}}), {
        status: 200, headers: { "Content-Type": "application/json" },
      })
    }
    await assert.rejects(reviewedMixedRefund(intent, false), /入账回执待核对/)
    assert.deepEqual(pendingMixedRefund(83), intent)
    await reviewedMixedRefund(pendingMixedRefund(83)!, true)
    assert.equal(pendingMixedRefund(83), null)
    const payload = {client_request_id: intent.client_request_id, plan_token: intent.plan_token,
      reason: intent.reason, refund_amount: 40000, coin_units_per_coin: 100}
    assert.deepEqual(submitted, [payload, payload])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("pending precise adjustment resumes only its original request in the original store", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews, reviewActive, storeReviewKey, trackReview } = await import("./reviews.ts")
  const signIn = (store_slug: string, actor = 41) => persistSession("admin", {
    store_slug, token: "isolated-admin-session", user: { id: actor },
  })
  signIn("shenglang")
  const path = "/admin/wallets/63/adjust/"
  const input = { amount: -1, coin_units_per_coin: 100, balance_kind: "PREPAID", remark: "核对差额",
    client_request_id: "original-adjustment" }
  const id = input.client_request_id
  const description = { description: "钱包调账", path: "/transactions?wallet_id=63" }
  await assert.rejects(trackReview(path, description, id, async () => { throw new Error("断线") },
    { originalPayload: input, resume: false }), /断线/)
  const recorded = pendingReviews()[0]
  assert.ok(recorded, "应留下一条待核对记录")
  assert.deepEqual(recorded.originalPayload, input)

  const mustNotSend = async () => { assert.fail("变化后的请求不应发送") }
  await assert.rejects(trackReview(path, description, id, mustNotSend,
    { originalPayload: { ...input, amount: -2 }, resume: true }), /待核对/)
  await assert.rejects(trackReview(path, description, "changed-id", mustNotSend,
    { originalPayload: input, resume: true }), /待核对/)
  for (const [store, actor] of [["xinan", 41], ["shenglang", 42]] as const) {
    signIn(store, actor)
    assert.deepEqual(pendingReviews(), [])
    await assert.rejects(trackReview(path, description, id, mustNotSend,
      { originalPayload: input, resume: true }), /待核对/)
  }

  signIn("shenglang")
  const restored = pendingReviews()[0]
  assert.ok(restored, "应恢复原审核记录")
  assert.deepEqual(restored, recorded)
  await assert.rejects(trackReview(path, description, id, async () => { throw Object.assign(new Error("待复核"), { status: 403 }) },
    { originalPayload: restored.originalPayload!, resume: true }), /待复核/)
  assert.deepEqual(pendingReviews()[0], recorded)
  const transaction = await trackReview(path, description, id, async () => {
    assert.equal(reviewActive(storeReviewKey(path)), true)
    return 83
  }, { originalPayload: restored.originalPayload!, resume: true })
  assert.equal(transaction, 83)
  assert.deepEqual(pendingReviews(), [])
})

void test("a legacy adjustment keeps its original receipt unit after the wallet switches", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const { pendingReviews } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 41 } })
  const path = "/admin/wallets/63/adjust/"
  const original = { amount: 2, coin_units_per_coin: 10, balance_kind: "PREPAID", remark: "核对差额",
    client_request_id: "adjusted-before-conversion" }
  const receipt = { id: 63, transaction_id: 91, balance: 81, coin_units_per_coin: 10 }
  const fetchBefore = globalThis.fetch
  const submitted: unknown[] = []
  try {
    globalThis.fetch = async (_input, init) => {
      submitted.push(JSON.parse(String(init?.body)))
      const data = submitted.length === 1 ? {...receipt, balance: 810, coin_units_per_coin: 100} : receipt
      return new Response(JSON.stringify({code: 0, data}), {status: 200, headers: {"Content-Type": "application/json"}})
    }
    await assert.rejects(reviewedFundRequest(path, original, "capture"), /暂不可核对/)
    const pending = pendingReviews()[0]
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(submitted, [original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a wallet adjustment keeps an older unresolved request locked after upgrade", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const { pendingReviews, reviewDescriptor, trackReview } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 41 } })
  const path = "/admin/wallets/63/adjust/"
  await assert.rejects(trackReview(path, reviewDescriptor(path)!, "older-adjustment", async () => {
    throw new Error("断线")
  }), /断线/)
  const previous = pendingReviews()[0]
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async () => { assert.fail("原调账待核对时不能发送新调账") }
    await assert.rejects(reviewedFundRequest(path, { amount: 200, coin_units_per_coin: 100,
      client_request_id: "new-adjustment" }, "capture"), /待核对/)
    assert.deepEqual(pendingReviews(), [previous])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("staff checkout can refresh a refused quote and recover the original debit after reopening", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { dispatchPath, isDispatchQuoteConflict, reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 41 } })

  const old = { customer_id: 38, service_id: 21, expected_amount: 150, client_request_id: "original-dispatch" }
  const precise = { ...old, expected_amount: 1500, coin_units_per_coin: 100 }
  const receipt = { id: 571, customer: 38, service_item: 21, amount: 150,
    payment: { amount: 1500, coin_units_per_coin: 100, transaction_id: 871 } }
  const bodies: unknown[] = []
  const fetchBefore = globalThis.fetch
  const json = (body: unknown) => new Response(JSON.stringify(body), {
    status: 409, headers: { "Content-Type": "application/json" },
  })
  try {
    globalThis.fetch = async (_input, init) => {
      bodies.push(JSON.parse(String(init?.body)))
      if (bodies.length === 1)
        return json({ code: 409, errorCode: "WALLET_UNIT_CHANGED", msg: "请刷新报价" })
      if (bodies.length === 2) throw new TypeError("连接中断")
      const data = bodies.length === 3 ? { ...receipt, service_item: 22 } : receipt
      return json({ code: 409, errorCode: "FUND_ALREADY_PROCESSED", fundResult: { code: 0, data } })
    }
    await assert.rejects(reviewedFundRequest(dispatchPath, old, "capture"), isDispatchQuoteConflict)
    assert.deepEqual(pendingReviews(), [])
    await assert.rejects(reviewedFundRequest(dispatchPath, precise, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, precise)

    await assert.rejects(reviewedFundRequest(dispatchPath, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(dispatchPath, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(pendingReviews(), [])
    assert.deepEqual(bodies, [old, precise, precise, precise])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("staff can recover the original legacy reservation payment after reopening", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 164 } })
  const path = "/orders/reservations/82/convert/"
  const original = { expected_amount: 150, client_request_id: "legacy-appointment-payment" }
  const receipt = { reservation: { id: 82, status: "CONVERTED", order: 941 }, order: { id: 941, amount: 150 } }
  const bodies: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      bodies.push(JSON.parse(String(init?.body)))
      if (bodies.length === 1) throw new TypeError("连接中断")
      const data = bodies.length === 2 ? { ...receipt, order: { id: 942, amount: 150 } } : receipt
      return new Response(JSON.stringify({ code: 409, errorCode: "FUND_ALREADY_PROCESSED", fundResult: { code: 0, data } }),
        { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(bodies, [original, original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a pending one-hundredth deposit refund requires the matching original receipt", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 46 } })
  const path = "/admin/escorts/82/deposit-refund/"
  const original = { amount: 1, coin_units_per_coin: 100, reason: "全额退还",
    client_request_id: "precise-deposit-refund" }
  const receipt = { profile_id: 82, refunded_amount: 1, coin_units_per_coin: 100, refund_transaction_id: 941,
    deposit_paid: 0 }
  const seen: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      seen.push(JSON.parse(String(init?.body)))
      if (seen.length === 1) throw new TypeError("连接中断")
      const data = seen.length === 2 ? { ...receipt, coin_units_per_coin: 10 } : receipt
      return new Response(JSON.stringify({ code: 409, errorCode: "FUND_ALREADY_PROCESSED", fundResult: { code: 0, data } }),
        { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(seen, [original, original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a legacy deposit refund replays its unchanged body and validates the original unit", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 146 } })
  const path = "/admin/escorts/82/deposit-refund/"
  const original = { amount: 19, reason: "原押金退还", client_request_id: "legacy-deposit-refund" }
  const receipt = { profile_id: 82, refunded_amount: 19, coin_units_per_coin: 10, refund_transaction_id: 941 }
  const seen: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      seen.push(JSON.parse(String(init?.body)))
      if (seen.length === 1) throw new TypeError("连接中断")
      const result = seen.length === 2 ? { code: 409, errorCode: "FUND_RESULT_UNAVAILABLE", msg: "原回执待核" } :
        { code: 409, errorCode: "FUND_ALREADY_PROCESSED", fundResult: { code: 0, data: seen.length === 3 ?
          { ...receipt, refunded_amount: 190, coin_units_per_coin: 100 } : receipt } }
      return new Response(JSON.stringify(result), { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /原回执待核/)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(seen, [original, original, original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("earlier deposit reviews without a saved body block a new debit", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { clearReview, pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 147 } })
  const path = "/admin/escorts/82/deposit-refund/"
  const old = { amount: 19, reason: "原押金退还", client_request_id: "legacy-opaque-deposit" }
  const fresh = { amount: 190, coin_units_per_coin: 100, reason: "新请求", client_request_id: "new-deposit" }
  let count = 0
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async () => {
      count++
      if (count === 1) throw new TypeError("连接中断")
      return new Response(JSON.stringify({ code: 409, errorCode: "DEPOSIT_REFUND_REFUSED", msg: "请刷新后确认" }),
        { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, old))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.equal(pending.originalPayload, undefined)
    await assert.rejects(reviewedFundRequest(path, fresh, "capture"), /一笔结果待核对/)
    assert.equal(count, 1)
    assert.deepEqual(pendingReviews(), [pending])
    clearReview(pending.key, pending.requestId)
    await assert.rejects(reviewedFundRequest(path, fresh, "capture"), /请刷新后确认/)
    assert.equal(count, 2)
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("deposit review keys follow the authenticated store and recover old explicitly attributed saves", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const user = { id: 148 }
  const login = (store_slug: string) => persistSession("admin", { store_slug, token: "isolated-admin-session", user })
  login("shenglang")
  const path = "/admin/escorts/82/deposit-refund/"
  const original = { amount: 19, reason: "原押金退还", client_request_id: "store-deposit" }
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async () => { throw new TypeError("连接中断") }
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [saved] = pendingReviews()
    assert.ok(saved, "应留下一条待核对记录")
    const storageKey = `pilot:store:shenglang:pilot:fronted:admin:review:${user.id}:shenglang:${path}`
    const beforeLoginKey = `pilot:store::pilot:fronted:admin:review:${user.id}:shenglang:${path}`
    assert.deepEqual(JSON.parse(localStorage.getItem(storageKey) ?? "null"), saved)
    localStorage.removeItem(storageKey)
    localStorage.setItem(beforeLoginKey, JSON.stringify(saved))
    login("xinan")
    assert.deepEqual(pendingReviews(), [])
    login("shenglang")
    assert.deepEqual(pendingReviews(), [saved])
    const receipt = { profile_id: 82, refunded_amount: 19, coin_units_per_coin: 10, refund_transaction_id: 941 }
    globalThis.fetch = async () => new Response(JSON.stringify({ code: 0, data: receipt }),
      { status: 200, headers: { "Content-Type": "application/json" } })
    assert.deepEqual(await reviewedFundRequest(path, saved.originalPayload!, "resume"), receipt)
    assert.equal(localStorage.getItem(beforeLoginKey), null)
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("an old deposit save without a store blocks a new request without disclosing its contents", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { acknowledgeReview, pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  const user = { id: 149 }
  const login = (store_slug: string) => persistSession("admin", { store_slug, token: "isolated-admin-session", user })
  login("xinan")
  const path = "/admin/escorts/82/deposit-refund/"
  const storageKey = `pilot:store::pilot:fronted:admin:review:${user.id}:${path}`
  localStorage.setItem(storageKey, JSON.stringify({ key: path, description: "旧退押金", path: "/dispose-records",
    startedAt: "2026-11-30T09:30:00.000Z", requestId: "unattributed-original-id" }))
  const fetchBefore = globalThis.fetch
  let count = 0
  try {
    globalThis.fetch = async () => { count++; throw new Error("unexpected request") }
    const [saved] = pendingReviews()
    assert.ok(saved, "应留下一条待核对记录")
    assert.equal(saved.key, path)
    assert.equal(saved.requestId, undefined)
    assert.equal(saved.originalPayload, undefined)
    const fresh = { amount: 190, coin_units_per_coin: 100, reason: "新请求", client_request_id: "unattributed-new" }
    await assert.rejects(reviewedFundRequest(path, fresh, "capture"), /一笔结果待核对/)
    assert.equal(count, 0)
    acknowledgeReview(saved, "xinan", user.id)
    assert.deepEqual(pendingReviews(), [])
    assert.notEqual(localStorage.getItem(storageKey), null)
    login("shenglang")
    assert.equal(pendingReviews()[0]?.key, path)
    await assert.rejects(reviewedFundRequest(path, fresh, "capture"), /一笔结果待核对/)
    assert.equal(count, 0)
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("an unbound pending recharge still prevents a second submission", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { acknowledgeReview, pendingReviews } = await import("./reviews.ts")
  const { request } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 150 } })
  const path = "/admin/wallets/recharge/"
  localStorage.setItem(`pilot:store::pilot:fronted:admin:review:150:${path}`, JSON.stringify({
    key: path, description: "原客服充值", path: "/recharge-records",
    startedAt: "2026-11-30T09:35:00.000Z", requestId: "original-recharge",
  }))
  const [old] = pendingReviews()
  assert.ok(old, "应读出原审核记录")
  assert.equal(old.unattributed, true)
  const fetchBefore = globalThis.fetch
  let count = 0
  try {
    globalThis.fetch = async () => { count++; throw new Error("unexpected request") }
    await assert.rejects(request({ url: path, method: "POST", data: { client_request_id: "new-recharge" } }), /一笔结果待核对/)
    assert.equal(count, 0)
    acknowledgeReview(old, "shenglang", 150)
    await assert.rejects(request({ url: path, method: "POST", data: { client_request_id: "new-recharge" } }), /网络中断/)
    assert.equal(count, 1)
    acknowledgeReview(old, "shenglang", 150)
    assert.equal(pendingReviews()[0]?.requestId, "new-recharge")
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("a scoped cancellation cannot bypass a corresponding unbound review", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 151 } })
  const path = "/admin/orders/82/cancel/"
  localStorage.setItem(`pilot:store::pilot:fronted:admin:review:151:${path}`, JSON.stringify({
    key: path, description: "原取消", path: "/orders",
    startedAt: "2026-11-30T09:35:00.000Z", requestId: "original-cancel",
  }))
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async () => { throw new Error("unexpected request") }
    await assert.rejects(reviewedFundRequest(path, { client_request_id: "new-cancel", reason: "取消" }, "capture"), /一笔结果待核对/)
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("precise escort disposal recovers only the original amount and operation", async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 47 } })
  const path = "/admin/escorts/83/dispose/"
  const original = { amount: 11, coin_units_per_coin: 100, dispose_type: "REWARD", reason: "原奖励",
    client_request_id: "precise-escort-reward" }
  const old = { amount: 11, dispose_type: "REWARD", reason: "确认原价", client_request_id: "stale-dispose-unit" }
  const record = { amount: 11, coin_units_per_coin: 100, dispose_type: "REWARD", transaction_id: 942 }
  const receipt = { profile_id: 83, coin_units_per_coin: 100, balance_after: 101, record }
  const seen: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      seen.push(JSON.parse(String(init?.body)))
      if (seen.length === 1) return new Response(JSON.stringify({ code: 409, errorCode: "WALLET_UNIT_CHANGED" }),
        { status: 409, headers: { "Content-Type": "application/json" } })
      if (seen.length === 2) throw new TypeError("连接中断")
      const data = seen.length === 3 ? { ...receipt, record: { ...record, dispose_type: "PENALTY" } } : receipt
      return new Response(JSON.stringify({ code: 409, errorCode: "FUND_ALREADY_PROCESSED", fundResult: { code: 0, data } }),
        { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, old))
    assert.deepEqual(pendingReviews(), [])
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(seen, [old, original, original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

for (const units of [10, 100] as const) void test(`store top-up recovers the original verified receipt at ${units} units`, async () => {
  const { persistSession } = await import("@pilot/shared")
  const { pendingReviews } = await import("./reviews.ts")
  const { reviewedFundRequest } = await import("../api/request.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 47 } })
  const path = "/admin/wallets/platform-topup/"
  const original = { amount: 10, coin_units_per_coin: units, reference: "isolated-receipt",
    client_request_id: "precise-shop-topup" }
  const receipt = { wallet_id: 90, transaction_id: 194, balance: 213, amount: 10, reference: original.reference,
    coin_units_per_coin: units }
  const seen: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      seen.push(JSON.parse(String(init?.body)))
      if (seen.length === 1) throw new TypeError("连接中断")
      const data = seen.length === 2 ? { ...receipt, reference: "another-receipt" } : receipt
      return new Response(JSON.stringify({ code: 0, data }),
        { status: 200, headers: { "Content-Type": "application/json" } })
    }
    await assert.rejects(reviewedFundRequest(path, original, "capture"))
    const [pending] = pendingReviews()
    assert.ok(pending, "应留下一条待核对记录")
    assert.deepEqual(pending.originalPayload, original)
    await assert.rejects(reviewedFundRequest(path, pending.originalPayload!, "resume"), /暂不可核对/)
    assert.deepEqual(pendingReviews(), [pending])
    assert.deepEqual(await reviewedFundRequest(path, pending.originalPayload!, "resume"), receipt)
    assert.deepEqual(seen, [original, original, original])
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("普通退款仅在明确拒绝过期试算时允许重新试算", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { ApiError, persistSession } = await import("@pilot/shared")
  const { pendingReviews, trackReview } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 39 } })
  const descriptor = { description: "订单退款", path: "/orders" }
  for (const [index, [status, errorCode]] of ([
    [409, "REFUND_PLAN_CHANGED"], [409, "REFUND_REQUEST_CONFLICT"], [409, "CONFLICT"],
    [408, "TIMEOUT"], [503, "REFUND_PLAN_CHANGED"], [0, "NETWORK"],
  ] as const).entries()) {
    const path = `/admin/orders/${index + 1}/refund/`
    const error = new ApiError("未完成", status, { errorCode })
    await assert.rejects(trackReview(path, descriptor, "first", async () => { throw error }), /未完成/)
    const canRetry = status === 409 && errorCode === "REFUND_PLAN_CHANGED"
    assert.equal(pendingReviews().some(item => item.key === path), !canRetry)
    if (!canRetry) {
      await assert.rejects(trackReview(path, descriptor, "next", async () => assert.fail("不得重提")), /待核对/)
    }
  }
})

void test("room confirmation version conflict 409 clears review tracking and never blocks the next save", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { request } = await import("../api/request.ts")
  const { pendingReviews } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 91 } })
  const sent: unknown[] = []
  const fetchBefore = globalThis.fetch
  try {
    globalThis.fetch = async (_input, init) => {
      sent.push(JSON.parse(String(init?.body)))
      if (sent.length === 1) {
        return new Response(JSON.stringify({ code: 409, errorCode: "CONFLICT", msg: "房间确认时限已变化，请刷新后重新核对" }), {
          status: 409, headers: { "Content-Type": "application/json" },
        })
      }
      return new Response(JSON.stringify({ code: 0, data: { minutes: 40, version: 3 }, msg: "房间确认时限已保存" }), {
        status: 200, headers: { "Content-Type": "application/json" },
      })
    }
    await assert.rejects(request({ url: "/config/room-confirmation/", method: "PUT", data: { minutes: 50, version: 2 } }), /房间确认时限已变化/)
    assert.deepEqual(pendingReviews(), [], "确定的版本冲突 409 不应留下结果待核对记录或拦截下一次保存")
    const saved = await request<{ minutes: number; version: number }>({ url: "/config/room-confirmation/", method: "PUT", data: { minutes: 40, version: 3 } })
    assert.deepEqual(sent, [{ minutes: 50, version: 2 }, { minutes: 40, version: 3 }])
    assert.equal(saved.data.version, 3)
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})

void test("reservation deadlines version conflict 409 clears review tracking and never blocks the next save", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@pilot/shared")
  const { request } = await import("../api/request.ts")
  const { pendingReviews, reviewDescriptor } = await import("./reviews.ts")
  persistSession("admin", { store_slug: "shenglang", token: "isolated-admin-session", user: { id: 92 } })
  const sent: unknown[] = []
  const fetchBefore = globalThis.fetch
  const first = { confirmation_minutes: 30, payment_minutes: 60, slot_minutes: 15,
    min_duration_minutes: 15, max_duration_minutes: 720, max_advance_days: 30, version: 2 }
  const next = { ...first, confirmation_minutes: 45, version: 3 }
  try {
    globalThis.fetch = async (_input, init) => {
      sent.push(JSON.parse(String(init?.body)))
      if (sent.length === 1) {
        return new Response(JSON.stringify({ code: 409, errorCode: "CONFLICT", msg: "预约时限已变化，请刷新后重新核对" }), {
          status: 409, headers: { "Content-Type": "application/json" },
        })
      }
      return new Response(JSON.stringify({ code: 0, data: { ...next, version: 3 }, msg: "预约时限已保存" }), {
        status: 200, headers: { "Content-Type": "application/json" },
      })
    }
    assert.deepEqual(reviewDescriptor("/admin/config/reservation-deadlines/", "PUT"), {
      description: "预约时限保存",
      path: "/dictionaries?section=checklist",
    })
    await assert.rejects(request({ url: "/config/reservation-deadlines/", method: "PUT", data: first }), /预约时限已变化/)
    assert.deepEqual(pendingReviews(), [], "确定的版本冲突 409 不应留下结果待核对记录或拦截下一次保存")
    const saved = await request<{ confirmation_minutes: number; version: number }>({ url: "/config/reservation-deadlines/", method: "PUT", data: next })
    assert.deepEqual(sent, [first, next])
    assert.equal(saved.data.version, 3)
    assert.deepEqual(pendingReviews(), [])
  } finally {
    globalThis.fetch = fetchBefore
  }
})
