import type { PlatformProfile, PlatformStore } from "./platform-session.ts"
import { hasControlCharacter } from "./control-characters.ts"

export const LICENSE_TIERS = ["BASIC", "PRO", "ULTRA"] as const
export type LicenseTier = (typeof LICENSE_TIERS)[number]
export const LICENSE_KINDS = ["INITIAL", "RENEW", "CHANGE"] as const
export type LicenseKind = (typeof LICENSE_KINDS)[number]
export const LICENSE_STATUSES = ["UNLICENSED", "NOT_YET_ACTIVE", "ACTIVE", "GRACE", "EXPIRED"] as const
export type LicenseStatusKind = (typeof LICENSE_STATUSES)[number]
export const TIER_LABELS: Record<LicenseTier, string> = { BASIC: "Basic", PRO: "Pro", ULTRA: "Ultra" }
export const KIND_LABELS: Record<LicenseKind, string> = { INITIAL: "首次", RENEW: "续期", CHANGE: "调档" }
export const STATUS_LABELS: Record<LicenseStatusKind, string> = {
  UNLICENSED: "未授权", NOT_YET_ACTIVE: "待生效", ACTIVE: "有效", GRACE: "宽限期", EXPIRED: "已到期",
}
export const MAX_GRACE_DAYS = 999999999

export type LicenseContext = { actorId: string; sessionId: string; storeId: number; storeSlug: string }
export type PlatformActor = { id: string; username: string; nickname: string }
export type LicenseSummary = {
  id: string; store_slug: string; tier: LicenseTier; kind: LicenseKind; contract_id: string
  reissued_from: string | null; starts_at: string; ends_at: string; created_at: string
  activated_at: string | null; voided_at: string | null; void_reason: string
}
export type LicenseCodeRow = LicenseSummary & {
  backdate_reason: string | null; created_by: PlatformActor; voided_by: PlatformActor | null
  activated_by_account_id: number | null
}
export type LicensePage = { results: LicenseCodeRow[]; next_cursor: string | null }
export type LicenseTerms = {
  id: string; kind: LicenseKind; tier: LicenseTier; starts_at: string; ends_at: string; effective_at: string
}
export type LicenseStatus = {
  status: LicenseStatusKind; tier: LicenseTier | null
  allow_new_accounts: boolean; allow_new_benefits: boolean; can_open_store: boolean
  grace_days: number; default_grace_days: number; grace_days_override: number | null
  current: LicenseTerms | null; scheduled: LicenseTerms | null; feature_modes: Record<string, string>
}
export type TierQuota = { tier: LicenseTier; annual_price_fen: number; boss_limit: number | null; provider_limit: number | null }
export type ActivatorIdentityStatus = "MATCH" | "UNKNOWN" | "MISSING" | "MISMATCH"
export type LicenseActivator = {
  account_id: number; account_no: string; nickname: string | null; grant_active: boolean
  identity_status: ActivatorIdentityStatus; account_eligible: boolean | null
  created_at: string; updated_at: string
}
export type LicenseActivatorList = { store_slug: string; identity_available: boolean; results: LicenseActivator[] }
export type IssuePayload = {
  tier: LicenseTier; kind: LicenseKind; starts_at?: string; ends_at?: string
  backdate_reason?: string; amount_due_fen?: number
}
export type IssueField = "tier" | "kind" | "amountYuan" | "startsAt" | "endsAt" | "backdateReason"
export type IssueForm = {
  tier: string; kind: string; amountYuan: string; startsAt: string; endsAt: string; backdateReason: string
}
export const EMPTY_ISSUE_FORM: IssueForm = {
  tier: "BASIC", kind: "INITIAL", amountYuan: "", startsAt: "", endsAt: "", backdateReason: "",
}
export type LicensePending =
  | { kind: "issue"; payload: IssuePayload; baselineIds: string[]; actorId: string }
  | { kind: "void"; codeId: string; reason: string; cursor: string | null }
  | { kind: "reissue"; codeId: string }
  | { kind: "activator"; accountId: number; active: boolean }
