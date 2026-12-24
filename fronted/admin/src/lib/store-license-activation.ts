export const LICENSE_ACTIVATE_PATH = "/admin/license/activate"

export type LicenseStatusValue =
  | "UNLICENSED"
  | "NOT_YET_ACTIVE"
  | "ACTIVE"
  | "GRACE"
  | "EXPIRED"
export type LicenseTier = "BASIC" | "PRO" | "ULTRA"
export type LicenseSource = "ONLINE" | "CACHE"
export type LicenseTermKind = "INITIAL" | "RENEW" | "CHANGE"
export type LicenseRecheck = "ONLINE" | "CACHE" | "UNAVAILABLE"
export type LicenseStatusTone = "success" | "warning" | "primary" | "muted"

export type LicenseTerm = {
  id: string
  kind: LicenseTermKind
  tier: LicenseTier
  starts_at: string
  ends_at: string
  effective_at: string
}

export type LicenseQuota = {
  used: number | null
  limit: number | null
  unlimited: boolean
}

export type LicenseAccountQuota = {
  BOSS: LicenseQuota
  PROVIDER: LicenseQuota
}

export type LicenseStatus = {
  status: LicenseStatusValue
  tier: LicenseTier | null
  allow_new_accounts: boolean
  allow_new_benefits: boolean
  can_open_store: boolean
  grace_days: number
  default_grace_days: number | null
  grace_days_override: number | null
  current: LicenseTerm | null
  scheduled: LicenseTerm | null
  license_source: LicenseSource
  snapshot_checked_at: string
  grace_settings_available: boolean
  grace_ends_at: string | null
  activation_service_available: boolean
  can_activate: boolean | null
  account_quota?: LicenseAccountQuota
}

export type LicenseActivationResult = {
  id: string
  storeSlug: string
  tier: LicenseTier
  kind: LicenseTermKind
  contractId: string
  reissuedFrom: string | null
  startsAt: string
  endsAt: string
  createdAt: string
  activatedAt: string
  voidedAt: string | null
  voidReason: string | null
  newlyActivated: boolean
  licenseRecheck: LicenseRecheck
}

export type LicenseScope = {
  storeSlug: string
  sessionRevision: number
  userId: string | number | null
  sessionId: string
}

export type LicenseWriteFailureKind = "rejected" | "unconfirmed" | "session_changed"

export type LicenseWriteFailure = {
  kind: LicenseWriteFailureKind
  message: string
  status: number | null
}

export type LicenseActivationOutcome =
  | {
      kind: "activated"
      message: string
      result: LicenseActivationResult
      status: LicenseStatus | null
      statusError: string
    }
  | { kind: "rejected"; failure: LicenseWriteFailure }
  | {
      kind: "unconfirmed"
      message: string
      failure: LicenseWriteFailure
      status: LicenseStatus | null
      statusError: string
    }
  | { kind: "scope_changed" }

export type LicenseActivationInput = {
  code: string
  scope: LicenseScope
  currentScope: () => LicenseScope
  submit: (code: string, scope: LicenseScope) => Promise<LicenseActivationResult>
  readStatus: () => Promise<LicenseStatus>
}

export const LICENSE_STATUS_LABELS: Record<LicenseStatusValue, string> = {
  UNLICENSED: "未授权",
  NOT_YET_ACTIVE: "待生效",
  ACTIVE: "生效中",
  GRACE: "宽限期",
  EXPIRED: "已到期",
}

export const LICENSE_TIER_LABELS: Record<LicenseTier, string> = {
  BASIC: "Basic",
  PRO: "Pro",
  ULTRA: "Ultra",
}

export const LICENSE_TERM_KIND_LABELS: Record<LicenseTermKind, string> = {
  INITIAL: "首次授权",
  RENEW: "续期",
  CHANGE: "调档",
}

export const LICENSE_ACTIVATION_ELIGIBILITY_NOTE =
  "仅本店超级管理员或经平台授权的本店管理员可激活；授权码仅限本店使用。"

