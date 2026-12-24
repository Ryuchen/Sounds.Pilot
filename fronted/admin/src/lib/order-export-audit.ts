import {
  getSession,
  getStoreSlug,
  isAdminEntry,
  refreshSession,
  sessionChangedError,
  validStoreSlug,
  type SessionUser,
} from "@pilot/shared"
import { platformRequest, platformSession } from "./platform-session.ts"

export const ORDER_EXPORT_AUDIT_PERMISSION = "order_export_audit:view"
export const ORDER_EXPORT_AUDIT_FINANCE_ROLE = "order_export_audit_finance"
export const ORDER_EXPORT_AUDIT_PAGE_SIZE = 20
export const ORDER_EXPORT_AUDIT_MAX_PAGE = 100000
const ORDER_EXPORT_AUDIT_PAGE_SIZE_TEXT = String(ORDER_EXPORT_AUDIT_PAGE_SIZE)
const SUPER_ADMIN_ROLE = "super_admin"
const STORE_AUDIT_PATH = "/api/admin/orders/export/audit/"
const PLATFORM_AUDIT_PATH = "orders/export/audit"
const STORE_SEARCH_KEYS = new Set(["page", "page_size", "export_id"])
const PLATFORM_SEARCH_KEYS = new Set([
  "tab",
  "page",
  "page_size",
  "export_id",
  "store_slug",
])
const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const ISO_DATE_TIME =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
const PAGE_KEYS = ["list", "total", "page", "page_size"] as const
const ROW_KEYS = [
  "store_slug",
  "export_id",
  "operator_account_id",
  "operator_business_cycle",
  "operator_name",
  "status_code",
  "request_body",
  "created_at",
] as const

export const ORDER_EXPORT_AUDIT_RESULT_LABELS: Record<string, string> = {
  SUCCESS: "导出成功",
  PERMISSION_DENIED: "无导出权限",
  INVALID_FILTERS: "筛选条件无效",
  ROW_LIMIT_EXCEEDED: "超出导出上限",
  EXPORT_FAILED: "导出文件生成失败",
}

export type OrderExportAuditFilters = {
  export_id: string
  store_slug: string
}

export const EMPTY_ORDER_EXPORT_AUDIT_FILTERS: OrderExportAuditFilters = {
  export_id: "",
  store_slug: "",
}

export type OrderExportAuditQuery = OrderExportAuditFilters & {
  page: number
}

export type OrderExportAuditStoreOption = {
  slug: string
  name: string
}

export type OrderExportAuditRequestBody = Record<string, unknown>

export type OrderExportAuditRecord = {
  store_slug: string
  export_id: string
  operator_account_id: string
  operator_business_cycle: number
  operator_name: string
  status_code: number
  request_body: OrderExportAuditRequestBody
  created_at: string
}

export type OrderExportAuditPage = {
  rows: OrderExportAuditRecord[]
  total: number
  page: number
  pageSize: number
}

export type OrderExportAuditSummary = {
  result: string
  resultLabel: string
  filters: Array<{ key: string; value: string }>
  digest: string
  rowCount: number | null
  rowLimit: number | null
}

export class OrderExportAuditError extends Error {
  readonly status: number

