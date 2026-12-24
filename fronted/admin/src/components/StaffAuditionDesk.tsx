import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import {
  ApiError,
  coinUnit,
  fundRequest,
  getSession,
  getStoreSlug,
  listCoordinatedPendingFundRequests,
  type PendingFundRequest,
} from "@pilot/shared"
import { errorMessage, request } from "@/api/request"
import { DataTable, Details, Feedback, FormSection, Status, useLiveReload, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Skeleton } from "@pilot/shared/ui"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { useAdminAuth } from "@/lib/auth"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import {
  canOperateStaffAudition,
  isStaffAuditionExpired,
  matchesStaffAuditionReceipt,
  parseStaffAuditionExecutionRequests,
  parseStaffAuditionGroup,
  reviewStaffAudition,
  sameStaffAuditionReview,
  staffAuditionPendingExecution,
  staffAuditionsPath,
  type StaffAuditionDetail,
  type StaffAuditionReceipt,
  type StaffAuditionReview,
  type StaffAuditionRow,
  type StaffAuditionStatus,
} from "@/lib/staff-auditions"

type Group = { id: number; name: string }
type Session = { id: number; user_name: string; can_read: boolean; claimed_by: number | null; claimed_by_name: string }
type ReviewedApproval = {
  approval: StaffAuditionReview
  item: StaffAuditionDetail
  groups: Group[] | null
  pending: PendingFundRequest[] | null
}
const groupsPath = `${staffAuditionsPath}groups/`
const deskEvents = ["site_message_update", "chat_session_update", "order_status_update"]

const statusNames: Record<StaffAuditionStatus, string> = {
  REQUESTED: "待开放试音",
  OPEN: "征集试音中",
  CONFIRMED: "老板已确认",
  EXECUTED: "已成交",
  CANCELLED: "已撤回",
  EXPIRED: "已超时",
}

function AuditionStatus({ value }: { value: StaffAuditionStatus }) {
  return <Status value={value} label={statusNames[value]} tone={value === "EXECUTED" ? "success" : undefined} />
}

function isAccessDenied(cause: unknown): cause is ApiError {
  return cause instanceof ApiError && [401, 403, 404].includes(cause.status)
}

function useAuditionRead<T>(read: () => Promise<T>, dependencies: unknown[] = []) {
  const { data, error, loading, reload, setData } = useLoad(async () => {
    try {
      return { snapshot: await read() }
    } catch (cause) {
      if (!isAccessDenied(cause)) throw cause
      return { denied: errorMessage(cause) }
    }
  }, dependencies)
  return { data: data?.snapshot ?? null, error: error || data?.denied || "", loading, reload, discard: () => setData(null) }
}

function useAuditionRefresh(reload: () => Promise<unknown>) {
  useLiveReload(reload, true, deskEvents)
  useEffect(() => {
    function onFocus() {
      if (!document.hidden) void reload()
    }
    window.addEventListener("focus", onFocus)
    return () => window.removeEventListener("focus", onFocus)
  }, [reload])
}

export default function StaffAuditionDesk({ staffId }: { staffId: number | string }) {
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild><Button type="button" variant="outline">站内委托</Button></DialogTrigger>
      <DialogContent className="sm:max-w-[920px]">
        <DialogHeader>
          <DialogTitle>站内委托</DialogTitle>
          <DialogDescription>核对老板委托、派单组和确认记录。</DialogDescription>
        </DialogHeader>
        {open && <AuditionBoard staffId={staffId} close={() => setOpen(false)} />}
      </DialogContent>
    </Dialog>
  )
}

