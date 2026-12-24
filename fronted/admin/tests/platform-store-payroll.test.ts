import assert from "node:assert/strict"
import { test } from "node:test"
import {
  PlatformNetworkError,
  PlatformRequestError,
  PlatformSessionError,
} from "../src/lib/platform-session.ts"
import {
  assertConfigResult,
  assertPlanUpdateResult,
  assignmentPayload,
  configPayload,
  configUpdateOutcome,
  confirmPayload,
  createPlanPayload,
  filterPayrollStores,
  forgetPayrollIntent,
  payrollIntentKey,
  payrollIntentRequest,
  payrollScopeAllows,
  payrollWriteFailure,
  planUpdateOutcome,
  platformStorePayrollScopes,
  readPayrollIntents,
  rememberPayrollIntent,
  updatePlanPayload,
  validatePlanEditableFields,
  verifyPayrollIntentResult,
  type PayrollConfigUpdateAttempt,
  type PayrollIntent,
  type PayrollPlanEditableFields,
  type PayrollPlanUpdateAttempt,
} from "../src/lib/platform-store-payroll.ts"

const planFields: PayrollPlanEditableFields = {
  name: "基础薪资方案",
  base_fen: 310000,
  performance_fen: 50000,
  target_fen: 1000000,
  target_scope: "PERSON",
  dispatch_day_bps: 500,
  dispatch_night_bps: 800,
  recharge_bps: 100,
  aftersale_fee_fen: 1000,
  exam_fee_fen: 5000,
  exam_commission_bps: 3000,
  remark: "按核定方案执行",
  is_active: true,
}

const requestId = "11111111-1111-4111-8111-111111111111"
const requestIdTwo = "22222222-2222-4222-8222-222222222222"
const requestIdThree = "33333333-3333-4333-8333-333333333333"
const fingerprint = "a".repeat(64)

function memoryStorage(initial: Record<string, string> = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem(key: string) {
      return values.get(key) ?? null
    },
    setItem(key: string, value: string) {
      values.set(key, value)
    },
    removeItem(key: string) {
      values.delete(key)
    },
  }
}

function planResult(payload: ReturnType<typeof createPlanPayload>, revision = 1) {
  return {
    id: 12,
    position: payload.position,
    position_name: "测试岗位",
    ...payload,
    revision,
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
  }
}

void test("门店薪资入口只授予全局超级管理员和按 scope_slug 授权的财务", () => {
  const stores = [
    { slug: "xinan", name: "兴安" },
    { slug: "shenglang", name: "声浪" },
  ]
  assert.deepEqual(
    platformStorePayrollScopes({ grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }] }),
    ["*"],
  )
  assert.deepEqual(
    platformStorePayrollScopes({ grants: [{ role: "FINANCE", scope_slug: "xinan" }] }),
    ["xinan"],
  )
  assert.deepEqual(
    platformStorePayrollScopes({
      grants: [
        { role: "FINANCE", scope_slug: "xinan" },
        { role: "FINANCE", scope_slug: "xinan" },
      ],
    }),
    ["xinan"],
  )
  assert.equal(
    platformStorePayrollScopes({ grants: [{ role: "SUPER_ADMIN", scope_slug: "xinan" }] }),
    null,
  )
  assert.equal(
    platformStorePayrollScopes({ grants: [{ role: "ORDER_VIEWER", scope_slug: "*" }] }),
    null,
  )
  assert.equal(platformStorePayrollScopes(null), null)

  const finance = { grants: [{ role: "FINANCE", scope_slug: "xinan" }] }
  assert.equal(payrollScopeAllows(["xinan"], "xinan"), true)
  assert.equal(payrollScopeAllows(["xinan"], "shenglang"), false)
  assert.deepEqual(filterPayrollStores(finance, stores).map((store) => store.slug), ["xinan"])
  assert.deepEqual(
    filterPayrollStores({ grants: [{ role: "FINANCE", scope_slug: "*" }] }, stores).map((store) => store.slug),
    ["xinan", "shenglang"],
  )
  assert.deepEqual(
    filterPayrollStores({ grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }] }, stores).map((store) => store.slug),
    ["xinan", "shenglang"],
  )
  assert.deepEqual(
    filterPayrollStores({ grants: [{ role: "SUPER_ADMIN", scope_slug: "xinan" }] }, stores),
    [],
  )
})

