import { useEffect, useRef, useState } from "react"
import { useSearchParams } from "react-router"
import { toast } from "sonner"
import { ApiError, getSession, getStoreSlug, requestId } from "@pilot/shared"
import { adminClient, errorMessage, request } from "@/api/request"
import { DataTable, Feedback, MutationDialog, PageHeader, Pagination, useList, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { useAdminAuth } from "@/lib/auth"
import {
  blockingUserGroupCreateStorageMessage,
  clearUserGroupCreateIntent,
  normalizeUserGroupName,
  readUserGroupCreateIntent,
  rememberUserGroupCreateIntent,
  userGroupCreateStorageKey,
  type UserGroupCreateContext,
  type UserGroupCreateIntent,
  type UserGroupCreateStorage,
} from "@/lib/user-group-create-intent"

type Group = { id: number; name: string }
type Buyer = { account_id: number; account_no: string; business_cycle: number }
type MemberLookup = Buyer & { member_id: number | null }
type RemovalIntent = { member_id: number; client_request_id: string }
type Activity = { id: number; title: string }
type CampaignIntent = { activity_id: number; client_request_id: string }
const groupsPath = "/user-groups"
const CLEAR_CREATE_RECORD_ERROR = "本机待核对建群记录未能清除，请检查会话存储后刷新核对。"

function errorText(cause: unknown, fallback: string) {
  return cause instanceof Error ? cause.message : fallback
}

export default function UserGroupsPage() {
  const { sessionId } = useAdminAuth()
  const storeSlug = getStoreSlug()
  const scope = `${storeSlug}:${sessionId}`
  return <GroupsWorkspace key={scope} scope={scope} storeSlug={storeSlug} sessionId={sessionId} />
}

function sessionStorageOrNull(): UserGroupCreateStorage | null {
  try {
    return typeof sessionStorage === "undefined" ? null : sessionStorage
  } catch {
    return null
  }
}

function GroupsWorkspace({ scope, storeSlug, sessionId }: {
  scope: string
  storeSlug: string
  sessionId: string
}) {
  const [params, setParams] = useSearchParams()
  const groups = useList("user-groups")
  const [creating, setCreating] = useState(false)
  const [name, setName] = useState("")
  const createKey = userGroupCreateStorageKey(storeSlug, sessionId)
  const createContext: UserGroupCreateContext = { storeSlug, sessionId }
  const [restoredCreate] = useState(() => {
    try {
      return {
        intent: readUserGroupCreateIntent(sessionStorageOrNull(), createKey, createContext),
        error: "",
      }
    } catch (cause) {
      return {
        intent: null,
        error: errorText(cause, "无法读取本机待核对建群记录，请检查会话存储后重试。"),
      }
    }
  })
  const [pendingCreate, setPendingCreate] = useState<UserGroupCreateIntent | null>(restoredCreate.intent)
  const [createStorageError, setCreateStorageError] = useState(restoredCreate.error)
  const ready = !!groups.data && !groups.loading && !groups.error
  const group = ready ? groups.rows.find(row => String(row.id) === params.get("group")) as Group | undefined : undefined
  const { reload, setData } = groups
  const hasSnapshot = !!groups.data
  const sameSession = () => scope === `${getStoreSlug()}:${getSession("admin").sessionId}`

  useEffect(() => {
    if (!hasSnapshot) return
    let verification: AbortController | undefined
    function recheckAccess() {
      verification?.abort()
      const controller = new AbortController()
      verification = controller
      const { signal } = controller
      void request({ url: groupsPath + "/", params: { page_size: 1 }, signal }).catch(cause => {
        if (signal.aborted || !(cause instanceof ApiError) || cause.status !== 403) return
        setData(null)
        setCreating(false)
        void reload()
      })
    }
    window.addEventListener("focus", recheckAccess)
    return () => {
      verification?.abort()
      window.removeEventListener("focus", recheckAccess)
    }
  }, [hasSnapshot, reload, setData])

  function openCreateDialog() {
    if (!ready || createStorageError) return
    setName(pendingCreate ? pendingCreate.name : "")
    setCreating(true)
  }

  function clearCreateRecord(intent: UserGroupCreateIntent): Error | null {
    try {
      clearUserGroupCreateIntent(sessionStorageOrNull(), createKey, intent, createContext)
      setPendingCreate(null)
      setCreateStorageError("")
      return null
    } catch (cause) {
      const message = errorText(cause, CLEAR_CREATE_RECORD_ERROR)
      setCreateStorageError(message)
      return cause instanceof Error ? cause : new Error(message)
    }
  }

  async function submitCreate() {
    if (!sameSession()) throw new Error("后台身份或门店已变化，请重新进入本页后再核对。")
    if (createStorageError) throw new Error(createStorageError)
    const replay = pendingCreate
    let intent: UserGroupCreateIntent
    if (replay) {
      intent = replay
    } else {
      const normalized = normalizeUserGroupName(name)
      if (!normalized) throw new Error("请填写群名称。")
      if (normalized.length > 80) throw new Error("群名称最多 80 个字符。")
      intent = { name: normalized, client_request_id: requestId("group-create") }
    }
    try {
      rememberUserGroupCreateIntent(sessionStorageOrNull(), createKey, intent, createContext)
    } catch (cause) {
      const message = blockingUserGroupCreateStorageMessage(cause)
      if (message) setCreateStorageError(message)
      throw cause
    }
    if (!replay) setPendingCreate(intent)
    try {
      const { data } = await request<{ group_id: number }>({
        url: groupsPath + "/", method: "POST", data: intent,
      })
      if (!sameSession()) throw new Error("后台身份或门店已变化，未在当前页面应用建群结果。")
      if (!Number.isSafeInteger(data?.group_id) || data.group_id < 1) {
        throw new Error("建群回执不完整，请核对原建群，不要另建新群。")
      }
      clearUserGroupCreateIntent(sessionStorageOrNull(), createKey, intent, createContext)
      setPendingCreate(null)
      setCreateStorageError("")
      setName("")
      groups.setPage(1)
      setParams({ group: String(data.group_id) })
      void groups.reload()
    } catch (cause) {
      if (cause instanceof ApiError) {
        if (cause.status === 400) {
          if (sameSession()) {
            const clearError = clearCreateRecord(intent)
            if (clearError) throw clearError
            if (replay) setName(intent.name)
          }
          throw cause
        }
        if (cause.status === 403 && sameSession()) {
          setCreating(false)
          if (!replay) clearCreateRecord(intent)
          groups.setData(null)
          void groups.reload()
          throw cause
        }
      }
      throw cause
    }
  }

  return <div className="space-y-4">
    <PageHeader title="用户群" description="管理本店群成员与活动通知。">
      <Button disabled={!ready || !!createStorageError} onClick={openCreateDialog}>
        {pendingCreate ? "核对原建群" : "新建群"}
      </Button>
    </PageHeader>
    {createStorageError && <Feedback message={createStorageError} />}
    {pendingCreate && !creating && ready && <p role="status" className="min-w-0 text-sm [overflow-wrap:anywhere]">
      「{pendingCreate.name}」的建群结果待核对
    </p>}
    <DataTable title="本店用户群" rows={groups.rows} loading={groups.loading} error={groups.error} retry={groups.reload}
      empty="本店暂无用户群" emptyDescription="新建群后可添加本店老板。"
      columns={[
        { key: "name", label: "群名称" },
        { key: "actions", label: "操作", render: row => <Button actionTone="read" size="sm" variant="outline"
          disabled={!ready} onClick={() => setParams({ group: String(row.id) })} aria-pressed={group?.id === row.id}>
          管理群
        </Button> },
      ]} />
    <Pagination page={groups.page} total={groups.total} pageSize={groups.pageSize} loading={groups.loading}
      onChange={groups.setPage} onPageSizeChange={groups.setPageSize} snapshotAvailable={!!groups.data} />
    {group && <GroupDetails key={group.id} group={group} scope={scope} />}
    {creating && <MutationDialog
      title={pendingCreate ? "核对原建群" : "新建用户群"}
      description={pendingCreate
        ? `使用原请求号核对「${pendingCreate.name}」的建群结果，不会另建新群。`
        : "在本店创建用户群。"}
      disabled={(!pendingCreate && !name.trim()) || !!groups.error || !!createStorageError}
      submitText={pendingCreate ? "核对原建群" : "新建群"}
      onClose={() => setCreating(false)}
      onSubmit={submitCreate}>
      <div className="space-y-2">
        <Label htmlFor="create-user-group-name">群名称</Label>
        <Input id="create-user-group-name" maxLength={80} readOnly={!!pendingCreate}
          value={pendingCreate ? pendingCreate.name : name}
          onChange={event => { if (!pendingCreate) setName(event.target.value) }} />
        {pendingCreate && <p role="status" className="text-sm">建群结果待核对，将使用原群名称和原请求号重放，不会新建其他群。</p>}
      </div>
    </MutationDialog>}
  </div>
}

function GroupDetails({ group, scope }: { group: Group; scope: string }) {
  const base = `${groupsPath}/${group.id}`
  const members = useList(`user-groups/${group.id}/members`)
  const [adding, setAdding] = useState(false)
  const ready = !!members.data && !members.loading && !members.error
  const removalKey = `pilot:admin:group-removal:${scope}:${group.id}`
  const [pending, setPending] = useState<RemovalIntent | null>(() => {
    const saved = readGroupIntent(removalKey)
    return Number.isSafeInteger(saved?.member_id) && saved.member_id > 0
      ? { member_id: saved.member_id, client_request_id: saved.client_request_id } : null
  })
  const [removing, setRemoving] = useState<(RemovalIntent & { account?: Buyer }) | null>(null)

  function rememberRemoval(intent: RemovalIntent | null) {
    setPending(intent)
    try {
      if (intent) sessionStorage.setItem(removalKey, JSON.stringify(intent))
      else sessionStorage.removeItem(removalKey)
    } catch { /* The open group can still retry the original request in memory. */ }
  }

  function refreshMembers() {
    if (members.page === 1) return members.reload()
    members.setPage(1)
  }

  async function remove() {
    const sameSession = () => scope === `${getStoreSlug()}:${getSession("admin").sessionId}`
    if (!removing || !ready || !sameSession()) throw new Error("请重新打开本店群名单后核对")
    const { member_id, client_request_id, account } = removing
    try {
      if (!pending) {
        if (!account) throw new Error("请从当前名单选择成员")
        const { data } = await request<MemberLookup>({ url: base + "/members/", params: { account_id: account.account_id } })
        if (!sameSession()) throw new Error("后台身份已变化，请重新打开本店群名单")
        if (data?.member_id !== member_id || data.account_id !== account.account_id ||
            data.account_no !== account.account_no || data.business_cycle !== account.business_cycle) {
          await refreshMembers()
          throw new Error("入群记录已变化，请返回名单重新选择")
        }
      }
      rememberRemoval({ member_id, client_request_id })
      const { data } = await request<{ member_id: number; id: number; changed: boolean }>({
        url: `${base}/members/${member_id}/remove/`, method: "POST", data: { client_request_id },
      })
      if (data?.member_id !== member_id || !Number.isSafeInteger(data.id) || data.id < 1 || typeof data.changed !== "boolean") {
        throw new Error("移除回执待核，请重试原移除")
      }
      rememberRemoval(null)
      if (sameSession()) {
        toast.success(`入群记录 #${member_id}${data.changed ? " 已移除" : " 此前已移除"}`)
        await refreshMembers()
      }
    } catch (cause) {
      if (cause instanceof ApiError) {
        if (!pending && [400, 401, 403, 404, 409].includes(cause.status)) rememberRemoval(null)
        if ([403, 404, 409].includes(cause.status) && sameSession()) {
          if (cause.status === 403) {
            setRemoving(null)
            members.setData(null)
          }
          void refreshMembers()
        }
      }
      throw cause
    }
  }

  return <section className="space-y-4" aria-label={group.name}>
    <h2 className="text-xl font-semibold">{group.name}</h2>
    <DataTable title="当前成员" rows={members.rows} rowKey="member_id" loading={members.loading}
      error={members.error} retry={members.reload} empty="此群暂无成员" emptyDescription="可按老板账号编号添加本店成员。"
      toolbar={<Button variant="outline" disabled={!ready} onClick={() => setAdding(true)}>添加成员</Button>}
      columns={[
        { key: "account_no", label: "老板账号编号" },
        { key: "business_cycle", label: "账号周期" },
        { key: "actions", label: "操作", render: row => <Button variant="outline" actionTone="reject" size="sm"
          disabled={!ready || !!pending || ![row.member_id, row.account_id, row.business_cycle].every(
            id => Number.isSafeInteger(id) && id > 0) || typeof row.account_no !== "string" || !row.account_no.trim()}
          onClick={() => setRemoving({ member_id: row.member_id, client_request_id: requestId("group-remove"),
            account: { account_id: row.account_id, account_no: row.account_no, business_cycle: row.business_cycle } })}>
          移除成员
        </Button> },
      ]} />
    <Pagination page={members.page} total={members.total} pageSize={members.pageSize} loading={members.loading}
      onChange={members.setPage} onPageSizeChange={members.setPageSize} snapshotAvailable={!!members.data} />
    {adding && <AddMemberDialog base={base} onClose={() => setAdding(false)} onSaved={members.reload} />}
    {pending && !removing && ready && <div className="flex items-center gap-3">
      <p role="status" className="text-sm">入群记录 #{pending.member_id} 的移除结果待核。</p>
      <Button variant="outline" onClick={() => setRemoving(pending)}>重试原移除</Button>
    </div>}
    {removing && <MutationDialog title={pending ? "核对原移除" : "移除群成员"} disabled={!ready}
      description={pending || !removing.account
        ? `使用原请求核对「${group.name}」的入群记录 #${removing.member_id}。`
        : `从「${group.name}」移除老板 ${removing.account.account_no}（账号周期 ${removing.account.business_cycle}，入群记录 #${removing.member_id}）。已送达的通知保留，此次入群的待发通知将停止。`}
      submitText={pending ? "重试原移除" : "确认移除"} submitVariant="destructive" onClose={() => setRemoving(null)} onSubmit={remove} />}
    {!members.error && members.data && <GroupCampaignForm base={base} scope={scope} />}
  </section>
}

function AddMemberDialog({ base, onClose, onSaved }: { base: string; onClose: () => void; onSaved: () => void }) {
  const [number, setNumber] = useState("")
  const [buyer, setBuyer] = useState<Buyer | null>(null)
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState("")
  const addRequest = useRef("")
  async function lookup() {
    setBuyer(null)
    setChecking(true)
    setError("")
    try {
      const accountNo = number.trim()
      const { data } = await request<Buyer>({ url: base + "/members/", params: { account_no: accountNo } })
      if (data?.account_no !== accountNo || !Number.isSafeInteger(data.account_id) || data.account_id < 1 ||
          !Number.isSafeInteger(data.business_cycle) || data.business_cycle < 1) {
        throw new Error("暂未核到有效的本店老板身份")
      }
      setBuyer(data)
      addRequest.current = requestId("group-add")
    } catch (cause) {
      setError(errorMessage(cause))
    } finally {
      setChecking(false)
    }
  }
  return <MutationDialog title="添加成员" description="输入本店老板的完整账号编号，核对后再加入。"
    disabled={!buyer || checking} submitText="加入群" onClose={onClose} onSubmit={async () => {
      if (!buyer) return
      await request({ url: base + "/members/", method: "POST", data: { ...buyer, client_request_id: addRequest.current } })
      onSaved()
    }}>
    <div className="space-y-2">
      <Label htmlFor="group-buyer-number">老板账号编号</Label>
      <div className="flex items-center gap-2">
        <Input id="group-buyer-number" maxLength={32} disabled={checking} autoComplete="off" value={number}
          onChange={event => { setNumber(event.target.value); setBuyer(null); setError("") }} />
        <Button type="button" variant="outline" disabled={checking || !number.trim()} onClick={() => void lookup()}>
          {checking ? "核对中…" : "核对老板"}
        </Button>
      </div>
    </div>
    <Feedback message={error} />
    {buyer && <p role="status" className="text-sm">已核对 {buyer.account_no} · 当前周期 {buyer.business_cycle}</p>}
  </MutationDialog>
}

function readGroupIntent(key: string) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || "null")
    if (typeof saved?.client_request_id === "string" && /^[A-Za-z0-9-]{1,64}$/.test(saved.client_request_id)) return saved
  } catch { /* The same open form also keeps the original request in memory. */ }
  return null
}

