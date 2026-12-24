import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import {
  PlatformNetworkError,
  PlatformRequestError,
  PlatformSessionError,
  type PlatformProfile,
} from "../src/lib/platform-session.ts"
import {
  FEATURE_MODES,
  LICENSE_FEATURES,
  MAX_GRACE_DAYS,
  RESET_SELECTION,
  featureChangeIsDifferent,
  featureChangeTarget,
  featureModes,
  hasGlobalSuperAdmin,
  licenseFeatureStateText,
  licenseNoticesPath,
  licenseNoticeReadPath,
  licenseRequestFailure,
  licenseRulesScope,
  licenseScopeKey,
  licenseScopeMatches,
  licenseTierFeaturePath,
  licenseTierFeaturesPath,
  licenseWriteFailure,
  parseGraceDaysInput,
  parseLicenseFeatureDetail,
  parseLicenseFeatureResult,
  parseLicenseNotices,
  parseLicenseSettings,
  parseLicenseTierFeatures,
  reconcileLicenseFeature,
  reconcileLicenseNotice,
  reconcileLicenseSettings,
  type FeatureMode,
  type LicenseSettings,
  type LicenseTier,
} from "../src/lib/platform-license-rules.ts"

const actorId = "11111111-1111-4111-8111-111111111111"
const profile = (grants: PlatformProfile["grants"]): PlatformProfile => ({
  id: actorId,
  username: "license-admin",
  nickname: "授权管理员",
  identity_type: "platform",
  grants,
  capabilities: [],
})
const globalAdmin = profile([{ role: "SUPER_ADMIN", scope_slug: "*" }])

function tierFeatures(tier: LicenseTier) {
  const features: Record<string, { mode: string; default_mode: string; overridden: boolean }> = {}
  for (const feature of LICENSE_FEATURES) {
    const mode: FeatureMode = featureModes(feature)[0] ?? "OFF"
    features[feature] = { mode, default_mode: mode, overridden: false }
  }
  features.PROMOTIONS = { mode: "FULL", default_mode: features.PROMOTIONS?.default_mode ?? "OFF", overridden: true }
  return {
    tier,
    annual_price_fen: 288000,
    boss_limit: 500,
    provider_limit: null,
    features,
  }
}

void test("仅同一会话有效的全局 * 平台超级管理员可进入", () => {
  assert.equal(hasGlobalSuperAdmin(globalAdmin), true)
  assert.equal(hasGlobalSuperAdmin(profile([{ role: "SUPER_ADMIN", scope_slug: "shenglang" }])), false)
  assert.equal(hasGlobalSuperAdmin(profile([{ role: "FINANCE", scope_slug: "*" }])), false)
  const scope = licenseRulesScope(globalAdmin, { profile: globalAdmin, sessionId: "session-1" })
  assert.ok(scope)
  assert.equal(licenseScopeKey(scope), `${scope.sessionId}:${actorId}:SUPER_ADMIN:*`)
  assert.equal(licenseScopeMatches(globalAdmin, { profile: globalAdmin, sessionId: "session-1" }, scope), true)
  assert.equal(licenseScopeMatches(globalAdmin, { profile: globalAdmin, sessionId: "session-2" }, scope), false)
  assert.equal(licenseRulesScope(globalAdmin, null), null)
  assert.equal(licenseRulesScope(globalAdmin, {
    profile: { ...globalAdmin, id: "22222222-2222-4222-8222-222222222222" },
    sessionId: "session-1",
  }), null)
  const revoked = { ...globalAdmin, grants: [{ role: "FINANCE" as const, scope_slug: "*" }] }
  assert.equal(licenseRulesScope(globalAdmin, { profile: revoked, sessionId: "session-1" }), null)
  assert.equal(licenseScopeMatches(revoked, { profile: revoked, sessionId: "session-1" }, scope), false)
})

