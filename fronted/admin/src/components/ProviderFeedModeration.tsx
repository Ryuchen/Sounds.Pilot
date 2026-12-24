import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { ApiError, getStoreSlug } from "@pilot/shared"
import { errorMessage, requestId } from "@/api/request"
import { readProviderFeed, writeProviderFeed, type FeedGrant, type FeedReceipt, type FeedRow } from "@/api/provider-feed"
import { Feedback, MutationDialog } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@pilot/shared/ui"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"

const queues = [
  ["review-requests", "动态审核"],
  ["publications", "已发布动态"],
  ["evaluations", "评价审核"],
] as const
type Queue = typeof queues[number][0]
type FeedPage = { list: FeedRow[]; next_before_id: number | null }
type Action = { label: string; path: string; fields: Record<string, number>; needsReason?: boolean }
type Intent = { action: Action; payload: Record<string, string | number> }
const states: Record<string, string> = {
  PENDING_REVIEW: "待审核", APPROVED: "已通过", REJECTED: "已驳回", PUBLISHED: "已发布", TAKEN_DOWN: "已下架",
}

export function ProviderFeedModeration() {
  const { sessionId } = useAdminAuth()
  return <FeedWorkspace key={`${getStoreSlug()}:${sessionId}`} />
}

function FeedWorkspace() {
  const { profile } = useAdminAuth()
  const [queue, setQueue] = useState<Queue>("review-requests")
  const [page, setPage] = useState<FeedPage>()
  const [row, setRow] = useState<FeedRow>()
  const [error, setError] = useState("")
  const [action, setAction] = useState<Action>()
  const [reason, setReason] = useState("")
  const [receipt, setReceipt] = useState<{ id: string; result: FeedReceipt }>()
  const [accountId, setAccountId] = useState("")
  const [grant, setGrant] = useState<FeedGrant>()
  const [grantError, setGrantError] = useState("")
  const [grantQueue, setGrantQueue] = useState("grants")
  const lookup = useRef<AbortController | null>(null)
  const pending = useRef<AbortController | null>(null)
  const pageBeforeId = useRef<number | undefined>(undefined)
  const [intent, setIntent] = useState<Intent | null>(null)
  // 原请求一旦按本条动作生成就不随 re-render 变化；重试沿用同一 client_request_id。
  const submitted = intent?.action === action ? intent : null

  const load = useCallback(async (beforeId?: number, selectId?: number) => {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setPage(undefined)
    setRow(undefined)
    if (selectId !== undefined) {
      setAction(undefined)
      setReceipt(undefined)
    }
    setError("")
    try {
      const result = await readProviderFeed<FeedPage>(queue, controller.signal, beforeId)
      if (controller.signal.aborted) return false
      pageBeforeId.current = beforeId
      setPage(result)
      if (selectId !== undefined) setRow(result.list.find(item => item.id === selectId))
      return true
    } catch (cause) {
      if (!controller.signal.aborted) {
        setAction(undefined)
        setReceipt(undefined)
        setError(errorMessage(cause))
      }
      return false
    }
  }, [queue])

  useEffect(() => {
    // 切换队列或窗口重新获得焦点时向服务端读取审核队列，加载态属于外部读取的开始阶段，渲染期无法得知。
    // eslint-disable-next-line react-hooks/set-state-in-effect -- 外部系统同步：发起审核队列读取时进入加载态，无渲染期替代写法
    void load()
    function verifyAccess() {
      const controller = pending.current
      if (!controller || controller.signal.aborted) return
      void readProviderFeed<FeedPage>(queue, controller.signal).catch(cause => {
        if (controller.signal.aborted) return
        controller.abort()
        setPage(undefined)
        setRow(undefined)
        setAction(undefined)
        setReceipt(undefined)
        setError(errorMessage(cause))
      })
    }
    window.addEventListener("focus", verifyAccess)
    return () => {
      pending.current?.abort()
      pending.current = null
      window.removeEventListener("focus", verifyAccess)
    }
  }, [load, queue])

  useEffect(() => () => lookup.current?.abort(), [])

  async function openRow(id: number) {
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    setRow(undefined)
    setError("")
    try {
      const selected = await readProviderFeed<FeedRow>(`${queue}/${id}`, controller.signal)
      if (!controller.signal.aborted) setRow(selected)
    } catch (cause) {
      if (controller.signal.aborted) return
      setPage(undefined)
      setReceipt(undefined)
      setError(errorMessage(cause))
    }
  }

  async function readGrant() {
    lookup.current?.abort()
    const controller = new AbortController()
    lookup.current = controller
    setGrant(undefined)
    setGrantError("")
    try {
      const result = await readProviderFeed<FeedGrant>(`${grantQueue}/${Number(accountId)}`, controller.signal)
      if (!controller.signal.aborted) setGrant(result)
    } catch (cause) {
      if (!controller.signal.aborted) setGrantError(errorMessage(cause))
    }
  }

  function begin(next: Action) {
    setReason("")
    setAction(next)
  }

  return <Card>
    <CardHeader><CardTitle>陪玩动态</CardTitle></CardHeader>
    <CardContent className="space-y-4">
      <div className="flex flex-wrap gap-2">
        {queues.map(([key, label]) => <Button key={key} variant={queue === key ? "secondary" : "outline"}
          aria-pressed={queue === key} onClick={() => {
            if (queue === key) return
            pending.current?.abort()
            setPage(undefined)
            setRow(undefined)
            setError("")
            setReceipt(undefined)
            setQueue(key)
          }}>{label}</Button>)}
        <Button variant="outline" onClick={() => void load()}>刷新</Button>
        {profile?.permissions?.includes("audit:view") && <Button asChild variant="outline">
          <Link to="/audit-logs">查操作审计</Link>
        </Button>}
      </div>
      <Feedback message={error} />
      {!page && !error && <p role="status">正在读取本店记录…</p>}
      {page && <div className="space-y-2">
        {page.list.length === 0 && <p className="text-sm text-muted-foreground">本页暂无记录</p>}
        {page.list.map(item => <div key={item.id} className="flex items-center justify-between gap-3 border-b py-2">
          <div className="min-w-0 text-sm">
            <p>#{item.id} · 版本 {item.draft_version ?? item.published_version}</p>
            {(item.text || item.content) && <p className="truncate">{item.text ?? item.content}</p>}
          </div>
          <Button size="sm" variant="outline" aria-label={`核对记录 ${item.id}`} onClick={() => {
            if (queue === "publications") void load(pageBeforeId.current, item.id)
            else void openRow(item.id)
          }}>核对</Button>
        </div>)}
        {page.next_before_id !== null && <Button variant="outline" onClick={() => void load(page.next_before_id ?? undefined)}>下一页</Button>}
      </div>}
      {row && <div className="space-y-3 rounded-md border p-4">
        <p className="text-sm font-medium">记录 #{row.id} · 版本 {row.draft_version ?? row.published_version}</p>
        {row.review_id && <p className="text-sm">原审核申请 #{row.review_id}</p>}
        {row.publication_id && !row.publication && <p className="text-sm">原发布 #{row.publication_id}</p>}
        <p className="whitespace-pre-wrap break-words text-sm">{row.text ?? row.content}</p>
        {(row.publication || queue === "publications") && <section aria-label="原发布审核凭证" className="space-y-1">
          <p className="text-sm font-medium">原发布审核凭证</p>
          {row.publication && <p className="text-sm">原发布 #{row.publication.id} · {states[row.publication.status]}</p>}
          <ReceiptDetails result={{ published_version: row.published_version, ...(row.publication?.approval ?? row.approval) }} />
          {!(row.publication?.approval ?? row.approval) && <p className="text-sm">原审核凭证无法核验</p>}
        </section>}
        {queue === "review-requests" && row.moderation && <section aria-label="当前审核裁决" className="space-y-1">
          <p className="text-sm font-medium">当前审核裁决</p>
          <ReceiptDetails result={row.moderation} />
        </section>}
        {queue === "evaluations" && <ReceiptDetails result={row} />}
        <div className="flex flex-wrap gap-2">
          {availableActions(queue, row).map(next => <Button key={next.path} variant="outline" onClick={() => begin(next)}>{next.label}</Button>)}
        </div>
      </div>}
      {receipt && <div role="status" className="space-y-2 rounded-md border p-4 text-sm">
        <p>操作回执 · 请求编号 {receipt.id}</p>
        <ReceiptDetails result={receipt.result} />
      </div>}
      <details className="space-y-3 border-t pt-3">
        <summary className="cursor-pointer text-sm font-medium">管理员工授权</summary>
        <form className="flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); void readGrant() }}>
          <label className="text-sm">授权类别
            <select className="block h-9 rounded-md border bg-background px-2" value={grantQueue} onChange={event => {
              lookup.current?.abort()
              setGrantQueue(event.target.value)
              setGrant(undefined)
              setGrantError("")
            }}>
              <option value="grants">动态审核、发布与下架</option>
              <option value="evaluation-grants">评价审核与下架</option>
            </select>
          </label>
          <label className="text-sm">本店员工账号 ID
            <Input required inputMode="numeric" pattern="[1-9][0-9]*" value={accountId} onChange={event => {
              lookup.current?.abort()
              setAccountId(event.target.value)
              setGrant(undefined)
              setGrantError("")
            }} />
          </label>
          <Button variant="outline" type="submit" disabled={!Number.isSafeInteger(Number(accountId))}>核对授权</Button>
        </form>
        <Feedback message={grantError} />
        {grant && <div className="flex items-center gap-3 text-sm">
          <span>{grant.account_no} · {grant.is_active ? "已授权" : "未授权"} · 授权版本 {grant.version}</span>
          <Button variant="outline" size="sm" onClick={() => begin({
            label: grant.is_active ? "撤销授权" : "授予权限",
            path: `${grantQueue}/${grant.account_id}/${grant.is_active ? "revoke" : "grant"}`,
            fields: { expected_version: grant.version },
          })}>{grant.is_active ? "撤销授权" : "授予权限"}</Button>
        </div>}
      </details>
      {action && <MutationDialog title={action.label} description={`请核对记录 #${action.path.split("/")[1]} 后确认。`}
        onClose={() => setAction(undefined)} submitText={action.label}
        disabled={action.needsReason && !reason.trim() && !submitted}
        onSubmit={async () => {
          const { payload } = submitted ?? {
            action, payload: {
              ...action.fields, ...(action.needsReason ? { reason: reason.trim() } : {}),
              client_request_id: requestId("feed"),
            },
          }
          if (!submitted) setIntent({ action, payload })
          const scope = pending.current
          try {
            const result = await writeProviderFeed<FeedReceipt>(action.path, payload)
            setAction(undefined)
            if ("expected_version" in action.fields) await readGrant()
            else if (scope === pending.current && await load()) {
              setReceipt({ id: String(payload.client_request_id), result })
            }
          } catch (cause) {
            pending.current?.abort()
            setPage(undefined)
            setRow(undefined)
            setGrant(undefined)
            setReceipt(undefined)
            setError(errorMessage(cause))
            if (cause instanceof ApiError && cause.status === 403) {
              setAction(undefined)
              return
            }
            throw new Error(`${errorMessage(cause)}（请求编号 ${payload.client_request_id}）`, { cause })
          }
        }}>
        {action.needsReason && <label className="text-sm">原因
          <Input maxLength={300} value={reason} readOnly={!!submitted}
            onChange={event => setReason(event.target.value)} />
        </label>}
      </MutationDialog>}
    </CardContent>
  </Card>
}

function availableActions(queue: Queue, row: FeedRow): Action[] {
  const path = `${queue}/${row.id}`
  const decision = row.moderation
  if (queue === "publications" && row.published_version) {
    return [{ label: "下架动态", path: `${path}/withdraw`, fields: { published_version: row.published_version }, needsReason: true }]
  }
  if (queue === "review-requests" && row.draft_version) {
    const fields = { draft_version: row.draft_version }
    const publication = row.publication
    const approvalUnused = publication === null ||
      (publication?.status === "TAKEN_DOWN" && publication.approval_id !== decision?.decision_id)
    if (decision?.status === "APPROVED" && decision.decision_id && approvalUnused) {
      return [{ label: "发布动态", path: `${path}/publish`, fields: { ...fields, approval_id: decision.decision_id } }]
    }
    if (decision?.status === "PENDING_REVIEW") return reviewActions(path, fields)
  }
  if (queue === "evaluations" && row.published_version) {
    const fields = { published_version: row.published_version }
    if (row.status === "PENDING_REVIEW") return reviewActions(path, fields)
    if (row.status === "APPROVED" && row.approval_id) {
      return [{ label: "下架评价", path: `${path}/withdraw`, fields: { ...fields, approval_id: row.approval_id }, needsReason: true }]
    }
  }
  return []
}

function reviewActions(path: string, fields: Record<string, number>): Action[] {
  return [
    { label: "审核通过", path: `${path}/approve`, fields },
    { label: "驳回", path: `${path}/reject`, fields, needsReason: true },
  ]
}

function ReceiptDetails({ result }: { result: FeedReceipt }) {
  return <div className="space-y-1 break-all text-sm">
    {result.status && <p>{states[result.status]}</p>}
    {result.decision_id && <p>审核决定 #{result.decision_id}</p>}
    {result.approval_id && <p>审核凭证 #{result.approval_id}</p>}
    {result.publication_id && <p>发布记录 #{result.publication_id}</p>}
    {result.draft_version && <p>稿件版本 {result.draft_version}</p>}
    {result.published_version && <p>发布版本 {result.published_version}</p>}
    {result.rule_version && <p>正文规则版本 {result.rule_version}</p>}
    {result.compliance_receipt_id && <p>规则校验凭证 #{result.compliance_receipt_id}</p>}
    {result.rule_set_sha256 && <p>规则摘要 {result.rule_set_sha256}</p>}
    {result.content_sha256 && <p>原文摘要 {result.content_sha256}</p>}
    {result.reason && <p>原因 {result.reason}</p>}
  </div>
}