void test("金额和比例按原单位精确转为整数分与基点", () => {
  const fields = validatePlanEditableFields({ ...planFields, name: "  基础薪资方案  " })
  assert.equal(fields.name, "基础薪资方案")
  const create = createPlanPayload(7, fields)
  assert.deepEqual(create, { position: 7, ...fields })
  assert.equal(create.base_fen, 310000)
  assert.equal(create.dispatch_night_bps, 800)

  assert.throws(
    () => validatePlanEditableFields({ ...planFields, performance_fen: 1, target_fen: 0 }),
    /大于零的月度绩效目标/,
  )
  assert.throws(
    () => validatePlanEditableFields({ ...planFields, base_fen: 1.5 }),
    /有效整数/,
  )
  assert.throws(
    () => validatePlanEditableFields({ ...planFields, base_fen: 1_000_000_000_001 }),
    /超出可录入范围/,
  )
  assert.throws(
    () => validatePlanEditableFields({ ...planFields, dispatch_day_bps: 10001 }),
    /0% 至 100%/,
  )
  assert.throws(() => createPlanPayload(0, fields), /请选择薪资岗位/)
  assert.throws(() => updatePlanPayload(0, fields), /版本无效/)
  assert.deepEqual(updatePlanPayload(3, fields), { ...fields, revision: 3 })
})

void test("人员安排与成本确认请求只携带接口允许的字段", () => {
  assert.deepEqual(assignmentPayload("2026-11", 21, 7, 2), {
    month: "2026-11",
    account: 21,
    plan: 7,
    expected_plan_revision: 2,
  })
  assert.throws(() => assignmentPayload("2026-13", 21, 7, 2), /YYYY-MM/)
  assert.throws(() => assignmentPayload("2026-11", 0, 7, 2), /请选择员工/)
  assert.throws(() => assignmentPayload("2026-11", 21, 7, 0), /版本无效/)
  assert.deepEqual(confirmPayload("2026-11", fingerprint), {
    month: "2026-11",
    fingerprint,
  })
  assert.throws(() => confirmPayload("2026-11", "a".repeat(63)), /指纹无效/)
  assert.deepEqual(configPayload("22:00", "08:00", 0), {
    night_start: "22:00",
    night_end: "08:00",
    revision: 0,
  })
  assert.throws(() => configPayload("22:00", "22:00", 0), /不能相同/)
  assert.throws(() => configPayload("25:00", "08:00", 0), /有效.*时间/)
  assert.throws(() => configPayload("22:00", "08:00", -1), /版本无效/)
})

void test("原请求编号写前保存、原样重放并在成功或明确拒绝后清理", () => {
  const storage = memoryStorage()
  const key = payrollIntentKey("actor", "session")
  const planIntent: PayrollIntent = {
    version: 1,
    kind: "plan-create",
    store: "xinan",
    requestId,
    payload: createPlanPayload(7, planFields),
  }
  rememberPayrollIntent(storage, key, planIntent)
  assert.deepEqual(readPayrollIntents(storage, key), [planIntent])
  assert.equal(rememberPayrollIntent(storage, key, planIntent).length, 1)
  assert.throws(
    () => rememberPayrollIntent(storage, key, {
      ...planIntent,
      payload: { ...planIntent.payload, base_fen: 320000 },
    }),
    /已用于其他工资操作/,
  )
  const request = payrollIntentRequest(planIntent)
  assert.equal(request.path, "store-payroll/xinan/plans")
  assert.equal(request.body.request_id, requestId)
  assert.equal(request.body.base_fen, 310000)

  const assignmentIntent: PayrollIntent = {
    version: 1,
    kind: "assignment-create",
    store: "xinan",
    requestId: requestIdTwo,
    payload: assignmentPayload("2026-11", 21, 7, 2),
  }
  const confirmIntent: PayrollIntent = {
    version: 1,
    kind: "confirm",
    store: "xinan",
    requestId: requestIdThree,
    payload: confirmPayload("2026-11", fingerprint),
  }
  rememberPayrollIntent(storage, key, assignmentIntent)
  rememberPayrollIntent(storage, key, confirmIntent)
  assert.equal(readPayrollIntents(storage, key).length, 3)
  assert.equal(payrollIntentRequest(assignmentIntent).path, "store-payroll/xinan/assignments")
  assert.equal(payrollIntentRequest(confirmIntent).path, "store-payroll/xinan/confirm")
  assert.equal(payrollIntentRequest(confirmIntent).body.fingerprint, fingerprint)

  forgetPayrollIntent(storage, key, assignmentIntent)
  assert.deepEqual(
    readPayrollIntents(storage, key).map((intent) => intent.requestId),
    [requestId, requestIdThree],
  )
  forgetPayrollIntent(storage, key, planIntent)
  forgetPayrollIntent(storage, key, confirmIntent)
  assert.deepEqual(readPayrollIntents(storage, key), [])
  assert.equal(storage.getItem(key), null)
})

