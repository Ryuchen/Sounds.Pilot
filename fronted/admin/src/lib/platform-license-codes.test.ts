/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import {
  EMPTY_ISSUE_FORM,
  MAX_GRACE_DAYS,
  buildGraceOverridePayload,
  buildIssuePayload,
  graceChangePlan,
  gracePlanStillCurrent,
  issueFormErrors,
  licenseAccess,
  licenseActivatorPath,
  licenseActivatorsPath,
  licenseContext,
  licenseListPath,
  licenseReissuePath,
  licenseSessionMatches,
  licenseStatusPath,
  licenseVoidPath,
  parseAccountId,
  parseActivatorResult,
  parseGraceDaysOverride,
  parseIssuedCode,
  parseLicenseActivators,
  parseLicensePage,
  parseLicenseStatus,
  parseReason,
  parseRmbFen,
  parseTierQuota,
  parseVoidResult,
  pendingVerifyCursor,
  tierQuotaPath,
  verifyActivatorPending,
  verifyCodePending,
  verifyGracePending,
} from "./platform-license-codes.ts"
import type { GracePending } from "./platform-license-codes.ts"
import type { PlatformProfile, PlatformStore } from "./platform-session.ts"

const actorId = "11111111-1111-4111-8111-111111111111"
const otherActorId = "22222222-2222-4222-8222-222222222222"
const sessionId = "session-1"
const storeId = 2
const storeSlug = "shenglang"
const codeId = "33333333-3333-4333-8333-333333333333"
const contractId = "44444444-4444-4444-8444-444444444444"
const replacementId = "55555555-5555-4555-8555-555555555555"
const now = Date.parse("2026-11-10T00:00:00.000Z")
const startsAt = "2026-11-11T00:00:00.000Z"
const endsAt = "2027-11-11T00:00:00.000Z"

const profile: PlatformProfile = {
  id: actorId,
  username: "root",
  nickname: "平台超管",
  identity_type: "platform",
  grants: [{ role: "SUPER_ADMIN", scope_slug: "*" }],
  capabilities: [],
}
const store: Pick<PlatformStore, "id" | "slug"> = { id: storeId, slug: storeSlug }
const actor = { id: actorId, username: "root", nickname: "平台超管" }

function row(overrides: Record<string, unknown> = {}) {
  return {
    id: codeId,
    store_slug: storeSlug,
    tier: "BASIC",
    kind: "INITIAL",
    contract_id: contractId,
    reissued_from: null,
    starts_at: startsAt,
    ends_at: endsAt,
    created_at: "2026-11-10T01:00:00.000Z",
    activated_at: null,
    voided_at: null,
    void_reason: "",
    backdate_reason: null,
    created_by: actor,
    voided_by: null,
    activated_by_account_id: null,
    ...overrides,
  }
}

function summary(overrides: Record<string, unknown> = {}) {
  return {
    id: codeId,
    store_slug: storeSlug,
    tier: "BASIC",
    kind: "INITIAL",
    contract_id: contractId,
    reissued_from: null,
    starts_at: startsAt,
    ends_at: endsAt,
    created_at: "2026-11-10T01:00:00.000Z",
    activated_at: null,
    voided_at: null,
    void_reason: "",
    ...overrides,
  }
}

const status = {
  status: "ACTIVE",
  tier: "BASIC",
  allow_new_accounts: true,
  allow_new_benefits: true,
  can_open_store: true,
  grace_days: 7,
  default_grace_days: 7,
  grace_days_override: null,
  current: { id: codeId, kind: "INITIAL", tier: "BASIC", starts_at: startsAt, ends_at: endsAt, effective_at: startsAt },
  scheduled: null,
  feature_modes: { PROMOTIONS: "OFF", PAYROLL: "BASIC" },
}

