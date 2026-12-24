import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { ApiError, getStoreSlug } from "@pilot/shared"
import { errorMessage, requestId } from "@/api/request"
import { readProviderFeed, writeProviderFeed, type FeedGrant, type FeedReceipt, type FeedRow } from "@/api/provider-feed"
import { Feedback, MutationDialog } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { useAdminAuth, type AdminProfile } from "@/lib/auth"

const queues = [
  ["review-requests", "动态审核"],
  ["publications", "已发布动态"],
  ["evaluations", "评价审核"],
] as const
type Queue = typeof queues[number][0]
type GrantQueue = "grants" | "evaluation-grants"
type FeedPage = { list: FeedRow[]; next_before_id: number | null }
type FeedActionResult = FeedReceipt & Partial<FeedGrant> & { review_id?: number; evaluation_id?: number }
type ModerationTarget = {
  kind: "moderation"
  queue: Queue
  category: string
  id: number
  versionLabel: string
  version: number
  body?: string
  publicationId?: number
  approvalId?: number
}
type GrantTarget = {
  kind: "grant"
  queue: GrantQueue
  category: string
  accountId: number
  accountNo: string
  version: number
  isActive: boolean
}
type Action = {
  kind: "review" | "publish" | "withdraw" | "grant" | "revoke"
  label: string
  path: string
  fields: Record<string, number>
  needsReason?: boolean
  destructive?: boolean
  target: ModerationTarget | GrantTarget
}
type Intent = { action: Action; payload: Record<string, string | number> }
type WriteFailure =
  | { kind: "denied"; status: number; message: string }
  | { kind: "rejected"; status: number; message: string }
  | { kind: "unknown"; message: string }

const queueLabels: Record<Queue, string> = {
  "review-requests": "动态审核",
  publications: "已发布动态",
  evaluations: "评价审核",
}
const grantQueues: Array<[GrantQueue, string]> = [
  ["grants", "动态审核、发布和下架"],
  ["evaluation-grants", "评价审核和下架"],
]
const grantQueueLabels: Record<GrantQueue, string> = {
  grants: "动态审核、发布和下架",
  "evaluation-grants": "评价审核和下架",
}
const states: Record<string, string> = {
  PENDING_REVIEW: "待审核", APPROVED: "已通过", REJECTED: "已驳回", PUBLISHED: "已发布", TAKEN_DOWN: "已下架",
}
const standardWriteNetworkMessage = "网络中断，操作结果尚未确认，请保留原请求并核对结果"

export function ProviderFeedModeration() {
  const { sessionId, profile } = useAdminAuth()
  return <FeedWorkspace key={`${getStoreSlug()}:${sessionId}:${String(profile?.id ?? "")}`} />
}

