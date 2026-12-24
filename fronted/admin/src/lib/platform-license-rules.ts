import {
  PlatformRequestError,
  PlatformSessionError,
  platformMutationResultUnknown,
  type PlatformProfile,
} from "./platform-session.ts"

export const MAX_GRACE_DAYS = 999999999
export const RESET_SELECTION = "__DEFAULT__"
export const LICENSE_TIERS = ["BASIC", "PRO", "ULTRA"] as const
export type LicenseTier = (typeof LICENSE_TIERS)[number]
export const FEATURE_MODES = ["OFF", "READ_ONLY", "FULL", "BASIC", "RECENT"] as const
export type FeatureMode = (typeof FEATURE_MODES)[number]
export type LicenseFeature =
  | "PROMOTIONS"
  | "VIP_GROWTH"
  | "POINTS_SHOP"
  | "LOTTERY"
  | "CHECKIN"
  | "ACHIEVEMENTS_RANKINGS"
  | "GIFTS"
  | "PROVIDER_PASS"
  | "CONTENT_OPERATIONS"
  | "PAYROLL"
  | "OPERATING_COST_ROI"
  | "AUDIT_LOG_VIEW"
  | "ADVANCED_ANALYTICS"
  | "WHITE_LABEL_API"
  | "PREPAID_CARD"

export const LICENSE_TIER_LABELS: Record<LicenseTier, string> = {
  BASIC: "Basic",
  PRO: "Pro",
  ULTRA: "Ultra",
}
export const FEATURE_MODE_LABELS: Record<FeatureMode, string> = {
  OFF: "关闭",
  READ_ONLY: "只读",
  FULL: "完整",
  BASIC: "基础",
  RECENT: "近期",
}
export const LICENSE_FEATURES: readonly LicenseFeature[] = [
  "PROMOTIONS", "VIP_GROWTH", "POINTS_SHOP", "LOTTERY", "CHECKIN",
  "ACHIEVEMENTS_RANKINGS", "GIFTS", "PROVIDER_PASS", "CONTENT_OPERATIONS",
  "PAYROLL", "OPERATING_COST_ROI", "AUDIT_LOG_VIEW", "ADVANCED_ANALYTICS",
  "WHITE_LABEL_API", "PREPAID_CARD",
]
type FeatureDefinition = {
  label: string
  modes: readonly FeatureMode[]
}
const ALL_MODES: readonly FeatureMode[] = ["OFF", "READ_ONLY", "FULL"]
const FEATURE_DEFINITIONS: Record<LicenseFeature, FeatureDefinition> = {
  PROMOTIONS: { label: "促销活动", modes: ALL_MODES },
  VIP_GROWTH: { label: "会员成长", modes: ALL_MODES },
  POINTS_SHOP: { label: "积分商城", modes: ALL_MODES },
  LOTTERY: { label: "积分抽奖", modes: ALL_MODES },
  CHECKIN: { label: "签到打卡", modes: ALL_MODES },
  ACHIEVEMENTS_RANKINGS: { label: "成就与排行", modes: ALL_MODES },
  GIFTS: { label: "赠礼", modes: ALL_MODES },
  PROVIDER_PASS: { label: "陪玩通行证", modes: ALL_MODES },
  CONTENT_OPERATIONS: { label: "内容运营", modes: ALL_MODES },
  PAYROLL: { label: "薪资管理", modes: ["OFF", "READ_ONLY", "BASIC", "FULL"] },
  OPERATING_COST_ROI: { label: "经营成本与ROI", modes: ["OFF", "READ_ONLY", "BASIC", "FULL"] },
  AUDIT_LOG_VIEW: { label: "审计日志", modes: ["OFF", "RECENT", "READ_ONLY", "FULL"] },
  ADVANCED_ANALYTICS: { label: "高级分析", modes: ALL_MODES },
  WHITE_LABEL_API: { label: "白标 API", modes: ALL_MODES },
  PREPAID_CARD: { label: "预付卡", modes: ALL_MODES },
}

