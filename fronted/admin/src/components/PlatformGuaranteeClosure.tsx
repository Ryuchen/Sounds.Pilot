import { useMemo, useState } from "react"
import { toast } from "sonner"
import { formatRmb, parseRmbFen, randomUuid, useResource } from "@pilot/shared"
import { formatDateTime } from "@/lib/format"
import { platformRequest, platformSession, type PlatformProfile, type PlatformStore } from "@/lib/platform-session"
import {
  createContractIntent,
  createGuaranteeEventIntent,
  parseContractResult,
  parseGuaranteeEventResult,
  parseGuaranteeSummary,
  parsePlatformWriteIntent,
  platformGuaranteeClosureAccess,
  platformSnapshotMode,
  platformWriteMessage,
  recoverPlatformWrite,
  submitPlatformWrite,
  type GuaranteeContract,
  type GuaranteeEvent,
  type GuaranteeSummary,
  type PlatformWriteContext,
  type PlatformWriteIntent,
  type PlatformWriteResult,
} from "@/lib/platform-guarantee-closure"
import { Feedback, MutationDialog, ReadOnlyNotice } from "@/components/business"
import PlatformClosureSimplePanel from "@/components/PlatformClosureSimplePanel"
import { ReadErrorNotice } from "@/components/page-data-state"
import { PlatformStoreStatus as StoreStatusBadge } from "@/components/PlatformStoreStatus"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Badge } from "@/components/ui/badge"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"

type GuaranteeIntent = Extract<PlatformWriteIntent, { operation: "contract" | "guarantee-event" }>
type StoreTarget = Pick<PlatformStore, "id" | "slug" | "name"> & { status: string }

async function readGuarantee(store: StoreTarget) {
  return parseGuaranteeSummary(await platformRequest<unknown>(`store-management/${store.id}/guarantee`), { storeSlug: store.slug })
}

async function sendGuaranteeWrite(intent: PlatformWriteIntent): Promise<PlatformWriteResult> {
  if (!isGuaranteeIntent(intent)) throw new Error("非保证金写入意图")
  if (intent.operation === "contract") {
    return parseContractResult(await platformRequest<unknown>(`store-management/${intent.storeId}/guarantee`, { method: "PUT", data: intent.payload }), intent)
  }
  return parseGuaranteeEventResult(await platformRequest<unknown>(`store-management/${intent.storeId}/guarantee/events`, { method: "POST", data: intent.payload }), intent)
}

function isGuaranteeIntent(intent: PlatformWriteIntent | null): intent is GuaranteeIntent {
  return !!intent && (intent.operation === "contract" || intent.operation === "guarantee-event")
}

export function PlatformGuaranteeClosureDirectory({ stores, profile, revision }: { stores: PlatformStore[]; profile: PlatformProfile; revision: number }) {
  const [selected, setSelected] = useState<PlatformStore | null>(null)
  const allowed = stores.filter(store => {
    const access = platformGuaranteeClosureAccess(profile, store.slug)
    return access.guaranteeView || access.closureView
  })
  return <section className="saas-section space-y-4" key={`${profile.id}:${revision}`}>
    <div><h2 className="text-lg font-semibold">门店保证金与停业</h2><p className="text-sm text-muted-foreground">按平台账号的门店 scope 核对保证金和停业流程；财务角色不因此获得合同配置或停业管理权限。</p></div>
    {allowed.length ? <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="border-b"><th className="p-2">门店</th><th>状态</th><th>店币</th><th className="text-right">操作</th></tr></thead><tbody>{allowed.map(store => <tr key={store.id} className="border-b last:border-0"><td className="p-2">{store.name}<p className="text-xs text-muted-foreground">{store.slug} · ID {store.id}</p></td><td><StoreStatusBadge value={store.status} /></td><td>{store.currency_name}</td><td className="text-right"><Button size="sm" variant="outline" onClick={() => setSelected(store)}>保证金与停业</Button></td></tr>)}</tbody></table></div> : <p role="status" className="rounded-lg bg-muted/20 p-6 text-center text-sm text-muted-foreground">当前平台授权范围内没有可查看的门店。</p>}
    {selected && <PlatformGuaranteeClosure key={`${selected.id}:${revision}`} store={selected} profile={profile} revision={revision} onClose={() => setSelected(null)} />}
  </section>
}

