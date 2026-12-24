export const FEED_DRAFT_TEXT_LIMIT = 2000
export const FEED_RECENT_LIMIT = 5

export const FEED_DRAFT_CREATE_PATH = "/club/provider-feed/drafts/"

export const feedDraftPath = (draftId: number) =>
  `${FEED_DRAFT_CREATE_PATH}${draftId}/`

export const feedReviewCreatePath = (draftId: number) =>
  `${feedDraftPath(draftId)}review-requests/`

export const feedReviewDetailPath = (draftId: number, reviewId: number) =>
  `${feedReviewCreatePath(draftId)}${reviewId}/`

export type FeedDraft = {
  id: number
  text: string
  submitted_at: string
  version: number
}

export type FeedReviewModeration = {
  status?: string
  reason?: string
  decision_id?: number
  publication_id?: number
}

export type FeedReview = {
  id: number
  draft_id: number
  draft_version: number
  status?: string
  submitted_at: string
  moderation?: FeedReviewModeration
}

export type FeedRecovery = {
  draftId: number
  reviewId?: number
}

export type FeedReadTarget = {
  draftId: number
  reviewId?: number
}

export type FeedReader = {
  draft: (draftId: number) => Promise<unknown>
  review: (draftId: number, reviewId: number) => Promise<unknown>
}

export type FeedReviewIssueKind = "missing" | "mismatch" | "unread"

export type FeedReadResult =
  | { status: "not_found"; draftId: number }
  | { status: "forbidden"; message: string }
  | { status: "error"; kind: FeedFailureKind; message: string }
  | {
      status: "ok"
      draft: FeedDraft
      review: FeedReview | null
      reviewIssue?: {
        kind: FeedReviewIssueKind
        reviewId: number
        message: string
      }
    }

export type FeedReviewIntent = {
  requestId: string
  draftId: number
  draftVersion: number
  text: string
}

export type FeedStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

export type FeedFailureKind =
  | "uncertain"
  | "conflict"
  | "not_found"
  | "forbidden"
  | "invalid"
  | "rejected"

export type FeedReviewOutcome = {
  status: "PENDING_REVIEW" | "APPROVED" | "REJECTED" | "PUBLISHED" | "UNKNOWN"
  label: string
  detail: string
  reason: string
}

