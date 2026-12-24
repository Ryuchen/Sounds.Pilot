import { useCallback, useEffect, useId, useRef, useState } from "react"
import {
  ArrowLeft,
  ChevronDown,
  LoaderCircle,
  Plus,
  RefreshCw,
  Save,
  Search,
  Send,
  Undo2,
  type LucideIcon,
} from "lucide-react"
import { getStoreSlug, useSession } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Input } from "@pilot/shared/ui/input"
import { Textarea } from "@pilot/shared/ui/textarea"
import { Confirm, Field, Notice, PageHeader, Panel, Status } from "@/components/provider-ui"
import { api, date, requestId, useViewGuard } from "@/lib/provider"
import {
  FEED_DRAFT_CREATE_PATH,
  FEED_DRAFT_TEXT_LIMIT,
  classifyFeedFailure,
  clearFeedRecovery,
  feedAccountCycle,
  feedDraftPath,
  feedFailureMessage,
  feedRecoveryKey,
  feedReviewCreatePath,
  feedReviewDetailPath,
  feedTextLength,
  matchesDraftContent,
  matchesReviewDraft,
  mergeFeedRecent,
  normalizeDraftText,
  parseDraftReceipt,
  parseFeedId,
  parseFeedReview,
  parseWithdrawReceipt,
  readFeedRecent,
  readFeedRecovery,
  readFeedRecord,
  removeFeedRecent,
  reviewIntentMatchesDraft,
  reviewOutcome,
  reviewSubmitButtonLabel,
  reviewSubmitState,
  writeFeedRecent,
  writeFeedRecovery,
  type FeedDraft,
  type FeedReadResult,
  type FeedReadTarget,
  type FeedReader,
  type FeedRecovery,
  type FeedReview,
  type FeedReviewIntent,
} from "@/lib/feed-drafts"

type FocusTarget = "textarea" | "draft" | "review" | "compose" | "queryDraft" | "queryReview"
type View = "draft" | "compose"
type BusyKey =
  | "" | "restore" | "create" | "review" | "verify-review"
  | "withdraw" | "query" | "refresh" | "review-load" | "recheck-withdraw"
type ReadMode = "restore" | "query" | "refresh" | "check" | "recheck-withdraw"
type ReadRequest = { target: FeedReadTarget; mode: ReadMode; success?: string; focus?: FocusTarget }
type Feedback = { tone: "info" | "success" | "warning" | "error"; text: string; retry?: ReadRequest }
const feedReader: FeedReader = {
  draft: (draftId) => api<unknown>(feedDraftPath(draftId)),
  review: (draftId, reviewId) => api<unknown>(feedReviewDetailPath(draftId, reviewId)),
}
function readTarget(draftId: number, reviewId?: number): FeedReadTarget {
  return reviewId === undefined ? { draftId } : { draftId, reviewId }
}
function busyKeyFor(mode: ReadMode): BusyKey {
  if (mode === "restore") return "restore"
  if (mode === "query") return "query"
  if (mode === "refresh") return "refresh"
  if (mode === "check") return "review-load"
  return "recheck-withdraw"
}

function matchingReview(review: FeedReview | null, draft: FeedDraft): FeedReview | null {
  return review && matchesReviewDraft(review, draft) ? review : null
}

function ActionIcon({ busy, icon: Icon }: { busy: boolean; icon: LucideIcon }) {
  return busy ? (
    <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />
  ) : (
    <Icon className="size-4" aria-hidden="true" />
  )
}

export function FeedDraftsPage() {
  const session = useSession("provider")
  const store = getStoreSlug()
  const accountId = session.user?.id === undefined ? "" : String(session.user.id)
  const cycle = feedAccountCycle(session.token)
  return (
    <FeedDraftsWorkspace
      key={`${store}:${accountId}:${cycle ?? "none"}:${session.sessionId}`}
      store={store}
      accountId={accountId}
      cycle={cycle}
    />
  )
}

