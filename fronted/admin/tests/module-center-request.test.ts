import assert from "node:assert/strict"
import { test } from "node:test"
import {
  moduleRequestAvailability,
  type ModuleRequestAvailabilityInput,
} from "../src/lib/saas-intent.ts"

const base: ModuleRequestAvailabilityInput = {
  canEdit: true,
  supported: true,
  loading: false,
  error: false,
  hasContract: true,
  kind: "PURCHASE",
}

test("门店仅允许购买时禁用私人定制并说明由平台合同办理", () => {
  const value = moduleRequestAvailability({
    ...base,
    allowedActions: ["REQUEST_PURCHASE"],
  })
  assert.equal(value.purchaseEnabled, true)
  assert.equal(value.customizationEnabled, false)
  assert.equal(value.canSubmit, true)
  assert.match(value.customizationNote, /私人定制由平台通过合同办理/)
  assert.equal(value.notice, "")
})

test("只读身份禁用购买和私人定制并提示仅可查看", () => {
  const value = moduleRequestAvailability({
    ...base,
    canEdit: false,
    allowedActions: ["REQUEST_PURCHASE"],
  })
  assert.equal(value.canSubmit, false)
  assert.equal(value.purchaseEnabled, false)
  assert.equal(value.customizationEnabled, false)
  assert.match(value.notice, /仅可查看/)
  assert.equal(value.customizationNote, "")
})

test("不支持、加载和错误状态禁用按钮且不误报未开放或只读", () => {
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
    assert.equal(value.customizationEnabled, false)
    assert.doesNotMatch(value.notice, /需求受理暂未开放/)
    assert.doesNotMatch(value.notice, /仅可查看|无权限/)
    assert.equal(value.customizationNote, "")
  }
})

test("当前所选类型没有动作时禁用提交并提示重新选择", () => {
  const value = moduleRequestAvailability({
    ...base,
    kind: "CUSTOMIZATION",
    allowedActions: ["REQUEST_PURCHASE"],
  })
  assert.equal(value.purchaseEnabled, true)
  assert.equal(value.customizationEnabled, false)
  assert.equal(value.canSubmit, false)
  assert.match(value.notice, /请选择可用的类型/)
})

test("两种需求均无动作时说明没有可提交类型", () => {
  const value = moduleRequestAvailability({
    ...base,
    allowedActions: ["SAVE_BRANDING"],
  })
  assert.equal(value.purchaseEnabled, false)
  assert.equal(value.customizationEnabled, false)
  assert.equal(value.canSubmit, false)
  assert.match(value.notice, /当前没有可提交的需求类型/)
  assert.match(value.customizationNote, /合同办理/)
})