export type GracePending = {
  kind: "grace"; storeId: number; baselineOverride: number | null; targetOverride: number | null
}
export type GraceChangePlan = {
  beforeOverride: number | null; afterOverride: number | null
  beforeDays: number; afterDays: number; shortens: boolean; unchanged: boolean
}
export type PendingCheck = { status: "applied" | "matched" | "not_found" | "mismatch"; message: string }

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const LOCAL_INSTANT = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/
const FEATURE_MODES = new Set(["OFF", "READ_ONLY", "FULL", "BASIC", "RECENT"])
const IDENTITY_STATUSES = new Set<string>(["MATCH", "UNKNOWN", "MISSING", "MISMATCH"])
const SUMMARY_KEYS = [
  "id", "store_slug", "tier", "kind", "contract_id", "reissued_from", "starts_at", "ends_at",
  "created_at", "activated_at", "voided_at", "void_reason",
] as const
const ROW_KEYS = [
  ...SUMMARY_KEYS, "backdate_reason", "created_by", "voided_by", "activated_by_account_id",
] as const

function invalid(message: string): never {
  throw new Error(message)
}
function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every(name => Object.hasOwn(value, name))
}
function text(value: unknown, maximum: number, label: string, allowEmpty = false): string {
  if (typeof value !== "string" || value.length > maximum || hasControlCharacter(value) || (!allowEmpty && !value.trim())) {
    invalid(`${label}格式异常`)
  }
  return value
}
function uuid(value: unknown, label: string): string {
  if (typeof value !== "string" || !UUID.test(value)) invalid(`${label}格式异常`)
  return value
}
function instant(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length > 64 || !Number.isFinite(Date.parse(value))) invalid(`${label}格式异常`)
  return value
}
function safeInteger(value: unknown, label: string, minimum = 0): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < minimum) invalid(`${label}格式异常`)
  return value
}
function validGraceDays(value: number): boolean {
  return Number.isSafeInteger(value) && value >= 0 && value <= MAX_GRACE_DAYS
}
function graceDaysValue(value: unknown, label: string): number {
  const days = safeInteger(value, label)
  if (!validGraceDays(days)) invalid(`${label}格式异常`)
  return days
}
function bool(value: unknown, label: string): boolean {
  if (typeof value !== "boolean") invalid(`${label}格式异常`)
  return value
}
function isTier(value: string): value is LicenseTier {
  return LICENSE_TIERS.some(item => item === value)
}
function isKind(value: string): value is LicenseKind {
  return LICENSE_KINDS.some(item => item === value)
}
function isStatus(value: unknown): value is LicenseStatusKind {
  return typeof value === "string" && LICENSE_STATUSES.some(item => item === value)
}
function isIdentityStatus(value: unknown): value is ActivatorIdentityStatus {
  return typeof value === "string" && IDENTITY_STATUSES.has(value)
}
function requireTier(value: unknown, label = "授权档位"): LicenseTier {
  if (typeof value !== "string" || !isTier(value)) invalid(`${label}无效`)
  return value
}
function requireKind(value: unknown, label = "授权类型"): LicenseKind {
  if (typeof value !== "string" || !isKind(value)) invalid(`${label}无效`)
  return value
}

