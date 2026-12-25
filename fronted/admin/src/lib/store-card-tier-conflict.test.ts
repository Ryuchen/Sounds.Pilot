import assert from "node:assert/strict"
import { test } from "node:test"
import { ApiError, parseStoreCardTier } from "@pilot/shared"
import {
  blankStoreCardTierForm,
  isStoreCardTierVersionConflict,
  resolveTierVersionRefresh,
  storeCardTierFormFromRow,
} from "./store-card-tier-conflict.ts"

function tier(overrides: Record<string, unknown> = {}) {
  return parseStoreCardTier({
    id: 12, name: "标准卡", version: 3, opening_fen: 100000, minimum_renewal_fen: 50000,
    principal_ceiling_fen: 500000, price_rate: 95, eligible_service_ids: [7, 9],
    promised_perks: [{ key: "gift-1", kind: "GIFT", title: "开业赠礼", quantity: 1, claim_window_days: 180, service_id: null }],
    enabled: false, review: "PENDING",
    ...overrides,
  })
}

void test("版本冲突只认 400/409 且文案含卡档版本已变化", () => {
  assert.equal(isStoreCardTierVersionConflict(new ApiError("卡档版本已变化，请重新读取", 400)), true)
  assert.equal(isStoreCardTierVersionConflict(new ApiError("卡档版本已变化，请重新读取", 409)), true)
  assert.equal(isStoreCardTierVersionConflict(new ApiError("卡档版本已变化，请重新读取", 403)), false)
  assert.equal(isStoreCardTierVersionConflict(new ApiError("卡档版本已变化，请重新读取", 500)), false)
  assert.equal(isStoreCardTierVersionConflict(new ApiError("请填写卡档名称", 400)), false)
  assert.equal(isStoreCardTierVersionConflict(new ApiError("expected_version 无效", 400)), false)
  assert.equal(isStoreCardTierVersionConflict(new TypeError("Failed to fetch")), false)
  assert.equal(isStoreCardTierVersionConflict({ status: 400, message: "卡档版本已变化" }), false)
  assert.equal(isStoreCardTierVersionConflict(undefined), false)
})

void test("刷新后回填服务端最新卡档与版本号", () => {
  const current = { ...blankStoreCardTierForm(), productId: 12, expectedVersion: 2, name: "本地未保存的改名" }
  const resolved = resolveTierVersionRefresh([tier({ id: 11 }), tier({ id: 12, version: 5, name: "他人改过的名字" })], current)
  assert.equal(resolved.found, true)
  assert.equal(resolved.form.expectedVersion, 5)
  assert.equal(resolved.form.productId, 12)
  assert.equal(resolved.form.name, "他人改过的名字")
  assert.equal(resolved.form.serviceIds, "7, 9")
  assert.equal(resolved.form.rows.at(0)?.title, "开业赠礼")
})

void test("卡档已不在列表时清空表单等待重新选择", () => {
  const current = { ...storeCardTierFormFromRow(tier()), expectedVersion: 2 }
  const resolved = resolveTierVersionRefresh([tier({ id: 11 })], current)
  assert.equal(resolved.found, false)
  assert.deepEqual(resolved.form, blankStoreCardTierForm())
})

void test("新建草稿没有卡档编号时不误命中", () => {
  const resolved = resolveTierVersionRefresh([tier()], blankStoreCardTierForm())
  assert.equal(resolved.found, false)
  assert.equal(resolved.form.productId, null)
})