export function featureLabel(feature: LicenseFeature): string {
  return FEATURE_DEFINITIONS[feature].label
}
export function featureModes(feature: LicenseFeature): readonly FeatureMode[] {
  return FEATURE_DEFINITIONS[feature].modes
}
export function isLicenseTier(value: unknown): value is LicenseTier {
  return typeof value === "string" && LICENSE_TIERS.some(tier => tier === value)
}
export function isAllowedFeatureMode(feature: LicenseFeature, value: unknown): value is FeatureMode {
  return typeof value === "string" && FEATURE_DEFINITIONS[feature].modes.some(mode => mode === value)
}
export function licenseFeatureStateText(state: FeatureState): string {
  return `${FEATURE_MODE_LABELS[state.mode]}${state.overridden ? "（覆盖）" : "（默认）"}`
}

// Platform gate requires an active account and an active SUPER_ADMIN grant with global scope '*'.
export type LicenseSession = { profile: PlatformProfile; sessionId: string }
export type LicenseScope = { actorId: string; sessionId: string; grantKey: string }
export function hasGlobalSuperAdmin(profile: PlatformProfile): boolean {
  return profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")
}
function grantKey(profile: PlatformProfile): string {
  return profile.grants.map(grant => `${grant.role}:${grant.scope_slug}`).sort().join("|")
}
export function licenseRulesScope(profile: PlatformProfile, session: LicenseSession | null): LicenseScope | null {
  if (!session || session.profile.id !== profile.id) return null
  if (!hasGlobalSuperAdmin(profile) || !hasGlobalSuperAdmin(session.profile)) return null
  return { actorId: profile.id, sessionId: session.sessionId, grantKey: grantKey(profile) }
}
export function licenseScopeKey(scope: LicenseScope): string {
  return `${scope.sessionId}:${scope.actorId}:${scope.grantKey}`
}
export function licenseScopeMatches(profile: PlatformProfile, session: LicenseSession | null, expected: LicenseScope): boolean {
  const current = licenseRulesScope(profile, session)
  return !!current && licenseScopeKey(current) === licenseScopeKey(expected)
}

type JsonRecord = Record<string, unknown>
function record(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
function unknownArray(value: unknown): value is readonly unknown[] {
  return Array.isArray(value)
}
function exactKeys(value: JsonRecord, keys: readonly string[]): boolean {
  return Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key))
}
function nonNegativeInteger(value: unknown, maximum = Number.MAX_SAFE_INTEGER): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value <= maximum
}
function positiveInteger(value: unknown): value is number {
  return nonNegativeInteger(value) && value > 0
}
function optionalPositiveInteger(value: unknown): number | null {
  if (value === null) return null
  if (!positiveInteger(value)) throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  return value
}
function text(value: unknown, maximum: number, allowEmpty = true): value is string {
  return typeof value === "string" && value.length <= maximum && (allowEmpty || value.length > 0)
}
function timestamp(value: unknown): value is string {
  return text(value, 64, false) && !Number.isNaN(Date.parse(value))
}

export type LicenseSettings = { default_grace_days: number }
export function parseLicenseSettings(value: unknown): LicenseSettings {
  if (!record(value) || !exactKeys(value, ["default_grace_days"])) {
    throw new Error("平台默认授权配置响应格式异常，请刷新后核对。")
  }
  const days = value.default_grace_days
  if (!nonNegativeInteger(days, MAX_GRACE_DAYS)) {
    throw new Error("平台默认授权配置响应格式异常，请刷新后核对。")
  }
  return { default_grace_days: days }
}

