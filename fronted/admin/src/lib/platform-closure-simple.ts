import type { PlatformRequestPath } from "@/lib/platform-session"

export type ClosureStateStatus = "NOT_STARTED" | "NOTICE_ACTIVE" | "SETTLEMENT_PENDING" | "WITHDRAWN" | "FINALIZED" | (string & {})

export type ClosureStateInfo = {
  status: ClosureStateStatus
  newActivityAllowed: boolean
  storeStatus: string
  finalizedAt: string | null
  reason: string | null
}

export type RefundRow = {
  caseId: string | null
  accountId: number
  businessCycle: number
  label: string
  status: string
  walletUnits: number | null
  principalUnits: number | null
  giftUnits: number | null
  refundFen: number | null
  paidFen: number | null
}

export type RefundPage = {
  list: RefundRow[]
  total: number
  hasMore: boolean
  principalSummary: { accountsReady: number; casesFrozen: number }
}

export type CardRefundRow = {
  cardId: number
  bossId: number
  bossLabel: string
  productName: string
  cardStatus: string
  principalHundredths: number
  refundFen: number
  status: string
  caseId: string | null
}

export type CardRefundPage = {
  list: CardRefundRow[]
  total: number
  hasMore: boolean
  summary: { cardsWithPrincipal: number; remainingPrincipalHundredths: number; remainingRefundFen: number }
}

export type ClosureChecklistItem = {
  code: string
  label: string
  count: number
  blockingCodes: string[]
}

export type ClosureChecklist = {
  status: string
  canFinalize: boolean
  totalBlockers: number
  items: ClosureChecklistItem[]
  noncash: {
    accountsWithGiftOrCompensation: number
    accountsWithPoints: number
    undisposedGrants: number
    pendingAccounts: number
  }
}

export type NonCashSummary = {
  accounts_cleared: number
  grants_written_off: number
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function intOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) ? value : null
}

function nonNegInt(value: unknown): number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : 0
}

function text(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback
}

export function parseClosureState(value: unknown): ClosureStateInfo {
  if (!record(value) || typeof value.status !== "string" || typeof value.new_activity_allowed !== "boolean" || typeof value.store_status !== "string") {
    throw new Error("停业状态响应格式异常，请刷新重试")
  }
  const notice = record(value.notice) ? value.notice : null
  return {
    status: value.status,
    newActivityAllowed: value.new_activity_allowed,
    storeStatus: value.store_status,
    finalizedAt: typeof value.finalized_at === "string" ? value.finalized_at : null,
    reason: notice ? text(notice.reason) : null,
  }
}

export function parseRefundPage(value: unknown): RefundPage {
  if (!record(value) || !Array.isArray(value.list)) throw new Error("本金退款列表格式异常")
  const list = value.list.map((raw): RefundRow => {
    if (!record(raw) || typeof raw.account_id !== "number") throw new Error("本金退款条目格式异常")
    return {
      caseId: typeof raw.case_id === "string" ? raw.case_id : null,
      accountId: raw.account_id,
      businessCycle: nonNegInt(raw.business_cycle),
      label: text(raw.account_label, `账号 #${raw.account_id}`),
      status: text(raw.status, "UNKNOWN"),
      walletUnits: intOrNull(raw.wallet_units),
      principalUnits: intOrNull(raw.principal_units),
      giftUnits: intOrNull(raw.gift_units),
      refundFen: intOrNull(raw.refund_fen),
      paidFen: intOrNull(raw.paid_fen),
    }
  })
  const summary = record(value.summary) && record(value.summary.counts) ? value.summary.counts : {}
  return {
    list,
    total: nonNegInt(value.total),
    hasMore: value.has_more === true,
    principalSummary: {
      accountsReady: nonNegInt(summary.READY_TO_PREPARE),
      casesFrozen: nonNegInt(summary.FROZEN),
    },
  }
}

export function parseCardRefundPage(value: unknown): CardRefundPage {
  if (!record(value) || !Array.isArray(value.list)) throw new Error("店存卡列表格式异常")
  const list = value.list.map((raw): CardRefundRow => {
    if (!record(raw) || typeof raw.card_id !== "number") throw new Error("店存卡条目格式异常")
    return {
      cardId: raw.card_id,
      bossId: nonNegInt(raw.boss_id),
      bossLabel: text(raw.boss_label, `老板 #${raw.boss_id}`),
      productName: text(raw.product_name, "店存卡"),
      cardStatus: text(raw.card_status, "UNKNOWN"),
      principalHundredths: nonNegInt(raw.principal_hundredths),
      refundFen: nonNegInt(raw.refund_fen),
      status: text(raw.status, "UNKNOWN"),
      caseId: typeof raw.case_id === "string" ? raw.case_id : null,
    }
  })
  const summary = record(value.summary) ? value.summary : {}
  return {
    list,
    total: nonNegInt(value.total),
    hasMore: value.has_more === true,
    summary: {
      cardsWithPrincipal: nonNegInt(summary.cards_with_principal),
      remainingPrincipalHundredths: nonNegInt(summary.remaining_principal_hundredths),
      remainingRefundFen: nonNegInt(summary.remaining_refund_fen),
    },
  }
}