void test("损坏或跨字段篡改的原操作记录不会触发新请求", () => {
  const storage = memoryStorage({
    [payrollIntentKey("actor", "session")]: JSON.stringify([{
      version: 1,
      kind: "plan-create",
      store: "xinan",
      requestId,
      payload: { ...createPlanPayload(7, planFields), unexpected: true },
    }]),
  })
  assert.throws(
    () => readPayrollIntents(storage, payrollIntentKey("actor", "session")),
    /无法读取/,
  )
  assert.throws(
    () => readPayrollIntents(memoryStorage({
      [payrollIntentKey("actor", "session")]: "{broken",
    }), payrollIntentKey("actor", "session")),
    /无法读取/,
  )
  assert.throws(
    () => readPayrollIntents(memoryStorage({
      [payrollIntentKey("actor", "session")]: JSON.stringify([
        {
          version: 1,
          kind: "confirm",
          store: "Bad_Slug",
          requestId,
          payload: confirmPayload("2026-11", fingerprint),
        },
      ]),
    }), payrollIntentKey("actor", "session")),
    /无法读取/,
  )
})

void test("网络未知后重新读取原记录可区分已生效、未生效与已变化", () => {
  const configAttempt: PayrollConfigUpdateAttempt = {
    baseRevision: 0,
    payload: { night_start: "22:00", night_end: "08:00", revision: 0 },
    before: { night_start: null, night_end: null, revision: 0 },
  }
  assert.equal(
    configUpdateOutcome(configAttempt, { night_start: "22:00", night_end: "08:00", revision: 1 }),
    "APPLIED",
  )
  assert.equal(
    configUpdateOutcome(configAttempt, { night_start: null, night_end: null, revision: 0 }),
    "NOT_APPLIED",
  )
  assert.equal(
    configUpdateOutcome(configAttempt, { night_start: "23:00", night_end: "07:00", revision: 1 }),
    "CHANGED",
  )
  assert.equal(
    configUpdateOutcome(configAttempt, { night_start: "22:00", night_end: "08:00", revision: 2 }),
    "CHANGED",
  )

  const before = validatePlanEditableFields(planFields)
  const payload = updatePlanPayload(2, { ...planFields, base_fen: 350000 })
  const attempt: PayrollPlanUpdateAttempt = {
    planId: 12,
    baseRevision: 2,
    previousPosition: 7,
    before,
    payload,
  }
  assert.equal(
    planUpdateOutcome(attempt, {
      ...payload,
      position: 7,
      revision: 3,
    }),
    "APPLIED",
  )
  assert.equal(
    planUpdateOutcome(attempt, {
      ...before,
      position: 7,
      revision: 2,
    }),
    "NOT_APPLIED",
  )
  assert.equal(
    planUpdateOutcome(attempt, {
      ...payload,
      position: 8,
      revision: 3,
    }),
    "CHANGED",
  )
  assert.equal(
    planUpdateOutcome(attempt, {
      ...payload,
      base_fen: 360000,
      position: 7,
      revision: 3,
    }),
    "CHANGED",
  )
  assert.equal(planUpdateOutcome(attempt, null), "CHANGED")
})

