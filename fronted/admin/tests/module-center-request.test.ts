import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { test } from "node:test"
import { fileURLToPath } from "node:url"
import {
  moduleRequestAvailability,
  type ModuleRequestAvailabilityInput,
} from "../src/lib/saas-intent.ts"

const adminDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const moduleCenterSource = readFileSync(
  resolve(adminDir, "src/pages/ModuleCenter.tsx"),
  "utf8"
)

const base: ModuleRequestAvailabilityInput = {
  canEdit: true,
  supported: true,
  loading: false,
  error: false,
  hasContract: true,
}

test("门店仅允许购买时启用购买并说明私人定制由平台合同办理", () => {
  const value = moduleRequestAvailability({
    ...base,
    allowedActions: ["REQUEST_PURCHASE"],
  })
  assert.equal(value.purchaseEnabled, true)
  assert.equal(value.canSubmit, true)
  assert.match(value.customizationNote, /私人定制由平台通过合同办理/)
  assert.equal(value.notice, "")
})

test("只读身份禁用购买并提示仅可查看", () => {
  const value = moduleRequestAvailability({
    ...base,
    canEdit: false,
    allowedActions: ["REQUEST_PURCHASE"],
  })
  assert.equal(value.canSubmit, false)
  assert.equal(value.purchaseEnabled, false)
  assert.match(value.notice, /仅可查看/)
  assert.equal(value.customizationNote, "")
})

test("不支持、加载和错误状态禁用提交且不误报未开放或只读", () => {
  const cases = [
    { ...base, supported: false, allowedActions: [] },
    { ...base, loading: true, hasContract: false, allowedActions: undefined },
    { ...base, loading: true, allowedActions: ["REQUEST_PURCHASE"] },
    { ...base, error: true, hasContract: false, allowedActions: undefined },
    { ...base, error: true, allowedActions: ["REQUEST_PURCHASE"] },
    { ...base, canEdit: false, loading: true, hasContract: false, allowedActions: undefined },
    { ...base, canEdit: false, error: true, hasContract: false, allowedActions: undefined },
  ]
  for (const input of cases) {
    const value = moduleRequestAvailability(input)
    assert.equal(value.canSubmit, false)
    assert.equal(value.purchaseEnabled, false)
    assert.doesNotMatch(value.notice, /需求受理暂未开放/)
    assert.doesNotMatch(value.notice, /仅可查看|无权限/)
    assert.equal(value.customizationNote, "")
  }
})

test("当前没有购买动作时禁用提交并说明由平台合同办理定制", () => {
  const value = moduleRequestAvailability({
    ...base,
    allowedActions: ["SAVE_BRANDING"],
  })
  assert.equal(value.purchaseEnabled, false)
  assert.equal(value.canSubmit, false)
  assert.match(value.notice, /当前没有可提交的需求类型/)
  assert.match(value.customizationNote, /合同办理/)
})

test("模块中心仅提交 PURCHASE 且不再保留定制分支与非真实请求状态", () => {
  assert.doesNotMatch(moduleCenterSource, /CUSTOMIZATION/)
  assert.doesNotMatch(moduleCenterSource, /REQUEST_CUSTOMIZATION/)
  assert.match(moduleCenterSource, /kind: "PURCHASE"/)
  assert.match(moduleCenterSource, /request\.status === "SUBMITTED"/)
  for (const status of ["REVIEWING", "APPROVED", "DELIVERED"]) {
    assert.doesNotMatch(moduleCenterSource, new RegExp(`["']${status}["']`))
  }
  assert.doesNotMatch(moduleCenterSource, /SUSPENDED/)
})