function FeedWorkspace() {
  const { profile } = useAdminAuth()
  const [queue, setQueue] = useState<Queue>("review-requests")
  const [page, setPage] = useState<FeedPage>()
  const [row, setRow] = useState<FeedRow>()
  const [error, setError] = useState("")
  const [listLoading, setListLoading] = useState(false)
  const [detailError, setDetailError] = useState("")
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailRetry, setDetailRetry] = useState<FeedRow>()
  const [action, setAction] = useState<Action>()
  const [actionBlocked, setActionBlocked] = useState(false)
  const [reason, setReason] = useState("")
  const [receipt, setReceipt] = useState<{ id: string; label: string; summary: string; result: FeedActionResult }>()
  const [accountId, setAccountId] = useState("")
  const [grant, setGrant] = useState<FeedGrant>()
  const [grantTarget, setGrantTarget] = useState<{ queue: GrantQueue; accountId: number }>()
  const [grantError, setGrantError] = useState("")
  const [grantLoading, setGrantLoading] = useState(false)
  const [grantQueue, setGrantQueue] = useState<GrantQueue>("grants")
  const [intent, setIntent] = useState<Intent | null>(null)
  const [writeUnknown, setWriteUnknown] = useState(false)
  const lookup = useRef<AbortController | null>(null)
  const pending = useRef<AbortController | null>(null)
  const detail = useRef<AbortController | null>(null)
  const pageBeforeId = useRef<number | undefined>(undefined)
  const queueRef = useRef<Queue>("review-requests")
  const grantQueueRef = useRef<GrantQueue>("grants")
  const accountIdRef = useRef("")
  const grantSeq = useRef(0)
  const alive = useRef(true)
  // 原请求一旦按本条动作生成就不随 re-render 变化；重试沿用同一 client_request_id。
  const submitted = intent?.action === action ? intent : null
  const parsedAccountId = parseStaffAccountId(accountId)
  const currentGrant = grant && grantTarget && grantTarget.queue === grantQueue &&
    grantTarget.accountId === parsedAccountId && grant.account_id === parsedAccountId ? grant : undefined
  const showGrantManagement = canOpenGrantManagement(profile)
  const rowBody = row?.text ?? row?.content
  const rowActions = row ? availableActions(queue, row) : []
  const pendingNotice = intent && !action ? intent : null
  const canVerifyPending = intent
    ? intent.action.target.kind === "grant"
      ? matchesCurrentGrantTarget(intent.action.target)
      : queueRef.current === intent.action.target.queue
    : false

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
      pending.current?.abort()
      detail.current?.abort()
      lookup.current?.abort()
    }
  }, [])

  const load = useCallback(async (targetQueue: Queue, beforeId?: number) => {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    if (!alive.current) return false
    setListLoading(true)
    setError("")
    setDetailError("")
    setDetailRetry(undefined)
    setRow(undefined)
    try {
      const result = await readProviderFeed<FeedPage>(targetQueue, controller.signal, beforeId)
      if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return false
      pageBeforeId.current = beforeId
      setPage(result)
      return true
    } catch (cause) {
      if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return false
      if (cause instanceof ApiError && cause.status === 403) {
        detail.current?.abort()
        lookup.current?.abort()
        setDetailLoading(false)
        setPage(undefined)
        setRow(undefined)
        setAction(undefined)
        setActionBlocked(false)
        setIntent(null)
        setWriteUnknown(false)
        setGrant(undefined)
        setGrantTarget(undefined)
        setError(`无权限读取审核记录（403）：${errorMessage(cause)}`)
      } else {
        setError(errorMessage(cause))
      }
      return false
    } finally {
      if (pending.current === controller && alive.current) setListLoading(false)
    }
  }, [])

  useEffect(() => {
    // 切换队列或窗口重新获得焦点时向服务端读取审核队列，加载态属于外部读取的开始阶段，渲染期无法得知。
    // eslint-disable-next-line react-hooks/set-state-in-effect -- 外部系统同步：发起审核队列读取时进入加载态，无渲染期替代写法
    void load(queue)
    function verifyAccess() {
      const controller = pending.current
      if (!controller || controller.signal.aborted) return
      const targetQueue = queueRef.current
      void readProviderFeed<FeedPage>(targetQueue, controller.signal).catch(cause => {
        if (!alive.current || controller.signal.aborted || pending.current !== controller) return
        if (cause instanceof ApiError && cause.status === 403) {
          controller.abort()
          if (pending.current === controller) pending.current = null
          detail.current?.abort()
          lookup.current?.abort()
          setListLoading(false)
          setDetailLoading(false)
          setPage(undefined)
          setRow(undefined)
          setAction(undefined)
          setActionBlocked(false)
          setIntent(null)
          setWriteUnknown(false)
          setGrant(undefined)
          setGrantTarget(undefined)
          setError(`无权限读取审核记录（403）：${errorMessage(cause)}`)
        } else {
          setError(errorMessage(cause))
        }
      })
    }
    window.addEventListener("focus", verifyAccess)
    return () => {
      pending.current?.abort()
      pending.current = null
      window.removeEventListener("focus", verifyAccess)
    }
  }, [load, queue])

  async function openRow(item: FeedRow) {
    const targetQueue = queue
    detail.current?.abort()
    const controller = new AbortController()
    detail.current = controller
    setDetailError("")
    setDetailRetry(undefined)
    setRow(undefined)
    setDetailLoading(true)
    setAction(undefined)
    setActionBlocked(false)
    try {
      let selected: FeedRow
      if (targetQueue === "publications") {
        let reviewDetail: FeedRow | undefined
        if (item.review_id !== undefined) {
          try {
            reviewDetail = await readProviderFeed<FeedRow>(`review-requests/${item.review_id}`, controller.signal)
          } catch (cause) {
            if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return
            if (!(cause instanceof ApiError && cause.status === 404)) throw cause
          }
        }
        if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return
        selected = {
          ...(reviewDetail ?? {}),
          ...item,
          text: reviewDetail?.text ?? item.text,
          content: reviewDetail?.content ?? item.content,
          publication: reviewDetail?.publication && reviewDetail.publication.id === item.id ? reviewDetail.publication : item.publication,
        }
      } else {
        selected = await readProviderFeed<FeedRow>(`${targetQueue}/${item.id}`, controller.signal)
        if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return
      }
      setRow(selected)
    } catch (cause) {
      if (!alive.current || controller.signal.aborted || queueRef.current !== targetQueue) return
      if (cause instanceof ApiError && cause.status === 403) {
        pending.current?.abort()
        lookup.current?.abort()
        setPage(undefined)
        setRow(undefined)
        setAction(undefined)
        setActionBlocked(false)
        setIntent(null)
        setWriteUnknown(false)
        setGrant(undefined)
        setGrantTarget(undefined)
        setError(`无权限读取审核记录（403）：${errorMessage(cause)}`)
      } else {
        setDetailError(errorMessage(cause))
        setDetailRetry(item)
      }
    } finally {
      if (detail.current === controller) {
        detail.current = null
        if (alive.current) setDetailLoading(false)
      }
    }
  }

  async function readGrant() {
    if (!alive.current) return
    const targetQueue = grantQueueRef.current
    const targetId = parseStaffAccountId(accountIdRef.current)
    lookup.current?.abort()
    grantSeq.current += 1
    const seq = grantSeq.current
    setGrant(undefined)
    setGrantTarget(undefined)
    setGrantError("")
    if (targetId === null) {
      lookup.current = null
      setGrantLoading(false)
      setGrantError("请输入有效的正整数员工 ID。")
      return
    }
    const controller = new AbortController()
    lookup.current = controller
    setGrantLoading(true)
    try {
      const result = await readProviderFeed<FeedGrant | null>(`${targetQueue}/${targetId}`, controller.signal)
      if (!alive.current || controller.signal.aborted || seq !== grantSeq.current ||
          grantQueueRef.current !== targetQueue || parseStaffAccountId(accountIdRef.current) !== targetId) return
      if (!isValidFeedGrant(result, targetId)) {
        setGrantError("读取结果与当前员工账号不一致，请重新核对。")
        return
      }
      setGrant(result)
      setGrantTarget({ queue: targetQueue, accountId: targetId })
    } catch (cause) {
      if (!alive.current || controller.signal.aborted || seq !== grantSeq.current) return
      if (cause instanceof ApiError && cause.status === 403) {
        setGrantError(`无权限核对员工授权（403）：${errorMessage(cause)}`)
      } else {
        setGrantError(errorMessage(cause))
      }
    } finally {
      if (lookup.current === controller) {
        lookup.current = null
        if (alive.current) setGrantLoading(false)
      }
    }
  }

  function resetGrantRead() {
    lookup.current?.abort()
    lookup.current = null
    grantSeq.current += 1
    setGrantLoading(false)
    setGrant(undefined)
    setGrantTarget(undefined)
    setGrantError("")
    if (action?.target.kind === "grant") {
      setAction(undefined)
      setActionBlocked(false)
    }
  }

  function changeGrantQueue(next: GrantQueue) {
    if (next === grantQueueRef.current) return
    grantQueueRef.current = next
    setGrantQueue(next)
    resetGrantRead()
  }

  function changeAccountId(value: string) {
    accountIdRef.current = value
    setAccountId(value)
    resetGrantRead()
  }

  function switchQueue(next: Queue) {
    if (next === queueRef.current) return
    pending.current?.abort()
    pending.current = null
    detail.current?.abort()
    detail.current = null
    setDetailLoading(false)
    queueRef.current = next
    pageBeforeId.current = undefined
    setQueue(next)
    setPage(undefined)
    setRow(undefined)
    setError("")
    setDetailError("")
    setDetailRetry(undefined)
    setAction(undefined)
    setActionBlocked(false)
    setIntent(null)
    setWriteUnknown(false)
    setReason("")
  }

  function begin(next: Action) {
    if (intent) return
    setReason("")
    setActionBlocked(false)
    setIntent(null)
    setWriteUnknown(false)
    setAction(next)
  }

  function beginGrantAction(nextGrant: FeedGrant) {
    if (intent || grantLoading) return
    const targetQueue = grantQueueRef.current
    const targetId = parseStaffAccountId(accountIdRef.current)
    if (targetId === null || !grantTarget || grantTarget.queue !== targetQueue || grantTarget.accountId !== targetId ||
        !isValidFeedGrant(nextGrant, targetId) || nextGrant.account_id !== targetId || grantQueue !== targetQueue) {
      setGrant(undefined)
      setGrantTarget(undefined)
      setGrantError("授权读取已过期，请重新核对。")
      return
    }
    setReason("")
    setActionBlocked(false)
    setIntent(null)
    setWriteUnknown(false)
    setAction({
      kind: nextGrant.is_active ? "revoke" : "grant",
      label: nextGrant.is_active ? "撤销授权" : "授予权限",
      path: `${targetQueue}/${nextGrant.account_id}/${nextGrant.is_active ? "revoke" : "grant"}`,
      fields: { expected_version: nextGrant.version },
      destructive: nextGrant.is_active,
      target: {
        kind: "grant",
        queue: targetQueue,
        category: grantQueueLabels[targetQueue],
        accountId: nextGrant.account_id,
        accountNo: nextGrant.account_no,
        version: nextGrant.version,
        isActive: nextGrant.is_active,
      },
    })
  }

  function retryIntent() {
    if (!intent) return
    setReason(typeof intent.payload.reason === "string" ? intent.payload.reason : "")
    setActionBlocked(false)
    setWriteUnknown(false)
    setAction(intent.action)
  }

  function matchesCurrentGrantTarget(target: GrantTarget) {
    return grantQueueRef.current === target.queue && parseStaffAccountId(accountIdRef.current) === target.accountId
  }

  function verifyPending() {
    if (!intent) return
    const target = intent.action.target
    if (target.kind === "grant") {
      if (!matchesCurrentGrantTarget(target)) return
      setAction(undefined)
      setActionBlocked(false)
      void readGrant()
      return
    }
    if (queueRef.current !== target.queue) return
    setAction(undefined)
    setActionBlocked(false)
    if (row && row.id === target.id) void openRow(row)
    else void load(target.queue, pageBeforeId.current)
  }

  return <section aria-labelledby="provider-feed-moderation-title" className="space-y-4">
    <header className="flex flex-wrap items-center justify-between gap-3 border-b pb-3">
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <h2 id="provider-feed-moderation-title" className="text-base font-semibold">陪玩动态</h2>
        <div className="flex rounded-lg border bg-muted/50 p-1" role="group" aria-label="审核队列">
          {queues.map(([key, label]) => <Button key={key} type="button" size="sm" variant={queue === key ? "secondary" : "ghost"}
            className="h-8 px-3 text-xs" aria-pressed={queue === key} onClick={() => switchQueue(key)}>{label}</Button>)}
        </div>
      </div>
      <div className="flex items-center gap-2">
        {profile?.permissions?.includes("audit:view") && <Button asChild variant="outline" size="sm">
          <Link to="/audit-logs">查操作审计</Link>
        </Button>}
        <Button type="button" variant="outline" size="sm" disabled={listLoading}
          onClick={() => void load(queue, pageBeforeId.current)}>{listLoading ? "刷新中…" : "刷新"}</Button>
      </div>
    </header>
    <Feedback message={error} retry={() => void load(queue, pageBeforeId.current)} />
    {pendingNotice && <section role="alert" className="space-y-2 rounded-lg border border-warning/40 bg-warning/5 p-3 text-sm">
      <p className="font-medium">操作结果未知，原请求编号已保留</p>
      <p className="break-all font-mono text-xs">{String(pendingNotice.payload.client_request_id)}</p>
      <p className="text-xs text-muted-foreground">{actionSummary(pendingNotice.action)}</p>
      <p className="text-xs text-muted-foreground">请先核对原记录；若实际状态已生效但缺少原请求的完整回执，按原号重试可取回原回执，只发送原内容与原编号。</p>
      <div className="flex flex-wrap gap-2">
        <Button type="button" variant="outline" size="sm" disabled={!canVerifyPending} onClick={verifyPending}>核对原记录</Button>
        <Button type="button" variant="outline" size="sm" onClick={retryIntent}>按原号重试</Button>
      </div>
    </section>}
    {!page && listLoading && !error && <p role="status" className="text-sm text-muted-foreground">正在读取本店记录…</p>}
    {page && <section aria-label={`${queueLabels[queue]}列表`} className="space-y-2">
      <div className="overflow-x-auto rounded-lg border bg-card" aria-busy={listLoading || undefined}>
        <table className="w-full min-w-[560px] text-left text-sm">
          <caption className="sr-only">{queueLabels[queue]}队列</caption>
          <thead className="border-b bg-muted/40 text-xs text-muted-foreground">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">编号</th>
              <th scope="col" className="px-3 py-2 font-medium">版本</th>
              <th scope="col" className="px-3 py-2 font-medium">正文</th>
              <th scope="col" data-table-action className="px-3 py-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody>
            {page.list.length === 0 && <tr>
              <td colSpan={4} className="px-3 py-6 text-center text-sm text-muted-foreground">本页暂无{queueLabels[queue]}记录</td>
            </tr>}
            {page.list.map(item => {
              const version = queue === "review-requests" ? item.draft_version : item.published_version
              const text = item.text ?? item.content
              return <tr key={item.id} className="border-b last:border-0">
                <td className="px-3 py-2 align-top font-mono text-xs">#{item.id}</td>
                <td className="px-3 py-2 align-top whitespace-nowrap text-xs text-muted-foreground">
                  {version === undefined ? "版本未读取" : `${queue === "review-requests" ? "稿件版本" : "发布版本"} ${version}`}
                </td>
                <td className="max-w-[420px] px-3 py-2 align-top">
                  {text ? <p className="truncate">{text}</p> : <span className="text-xs text-muted-foreground">正文未读取</span>}
                </td>
                <td data-table-action className="px-3 py-2 align-top text-right">
                  <div className="admin-table-actions">
                    <Button type="button" size="sm" variant="outline" actionTone="read" disabled={detailLoading}
                      aria-label={`核对${queueLabels[queue]} #${item.id}`} onClick={() => void openRow(item)}>核对</Button>
                  </div>
                </td>
              </tr>
            })}
          </tbody>
        </table>
      </div>
      {page.next_before_id !== null && <Button type="button" variant="outline" size="sm" disabled={listLoading}
        onClick={() => void load(queue, page.next_before_id ?? undefined)}>下一页</Button>}
    </section>}
    {detailLoading && !row && <p role="status" className="text-sm text-muted-foreground">正在读取记录详情…</p>}
    <Feedback message={detailError} retry={detailRetry ? () => void openRow(detailRetry) : undefined} />
    {row && <section aria-label={`${queueLabels[queue]} #${row.id}`} className="space-y-3 rounded-lg border p-4">
      <h3 className="text-sm font-medium">
        {queueLabels[queue]} #{row.id} · {versionText(queue === "review-requests" ? "稿件版本" : "发布版本", queue === "review-requests" ? row.draft_version : row.published_version)}
      </h3>
      {row.review_id !== undefined && <p className="text-sm">原审核申请 #{row.review_id}</p>}
      {queue === "evaluations" && row.publication_id !== undefined && <p className="text-sm">所属动态 #{row.publication_id}</p>}
      {queue !== "evaluations" && row.publication_id !== undefined && !row.publication &&
        <p className="text-sm">原发布 #{row.publication_id}</p>}
      {rowBody ? <p className="whitespace-pre-wrap break-words text-sm">{rowBody}</p>
        : <p className="text-sm text-muted-foreground">正文未读取</p>}
      {(row.publication || queue === "publications") && <section aria-label="原发布审核凭证" className="space-y-1">
        <p className="text-sm font-medium">原发布审核凭证</p>
        {row.publication && <p className="text-sm">原发布 #{row.publication.id} · {states[row.publication.status] ?? row.publication.status}</p>}
        <ReceiptDetails result={{ published_version: row.published_version, ...(row.publication?.approval ?? row.approval) }} />
        {!(row.publication?.approval ?? row.approval) && <p className="text-sm text-muted-foreground">原审核凭证无法核验</p>}
      </section>}
      {queue === "review-requests" && row.moderation && <section aria-label="当前审核裁决" className="space-y-1">
        <p className="text-sm font-medium">当前审核裁决</p>
        <ReceiptDetails result={row.moderation} />
      </section>}
      {queue === "evaluations" && <ReceiptDetails result={row} />}
      <div className="flex flex-wrap gap-2">
        {rowActions.map(next => <Button key={next.path} type="button" size="sm" variant="outline"
          actionTone={actionButtonTone(next)} disabled={!!intent} onClick={() => begin(next)}>{next.label}</Button>)}
        {rowActions.length === 0 && <p className="text-sm text-muted-foreground">当前记录暂无可执行操作。</p>}
      </div>
    </section>}
    {receipt && <section role="status" aria-label="操作回执" className="space-y-2 rounded-lg border p-3 text-sm">
      <p className="font-medium">操作回执（成功）· {receipt.label}</p>
      <p>{receipt.summary}</p>
      <p>请求编号 <span className="break-all font-mono text-xs">{receipt.id}</span></p>
      <ReceiptDetails result={receipt.result} />
    </section>}
    {showGrantManagement && <details className="space-y-3 border-t pt-3">
      <summary className="w-fit cursor-pointer text-sm font-medium">管理员工授权</summary>
      <form id="provider-feed-grant-form" className="flex flex-wrap items-end gap-3"
        onSubmit={event => { event.preventDefault(); void readGrant() }}>
        <label className="space-y-1 text-sm" htmlFor="provider-feed-grant-queue">授权类别
          <select id="provider-feed-grant-queue" className="block h-10 rounded-md border bg-background px-3 text-sm"
            value={grantQueue} onChange={event => {
              const next = parseGrantQueue(event.target.value)
              if (next) changeGrantQueue(next)
            }}>
            {grantQueues.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </label>
        <label className="space-y-1 text-sm" htmlFor="provider-feed-grant-account">员工 ID
          <Input id="provider-feed-grant-account" required inputMode="numeric" pattern="[1-9][0-9]*" maxLength={19}
            value={accountId} aria-invalid={accountId.length > 0 && parsedAccountId === null ? true : undefined}
            aria-describedby={accountId.length > 0 && parsedAccountId === null ? "provider-feed-grant-account-error" : undefined}
            onChange={event => changeAccountId(event.target.value)} />
        </label>
        <Button type="submit" variant="outline" size="sm" disabled={parsedAccountId === null || grantLoading}>
          {grantLoading ? "核对中…" : "核对授权"}
        </Button>
      </form>
      {accountId.length > 0 && parsedAccountId === null && <p id="provider-feed-grant-account-error" role="alert"
        className="text-xs text-destructive">请输入有效的正整数员工 ID。</p>}
      <Feedback message={grantError} retry={parsedAccountId !== null ? () => void readGrant() : undefined} />
      {currentGrant && grantTarget && <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border px-3 py-2 text-sm">
        <p className="min-w-0 break-words">
          <span className="font-medium">{grantQueueLabels[grantTarget.queue]}</span>
          · 员工 {currentGrant.account_no}（ID {currentGrant.account_id}）
          · {currentGrant.is_active ? "已授权" : "未授权"}
          · 授权版本 {currentGrant.version}
        </p>
        <Button type="button" size="sm" variant="outline" actionTone={currentGrant.is_active ? "reject" : "approve"}
          disabled={!!intent || grantLoading} onClick={() => beginGrantAction(currentGrant)}>
          {currentGrant.is_active ? "撤销授权" : "授予权限"}
        </Button>
      </div>}
    </details>}
    {action && <MutationDialog title={action.label} description={actionDescription(action)}
      onClose={() => { setAction(undefined); setActionBlocked(false) }}
      submitText={submitted ? "按原号重试" : action.label}
      submitVariant={action.destructive ? "destructive" : "default"}
      disabled={!!action.needsReason && !reason.trim() && !submitted}
      readOnly={actionBlocked}
      onSubmit={async () => {
        if (!action) return
        const target = action.target
        const payload: Record<string, string | number> = submitted?.payload ?? {
          ...action.fields, ...(action.needsReason ? { reason: reason.trim() } : {}),
          client_request_id: requestId("feed"),
        }
        if (!submitted) {
          if (target.kind === "grant") {
            const current = parseStaffAccountId(accountIdRef.current)
            if (grantQueueRef.current !== target.queue || current !== target.accountId ||
                !grant || !grantTarget || grantTarget.queue !== target.queue || grantTarget.accountId !== target.accountId ||
                !isValidFeedGrant(grant, target.accountId) || grant.version !== target.version ||
                grant.is_active !== target.isActive || grant.account_no !== target.accountNo) {
              throw new Error("授权读取已过期或对象已变化，请关闭后重新核对。")
            }
          }
          setIntent({ action, payload })
        }
        const originalId = String(payload.client_request_id)
        setWriteUnknown(false)
        try {
          const result = await writeProviderFeed<FeedActionResult>(action.path, payload)
          if (!alive.current) return
          setIntent(null)
          setWriteUnknown(false)
          setAction(undefined)
          setActionBlocked(false)
          setReason("")
          setError("")
          setReceipt({ id: originalId, label: action.label, summary: actionSummary(action), result })
          if (target.kind === "grant") {
            if (matchesCurrentGrantTarget(target)) {
              const refreshed = grantFromResult(result, target)
              if (refreshed) {
                setGrant(refreshed)
                setGrantTarget({ queue: target.queue, accountId: target.accountId })
              } else {
                void readGrant()
              }
            }
          } else if (queueRef.current === target.queue) {
            void load(target.queue, pageBeforeId.current)
          }
        } catch (cause) {
          if (!alive.current) return
          const failure = classifyWriteFailure(cause)
          if (failure.kind === "unknown") {
            setWriteUnknown(true)
            const reason = failure.message === standardWriteNetworkMessage
              ? "网络中断，操作结果尚未确认"
              : failure.message
            const prefix = failure.message === standardWriteNetworkMessage ? "" : "操作结果未知："
            throw new Error(
              `${prefix}${reason}。原请求编号 ${originalId} 已保留。请核对记录后按原号重试，只发送原内容与原编号。`,
              { cause },
            )
          }
          setIntent(null)
          setWriteUnknown(false)
          setActionBlocked(true)
          if (failure.kind === "denied") {
            pending.current?.abort()
            detail.current?.abort()
            lookup.current?.abort()
            setPage(undefined)
            setRow(undefined)
            setDetailLoading(false)
            setGrant(undefined)
            setGrantTarget(undefined)
            setError(failure.message)
          } else if (target.kind === "grant") {
            setGrant(undefined)
            setGrantTarget(undefined)
          } else if (failure.status === 409 || failure.status === 404) {
            setRow(undefined)
          }
          throw new Error(failure.message, { cause })
        }
      }}>
      <ActionDetails action={action} />
      {submitted && <div className="space-y-2">
        {!writeUnknown && <p role="status" className="rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-xs">
          原请求编号 <span className="break-all font-mono">{String(submitted.payload.client_request_id)}</span> 已保留；按原号重试只发送原内容与原编号。
        </p>}
        <Button type="button" variant="outline" size="sm" disabled={!canVerifyPending} onClick={verifyPending}>核对原记录</Button>
      </div>}
      {action.needsReason && <label className="block space-y-1 text-sm">原因
        <Input maxLength={300} value={reason} readOnly={!!submitted || actionBlocked}
          onChange={event => setReason(event.target.value)} />
      </label>}
    </MutationDialog>}
  </section>
}

function parseGrantQueue(value: string): GrantQueue | null {
  return value === "grants" || value === "evaluation-grants" ? value : null
}

function parseStaffAccountId(raw: string): number | null {
  if (!/^[1-9]\d{0,18}$/.test(raw)) return null
  const value = Number(raw)
  return Number.isSafeInteger(value) && value > 0 ? value : null
}

function isPositiveId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

function isValidFeedGrant(value: FeedGrant | null | undefined, targetId: number): value is FeedGrant {
  return !!value && typeof value === "object" &&
    value.account_id === targetId &&
    typeof value.account_no === "string" && value.account_no.length > 0 &&
    typeof value.version === "number" && Number.isSafeInteger(value.version) && value.version >= 0 &&
    typeof value.is_active === "boolean"
}

function canOpenGrantManagement(profile: AdminProfile | null | undefined): boolean {
  if (!profile || !Array.isArray(profile.roles)) return true
  if (profile.roles.some(role => !role || typeof role.code !== "string")) return true
  return profile.roles.some(role => role.code === "super_admin")
}

function classifyWriteFailure(cause: unknown): WriteFailure {
  const message = errorMessage(cause)
  if (cause instanceof ApiError) {
    if (cause.status === 403) return { kind: "denied", status: 403, message: `无权限执行该操作（403）：${message}` }
    if (cause.status >= 400 && cause.status < 500) {
      return { kind: "rejected", status: cause.status, message: `操作未执行（${cause.status}）：${message}` }
    }
  }
  return { kind: "unknown", message }
}

function grantFromResult(result: FeedActionResult, target: GrantTarget): FeedGrant | null {
  const { account_id, account_no, version, is_active } = result
  if (account_id !== target.accountId || typeof account_no !== "string" || !account_no ||
      typeof version !== "number" || !Number.isSafeInteger(version) || version < 0 ||
      typeof is_active !== "boolean") return null
  return { account_id, account_no, version, is_active }
}

function actionSummary(action: Action): string {
  const target = action.target
  if (target.kind === "grant") {
    return `${target.category} · 员工 ${target.accountNo}（ID ${target.accountId}）· 版本 ${target.version}`
  }
  return `${target.category} #${target.id} · ${target.versionLabel} ${target.version}`
}

function actionDescription(action: Action): string {
  const target = action.target
  if (target.kind === "grant") {
    return target.isActive
      ? "撤销后该员工将失去该类别权限；请核对以下信息后确认。"
      : "授予后该员工可执行该类别操作；请核对以下信息后确认。"
  }
  if (action.kind === "publish") return "发布与审核分开记录；发布后将按审核凭证对外展示，请核对以下信息后确认。"
  if (action.kind === "withdraw") {
    return `下架后${target.queue === "publications" ? "动态前台不再展示" : "该评价不再展示"}，请核对以下信息并填写原因。`
  }
  if (action.destructive) {
    return `${target.queue === "evaluations" ? "驳回后该评价不会展示" : "驳回后不会发布"}，请核对以下信息并填写原因。`
  }
  if (action.kind === "review" && target.queue === "evaluations") {
    return "审核通过后，有权查看原动态的本店老板立即可以看到该评价，无需单独发布；请核对以下信息后确认。"
  }
  return "审核通过后仍需单独发布；请核对以下信息后确认。"
}

function actionButtonTone(action: Action): "approve" | "reject" | "read" {
  if (action.destructive) return "reject"
  if (action.kind === "review" || action.kind === "publish" || action.kind === "grant") return "approve"
  return "read"
}

function versionText(label: string, value: number | undefined): string {
  return value === undefined ? "版本未读取" : `${label} ${value}`
}

function availableActions(queue: Queue, row: FeedRow): Action[] {
  const path = `${queue}/${row.id}`
  const body = row.text ?? row.content
  const decision = row.moderation
  if (queue === "publications" && row.published_version !== undefined) {
    return [{
      kind: "withdraw", label: "下架动态", path: `${path}/withdraw`,
      fields: { published_version: row.published_version }, needsReason: true, destructive: true,
      target: {
        kind: "moderation", queue, category: queueLabels[queue], id: row.id,
        versionLabel: "发布版本", version: row.published_version, body,
      },
    }]
  }
  if (queue === "review-requests" && row.draft_version !== undefined) {
    const fields = { draft_version: row.draft_version }
    const publication = row.publication
    const decisionId = decision && isPositiveId(decision.decision_id) ? decision.decision_id : undefined
    const approvalUnused = publication === null ||
      (publication?.status === "TAKEN_DOWN" && publication.approval_id !== decisionId)
    const target: ModerationTarget = {
      kind: "moderation", queue, category: queueLabels[queue], id: row.id,
      versionLabel: "稿件版本", version: row.draft_version, body,
    }
    if (decision?.status === "APPROVED" && decisionId !== undefined && approvalUnused) {
      return [{
        kind: "publish", label: "发布动态", path: `${path}/publish`,
        fields: { ...fields, approval_id: decisionId },
        target: { ...target, approvalId: decisionId },
      }]
    }
    if (decision?.status === "PENDING_REVIEW") return reviewActions(path, fields, target)
  }
  if (queue === "evaluations" && row.published_version !== undefined) {
    const fields = { published_version: row.published_version }
    const target: ModerationTarget = {
      kind: "moderation", queue, category: queueLabels[queue], id: row.id,
      versionLabel: "发布版本", version: row.published_version, body: row.content ?? row.text,
      publicationId: row.publication_id,
    }
    if (row.status === "PENDING_REVIEW") return reviewActions(path, fields, target)
    const approvalId = isPositiveId(row.approval_id) ? row.approval_id : undefined
    if (row.status === "APPROVED" && approvalId !== undefined) {
      return [{
        kind: "withdraw", label: "下架评价", path: `${path}/withdraw`,
        fields: { ...fields, approval_id: approvalId }, needsReason: true, destructive: true,
        target: { ...target, approvalId },
      }]
    }
  }
  return []
}

function reviewActions(path: string, fields: Record<string, number>, target: ModerationTarget): Action[] {
  return [
    { kind: "review", label: "审核通过", path: `${path}/approve`, fields, target },
    { kind: "review", label: "驳回", path: `${path}/reject`, fields, needsReason: true, destructive: true, target },
  ]
}

function ActionDetails({ action }: { action: Action }) {
  const target = action.target
  if (target.kind === "grant") {
    return <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 rounded-md border p-3 text-sm">
      <dt className="text-muted-foreground">授权类别</dt><dd>{target.category}</dd>
      <dt className="text-muted-foreground">员工账号</dt><dd className="break-all">{target.accountNo}</dd>
      <dt className="text-muted-foreground">员工 ID</dt><dd>{target.accountId}</dd>
      <dt className="text-muted-foreground">当前状态</dt><dd>{target.isActive ? "已授权" : "未授权"}</dd>
      <dt className="text-muted-foreground">授权版本</dt><dd>{target.version}</dd>
    </dl>
  }
  const approvalId = isPositiveId(action.fields.approval_id)
    ? action.fields.approval_id
    : isPositiveId(target.approvalId) ? target.approvalId : undefined
  return <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 rounded-md border p-3 text-sm">
    <dt className="text-muted-foreground">对象</dt><dd>{target.category} #{target.id}</dd>
    {target.publicationId !== undefined && <><dt className="text-muted-foreground">所属动态</dt><dd>#{target.publicationId}</dd></>}
    <dt className="text-muted-foreground">版本</dt><dd>{target.versionLabel} {target.version}</dd>
    {approvalId !== undefined && <><dt className="text-muted-foreground">审核凭证</dt><dd>#{approvalId}</dd></>}
    <dt className="text-muted-foreground">正文</dt>
    <dd className="max-h-48 overflow-y-auto whitespace-pre-wrap break-words">{target.body || "正文未读取"}</dd>
  </dl>
}

function ReceiptDetails({ result }: { result: FeedActionResult }) {
  const status = result.status ? states[result.status] ?? result.status : ""
  return <div className="space-y-1 break-all text-sm">
    {status && <p>状态：{status}</p>}
    {isPositiveId(result.review_id) && <p>审核申请 #{result.review_id}</p>}
    {isPositiveId(result.evaluation_id) && <p>评价记录 #{result.evaluation_id}</p>}
    {isPositiveId(result.decision_id) && <p>审核决定 #{result.decision_id}</p>}
    {isPositiveId(result.approval_id) && <p>审核凭证 #{result.approval_id}</p>}
    {isPositiveId(result.publication_id) && <p>发布记录 #{result.publication_id}</p>}
    {result.draft_version !== undefined && <p>稿件版本 {result.draft_version}</p>}
    {result.published_version !== undefined && <p>发布版本 {result.published_version}</p>}
    {result.account_no && <p>员工账号 {result.account_no}</p>}
    {isPositiveId(result.account_id) && <p>员工 ID {result.account_id}</p>}
    {result.version !== undefined && <p>授权版本 {result.version}</p>}
    {result.is_active !== undefined && <p>{result.is_active ? "已授权" : "未授权"}</p>}
    {result.rule_version !== undefined && <p>合规规则版本 {result.rule_version}</p>}
    {isPositiveId(result.compliance_receipt_id) && <p>规则校验凭证 #{result.compliance_receipt_id}</p>}
    {result.rule_set_sha256 && <ReceiptDigest label="规则摘要" value={result.rule_set_sha256} />}
    {result.content_sha256 && <ReceiptDigest label="原文摘要" value={result.content_sha256} />}
    {result.reason && <p>原因 {result.reason}</p>}
  </div>
}

function ReceiptDigest({ label, value }: { label: string; value: string }) {
  return <details className="min-w-0">
    <summary className="w-fit cursor-pointer text-sm">{label}</summary>
    <p className="mt-1 break-all font-mono text-xs">{value}</p>
  </details>
}
