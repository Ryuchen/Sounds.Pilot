/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  LICENSE_ACTIVATE_PATH,
  activationSuccessMessage,
  canShowActivationForm,
  captureLicenseScope,
  classifyLicenseWriteFailure,
  licenseEligibilityMessage,
  licenseReadErrorMessage,
  licenseRestrictionLabels,
  licenseScopeActive,
  licenseScopeKey,
  parseLicenseActivationResult,
  parseLicenseStatus,
  quotaText,
  reconcileLicenseActivation,
  type LicenseScope,
} from "./store-license-activation.ts"

const statusPayload = (overrides: Record<string, unknown> = {}) => ({
  status: "ACTIVE",
  tier: "PRO",
  allow_new_accounts: true,
  allow_new_benefits: true,
  can_open_store: true,
  grace_days: 7,
  default_grace_days: 7,
  grace_days_override: null,
  current: {
    id: "term-1",
    kind: "INITIAL",
    tier: "PRO",
    starts_at: "2026-01-01T00:00:00+00:00",
    ends_at: "2027-01-01T00:00:00+00:00",
    effective_at: "2026-01-01T00:00:00+00:00",
  },
  scheduled: null,
  license_source: "ONLINE",
  snapshot_checked_at: "2026-03-01T00:00:00+00:00",
  grace_settings_available: true,
  grace_ends_at: "2027-01-08T00:00:00+00:00",
  activation_service_available: true,
  can_activate: true,
  account_quota: {
    BOSS: { used: 12, limit: 1500, unlimited: false },
    PROVIDER: { used: null, limit: null, unlimited: true },
  },
  ...overrides,
})

const activationPayload = (overrides: Record<string, unknown> = {}) => ({
  id: "code-1",
  store_slug: "shenglang",
  tier: "PRO",
  kind: "INITIAL",
  contract_id: "contract-1",
  reissued_from: null,
  starts_at: "2026-01-01T00:00:00+00:00",
  ends_at: "2027-01-01T00:00:00+00:00",
  created_at: "2026-01-01T00:00:00+00:00",
  activated_at: "2026-01-02T00:00:00+00:00",
  voided_at: null,
  void_reason: null,
  newly_activated: true,
  license_recheck: "ONLINE",
  ...overrides,
})

function scope(overrides: Partial<LicenseScope> = {}): LicenseScope {
  return {
    storeSlug: "shenglang",
    sessionRevision: 3,
    userId: 7,
    sessionId: "session-1",
    ...overrides,
  }
}

await test("授权路径使用 adminClient 前缀且无末尾斜杠", () => {
  assert.equal(LICENSE_ACTIVATE_PATH, "/admin/license/activate")
  assert.equal(LICENSE_ACTIVATE_PATH.endsWith("/"), false)
})

await test("解析授权状态并保留资格、期限与账号额度", () => {
  const status = parseLicenseStatus(statusPayload())
  assert.equal(status.status, "ACTIVE")
  assert.equal(status.tier, "PRO")
  assert.equal(status.can_activate, true)
  assert.equal(status.current?.id, "term-1")
  assert.equal(status.scheduled, null)
  assert.equal(status.account_quota?.BOSS.used, 12)
  assert.equal(canShowActivationForm(status), true)
  assert.equal(licenseEligibilityMessage(status), "")
  assert.equal(quotaText(status.account_quota?.BOSS ?? { used: null, limit: null, unlimited: false }), "已用 12 / 上限 1500")
  assert.equal(quotaText(status.account_quota?.PROVIDER ?? { used: null, limit: null, unlimited: false }), "不限")
  assert.deepEqual(licenseRestrictionLabels(status), [])
})

await test("未授权状态展示后端限制且不自行推断资格", () => {
  const status = parseLicenseStatus(
    statusPayload({
      status: "UNLICENSED",
      tier: null,
      current: null,
      allow_new_accounts: false,
      allow_new_benefits: false,
      can_open_store: false,
      can_activate: false,
    }),
  )
  assert.deepEqual(licenseRestrictionLabels(status), [
    "新增账号",
    "新增增值功能",
    "首次开业",
  ])
  assert.equal(canShowActivationForm(status), false)
  assert.match(licenseEligibilityMessage(status), /超级管理员或经平台授权的本店管理员/)
})