export type FeatureState = { mode: FeatureMode; default_mode: FeatureMode; overridden: boolean }
export type TierFeatureState = FeatureState & { feature: LicenseFeature }
export type LicenseTierFeatures = {
  tier: LicenseTier
  annual_price_fen: number
  boss_limit: number | null
  provider_limit: number | null
  features: readonly TierFeatureState[]
}
function parseFeatureState(value: unknown, feature: LicenseFeature): FeatureState {
  if (!record(value) || !exactKeys(value, ["mode", "default_mode", "overridden"])) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  const mode = value.mode
  const defaultMode = value.default_mode
  const overridden = value.overridden
  if (!isAllowedFeatureMode(feature, mode) || !isAllowedFeatureMode(feature, defaultMode) ||
      typeof overridden !== "boolean" || (!overridden && mode !== defaultMode)) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  return { mode, default_mode: defaultMode, overridden }
}
export function parseLicenseTierFeatures(value: unknown, expectedTier: LicenseTier): LicenseTierFeatures {
  if (!record(value) || !exactKeys(value, ["tier", "annual_price_fen", "boss_limit", "provider_limit", "features"]) ||
      value.tier !== expectedTier) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  const annualPriceFen = value.annual_price_fen
  if (!nonNegativeInteger(annualPriceFen)) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  const bossLimit = optionalPositiveInteger(value.boss_limit)
  const providerLimit = optionalPositiveInteger(value.provider_limit)
  const rawFeatures = value.features
  if (!record(rawFeatures) || Object.keys(rawFeatures).length !== LICENSE_FEATURES.length ||
      !LICENSE_FEATURES.every(feature => Object.hasOwn(rawFeatures, feature))) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  const features = LICENSE_FEATURES.map(feature => ({ feature, ...parseFeatureState(rawFeatures[feature], feature) }))
  return {
    tier: expectedTier,
    annual_price_fen: annualPriceFen,
    boss_limit: bossLimit,
    provider_limit: providerLimit,
    features,
  }
}

export type LicenseFeatureResult = FeatureState & { tier: LicenseTier; feature: LicenseFeature }
export function parseLicenseFeatureResult(value: unknown, expected: { tier: LicenseTier; feature: LicenseFeature }): LicenseFeatureResult {
  if (!record(value) || !exactKeys(value, ["tier", "feature", "mode", "default_mode", "overridden"]) ||
      value.tier !== expected.tier || value.feature !== expected.feature) {
    throw new Error("档位功能配置响应格式异常，请刷新后核对。")
  }
  const state = parseFeatureState({
    mode: value.mode, default_mode: value.default_mode, overridden: value.overridden,
  }, expected.feature)
  return { tier: expected.tier, feature: expected.feature, ...state }
}

export type LicenseFeatureAudit = {
  id: number
  created_at: string
  actor: { id: string; username: string; nickname: string }
  before_recorded: boolean
  before_override: FeatureMode | null
  after_recorded: boolean
  after_override: FeatureMode | null
}
export type LicenseFeatureDetail = LicenseFeatureResult & { audit_events: readonly LicenseFeatureAudit[] }
function parseOverride(feature: LicenseFeature, recorded: boolean, value: unknown): FeatureMode | null {
  if (value === null) return null
  if (!recorded) throw new Error("档位功能变更记录格式异常，请刷新后核对。")
  if (!isAllowedFeatureMode(feature, value)) throw new Error("档位功能变更记录格式异常，请刷新后核对。")
  return value
}
export function parseLicenseFeatureDetail(value: unknown, expected: { tier: LicenseTier; feature: LicenseFeature }): LicenseFeatureDetail {
  if (!record(value) || !exactKeys(value, ["tier", "feature", "mode", "default_mode", "overridden", "audit_events"]) ||
      value.tier !== expected.tier || value.feature !== expected.feature) {
    throw new Error("档位功能详情响应格式异常，请刷新后核对。")
  }
  const rawAudit = value.audit_events
  if (!unknownArray(rawAudit) || rawAudit.length > 10_000) {
    throw new Error("档位功能详情响应格式异常，请刷新后核对。")
  }
  const state = parseFeatureState({
    mode: value.mode, default_mode: value.default_mode, overridden: value.overridden,
  }, expected.feature)
  const audit: LicenseFeatureAudit[] = []
  for (const item of rawAudit) {
    if (!record(item) || !exactKeys(item, ["id", "created_at", "actor", "before_recorded", "before_override", "after_recorded", "after_override"])) {
      throw new Error("档位功能变更记录格式异常，请刷新后核对。")
    }
    const id = item.id
    const createdAt = item.created_at
    if (!positiveInteger(id) || !timestamp(createdAt)) {
      throw new Error("档位功能变更记录格式异常，请刷新后核对。")
    }
    const beforeRecorded = item.before_recorded
    const afterRecorded = item.after_recorded
    const actor = item.actor
    if (typeof beforeRecorded !== "boolean" || typeof afterRecorded !== "boolean" ||
        !record(actor) || !exactKeys(actor, ["id", "username", "nickname"])) {
      throw new Error("档位功能变更记录格式异常，请刷新后核对。")
    }
    const actorId = actor.id
    const username = actor.username
    const nickname = actor.nickname
    if (!text(actorId, 64, false) || !text(username, 150, false) || !text(nickname, 80)) {
      throw new Error("档位功能变更记录格式异常，请刷新后核对。")
    }
    const before = parseOverride(expected.feature, beforeRecorded, item.before_override)
    const after = parseOverride(expected.feature, afterRecorded, item.after_override)
    audit.push({
      id,
      created_at: createdAt,
      actor: { id: actorId, username, nickname },
      before_recorded: beforeRecorded,
      before_override: before,
      after_recorded: afterRecorded,
      after_override: after,
    })
  }
  return { tier: expected.tier, feature: expected.feature, ...state, audit_events: audit }
}

