export type OpeningCheckStatus = "READY" | "BLOCKED"

export type OpeningBlocker = {
  key: string
  message: string
  details: string[]
}

export type OpeningReadiness = {
  checks: Array<{ key: string; status: OpeningCheckStatus; message: string; details: unknown }>
  blocked_count: number
  opening_implemented: boolean
  can_open: boolean
  message: string
  blockers: OpeningBlocker[]
}

export type OpeningSubmitGate = {
  canSetup: boolean
  store: { name: string; status: string; initialized_at: string | null }
  readiness: OpeningReadiness | null
  loading: boolean
  error: boolean
  denied: boolean
  configBlocked: boolean
  failureLocked: boolean
  configReady: boolean
  configError: boolean
  configDirty: boolean
}

export type OpeningSubmitFailureKind = "denied" | "conflict" | "rejected" | "unknown"

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function requestStatus(cause: unknown): number | undefined {
  if (typeof cause !== "object" || cause === null || !("status" in cause)) return undefined
  const status = cause.status
  return typeof status === "number" && Number.isInteger(status) ? status : undefined
}

function causeMessage(cause: unknown, fallback: string) {
  if (cause instanceof Error && cause.message.trim()) return cause.message.trim()
  if (record(cause) && typeof cause.message === "string" && cause.message.trim()) return cause.message.trim()
  return fallback
}

function withPeriod(value: string) {
  return /[。.!！?？]$/.test(value) ? value : `${value}。`
}

function checkDetails(details: unknown) {
  const lines: string[] = []
  if (record(details) && Array.isArray(details.missing)) {
    const missing = details.missing
      .filter((item): item is string => typeof item === "string" && item.trim().length > 0)
    if (missing.length) lines.push(`缺少：${missing.join("、")}`)
  }
  if (Array.isArray(details)) {
    for (const item of details) {
      if (!record(item) || typeof item.name !== "string" || !item.name.trim() || !Array.isArray(item.issues)) continue
      const problems = item.issues
        .filter((issue): issue is string => typeof issue === "string" && issue.trim().length > 0)
      if (problems.length) lines.push(`${item.name.trim()}：${problems.join("；")}`)
    }
  }
  return lines
}

export function parseOpeningReadiness(value: unknown): OpeningReadiness {
  if (!record(value) || value.capability !== "OPENING_DIAGNOSTIC_V1" ||
      !Array.isArray(value.checks) || value.checks.length === 0 || value.checks.length > 500 ||
      typeof value.blocked_count !== "number" || !Number.isInteger(value.blocked_count) || value.blocked_count < 0 ||
      typeof value.opening_implemented !== "boolean" || typeof value.can_open !== "boolean" ||
      typeof value.message !== "string" || value.message.length > 2000) {
    throw new Error("开业自检返回格式异常，请刷新后核对")
  }
  const seen = new Set<string>()
  const checks = value.checks.map((raw): OpeningReadiness["checks"][number] => {
    if (!record(raw)) {
      throw new Error("开业自检返回格式异常，请刷新后核对")
    }
    const key = raw.key
    const status = raw.status
    const message = raw.message
    if (typeof key !== "string" || !key.trim() || key.length > 80 ||
        (status !== "READY" && status !== "BLOCKED") ||
        typeof message !== "string" || !message.trim() || message.length > 1000 ||
        seen.has(key)) {
      throw new Error("开业自检返回格式异常，请刷新后核对")
    }
    seen.add(key)
    return { key, status, message, details: raw.details }
  })
  const blockers = checks
    .filter((check) => check.status === "BLOCKED")
    .map((check) => ({ key: check.key, message: check.message, details: checkDetails(check.details) }))
  if (value.blocked_count !== blockers.length ||
      (value.can_open && (!value.opening_implemented || value.blocked_count !== 0))) {
    throw new Error("开业自检返回格式异常，请刷新后核对")
  }
  return {
    checks,
    blocked_count: value.blocked_count,
    opening_implemented: value.opening_implemented,
    can_open: value.can_open,
    message: value.message,
    blockers,
  }
}