export type FeedReviewSubmitState = {
  allowed: boolean
  label: string
  helper: string
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function positiveId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

export function feedTextLength(value: string): number {
  return Array.from(value).length
}

export function normalizeDraftText(
  value: string,
): { ok: true; text: string } | { ok: false; message: string } {
  const text = value.trim()
  if (!text) return { ok: false, message: "请输入动态文字。" }
  if (feedTextLength(text) > FEED_DRAFT_TEXT_LIMIT)
    return { ok: false, message: `动态文字最多 ${FEED_DRAFT_TEXT_LIMIT} 字。` }
  return { ok: true, text }
}

export function parseFeedId(value: string): number | null {
  if (!/^[1-9]\d{0,18}$/.test(value)) return null
  const id = Number(value)
  return Number.isSafeInteger(id) ? id : null
}

export function feedAccountCycle(token: string): number | undefined {
  try {
    const encoded = token.split(".")[1] ?? ""
    if (!encoded) return undefined
    const base64 = encoded.replace(/-/g, "+").replace(/_/g, "/").replace(/=+$/, "")
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=")
    const payload: unknown = JSON.parse(atob(padded))
    if (!record(payload)) return undefined
    const cycle = payload.business_cycle
    return positiveId(cycle) ? cycle : undefined
  } catch {
    return undefined
  }
}

export function feedRecoveryKey(
  store: string,
  accountId: string | number,
  cycle: number | undefined,
): string | null {
  const account = String(accountId).trim()
  if (
    !/^[a-z][a-z0-9-]{0,47}$/.test(store) ||
    !account ||
    account.length > 64 ||
    !/^[A-Za-z0-9_-]+$/.test(account) ||
    cycle === undefined ||
    !Number.isSafeInteger(cycle) ||
    cycle <= 0
  )
    return null
  return `pilot:store:${store}:pilot:provider:feed-drafts:${encodeURIComponent(account)}:${cycle}`
}

export function feedRecentKey(recoveryKey: string | null): string | null {
  return recoveryKey ? `${recoveryKey}:recent` : null
}

export function parseFeedDraft(value: unknown): FeedDraft | null {
  if (!record(value)) return null
  const { id, text, submitted_at: submittedAt, version } = value
  if (
    !positiveId(id) ||
    typeof text !== "string" ||
    typeof submittedAt !== "string" ||
    !positiveId(version)
  )
    return null
  return { id, text, submitted_at: submittedAt, version }
}

export function parseFeedReview(value: unknown): FeedReview | null {
  if (!record(value)) return null
  const {
    id,
    draft_id: draftId,
    draft_version: draftVersion,
    submitted_at: submittedAt,
    status,
  } = value
  if (
    !positiveId(id) ||
    !positiveId(draftId) ||
    !positiveId(draftVersion) ||
    typeof submittedAt !== "string" ||
    (status !== undefined && typeof status !== "string")
  )
    return null
  const review: FeedReview = {
    id,
    draft_id: draftId,
    draft_version: draftVersion,
    submitted_at: submittedAt,
  }
  if (typeof status === "string") review.status = status
  if (value.moderation !== undefined) {
    if (!record(value.moderation)) return null
    const moderation = value.moderation
    const moderationStatus = moderation.status
    const moderationReason = moderation.reason
    const decisionId = moderation.decision_id
    const publicationId = moderation.publication_id
    if (moderationStatus !== undefined && typeof moderationStatus !== "string")
      return null
    if (moderationReason !== undefined && typeof moderationReason !== "string")
      return null
    if (decisionId !== undefined && !positiveId(decisionId))
      return null
    if (publicationId !== undefined && !positiveId(publicationId))
      return null
    const parsed: FeedReviewModeration = {}
    if (typeof moderationStatus === "string") parsed.status = moderationStatus
    if (typeof moderationReason === "string") parsed.reason = moderationReason
    if (positiveId(decisionId)) parsed.decision_id = decisionId
    if (positiveId(publicationId)) parsed.publication_id = publicationId
    review.moderation = parsed
  }
  return review
}

export function parseDraftReceipt(value: unknown): number | null {
  if (!record(value)) return null
  const id = value.id
  return positiveId(id) ? id : null
}

export function parseWithdrawReceipt(
  value: unknown,
  draftId: number,
): string | null {
  if (!record(value) || value.id !== draftId) return null
  const withdrawnAt = value.withdrawn_at
  return typeof withdrawnAt === "string" ? withdrawnAt : null
}

function parseFeedRecoveryValue(value: unknown): FeedRecovery | null {
  if (!record(value)) return null
  if (Object.keys(value).some((key) => key !== "draftId" && key !== "reviewId"))
    return null
  const draftId = value.draftId
  if (!positiveId(draftId)) return null
  const recovery: FeedRecovery = { draftId }
  const reviewId = value.reviewId
  if (reviewId !== undefined) {
    if (!positiveId(reviewId)) return null
    recovery.reviewId = reviewId
  }
  return recovery
}

export function parseFeedRecovery(raw: string | null): FeedRecovery | null {
  if (!raw) return null
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    return null
  }
  return parseFeedRecoveryValue(value)
}

export function normalizeFeedRecent(
  entries: readonly FeedRecovery[],
): FeedRecovery[] {
  const result: FeedRecovery[] = []
  for (const entry of entries) {
    if (!record(entry)) continue
    const draftId = entry.draftId
    const reviewId = entry.reviewId
    if (!positiveId(draftId)) continue
    if (reviewId !== undefined && !positiveId(reviewId)) continue
    if (result.some((item) => item.draftId === draftId)) continue
    result.push(reviewId === undefined ? { draftId } : { draftId, reviewId })
    if (result.length === FEED_RECENT_LIMIT) break
  }
  return result
}

export function parseFeedRecent(raw: string | null): FeedRecovery[] {
  if (!raw) return []
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    return []
  }
  if (!Array.isArray(value)) return []
  const entries: FeedRecovery[] = []
  for (const item of value) {
    const parsed = parseFeedRecoveryValue(item)
    if (!parsed) return []
    entries.push(parsed)
  }
  return normalizeFeedRecent(entries)
}

export function mergeFeedRecent(
  current: readonly FeedRecovery[],
  entry: FeedRecovery,
): FeedRecovery[] {
  if (!record(entry) || !positiveId(entry.draftId)) return normalizeFeedRecent(current)
  const parsed =
    entry.reviewId === undefined
      ? { draftId: entry.draftId }
      : positiveId(entry.reviewId)
        ? { draftId: entry.draftId, reviewId: entry.reviewId }
        : null
  if (!parsed) return normalizeFeedRecent(current)
  return normalizeFeedRecent([
    parsed,
    ...current.filter((item) => item.draftId !== parsed.draftId),
  ])
}