void test("默认授权配置与宽限期输入按后端整数范围校验", () => {
  assert.deepEqual(parseLicenseSettings({ default_grace_days: 0 }), { default_grace_days: 0 })
  assert.deepEqual(parseLicenseSettings({ default_grace_days: MAX_GRACE_DAYS }), { default_grace_days: MAX_GRACE_DAYS })
  for (const bad of [
    null,
    { default_grace_days: -1 },
    { default_grace_days: 1.5 },
    { default_grace_days: "7" },
    { default_grace_days: MAX_GRACE_DAYS + 1 },
    { default_grace_days: 7, extra: true },
  ]) {
    assert.throws(() => parseLicenseSettings(bad))
  }
  assert.equal(parseGraceDaysInput("0"), 0)
  assert.equal(parseGraceDaysInput(" 10 "), 10)
  assert.equal(parseGraceDaysInput(String(MAX_GRACE_DAYS)), MAX_GRACE_DAYS)
  for (const bad of ["", "-1", "1.5", "1e3", "1000000000", "abc", "9999999999"]) {
    assert.equal(parseGraceDaysInput(bad), null)
  }
})

void test("档位默认功能严格校验档位、功能集合、枚举与覆盖关系", () => {
  const parsed = parseLicenseTierFeatures(tierFeatures("BASIC"), "BASIC")
  assert.equal(parsed.tier, "BASIC")
  assert.equal(parsed.features.length, LICENSE_FEATURES.length)
  assert.equal(parsed.features.find(item => item.feature === "PROMOTIONS")?.overridden, true)
  assert.throws(() => parseLicenseTierFeatures(tierFeatures("BASIC"), "PRO"), /响应格式异常/)
  const missing = tierFeatures("PRO")
  delete missing.features.LOTTERY
  assert.throws(() => parseLicenseTierFeatures(missing, "PRO"), /响应格式异常/)
  const extra = { ...tierFeatures("PRO"), features: { ...tierFeatures("PRO").features, UNKNOWN: { mode: "OFF", default_mode: "OFF", overridden: false } } }
  assert.throws(() => parseLicenseTierFeatures(extra, "PRO"), /响应格式异常/)
  const badMode = tierFeatures("BASIC")
  badMode.features.PROMOTIONS = { mode: "BASIC", default_mode: "OFF", overridden: true }
  assert.throws(() => parseLicenseTierFeatures(badMode, "BASIC"), /响应格式异常/)
  const badDefault = tierFeatures("BASIC")
  badDefault.features.PAYROLL = { mode: "FULL", default_mode: "BASIC", overridden: false }
  assert.throws(() => parseLicenseTierFeatures(badDefault, "BASIC"), /响应格式异常/)
  assert.ok(FEATURE_MODES.includes("BASIC"))
  assert.ok(FEATURE_MODES.includes("RECENT"))
})

void test("功能模式只提交允许枚举或恢复默认，并生成准确前值", () => {
  assert.equal(featureChangeTarget("PROMOTIONS", "OFF", "BASIC"), null)
  assert.equal(featureChangeTarget("PROMOTIONS", "OFF", "FULL")?.expectedOverridden, true)
  assert.deepEqual(featureChangeTarget("PAYROLL", "OFF", "BASIC"), {
    mode: "BASIC", expectedMode: "BASIC", expectedOverridden: true,
  })
  assert.deepEqual(featureChangeTarget("AUDIT_LOG_VIEW", "RECENT", "RECENT"), {
    mode: "RECENT", expectedMode: "RECENT", expectedOverridden: true,
  })
  assert.deepEqual(featureChangeTarget("PROMOTIONS", "FULL", RESET_SELECTION), {
    mode: null, expectedMode: "FULL", expectedOverridden: false,
  })
  assert.equal(featureChangeIsDifferent(
    { mode: "OFF", default_mode: "OFF", overridden: false },
    { mode: null, expectedMode: "OFF", expectedOverridden: false },
  ), false)
  assert.equal(licenseFeatureStateText({ mode: "FULL", default_mode: "OFF", overridden: true }), "完整（覆盖）")
  assert.equal(licenseFeatureStateText({ mode: "OFF", default_mode: "OFF", overridden: false }), "关闭（默认）")
})