export function licenseAccess(
  profile: Pick<PlatformProfile, "id" | "grants"> | null | undefined,
  store: Pick<PlatformStore, "id" | "slug">,
): boolean {
  return !!profile && UUID.test(profile.id) && Number.isSafeInteger(store.id) && store.id > 0 &&
    STORE_SLUG.test(store.slug) && profile.grants.some(grant => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*")
}

export function licenseContext(
  session: { profile: PlatformProfile; sessionId: string } | null,
  profile: PlatformProfile,
  store: Pick<PlatformStore, "id" | "slug">,
): LicenseContext | null {
  if (!session || !licenseAccess(profile, store) || !licenseAccess(session.profile, store) ||
      session.profile.id !== profile.id || typeof session.sessionId !== "string" ||
      !session.sessionId || session.sessionId.length > 128 || hasControlCharacter(session.sessionId)) return null
  return { actorId: session.profile.id, sessionId: session.sessionId, storeId: store.id, storeSlug: store.slug }
}

export function licenseSessionMatches(
  session: { profile: PlatformProfile; sessionId: string } | null,
  profile: PlatformProfile,
  store: Pick<PlatformStore, "id" | "slug">,
  context: LicenseContext,
): boolean {
  return !!session && licenseAccess(profile, store) && licenseAccess(session.profile, store) &&
    session.profile.id === profile.id && session.profile.id === context.actorId &&
    session.sessionId === context.sessionId && store.id === context.storeId && store.slug === context.storeSlug
}

function storeId(value: number): number {
  return safeInteger(value, "门店编号", 1)
}

export function licenseListPath(id: number, cursor: string | null): `store-management/${string}` {
  const checkedId = storeId(id)
  if (cursor === null) return `store-management/${checkedId}/licenses`
  return `store-management/${checkedId}/licenses?cursor=${encodeURIComponent(text(cursor, 4096, "授权列表游标"))}`
}
export function licenseStatusPath(id: number): `store-management/${string}` {
  return `store-management/${storeId(id)}/license-status`
}
export function licenseActivatorsPath(id: number): `store-management/${string}` {
  return `store-management/${storeId(id)}/license-activators`
}
export function licenseActivatorPath(id: number, accountId: number): `store-management/${string}` {
  return `store-management/${storeId(id)}/license-activators/${safeInteger(accountId, "账号编号", 1)}`
}
export function licenseVoidPath(codeId: string): `licenses/${string}/void` {
  return `licenses/${uuid(codeId, "授权记录")}/void`
}
export function licenseReissuePath(codeId: string): `licenses/${string}/reissue` {
  return `licenses/${uuid(codeId, "授权记录")}/reissue`
}
export function tierQuotaPath(tier: LicenseTier): `license-tiers/${string}/features` {
  return `license-tiers/${requireTier(tier)}/features`
}

function parseActor(value: unknown, label: string): PlatformActor {
  if (!record(value) || !exactKeys(value, ["id", "username", "nickname"])) invalid(`${label}格式异常`)
  return {
    id: uuid(value.id, label),
    username: text(value.username, 150, label),
    nickname: text(value.nickname, 80, label, true),
  }
}

function parseSummary(value: unknown, keys: readonly string[]): LicenseSummary {
  if (!record(value) || !exactKeys(value, keys)) invalid("授权记录响应格式异常，已停止展示")
  const reissued = value.reissued_from === null ? null : uuid(value.reissued_from, "原授权记录")
  const activated = value.activated_at === null ? null : instant(value.activated_at, "激活时间")
  const voided = value.voided_at === null ? null : instant(value.voided_at, "作废时间")
  return {
    id: uuid(value.id, "授权记录"),
    store_slug: text(value.store_slug, 48, "门店标识"),
    tier: requireTier(value.tier),
    kind: requireKind(value.kind),
    contract_id: uuid(value.contract_id, "合同编号"),
    reissued_from: reissued,
    starts_at: instant(value.starts_at, "授权开始时间"),
    ends_at: instant(value.ends_at, "授权结束时间"),
    created_at: instant(value.created_at, "签发时间"),
    activated_at: activated,
    voided_at: voided,
    void_reason: text(value.void_reason, 200, "作废原因", true),
  }
}

export function parseLicensePage(value: unknown, expected: { storeSlug: string }): LicensePage {
  if (!record(value) || !exactKeys(value, ["results", "next_cursor"]) || !Array.isArray(value.results) ||
      value.results.length > 1000) invalid("授权记录列表格式异常，已停止展示")
  const seen = new Set<string>()
  const results = value.results.map(item => {
    if (!record(item) || !exactKeys(item, ROW_KEYS)) invalid("授权记录格式异常，已停止展示")
    const row = parseSummary(item, ROW_KEYS)
    if (row.store_slug !== expected.storeSlug) invalid("授权记录不属于当前门店，已停止展示")
    if (seen.has(row.id)) invalid("授权记录重复，已停止展示")
    seen.add(row.id)
    const actor = parseActor(item.created_by, "签发操作者")
    const voidedBy = item.voided_by === null ? null : parseActor(item.voided_by, "作废操作者")
    const activatedBy = item.activated_by_account_id === null
      ? null : safeInteger(item.activated_by_account_id, "激活经办人", 1)
    return {
      ...row,
      backdate_reason: item.backdate_reason === null ? null : text(item.backdate_reason, 200, "追溯原因", true),
      created_by: actor, voided_by: voidedBy, activated_by_account_id: activatedBy,
    }
  })
  const cursor = value.next_cursor === null ? null : text(value.next_cursor, 4096, "授权列表游标")
  return { results, next_cursor: cursor }
}

export function parseIssuedCode(
  value: unknown,
  expected: { storeSlug: string; tier?: LicenseTier; kind?: LicenseKind; fromId?: string },
): { record: LicenseSummary; license_code: string } {
  if (!record(value)) invalid("授权码响应格式异常，未展示授权码")
  const recordSummary = parseSummary(value, [...SUMMARY_KEYS, "license_code"])
  if (recordSummary.store_slug !== expected.storeSlug) invalid("授权码响应不属于当前门店，未展示授权码")
  if (expected.tier !== undefined && recordSummary.tier !== expected.tier) invalid("授权档位响应不一致，未展示授权码")
  if (expected.kind !== undefined && recordSummary.kind !== expected.kind) invalid("授权类型响应不一致，未展示授权码")
  if (expected.fromId !== undefined && recordSummary.reissued_from !== expected.fromId) {
    invalid("补发记录与原授权不一致，未展示授权码")
  }
  const code = value.license_code
  if (typeof code !== "string" || !code || code.length > 256 || /\s/.test(code) || hasControlCharacter(code)) {
    invalid("授权码响应格式异常，未展示授权码")
  }
  return { record: recordSummary, license_code: code }
}

export function parseVoidResult(value: unknown, expected: { storeSlug: string; codeId: string }): LicenseSummary {
  const row = parseSummary(value, SUMMARY_KEYS)
  if (row.store_slug !== expected.storeSlug || row.id !== expected.codeId || row.voided_at === null) {
    invalid("作废响应与原授权记录不一致")
  }
  return row
}

function parseTerms(value: unknown): LicenseTerms | null {
  if (value === null) return null
  if (!record(value) || !exactKeys(value, ["id", "kind", "tier", "starts_at", "ends_at", "effective_at"])) {
    invalid("授权期响应格式异常")
  }
  return {
    id: uuid(value.id, "授权记录"), kind: requireKind(value.kind), tier: requireTier(value.tier),
    starts_at: instant(value.starts_at, "授权开始时间"), ends_at: instant(value.ends_at, "授权结束时间"),
    effective_at: instant(value.effective_at, "生效时间"),
  }
}

export function parseLicenseStatus(value: unknown): LicenseStatus {
  if (!record(value) || !exactKeys(value, [
    "status", "tier", "allow_new_accounts", "allow_new_benefits", "can_open_store", "grace_days",
    "default_grace_days", "grace_days_override", "current", "scheduled", "feature_modes",
  ])) invalid("授权状态响应格式异常")
  const statusValue = value.status
  if (!isStatus(statusValue)) invalid("授权状态无法识别")
  if (!record(value.feature_modes)) invalid("授权功能状态格式异常")
  const featureModes: Record<string, string> = {}
  for (const [key, mode] of Object.entries(value.feature_modes)) {
    if (typeof mode !== "string" || !FEATURE_MODES.has(mode)) invalid("授权功能状态格式异常")
    featureModes[key] = mode
  }
  const tier = value.tier === null ? null : requireTier(value.tier)
  const graceDays = graceDaysValue(value.grace_days, "宽限期")
  const defaultGraceDays = graceDaysValue(value.default_grace_days, "默认宽限期")
  const graceOverride = value.grace_days_override === null
    ? null : graceDaysValue(value.grace_days_override, "宽限期覆盖值")
  if (graceDays !== (graceOverride === null ? defaultGraceDays : graceOverride)) {
    invalid("授权状态宽限期不一致")
  }
  return {
    status: statusValue,
    tier,
    allow_new_accounts: bool(value.allow_new_accounts, "新增账号资格"),
    allow_new_benefits: bool(value.allow_new_benefits, "新增权益资格"),
    can_open_store: bool(value.can_open_store, "开业资格"),
    grace_days: graceDays,
    default_grace_days: defaultGraceDays,
    grace_days_override: graceOverride,
    current: parseTerms(value.current),
    scheduled: parseTerms(value.scheduled),
    feature_modes: featureModes,
  }
}

export function parseGraceDaysOverride(raw: string): number | null {
  if (raw === "") return null
  const value = raw.trim()
  if (!/^(0|[1-9]\d*)$/.test(value)) {
    invalid(`宽限期须为 0 至 ${MAX_GRACE_DAYS} 的整数天，或留空恢复平台默认`)
  }
  const days = Number(value)
  if (!validGraceDays(days)) invalid(`宽限期须为 0 至 ${MAX_GRACE_DAYS} 的整数天，或留空恢复平台默认`)
  return days
}

export function buildGraceOverridePayload(target: number | null): { grace_days_override: number | null } {
  if (target !== null && !validGraceDays(target)) invalid(`宽限期须为 0 至 ${MAX_GRACE_DAYS} 的整数天`)
  return { grace_days_override: target }
}

export function graceChangePlan(
  status: Pick<LicenseStatus, "grace_days" | "default_grace_days" | "grace_days_override">,
  target: number | null,
): GraceChangePlan {
  if (target !== null && !validGraceDays(target)) invalid(`宽限期须为 0 至 ${MAX_GRACE_DAYS} 的整数天`)
  const afterDays = target === null ? status.default_grace_days : target
  return {
    beforeOverride: status.grace_days_override,
    afterOverride: target,
    beforeDays: status.grace_days,
    afterDays,
    shortens: afterDays < status.grace_days,
    unchanged: status.grace_days_override === target,
  }
}

export function gracePlanStillCurrent(
  plan: Pick<GraceChangePlan, "beforeOverride" | "afterOverride" | "beforeDays" | "afterDays">,
  status: Pick<LicenseStatus, "grace_days_override" | "grace_days" | "default_grace_days">,
): boolean {
  return status.grace_days_override === plan.beforeOverride &&
    status.grace_days === plan.beforeDays &&
    (plan.afterOverride !== null || status.default_grace_days === plan.afterDays)
}

export function verifyGracePending(
  pending: GracePending,
  status: Pick<LicenseStatus, "grace_days_override" | "grace_days">,
): PendingCheck {
  if (pending.targetOverride === pending.baselineOverride) {
    return { status: "mismatch", message: "本次调整目标与原值相同，未修改宽限期；请核对原记录。" }
  }
  const current = status.grace_days_override
  if (current === pending.targetOverride) {
    return {
      status: "applied",
      message: pending.targetOverride === null
        ? `已核对原店配置，本店宽限期已恢复平台默认（${status.grace_days} 天）。`
        : `已核对原店配置，本店宽限期已调整为 ${pending.targetOverride} 天。`,
    }
  }
  if (current === pending.baselineOverride) {
    return {
      status: "not_found",
      message: "原店宽限期仍为调整前的值，原请求可能未生效；请核对后决定是否重新调整，系统未自动重试或重放。",
    }
  }
  const currentText = current === null ? "平台默认" : `单店覆盖 ${current} 天`
  return {
    status: "mismatch",
    message: `原店宽限期已变为${currentText}，与本次调整结果和原值均不一致，请核对原记录后再决定。`,
  }
}

export function parseTierQuota(value: unknown, expected: LicenseTier): TierQuota {
  if (!record(value) || !exactKeys(value, ["tier", "annual_price_fen", "boss_limit", "provider_limit", "features"]) ||
      !record(value.features)) invalid("档位额度响应格式异常")
  if (value.tier !== expected) invalid("档位额度响应与所选档位不一致")
  const boss = value.boss_limit === null ? null : safeInteger(value.boss_limit, "老板额度")
  const provider = value.provider_limit === null ? null : safeInteger(value.provider_limit, "陪玩额度")
  return {
    tier: expected,
    annual_price_fen: safeInteger(value.annual_price_fen, "档位年费"),
    boss_limit: boss, provider_limit: provider,
  }
}

export function parseLicenseActivators(value: unknown, expected: { storeSlug: string }): LicenseActivatorList {
  if (!record(value) || !exactKeys(value, ["store_slug", "identity_available", "results"]) ||
      !Array.isArray(value.results) || value.results.length > 1000) invalid("激活经办人列表格式异常")
  const storeSlug = text(value.store_slug, 48, "门店标识")
  if (storeSlug !== expected.storeSlug) invalid("激活经办人列表不属于当前门店")
  const seen = new Set<number>()
  const results = value.results.map(item => {
    if (!record(item) || !exactKeys(item, [
      "account_id", "account_no", "nickname", "grant_active", "identity_status", "account_eligible",
      "created_at", "updated_at",
    ])) invalid("激活经办人记录格式异常")
    const accountId = safeInteger(item.account_id, "账号编号", 1)
    if (seen.has(accountId)) invalid("激活经办人记录重复")
    seen.add(accountId)
    const identityStatus = item.identity_status
    if (!isIdentityStatus(identityStatus)) invalid("身份核验状态格式异常")
    return {
      account_id: accountId,
      account_no: text(item.account_no, 32, "账号业务编号"),
      nickname: item.nickname === null ? null : text(item.nickname, 80, "昵称", true),
      grant_active: bool(item.grant_active, "授权状态"),
      identity_status: identityStatus,
      account_eligible: item.account_eligible === null ? null : bool(item.account_eligible, "可激活资格"),
      created_at: instant(item.created_at, "创建时间"),
      updated_at: instant(item.updated_at, "更新时间"),
    }
  })
  return { store_slug: storeSlug, identity_available: bool(value.identity_available, "身份核验状态"), results }
}

export function parseActivatorResult(
  value: unknown,
  expected: { storeSlug: string; accountId: number; active: boolean },
): { store_slug: string; account_id: number; is_active: boolean } {
  if (!record(value) || !exactKeys(value, ["store_slug", "account_id", "is_active"])) {
    invalid("激活经办人响应格式异常")
  }
  if (value.store_slug !== expected.storeSlug || value.account_id !== expected.accountId ||
      value.is_active !== expected.active) invalid("激活经办人响应与本次操作不一致")
  return { store_slug: expected.storeSlug, account_id: expected.accountId, is_active: expected.active }
}

export function parseRmbFen(raw: string): number | null {
  const value = raw.trim()
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(value)
  if (!match) return null
  const whole = match[1]
  const fraction = match[2] ?? ""
  if (whole === undefined) return null
  const fen = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0") || "0")
  if (fen > BigInt(Number.MAX_SAFE_INTEGER)) return null
  return Number(fen)
}

export function localDateTimeToInstant(raw: string, label: string): string {
  const match = LOCAL_INSTANT.exec(raw.trim())
  if (!match) invalid(`请填写有效的${label}`)
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const hour = Number(match[4])
  const minute = Number(match[5])
  if (hour > 23 || minute > 59) invalid(`请填写有效的${label}`)
  const date = new Date(year, month - 1, day, hour, minute, 0, 0)
  if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day ||
      date.getHours() !== hour || date.getMinutes() !== minute) invalid(`请填写有效的${label}`)
  return date.toISOString()
}