export function removeFeedRecent(
  current: readonly FeedRecovery[],
  draftId: number,
): FeedRecovery[] {
  return normalizeFeedRecent(
    current.filter((item) => item.draftId !== draftId),
  )
}

export function readFeedRecovery(
  storage: FeedStorage,
  key: string | null,
): FeedRecovery | null {
  if (!key) return null
  try {
    return parseFeedRecovery(storage.getItem(key))
  } catch {
    return null
  }
}

export function readFeedRecent(
  storage: FeedStorage,
  key: string | null,
): FeedRecovery[] {
  const recentKey = feedRecentKey(key)
  if (!recentKey) return []
  try {
    return parseFeedRecent(storage.getItem(recentKey))
  } catch {
    return []
  }
}

export function writeFeedRecent(
  storage: FeedStorage,
  key: string | null,
  entries: readonly FeedRecovery[],
): boolean {
  const recentKey = feedRecentKey(key)
  if (!recentKey) return false
  try {
    storage.setItem(recentKey, JSON.stringify(normalizeFeedRecent(entries)))
    return true
  } catch {
    return false
  }
}

export function writeFeedRecovery(
  storage: FeedStorage,
  key: string | null,
  value: FeedRecovery,
): boolean {
  if (!key || !positiveId(value.draftId)) return false
  if (value.reviewId !== undefined && !positiveId(value.reviewId)) return false
  try {
    const payload: FeedRecovery = { draftId: value.draftId }
    if (value.reviewId !== undefined) payload.reviewId = value.reviewId
    storage.setItem(key, JSON.stringify(payload))
    return true
  } catch {
    return false
  }
}

export function clearFeedRecovery(
  storage: FeedStorage,
  key: string | null,
): boolean {
  if (!key) return true
  try {
    storage.removeItem(key)
    return true
  } catch {
    return false
  }
}

export function classifyFeedFailure(cause: unknown): FeedFailureKind {
  const status =
    record(cause) && typeof cause.status === "number" ? cause.status : undefined
  const code =
    record(cause) && typeof cause.code === "number" ? cause.code : undefined
  if (
    status === undefined ||
    status <= 0 ||
    status === 408 ||
    status === 429 ||
    status >= 500 ||
    (status >= 200 && status < 300) ||
    (code !== undefined && (code <= 0 || code === 408 || code === 429 || code >= 500))
  )
    return "uncertain"
  if (status === 409) return "conflict"
  if (status === 404) return "not_found"
  if (status === 401 || status === 403) return "forbidden"
  if (status === 400 || status === 422) return "invalid"
  return "rejected"
}

export function feedFailureMessage(cause: unknown, fallback: string): string {
  if (cause instanceof Error && cause.message.trim()) return cause.message
  if (record(cause) && typeof cause.message === "string" && cause.message.trim())
    return cause.message
  return fallback
}

export function matchesDraftContent(
  draft: FeedDraft,
  expectedId: number,
  expectedText: string,
): boolean {
  return draft.id === expectedId && draft.text === expectedText
}

export function matchesReviewDraft(review: FeedReview, draft: FeedDraft): boolean {
  return review.draft_id === draft.id && review.draft_version === draft.version
}

export async function readFeedRecord(
  reader: FeedReader,
  target: FeedReadTarget,
): Promise<FeedReadResult> {
  let rawDraft: unknown
  try {
    rawDraft = await reader.draft(target.draftId)
  } catch (cause) {
    const kind = classifyFeedFailure(cause)
    if (kind === "not_found")
      return { status: "not_found", draftId: target.draftId }
    if (kind === "forbidden")
      return {
        status: "forbidden",
        message: feedFailureMessage(
          cause,
          "无权查看该草稿，请核对当前账号。",
        ),
      }
    return {
      status: "error",
      kind,
      message: feedFailureMessage(cause, "草稿读取失败，请重试核对。"),
    }
  }
  const draft = parseFeedDraft(rawDraft)
  if (!draft || draft.id !== target.draftId)
    return {
      status: "error",
      kind: "uncertain",
      message: "草稿回执异常，请重试核对。",
    }
  if (target.reviewId === undefined)
    return { status: "ok", draft, review: null }
  const reviewId = target.reviewId
  let rawReview: unknown
  try {
    rawReview = await reader.review(draft.id, reviewId)
  } catch (cause) {
    const kind = classifyFeedFailure(cause)
    if (kind === "not_found")
      return {
        status: "ok",
        draft,
        review: null,
        reviewIssue: {
          kind: "missing",
          reviewId,
          message: `审核记录 #${reviewId} 不存在或已失效。`,
        },
      }
    return {
      status: "ok",
      draft,
      review: null,
      reviewIssue: {
        kind: "unread",
        reviewId,
        message:
          kind === "forbidden"
            ? feedFailureMessage(
                cause,
                "无权查看该审核记录，请核对当前账号。",
              )
            : feedFailureMessage(cause, "审核进度读取失败，请重试核对。"),
      },
    }
  }
  const review = parseFeedReview(rawReview)
  if (!review)
    return {
      status: "ok",
      draft,
      review: null,
      reviewIssue: {
        kind: "unread",
        reviewId,
        message: "审核记录回执异常，请重试核对。",
      },
    }
  if (review.id !== reviewId || !matchesReviewDraft(review, draft))
    return {
      status: "ok",
      draft,
      review: null,
      reviewIssue: {
        kind: "mismatch",
        reviewId,
        message: `审核记录 #${reviewId} 与当前草稿不一致。`,
      },
    }
  return { status: "ok", draft, review }
}