void test("功能详情校验对象匹配并解析变更审计", () => {
  const detail = parseLicenseFeatureDetail({
    tier: "PRO",
    feature: "PROMOTIONS",
    mode: "FULL",
    default_mode: "FULL",
    overridden: true,
    audit_events: [{
      id: 3,
      created_at: "2026-12-01T00:00:00+00:00",
      actor: { id: actorId, username: "license-admin", nickname: "授权管理员" },
      before_recorded: true,
      before_override: "OFF",
      after_recorded: true,
      after_override: "FULL",
    }],
  }, { tier: "PRO", feature: "PROMOTIONS" })
  assert.equal(detail.audit_events.length, 1)
  assert.equal(detail.audit_events[0]?.before_override, "OFF")
  assert.throws(() => parseLicenseFeatureDetail({
    tier: "BASIC", feature: "PROMOTIONS", mode: "FULL", default_mode: "FULL", overridden: true, audit_events: [],
  }, { tier: "PRO", feature: "PROMOTIONS" }), /响应格式异常/)
  assert.throws(() => parseLicenseFeatureResult({
    tier: "PRO", feature: "PROMOTIONS", mode: "READ_ONLY", default_mode: "FULL", overridden: false,
  }, { tier: "PRO", feature: "PROMOTIONS" }), /响应格式异常/)
  assert.equal(parseLicenseFeatureResult({
    tier: "PRO", feature: "PROMOTIONS", mode: "FULL", default_mode: "FULL", overridden: true,
  }, { tier: "PRO", feature: "PROMOTIONS" }).mode, "FULL")
})

void test("到期提醒解析未读、游标与门店标识，并拒绝畸形记录", () => {
  const page = parseLicenseNotices({
    results: [{
      id: 9,
      store_slug: "shenglang",
      source: "LICENSE",
      kind: "D7",
      title: "门店授权即将到期",
      detail: "门店授权将于 2026-12-08 00:00 到期",
      is_read: false,
      created_at: "2026-12-01T00:00:00+00:00",
    }],
    unread: 1,
    next_before: null,
  })
  assert.equal(page.results[0]?.store_slug, "shenglang")
  assert.equal(page.unread, 1)
  const first = page.results[0]
  assert.ok(first)
  assert.deepEqual(parseLicenseNotices({ results: [], unread: 0, next_before: null }), { results: [], unread: 0, next_before: null })
  assert.throws(() => parseLicenseNotices({
    results: [{ ...first, store_slug: "Bad Store" }], unread: 1, next_before: null,
  }))
  assert.throws(() => parseLicenseNotices({
    results: [first], unread: 1, next_before: 9,
  }), /响应格式异常/)
  assert.equal(licenseNoticesPath(null), "license-notices")
  assert.equal(licenseNoticesPath(9), "license-notices?before=9")
  assert.equal(licenseTierFeaturesPath("BASIC"), "license-tiers/BASIC/features")
  assert.equal(licenseTierFeaturePath("PRO", "PROMOTIONS"), "license-tiers/PRO/features/PROMOTIONS")
  assert.equal(licenseNoticeReadPath(9), "license-notices/9/read")
})

void test("写失败区分拒绝、确定未执行与结果未知且不盲重试", () => {
  const forbidden = licenseWriteFailure(new PlatformRequestError("无权", 403))
  assert.deepEqual(forbidden, { denied: true, uncertain: false, message: "无权" })
  assert.equal(licenseWriteFailure(new PlatformSessionError("登录失效")).denied, true)
  const invalid = licenseWriteFailure(new PlatformRequestError("参数无效", 400))
  assert.equal(invalid.denied, false)
  assert.equal(invalid.uncertain, false)
  const offline = licenseWriteFailure(new PlatformNetworkError("网络中断"))
  assert.equal(offline.uncertain, true)
  assert.equal(licenseWriteFailure(new PlatformRequestError("超时", 408)).uncertain, true)
  assert.equal(licenseWriteFailure(new PlatformRequestError("暂不可用", 503)).uncertain, true)
  assert.equal(licenseRequestFailure(new PlatformRequestError("无权读取", 403)).denied, true)
  assert.equal(licenseRequestFailure(new PlatformNetworkError("离线")).denied, false)
  assert.equal(licenseRequestFailure(new Error("解析失败")).message, "解析失败")
})