export function parseReason(raw: string, label: string): string {
  const value = raw.trim()
  if (!value || value.length > 200 || hasControlCharacter(value)) invalid(`请填写有效的${label}（不超过200字）`)
  return value
}

export function parseAccountId(raw: string): number {
  const value = raw.trim()
  if (!/^[1-9]\d*$/.test(value)) invalid("请填写有效的门店后台账号编号")
  const accountId = Number(value)
  if (!Number.isSafeInteger(accountId)) invalid("请填写有效的门店后台账号编号")
  return accountId
}

export function issueFormErrors(form: IssueForm, now = Date.now()): Partial<Record<IssueField, string>> {
  const errors: Partial<Record<IssueField, string>> = {}
  if (!isTier(form.tier)) errors.tier = "请选择服务端有效授权档位"
  if (!isKind(form.kind)) errors.kind = "请选择有效授权类型"
  if (form.amountYuan.trim() && parseRmbFen(form.amountYuan) === null) {
    errors.amountYuan = "合同应收须为不小于零且最多两位小数的人民币金额"
  }
  let starts: number | null = null
  let ends: number | null = null
  if (form.startsAt.trim()) {
    try { starts = Date.parse(localDateTimeToInstant(form.startsAt, "授权开始时间")) }
    catch (cause) { errors.startsAt = cause instanceof Error ? cause.message : "请填写有效的授权开始时间" }
  }
  if (form.endsAt.trim()) {
    try { ends = Date.parse(localDateTimeToInstant(form.endsAt, "授权结束时间")) }
    catch (cause) { errors.endsAt = cause instanceof Error ? cause.message : "请填写有效的授权结束时间" }
  }
  if (starts !== null && ends !== null && ends <= starts) errors.endsAt = "授权结束时间须晚于开始时间"
  else if (ends !== null && ends <= now) errors.endsAt = "授权结束时间须晚于当前时间"
  const reason = form.backdateReason.trim()
  if (reason.length > 200 || hasControlCharacter(reason)) errors.backdateReason = "追溯原因不超过200字"
  else if (starts !== null && starts < now && !reason) errors.backdateReason = "过去生效须填写追溯原因"
  return errors
}