function FeedDraftsWorkspace({
  store,
  accountId,
  cycle,
}: {
  store: string
  accountId: string
  cycle: number | undefined
}) {
  const guardView = useViewGuard()
  const recoveryKey = feedRecoveryKey(store, accountId, cycle)
  const [initialRecovery] = useState<FeedRecovery | null>(() =>
    readFeedRecovery(localStorage, recoveryKey),
  )
  const [recovery, setRecovery] = useState<FeedRecovery | null>(initialRecovery)
  const [recent, setRecent] = useState<FeedRecovery[]>(() => readFeedRecent(localStorage, recoveryKey))
  const [record, setRecord] = useState<{ draft: FeedDraft; review: FeedReview | null } | null>(null)
  const [view, setView] = useState<View>(initialRecovery ? "draft" : "compose")
  const [unresolvedReviewId, setUnresolvedReviewId] = useState<number | null>(null)
  const [text, setText] = useState("")
  const [pendingCreate, setPendingCreate] = useState<{ requestId: string; text: string } | null>(null)
  const [pendingReview, setPendingReview] = useState<FeedReviewIntent | null>(null)
  const [pendingWithdraw, setPendingWithdraw] = useState<number | null>(null)
  const [confirmWithdraw, setConfirmWithdraw] = useState(false)
  const [busy, setBusy] = useState<BusyKey>(initialRecovery ? "restore" : "")
  const busyRef = useRef(false)
  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const [queryDraftId, setQueryDraftId] = useState("")
  const [queryReviewId, setQueryReviewId] = useState("")
  const [focusRequest, setFocusRequest] = useState<{ target: FocusTarget; id: number } | null>(null)
  const counterId = useId()
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const composeHeadingRef = useRef<HTMLHeadingElement>(null)
  const draftHeadingRef = useRef<HTMLHeadingElement>(null)
  const reviewSectionRef = useRef<HTMLDivElement>(null)
  const queryDraftRef = useRef<HTMLInputElement>(null)
  const queryReviewRef = useRef<HTMLInputElement>(null)

  const draft = record?.draft ?? null
  const review = record?.review ?? null
  const outcome = reviewOutcome(review)
  const outcomeBadge = outcome.status === "PENDING_REVIEW" ? "PENDING" : outcome.status === "PUBLISHED" ? "APPROVED" : outcome.status
  const awaitingReview = pendingReview !== null || busy === "review"
  const awaitingWithdraw = draft !== null && pendingWithdraw === draft.id
  const statusValue = awaitingReview || awaitingWithdraw || !review ? "PENDING" : outcomeBadge
  const statusLabel = awaitingReview
    ? "提交待核对"
    : awaitingWithdraw
      ? "撤回待核对"
      : review
        ? outcome.label
        : "待核对"
  const storedReviewUnread =
    draft !== null &&
    recovery?.draftId === draft.id &&
    recovery.reviewId !== undefined &&
    (review === null || review.id !== recovery.reviewId || !matchesReviewDraft(review, draft))
  const reviewSubmit = reviewSubmitState(
    draft,
    review,
    pendingReview !== null || unresolvedReviewId !== null || storedReviewUnread,
  )
  const restoring = busy === "restore"
  const locked = busy !== "" || pendingCreate !== null || pendingReview !== null || pendingWithdraw !== null
  const canCompose = !restoring && view === "compose" && (recovery === null || record !== null)
  const actionLocked = busy !== "" || pendingCreate !== null
  const withdrawLocked = actionLocked || pendingWithdraw !== null

  function requestFocus(target: FocusTarget) {
    setFocusRequest((old) => ({ target, id: (old?.id ?? 0) + 1 }))
  }

  useEffect(() => {
    if (!focusRequest) return
    if (focusRequest.target === "textarea") textareaRef.current?.focus()
    else if (focusRequest.target === "draft") draftHeadingRef.current?.focus()
    else if (focusRequest.target === "review") reviewSectionRef.current?.focus()
    else if (focusRequest.target === "compose") composeHeadingRef.current?.focus()
    else if (focusRequest.target === "queryDraft") queryDraftRef.current?.focus()
    else queryReviewRef.current?.focus()
  }, [focusRequest])

  const persistRecovery = useCallback(
    (next: FeedRecovery | null) => {
      setRecovery(next)
      if (!recoveryKey) return next === null
      return next
        ? writeFeedRecovery(localStorage, recoveryKey, next)
        : clearFeedRecovery(localStorage, recoveryKey)
    },
    [recoveryKey],
  )
  const updateRecent = useCallback(
    (change: (current: FeedRecovery[]) => FeedRecovery[]) => {
      if (!recoveryKey) return true
      const next = change(readFeedRecent(localStorage, recoveryKey))
      const stored = writeFeedRecent(localStorage, recoveryKey, next)
      if (stored) setRecent(next)
      return stored
    },
    [recoveryKey],
  )
  const rememberVerified = useCallback(
    (entry: FeedRecovery) => {
      const recoveryStored = persistRecovery(entry)
      const recentStored = updateRecent((list) => mergeFeedRecent(list, entry))
      return recoveryStored && recentStored
    },
    [persistRecovery, updateRecent],
  )
  const forgetStoredDraft = useCallback(
    (draftId: number) => {
      const recoveryStored = recovery?.draftId === draftId ? persistRecovery(null) : true
      const recentStored = updateRecent((list) => removeFeedRecent(list, draftId))
      return recoveryStored && recentStored
    },
    [persistRecovery, recovery, updateRecent],
  )
  const preserveRecentForUnread = useCallback(
    (draftId: number, reviewId: number, keepReviewId: boolean) => {
      const existing = readFeedRecent(localStorage, recoveryKey).some((item) => item.draftId === draftId)
      if (keepReviewId) return updateRecent((list) => mergeFeedRecent(list, { draftId, reviewId }))
      if (existing) return true
      return updateRecent((list) => mergeFeedRecent(list, { draftId }))
    },
    [recoveryKey, updateRecent],
  )

  function setStoredFeedback(textValue: string, stored: boolean, tone: "success" | "warning" = "success") {
    setFeedback({
      tone: stored ? tone : "warning",
      text: stored ? textValue : `${textValue}本机恢复编号未能保留，请记录编号。`,
    })
  }

  function showVerified(verified: FeedDraft, verifiedReview: FeedReview | null): boolean {
    setRecord({ draft: verified, review: verifiedReview })
    setUnresolvedReviewId(null)
    return rememberVerified(
      verifiedReview ? { draftId: verified.id, reviewId: verifiedReview.id } : { draftId: verified.id },
    )
  }

  function knownReviewId(draftId: number): number | undefined {
    if (record?.draft.id === draftId) {
      if (unresolvedReviewId !== null) return unresolvedReviewId
      if (record.review && matchesReviewDraft(record.review, record.draft)) return record.review.id
    }
    if (recovery?.draftId === draftId && recovery.reviewId !== undefined) return recovery.reviewId
    return recent.find((item) => item.draftId === draftId)?.reviewId
  }

  function focusAfterRead(request: ReadRequest, fallback: FocusTarget) {
    const target =
      request.focus ?? (request.mode === "query" || request.mode === "check" ? fallback : undefined)
    if (target) requestFocus(target)
  }

  function dropMissingDraft(draftId: number, focus?: FocusTarget) {
    const wasCurrent = record?.draft.id === draftId || recovery?.draftId === draftId
    const cleared = forgetStoredDraft(draftId)
    if (wasCurrent) {
      setRecord(null)
      setUnresolvedReviewId(null)
      setView("compose")
    }
    setConfirmWithdraw(false)
    setPendingWithdraw((old) => (old === draftId ? null : old))
    setFeedback({
      tone: "warning",
      text: `草稿 #${draftId} 不存在或已撤回。${wasCurrent ? "已移除当前记录。" : ""}${cleared ? "" : "本机恢复记录未能清除，请记录编号核对。"}`,
    })
    requestFocus(focus ?? (wasCurrent ? "compose" : "queryDraft"))
  }

  function finishRecheck(extra = "", stored = true) {
    setPendingWithdraw(null)
    requestFocus("draft")
    setFeedback({
      tone: "warning",
      text: extra
        ? `草稿仍可见，撤回未生效；${extra}${stored ? "" : "本机恢复编号未能保留，请记录编号。"}`
        : "草稿仍可见，撤回未生效；可核对后重新撤回。",
    })
  }

  function applyReadResult(request: ReadRequest, result: FeedReadResult) {
    if (result.status === "not_found") {
      dropMissingDraft(request.target.draftId)
      return
    }
    if (result.status === "forbidden" || result.status === "error") {
      setFeedback({ tone: "error", text: result.message, retry: request })
      return
    }
    const loaded = result.draft
    const loadedReview = result.review
    const reviewIssue = result.reviewIssue
    const recheck = request.mode === "recheck-withdraw"
    setView("draft")
    if (loadedReview) {
      const stored = showVerified(loaded, loadedReview)
      if (recheck) return finishRecheck()
      if (request.success) setStoredFeedback(request.success, stored)
      focusAfterRead(request, "review")
      return
    }
    if (request.target.reviewId !== undefined && reviewIssue) {
      const retry: ReadRequest = recheck
        ? {
            target: readTarget(loaded.id, reviewIssue.reviewId),
            mode: "check",
            success: "已核对审核进度。",
          }
        : { ...request, target: readTarget(loaded.id, reviewIssue.reviewId) }
      if (reviewIssue.kind === "unread") {
        const keepReviewId =
          request.mode === "check" ||
          (recovery?.draftId === loaded.id && recovery.reviewId === reviewIssue.reviewId) ||
          recent.some((item) => item.draftId === loaded.id && item.reviewId === reviewIssue.reviewId)
        const recoveryStored = persistRecovery(
          keepReviewId
            ? { draftId: loaded.id, reviewId: reviewIssue.reviewId }
            : { draftId: loaded.id },
        )
        const recentStored = preserveRecentForUnread(loaded.id, reviewIssue.reviewId, keepReviewId)
        setRecord({ draft: loaded, review: null })
        setUnresolvedReviewId(reviewIssue.reviewId)
        const storageNote = recoveryStored && recentStored ? "" : "本机恢复编号未能保留，请记录编号。"
        setFeedback({
          tone: recheck ? "warning" : "error",
          text: `${recheck ? "草稿仍可见，撤回未生效；" : ""}${reviewIssue.message}${storageNote}`,
          retry,
        })
        if (recheck) {
          setPendingWithdraw(null)
          requestFocus("draft")
        }
        return
      }
      const stored = showVerified(loaded, null)
      if (recheck) return finishRecheck(reviewIssue.message, stored)
      setStoredFeedback(reviewIssue.message, stored, "warning")
      focusAfterRead(request, "draft")
      return
    }
    const stored = showVerified(loaded, null)
    if (recheck) return finishRecheck()
    if (request.success) setStoredFeedback(request.success, stored)
    focusAfterRead(request, "draft")
  }

  async function verifyRecord(request: ReadRequest) {
    if (busyRef.current) return
    if (busy === "restore" && request.mode !== "restore") return
    if (pendingCreate || pendingReview) return
    if (pendingWithdraw !== null && request.mode !== "recheck-withdraw") return
    const current = guardView()
    busyRef.current = true
    setBusy(busyKeyFor(request.mode))
    setFeedback(null)
    try {
      const result = await readFeedRecord(feedReader, request.target)
      if (!current()) return
      applyReadResult(request, result)
    } finally {
      busyRef.current = false
      if (current()) setBusy("")
    }
  }

  const initialRunRef = useRef(0)
  useEffect(() => {
    if (!initialRecovery) return
    const run = ++initialRunRef.current
    const current = guardView()
    busyRef.current = true
    void (async () => {
      try {
        const result = await readFeedRecord(feedReader, {
          draftId: initialRecovery.draftId,
          reviewId: initialRecovery.reviewId,
        })
        if (run !== initialRunRef.current || !current()) return
        applyReadResult(
          {
            target: readTarget(initialRecovery.draftId, initialRecovery.reviewId),
            mode: "restore",
          },
          result,
        )
      } finally {
        if (run === initialRunRef.current) {
          busyRef.current = false
          if (current()) setBusy("")
        }
      }
    })()
    return () => {
      initialRunRef.current += 1
    }
    // 首次恢复只随会话挂载读取一次。
    // eslint-disable-next-line react-hooks/exhaustive-deps -- applyReadResult 使用当前渲染状态，无需重启首次恢复
  }, [guardView, initialRecovery])

  async function runTask(key: BusyKey, task: (current: () => boolean) => Promise<void>) {
    if (busyRef.current) return
    const current = guardView()
    busyRef.current = true
    setBusy(key)
    try {
      await task(current)
    } finally {
      busyRef.current = false
      if (current()) setBusy("")
    }
  }

  async function saveDraft() {
    if (busyRef.current || busy !== "" || pendingReview !== null || pendingWithdraw !== null) return
    const existing = pendingCreate
    let intent: { requestId: string; text: string }
    if (existing) {
      if (text !== existing.text) {
        setFeedback({ tone: "error", text: "输入内容已变化，请保留原内容核对原保存请求。" })
        return
      }
      intent = existing
    } else {
      const checked = normalizeDraftText(text)
      if (!checked.ok) {
        setFeedback({ tone: "error", text: checked.message })
        requestFocus("textarea")
        return
      }
      intent = { requestId: requestId("feed-draft"), text: checked.text }
    }
    await runTask("create", async (current) => {
      setFeedback(null)
      if (!existing) setPendingCreate(intent)
      try {
        const rawReceipt = await api<unknown>(FEED_DRAFT_CREATE_PATH, {
          method: "POST",
          data: { text: intent.text, client_request_id: intent.requestId },
        })
        if (!current()) return
        const draftId = parseDraftReceipt(rawReceipt)
        if (draftId === null) {
          setFeedback({ tone: "warning", text: "保存回执异常，结果未确认；请核对原保存请求，勿新建草稿。" })
          return
        }
        const read = await readFeedRecord(feedReader, { draftId })
        if (!current()) return
        if (read.status !== "ok" || !matchesDraftContent(read.draft, draftId, intent.text)) {
          if (read.status === "ok") setPendingCreate(null)
          setFeedback({
            tone: read.status === "ok" ? "error" : "warning",
            text:
              read.status === "ok"
                ? `查回的草稿 #${draftId} 内容与本次提交不一致，未作为本次草稿；请核对草稿编号。`
                : `已收到草稿编号 #${draftId}，但读取草稿失败；请核对原保存请求。`,
          })
          return
        }
        const saved = read.draft
        setPendingCreate(null)
        setText("")
        setView("draft")
        setStoredFeedback(`草稿 #${saved.id} 已保存。`, showVerified(saved, null))
        requestFocus("draft")
      } catch (cause) {
        if (!current()) return
        const kind = classifyFeedFailure(cause)
        if (kind === "uncertain") {
          setFeedback({ tone: "warning", text: "保存结果未确认，已保留原内容和请求号；请核对原保存请求，勿新建草稿。" })
        } else {
          setPendingCreate(null)
          setFeedback({ tone: "error", text: feedFailureMessage(cause, "保存草稿失败，请重试。") })
        }
      }
    })
  }

  async function submitReview() {
    if (busyRef.current || busy !== "" || !draft || pendingCreate !== null || pendingWithdraw !== null) return
    const existing = pendingReview
    if (!existing && !reviewSubmit.allowed) return
    const intent: FeedReviewIntent = existing ?? {
      requestId: requestId("feed-review"),
      draftId: draft.id,
      draftVersion: draft.version,
      text: draft.text,
    }
    await runTask(existing ? "verify-review" : "review", async (current) => {
      setFeedback(null)
      try {
        const read = await readFeedRecord(feedReader, { draftId: intent.draftId })
        if (!current()) return
        if (read.status !== "ok") {
          if (read.status === "not_found") {
            setPendingReview(null)
            dropMissingDraft(intent.draftId, "compose")
            return
          }
          if (read.status === "error" && read.kind === "uncertain") {
            setPendingReview(intent)
            setFeedback({ tone: "warning", text: "草稿状态未确认，已保留原提交请求；请重试核对。" })
          } else {
            setPendingReview(null)
            setFeedback({ tone: "error", text: read.message })
          }
          return
        }
        const fresh = read.draft
        if (!reviewIntentMatchesDraft(intent, fresh)) {
          setPendingReview(null)
          const stored = showVerified(fresh, matchingReview(record?.review ?? null, fresh))
          setFeedback({
            tone: "warning",
            text: `${existing ? "草稿内容或版本已变化，无法再核对原提交请求；请核对最新草稿及审核记录。" : "草稿内容或版本已更新，请核对最新内容后再提交审核。"}${stored ? "" : "本机恢复编号未能更新，请记录编号核对。"}`,
          })
          requestFocus("draft")
          return
        }
        setRecord({ draft: fresh, review: matchingReview(record?.review ?? null, fresh) })
        const rawReceipt = await api<unknown>(feedReviewCreatePath(intent.draftId), {
          method: "POST",
          data: { draft_version: intent.draftVersion, client_request_id: intent.requestId },
        })
        if (!current()) return
        const receipt = parseFeedReview(rawReceipt)
        if (!receipt || !matchesReviewDraft(receipt, fresh)) {
          setPendingReview(intent)
          setFeedback({ tone: "warning", text: "提交审核回执异常，结果未确认，已保留原请求号；请核对原提交请求。" })
          return
        }
        setPendingReview(null)
        setRecord({ draft: fresh, review: null })
        const storedReceipt = rememberVerified({ draftId: fresh.id, reviewId: receipt.id })
        const verified = await readFeedRecord(feedReader, { draftId: fresh.id, reviewId: receipt.id })
        if (!current()) return
        applyReadResult(
          { target: { draftId: fresh.id, reviewId: receipt.id }, mode: "check", success: `审核申请 #${receipt.id} 已提交。` },
          verified,
        )
        if (!storedReceipt && (verified.status === "forbidden" || verified.status === "error")) {
          setFeedback({
            tone: "warning",
            text: `审核申请 #${receipt.id} 已提交，但本机恢复编号未能保留；${verified.message}`,
            retry: {
              target: { draftId: fresh.id, reviewId: receipt.id },
              mode: "check",
              success: `审核申请 #${receipt.id} 已提交。`,
            },
          })
        }
      } catch (cause) {
        if (!current()) return
        const kind = classifyFeedFailure(cause)
        if (kind === "uncertain") {
          setPendingReview(intent)
          setFeedback({ tone: "warning", text: "提交审核结果未确认，已保留原请求号；请先核对草稿再核对原提交请求。" })
        } else if (kind === "not_found") {
          setPendingReview(null)
          dropMissingDraft(intent.draftId, "compose")
        } else if (kind === "conflict") {
          setPendingReview(null)
          setFeedback({
            tone: "error",
            text: feedFailureMessage(cause, "草稿版本或请求编号冲突，请刷新后重试。"),
          })
          const after = await readFeedRecord(feedReader, { draftId: intent.draftId })
          if (!current()) return
          if (after.status === "ok") {
            const stored = showVerified(after.draft, matchingReview(record?.review ?? null, after.draft))
            if (!stored) {
              setFeedback({
                tone: "warning",
                text: `草稿 #${after.draft.id} 已更新，本机恢复编号未能保留，请记录编号核对。`,
              })
            }
          } else if (after.status === "not_found") dropMissingDraft(intent.draftId, "compose")
        } else {
          setPendingReview(null)
          setFeedback({ tone: "error", text: feedFailureMessage(cause, "提交审核失败，请核对后重试。") })
        }
      }
    })
  }

  async function withdrawDraft() {
    if (busyRef.current || busy !== "" || !draft || pendingCreate !== null || pendingReview !== null || pendingWithdraw !== null) return
    const target = draft
    await runTask("withdraw", async (current) => {
      setFeedback(null)
      try {
        const raw = await api<unknown>(feedDraftPath(target.id), { method: "DELETE" })
        if (!current()) return
        if (parseWithdrawReceipt(raw, target.id) === null) {
          setConfirmWithdraw(false)
          setPendingWithdraw(target.id)
          setFeedback({ tone: "warning", text: "撤回回执异常，结果未确认；请核对草稿当前状态，勿重复操作。" })
          return
        }
        setConfirmWithdraw(false)
        setPendingWithdraw(null)
        setRecord(null)
        setUnresolvedReviewId(null)
        setView("compose")
        const cleared = forgetStoredDraft(target.id)
        setFeedback({
          tone: cleared ? "success" : "warning",
          text: cleared
            ? `草稿 #${target.id} 已撤回。`
            : `草稿 #${target.id} 已撤回，但本机恢复编号未能清除，刷新后会重新核对。`,
        })
        requestFocus("compose")
      } catch (cause) {
        if (!current()) return
        setConfirmWithdraw(false)
        const kind = classifyFeedFailure(cause)
        if (kind === "uncertain") {
          setPendingWithdraw(target.id)
          setFeedback({ tone: "warning", text: "撤回结果未确认，请先核对草稿当前状态，再决定是否重新撤回。" })
          requestFocus("draft")
        } else if (kind === "not_found") {
          setPendingWithdraw(null)
          dropMissingDraft(target.id, "compose")
        } else {
          setFeedback({ tone: "error", text: feedFailureMessage(cause, "撤回草稿失败，请重试。") })
        }
      }
    })
  }

  function refreshCurrent() {
    if (draft) {
      const reviewId = knownReviewId(draft.id)
      void verifyRecord({
        target: readTarget(draft.id, reviewId),
        mode: "refresh",
        success: reviewId !== undefined ? "已核对草稿与审核记录。" : "已核对草稿。",
      })
    } else if (recovery) {
      void verifyRecord({
        target: readTarget(recovery.draftId, recovery.reviewId),
        mode: "restore",
      })
    }
  }

  function queryRecord() {
    const draftId = parseFeedId(queryDraftId.trim())
    if (draftId === null) {
      setFeedback({ tone: "error", text: "请输入有效的草稿编号。" })
      requestFocus("queryDraft")
      return
    }
    const trimmedReview = queryReviewId.trim()
    const providedReviewId = trimmedReview ? parseFeedId(trimmedReview) : null
    if (trimmedReview && providedReviewId === null) {
      setFeedback({ tone: "error", text: "请输入有效的审核申请编号。" })
      requestFocus("queryReview")
      return
    }
    const reviewId = providedReviewId ?? knownReviewId(draftId)
    void verifyRecord({
      target: readTarget(draftId, reviewId),
      mode: "query",
      success: reviewId !== undefined ? "已查回草稿与审核记录。" : "已查回草稿。",
    })
  }

  function openRecent(entry: FeedRecovery) {
    void verifyRecord({
      target: readTarget(entry.draftId, entry.reviewId),
      mode: "query",
      success: entry.reviewId !== undefined ? "已查回草稿与审核记录。" : "已查回草稿。",
    })
  }

  function recheckWithdraw() {
    if (!draft || pendingWithdraw !== draft.id) return
    void verifyRecord({
      target: readTarget(draft.id, knownReviewId(draft.id)),
      mode: "recheck-withdraw",
    })
  }

  const decisionId = review?.moderation?.decision_id
  const publicationId = review?.moderation?.publication_id
  const retryRequest = feedback?.retry
  const withdrawDescription = draft
    ? `撤回草稿 #${draft.id} 后，本人无法再按编号查回该草稿及关联审核记录；${outcome.status === "PUBLISHED" ? "老板端将不再显示这条已发布动态" : "若已发布，老板端将不再显示该动态"}。此处是本人撤回，不是门店审核下架记录。`
    : ""

  return (
    <div className="space-y-4">
      <PageHeader title="我的动态" description="保存本人草稿、提交门店审核并核对进度。" back="/mine">
        <Button
          variant="outline"
          size="icon"
          className="size-11 rounded-[8px]"
          aria-label="刷新动态草稿与审核记录"
          disabled={locked || view === "compose" || (!draft && !recovery)}
          onClick={refreshCurrent}
        >
          <ActionIcon busy={busy === "refresh" || busy === "restore"} icon={RefreshCw} />
        </Button>
      </PageHeader>
      {feedback && (
        <Notice
          error={feedback.tone === "error"}
          tone={feedback.tone === "success" ? "success" : feedback.tone === "warning" ? "warning" : "info"}
        >
          {feedback.text}
          {retryRequest && (
            <>
              {" "}
              <Button
                type="button"
                variant="link"
                className="h-auto p-0"
                disabled={busy !== ""}
                onClick={() => void verifyRecord(retryRequest)}
              >
                重试核对
              </Button>
            </>
          )}
        </Notice>
      )}
      {restoring && (
        <div role="status" className="flex items-center gap-2 rounded-[12px] border bg-card p-4 text-sm text-muted-foreground">
          <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />
          正在核对草稿…
        </div>
      )}
      {!restoring && view === "draft" && record && (
        <Panel className="gap-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <h2 ref={draftHeadingRef} tabIndex={-1} className="font-semibold outline-none">
              草稿 #{record.draft.id}
              <span className="ml-2 text-xs font-normal text-muted-foreground">
                v{record.draft.version} · {date(record.draft.submitted_at)}
              </span>
            </h2>
            <Status value={statusValue} label={statusLabel} />
          </div>
          <p className="rounded-[8px] border bg-muted/30 p-3 text-sm leading-6 break-words whitespace-pre-wrap">
            {record.draft.text}
          </p>
          {review && !awaitingReview && !awaitingWithdraw && (
            <div
              ref={reviewSectionRef}
              tabIndex={-1}
              className="space-y-1.5 rounded-[8px] bg-muted/40 p-3 text-sm outline-none"
            >
              <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                <span>审核申请 #{review.id}</span>
                <span>提交于 {date(review.submitted_at)}</span>
              </p>
              <p>{outcome.detail}</p>
              {outcome.reason && <p className="text-destructive">驳回原因：{outcome.reason}</p>}
              {(decisionId !== undefined || publicationId !== undefined) && (
                <p className="text-xs break-all text-muted-foreground">
                  {decisionId !== undefined && `审核决定 #${decisionId}`}
                  {decisionId !== undefined && publicationId !== undefined && " · "}
                  {publicationId !== undefined && `发布记录 #${publicationId}`}
                </p>
              )}
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2 border-t pt-3">
            {pendingReview ? (
              <Button type="button" className="h-11" disabled={actionLocked || pendingWithdraw !== null} onClick={() => void submitReview()}>
                <ActionIcon busy={busy === "verify-review"} icon={RefreshCw} />
                {busy === "verify-review" ? "核对中…" : "核对原提交请求"}
              </Button>
            ) : (
              <>
                {reviewSubmit.allowed && pendingWithdraw === null && (
                  <Button type="button" className="h-11" disabled={actionLocked} onClick={() => void submitReview()}>
                    <ActionIcon busy={busy === "review"} icon={Send} />
                    {busy === "review" ? "提交中…" : reviewSubmitButtonLabel(reviewSubmit)}
                  </Button>
                )}
                {review && (
                  <Button
                    type="button"
                    variant="outline"
                    className="h-11"
                    disabled={withdrawLocked}
                    onClick={() =>
                      void verifyRecord({
                        target: readTarget(record.draft.id, review.id),
                        mode: "check",
                        success: "已核对审核进度。",
                      })
                    }
                  >
                    <ActionIcon busy={busy === "review-load"} icon={RefreshCw} />
                    {busy === "review-load" ? "核对中…" : "核对进度"}
                  </Button>
                )}
                <Button type="button" variant="outline" className="h-11" disabled={locked} onClick={() => { setView("compose"); requestFocus("compose") }}>
                  <Plus className="size-4" aria-hidden="true" />
                  写新动态
                </Button>
                {pendingWithdraw === record.draft.id ? (
                  <Button type="button" variant="outline" className="h-11" disabled={busy !== ""} onClick={recheckWithdraw}>
                    <ActionIcon busy={busy === "recheck-withdraw"} icon={RefreshCw} />
                    {busy === "recheck-withdraw" ? "核对中…" : "核对草稿状态"}
                  </Button>
                ) : (
                  <Button type="button" variant="destructive" className="h-11" disabled={withdrawLocked} onClick={() => setConfirmWithdraw(true)}>
                    <Undo2 className="size-4" aria-hidden="true" />
                    撤回草稿
                  </Button>
                )}
              </>
            )}
          </div>
        </Panel>
      )}
      {canCompose && (
        <Panel className="gap-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0">
              <h2 ref={composeHeadingRef} tabIndex={-1} className="font-semibold outline-none">
                写新动态
              </h2>
              {draft && (
                <p className="mt-1 text-xs text-muted-foreground">
                  当前草稿 #{draft.id} 保留，保存新动态不会撤回它。
                </p>
              )}
            </div>
            {draft && (
              <Button type="button" variant="outline" className="h-11" disabled={locked} onClick={() => { setView("draft"); requestFocus("draft") }}>
                <ArrowLeft className="size-4" aria-hidden="true" />
                返回原稿
              </Button>
            )}
          </div>
          <form className="grid gap-3" onSubmit={(event) => { event.preventDefault(); void saveDraft() }}>
            <Field label="动态文字">
              <Textarea
                ref={textareaRef}
                rows={6}
                className="min-h-32"
                maxLength={FEED_DRAFT_TEXT_LIMIT}
                value={text}
                disabled={busy !== "" || pendingCreate !== null}
                aria-describedby={counterId}
                placeholder="输入想发布的动态文字"
                onChange={(event) => setText(event.target.value)}
              />
            </Field>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span id={counterId} className="text-xs text-muted-foreground">
                {feedTextLength(text)} / {FEED_DRAFT_TEXT_LIMIT} 字
              </span>
              <Button
                type="submit"
                className="h-11"
                disabled={
                  busy !== "" ||
                  pendingWithdraw !== null ||
                  pendingReview !== null ||
                  (!pendingCreate && (!text.trim() || feedTextLength(text) > FEED_DRAFT_TEXT_LIMIT))
                }
              >
                <ActionIcon busy={busy === "create"} icon={pendingCreate ? RefreshCw : Save} />
                {busy === "create" ? "保存中…" : pendingCreate ? "核对原保存请求" : "保存草稿"}
              </Button>
            </div>
            {pendingCreate && (
              <p className="text-xs break-all text-muted-foreground">
                请求号 {pendingCreate.requestId}；核对前请保持原内容。
              </p>
            )}
          </form>
          {recent.length > 0 && (
            <div className="space-y-2 border-t pt-3">
              <p className="text-xs text-muted-foreground">本机最近草稿</p>
              <div className="flex flex-wrap gap-2">
                {recent.map((item) => (
                  <Button key={item.draftId} type="button" variant="outline" className="h-11" disabled={locked} onClick={() => openRecent(item)}>
                    查回 #{item.draftId}
                  </Button>
                ))}
              </div>
            </div>
          )}
        </Panel>
      )}
      <details className="group overflow-hidden rounded-[12px] border bg-card">
        <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between gap-3 px-4 text-sm font-medium focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none [&::-webkit-details-marker]:hidden">
          <span>按编号查回</span>
          <ChevronDown
            className="size-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180"
            aria-hidden="true"
          />
        </summary>
        <form className="grid gap-3 border-t p-4 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end" onSubmit={(event) => { event.preventDefault(); queryRecord() }}>
          <Field label="草稿编号">
            <Input
              ref={queryDraftRef}
              className="h-11"
              inputMode="numeric"
              autoComplete="off"
              maxLength={19}
              value={queryDraftId}
              disabled={locked}
              placeholder="例如 12"
              onChange={(event) => setQueryDraftId(event.target.value)}
            />
          </Field>
          <Field label="审核申请编号（选填）">
            <Input
              ref={queryReviewRef}
              className="h-11"
              inputMode="numeric"
              autoComplete="off"
              maxLength={19}
              value={queryReviewId}
              disabled={locked}
              placeholder="例如 34"
              onChange={(event) => setQueryReviewId(event.target.value)}
            />
          </Field>
          <Button type="submit" variant="outline" className="h-11" disabled={locked || !queryDraftId.trim()}>
            <ActionIcon busy={busy === "query"} icon={Search} />
            {busy === "query" ? "查回中…" : "查回"}
          </Button>
        </form>
      </details>
      <Confirm
        open={confirmWithdraw && draft !== null}
        title={draft ? `撤回草稿 #${draft.id}` : "撤回草稿"}
        description={withdrawDescription}
        busy={busy === "withdraw"}
        onClose={() => setConfirmWithdraw(false)}
        onConfirm={() => void withdrawDraft()}
        label="确认撤回"
        confirmVariant="destructive"
      />
    </div>
  )
}