function AuditionBoard({ staffId, close }: { staffId: number | string; close: () => void }) {
  const auth = useAdminAuth()
  const list = useAuditionRead(async () => (await request<StaffAuditionRow[]>({ url: staffAuditionsPath })).data)
  const groups = useAuditionRead(async () => (await request<Group[]>({ url: groupsPath })).data)
  const reloadBoard = useCallback(() => Promise.all([list.reload(), groups.reload()]), [list, groups])
  useAuditionRefresh(reloadBoard)
  const [actionDenial, setActionDenial] = useState("")
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const selected = list.data?.find(row => row.id === selectedId)

  function discardBoard(message: string) {
    list.discard()
    groups.discard()
    setActionDenial(message)
  }

  const auditions = (
    <div className="grid gap-6 grid-cols-[250px_minmax(0,1fr)]">
      <section aria-label="委托列表" className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <h3 className="font-semibold">委托列表</h3>
          <Button type="button" size="sm" variant="ghost" disabled={list.loading} onClick={() => { setActionDenial(""); void reloadBoard() }}>刷新列表</Button>
        </div>
        <Feedback message={list.error || actionDenial} retry={list.error ? reloadBoard : undefined} />
        {list.loading && !list.data && <Skeleton className="h-24" aria-label="正在读取委托" />}
        {!list.loading && !list.error && list.data?.length === 0 && <p className="text-muted-foreground">暂无可查看的站内委托。</p>}
        <div className="max-h-[56vh] space-y-1 overflow-y-auto">
          {list.data?.map(row => (
            <Button
              key={row.id}
              type="button"
              size="sm"
              variant={row.id === selectedId ? "secondary" : "ghost"}
              className="h-auto min-h-14 w-full items-start justify-between gap-2 p-2 text-left"
              aria-pressed={row.id === selectedId}
              onClick={() => { setSelectedId(row.id); setActionDenial("") }}
            >
              <span className="min-w-0">
                <span className="block truncate">{row.service.name}</span>
                <span className="block text-xs text-muted-foreground">委托 #{row.id}</span>
              </span>
              <AuditionStatus value={row.status} />
            </Button>
          ))}
        </div>
      </section>
      {selected ? <AuditionDetail key={selected.id} row={selected} staffId={staffId} groups={groups} close={close}
        refreshList={list.reload} discardBoard={discardBoard} />
        : <p className="border-l pl-6 pt-2 text-muted-foreground">{selectedId ? "该委托已不在可查看的列表中。" : "选择一笔委托查看详情。"}</p>}
    </div>
  )
  const canRegister = auth.hasPerm("order:dispatch") && auth.hasPerm("chat:view") && auth.hasPerm("chat:supervise")
  return (
    <Tabs defaultValue="auditions">
      <TabsList aria-label="站内委托工作区">
        <TabsTrigger value="auditions">委托</TabsTrigger>
        <TabsTrigger value="groups">派单组</TabsTrigger>
      </TabsList>
      <TabsContent value="auditions">{auditions}</TabsContent>
      <TabsContent value="groups"><DispatchGroups groups={groups} canRegister={canRegister} /></TabsContent>
    </Tabs>
  )
}

type GroupRead = { data: Group[] | null; loading: boolean; error: string; reload: () => Promise<void> }