export type LicenseNoticeKind = "D30" | "D7" | "D1" | "CANCEL" | "EXPIRY" | "GRACE_END"
export type LicenseNoticeSource = "LICENSE" | "BUSINESS_CERTIFICATE"
export type LicenseNotice = {
  id: number
  store_slug: string
  source: LicenseNoticeSource
  kind: LicenseNoticeKind
  title: string
  detail: string
  is_read: boolean
  created_at: string
}
export type LicenseNoticePage = { results: readonly LicenseNotice[]; unread: number; next_before: number | null }
const NOTICE_SOURCES = ["LICENSE", "BUSINESS_CERTIFICATE"] as const
const NOTICE_KINDS = ["D30", "D7", "D1", "CANCEL", "EXPIRY", "GRACE_END"] as const
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
function isNoticeSource(value: unknown): value is LicenseNoticeSource {
  return typeof value === "string" && NOTICE_SOURCES.some(item => item === value)
}
function isNoticeKind(value: unknown): value is LicenseNoticeKind {
  return typeof value === "string" && NOTICE_KINDS.some(item => item === value)
}
export function parseLicenseNotices(value: unknown): LicenseNoticePage {
  if (!record(value) || !exactKeys(value, ["results", "unread", "next_before"])) {
    throw new Error("到期提醒响应格式异常，请刷新后核对。")
  }
  const rawResults = value.results
  const unread = value.unread
  const nextBefore = value.next_before
  if (!unknownArray(rawResults) || rawResults.length > 100 || !nonNegativeInteger(unread)) {
    throw new Error("到期提醒响应格式异常，请刷新后核对。")
  }
  let parsedNextBefore: number | null
  if (nextBefore === null) parsedNextBefore = null
  else if (positiveInteger(nextBefore)) parsedNextBefore = nextBefore
  else throw new Error("到期提醒响应格式异常，请刷新后核对。")
  if (parsedNextBefore !== null && rawResults.length !== 100) {
    throw new Error("到期提醒响应格式异常，请刷新后核对。")
  }
  const results = rawResults.map((item): LicenseNotice => {
    if (!record(item) || !exactKeys(item, ["id", "store_slug", "source", "kind", "title", "detail", "is_read", "created_at"])) {
      throw new Error("到期提醒记录格式异常，请刷新后核对。")
    }
    const id = item.id
    const createdAt = item.created_at
    if (!positiveInteger(id)) {
      throw new Error("到期提醒记录格式异常，请刷新后核对。")
    }
    const storeSlug = item.store_slug
    const source = item.source
    const kind = item.kind
    const title = item.title
    const detail = item.detail
    const isRead = item.is_read
    if (typeof storeSlug !== "string" || !STORE_SLUG.test(storeSlug) ||
        !isNoticeSource(source) || !isNoticeKind(kind) || !text(title, 200, false) ||
        !text(detail, 1000) || typeof isRead !== "boolean" || !timestamp(createdAt)) {
      throw new Error("到期提醒记录格式异常，请刷新后核对。")
    }
    return {
      id,
      store_slug: storeSlug,
      source,
      kind,
      title,
      detail,
      is_read: isRead,
      created_at: createdAt,
    }
  })
  return { results, unread, next_before: parsedNextBefore }
}

export function licenseTierFeaturesPath(tier: LicenseTier): `license-tiers/${string}/features` {
  return `license-tiers/${tier}/features`
}
export function licenseTierFeaturePath(tier: LicenseTier, feature: LicenseFeature): `license-tiers/${string}/features/${string}` {
  return `license-tiers/${tier}/features/${feature}`
}
export function licenseNoticesPath(before: number | null): "license-notices" | `license-notices?${string}` {
  return before === null ? "license-notices" : `license-notices?before=${before}`
}
export function licenseNoticeReadPath(id: number): `license-notices/${string}/read` {
  return `license-notices/${id}/read`
}