await test("只允许同一会话有效的全局 * SUPER_ADMIN，且绑定门店 id 和 slug", () => {
  assert.equal(licenseAccess(profile, store), true)
  assert.equal(licenseAccess({ ...profile, grants: [{ role: "SUPER_ADMIN", scope_slug: storeSlug }] }, store), false)
  assert.equal(licenseAccess({ ...profile, grants: [{ role: "FINANCE", scope_slug: "*" }] }, store), false)
  assert.equal(licenseAccess(profile, { id: storeId, slug: "INVALID" }), false)
  const context = licenseContext({ profile, sessionId }, profile, store)
  assert.deepEqual(context, { actorId, sessionId, storeId, storeSlug })
  assert.equal(licenseContext(null, profile, store), null)
  assert.equal(licenseContext({ profile: { ...profile, id: otherActorId }, sessionId }, profile, store), null)
  assert.equal(context !== null && licenseSessionMatches({ profile, sessionId }, profile, store, context), true)
  assert.equal(context !== null && licenseSessionMatches({ profile, sessionId: "session-2" }, profile, store, context), false)
  assert.equal(context !== null && licenseSessionMatches({ profile, sessionId }, profile, { id: 3, slug: storeSlug }, context), false)
  assert.equal(context !== null && licenseSessionMatches({ profile, sessionId }, profile, { id: storeId, slug: "xinan" }, context), false)
  assert.equal(context !== null && licenseSessionMatches({
    profile: { ...profile, grants: [{ role: "SUPER_ADMIN", scope_slug: storeSlug }] }, sessionId,
  }, { ...profile, grants: [{ role: "SUPER_ADMIN", scope_slug: storeSlug }] }, store, context), false)
})

await test("路径绑定当前门店和对象，拒绝无效编号或游标", () => {
  assert.equal(licenseListPath(storeId, null), "store-management/2/licenses")
  assert.match(licenseListPath(storeId, "a+b/c"), /^store-management\/2\/licenses\?cursor=a%2Bb%2Fc$/)
  assert.throws(() => licenseListPath(0, null), /门店编号/)
  assert.throws(() => licenseListPath(storeId, "bad\ncursor"), /游标/)
  assert.equal(licenseStatusPath(storeId), "store-management/2/license-status")
  assert.equal(licenseActivatorsPath(storeId), "store-management/2/license-activators")
  assert.equal(licenseActivatorPath(storeId, 9), "store-management/2/license-activators/9")
  assert.equal(licenseVoidPath(codeId), `licenses/${codeId}/void`)
  assert.equal(licenseReissuePath(codeId), `licenses/${codeId}/reissue`)
  assert.equal(tierQuotaPath("PRO"), "license-tiers/PRO/features")
  assert.throws(() => licenseVoidPath("not-a-uuid"), /授权记录/)
  assert.throws(() => licenseActivatorPath(storeId, 0), /账号编号/)
})

await test("授权记录列表校验门店归属、唯一性且不回显授权码字段", () => {
  const page = parseLicensePage({ results: [row()], next_cursor: "next-token" }, { storeSlug })
  assert.equal(page.results[0]?.contract_id, contractId)
  assert.equal(page.results[0]?.backdate_reason, null)
  assert.equal(page.next_cursor, "next-token")
  assert.throws(() => parseLicensePage({ results: [row({ store_slug: "xinan" })], next_cursor: null }, { storeSlug }), /不属于当前门店/)
  assert.throws(() => parseLicensePage({ results: [row(), row()], next_cursor: null }, { storeSlug }), /重复/)
  assert.throws(() => parseLicensePage({ results: [{ ...row(), license_code: "fake-only-test" }], next_cursor: null }, { storeSlug }), /授权记录格式异常/)
  assert.throws(() => parseLicensePage({ results: [row({ tier: "CUSTOM" })], next_cursor: null }, { storeSlug }), /授权档位/)
  assert.throws(() => parseLicensePage({ results: [], next_cursor: "" }, { storeSlug }), /游标/)
})

