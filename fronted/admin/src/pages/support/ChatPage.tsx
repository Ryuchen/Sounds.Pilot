import { getSession, getStoreSlug, useRealtime } from "@pilot/shared"
import { useEffect, useRef, useState } from "react"
import { useSearchParams } from "react-router"
import { toast } from "sonner"
import {
  MutationDialog,
  ReadOnlyNotice,
  RefreshButton,
  useList,
  type Row,
} from "@/components/business"
import StaffAuditionDesk from "@/components/StaffAuditionDesk"
import { request, requestId } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import { ChatConversationPane, type PendingChatMessage } from "./ChatConversationPane"
import { ChatSessionList } from "./ChatSessionList"
import { SupportHeader } from "./SupportHeader"

export function ChatPage() {
  const [params] = useSearchParams()
  const [keyword, setKeyword] = useState("")
  const [unreadOnly, setUnreadOnly] = useState(
    ["1", "true", "True"].includes(params.get("only_unread") || "")
  )
  const list = useList("chat-sessions", {
    keyword,
    only_unread: unreadOnly ? "1" : "",
  })
  // 当前会话跟着地址栏走：地址栏没 session_id 时用点选的会话。
  const linkedSessionId = Number(params.get("session_id")) || null
  const [pickedSessionId, setPickedSessionId] = useState<number | null>(null)
  const sessionId = linkedSessionId || pickedSessionId
  const setSessionId = setPickedSessionId
  const [sessionInfo, setSessionInfo] = useState<Row | null>(null)
  const [receivers, setReceivers] = useState<Row[]>([])
  const [target, setTarget] = useState("")
  const [assignmentBusy, setAssignmentBusy] = useState(false)
  const [messages, setMessages] = useState<Row[]>([])
  const [draft, setDraft] = useState("")
  const [file, setFile] = useState<File | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [hasOlder, setHasOlder] = useState(false)
  const [nextBefore, setNextBefore] = useState<number | null>(null)
  const [sending, setSending] = useState(false)
  const [abandonOpen, setAbandonOpen] = useState(false)
  const [pending, setPending] = useState<PendingChatMessage | null>(null)
  const active = useRef(sessionId)
  active.current = sessionId
  const drafts = useRef(new Map<number, string>())
  const pendingBySession = useRef(
    new Map<number, PendingChatMessage>()
  )
  const owner = useRef(getSession("admin").revision)
  const generation = useRef(0)
  const bottom = useRef<HTMLDivElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const browsing = useRef(false)
  const [browsingState, setBrowsingState] = useState<{ session: number | null; value: boolean }>({ session: null, value: false })
  const historyBrowsing = browsingState.session === sessionId && browsingState.value
  const setHistoryBrowsing = (value: boolean) => setBrowsingState({ session: sessionId, value })
  const auth = useAdminAuth()
  const pendingKey = (id: number) =>
    `pilot:store:${getStoreSlug()}:pilot:fronted:admin:chat-pending:${auth.profile?.id}:${id}`
  function forgetPending(id: number) {
    try {
      sessionStorage.removeItem(pendingKey(id))
    } catch {}
  }
  async function load(older = false) {
    const id = active.current
    if (!id) return
    const version = ++generation.current
    const oldHeight = viewport.current?.scrollHeight || 0
    const oldTop = viewport.current?.scrollTop || 0
    setLoading(true)
    setError("")
    try {
      const info = (await request<Row>({ url: `/chat-sessions/${id}/` })).data
      if (version !== generation.current || id !== active.current) return
      setSessionInfo(info)
      if (!info.can_read) {
        setMessages([])
        setDraft("")
        setFile(null)
        setPending(null)
        drafts.current.delete(id)
        setHasOlder(false)
        return
      }
      const result = (
        await request<Row>({
          url: `/chat-sessions/${id}/messages/`,
          params: {
            cursor: 1,
            ...(older && nextBefore ? { before_id: nextBefore } : {}),
          },
        })
      ).data
      if (version !== generation.current || id !== active.current) return
      const fetched: Row[] = result.list || []
      setMessages((current) =>
        older || browsing.current
          ? [
              ...new Map(
                [...fetched, ...current].map((row) => [row.id, row])
              ).values(),
            ].sort((a, b) => a.id - b.id)
          : fetched.sort((a, b) => a.id - b.id)
      )
      if (older || !browsing.current) {
        setHasOlder(!!result.has_more)
        setNextBefore(result.next_before_id || null)
      }
      if (
        !older &&
        !browsing.current &&
        !document.hidden &&
        fetched.some((item) => !item.is_from_support) &&
        auth.hasPerm("chat:reply")
      ) {
        await request({
          url: `/chat-sessions/${id}/read/`,
          method: "POST",
          data: {
            message_ids: fetched
              .filter((item) => !item.is_from_support)
              .map((item) => item.id)
              .slice(-200),
          },
        })
        void list.reload()
      }
      if (older)
        requestAnimationFrame(() => {
          if (viewport.current)
            viewport.current.scrollTop =
              oldTop + viewport.current.scrollHeight - oldHeight
        })
      else if (!browsing.current)
        requestAnimationFrame(() =>
          bottom.current?.scrollIntoView({ block: "nearest" })
        )
    } catch (cause: any) {
      if (id === active.current && version === generation.current) {
        if (cause.status === 403 || cause.status === 404) {
          setMessages([])
          setSessionInfo(null)
          setDraft("")
          setFile(null)
        }
        setError(cause.message)
      }
    } finally {
      if (id === active.current && version === generation.current)
        setLoading(false)
    }
  }
  useEffect(() => {
    if (owner.current !== auth.revision) {
      owner.current = auth.revision
      pendingBySession.current.clear()
      drafts.current.clear()
    }
    ++generation.current
    browsing.current = false
    // 恢复待核对消息与旧消息分页标记；这几项依赖外部存储和上一轮的读取结果，只能在切会话时同步复位。
    let recovered = sessionId
      ? pendingBySession.current.get(sessionId) || null
      : null
    if (sessionId && !recovered) {
      try {
        const raw = sessionStorage.getItem(pendingKey(sessionId))
        if (raw) {
          const saved = JSON.parse(raw)
          recovered = {
            id: typeof saved.id === "string" ? saved.id : "",
            content: typeof saved.content === "string" ? saved.content : "",
            file: null,
          }
          pendingBySession.current.set(sessionId, recovered)
        }
      } catch {
        recovered = { id: "", content: "", file: null }
        pendingBySession.current.set(sessionId, recovered)
      }
    }
    setPending(recovered)
    setHasOlder(false)
    setNextBefore(null)
    if (sessionId) void load()
    const version = generation.current
    return () => {
      if (version === generation.current) generation.current += 1
    }
    // 读取函数 load 是每帧重建的普通函数，不能放进依赖；清理里用本轮捕获的 version 判断，不会重复读取。
    // eslint-disable-next-line react-hooks/exhaustive-deps -- load/pendingKey 是每帧重建的普通函数，放进依赖会让切会话重复读取
  }, [sessionId, auth.revision])
  useRealtime(
    "admin",
    (event) => {
      if (event.type === "reconnected" || event.type.includes("chat")) {
        void list.reload()
        if (
          active.current &&
          (!event.data?.session_id ||
            Number(event.data.session_id) === active.current)
        )
          void load()
      }
    },
    !!auth.token
  )
  async function send() {
    const id = active.current
    if (
      !auth.hasPerm("chat:reply") ||
      !sessionInfo?.can_read ||
      list.error ||
      !id ||
      sending ||
      pending ||
      (!draft.trim() && !file)
    )
      return
    const intent = { id: requestId("chat"), content: draft.trim(), file }
    const revision = auth.revision
    try {
      sessionStorage.setItem(
        pendingKey(id),
        JSON.stringify({
          id: intent.id,
          content: intent.content,
          hasImage: !!intent.file,
        })
      )
    } catch {
      setError("无法保存发送编号，本次尚未发送。请恢复浏览器存储后重试。")
      return
    }
    pendingBySession.current.set(id, intent)
    setPending(intent)
    setSending(true)
    setError("")
    const body = new FormData()
    body.append("content", intent.content)
    body.append("client_message_id", intent.id)
    body.append("read_through_id", String(messages.at(-1)?.id || 0))
    if (file) body.append("image", file)
    try {
      await request({
        url: `/chat-sessions/${id}/reply/`,
        method: "POST",
        data: body,
      })
      if (getSession("admin").revision !== revision) return
      pendingBySession.current.delete(id)
      forgetPending(id)
      drafts.current.delete(id)
      if (active.current !== id) return
      setPending(null)
      setDraft("")
      setFile(null)
      drafts.current.delete(id)
      await load()
      void list.reload()
    } catch (cause: any) {
      if (getSession("admin").revision !== revision) return
      const rejected =
        cause.status >= 400 &&
        cause.status < 500 &&
        ![408, 409, 429].includes(cause.status)
      if (rejected) {
        pendingBySession.current.delete(id)
        forgetPending(id)
      }
      if (active.current !== id) return
      setError(cause.message || "发送结果未确认，请核对发送状态。")
      if (rejected) setPending(null)
    } finally {
      setSending(false)
    }
  }
  async function checkPending() {
    if (!sessionId || !pending || !pending.id) return
    const revision = auth.revision
    const id = sessionId
    const clientId = pending.id
    setError("")
    try {
      const result = (
        await request<Row>({
          url: `/chat-sessions/${sessionId}/message-status/`,
          params: { client_message_id: pending.id },
        })
      ).data
      if (getSession("admin").revision !== revision || active.current !== id)
        return
      if (result.status === "FOUND") {
        if (result.message?.client_message_id !== clientId)
          throw new Error("发送状态与原消息编号不一致，请稍后重试。")
        pendingBySession.current.delete(sessionId)
        forgetPending(sessionId)
        setPending(null)
        setDraft("")
        setFile(null)
        drafts.current.delete(sessionId)
        await load()
        toast.success("已核对，消息发送成功")
      } else
        setError("当前暂未查到这笔消息，原请求可能仍在处理。请稍后再次核对。")
    } catch (cause: any) {
      setError(cause.message)
    }
  }
  async function changeAssignment(action: "claim" | "release" | "transfer") {
    if (!sessionId || !sessionInfo || assignmentBusy) return
    const id = sessionId
    setAssignmentBusy(true)
    setError("")
    try {
      await request({ url: `/chat-sessions/${id}/${action}/`, method: "POST", data: {
        expected_version: sessionInfo.claim_version,
        ...(action === "transfer" ? { account_id: Number(target) } : {}),
      } })
      setReceivers([])
      setTarget("")
      await list.reload()
      if (active.current === id) await load()
    } catch (cause: any) {
      setError(cause.message)
      void list.reload()
      if (active.current === id) void load()
    } finally { setAssignmentBusy(false) }
  }
  async function chooseReceiver() {
    try {
      setReceivers((await request<Row[]>({ url: "/chat-sessions/receivers/" })).data || [])
    } catch (cause: any) { setError(cause.message) }
  }
  const selectedSession = sessionInfo || list.rows.find((row) => row.id === sessionId)
  const mayManage = !!sessionInfo && (sessionInfo.claimed_by === auth.profile?.id || auth.hasPerm("chat:supervise"))
  return (
    <div className="admin-chat-page mx-auto max-w-[1600px] space-y-4">
      <SupportHeader
        tone="feature"
        tag="共享会话池"
        title="会话接待"
        description="客服领取后接待，主管可查看和分配会话。"
        metrics={[{ label: "当前筛选会话", value: list.data ? list.total : "—" }, { label: "本页待回复", value: list.data ? list.rows.reduce((sum, row) => sum + Number(row.unread_support || 0), 0) : "—" }]}
      >
        {auth.profile && auth.hasPerm("chat:view") && auth.hasPerm("order:dispatch") && (
          <StaffAuditionDesk key={`${getStoreSlug()}:${auth.revision}`} staffId={auth.profile.id} />
        )}
        <RefreshButton loading={list.loading} reload={list.reload} />
      </SupportHeader>
      <ReadOnlyNotice canEdit={auth.hasPerm("chat:reply")} subject="客服会话" />
      <div
        data-chat-session={sessionId || undefined}
        className="grid h-[calc(100vh-272px)] max-h-[820px] min-h-[620px] grid-cols-[320px_minmax(0,1fr)] overflow-hidden rounded-xl border bg-card shadow-sm"
      >
        <ChatSessionList
          keyword={keyword}
          onKeywordChange={setKeyword}
          unreadOnly={unreadOnly}
          onToggleUnreadOnly={() => setUnreadOnly((value) => !value)}
          sessionId={sessionId}
          onSelectSession={(id) => {
            if (sessionId) drafts.current.set(sessionId, draft)
            setSessionId(id)
          }}
          rows={list.rows}
          loading={list.loading}
          hasData={!!list.data}
          error={list.error}
          reload={list.reload}
          page={list.page}
          total={list.total}
          onPageChange={list.setPage}
        />
        <ChatConversationPane
          sessionId={sessionId}
          sessionInfo={sessionInfo}
          selectedSession={selectedSession}
          mayManage={mayManage}
          canReply={auth.hasPerm("chat:reply")}
          canViewOrder={auth.hasPerm("order:view")}
          canEditSupport={auth.hasPerm("support:edit")}
          canSupervise={auth.hasPerm("chat:supervise")}
          profileId={auth.profile?.id}
          authRevision={auth.revision}
          assignmentBusy={assignmentBusy}
          receivers={receivers}
          target={target}
          onTargetChange={setTarget}
          onChangeAssignment={(action) => void changeAssignment(action)}
          onChooseReceiver={() => void chooseReceiver()}
          loading={loading}
          error={error}
          onReload={(older) => void load(older)}
          messages={messages}
          hasOlder={hasOlder}
          historyBrowsing={historyBrowsing}
          viewportRef={viewport}
          bottomRef={bottom}
          onViewportScroll={(event) => {
            const node = event.currentTarget
            const next =
              node.scrollHeight - node.scrollTop - node.clientHeight > 80
            const was = browsing.current
            browsing.current = next
            setHistoryBrowsing(next)
            if (was && !next && !loading) void load()
          }}
          onBackToLatest={() => {
            browsing.current = false
            setHistoryBrowsing(false)
            bottom.current?.scrollIntoView({ block: "nearest" })
            void load()
          }}
          pending={pending}
          sending={sending}
          draft={draft}
          file={file}
          listError={list.error}
          onDraftChange={(value) => {
            setDraft(value)
            if (sessionId) drafts.current.set(sessionId, value)
          }}
          onFileChange={setFile}
          onSend={() => void send()}
          onCheckPending={() => void checkPending()}
          onOpenAbandon={() => setAbandonOpen(true)}
        />
      </div>
      {abandonOpen && pending && sessionId && (
        <MutationDialog
          title="放弃本地发送核对？"
          description="原请求可能仍在处理中。请先查看当前会话，确认后仅解除本地限制，不会撤销或重发消息。"
          submitText="已核对，放弃本地记录"
          submitVariant="destructive"
          onClose={() => setAbandonOpen(false)}
          onSubmit={async () => {
            forgetPending(sessionId)
            pendingBySession.current.delete(sessionId)
            setPending(null)
            setAbandonOpen(false)
            setFile(null)
            await load()
          }}
        />
      )}
    </div>
  )
}
