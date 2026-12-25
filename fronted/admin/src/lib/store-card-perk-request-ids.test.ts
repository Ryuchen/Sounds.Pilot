import assert from "node:assert/strict"
import { test } from "node:test"
import {
  perkRequestIdsStorageKey,
  readPerkRequestIds,
  writePerkRequestIds,
  type PerkRequestIdStorage,
} from "./store-card-perk-request-ids.ts"

function memoryStorage(initial: Record<string, string> = {}): PerkRequestIdStorage & { items: Map<string, string> } {
  const items = new Map(Object.entries(initial))
  return {
    items,
    getItem: (key) => items.get(key) ?? null,
    setItem: (key, value) => void items.set(key, value),
  }
}

void test("写入后重新读取保留同一请求号", () => {
  const storage = memoryStorage()
  const key = perkRequestIdsStorageKey("store-a", 42)
  const ids = new Map([["redeem:7", "req-1"], ["extend:7", "req-2"]])
  writePerkRequestIds(storage, key, ids)
  assert.deepEqual([...readPerkRequestIds(storage, key)], [...ids])
  assert.match(key, /^pilot:store:store-a:/)
  assert.match(key, /:42$/)
})

void test("删除后持久化同步删除", () => {
  const storage = memoryStorage()
  const key = perkRequestIdsStorageKey("store-a", 42)
  const ids = new Map([["redeem:7", "req-1"], ["extend:7", "req-2"]])
  writePerkRequestIds(storage, key, ids)
  ids.delete("redeem:7")
  writePerkRequestIds(storage, key, ids)
  assert.deepEqual([...readPerkRequestIds(storage, key)], [["extend:7", "req-2"]])
})

void test("非法内容与不可用存储都返回空映射且不抛错", () => {
  const key = perkRequestIdsStorageKey("store-a", 42)
  assert.equal(readPerkRequestIds(memoryStorage({ [key]: "{不是 JSON" }), key).size, 0)
  assert.equal(readPerkRequestIds(memoryStorage({ [key]: "[]" }), key).size, 0)
  assert.equal(readPerkRequestIds(memoryStorage({ [key]: "null" }), key).size, 0)
  assert.equal(readPerkRequestIds(memoryStorage({ [key]: JSON.stringify({ "redeem:7": 5, "extend:7": "" }) }), key).size, 0)
  assert.equal(readPerkRequestIds(null, key).size, 0)
  assert.equal(readPerkRequestIds(undefined, key).size, 0)
  assert.equal(readPerkRequestIds(memoryStorage(), key).size, 0)
})

void test("写入失败不抛出", () => {
  const broken: PerkRequestIdStorage = {
    getItem: () => null,
    setItem: () => {
      throw new Error("QuotaExceededError")
    },
  }
  assert.doesNotThrow(() => writePerkRequestIds(broken, "k", new Map([["redeem:7", "req-1"]])))
  assert.doesNotThrow(() => writePerkRequestIds(null, "k", new Map()))
})