await test("签发、补发和作废响应核对原对象，格式异常不附带明文码", () => {
  const issued = parseIssuedCode({ ...summary(), license_code: "fake-issue-code-for-test" }, { storeSlug, tier: "BASIC", kind: "INITIAL" })
  assert.equal(issued.record.contract_id, contractId)
  assert.equal(issued.license_code, "fake-issue-code-for-test")
  assert.throws(() => parseIssuedCode({ ...summary({ store_slug: "xinan" }), license_code: "fake" }, { storeSlug }), (error: unknown) => {
    assert.match(String(error), /不属于当前门店/)
    assert.doesNotMatch(String(error), /fake/)
    return true
  })
  assert.throws(() => parseIssuedCode({ ...summary(), license_code: "bad code" }, { storeSlug }), /格式异常/)
  assert.throws(() => parseIssuedCode(summary(), { storeSlug }), /格式异常/)
  const reissued = parseIssuedCode({
    ...summary({ id: replacementId, reissued_from: codeId }), license_code: "fake-reissue-code-for-test",
  }, { storeSlug, fromId: codeId })
  assert.equal(reissued.record.reissued_from, codeId)
  assert.throws(() => parseIssuedCode({
    ...summary({ id: replacementId, reissued_from: otherActorId }), license_code: "fake",
  }, { storeSlug, fromId: codeId }), /原授权不一致/)
  const voided = parseVoidResult(summary({ voided_at: "2026-11-10T02:00:00.000Z", void_reason: "授权码丢失" }), {
    storeSlug, codeId,
  })
  assert.equal(voided.void_reason, "授权码丢失")
  assert.throws(() => parseVoidResult(summary(), { storeSlug, codeId }), /不一致/)
  assert.throws(() => parseVoidResult(summary({ store_slug: "xinan", voided_at: "2026-11-10T02:00:00.000Z" }), {
    storeSlug, codeId,
  }), /不一致/)
})

await test("授权状态、档位额度和激活经办人响应按服务端字段解析", () => {
  const parsed = parseLicenseStatus(status)
  assert.equal(parsed.status, "ACTIVE")
  assert.equal(parsed.current?.tier, "BASIC")
  assert.equal(parsed.grace_days_override, null)
  assert.throws(() => parseLicenseStatus({ ...status, status: "UNKNOWN_STATE" }), /无法识别/)
  assert.throws(() => parseLicenseStatus({ ...status, feature_modes: { PROMOTIONS: "BAD" } }), /功能状态/)
  const quota = parseTierQuota({
    tier: "BASIC", annual_price_fen: 288000, boss_limit: 500, provider_limit: 500, features: {},
  }, "BASIC")
  assert.equal(quota.annual_price_fen, 288000)
  assert.equal(parseTierQuota({
    tier: "ULTRA", annual_price_fen: 588000, boss_limit: null, provider_limit: null, features: {},
  }, "ULTRA").boss_limit, null)
  assert.throws(() => parseTierQuota({
    tier: "PRO", annual_price_fen: 388000, boss_limit: 1500, provider_limit: 2000, features: {},
  }, "BASIC"), /不一致/)
  const activators = parseLicenseActivators({
    store_slug: storeSlug,
    identity_available: false,
    results: [{
      account_id: 9, account_no: "A0009", nickname: null, grant_active: true,
      identity_status: "UNKNOWN", account_eligible: null,
      created_at: "2026-11-10T01:00:00.000Z", updated_at: "2026-11-10T01:00:00.000Z",
    }],
  }, { storeSlug })
  assert.equal(activators.results[0]?.identity_status, "UNKNOWN")
  assert.throws(() => parseLicenseActivators({ store_slug: "xinan", identity_available: false, results: [] }, { storeSlug }), /不属于当前门店/)
  assert.deepEqual(parseActivatorResult({ store_slug: storeSlug, account_id: 9, is_active: true }, {
    storeSlug, accountId: 9, active: true,
  }), { store_slug: storeSlug, account_id: 9, is_active: true })
  assert.throws(() => parseActivatorResult({ store_slug: storeSlug, account_id: 9, is_active: false }, {
    storeSlug, accountId: 9, active: true,
  }), /不一致/)
})