export function reviewIntentMatchesDraft(
  intent: FeedReviewIntent,
  draft: FeedDraft,
): boolean {
  return (
    intent.draftId === draft.id &&
    intent.draftVersion === draft.version &&
    intent.text === draft.text
  )
}

export function reviewOutcome(review: FeedReview | null): FeedReviewOutcome {
  if (!review)
    return {
      status: "PENDING_REVIEW",
      label: "待核对",
      detail: "未查到审核记录；如已提交，请核对审核进度。",
      reason: "",
    }
  const moderation = review.moderation
  const status = moderation?.status
  const reason =
    typeof moderation?.reason === "string" ? moderation.reason.trim() : ""
  if (!status || status === "PENDING_REVIEW")
    return {
      status: "PENDING_REVIEW",
      label: "待审核",
      detail: "申请已提交，等待门店审核。",
      reason: "",
    }
  if (status === "APPROVED")
    return {
      status: "APPROVED",
      label: "审核通过",
      detail: "审核通过，当前未公开。",
      reason: "",
    }
  if (status === "REJECTED")
    return {
      status: "REJECTED",
      label: "已驳回",
      detail: "审核未通过，可按当前草稿版本重新提交审核。",
      reason,
    }
  if (status === "PUBLISHED")
    return {
      status: "PUBLISHED",
      label: "已发布",
      detail: "门店已按本次审核结果发布。",
      reason: "",
    }
  return {
    status: "UNKNOWN",
    label: "状态待核对",
    detail: "审核结果状态未识别，请刷新进度核对。",
    reason,
  }
}

export function reviewSubmitState(
  draft: FeedDraft | null,
  review: FeedReview | null,
  unresolved: boolean,
): FeedReviewSubmitState {
  if (!draft) return { allowed: false, label: "送审核", helper: "" }
  if (unresolved)
    return {
      allowed: false,
      label: "送审核",
      helper: "原审核记录尚未核对，请先重试核对，勿重复送审。",
    }
  if (review && !matchesReviewDraft(review, draft))
    return {
      allowed: false,
      label: "送审核",
      helper: "审核记录与当前草稿版本不一致，请先核对进度。",
    }
  if (!review)
    return {
      allowed: true,
      label: "送审核",
      helper: "草稿不会自动公开，提交审核后以门店审核结果为准。",
    }
  const outcome = reviewOutcome(review)
  if (outcome.status === "REJECTED")
    return {
      allowed: true,
      label: "重新送审核",
      helper: "本次申请已驳回，可按当前草稿版本重新提交审核。",
    }
  if (outcome.status === "PENDING_REVIEW")
    return {
      allowed: false,
      label: "送审核",
      helper: "当前版本待审核，可核对进度。",
    }
  if (outcome.status === "APPROVED")
    return {
      allowed: false,
      label: "送审核",
      helper: "当前版本审核通过，当前未公开。",
    }
  if (outcome.status === "PUBLISHED")
    return {
      allowed: false,
      label: "送审核",
      helper: "当前版本已发布。",
    }
  return {
    allowed: false,
    label: "送审核",
    helper: "审核状态待核对，请先刷新进度。",
  }
}

export function reviewSubmitButtonLabel(state: FeedReviewSubmitState): string {
  return state.allowed && state.label === "重新送审核"
    ? "重新提交审核"
    : "提交审核"
}