void test("超时后按原记录核对设置、功能与通知，区分已生效、未生效和已变化", () => {
  const scope = licenseRulesScope(globalAdmin, { profile: globalAdmin, sessionId: "session-1" })
  assert.ok(scope)
  const original: LicenseSettings = { default_grace_days: 7 }
  const settingsIntent = { kind: "settings" as const, scope, original, target: { default_grace_days: 10 } }
  assert.equal(reconcileLicenseSettings(settingsIntent, { default_grace_days: 10 }), "APPLIED")
  assert.equal(reconcileLicenseSettings(settingsIntent, { default_grace_days: 7 }), "NOT_APPLIED")
  assert.equal(reconcileLicenseSettings(settingsIntent, { default_grace_days: 12 }), "CHANGED")

  const featureIntent = {
    kind: "feature" as const, scope, tier: "BASIC" as const, feature: "PROMOTIONS" as const,
    original: { mode: "OFF" as const, default_mode: "OFF" as const, overridden: false },
    targetMode: "FULL" as const,
  }
  assert.equal(reconcileLicenseFeature(featureIntent, { mode: "FULL", default_mode: "OFF", overridden: true }), "APPLIED")
  assert.equal(reconcileLicenseFeature(featureIntent, { mode: "OFF", default_mode: "OFF", overridden: false }), "NOT_APPLIED")
  assert.equal(reconcileLicenseFeature(featureIntent, { mode: "READ_ONLY", default_mode: "OFF", overridden: true }), "CHANGED")
  const resetIntent = { ...featureIntent, original: { mode: "READ_ONLY" as const, default_mode: "OFF" as const, overridden: true }, targetMode: null }
  assert.equal(reconcileLicenseFeature(resetIntent, { mode: "OFF", default_mode: "OFF", overridden: false }), "APPLIED")
  assert.equal(reconcileLicenseFeature(resetIntent, { mode: "READ_ONLY", default_mode: "OFF", overridden: true }), "NOT_APPLIED")

  const noticeIntent = {
    kind: "notice" as const, scope, notice: { id: 9, store_slug: "shenglang" }, before: null,
  }
  const notice = {
    id: 9, store_slug: "shenglang", source: "LICENSE" as const, kind: "D7" as const,
    title: "门店授权即将到期", detail: "明细", is_read: false, created_at: "2026-12-01T00:00:00+00:00",
  }
  assert.equal(reconcileLicenseNotice(noticeIntent, { results: [{ ...notice, is_read: true }], unread: 0, next_before: null }), "APPLIED")
  assert.equal(reconcileLicenseNotice(noticeIntent, { results: [notice], unread: 1, next_before: null }), "NOT_APPLIED")
  assert.equal(reconcileLicenseNotice(noticeIntent, { results: [{ ...notice, store_slug: "xinan", is_read: true }], unread: 0, next_before: null }), "CHANGED")
  assert.equal(reconcileLicenseNotice(noticeIntent, { results: [], unread: 0, next_before: null }), "CHANGED")
})

void test("通知核对保留原页游标并按原通知 id 与原店核对", () => {
  const scope = licenseRulesScope(globalAdmin, { profile: globalAdmin, sessionId: "session-1" })
  assert.ok(scope)
  const noticeIntent = {
    kind: "notice" as const, scope,
    notice: { id: 37, store_slug: "shenglang" }, before: 41,
  }
  assert.equal(licenseNoticesPath(noticeIntent.before), "license-notices?before=41")
  const notice = {
    id: 37, store_slug: "shenglang", source: "LICENSE" as const, kind: "D7" as const,
    title: "门店授权即将到期", detail: "明细", is_read: false, created_at: "2026-12-01T00:00:00+00:00",
  }
  assert.equal(reconcileLicenseNotice(
    noticeIntent, { results: [{ ...notice, is_read: true }], unread: 0, next_before: null },
  ), "APPLIED")
  assert.equal(reconcileLicenseNotice(
    noticeIntent, { results: [{ ...notice, id: 38, is_read: true }], unread: 0, next_before: null },
  ), "CHANGED")
  assert.equal(reconcileLicenseNotice(
    noticeIntent, { results: [{ ...notice, store_slug: "xinan", is_read: true }], unread: 0, next_before: null },
  ), "CHANGED")
  assert.equal(reconcileLicenseNotice(
    noticeIntent, { results: [], unread: 1, next_before: null },
  ), "CHANGED")
})

void test("通知核对请求按 intent.before 查询原页", () => {
  const source = readFileSync(
    resolve(dirname(fileURLToPath(import.meta.url)), "../src/components/PlatformLicenseRules.tsx"),
    "utf8",
  )
  assert.match(source, /licenseNoticesPath\(intent\.before\)/)
  assert.doesNotMatch(source, /intent\.notice\.before/)
})