await test("合同人民币金额精确到分，时间、追溯和表单校验不自动提交", () => {
  assert.equal(parseRmbFen("0"), 0)
  assert.equal(parseRmbFen("2880"), 288000)
  assert.equal(parseRmbFen("2880.05"), 288005)
  assert.equal(parseRmbFen("0.5"), 50)
  for (const invalid of ["", "-1", "1.234", "1e3", "1,000", "999999999999999999999"]) {
    assert.equal(parseRmbFen(invalid), null, invalid)
  }
  assert.deepEqual(issueFormErrors(EMPTY_ISSUE_FORM, now), {})
  const payload = buildIssuePayload({
    ...EMPTY_ISSUE_FORM, tier: "PRO", kind: "RENEW", amountYuan: "3880.05",
    startsAt: "2026-11-01T09:00", endsAt: "2027-11-01T09:00", backdateReason: " 补录线下合同 ",
  }, now)
  assert.equal(payload.amount_due_fen, 388005)
  assert.equal(payload.backdate_reason, "补录线下合同")
  assert.ok(payload.starts_at && payload.ends_at && Date.parse(payload.starts_at) < Date.parse(payload.ends_at))
  const blank = buildIssuePayload({ ...EMPTY_ISSUE_FORM }, now)
  assert.deepEqual(blank, { tier: "BASIC", kind: "INITIAL" })
  const past = issueFormErrors({ ...EMPTY_ISSUE_FORM, startsAt: "2026-11-01T09:00" }, now)
  assert.match(past.backdateReason || "", /过去生效须填写追溯原因/)
  assert.match(issueFormErrors({ ...EMPTY_ISSUE_FORM, amountYuan: "1.999" }, now).amountYuan || "", /两位小数/)
  assert.match(issueFormErrors({ ...EMPTY_ISSUE_FORM, tier: "ENTERPRISE" }, now).tier || "", /有效授权档位/)
  assert.match(issueFormErrors({ ...EMPTY_ISSUE_FORM, startsAt: "2026-02-30T09:00" }, now).startsAt || "", /开始时间/)
  assert.match(issueFormErrors({
    ...EMPTY_ISSUE_FORM, startsAt: "2026-12-01T09:00", endsAt: "2026-12-01T09:00",
  }, now).endsAt || "", /晚于开始时间/)
  assert.throws(() => buildIssuePayload({ ...EMPTY_ISSUE_FORM, startsAt: "2026-11-01T09:00" }, now), /追溯原因/)
  assert.equal(parseReason(" 授权码丢失 ", "作废原因"), "授权码丢失")
  assert.throws(() => parseReason("   ", "作废原因"), /作废原因/)
  assert.throws(() => parseReason("x".repeat(201), "作废原因"), /不超过200字/)
  assert.equal(parseAccountId(" 12 "), 12)
  for (const invalid of ["", "0", "-1", "1.5", "abc"]) {
    assert.throws(() => parseAccountId(invalid), /账号编号/)
  }
})

await test("结果未知先核对同一原对象，不推断发码、不自动补发", () => {
  const issuePending = { kind: "issue" as const, payload: { tier: "BASIC" as const, kind: "INITIAL" as const }, baselineIds: [codeId], actorId }
  const matched = verifyCodePending(issuePending, parseLicensePage({
    results: [row({ id: codeId }), row({ id: replacementId, created_by: actor })], next_cursor: null,
  }, { storeSlug }))
  assert.equal(matched.status, "matched")
  assert.match(matched.message, /不会回显/)
  assert.match(matched.message, /不会自动补发/)
  assert.equal(verifyCodePending(issuePending, parseLicensePage({ results: [row()], next_cursor: null }, { storeSlug })).status, "not_found")
  const voidPending = { kind: "void" as const, codeId, reason: "授权码丢失", cursor: "page-token" }
  assert.equal(pendingVerifyCursor(voidPending), "page-token")
  assert.equal(pendingVerifyCursor(issuePending), null)
  assert.equal(verifyCodePending(voidPending, parseLicensePage({
    results: [row({ voided_at: "2026-11-10T02:00:00.000Z", void_reason: "授权码丢失" })], next_cursor: null,
  }, { storeSlug })).status, "applied")
  assert.equal(verifyCodePending(voidPending, parseLicensePage({
    results: [row({ voided_at: "2026-11-10T02:00:00.000Z", void_reason: "其他原因" })], next_cursor: null,
  }, { storeSlug })).status, "mismatch")
  assert.equal(verifyCodePending(voidPending, parseLicensePage({ results: [row()], next_cursor: null }, { storeSlug })).status, "not_found")
  const reissuePending = { kind: "reissue" as const, codeId }
  const reissued = verifyCodePending(reissuePending, parseLicensePage({
    results: [row({ id: replacementId, reissued_from: codeId })], next_cursor: null,
  }, { storeSlug }))
  assert.equal(reissued.status, "matched")
  assert.match(reissued.message, /明文码不会再次显示/)
  assert.equal(verifyCodePending(reissuePending, parseLicensePage({ results: [], next_cursor: null }, { storeSlug })).status, "not_found")
  const activatorPending = { kind: "activator" as const, accountId: 9, active: true }
  const activators = parseLicenseActivators({
    store_slug: storeSlug, identity_available: true,
    results: [{
      account_id: 9, account_no: "A0009", nickname: "店长", grant_active: true,
      identity_status: "MATCH", account_eligible: true,
      created_at: "2026-11-10T01:00:00.000Z", updated_at: "2026-11-10T01:00:00.000Z",
    }],
  }, { storeSlug })
  assert.equal(verifyActivatorPending(activatorPending, activators).status, "applied")
  assert.equal(verifyActivatorPending({ ...activatorPending, active: false }, activators).status, "not_found")
})