await test("授权状态拒绝畸形响应和不自洽的账号额度", () => {
  const invalidValues: unknown[] = [
    null,
    {},
    statusPayload({ status: "UNKNOWN" }),
    statusPayload({ tier: "VIP" }),
    statusPayload({ can_activate: "true" }),
    statusPayload({ grace_days: -1 }),
    statusPayload({ grace_ends_at: "not-a-date" }),
    statusPayload({ current: { id: "term-1" } }),
    statusPayload({ account_quota: { BOSS: { used: 0, limit: 1, unlimited: false } } }),
    statusPayload({
      account_quota: {
        BOSS: { used: 0, limit: 10, unlimited: true },
        PROVIDER: { used: 0, limit: 10, unlimited: false },
      },
    }),
  ]
  for (const value of invalidValues) {
    assert.throws(() => parseLicenseStatus(value), /格式异常/)
  }
})

await test("只有后端明确可激活且在线可用时才显示输入与确认", () => {
  const online = parseLicenseStatus(statusPayload())
  assert.equal(canShowActivationForm(online), true)

  const denied = parseLicenseStatus(statusPayload({ can_activate: false }))
  assert.equal(canShowActivationForm(denied), false)
  assert.match(licenseEligibilityMessage(denied), /超级管理员或经平台授权/)

  const offline = parseLicenseStatus(
    statusPayload({
      can_activate: null,
      license_source: "CACHE",
      activation_service_available: false,
    }),
  )
  assert.equal(canShowActivationForm(offline), false)
  assert.match(licenseEligibilityMessage(offline), /离线或服务暂不可用/)

  const unavailable = parseLicenseStatus(
    statusPayload({ activation_service_available: false }),
  )
  assert.equal(canShowActivationForm(unavailable), false)
  assert.match(licenseEligibilityMessage(unavailable), /离线或服务暂不可用/)

  const unknown = parseLicenseStatus(statusPayload({ can_activate: null }))
  assert.equal(canShowActivationForm(unknown), false)
  assert.match(licenseEligibilityMessage(unknown), /暂无法确认/)
})

await test("激活结果校验当前门店归属并区分新激活、同码重放和已取消", () => {
  const parsed = parseLicenseActivationResult(activationPayload(), "shenglang")
  assert.equal(parsed.storeSlug, "shenglang")
  assert.equal(parsed.newlyActivated, true)
  assert.equal(activationSuccessMessage(parsed), "授权已激活。")

  assert.throws(
    () => parseLicenseActivationResult(activationPayload({ store_slug: "xinan" }), "shenglang"),
    /不属于当前门店/,
  )
  for (const invalid of [
    activationPayload({ activated_at: null }),
    activationPayload({ license_recheck: "MISSING" }),
    activationPayload({ newly_activated: "yes" }),
    activationPayload({ starts_at: "bad" }),
  ]) {
    assert.throws(
      () => parseLicenseActivationResult(invalid, "shenglang"),
      /格式异常/,
    )
  }

  const replay = parseLicenseActivationResult(
    activationPayload({ newly_activated: false }),
    "shenglang",
  )
  assert.match(activationSuccessMessage(replay), /此前已在本店激活.*原结果/)

  const cancelled = parseLicenseActivationResult(
    activationPayload({
      newly_activated: false,
      voided_at: "2026-02-01T00:00:00+00:00",
      void_reason: "平台取消待生效安排",
    }),
    "shenglang",
  )
  assert.match(activationSuccessMessage(cancelled), /安排已取消.*未重新生效/)

  const recheckFailed = parseLicenseActivationResult(
    activationPayload({ license_recheck: "UNAVAILABLE" }),
    "shenglang",
  )
  assert.match(activationSuccessMessage(recheckFailed), /状态复核暂不可用/)
})