  constructor(message: string, status = 0, options?: ErrorOptions) {
    super(message, options)
    this.name = "OrderExportAuditError"
    this.status = status
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function hasExactKeys(
  value: Record<string, unknown>,
  keys: readonly string[],
): boolean {
  const actual = Object.keys(value)
  return (
    actual.length === keys.length &&
    keys.every((key) => Object.hasOwn(value, key))
  )
}

function invalidPageResponse(): OrderExportAuditError {
  return new OrderExportAuditError(
    "导出审计响应格式异常，已停止展示，请重试。",
    502,
  )
}

export function canReadStoreOrderExportAudit(
  user: SessionUser | null | undefined,
): boolean {
  if (!user) return false
  const roleCodes = (user.roles ?? []).flatMap((role) =>
    typeof role.code === "string" ? [role.code] : [],
  )
  if (user.is_superuser === true || roleCodes.includes(SUPER_ADMIN_ROLE)) {
    return true
  }
  return (
    roleCodes.includes(ORDER_EXPORT_AUDIT_FINANCE_ROLE) &&
    Array.isArray(user.permissions) &&
    user.permissions.includes(ORDER_EXPORT_AUDIT_PERMISSION)
  )
}

export function canReadPlatformOrderExportAudit(
  profile:
    | {
        grants?: readonly { role: string; scope_slug: string }[]
      }
    | null
    | undefined,
): boolean {
  if (!profile || !Array.isArray(profile.grants)) return false
  return profile.grants.some(
    (grant) =>
      grant.scope_slug === "*" &&
      (grant.role === "SUPER_ADMIN" || grant.role === "FINANCE"),
  )
}

export function storeOrderExportAuditScope(
  user: SessionUser | null,
  sessionId: string,
  revision: number,
  storeSlug: string,
): string {
  const roles = (user?.roles ?? [])
    .map((role) => (typeof role.code === "string" ? role.code : ""))
    .sort()
  const permissions = Array.isArray(user?.permissions)
    ? [...user.permissions].sort()
    : []
  return JSON.stringify([
    storeSlug,
    sessionId,
    revision,
    user?.id ?? null,
    user?.is_superuser === true,
    roles,
    permissions,
  ])
}

export function platformOrderExportAuditScope(
  profile: {
    id?: string
    grants?: readonly { role: string; scope_slug: string }[]
  } | null,
  sessionId: string,
): string {
  const grants = (profile?.grants ?? [])
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
  return JSON.stringify([sessionId, profile?.id ?? "", grants])
}

function parseSingleParam(
  params: URLSearchParams,
  name: string,
): string | null {
  const values = params.getAll(name)
  if (values.length > 1) {
    throw new OrderExportAuditError("筛选参数无效，请清除后重试。", 400)
  }
  return values[0] ?? null
}

function parsePage(raw: string | null): number {
  if (raw === null) return 1
  const page = Number(raw)
  if (
    !/^[1-9]\d*$/.test(raw) ||
    !Number.isSafeInteger(page) ||
    page < 1 ||
    page > ORDER_EXPORT_AUDIT_MAX_PAGE
  ) {
    throw new OrderExportAuditError("页码无效，请清除后重试。", 400)
  }
  return page
}

function parsePageSize(raw: string | null): void {
  if (raw !== null && raw !== ORDER_EXPORT_AUDIT_PAGE_SIZE_TEXT) {
    throw new OrderExportAuditError("每页条数无效，请清除后重试。", 400)
  }
}

function normalizeExportId(value: string | undefined): string {
  const exportId = (value ?? "").trim()
  if (exportId && !UUID_PATTERN.test(exportId)) {
    throw new OrderExportAuditError("导出编号格式无效，请核对后重试。", 400)
  }
  return exportId
}

function normalizeStoreSlug(value: string | undefined): string {
  const storeSlug = (value ?? "").trim()
  if (storeSlug && !STORE_SLUG.test(storeSlug)) {
    throw new OrderExportAuditError("门店标识无效", 400)
  }
  return storeSlug
}

export function normalizeOrderExportAuditFilters(
  input: { export_id?: string; store_slug?: string },
  options: { allowStore: boolean },
): OrderExportAuditFilters {
  const storeSlug = (input.store_slug ?? "").trim()
  if (!options.allowStore && storeSlug) {
    throw new OrderExportAuditError(
      "店内导出审计按登录门店查询，不接受门店筛选。",
      400,
    )
  }
  return {
    export_id: normalizeExportId(input.export_id),
    store_slug: options.allowStore ? normalizeStoreSlug(storeSlug) : "",
  }
}

function validateQueryPage(page: number): number {
  if (
    !Number.isSafeInteger(page) ||
    page < 1 ||
    page > ORDER_EXPORT_AUDIT_MAX_PAGE
  ) {
    throw new OrderExportAuditError("页码无效，请清除后重试。", 400)
  }
  return page
}

function validateRequestPageSize(pageSize: number): number {
  if (!Number.isSafeInteger(pageSize) || pageSize < 1 || pageSize > 100) {
    throw new OrderExportAuditError("每页条数无效，请清除后重试。", 400)
  }
  return pageSize
}

export function parseStoreOrderExportAuditSearch(
  search: string,
): OrderExportAuditQuery {
  const params = new URLSearchParams(search)
  for (const name of params.keys()) {
    if (name === "store_slug" || name === "store") {
      throw new OrderExportAuditError(
        "店内导出审计按登录门店查询，不接受门店筛选。",
        400,
      )
    }
    if (!STORE_SEARCH_KEYS.has(name)) {
      throw new OrderExportAuditError(
        "存在不支持的筛选参数，请清除后重试。",
        400,
      )
    }
  }
  const page = parsePage(parseSingleParam(params, "page"))
  parsePageSize(parseSingleParam(params, "page_size"))
  const exportId = normalizeExportId(
    parseSingleParam(params, "export_id") ?? undefined,
  )
  return { export_id: exportId, store_slug: "", page }
}

export function buildStoreOrderExportAuditSearch(
  query: OrderExportAuditQuery,
): string {
  const filters = normalizeOrderExportAuditFilters(query, { allowStore: false })
  const page = validateQueryPage(query.page)
  const params = new URLSearchParams()
  params.set("page", String(page))
  params.set("page_size", ORDER_EXPORT_AUDIT_PAGE_SIZE_TEXT)
  if (filters.export_id) params.set("export_id", filters.export_id)
  return params.toString()
}

export function parsePlatformOrderExportAuditSearch(
  search: string,
): OrderExportAuditQuery {
  const params = new URLSearchParams(search)
  for (const name of params.keys()) {
    if (!PLATFORM_SEARCH_KEYS.has(name)) {
      throw new OrderExportAuditError(
        "存在不支持的筛选参数，请清除后重试。",
        400,
      )
    }
  }
  const tab = parseSingleParam(params, "tab")
  if (tab !== null && tab !== "audit") {
    throw new OrderExportAuditError("筛选参数无效，请清除后重试。", 400)
  }
  const page = parsePage(parseSingleParam(params, "page"))
  parsePageSize(parseSingleParam(params, "page_size"))
  return {
    export_id: normalizeExportId(
      parseSingleParam(params, "export_id") ?? undefined,
    ),
    store_slug: normalizeStoreSlug(
      parseSingleParam(params, "store_slug") ?? undefined,
    ),
    page,
  }
}

export function buildPlatformOrderExportAuditSearch(
  query: OrderExportAuditQuery,
): string {
  const filters = normalizeOrderExportAuditFilters(query, { allowStore: true })
  const page = validateQueryPage(query.page)
  const params = new URLSearchParams()
  params.set("tab", "audit")
  params.set("page", String(page))
  params.set("page_size", ORDER_EXPORT_AUDIT_PAGE_SIZE_TEXT)
  if (filters.export_id) params.set("export_id", filters.export_id)
  if (filters.store_slug) params.set("store_slug", filters.store_slug)
  return params.toString()
}

export function sameOrderExportAuditQuery(
  left: OrderExportAuditQuery,
  right: OrderExportAuditQuery,
): boolean {
  return (
    left.export_id === right.export_id &&
    left.store_slug === right.store_slug &&
    left.page === right.page
  )
}

function auditRequestParams(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize: number,
  allowStore: boolean,
): URLSearchParams {
  const normalized = normalizeOrderExportAuditFilters(filters, { allowStore })
  const safePage = validateQueryPage(page)
  const safePageSize = validateRequestPageSize(pageSize)
  const params = new URLSearchParams()
  params.set("page", String(safePage))
  params.set("page_size", String(safePageSize))
  if (normalized.export_id) params.set("export_id", normalized.export_id)
  if (allowStore && normalized.store_slug) {
    params.set("store_slug", normalized.store_slug)
  }
  return params
}

export function storeOrderExportAuditPath(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize = ORDER_EXPORT_AUDIT_PAGE_SIZE,
): string {
  const params = auditRequestParams(filters, page, pageSize, false)
  return `${STORE_AUDIT_PATH}?${params.toString()}`
}

export function platformOrderExportAuditPath(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize = ORDER_EXPORT_AUDIT_PAGE_SIZE,
): `orders/export/audit?${string}` {
  const params = auditRequestParams(filters, page, pageSize, true)
  return `${PLATFORM_AUDIT_PATH}?${params.toString()}`
}

function parseAuditRecord(value: unknown): OrderExportAuditRecord {
  if (!isRecord(value) || !hasExactKeys(value, ROW_KEYS)) {
    throw invalidPageResponse()
  }
  const {
    store_slug,
    export_id,
    operator_account_id,
    operator_business_cycle,
    operator_name,
    status_code,
    request_body,
    created_at,
  } = value
  if (
    typeof store_slug !== "string" ||
    !STORE_SLUG.test(store_slug) ||
    typeof export_id !== "string" ||
    !UUID_PATTERN.test(export_id) ||
    typeof operator_account_id !== "string" ||
    !/^[1-9]\d*$/.test(operator_account_id) ||
    typeof operator_business_cycle !== "number" ||
    !Number.isSafeInteger(operator_business_cycle) ||
    operator_business_cycle < 0 ||
    typeof operator_name !== "string" ||
    operator_name.length > 150 ||
    typeof status_code !== "number" ||
    !Number.isSafeInteger(status_code) ||
    status_code < 100 ||
    status_code > 599 ||
    !isRecord(request_body) ||
    typeof created_at !== "string" ||
    !ISO_DATE_TIME.test(created_at) ||
    !Number.isFinite(Date.parse(created_at))
  ) {
    throw invalidPageResponse()
  }
  return {
    store_slug,
    export_id,
    operator_account_id,
    operator_business_cycle,
    operator_name,
    status_code,
    request_body,
    created_at,
  }
}

export function parseOrderExportAuditPage(
  value: unknown,
): OrderExportAuditPage {
  if (!isRecord(value) || !hasExactKeys(value, PAGE_KEYS)) {
    throw invalidPageResponse()
  }
  const { list, total, page, page_size } = value
  if (
    !Array.isArray(list) ||
    typeof total !== "number" ||
    !Number.isSafeInteger(total) ||
    total < 0 ||
    typeof page !== "number" ||
    !Number.isSafeInteger(page) ||
    page < 1 ||
    page > ORDER_EXPORT_AUDIT_MAX_PAGE ||
    typeof page_size !== "number" ||
    !Number.isSafeInteger(page_size) ||
    page_size < 1 ||
    page_size > 100 ||
    list.length > page_size
  ) {
    throw invalidPageResponse()
  }
  const rows = list.map(parseAuditRecord)
  if (new Set(rows.map((row) => row.export_id)).size !== rows.length) {
    throw invalidPageResponse()
  }
  return { rows, total, page, pageSize: page_size }
}

export function orderExportAuditSummary(
  body: OrderExportAuditRequestBody,
): OrderExportAuditSummary {
  const result = typeof body.result === "string" ? body.result : ""
  const filters: Array<{ key: string; value: string }> = []
  const rawFilters = body.filters
  if (isRecord(rawFilters)) {
    for (const key of Object.keys(rawFilters).sort()) {
      const value = rawFilters[key]
      if (
        typeof value === "string" ||
        typeof value === "number" ||
        typeof value === "boolean"
      ) {
        filters.push({ key, value: String(value) })
      }
    }
  }
  const digest =
    typeof body.filters_digest === "string" ? body.filters_digest : ""
  const rowCount =
    typeof body.row_count === "number" &&
    Number.isSafeInteger(body.row_count) &&
    body.row_count >= 0
      ? body.row_count
      : null
  const rowLimit =
    typeof body.row_limit === "number" &&
    Number.isSafeInteger(body.row_limit) &&
    body.row_limit > 0
      ? body.row_limit
      : null
  return {
    result,
    resultLabel: result
      ? (ORDER_EXPORT_AUDIT_RESULT_LABELS[result] ?? result)
      : "结果未记录",
    filters,
    digest,
    rowCount,
    rowLimit,
  }
}

export function orderExportAuditResultText(
  record: OrderExportAuditRecord,
): string {
  const summary = orderExportAuditSummary(record.request_body)
  const parts = [summary.resultLabel, `HTTP ${record.status_code}`]
  if (summary.rowCount !== null) parts.push(`记录 ${summary.rowCount} 条`)
  return parts.join(" · ")
}

function envelopeMessage(body: unknown): string | null {
  if (!isRecord(body)) return null
  for (const key of ["msg", "detail"] as const) {
    const value = body[key]
    if (typeof value === "string" && value.trim()) return value.trim()
  }
  return null
}

function fallbackErrorMessage(status: number): string {
  if (status === 401) return "登录已过期，请重新登录"
  if (status === 403) return "无本店订单导出审计权限"
  if (status === 503) return "订单导出审计暂不可用，请稍后重试"
  return `读取导出审计失败（HTTP ${status}），请稍后重试`
}

export type StoreOrderExportAuditSession = {
  token: string
  refresh: () => Promise<string>
  assertActive: () => void
}

function parseStoreEnvelope(
  response: Response,
  body: unknown,
): OrderExportAuditPage {
  const message = envelopeMessage(body)
  const payload = isRecord(body) ? body : null
  if (!response.ok || !payload || payload.code !== 0) {
    const status = response.ok
      ? payload && typeof payload.code === "number"
        ? payload.code
        : 502
      : response.status
    throw new OrderExportAuditError(
      message || fallbackErrorMessage(status),
      status,
    )
  }
  return parseOrderExportAuditPage(payload.data)
}

export async function requestStoreOrderExportAudit(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize: number,
  session: StoreOrderExportAuditSession,
  options: { signal?: AbortSignal } = {},
): Promise<OrderExportAuditPage> {
  const target = storeOrderExportAuditPath(filters, page, pageSize)
  const send = (token: string) =>
    fetch(target, {
      method: "GET",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/json",
      },
      credentials: "same-origin",
      cache: "no-store",
      signal: options.signal,
    })

  let response: Response
  try {
    response = await send(session.token)
    session.assertActive()
    if (response.status === 401) {
      const token = (await session.refresh()).trim()
      session.assertActive()
      response = await send(token)
      session.assertActive()
    }
  } catch (cause) {
    session.assertActive()
    if (
      cause instanceof OrderExportAuditError ||
      (cause instanceof Error &&
        ("code" in cause ||
          "status" in cause ||
          cause.name === "AbortError"))
    ) {
      throw cause
    }
    throw new OrderExportAuditError(
      "网络连接失败，请检查网络后重试",
      0,
      { cause },
    )
  }

  let body: unknown
  try {
    body = await response.json()
  } catch (cause) {
    session.assertActive()
    if (!response.ok) {
      throw new OrderExportAuditError(
        fallbackErrorMessage(response.status),
        response.status,
        { cause },
      )
    }
    throw new OrderExportAuditError(
      "导出审计响应格式异常，已停止展示，请重试。",
      502,
      { cause },
    )
  }
  session.assertActive()
  return parseStoreEnvelope(response, body)
}

export async function loadStoreOrderExportAudit(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize = ORDER_EXPORT_AUDIT_PAGE_SIZE,
  options: { signal?: AbortSignal } = {},
): Promise<OrderExportAuditPage> {
  const session = getSession("admin")
  const store = getStoreSlug()
  const user = session.user
  if (!session.token || !user) {
    throw new OrderExportAuditError("请先登录后台后查看导出审计", 401)
  }
  if (isAdminEntry() && !validStoreSlug(store)) {
    throw new OrderExportAuditError("请先使用所属门店的后台账号登录", 401)
  }
  const assertActive = () => {
    const current = getSession("admin")
    if (getStoreSlug() !== store || current.revision !== session.revision) {
      throw sessionChangedError()
    }
    if (
      !current.user ||
      current.user.id !== user.id ||
      !canReadStoreOrderExportAudit(current.user)
    ) {
      throw new OrderExportAuditError("无本店订单导出审计权限", 403)
    }
  }
  assertActive()
  return requestStoreOrderExportAudit(
    filters,
    page,
    pageSize,
    {
      token: session.token,
      refresh: async () => (await refreshSession("admin")).trim(),
      assertActive,
    },
    options,
  )
}

export async function loadPlatformOrderExportAudit(
  filters: OrderExportAuditFilters,
  page: number,
  pageSize = ORDER_EXPORT_AUDIT_PAGE_SIZE,
): Promise<OrderExportAuditPage> {
  const path = platformOrderExportAuditPath(filters, page, pageSize)
  const session = platformSession()
  if (!session) {
    throw new OrderExportAuditError("平台登录已失效，请重新登录", 401)
  }
  if (!canReadPlatformOrderExportAudit(session.profile)) {
    throw new OrderExportAuditError("无平台订单导出审计权限", 403)
  }
  const value = await platformRequest<unknown>(path)
  return parseOrderExportAuditPage(value)
}