await test("单店宽限期输入严格区分 0 和 null，并校验 0 至最大天数边界", () => {
  assert.equal(parseGraceDaysOverride(""), null)
  assert.equal(parseGraceDaysOverride(" 0 "), 0)
  assert.notEqual(parseGraceDaysOverride("0"), null)
  assert.equal(parseGraceDaysOverride("7"), 7)
  assert.equal(parseGraceDaysOverride(String(MAX_GRACE_DAYS)), MAX_GRACE_DAYS)
  for (const invalid of [
    " ", "  ", "-1", "+1", "1.0", "1.5", "1e2", "abc", "07", "1000000000", "0x10", "１２", "999999999999999999999",
  ]) {
    assert.throws(() => parseGraceDaysOverride(invalid), /0 至 999999999/, invalid)
  }
  assert.deepEqual(buildGraceOverridePayload(0), { grace_days_override: 0 })
  assert.deepEqual(buildGraceOverridePayload(null), { grace_days_override: null })
  assert.equal(Object.hasOwn(buildGraceOverridePayload(null), "grace_days_override"), true)
  assert.equal(parseLicenseStatus({ ...status, grace_days: 0, grace_days_override: 0 }).grace_days_override, 0)
  assert.equal(parseLicenseStatus({
    ...status, grace_days: 10, default_grace_days: 10, grace_days_override: null,
  }).grace_days_override, null)
  assert.throws(() => parseLicenseStatus({ ...status, grace_days_override: -1, grace_days: -1 }), /宽限期/)
  assert.throws(() => parseLicenseStatus({
    ...status, grace_days: 1000000000, default_grace_days: 1000000000, grace_days_override: 1000000000,
  }), /宽限期/)
  assert.throws(() => parseLicenseStatus({ ...status, grace_days: 8, grace_days_override: null }), /宽限期不一致/)
  assert.throws(() => parseLicenseStatus({ ...status, grace_days: 8, grace_days_override: 6 }), /宽限期不一致/)
})

await test("单店宽限期调整计划准确计算前后天数和缩短风险，提交前复核原值", () => {
  const base = parseLicenseStatus(status)
  const toZero = graceChangePlan(base, 0)
  assert.deepEqual(toZero, {
    beforeOverride: null, afterOverride: 0, beforeDays: 7, afterDays: 0, shortens: true, unchanged: false,
  })
  assert.equal(gracePlanStillCurrent(toZero, base), true)
  assert.equal(gracePlanStillCurrent(toZero, parseLicenseStatus({
    ...status, grace_days: 0, grace_days_override: 0,
  })), false)
  const overridden = parseLicenseStatus({ ...status, grace_days: 5, grace_days_override: 5 })
  const restore = graceChangePlan(overridden, null)
  assert.deepEqual(restore, {
    beforeOverride: 5, afterOverride: null, beforeDays: 5, afterDays: 7, shortens: false, unchanged: false,
  })
  assert.equal(gracePlanStillCurrent(restore, overridden), true)
  assert.equal(gracePlanStillCurrent(restore, parseLicenseStatus({
    ...status, grace_days: 5, default_grace_days: 10, grace_days_override: 5,
  })), false)
  const sameDays = graceChangePlan(base, 7)
  assert.equal(sameDays.unchanged, false)
  assert.equal(sameDays.shortens, false)
  assert.equal(sameDays.beforeDays, 7)
  assert.equal(sameDays.afterDays, 7)
  assert.equal(graceChangePlan(overridden, 5).unchanged, true)
  const shortenRestore = graceChangePlan(parseLicenseStatus({
    ...status, grace_days: 10, default_grace_days: 7, grace_days_override: 10,
  }), null)
  assert.equal(shortenRestore.shortens, true)
  assert.equal(shortenRestore.beforeDays, 10)
  assert.equal(shortenRestore.afterDays, 7)
  assert.throws(() => graceChangePlan(base, 1000000000), /0 至 999999999/)
})