await test("写失败区分服务端拒绝、会话变化和结果未确认", () => {
  const rejected = Object.assign(new Error("授权码无效或已作废"), { status: 400 })
  assert.deepEqual(classifyLicenseWriteFailure(rejected), {
    kind: "rejected",
    message: "授权码无效或已作废",
    status: 400,
  })
  assert.equal(
    classifyLicenseWriteFailure(
      Object.assign(new Error("无门店授权激活权限"), { status: 403 }),
    ).kind,
    "rejected",
  )
  assert.equal(classifyLicenseWriteFailure(Object.assign(new Error("登录已失效"), { status: 401 })).kind, "session_changed")
  assert.equal(
    classifyLicenseWriteFailure(
      Object.assign(new Error("账号或登录状态已变化"), { code: "SESSION_CHANGED" }),
    ).kind,
    "session_changed",
  )
  for (const cause of [
    Object.assign(new Error("网络连接失败"), { status: 0 }),
    Object.assign(new Error("授权服务暂不可用"), { status: 503 }),
    Object.assign(new Error("请求超时"), { status: 408 }),
    new Error("断网"),
  ]) {
    assert.equal(classifyLicenseWriteFailure(cause).kind, "unconfirmed")
  }
  assert.equal(
    classifyLicenseWriteFailure(Object.assign(new Error("请求较多"), { status: 429 })).kind,
    "rejected",
  )
})

await test("会话与门店范围必须同时一致才允许回写", () => {
  const expected = scope()
  assert.equal(licenseScopeActive(expected, scope()), true)
  assert.equal(licenseScopeActive(expected, scope({ storeSlug: "xinan" })), false)
  assert.equal(licenseScopeActive(expected, scope({ sessionRevision: 4 })), false)
  assert.equal(licenseScopeActive(expected, scope({ sessionId: "session-2" })), false)
  assert.equal(licenseScopeActive(expected, scope({ userId: 8 })), false)
  assert.equal(licenseScopeActive(scope(), scope({ userId: null })), false)
  assert.equal(licenseScopeActive(scope({ sessionId: "" }), scope({ sessionId: "" })), false)
  assert.notEqual(licenseScopeKey(scope()), licenseScopeKey(scope({ storeSlug: "xinan" })))

  const captured = captureLicenseScope("shenglang", {
    revision: 3,
    sessionId: "session-1",
    user: { id: 7 },
  })
  assert.deepEqual(captured, expected)
})

await test("提交或核对期间切店、换会话时丢弃结果且不再 GET", async () => {
  const calls: string[] = []
  let current = scope()
  const outcome = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: current,
    currentScope: () => current,
    submit: async () => {
      calls.push("post")
      current = scope({ storeSlug: "xinan" })
      return parseLicenseActivationResult(activationPayload(), "shenglang")
    },
    readStatus: async () => {
      calls.push("get")
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.deepEqual(outcome, { kind: "scope_changed" })
  assert.deepEqual(calls, ["post"])

  const beforeCalls: string[] = []
  const mismatch = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope({ storeSlug: "xinan" }),
    submit: async () => {
      beforeCalls.push("post")
      return parseLicenseActivationResult(activationPayload(), "shenglang")
    },
    readStatus: async () => {
      beforeCalls.push("get")
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.deepEqual(mismatch, { kind: "scope_changed" })
  assert.deepEqual(beforeCalls, [])
})

await test("激活成功只提交一次并重读状态；状态复核失败仍保留已确认结果", async () => {
  let submitCalls = 0
  let readCalls = 0
  const outcome = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async (code) => {
      submitCalls += 1
      assert.equal(code, "one-time-code")
      return parseLicenseActivationResult(activationPayload(), "shenglang")
    },
    readStatus: async () => {
      readCalls += 1
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.equal(outcome.kind, "activated")
  if (outcome.kind === "activated") {
    assert.equal(outcome.message, "授权已激活。")
    assert.equal(outcome.status?.status, "ACTIVE")
    assert.equal(outcome.statusError, "")
  }
  assert.equal(submitCalls, 1)
  assert.equal(readCalls, 1)

  let readFailedSubmit = 0
  const readFailed = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async () => {
      readFailedSubmit += 1
      return parseLicenseActivationResult(activationPayload(), "shenglang")
    },
    readStatus: async () => {
      throw new Error("状态复核暂不可用")
    },
  })
  assert.equal(readFailed.kind, "activated")
  if (readFailed.kind === "activated") {
    assert.equal(readFailed.message, "授权已激活。")
    assert.equal(readFailed.status, null)
    assert.match(readFailed.statusError, /状态复核暂不可用/)
  }
  assert.equal(readFailedSubmit, 1)
})

await test("断网先 GET 核对状态，不自动重试且不声称已激活", async () => {
  let submitCalls = 0
  let readCalls = 0
  let submittedCode = ""
  const outcome = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async (code) => {
      submitCalls += 1
      submittedCode = code
      throw Object.assign(new Error("网络中断，操作结果尚未确认，请保留原请求并核对结果"), {
        status: 0,
      })
    },
    readStatus: async () => {
      readCalls += 1
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.equal(outcome.kind, "unconfirmed")
  if (outcome.kind === "unconfirmed") {
    assert.match(outcome.message, /尚未确认/)
    assert.match(outcome.message, /已重新读取授权状态/)
    assert.match(outcome.message, /未自动重试/)
    assert.match(outcome.message, /原授权码/)
    assert.match(outcome.message, /服务端会返回原结果/)
    assert.doesNotMatch(outcome.message, /已激活|激活成功/)
    assert.equal(outcome.status?.status, "ACTIVE")
    assert.equal(outcome.statusError, "")
  }
  assert.equal(submitCalls, 1)
  assert.equal(readCalls, 1)
  assert.equal(submittedCode, "one-time-code")
})

await test("断网后 GET 也失败时保留原码并禁止在确认前重复提交", async () => {
  let submitCalls = 0
  let readCalls = 0
  const outcome = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async () => {
      submitCalls += 1
      throw new Error("网络连接失败，请检查网络后重试")
    },
    readStatus: async () => {
      readCalls += 1
      throw new Error("网络连接失败，请检查网络后重试")
    },
  })
  assert.equal(outcome.kind, "unconfirmed")
  if (outcome.kind === "unconfirmed") {
    assert.match(outcome.message, /激活结果尚未确认/)
    assert.match(outcome.message, /重新读取授权状态失败/)
    assert.match(outcome.message, /不要重复提交/)
    assert.match(outcome.message, /原授权码已保留/)
    assert.doesNotMatch(outcome.message, /已激活|激活成功/)
    assert.equal(outcome.status, null)
    assert.match(outcome.statusError, /网络连接失败/)
  }
  assert.equal(submitCalls, 1)
  assert.equal(readCalls, 1)
})