export function openingReadinessSummary(readiness: OpeningReadiness, configBlocked = false) {
  if (readiness.blocked_count > 0) return `阻断 ${readiness.blocked_count} 项（共 ${readiness.checks.length} 项自检）`
  if (!readiness.opening_implemented) return "无阻断，但完整开业校验尚未开放"
  if (!readiness.can_open) return "无阻断，但当前不可提交开业"
  if (configBlocked) return `无阻断（共 ${readiness.checks.length} 项自检），门店配置待核对`
  return `无阻断（共 ${readiness.checks.length} 项自检）`
}

export function openingConfigDraftChanged<T extends Record<string, string>>(
  data: unknown,
  draft: { source: unknown; values: T } | null,
  baseline: T,
) {
  if (!data || !draft || draft.source !== data) return false
  return (Object.keys(baseline) as Array<keyof T>).some(key => draft.values[key] !== baseline[key])
}

export function openingConfigHint(config: Pick<OpeningSubmitGate, "configReady" | "configError" | "configDirty">) {
  if (config.configError) return "门店配置读取失败，请重新读取后再提交开业。"
  if (!config.configReady) return "门店配置尚未读取，请等待读取完成或重新读取后再提交开业。"
  if (config.configDirty) return "有未保存的配置草稿，请先保存或改回原值后再提交开业。"
  return ""
}

export function canSubmitOpening(gate: OpeningSubmitGate) {
  const readiness = gate.readiness
  return gate.canSetup &&
    gate.store.status === "CONFIGURING" &&
    !!gate.store.initialized_at &&
    !!gate.store.name.trim() &&
    !gate.loading &&
    !gate.error &&
    !gate.denied &&
    !gate.configBlocked &&
    !gate.failureLocked &&
    !gate.configError &&
    gate.configReady &&
    !gate.configDirty &&
    readiness !== null &&
    readiness.opening_implemented &&
    readiness.can_open &&
    readiness.checks.length > 0 &&
    readiness.blocked_count === 0 &&
    readiness.blockers.length === 0 &&
    readiness.checks.every((check) => check.status === "READY")
}

export function openingNameConfirmed(storeName: string, input: string) {
  return storeName.trim().length > 0 && input.trim() === storeName.trim()
}

export function parseOpeningSubmitResult(value: unknown, expectedStoreId: number): { id: number; status: "ACTIVE" } {
  if (!record(value) || value.id !== expectedStoreId || value.status !== "ACTIVE") {
    throw new Error("开业结果返回异常，请刷新门店列表核对状态")
  }
  return { id: expectedStoreId, status: "ACTIVE" }
}

export function openingReadFailureMessage(cause: unknown) {
  const status = requestStatus(cause)
  if (status === 403) return "当前平台账号没有开业自检读取权限，请核对平台授权后重新打开。"
  if (status === 409) return causeMessage(cause, "门店当前不可核对开业自检，请刷新门店列表后重试。")
  if (status === 503) return causeMessage(cause, "开业配置暂不可核对，请稍后刷新重试。")
  return causeMessage(cause, "开业自检读取失败，请刷新重试。")
}

export function openingAccessDenied(cause: unknown) {
  return requestStatus(cause) === 403
}

export function openingSubmitFailureKind(cause: unknown): OpeningSubmitFailureKind {
  const status = requestStatus(cause)
  if (status === 403) return "denied"
  if (status === 409) return "conflict"
  if (status === 400 || status === 404 || status === 422) return "rejected"
  return "unknown"
}

export function openingSubmitFailureMessage(cause: unknown) {
  const kind = openingSubmitFailureKind(cause)
  const base = withPeriod(causeMessage(cause, "开业提交失败"))
  if (kind === "denied") return `${base}当前平台账号无权提交开业，请关闭后核对平台授权与门店状态。`
  if (kind === "conflict") return `${base}请关闭后刷新门店列表并重新核对开业自检，不要直接重复提交。`
  if (kind === "rejected") return `${base}请关闭后刷新门店列表并重新核对。`
  return `${base}开业结果尚未确认，请关闭后刷新门店列表核对状态，确认未开业前不要重复提交。`
}