function DispatchGroups({ groups, canRegister }: { groups: GroupRead; canRegister: boolean }) {
  const [creating, setCreating] = useState(false)
  const [name, setName] = useState("")
  const [members, setMembers] = useState("")
  const [error, setError] = useState("")
  const [saving, setSaving] = useState(false)
  const inFlight = useRef(false)
  const ready = canRegister && groups.data !== null && !groups.loading && !groups.error

  async function register() {
    if (!ready || inFlight.current) return
    inFlight.current = true
    setSaving(true)
    setError("")
    try {
      const data = parseStaffAuditionGroup(name, members)
      const result = await request<Group>({ url: groupsPath, method: "POST", data })
      setCreating(false)
      toast.success(`已登记派单组「${result.data.name}」`)
      void groups.reload()
    } catch (cause) {
      setError(errorMessage(cause))
    } finally {
      inFlight.current = false
      setSaving(false)
    }
  }

  return (
    <div className="space-y-4">
      <DataTable
        title="派单组列表"
        description={canRegister ? undefined : "当前账号所属派单组"}
        rows={groups.data ?? []}
        columns={[{ key: "name", label: "组名" }, { key: "id", label: "组编号" }]}
        snapshotAvailable={groups.data !== null}
        loading={groups.loading}
        error={groups.error}
        retry={groups.reload}
        empty="暂无可查看的派单组"
        emptyDescription="主管登记派单组后，可在这里查看。"
        toolbar={<div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" disabled={saving || groups.loading} onClick={() => void groups.reload()}>刷新派单组</Button>
          {canRegister && !creating && <Button type="button" disabled={!ready} onClick={() => {
            setName("")
            setMembers("")
            setError("")
            setCreating(true)
          }}>登记派单组</Button>}
        </div>}
      />
      {canRegister && creating && <FormSection
        title="登记派单组"
        note="同名登记会提交整组成员名单。当前委托处理完毕后才能调整成员。"
      >
        <form className="space-y-4" onSubmit={event => { event.preventDefault(); void register() }}>
          <div className="space-y-2">
            <Label htmlFor="staff-audition-group-name">组名</Label>
            <Input id="staff-audition-group-name" value={name} onChange={event => setName(event.target.value)} maxLength={80} required disabled={saving} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="staff-audition-group-members">成员账号 ID</Label>
            <Textarea id="staff-audition-group-members" aria-describedby="staff-audition-member-help" value={members}
              onChange={event => setMembers(event.target.value)} required disabled={saving} />
            <p id="staff-audition-member-help" className="text-xs text-muted-foreground">输入本店后台账号 ID，用逗号或换行分隔，最多 50 人。</p>
          </div>
          <Feedback message={error} />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" disabled={saving} onClick={() => setCreating(false)}>取消</Button>
            <Button type="submit" disabled={!ready || saving}>{saving ? "正在登记…" : "提交登记"}</Button>
          </div>
        </form>
      </FormSection>}
    </div>
  )
}