await test("已知拒绝保留服务端原因且不自动重读或重试", async () => {
  let submitCalls = 0
  let readCalls = 0
  const outcome = await reconcileLicenseActivation({
    code: "wrong-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async () => {
      submitCalls += 1
      throw Object.assign(new Error("授权码无效或已作废"), { status: 400 })
    },
    readStatus: async () => {
      readCalls += 1
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.equal(outcome.kind, "rejected")
  if (outcome.kind === "rejected") {
    assert.equal(outcome.failure.status, 400)
    assert.equal(outcome.failure.message, "授权码无效或已作废")
  }
  assert.equal(submitCalls, 1)
  assert.equal(readCalls, 0)
})

await test("结果格式异常或跨店响应不作为激活成功，转入 GET 核对", async () => {
  let submitCalls = 0
  let readCalls = 0
  const outcome = await reconcileLicenseActivation({
    code: "one-time-code",
    scope: scope(),
    currentScope: () => scope(),
    submit: async (_code, target) => {
      submitCalls += 1
      return parseLicenseActivationResult(
        activationPayload({ store_slug: "xinan" }),
        target.storeSlug,
      )
    },
    readStatus: async () => {
      readCalls += 1
      return parseLicenseStatus(statusPayload())
    },
  })
  assert.equal(outcome.kind, "unconfirmed")
  if (outcome.kind === "unconfirmed") {
    assert.match(outcome.message, /尚未确认/)
    assert.doesNotMatch(outcome.message, /已激活|激活成功/)
  }
  assert.equal(submitCalls, 1)
  assert.equal(readCalls, 1)
})

await test("读取失败消息保留服务端或网络原因并提供默认提示", () => {
  assert.equal(licenseReadErrorMessage(new Error("服务返回异常，请稍后重试")), "服务返回异常，请稍后重试")
  assert.equal(licenseReadErrorMessage("断线"), "授权状态读取失败，请检查网络后重试。")
  assert.equal(licenseReadErrorMessage(new Error("   ")), "授权状态读取失败，请检查网络后重试。")
})