export default function PlatformGuaranteeClosure({ store, profile, revision, onClose }: { store: StoreTarget; profile: PlatformProfile; revision: number; onClose: () => void }) {
  const session = platformSession()
  const access = platformGuaranteeClosureAccess(profile, store.slug)
  const scopeKey = `${store.id}:${store.slug}:${profile.id}:${session?.sessionId}:${access.scopeSignature}:${revision}`
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}><DialogContent className="max-h-[92dvh] overflow-y-auto sm:max-w-6xl">
    <DialogHeader><DialogTitle>保证金与停业 · {store.name}</DialogTitle><DialogDescription>{store.slug} · 门店 ID {store.id}。金额均为人民币分；资金收付均线下完成后登记凭证，本系统不直接对接银行。</DialogDescription></DialogHeader>
    {session ? <PlatformGuaranteeClosureContent key={scopeKey} store={store} profile={profile} sessionId={session.sessionId} onClose={onClose} /> : <Feedback message="平台登录已失效，请重新登录" />}
  </DialogContent></Dialog>
}

function PlatformGuaranteeClosureContent({ store, profile, sessionId, onClose }: { store: StoreTarget; profile: PlatformProfile; sessionId: string; onClose: () => void }) {
  const access = platformGuaranteeClosureAccess(profile, store.slug)
  const context = useMemo<PlatformWriteContext>(() => ({ storeId: store.id, storeSlug: store.slug, actorId: profile.id, sessionId }), [store.id, store.slug, profile.id, sessionId])
  const storageKey = `pilot:fronted:platform:guarantee-closure:${profile.id}:${sessionId}:${store.id}`
  const restored = useMemo(() => {
    try {
      const intent = typeof sessionStorage === "undefined" ? null : parsePlatformWriteIntent(sessionStorage.getItem(storageKey), context)
      return { intent: isGuaranteeIntent(intent) ? intent : null, error: "" }
    } catch (cause) {
      return { intent: null, error: cause instanceof Error ? cause.message : "待核对请求无法读取" }
    }
  }, [storageKey, context])
  const [pending, setPending] = useState<GuaranteeIntent | null>(restored.intent)
  const [recoveryError, setRecoveryError] = useState(restored.error)
  const [recoveryNotFound, setRecoveryNotFound] = useState(false)
  const [recoveryMessage, setRecoveryMessage] = useState("")
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState("")
  const [writeDenied, setWriteDenied] = useState(false)
  const [guaranteeDenied, setGuaranteeDenied] = useState(false)
  const [tab, setTab] = useState<"guarantee" | "closure">(access.guaranteeView ? "guarantee" : "closure")
  const [editor, setEditor] = useState<"contract" | "event" | null>(null)
  const [compensates, setCompensates] = useState<GuaranteeEvent | null>(null)

  const guarantee = useResource<GuaranteeSummary | null>(
    () => access.guaranteeView && !guaranteeDenied ? readGuarantee(store).catch(cause => { if ((cause as { status?: number })?.status === 403) { setGuaranteeDenied(true); setWriteDenied(true) }; throw cause }) : Promise.resolve(null),
    [store.id, store.slug, access.scopeSignature, guaranteeDenied],
  )
  const canConfigure = access.guaranteeConfigure && !writeDenied && !guaranteeDenied
  const canRecord = access.guaranteeRecord && !writeDenied && !guaranteeDenied
  const guaranteeMode = platformSnapshotMode({ hasSnapshot: !!guarantee.data, loading: guarantee.loading, error: guarantee.error?.message || "" })
  const contract = guarantee.data?.contract || null
  const writeBlocked = !!pending || !!recoveryError || busy

  function saveIntent(intent: PlatformWriteIntent) {
    if (!isGuaranteeIntent(intent)) return
    try { sessionStorage.setItem(storageKey, JSON.stringify(intent)) }
    catch { throw Object.assign(new Error("浏览器无法保存原请求，本次未发送；请允许会话存储后重试"), { localCode: "STORAGE_UNAVAILABLE" }) }
    setPending(intent); setRecoveryError(""); setRecoveryNotFound(false); setRecoveryMessage("")
  }
  function clearIntent() {
    sessionStorage.removeItem(storageKey); setPending(null); setRecoveryNotFound(false); setRecoveryMessage("")
  }
  async function runIntent(intent: PlatformWriteIntent, recovering = false) {
    if (!isGuaranteeIntent(intent)) return
    if (busy || (writeBlocked && !recovering)) return
    setBusy(true); setActionError("")
    try {
      await submitPlatformWrite(intent, { save: saveIntent, send: sendGuaranteeWrite, clear: clearIntent }, { recovering })
      setEditor(null); setCompensates(null)
      if (intent.operation === "contract") toast.success("保证金合同已登记")
      else toast.success("线下凭证已登记；未发起任何外部收付")
      await guarantee.reload()
    } catch (cause) {
      const localCode = (cause as { localCode?: string })?.localCode
      setActionError(localCode === "STORAGE_UNAVAILABLE" ? (cause as Error).message : platformWriteMessage(cause, recovering))
      if ((cause as { status?: number })?.status === 403) setWriteDenied(true)
      if ((cause as { status?: number })?.status === 409) await guarantee.reload()
      throw cause
    } finally { setBusy(false) }
  }
  async function recover() {
    if (!pending || busy || !access.guaranteeView || guaranteeDenied) return
    setBusy(true); setActionError(""); setRecoveryMessage(""); setRecoveryNotFound(false)
    try {
      const result = await recoverPlatformWrite(pending, {
        guarantee: () => readGuarantee(store),
        closure: () => Promise.reject(new Error("停业流程已迁移到停业与结清面板")),
      })
      setRecoveryMessage(result.message || "")
      if (result.status === "FOUND") { clearIntent(); toast.success("已按原请求号找到匹配记录，未重复登记"); await guarantee.reload() }
      else if (result.status === "ALREADY_EXISTS") { clearIntent(); await guarantee.reload() }
      else if (result.status === "NOT_FOUND") { setRecoveryNotFound(true); setRecoveryMessage("只读查询未找到原请求结果。如仍需继续，只能使用原请求号和完整内容重试。") }
    } catch (cause) {
      setActionError(`${cause instanceof Error ? cause.message : "恢复读取失败"}；原请求仍保留，不换号重试。`)
      if ((cause as { status?: number })?.status === 403) setWriteDenied(true)
    } finally { setBusy(false) }
  }
  function openEditor(kind: "contract" | "event", original: GuaranteeEvent | null = null) {
    if (writeBlocked || writeDenied) return
    setActionError(""); setCompensates(original); setEditor(kind)
  }

  return <div className="space-y-4 p-6">
    {writeDenied && <Feedback message="服务端已拒绝当前平台权限，页面中的写入能力已停用。请刷新授权或重新进入。" />}
    {tab === "guarantee" && pending && <section role="alert" className="space-y-3 rounded-xl border border-amber-500/50 bg-amber-500/5 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div><h3 className="font-semibold">保证金写入结果待核</h3><p className="mt-1 break-all font-mono text-xs">{pending.client_request_id}</p></div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={() => void recover()} disabled={busy || !access.guaranteeView || guaranteeDenied}>只读恢复原请求</Button>
          {recoveryNotFound && <Button onClick={() => void runIntent(pending, true)} disabled={busy}>原号原内容重试</Button>}
        </div>
      </div>
      {recoveryMessage && <p className="text-xs text-muted-foreground">{recoveryMessage}</p>}
    </section>}
    <Feedback message={actionError} />
    <Tabs value={tab} onValueChange={value => setTab(value as "guarantee" | "closure")}>
      <TabsList>
        {access.guaranteeView && <TabsTrigger value="guarantee">保证金合同与收退</TabsTrigger>}
        {access.closureView && <TabsTrigger value="closure">停业与结清</TabsTrigger>}
      </TabsList>
    </Tabs>
    {tab === "guarantee" && access.guaranteeView && <section className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div><h3 className="font-semibold">保证金合同额度与线下凭证</h3><p className="text-xs text-muted-foreground">已入账事件不可修改；差错使用方向相反、金额相同的补偿事件。门店保证金未退清会列入停业未结清单。</p></div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" onClick={() => void guarantee.reload()} disabled={guarantee.loading || busy}>刷新保证金</Button>
          {canConfigure && <Button size="sm" variant="outline" onClick={() => openEditor("contract")} disabled={writeBlocked || guaranteeMode !== "ready"}>{contract ? "调整合同额度" : "配置合同额度"}</Button>}
          {canRecord && <Button size="sm" onClick={() => openEditor("event")} disabled={writeBlocked || !contract || guaranteeMode !== "ready"}>登记线下缴纳／退还</Button>}
        </div>
      </div>
      {!access.guaranteeConfigure && !access.guaranteeRecord && <ReadOnlyNotice canEdit={false} subject="保证金合同与收退事件" />}
      <ReadErrorNotice error={guarantee.error?.message} retry={() => void guarantee.reload()} hasSnapshot={!!guarantee.data} />
      {guaranteeMode === "stale" && <p role="status" className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 text-sm">当前保证金为旧快照，合同版本与净额可能已过期，写入已暂停。</p>}
      {guaranteeMode === "loading" ? <p role="status" className="rounded-lg bg-muted/20 p-6 text-sm text-muted-foreground">正在读取本店保证金合同与事件…</p> : guaranteeMode === "error" ? <p className="rounded-lg bg-muted/20 p-6 text-sm text-muted-foreground">保证金尚未读取，金额保持待核，不显示为零。</p> : guarantee.data ? <GuaranteeView summary={guarantee.data} canRecord={canRecord && guaranteeMode === "ready" && !writeBlocked} onCompensate={event => openEditor("event", event)} /> : null}
    </section>}
    {tab === "closure" && access.closureView && <PlatformClosureSimplePanel store={store} profile={profile} onAuthorizationDenied={() => setWriteDenied(true)} />}
    <div className="flex justify-end border-t pt-4"><Button variant="outline" onClick={onClose} disabled={busy}>关闭</Button></div>
    {editor === "contract" && <ContractEditor context={context} contract={contract} onClose={() => setEditor(null)} onSubmit={runIntent} />}
    {editor === "event" && contract && <EventEditor context={context} contract={contract} original={compensates} onClose={() => { setEditor(null); setCompensates(null) }} onSubmit={runIntent} />}
  </div>
}

function money(value: number | null) {
  return value === null ? "待核" : `¥${formatRmb(value)}`
}

function GuaranteeView({ summary, canRecord, onCompensate }: { summary: GuaranteeSummary; canRecord: boolean; onCompensate: (event: GuaranteeEvent) => void }) {
  const contract = summary.contract, publicStatus = summary.public_status
  return <>
    <div className="grid gap-3 md:grid-cols-5">{([["合同应收", contract?.amount_due_fen ?? null], ["累计缴纳", contract?.amount_received_fen ?? null], ["累计退还", contract?.amount_refunded_fen ?? null], ["已收净额", contract?.net_received_fen ?? null], ["剩余应缴", contract?.amount_remaining_fen ?? null]] as Array<[string, number | null]>).map(([label, value]) => <div key={label} className="rounded-lg bg-muted/20 p-3"><p className="text-xs text-muted-foreground">{label}</p><p className="mt-1 text-lg font-semibold">{money(value)}</p></div>)}</div>
    {contract ? <div className="rounded-lg border p-4 text-sm"><div className="flex flex-wrap items-center gap-2"><strong>合同 v{contract.version}</strong><Badge variant="outline">{contract.status}</Badge><span className="text-xs text-muted-foreground">{contract.store_slug}</span></div><dl className="mt-3 grid gap-2 text-xs md:grid-cols-2"><div><dt className="text-muted-foreground">合同 ID</dt><dd className="break-all font-mono">{contract.id}</dd></div><div><dt className="text-muted-foreground">最后更新</dt><dd>{formatDateTime(contract.updated_at)}</dd></div></dl></div> : <p role="status" className="rounded-lg bg-muted/20 p-4 text-sm text-muted-foreground">尚未配置保证金合同应收；金额为待核，而不是零。</p>}
    <div className="rounded-lg border p-3 text-xs"><span className="font-medium">公开公示：{publicStatus.label}</span><span className="ml-2 text-muted-foreground">{publicStatus.status} · 应收 {money(publicStatus.amount_due_fen)} · 净额 {money(publicStatus.net_received_fen)}</span></div>
    <div className="overflow-x-auto"><table className="w-full min-w-[1080px] text-left text-sm"><thead><tr className="border-b text-xs text-muted-foreground"><th className="p-2">业务键 / 方向</th><th>金额</th><th>发生时间</th><th>凭证摘要与安全引用</th><th>合同版本</th><th className="text-right">补偿</th></tr></thead><tbody>{summary.events.map(event => { const compensated = summary.events.some(row => row.compensates_event_id === event.id); return <tr key={event.id} className="border-b last:border-0"><td className="p-2"><span className="font-mono text-xs">{event.business_key}</span><p>{event.direction === "RECEIPT" ? "线下缴纳" : "线下退还"}{event.compensates_event_id ? " · 补偿事件" : ""}</p></td><td>{money(event.amount_fen)}</td><td>{formatDateTime(event.occurred_at)}</td><td className="max-w-64 break-all text-xs"><span title={event.evidence_sha256}>{event.evidence_sha256.slice(0, 12)}…</span><p>{event.evidence_ref}</p></td><td>v{event.contract_version}</td><td className="text-right">{canRecord && !compensated ? <Button size="sm" variant="outline" onClick={() => onCompensate(event)}>登记补偿</Button> : compensated ? <span className="text-xs text-muted-foreground">已有补偿</span> : null}</td></tr> })}{!summary.events.length && <tr><td colSpan={6} className="p-6 text-center text-muted-foreground">暂无收退事件。</td></tr>}</tbody></table></div>
  </>
}

type GuaranteeEditorProps = { context: PlatformWriteContext; onClose: () => void; onSubmit: (intent: PlatformWriteIntent) => Promise<void> }

function ContractEditor({ context, contract, onClose, onSubmit }: GuaranteeEditorProps & { contract: GuaranteeContract | null }) {
  const [amount, setAmount] = useState(contract ? (contract.amount_due_fen / 100).toFixed(2) : ""), [reason, setReason] = useState(""), [source, setSource] = useState(contract?.source_license_contract_id || ""), [reviewed, setReviewed] = useState(false)
  return <MutationDialog title={contract ? `调整合同额度（当前 v${contract.version}）` : "配置保证金合同应收"} description="合同使用 expected_version 并发控制。前端保存本地请求编号用于未知结果恢复。" onClose={onClose} submitText="确认登记合同应收" confirmDiscard disabled={!reviewed || !/^\d+(?:\.\d{1,2})?$/.test(amount) || !reason.trim()} onSubmit={async () => {
    await onSubmit(createContractIntent(context, { amountDueFen: parseRmbFen(amount), expectedVersion: contract?.version || 0, reason, sourceLicenseContractId: source.trim() || null }, randomUuid()))
  }}><div className="grid gap-4 md:grid-cols-2"><label className="space-y-2 text-sm"><span>合同应收（人民币元）</span><Input value={amount} onChange={event => setAmount(event.target.value)} inputMode="decimal" placeholder="0.00" /></label><label className="space-y-2 text-sm"><span>来源 License 合同 UUID（选填）</span><Input value={source} onChange={event => setSource(event.target.value)} className="font-mono" /></label><label className="space-y-2 text-sm md:col-span-2"><span>变更原因</span><Textarea value={reason} onChange={event => setReason(event.target.value)} maxLength={200} /></label></div><label className="flex items-start gap-2 text-sm"><input type="checkbox" checked={reviewed} onChange={event => setReviewed(event.target.checked)} className="mt-1 size-4 accent-primary" />已核对门店、合同额度和来源；应收不得低于已收净额</label></MutationDialog>
}

function EventEditor({ context, original, onClose, onSubmit }: GuaranteeEditorProps & { contract: GuaranteeContract; original: GuaranteeEvent | null }) {
  const [businessKey, setBusinessKey] = useState(""), [direction, setDirection] = useState<"RECEIPT" | "REFUND">(original ? original.direction === "RECEIPT" ? "REFUND" : "RECEIPT" : "RECEIPT"), [amount, setAmount] = useState(original ? (original.amount_fen / 100).toFixed(2) : ""), [occurredAt, setOccurredAt] = useState(""), [digest, setDigest] = useState(""), [reference, setReference] = useState(""), [reviewed, setReviewed] = useState(false)
  return <MutationDialog title={original ? "登记补偿事件" : "登记线下缴纳／退还凭证"} description="只登记线下事实和凭证摘要，不发起或确认外部收付结果。" onClose={onClose} submitText="确认登记线下凭证" confirmDiscard disabled={!reviewed || !businessKey.trim() || !/^\d+(?:\.\d{1,2})?$/.test(amount) || parseRmbFen(amount) <= 0 || !occurredAt || !/^[0-9a-fA-F]{64}$/.test(digest.trim()) || !reference.trim()} onSubmit={async () => {
    await onSubmit(createGuaranteeEventIntent(context, { businessKey: businessKey.trim(), direction, amountFen: parseRmbFen(amount), occurredAt: new Date(occurredAt).toISOString(), evidenceSha256: digest, evidenceRef: reference, compensatesEventId: original?.id || null }, randomUuid()))
  }}><div className="grid gap-4 md:grid-cols-2"><label className="space-y-2 text-sm"><span>本店业务键（唯一）</span><Input value={businessKey} onChange={event => setBusinessKey(event.target.value)} maxLength={80} className="font-mono" /></label><label className="space-y-2 text-sm"><span>收退方向</span><select className="h-10 w-full rounded-md border bg-background px-3" value={direction} disabled={!!original} onChange={event => setDirection(event.target.value as "RECEIPT" | "REFUND")}><option value="RECEIPT">线下缴纳</option><option value="REFUND">线下退还</option></select></label><label className="space-y-2 text-sm"><span>金额（人民币元）</span><Input value={amount} readOnly={!!original} onChange={event => setAmount(event.target.value)} inputMode="decimal" /></label><label className="space-y-2 text-sm"><span>实际发生时间</span><Input type="datetime-local" value={occurredAt} onChange={event => setOccurredAt(event.target.value)} /></label><label className="space-y-2 text-sm md:col-span-2"><span>凭证 SHA-256</span><Input value={digest} onChange={event => setDigest(event.target.value)} maxLength={64} className="font-mono" /></label><label className="space-y-2 text-sm md:col-span-2"><span>安全引用（不得包含银行账号）</span><Input value={reference} onChange={event => setReference(event.target.value)} maxLength={200} className="font-mono" placeholder="offline:2026/12/receipt-0001" /></label></div>{original && <p className="rounded-lg bg-muted/20 p-3 text-xs text-muted-foreground">补偿原事件 {original.business_key}：方向相反、金额相同；原事件不可修改。</p>}<label className="flex items-start gap-2 text-sm"><input type="checkbox" checked={reviewed} onChange={event => setReviewed(event.target.checked)} className="mt-1 size-4 accent-primary" />已核对原始线下凭证与金额；登记不代表银行返回结果</label></MutationDialog>
}