const STATUS_TONES: Record<LicenseStatusValue, LicenseStatusTone> = {
  UNLICENSED: "muted",
  NOT_YET_ACTIVE: "primary",
  ACTIVE: "success",
  GRACE: "warning",
  EXPIRED: "muted",
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function isLicenseStatusValue(value: unknown): value is LicenseStatusValue {
  return (
    value === "UNLICENSED" ||
    value === "NOT_YET_ACTIVE" ||
    value === "ACTIVE" ||
    value === "GRACE" ||
    value === "EXPIRED"
  )
}

function isLicenseTier(value: unknown): value is LicenseTier {
  return value === "BASIC" || value === "PRO" || value === "ULTRA"
}

function isLicenseSource(value: unknown): value is LicenseSource {
  return value === "ONLINE" || value === "CACHE"
}

function isLicenseTermKind(value: unknown): value is LicenseTermKind {
  return value === "INITIAL" || value === "RENEW" || value === "CHANGE"
}

function isLicenseRecheck(value: unknown): value is LicenseRecheck {
  return value === "ONLINE" || value === "CACHE" || value === "UNAVAILABLE"
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function isTimestamp(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    value.length <= 64 &&
    /^\d{4}-\d{2}-\d{2}T/.test(value) &&
    Number.isFinite(Date.parse(value))
  )
}

function isBoundedText(value: unknown, maximum: number): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= maximum
}

function invalidLicenseStatus(): Error {
  return new Error("授权状态返回格式异常，请刷新后核对")
}

function invalidLicenseActivation(): Error {
  return new Error("授权激活结果格式异常或不属于当前门店，请先重新读取状态核对")
}

function parseTerm(value: unknown): LicenseTerm | null {
  if (value === null) return null
  if (!record(value)) throw invalidLicenseStatus()
  const { id, kind, tier, starts_at, ends_at, effective_at } = value
  if (
    !isBoundedText(id, 64) ||
    !isLicenseTermKind(kind) ||
    !isLicenseTier(tier) ||
    !isTimestamp(starts_at) ||
    !isTimestamp(ends_at) ||
    !isTimestamp(effective_at)
  ) {
    throw invalidLicenseStatus()
  }
  return { id, kind, tier, starts_at, ends_at, effective_at }
}

function parseQuota(value: unknown): LicenseQuota {
  if (!record(value)) throw invalidLicenseStatus()
  const { used, limit, unlimited } = value
  if (
    (used !== null && !isNonNegativeInteger(used)) ||
    (limit !== null && !isNonNegativeInteger(limit)) ||
    typeof unlimited !== "boolean" ||
    (unlimited && limit !== null)
  ) {
    throw invalidLicenseStatus()
  }
  return { used, limit, unlimited }
}

export function parseLicenseStatus(value: unknown): LicenseStatus {
  if (!record(value)) throw invalidLicenseStatus()
  const {
    status,
    tier,
    allow_new_accounts,
    allow_new_benefits,
    can_open_store,
    grace_days,
    default_grace_days,
    grace_days_override,
    current,
    scheduled,
    license_source,
    snapshot_checked_at,
    grace_settings_available,
    grace_ends_at,
    activation_service_available,
    can_activate,
  } = value
  if (
    !isLicenseStatusValue(status) ||
    typeof allow_new_accounts !== "boolean" ||
    typeof allow_new_benefits !== "boolean" ||
    typeof can_open_store !== "boolean" ||
    !isNonNegativeInteger(grace_days) ||
    !(default_grace_days === null || isNonNegativeInteger(default_grace_days)) ||
    !(grace_days_override === null || isNonNegativeInteger(grace_days_override)) ||
    !isLicenseSource(license_source) ||
    !isTimestamp(snapshot_checked_at) ||
    typeof grace_settings_available !== "boolean" ||
    !(grace_ends_at === null || isTimestamp(grace_ends_at)) ||
    typeof activation_service_available !== "boolean" ||
    !(can_activate === null || typeof can_activate === "boolean")
  ) {
    throw invalidLicenseStatus()
  }
  if (tier !== null && !isLicenseTier(tier)) throw invalidLicenseStatus()
  const currentTerm = parseTerm(current)
  const scheduledTerm = parseTerm(scheduled)
  let accountQuota: LicenseAccountQuota | undefined
  if (value.account_quota !== undefined) {
    const quota = value.account_quota
    if (!record(quota) || !("BOSS" in quota) || !("PROVIDER" in quota)) {
      throw invalidLicenseStatus()
    }
    accountQuota = {
      BOSS: parseQuota(quota.BOSS),
      PROVIDER: parseQuota(quota.PROVIDER),
    }
  }
  return {
    status,
    tier,
    allow_new_accounts,
    allow_new_benefits,
    can_open_store,
    grace_days,
    default_grace_days,
    grace_days_override,
    current: currentTerm,
    scheduled: scheduledTerm,
    license_source,
    snapshot_checked_at,
    grace_settings_available,
    grace_ends_at,
    activation_service_available,
    can_activate,
    ...(accountQuota ? { account_quota: accountQuota } : {}),
  }
}

