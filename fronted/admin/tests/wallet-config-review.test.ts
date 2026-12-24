import { afterEach, test } from "node:test"
import assert from "node:assert/strict"

const entries = new Map<string, string>()
Object.assign(globalThis, {
  window: new EventTarget(),
  location: { search: "?store=review-store", hash: "" },
  localStorage: {
    get length() { return entries.size },
    key: (index: number) => [...entries.keys()][index] ?? null,
    getItem: (key: string) => entries.get(key) ?? null,
    setItem: (key: string, value: string) => entries.set(key, value),
    removeItem: (key: string) => entries.delete(key),
  },
})

const { ApiError, clearSession, persistSession } = await import("@pilot/shared")
const { pendingReviews, trackReview } = await import("../src/lib/reviews.ts")
const descriptor = { description: "更新金额配置", path: "/checkin" }
const login = () => persistSession("admin", { token: "access", refresh: "refresh", user: { id: 42, role: "admin" } })

afterEach(() => {
  clearSession("admin")
  entries.clear()
})

test("wallet configuration refusals clear the pending marker for retry", async () => {
  login()
  const cases = [
    ["/admin/config/checkin", 409, "WALLET_UNIT_CHANGED"],
    ["/admin/checkin-gifts/13/", 503, "WALLET_BOOK_WRITE_PAUSED"],
    ["/admin/config/provider-pass", 409, "CONFIG_CHANGED"],
    ["/admin/recharge-packages/16/", 409, "WALLET_UNIT_CHANGED"],
    ["/admin/achievements/17/", 409, "WALLET_UNIT_CHANGED"],
    ["/admin/club-rewards/18/", 409, "WALLET_UNIT_CHANGED"],
    ["/admin/lotteries/19/configure/", 503, "WALLET_BOOK_WRITE_PAUSED"],
  ] as const
  for (const [path, status, errorCode] of cases) {
    await assert.rejects(trackReview(path, descriptor, undefined, async () => {
      throw new ApiError("请重新读取规则", status, { errorCode })
    }), ApiError)
    assert.deepEqual(pendingReviews(), [])
  }
})

test("an unknown result or wallet operation conflict still needs review", async () => {
  login()
  for (const [path, error] of [
    ["/admin/config/checkin", new ApiError("结果待核对", 503)],
    ["/admin/wallets/adjust/", new ApiError("请重新读取钱包", 409, { errorCode: "WALLET_UNIT_CHANGED" })],
  ] as const) {
    await assert.rejects(trackReview(path, descriptor, undefined, async () => { throw error }), ApiError)
    assert.ok(pendingReviews().some(review => review.key === path))
  }
})