void test("回执必须匹配原请求的门店对象、方案版本与快照指纹", () => {
  const planIntent: PayrollIntent = {
    version: 1,
    kind: "plan-create",
    store: "xinan",
    requestId,
    payload: createPlanPayload(7, planFields),
  }
  verifyPayrollIntentResult(planIntent, planResult(planIntent.payload))
  assert.throws(
    () => verifyPayrollIntentResult(planIntent, planResult(planIntent.payload, 2)),
    /与原请求不一致/,
  )
  assert.throws(
    () => verifyPayrollIntentResult(planIntent, {
      ...planResult(planIntent.payload),
      base_fen: 1,
    }),
    /与原请求不一致/,
  )

  const assignmentIntent: PayrollIntent = {
    version: 1,
    kind: "assignment-create",
    store: "xinan",
    requestId: requestIdTwo,
    payload: assignmentPayload("2026-11", 21, 12, 1),
  }
  verifyPayrollIntentResult(assignmentIntent, {
    id: 31,
    month: "2026-11",
    account: 21,
    plan: 12,
    plan_name: "基础薪资方案",
    position_name: "测试岗位",
    plan_snapshot: { revision: 1, base_fen: 310000 },
  })
  assert.throws(
    () => verifyPayrollIntentResult(assignmentIntent, {
      id: 31,
      month: "2026-11",
      account: 21,
      plan: 12,
      plan_snapshot: { revision: 2 },
    }),
    /与原请求不一致/,
  )

  const confirmIntent: PayrollIntent = {
    version: 1,
    kind: "confirm",
    store: "xinan",
    requestId: requestIdThree,
    payload: confirmPayload("2026-11", fingerprint),
  }
  verifyPayrollIntentResult(confirmIntent, {
    month: "2026-11",
    status: "CONFIRMED",
    can_confirm: false,
    fingerprint,
    run_id: 9,
  })
  assert.throws(
    () => verifyPayrollIntentResult(confirmIntent, {
      month: "2026-11",
      status: "CONFIRMED",
      can_confirm: false,
      fingerprint: "b".repeat(64),
      run_id: 9,
    }),
    /与原请求不一致/,
  )

  const config = configPayload("22:00", "08:00", 0)
  assertConfigResult(config, { night_start: "22:00", night_end: "08:00", revision: 1 })
  assert.throws(
    () => assertConfigResult(config, { night_start: "22:00", night_end: "08:00", revision: 2 }),
    /与原请求不一致/,
  )

  const planPayload = updatePlanPayload(2, planFields)
  assertPlanUpdateResult(12, 7, planPayload, {
    id: 12,
    position: 7,
    ...planPayload,
    revision: 3,
  })
  assert.throws(
    () => assertPlanUpdateResult(12, 7, planPayload, {
      id: 12,
      position: 7,
      ...planPayload,
      base_fen: 1,
      revision: 3,
    }),
    /与原请求不一致/,
  )
})

void test("写结果分类保留未知结果，不把冲突或失效登录当成成功", () => {
  assert.equal(payrollWriteFailure(new PlatformNetworkError("offline")), "unknown")
  assert.equal(payrollWriteFailure(new PlatformRequestError("timeout", 408)), "unknown")
  assert.equal(payrollWriteFailure(new PlatformRequestError("uncertain", 503)), "unknown")
  assert.equal(payrollWriteFailure(new PlatformRequestError("throttle", 429)), "unknown")
  assert.equal(payrollWriteFailure(new PlatformRequestError("conflict", 409)), "rejected")
  assert.equal(payrollWriteFailure(new PlatformRequestError("invalid", 400)), "rejected")
  assert.equal(payrollWriteFailure(new PlatformSessionError("expired")), "expired")
  assert.equal(payrollWriteFailure(new Error("unknown")), "unknown")
})