export function buildIssuePayload(form: IssueForm, now = Date.now()): IssuePayload {
  const errors = issueFormErrors(form, now)
  const first = Object.values(errors).find(Boolean)
  if (first) invalid(first)
  const tier = requireTier(form.tier)
  const kind = requireKind(form.kind)
  const payload: IssuePayload = { tier, kind }
  if (form.amountYuan.trim()) {
    const fen = parseRmbFen(form.amountYuan)
    if (fen === null) invalid("合同应收金额无效")
    payload.amount_due_fen = fen
  }
  if (form.startsAt.trim()) payload.starts_at = localDateTimeToInstant(form.startsAt, "授权开始时间")
  if (form.endsAt.trim()) payload.ends_at = localDateTimeToInstant(form.endsAt, "授权结束时间")
  const reason = form.backdateReason.trim()
  if (reason) payload.backdate_reason = reason
  return payload
}

export function pendingVerifyCursor(pending: LicensePending): string | null {
  return pending.kind === "void" ? pending.cursor : null
}

function sameInstant(left: string, right: string): boolean {
  return Date.parse(left) === Date.parse(right)
}

export function verifyCodePending(
  pending: Exclude<LicensePending, { kind: "activator" }>,
  page: LicensePage,
): PendingCheck {
  if (pending.kind === "issue") {
    const baseline = new Set(pending.baselineIds)
    const payload = pending.payload
    const row = page.results.find(item =>
      !baseline.has(item.id) && item.created_by.id === pending.actorId &&
      item.tier === payload.tier && item.kind === payload.kind &&
      (payload.starts_at === undefined || sameInstant(item.starts_at, payload.starts_at)) &&
      (payload.ends_at === undefined || sameInstant(item.ends_at, payload.ends_at)) &&
      (payload.backdate_reason === undefined ||
        (item.backdate_reason?.trim() ?? "") === payload.backdate_reason))
    if (!row) {
      return {
        status: "not_found",
        message: "未发现与本次提交条件相符的新授权记录；原请求可能未生效，请核对后决定是否重新填写签发，系统未自动补发。",
      }
    }
    return {
      status: "matched",
      message: `发现与本次条件相符的新授权记录（${row.id}）；明文码仅在签发成功响应中显示一次，此处不会回显，也不会自动补发或重试，如需重新取码请核对后作废并补发。`,
    }
  }
  if (pending.kind === "void") {
    const row = page.results.find(item => item.id === pending.codeId)
    if (!row) {
      return { status: "not_found", message: "当前记录页未找到原授权记录，请继续翻页核对原记录，系统未重复提交。" }
    }
    if (!row.voided_at) {
      return {
        status: "not_found",
        message: "原授权记录当前没有作废标记，原请求可能未生效；请核对后决定是否重新作废，系统未重复提交。",
      }
    }
    if (row.void_reason !== pending.reason) {
      return { status: "mismatch", message: `原授权记录已按其他原因作废：${row.void_reason || "—"}；请核对原记录。` }
    }
    return { status: "applied", message: "已核对原授权记录，作废已生效。" }
  }
  const replacement = page.results.find(item => item.reissued_from === pending.codeId)
  if (!replacement) {
    return {
      status: "not_found",
      message: "未发现该授权码的补发记录，原请求可能未生效；请核对后决定是否重新补发，系统未自动补发。",
    }
  }
  return {
    status: "matched",
    message: `发现由原授权码补发的新记录（${replacement.id}）；明文码不会再次显示，如未取得请核对后作废并重新补发。`,
  }
}

export function verifyActivatorPending(
  pending: Extract<LicensePending, { kind: "activator" }>,
  list: LicenseActivatorList,
): PendingCheck {
  const row = list.results.find(item => item.account_id === pending.accountId)
  if (!row) {
    return {
      status: "not_found",
      message: pending.active
        ? "未找到该账号的激活经办人记录，授权可能未生效；请核对后决定是否重新设置。"
        : "未找到该账号的激活经办人记录，请核对原记录。",
    }
  }
  if (row.grant_active === pending.active) {
    return {
      status: "applied",
      message: pending.active ? "已核对激活经办人授权已生效。" : "已核对激活经办人授权已撤销。",
    }
  }
  return {
    status: "not_found",
    message: "当前激活经办人状态与本次操作预期不一致，请核对原记录后再决定是否重新设置。",
  }
}
