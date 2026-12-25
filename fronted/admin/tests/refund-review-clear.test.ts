import { afterEach, test } from "node:test"
import assert from "node:assert/strict"

const entries = new Map<string, string>()
Object.assign(globalThis, {
  window: new EventTarget(),
  location: { search: "?store=refund-review-store", hash: "", hostname: "localhost", host: "localhost", port: "", href: "http://localhost/?store=refund-review-store" },
  localStorage: {
    get length() { return entries.size },
    key: (index: number) => [...entries.keys()][index] ?? null,
    getItem: (key: string) => entries.get(key) ?? null,
    setItem: (key: string, value: string) => entries.set(key, value),
    removeItem: (key: string) => entries.delete(key),
  },
})

const { ApiError, clearSession, persistSession } = await import("@pilot/shared")
const { clearReview, pendingReviews, trackReview } = await import("../src/lib/reviews.ts")
const { request } = await import("../src/api/request.ts")

const realFetch = globalThis.fetch
const descriptor = { description: "订单 #9527 退款", path: "/orders?detail=9527" }
const login = () => persistSession("admin", { token: "access", refresh: "refresh", user: { id: 42, role: "admin" } })
const refundPath = "/orders/9527/refund/"
const json = (status: number, body: Record<string, unknown>) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })

afterEach(() => {
  globalThis.fetch = realFetch
  clearSession("admin")
  entries.clear()
})

test("明确业务拒绝（HTTP 400）后清除待核对记录，并可立即再次提交同一退款", async () => {
  login()
  let calls = 0
  globalThis.fetch = (async () => {
    calls += 1
    return calls === 1
      ? json(400, { code: 400, errorCode: "REFUND_INVALID_AMOUNT", msg: "退款金额须为正整数且不能超过可退余款" })
      : json(200, { code: 0, data: { id: 9527 }, msg: "已退款" })
  }) as typeof fetch

  await assert.rejects(request({ url: refundPath, method: "POST", data: { reason: "隔离退款" } }), (error: unknown) => {
    assert.ok(error instanceof ApiError)
    assert.equal(error.status, 400)
    assert.equal(error.errorCode, "REFUND_INVALID_AMOUNT")
    return true
  })
  assert.deepEqual(pendingReviews(), [])

  const result = await request({ url: refundPath, method: "POST", data: { reason: "隔离退款" } })
  assert.equal(result.code, 0)
  assert.equal(calls, 2, "第二次提交必须真正发出请求，而不是被待核对记录拦住")
  assert.deepEqual(pendingReviews(), [])
})

test("退款被拒绝的其它明确业务码同样清除记录", async () => {
  login()
  for (const errorCode of ["REFUND_LEDGER_INCOMPLETE", "POINTS_REFUND_UNAVAILABLE", "REFUND_CHANNEL_UNSUPPORTED", "REFUND_SCOPED_ALLOCATION_REQUIRED"]) {
    await assert.rejects(trackReview(`/admin${refundPath}`, descriptor, undefined, async () => {
      throw new ApiError("拒绝", 400, { code: 400, errorCode })
    }), ApiError)
    assert.deepEqual(pendingReviews(), [], errorCode)
  }
})

test("结果不明（网络中断或 5xx）仍保留待核对记录，拦住重复提交", async () => {
  login()
  const cases: [string, () => Promise<unknown>][] = [
    ["网络中断", async () => { throw new ApiError("网络中断，操作结果尚未确认，请保留原请求并核对结果") }],
    ["500", async () => { throw new ApiError("服务返回异常，请稍后重试", 500, { code: 500, errorCode: "SERVER_ERROR" }) }],
  ]
  for (const [name, run] of cases) {
    await assert.rejects(trackReview(`/admin${refundPath}`, descriptor, undefined, run), ApiError)
    assert.ok(pendingReviews().some(review => review.key === `/admin${refundPath}`), name)
    await assert.rejects(
      trackReview(`/admin${refundPath}`, descriptor, undefined, run),
      /同一项操作有一笔结果待核对/,
      name,
    )
    clearReview(`/admin${refundPath}`)
  }
})

test("状态冲突（409）仍保留待核对记录，方案变化（REFUND_PLAN_CHANGED）仍清除", async () => {
  login()
  await assert.rejects(trackReview(`/admin${refundPath}`, descriptor, undefined, async () => {
    throw new ApiError("该订单正在退款，请稍后再试", 409, { code: 409, errorCode: "REFUND_REQUEST_CONFLICT" })
  }), ApiError)
  assert.ok(pendingReviews().some(review => review.key === `/admin${refundPath}`))
  clearReview(`/admin${refundPath}`)

  await assert.rejects(trackReview(`/admin${refundPath}`, descriptor, undefined, async () => {
    throw new ApiError("退款方案已变化", 409, { code: 409, errorCode: "REFUND_PLAN_CHANGED" })
  }), ApiError)
  assert.deepEqual(pendingReviews(), [])
})