export function parseClosureChecklist(value: unknown): ClosureChecklist {
  if (!record(value) || typeof value.can_finalize !== "boolean" || !Array.isArray(value.items)) {
    throw new Error("未结事项清单格式异常")
  }
  const items = value.items.map((raw): ClosureChecklistItem => {
    if (!record(raw)) throw new Error("未结事项条目格式异常")
    return {
      code: text(raw.code, "ITEM"),
      label: text(raw.label, "未结事项"),
      count: nonNegInt(raw.count),
      blockingCodes: Array.isArray(raw.blocking_codes) ? raw.blocking_codes.filter((c): c is string => typeof c === "string") : [],
    }
  })
  const nc = record(value.noncash) ? value.noncash : {}
  return {
    status: text(value.status, "UNKNOWN"),
    canFinalize: value.can_finalize,
    totalBlockers: nonNegInt(value.total_blockers),
    items,
    noncash: {
      accountsWithGiftOrCompensation: nonNegInt(nc.accounts_with_gift_or_compensation),
      accountsWithPoints: nonNegInt(nc.accounts_with_points),
      undisposedGrants: nonNegInt(nc.undisposed_grants),
      pendingAccounts: nonNegInt(nc.pending_accounts),
    },
  }
}

export const CLOSURE_REASON_CATEGORIES = ["OPERATOR_REQUEST", "LICENSE_TERMINATION", "PLATFORM_DIRECTED", "OTHER"] as const

export const closureReasonLabels: Record<(typeof CLOSURE_REASON_CATEGORIES)[number], string> = {
  OPERATOR_REQUEST: "经营主体申请",
  LICENSE_TERMINATION: "授权终止",
  PLATFORM_DIRECTED: "平台要求",
  OTHER: "其他",
}

export function closureStatusLabel(status: string): string {
  switch (status) {
    case "NOT_STARTED": return "未发起停业"
    case "NOTICE_ACTIVE": return "停业公示中（已停新单）"
    case "SETTLEMENT_PENDING": return "停业结清中"
    case "WITHDRAWN": return "已撤销停业"
    case "FINALIZED": return "已完成停业结清"
    default: return `状态待核（${status}）`
  }
}

export function refundStatusLabel(status: string): string {
  switch (status) {
    case "READY_TO_PREPARE": return "待登记退款"
    case "FROZEN": return "退款冻结中"
    case "PAID":
    case "TAIL_SETTLED": return "已登记退款"
    case "RELEASED": return "已撤销（曾解冻）"
    case "CLOSED_REFUNDED": return "已退卡结案"
    case "READY_TO_REFUND": return "待退卡"
    case "REVIEW_REQUIRED": return "需核对来源"
    default: return status
  }
}

export function canStartClosure(info: ClosureStateInfo | null, canManage: boolean): boolean {
  return !!info && canManage && info.storeStatus === "ACTIVE" && info.status === "NOT_STARTED"
}

export function canWithdrawClosure(info: ClosureStateInfo | null, canManage: boolean): boolean {
  return !!info && canManage && info.storeStatus === "ACTIVE" && (info.status === "NOTICE_ACTIVE" || info.status === "SETTLEMENT_PENDING")
}

export function buildStartClosureBody(reasonCategory: string, reason: string, noticeDays: number, clientRequestId: string) {
  return { reason_category: reasonCategory, reason: reason.trim(), client_request_id: clientRequestId, notice_days: noticeDays }
}

export function buildConfirmRefundBody(
  accountId: number,
  externalReference: string,
  clientRequestId: string,
  amountFen?: number | null,
  businessCycle?: number,
) {
  const body: Record<string, unknown> = { account_id: accountId, client_request_id: clientRequestId }
  if (externalReference.trim()) body.external_reference = externalReference.trim()
  if (amountFen !== undefined && amountFen !== null) body.amount_fen = amountFen
  if (businessCycle !== undefined) body.business_cycle = businessCycle
  return body
}

export function buildConfirmCardBody(cardId: number, externalReference: string, clientRequestId: string, amountFen?: number | null) {
  const body: Record<string, unknown> = { card_id: cardId, external_reference: externalReference.trim(), client_request_id: clientRequestId }
  if (amountFen !== undefined && amountFen !== null) body.amount_fen = amountFen
  return body
}

export function isUncertainClosureWriteError(cause: unknown): boolean {
  const status = (cause as { status?: unknown } | null)?.status
  return typeof status !== "number" || status === 0 || status === 408 || status >= 500
}

export function closureWriteErrorMessage(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "操作未完成，请核对状态后重试"
}

export type PendingClosureWrite = {
  label: string
  path: PlatformRequestPath
  body: Record<string, unknown>
}


export function parseStoredPendingRetry(raw: string | null): PendingClosureWrite | null {
  if (!raw) return null
  try {
    const value: unknown = JSON.parse(raw)
    if (!record(value) || typeof value.label !== "string" || typeof value.path !== "string") return null
    if (!value.path.startsWith("store-management/") || !record(value.body)) return null
    if (typeof value.body.client_request_id !== "string" || !value.body.client_request_id) return null
    return { label: value.label, path: value.path as PendingClosureWrite["path"], body: value.body }
  } catch {
    return null
  }
}