function restoreCampaign(key: string): CampaignIntent | null {
  const saved = readGroupIntent(key)
  return Number.isSafeInteger(saved?.activity_id) && saved.activity_id > 0
    ? { activity_id: saved.activity_id, client_request_id: saved.client_request_id } : null
}

function GroupCampaignForm({ base, scope }: { base: string; scope: string }) {
  const auth = useAdminAuth()
  const key = `pilot:admin:group-activity:${scope}:${base}`
  const [pending, setPending] = useState<CampaignIntent | null>(() => restoreCampaign(key))
  const [activityPage, setActivityPage] = useState(1)
  const [selection, setSelection] = useState("")
  const [accepted, setAccepted] = useState<number | null>(null)
  const [withdrawing, setWithdrawing] = useState<Activity | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const inFlight = useRef(false)
  const activities = useLoad(() => adminClient.get<Activity[]>("/club/content/", {
    kind: "HOT", archive: 1, page: activityPage,
  }), [activityPage])
  const selected = !activities.error && !activities.loading
    ? activities.data?.find(activity => String(activity.id) === selection) : undefined

  async function send() {
    if (inFlight.current || scope !== `${getStoreSlug()}:${getSession("admin").sessionId}`) return
    const intent = pending ?? (selected && { activity_id: selected.id, client_request_id: requestId("group-activity") })
    if (!intent) return
    inFlight.current = true
    setBusy(true)
    setError("")
    setAccepted(null)
    setPending(intent)
    try { sessionStorage.setItem(key, JSON.stringify(intent)) } catch { /* Retry remains available while this form is open. */ }
    let complete = false
    try {
      const { data } = await request<{ campaign_id: number }>({ url: base + "/campaigns/", method: "POST", data: intent })
      if (!Number.isSafeInteger(data?.campaign_id) || data.campaign_id < 1) throw new Error("批次尚待核对")
      setAccepted(data.campaign_id)
      complete = true
    } catch (cause) {
      // A refused replay can follow a committed first attempt. Keep the original in that case.
      complete = !pending && cause instanceof ApiError && [400, 401, 403, 404, 409].includes(cause.status)
      setError(errorMessage(cause))
    } finally {
      if (complete) {
        setPending(null)
        try { sessionStorage.removeItem(key) } catch { /* A retained request can safely replay its receipt. */ }
      }
      inFlight.current = false
      setBusy(false)
    }
  }

  return <section aria-labelledby="group-campaign-heading" className="space-y-4 rounded-lg border bg-card p-4">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <h3 id="group-campaign-heading" className="font-semibold">群活动</h3>
      {pending && !busy && <p role="status" className="text-sm">活动 #{pending.activity_id} 的发送结果待核，请重试原发送。</p>}
      {accepted !== null && <p role="status" className="text-sm">已受理 · 批次 #{accepted}</p>}
    </div>
    <div className="flex flex-wrap items-end gap-3">
      <div className="min-w-64 space-y-2">
        <Label htmlFor="group-activity-choice">已发布活动</Label>
        <Select disabled={busy || !!pending || activities.loading || !!activities.error} value={selection}
          onValueChange={setSelection}>
          <SelectTrigger id="group-activity-choice" className="w-full">
            <SelectValue placeholder={activities.loading ? "正在读取活动…" : "选择活动"} />
          </SelectTrigger>
          <SelectContent>
            {activities.data?.map(activity => <SelectItem value={String(activity.id)} key={activity.id}>
              {activity.title}
            </SelectItem>)}
          </SelectContent>
        </Select>
      </div>
      {(activityPage > 1 || activities.data?.length === 30) && <>
        <Button variant="outline" disabled={activityPage <= 1 || activities.loading || busy || !!pending}
          onClick={() => { setSelection(""); setActivityPage(page => page - 1) }}>上一页活动</Button>
        <Button variant="outline" disabled={activities.data?.length !== 30 || activities.loading || busy || !!pending}
          onClick={() => { setSelection(""); setActivityPage(page => page + 1) }}>下一页活动</Button>
      </>}
      <Button disabled={busy || (!pending && !selected)} onClick={() => void send()}>
        {busy ? "正在提交…" : pending ? "重试原发送" : "发送活动"}
      </Button>
      {auth.hasPerm("engagement:edit") && <Button variant="outline" actionTone="reject"
        disabled={!selected || busy || !!pending} onClick={() => { if (selected) setWithdrawing(selected) }}>
        下架活动
      </Button>}
    </div>
    <Feedback message={activities.error} retry={activities.reload} />
    {!activities.loading && !activities.error && activities.data?.length === 0 && <p className="text-sm text-muted-foreground">暂无已发布活动。</p>}
    <Feedback message={error} />
    {withdrawing && <MutationDialog title="下架活动" description={`下架「${withdrawing.title}」后，未送通知停止，已收通知仍可查看。`}
      submitText="确认下架" submitVariant="destructive" onClose={() => setWithdrawing(null)} onSubmit={async () => {
        await request({ url: `/club-content/${withdrawing.id}/`, method: "PATCH", data: { is_active: false } })
        setSelection("")
        await activities.reload()
      }} />}
  </section>
}