await test("宽限期结果未知只核对原店配置，区分 0/null 且不自动重放", () => {
  const pendingZero: GracePending = { kind: "grace", storeId, baselineOverride: null, targetOverride: 0 }
  const appliedZero = verifyGracePending(pendingZero, parseLicenseStatus({
    ...status, grace_days: 0, grace_days_override: 0,
  }))
  assert.equal(appliedZero.status, "applied")
  assert.match(appliedZero.message, /调整为 0 天/)
  const notAppliedStrict = verifyGracePending(pendingZero, parseLicenseStatus(status))
  assert.equal(notAppliedStrict.status, "not_found")
  assert.match(notAppliedStrict.message, /未自动重试或重放/)
  assert.equal(verifyGracePending(pendingZero, parseLicenseStatus({
    ...status, grace_days: 3, grace_days_override: 3,
  })).status, "mismatch")
  const pendingDefault: GracePending = { kind: "grace", storeId, baselineOverride: 5, targetOverride: null }
  const appliedDefault = verifyGracePending(pendingDefault, parseLicenseStatus(status))
  assert.equal(appliedDefault.status, "applied")
  assert.match(appliedDefault.message, /恢复平台默认（7 天）/)
  assert.equal(verifyGracePending(pendingDefault, parseLicenseStatus({
    ...status, grace_days: 5, grace_days_override: 5,
  })).status, "not_found")
  assert.equal(verifyGracePending({ ...pendingDefault, baselineOverride: 0 }, parseLicenseStatus({
    ...status, grace_days: 0, grace_days_override: 0,
  })).status, "not_found")
  assert.equal(verifyGracePending({ kind: "grace", storeId, baselineOverride: 0, targetOverride: 0 }, parseLicenseStatus({
    ...status, grace_days: 0, grace_days_override: 0,
  })).status, "mismatch")
})

await test("宽限期调整入口仅在可靠状态旁显示，确认展示本店前后天数与缩短风险，未知结果仅核对不重放", () => {
  const source = readFileSync(new URL("../components/PlatformLicenseCodes.tsx", import.meta.url), "utf8")
  assert.match(source, /aria-label="调整本店宽限期"/)
  assert.match(source, /!statusRead\.error && <Button/)
  assert.match(source, /statusData && !statusRead\.error && graceOpen/)
  assert.match(source, /仅本店生效；平台默认和其他门店不受影响/)
  assert.match(source, /缩短风险/)
  assert.match(source, /核对原店配置/)
  assert.match(source, /gracePlanStillCurrent\(confirm\.plan, currentStatus\)/)
  assert.match(source, /verifyGracePending\(current, parsed\)/)
  assert.match(source, /method: "PUT",\s+data: buildGraceOverridePayload\(confirm\.plan\.afterOverride\)/)
  assert.match(source, /setGracePending\(/)
  assert.doesNotMatch(source, /setInterval|setTimeout/)
})

await test("组件只在内存临时展示明文码，不使用持久化、日志、URL 或自动复制", () => {
  const source = readFileSync(new URL("../components/PlatformLicenseCodes.tsx", import.meta.url), "utf8")
  assert.match(source, /export function PlatformLicenseCodes\(/)
  assert.doesNotMatch(source, /localStorage|sessionStorage|console\.|clipboard|history\.|window\.location|URLSearchParams/)
  assert.match(source, /setRevealed\(null\)/)
  assert.match(source, /onContract\(row\.contract_id\)/)
})