export function parseGraceDaysInput(value: string): number | null {
  const trimmed = value.trim()
  if (!/^\d{1,9}$/.test(trimmed)) return null
  const days = Number(trimmed)
  return Number.isSafeInteger(days) && days >= 0 && days <= MAX_GRACE_DAYS ? days : null
}
export type FeatureChangeTarget = { mode: FeatureMode | null; expectedMode: FeatureMode; expectedOverridden: boolean }
export function featureChangeTarget(feature: LicenseFeature, defaultMode: FeatureMode, selection: string): FeatureChangeTarget | null {
  if (selection === RESET_SELECTION) return { mode: null, expectedMode: defaultMode, expectedOverridden: false }
  if (!isAllowedFeatureMode(feature, selection)) return null
  return { mode: selection, expectedMode: selection, expectedOverridden: true }
}
export function featureChangeIsDifferent(original: FeatureState, target: FeatureChangeTarget): boolean {
  return original.mode !== target.expectedMode || original.overridden !== target.expectedOverridden
}

export function licenseRequestFailure(cause: unknown): { denied: boolean; message: string } {
  if (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403)) {
    return { denied: true, message: cause.message || "平台授权已失效" }
  }
  if (cause instanceof PlatformSessionError) return { denied: true, message: cause.message || "平台登录状态已失效" }
  return { denied: false, message: cause instanceof Error && cause.message ? cause.message : "读取失败，请稍后重试" }
}
export function licenseWriteFailure(cause: unknown): { denied: boolean; uncertain: boolean; message: string } {
  if (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403)) {
    return { denied: true, uncertain: false, message: cause.message || "平台授权已失效" }
  }
  if (cause instanceof PlatformSessionError) {
    return { denied: true, uncertain: false, message: cause.message || "平台登录状态已失效" }
  }
  const uncertain = platformMutationResultUnknown(cause)
  return {
    denied: false,
    uncertain,
    message: cause instanceof Error && cause.message
      ? cause.message
      : uncertain ? "操作结果尚未确认，请读取同一原记录核对。" : "操作未完成，请核对后重试。",
  }
}

export type LicenseSettingsIntent = {
  kind: "settings"
  scope: LicenseScope
  original: LicenseSettings
  target: LicenseSettings
}
export type LicenseFeatureIntent = {
  kind: "feature"
  scope: LicenseScope
  tier: LicenseTier
  feature: LicenseFeature
  original: FeatureState
  targetMode: FeatureMode | null
}
export type LicenseNoticeIntent = {
  kind: "notice"
  scope: LicenseScope
  notice: { id: number; store_slug: string }
  before: number | null
}
export type LicenseIntent = LicenseSettingsIntent | LicenseFeatureIntent | LicenseNoticeIntent
export type LicenseReconcile = "APPLIED" | "NOT_APPLIED" | "CHANGED"

export function reconcileLicenseSettings(intent: LicenseSettingsIntent, current: LicenseSettings): LicenseReconcile {
  if (current.default_grace_days === intent.target.default_grace_days) return "APPLIED"
  if (current.default_grace_days === intent.original.default_grace_days) return "NOT_APPLIED"
  return "CHANGED"
}
export function reconcileLicenseFeature(intent: LicenseFeatureIntent, current: FeatureState): LicenseReconcile {
  const expectedMode = intent.targetMode === null ? intent.original.default_mode : intent.targetMode
  const expectedOverridden = intent.targetMode !== null
  if (current.mode === expectedMode && current.overridden === expectedOverridden) return "APPLIED"
  if (current.mode === intent.original.mode && current.overridden === intent.original.overridden) return "NOT_APPLIED"
  return "CHANGED"
}
export function reconcileLicenseNotice(intent: LicenseNoticeIntent, page: LicenseNoticePage): LicenseReconcile {
  const row = page.results.find(item => item.id === intent.notice.id)
  if (!row || row.store_slug !== intent.notice.store_slug) return "CHANGED"
  return row.is_read ? "APPLIED" : "NOT_APPLIED"
}
