import assert from "node:assert/strict"
import { register } from "node:module"
import { test } from "node:test"

register("./alias-hooks.mjs", import.meta.url)

const memory = new Map<string, string>()
Object.defineProperty(globalThis, "sessionStorage", {
  configurable: true,
  value: {
    getItem(key: string) { return memory.get(key) ?? null },
    setItem(key: string, value: string) { memory.set(key, value) },
    removeItem(key: string) { memory.delete(key) },
  },
})

const follow = await import("../src/business/store-follow.tsx")

test("损坏的关注核对信息被识别为可清除错误", () => {
  memory.set("follow-key", "{broken-json")
  assert.throws(() => follow.readFollowPending("follow-key"), (error: unknown) => {
    assert.equal(follow.isFollowPendingCorrupt(error), true)
    return true
  })
  memory.set("follow-key", JSON.stringify({ following: "yes", client_request_id: "follow-1" }))
  assert.throws(() => follow.readFollowPending("follow-key"), (error: unknown) => {
    assert.equal(follow.isFollowPendingCorrupt(error), true)
    return true
  })
  assert.equal(follow.isFollowPendingCorrupt(new Error("网络异常")), false)
})

test("合法原请求保留，仅显式清除才删除本地记录", () => {
  const pending = { following: true, client_request_id: "follow-valid" }
  memory.set("follow-key", JSON.stringify(pending))
  assert.deepEqual(follow.readFollowPending("follow-key"), pending)
  assert.ok(memory.has("follow-key"))
  follow.clearFollowPending("follow-key")
  assert.equal(memory.has("follow-key"), false)
  assert.equal(follow.readFollowPending("follow-key"), null)
})
