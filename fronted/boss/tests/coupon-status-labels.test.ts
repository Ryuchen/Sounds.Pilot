import assert from "node:assert/strict"
import { register } from "node:module"
import { test } from "node:test"

register("./alias-hooks.mjs", import.meta.url)
const { couponStatusLabel } = await import("../src/business/community/CouponsPage.tsx")

test("我的券徽标使用中文状态，未知状态保持原值", () => {
  assert.equal(couponStatusLabel("USED"), "已使用")
  assert.equal(couponStatusLabel("DISABLED"), "已停用")
  assert.equal(couponStatusLabel("UNUSED"), "待使用")
  assert.equal(couponStatusLabel("EXPIRED"), "已过期")
  assert.equal(couponStatusLabel("CUSTOM"), "CUSTOM")
})