export function parseLicenseActivationResult(
  value: unknown,
  expectedStoreSlug: string,
): LicenseActivationResult {
  if (!record(value)) throw invalidLicenseActivation()
  const {
    id,
    store_slug,
    tier,
    kind,
    contract_id,
    reissued_from,
    starts_at,
    ends_at,
    created_at,
    activated_at,
    voided_at,
    void_reason,
    newly_activated,
    license_recheck,
  } = value
  if (
    !expectedStoreSlug ||
    typeof store_slug !== "string" ||
    store_slug !== expectedStoreSlug ||
    !isBoundedText(id, 64) ||
    !isLicenseTier(tier) ||
    !isLicenseTermKind(kind) ||
    !isBoundedText(contract_id, 64) ||
    !(
      reissued_from === null ||
      (isBoundedText(reissued_from, 64) && reissued_from.trim().length > 0)
    ) ||
    !isTimestamp(starts_at) ||
    !isTimestamp(ends_at) ||
    !isTimestamp(created_at) ||
    !isTimestamp(activated_at) ||
    !(voided_at === null || isTimestamp(voided_at)) ||
    !(
      void_reason === null ||
      (typeof void_reason === "string" && void_reason.length <= 200)
    ) ||
    typeof newly_activated !== "boolean" ||
    !isLicenseRecheck(license_recheck)
  ) {
    throw invalidLicenseActivation()
  }
  return {
    id,
    storeSlug: store_slug,
    tier,
    kind,
    contractId: contract_id,
    reissuedFrom: reissued_from,
    startsAt: starts_at,
    endsAt: ends_at,
    createdAt: created_at,
    activatedAt: activated_at,
    voidedAt: voided_at,
    voidReason: void_reason,
    newlyActivated: newly_activated,
    licenseRecheck: license_recheck,
  }
}

export function canShowActivationForm(status: LicenseStatus): boolean {
  return (
    status.can_activate === true &&
    status.activation_service_available &&
    status.license_source === "ONLINE"
  )
}

export function licenseEligibilityMessage(status: LicenseStatus): string {
  if (canShowActivationForm(status)) return ""
  if (status.license_source !== "ONLINE" || !status.activation_service_available) {
    return "当前离线或服务暂不可用，暂不能激活；请联网后刷新状态。"
  }
  if (status.can_activate === false) {
    return "当前账号无激活权限。仅本店超级管理员或经平台授权的本店管理员可激活本店授权。"
  }
  return "激活资格暂无法确认，请稍后刷新状态。"
}

export function licenseStatusTone(status: LicenseStatusValue): LicenseStatusTone {
  return STATUS_TONES[status]
}

export function licenseRestrictionLabels(status: LicenseStatus): string[] {
  const labels: string[] = []
  if (!status.allow_new_accounts) labels.push("新增账号")
  if (!status.allow_new_benefits) labels.push("新增增值功能")
  if (!status.can_open_store) labels.push("首次开业")
  return labels
}

export function quotaText(quota: LicenseQuota): string {
  if (quota.unlimited) {
    return quota.used === null ? "不限" : `已用 ${quota.used} · 不限`
  }
  if (quota.limit === null) return "—"
  if (quota.used === null) return `上限 ${quota.limit}`
  return `已用 ${quota.used} / 上限 ${quota.limit}`
}

export function captureLicenseScope(
  storeSlug: string,
  session: {
    revision: number
    sessionId: string
    user: { id: string | number } | null
  },
): LicenseScope {
  return {
    storeSlug,
    sessionRevision: session.revision,
    userId: session.user?.id ?? null,
    sessionId: session.sessionId,
  }
}

export function licenseScopeKey(scope: LicenseScope): string {
  return `${scope.storeSlug}:${scope.sessionId}:${scope.sessionRevision}:${
    scope.userId === null ? "" : String(scope.userId)
  }`
}

export function licenseScopeActive(
  expected: LicenseScope,
  current: LicenseScope,
): boolean {
  return (
    expected.storeSlug !== "" &&
    expected.userId !== null &&
    expected.sessionId !== "" &&
    expected.storeSlug === current.storeSlug &&
    expected.sessionRevision === current.sessionRevision &&
    expected.userId === current.userId &&
    expected.sessionId === current.sessionId
  )
}