function AuditionDetail({ row, staffId, groups, close, refreshList, discardBoard }: {
  row: StaffAuditionRow
  staffId: number | string
  groups: GroupRead
  close: () => void
  refreshList: () => Promise<void>
  discardBoard: (message: string) => void
}) {
  const path = `${staffAuditionsPath}${row.id}/`
  const executionPath = `${path}execute/`
  const [now, setNow] = useState(() => Date.now())
  async function loadDetail() {
    const [item, chat] = await Promise.all([
      request<StaffAuditionDetail>({ url: path }),
      request<Session>({ url: `/chat-sessions/${row.session_id}/` }),
    ])
    if (item.data.id !== row.id || item.data.session_id !== row.session_id || chat.data.id !== row.session_id) {
      throw new Error("委托与原会话不一致，请刷新核对。")
    }
    setNow(Date.now())
    return { item: item.data, chat: chat.data }
  }
  const detail = useAuditionRead(loadDetail, [row.session_id])
  const reloadDetail = detail.reload
  useAuditionRefresh(reloadDetail)
  const pending = useLoad(() => listCoordinatedPendingFundRequests("admin", candidate => candidate === executionPath))
  const [groupId, setGroupId] = useState("")
  const [reviewed, setReviewed] = useState<ReviewedApproval | null>(null)
  const [receipt, setReceipt] = useState<StaffAuditionReceipt | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [executionRejection, setExecutionRejection] = useState<{ confirmationId: number; message: string } | null>(null)
  const inFlight = useRef(false)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const item = detail.data?.item
  const chat = detail.data?.chat
  const currentReview = reviewStaffAudition(item?.confirmation ?? null)
  const confirmationId = item?.confirmation?.id
  const currentRejection = executionRejection?.confirmationId === confirmationId ? executionRejection : null
  const previousRejection = executionRejection && confirmationId !== undefined && executionRejection.confirmationId < confirmationId
    ? executionRejection
    : null
  const group = groups.data?.find(group => group.id === item?.group_id)
  const openGroup = groups.data?.find(group => String(group.id) === groupId)
  const mine = (chat: Session) => chat.can_read && String(chat.claimed_by) === String(staffId)
  const expired = item ? isStaffAuditionExpired(item, now) : false
  const eligible = !!item && !!chat && canOperateStaffAudition(item, chat, staffId)
  const fresh = !detail.loading && !detail.error && !groups.loading && !groups.error
  const canWrite = fresh && eligible && !expired && !busy
  const approvalMatches = !!reviewed && sameStaffAuditionReview(reviewed.approval, currentReview)
  const confirming = reviewed !== null && approvalMatches && reviewed.item === item && reviewed.groups === groups.data &&
    reviewed.pending === pending.data && fresh && !pending.error && !expired
  const pendingRequests = parseStaffAuditionExecutionRequests(pending.data ?? [])
  const saved = staffAuditionPendingExecution(pending.data ?? [], currentReview, item?.status, item?.execution_request_id)
  const canRecoverSaved = !!saved?.replayable && !!group && canWrite && !pending.loading && !pending.error
  const deadlineValue = item?.expires_at
  const deadlineStatus = item?.status

  useEffect(() => {
    if (!deadlineValue || !deadlineStatus || !["REQUESTED", "OPEN", "CONFIRMED"].includes(deadlineStatus)) return
    const expiresAt = Date.parse(deadlineValue)
    if (!Number.isFinite(expiresAt)) return
    let timer: number | undefined
    const onDeadline = () => {
      const current = Date.now()
      setNow(current)
      if (current < expiresAt) {
        timer = window.setTimeout(onDeadline, Math.min(expiresAt - current, 2_147_483_647))
        return
      }
      setReviewed(null)
      void reloadDetail()
      void refreshList()
    }
    timer = window.setTimeout(onDeadline, Math.max(0, Math.min(expiresAt - Date.now(), 2_147_483_647)))
    return () => { if (timer !== undefined) window.clearTimeout(timer) }
  }, [deadlineValue, deadlineStatus, reloadDetail, refreshList])

  useEffect(() => {
    function syncClock() {
      if (document.hidden) return
      const current = Date.now()
      setNow(current)
      if (item && isStaffAuditionExpired(item, current)) {
        setReviewed(null)
        void reloadDetail()
        void refreshList()
      }
    }
    window.addEventListener("focus", syncClock)
    document.addEventListener("visibilitychange", syncClock)
    return () => {
      window.removeEventListener("focus", syncClock)
      document.removeEventListener("visibilitychange", syncClock)
    }
  }, [item, reloadDetail, refreshList])

  function refresh() {
    setReviewed(null)
    setNow(Date.now())
    void reloadDetail()
    void groups.reload()
    void pending.reload()
    void refreshList()
  }

  async function mutate(work: (active: () => boolean) => Promise<void>, attemptedConfirmationId?: number) {
    if (!canWrite || inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setError("")
    setExecutionRejection(previous => previous?.confirmationId === attemptedConfirmationId ? null : previous)
    const revision = getSession("admin").revision
    const store = getStoreSlug()
    const active = () => mounted.current && getStoreSlug() === store && getSession("admin").revision === revision
    try {
      await work(active)
    } catch (cause) {
      if (active()) {
        const message = errorMessage(cause)
        if (isAccessDenied(cause)) {
          detail.discard()
          setReceipt(null)
          setExecutionRejection(null)
          if (cause.status !== 404) discardBoard(message)
        }
        if (attemptedConfirmationId !== undefined && cause instanceof ApiError && cause.status === 409) {
          setExecutionRejection({ confirmationId: attemptedConfirmationId, message })
        } else {
          setError(message)
        }
      }
    } finally {
      inFlight.current = false
      if (active()) {
        setBusy(false)
        refresh()
      }
    }
  }

  function openAudition() {
    if (item?.status !== "REQUESTED" || !openGroup || expired) return
    void mutate(async active => {
      const current = await loadDetail()
      if (!active()) return
      if (!canOperateStaffAudition(current.item, current.chat, staffId) || !mine(current.chat)) {
        throw new Error("当前接待人或派单组已变化，请刷新后核对。")
      }
      if (current.item.status !== "REQUESTED" || current.item.group_id !== null) {
        throw new Error("委托状态已变化，请核对最新记录。")
      }
      if (isStaffAuditionExpired(current.item, Date.now())) {
        throw new Error("委托已超时，请刷新核对最新状态。")
      }
      await request({ url: `${path}open/`, method: "POST", data: { group_id: openGroup.id } })
    })
  }

  function execute(approval: StaffAuditionReview, original?: PendingFundRequest) {
    if (!group || pending.loading || pending.error) return
    if (original && (original.path !== executionPath || original.requestId.length === 0 ||
        Object.keys(original.payload).length !== 1 || !Object.hasOwn(original.payload, "confirmation_id") ||
        original.payload.confirmation_id !== approval.confirmationId)) {
      setError("原执行请求记录不完整，请刷新后核对。")
      return
    }
    void mutate(async active => {
      const current = await loadDetail()
      if (!active()) return
      if (!canOperateStaffAudition(current.item, current.chat, staffId) || !mine(current.chat) ||
          current.item.group_id !== group.id) {
        throw new Error("当前接待人或派单组已变化，请刷新后核对。")
      }
      if (!sameStaffAuditionReview(approval, reviewStaffAudition(current.item.confirmation))) {
        throw new Error("老板确认已变化或暂不可核对，请重新查看最新记录。")
      }
      if (original) {
        if (!["CONFIRMED", "EXECUTED"].includes(current.item.status)) {
          throw new Error("委托状态已变化，请核对最新记录。")
        }
        if (current.item.status === "EXECUTED" && current.item.execution_request_id !== original.requestId) {
          throw new Error("服务端已按其他请求执行，请核对原订单。")
        }
      } else if (current.item.status !== "CONFIRMED") {
        throw new Error("委托状态已变化，请核对最新记录。")
      }
      if (current.item.status !== "EXECUTED" && isStaffAuditionExpired(current.item, Date.now())) {
        throw new Error("委托已超时，请刷新核对最新状态。")
      }
      const acceptsResult = (result: StaffAuditionReceipt) =>
        matchesStaffAuditionReceipt(result, row.id, current.item.order_id, approval)
      const result = original
        ? await fundRequest("admin", executionPath, original.payload, {
            acceptsResult, coordinateAcrossTabs: true, keepOriginalOnFailure: true,
          }, original)
        : await fundRequest("admin", executionPath, { confirmation_id: approval.confirmationId },
          { acceptsResult, coordinateAcrossTabs: true, keepOriginalOnFailure: true })
      if (active()) setReceipt(result)
    }, approval.confirmationId)
  }

  function selectReview() {
    if (!item || !currentReview || !canWrite) return
    setReviewed({ approval: currentReview, item, groups: groups.data, pending: pending.data })
  }

  function savedNote(isCurrent: boolean) {
    if (pending.loading) return "正在读取原请求记录…"
    if (pending.error) return "原请求记录读取失败，请刷新后核对。"
    if (detail.error) return "委托详情读取失败，原请求号已保留，请刷新核对。"
    if (groups.error) return "派单组读取失败，原请求号已保留，请刷新核对。"
    if (!fresh) return "正在刷新委托状态，请稍候。"
    if (!item || !chat) return "正在读取委托，请稍候。"
    if (!isCurrent) {
      return currentReview ? "与当前老板确认不一致，原请求号已保留。" : "当前老板确认暂不可核对，原请求号已保留。"
    }
    if (!mine(chat)) return "当前账号不是接待客服，请核对原订单。"
    if (!eligible) return "当前账号不在委托派单组，仅可查看。"
    if (!group) return "派单组暂不可用，请刷新后核对。"
    if (!saved?.replayable) {
      return item.status === "EXECUTED"
        ? "服务端已按其他请求执行，请核对原订单，原请求号不再重放。"
        : "委托状态已变化，原请求号已保留。"
    }
    if (expired && item.status !== "EXECUTED") return "委托已超时，请刷新核对；原请求号已保留。"
    if (busy) return "正在处理原请求…"
    return ""
  }

  const offer = currentReview && item?.candidates.find(candidate => candidate.id === currentReview.candidateId)
  const orderId = receipt?.order_id ?? item?.order_id
  return (
    <section aria-label="委托详情" className="min-w-0 space-y-4 border-l pl-6" aria-busy={detail.loading || pending.loading}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="font-semibold">委托 #{row.id}</h3>
        <Button type="button" size="sm" variant="ghost" disabled={busy || detail.loading} onClick={refresh}>
          {detail.loading ? "正在刷新…" : "刷新详情"}
        </Button>
      </div>
      <Feedback message={detail.error || (!item ? error : "")} retry={detail.error ? detail.reload : undefined} />
      {detail.loading && !item && <Skeleton className="h-32" aria-label="正在读取委托详情" />}
      {!detail.error && item && chat && <>
        <div className="flex flex-wrap items-center gap-2">
          <AuditionStatus value={expired ? "EXPIRED" : item.status} />
          <span className="font-medium">{item.service.name}</span>
        </div>
        <Details data={{
          boss: chat.user_name || `老板 #${item.boss_id}`,
          receiver: chat.claimed_by_name || "待领取",
          group: group?.name || (item.group_id ? `#${item.group_id}` : "待选择"),
          expires_at: item.expires_at,
          seats: item.service.fulfillment_provider_count,
          rounds: item.details.game_rounds,
        }} fields={[["boss", "老板"], ["receiver", "当前接待人"], ["group", "派单组"], ["expires_at", "截止时间"], ["seats", "陪玩席数"], ["rounds", "购买数量"]]} />
        <Button variant="link" size="sm" className="px-0" asChild><Link to={`/chat?session_id=${item.session_id}`} onClick={close}>查看原会话</Link></Button>
        {item.details.remark && <p className="text-muted-foreground break-words">委托备注 · {item.details.remark}</p>}
        {item.candidates.length > 0 && <div>
          <h4 className="mb-2 font-medium">试音报名</h4>
          <ul className="space-y-2" aria-label="试音报名">
            {item.candidates.map(candidate => <li key={candidate.id} className="rounded-md border px-3 py-2">
              <span>报名 #{candidate.id} · {candidate.members.map(member => member.nickname || `#${member.account_id}`).join("、")}</span>
              <span className="ml-2 text-xs text-muted-foreground">{candidate.withdrawn ? "已撤回" : candidate.ready ? "试音已交齐" : "等待录音"}</span>
            </li>)}
          </ul>
        </div>}
        {item.confirmation && <div className="space-y-1 rounded-md border p-3">
          <h4 className="font-medium">老板最新确认 #{item.confirmation.id}</h4>
          <p>报名 #{item.confirmation.candidate_id}{offer ? ` · ${offer.members.map(member => member.nickname || `#${member.account_id}`).join("、")}` : ""}</p>
          <p className="text-muted-foreground">{formatDateTime(item.confirmation.confirmed_at)}</p>
          <p>确认金额 {currentReview ? `${amountToPilotCoin(currentReview.amount, currentReview.units)} ${coinUnit()}` : "待核对"}</p>
        </div>}
        {orderId && <div role="status" className="space-y-2">
          {receipt && <p>{receipt.payment ? `原付款流水 #${receipt.payment.transaction_id}` : "已核对原订单"}</p>}
          {item.status === "EXECUTED" && item.execution_request_id && item.execution_request_id !== saved?.requestId &&
            <p className="text-muted-foreground">服务端原执行请求号 <span className="break-all">{item.execution_request_id}</span></p>}
          <Button variant="outline" size="sm" asChild><Link to={`/orders?detail=${orderId}`} onClick={close}>查看订单 #{orderId}</Link></Button>
        </div>}
        <Feedback message={groups.error} retry={groups.reload} />
        <Feedback message={pending.error} retry={pending.reload} />
        <Feedback message={error || currentRejection?.message} />
        {!eligible && ["REQUESTED", "OPEN", "CONFIRMED"].includes(item.status) && <p className="text-muted-foreground">
          {mine(chat) ? "当前账号不在该委托派单组，仅可查看。" : "由当前接待客服处理此委托。"}
        </p>}
        {(expired || item.status === "EXPIRED") && <p className="text-muted-foreground" role="status">委托已超时，不能继续开放或扣款。</p>}
        {eligible && item.status === "REQUESTED" && !expired && <div className="flex flex-wrap items-end gap-3">
          <div className="space-y-1">
            <Label htmlFor="staff-audition-group">派单组</Label>
            <select id="staff-audition-group" value={groupId} onChange={event => setGroupId(event.target.value)} disabled={!canWrite}
              className="h-10 min-w-40 rounded-md border bg-background px-3">
              <option value="">选择派单组</option>
              {groups.data?.map(group => <option key={group.id} value={group.id}>{group.name}</option>)}
            </select>
          </div>
          <Button type="button" disabled={!canWrite || !openGroup} onClick={openAudition}>开放试音</Button>
          {!groups.loading && !groups.error && groups.data?.length === 0 && <p className="text-muted-foreground">当前账号没有可选派单组。</p>}
        </div>}
        {eligible && group && !expired && item.status === "CONFIRMED" && !saved && (
          !currentReview ? <p className="text-muted-foreground">老板最新确认暂不可核对，请刷新后核对。</p>
          : confirming && reviewed ? <div className="space-y-2 rounded-md border p-3">
            <p>将按上方的老板确认扣款并生成订单。</p>
            <div className="flex flex-wrap gap-2">
              <Button type="button" disabled={!canWrite || pending.loading || !!pending.error} onClick={() => execute(reviewed.approval)}>确认扣款并生成订单</Button>
              <Button type="button" variant="ghost" disabled={busy} onClick={() => setReviewed(null)}>取消</Button>
            </div>
          </div> : <div className="space-y-1">
            {reviewed && !approvalMatches && <p className="text-muted-foreground">老板确认已变化，请重新核对最新确认。</p>}
            <Button type="button" disabled={!canWrite || pending.loading || !!pending.error} onClick={selectReview}>核对并执行</Button>
          </div>
        )}
        {previousRejection && <details className="text-sm text-muted-foreground">
          <summary className="cursor-pointer">查看确认 #{previousRejection.confirmationId} 的拒绝原因</summary>
          <p>{previousRejection.message}</p>
        </details>}
      </>}
      {pendingRequests.length > 0 && <div role="status" className="space-y-2">
        {pendingRequests.map(request => {
          const original = pending.data?.find(intent => intent.requestId === request.requestId)
          const isCurrent = saved?.requestId === request.requestId
          const canRetry = isCurrent && canRecoverSaved && !!original && !!currentReview
          const note = savedNote(isCurrent)
          return <div key={request.requestId} className="space-y-2 rounded-md border p-3">
            <p className="text-muted-foreground">原执行请求已保留。请求号 <span className="break-all">{request.requestId}</span></p>
            <p className="text-xs text-muted-foreground">原确认 #{request.confirmationId}</p>
            {canRetry && original && currentReview && <Button type="button" variant="outline" disabled={busy}
              onClick={() => execute(currentReview, original)}>按原号找回订单</Button>}
            {!canRetry && <p className="text-muted-foreground">{note || "原请求记录暂不可用，请刷新核对。"}</p>}
          </div>
        })}
      </div>}
    </section>
  )
}