export function licenseReadErrorMessage(cause: unknown): string {
  if (cause instanceof Error && cause.message.trim()) return cause.message.trim()
  if (
    record(cause) &&
    typeof cause.message === "string" &&
    cause.message.trim()
  ) {
    return cause.message.trim()
  }
  return "授权状态读取失败，请检查网络后重试。"
}

function failureStatus(cause: unknown): number | null {
  if (!record(cause)) return null
  if (typeof cause.status === "number" && Number.isInteger(cause.status)) {
    return cause.status
  }
  if (typeof cause.code === "number" && Number.isInteger(cause.code)) {
    return cause.code
  }
  return null
}

function failureCode(cause: unknown): unknown {
  return record(cause) ? cause.code : undefined
}

export function classifyLicenseWriteFailure(cause: unknown): LicenseWriteFailure {
  const status = failureStatus(cause)
  const code = failureCode(cause)
  const message =
    cause instanceof Error && cause.message.trim()
      ? cause.message.trim()
      : record(cause) &&
          typeof cause.message === "string" &&
          cause.message.trim()
        ? cause.message.trim()
        : ""
  if (code === "SESSION_CHANGED" || status === 401) {
    return {
      kind: "session_changed",
      message: message || "登录或门店已变化，请重新核对。",
      status,
    }
  }
  if (status !== null && status >= 400 && status < 500 && status !== 408) {
    return {
      kind: "rejected",
      message: message || "授权码激活未通过，请核对后重试。",
      status,
    }
  }
  return {
    kind: "unconfirmed",
    message: message || "网络中断，激活结果尚未确认。",
    status,
  }
}

export function activationSuccessMessage(result: LicenseActivationResult): string {
  if (result.voidedAt) {
    return "该授权码此前已激活，对应安排已取消，本次未重新生效。"
  }
  if (!result.newlyActivated) {
    return result.licenseRecheck === "UNAVAILABLE"
      ? "该授权码此前已在本店激活，已返回原结果；状态复核暂不可用，请稍后刷新核对。"
      : "该授权码此前已在本店激活，已返回原结果。"
  }
  return result.licenseRecheck === "UNAVAILABLE"
    ? "授权已激活；状态复核暂不可用，请稍后刷新核对。"
    : "授权已激活。"
}

export function licenseUnconfirmedMessage(statusLoaded: boolean): string {
  return statusLoaded
    ? "激活结果尚未确认，已重新读取授权状态，未自动重试。请核对当前状态；如仍需激活，可再次确认后提交原授权码，服务端会返回原结果。"
    : "激活结果尚未确认，重新读取授权状态失败。请先重试读取状态，确认前不要重复提交；原授权码已保留。"
}

async function readStatusAfterWrite(
  live: () => boolean,
  readStatus: () => Promise<LicenseStatus>,
): Promise<
  | { changed: true }
  | { changed: false; status: LicenseStatus | null; error: string }
> {
  try {
    const status = await readStatus()
    return live() ? { changed: false, status, error: "" } : { changed: true }
  } catch (cause) {
    if (!live()) return { changed: true }
    return { changed: false, status: null, error: licenseReadErrorMessage(cause) }
  }
}

export async function reconcileLicenseActivation({
  code,
  scope,
  currentScope,
  submit,
  readStatus,
}: LicenseActivationInput): Promise<LicenseActivationOutcome> {
  const live = () => licenseScopeActive(scope, currentScope())
  if (!live()) return { kind: "scope_changed" }
  try {
    const result = await submit(code, scope)
    if (!live()) return { kind: "scope_changed" }
    const recheck = await readStatusAfterWrite(live, readStatus)
    if (recheck.changed) return { kind: "scope_changed" }
    return {
      kind: "activated",
      message: activationSuccessMessage(result),
      result,
      status: recheck.status,
      statusError: recheck.error,
    }
  } catch (cause) {
    if (!live()) return { kind: "scope_changed" }
    const failure = classifyLicenseWriteFailure(cause)
    if (failure.kind === "session_changed") return { kind: "scope_changed" }
    if (failure.kind === "rejected") return { kind: "rejected", failure }
    const recheck = await readStatusAfterWrite(live, readStatus)
    if (recheck.changed) return { kind: "scope_changed" }
    return {
      kind: "unconfirmed",
      message: licenseUnconfirmedMessage(recheck.status !== null),
      failure,
      status: recheck.status,
      statusError: recheck.error,
    }
  }
}
