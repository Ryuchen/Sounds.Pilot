import { useCallback, useEffect, useState } from "react"
import { toast } from "sonner"
import { formatRmb, randomUuid } from "@pilot/shared"
import { platformRequest, type PlatformProfile } from "@/lib/platform-session"
import { platformGuaranteeClosureAccess } from "@/lib/platform-guarantee-closure"
import {
  buildConfirmCardBody,
  buildConfirmRefundBody,
  buildStartClosureBody,
  canStartClosure,
  canWithdrawClosure,
  closureReasonLabels,
  CLOSURE_REASON_CATEGORIES,
  closureStatusLabel,
  closureWriteErrorMessage,
  isUncertainClosureWriteError,
  parseCardRefundPage,
  parseClosureChecklist,
  parseClosureState,
  parseRefundPage,
  parseStoredPendingRetry,
  refundStatusLabel,
  type CardRefundRow,
  type ClosureChecklist,
  type ClosureStateInfo,
  type PendingClosureWrite,
  type RefundRow,
  type CardRefundPage,
  type RefundPage,
} from "@/lib/platform-closure-simple"
import { Feedback, MutationDialog, ReadOnlyNotice, Status } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"

type StoreTarget = { id: number; slug: string; name: string }

type DialogTarget =
  | { kind: "start" }
  | { kind: "withdraw" }
  | { kind: "clear-noncash" }
  | { kind: "finalize" }
  | { kind: "refund"; row: RefundRow }
  | { kind: "card"; row: CardRefundRow }
  | null

function rmb(fen: number | null): string {
  return fen === null ? "待核" : `¥${formatRmb(fen)}`
}

export default function PlatformClosureSimplePanel({ store, profile, onAuthorizationDenied }: {
  store: StoreTarget
  profile: PlatformProfile
  onAuthorizationDenied?: () => void
}) {
  const access = platformGuaranteeClosureAccess(profile, store.slug)
  const canManage = access.closureManage
  const [closure, setClosure] = useState<ClosureStateInfo | null>(null)
  const [checklist, setChecklist] = useState<ClosureChecklist | null>(null)
  const [refunds, setRefunds] = useState<RefundPage | null>(null)
  const [cards, setCards] = useState<CardRefundPage | null>(null)
  const [loading, setLoading] = useState(true)
  const [readError, setReadError] = useState("")
  const [busy, setBusy] = useState(false)
  const [dialog, setDialog] = useState<DialogTarget>(null)
  const [refundPage, setRefundPage] = useState(1)
  const [cardPage, setCardPage] = useState(1)
  const storageKey = `pilot:closure-pending-retry:${store.id}:${store.slug}`
  const [pendingRetry, setPendingRetryState] = useState<PendingClosureWrite | null>(() => {
    try { return parseStoredPendingRetry(sessionStorage.getItem(storageKey)) } catch { return null }
  })
  const setPendingRetry = useCallback((next: PendingClosureWrite | null) => {
    setPendingRetryState(next)
    try {
      if (next) sessionStorage.setItem(storageKey, JSON.stringify(next))
      else sessionStorage.removeItem(storageKey)
    } catch { /* 会话存储不可用时仍保留内存态 */ }
  }, [storageKey])

  const basePath = `store-management/${store.id}/closure` as const

  const applySnapshot = useCallback((next: {
    closure: ClosureStateInfo
    checklist: ClosureChecklist
    refunds: RefundPage | null
    cards: CardRefundPage | null
  }) => {
    setClosure(next.closure)
    setChecklist(next.checklist)
    setRefunds(next.refunds)
    setCards(next.cards)
    setReadError("")
  }, [])

  const fetchSnapshot = useCallback(async () => {
    const [closureRaw, checklistRaw] = await Promise.all([
      platformRequest<unknown>(basePath),
      platformRequest<unknown>(`${basePath}/settlement-readiness`),
    ])
    const nextClosure = parseClosureState(closureRaw)
    let nextRefunds: RefundPage | null = null
    let nextCards: CardRefundPage | null = null
    if (nextClosure.status === "SETTLEMENT_PENDING" || nextClosure.status === "FINALIZED") {
      const [refundsRaw, cardsRaw] = await Promise.all([
        platformRequest<unknown>(`${basePath}/refunds?page=${refundPage}&page_size=50`),
        platformRequest<unknown>(`${basePath}/cards?page=${cardPage}&page_size=50`),
      ])
      nextRefunds = parseRefundPage(refundsRaw)
      nextCards = parseCardRefundPage(cardsRaw)
    }
    return { closure: nextClosure, checklist: parseClosureChecklist(checklistRaw), refunds: nextRefunds, cards: nextCards }
  }, [basePath, refundPage, cardPage])

  useEffect(() => {
    let active = true
    fetchSnapshot().then(next => {
      if (!active) return
      applySnapshot(next)
      setLoading(false)
    }, cause => {
      if (!active) return
      setReadError(closureWriteErrorMessage(cause))
      setLoading(false)
    })
    return () => { active = false }
  }, [fetchSnapshot, applySnapshot])

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      applySnapshot(await fetchSnapshot())
    } catch (cause) {
      if ((cause as { status?: number })?.status === 403) onAuthorizationDenied?.()
      setReadError(closureWriteErrorMessage(cause))
    } finally {
      setLoading(false)
    }
  }, [fetchSnapshot, applySnapshot, onAuthorizationDenied])

  async function sendWrite(write: PendingClosureWrite) {
    setBusy(true)
    try {
      await platformRequest<unknown>(write.path, { method: "POST", data: write.body })
      toast.success(`${write.label}已提交并确认`)
      setPendingRetry(null)
      setDialog(null)
    } catch (cause) {
      if ((cause as { status?: number })?.status === 403) onAuthorizationDenied?.()
      if (isUncertainClosureWriteError(cause)) {
        setPendingRetry(write)
        setDialog(null)
      } else {
        setPendingRetry(null)
      }
      throw cause
    } finally {
      setBusy(false)
      await reload().catch(() => undefined)
    }
  }

  async function retryPending() {
    if (!pendingRetry || busy) return
    try {
      await sendWrite(pendingRetry)
    } catch {
      // sendWrite 已记录待核对状态并刷新列表，保持提示不关闭。
    }
  }

  const activeClosing = closure?.status === "NOTICE_ACTIVE" || closure?.status === "SETTLEMENT_PENDING"
  const finalized = closure?.status === "FINALIZED"

  return <div className="space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex flex-wrap items-center gap-2">
        {closure && <Status value={closure.status} label={closureStatusLabel(closure.status)} tone={finalized ? "muted" : activeClosing ? "warning" : "muted"} />}
        {closure && <BadgeLabel status={closure.storeStatus} />}
      </div>
      <Button size="sm" variant="outline" disabled={busy || loading} onClick={() => { void reload() }}>刷新全部状态</Button>
    </div>
    {!canManage && <ReadOnlyNotice canEdit={false} subject="停业流程与退款" />}
    {readError && <Feedback message={readError} retry={() => void reload()} />}
    {pendingRetry && <section role="alert" className="space-y-2 rounded-lg border border-amber-500/50 bg-amber-500/5 p-3 text-sm">
      <p className="font-medium">「{pendingRetry.label}」操作结果未确认</p>
      <p className="text-xs text-muted-foreground">为避免重复退款或重复结清，请先用原请求编号重试，或只读刷新核对结果；不要换请求号重复提交。请求号：{String(pendingRetry.body.client_request_id || "")}</p>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" onClick={() => void retryPending()} disabled={busy}>原请求号重试</Button>
        <Button size="sm" variant="outline" onClick={() => void reload()} disabled={busy}>只读刷新核对</Button>
      </div>
    </section>}
    {loading && !closure ? <p role="status" className="rounded-lg bg-muted/20 p-6 text-sm text-muted-foreground">正在读取停业结清状态…</p> : null}

    {closure && <section className="space-y-3 rounded-lg border p-4">
      <h3 className="font-semibold">第 1 步：发起停业（或撤销停业恢复营业）</h3>
      <p className="text-xs text-muted-foreground">发起后本店立即停止新下单、新预约、新充值，已付订单照常履约和售后。默认 0 天即发起即进入结清；也可设 0–30 天公示期。未完成停业前可随时撤销，冻结退款会自动解冻退回原钱包。</p>
      {closure.reason && <p className="rounded bg-muted/30 p-2 text-xs">当前原因：{closure.reason}</p>}
      <div className="flex flex-wrap gap-2">
        {canManage && canStartClosure(closure, canManage) && <Button size="sm" variant="destructive" disabled={busy || !!pendingRetry} onClick={() => setDialog({ kind: "start" })}>发起停业</Button>}
        {canManage && canWithdrawClosure(closure, canManage) && <Button size="sm" variant="outline" disabled={busy || !!pendingRetry} onClick={() => setDialog({ kind: "withdraw" })}>撤销停业恢复营业</Button>}
        {activeClosing && <span className="text-xs text-muted-foreground">当前已停止新增业务。</span>}
        {finalized && <span className="text-xs text-muted-foreground">已完成停业，用户可用原账号正常登录查看历史记录。</span>}
      </div>
    </section>}

    {closure && (closure.status === "SETTLEMENT_PENDING" || finalized) && <section className="space-y-4 rounded-lg border p-4">
      <h3 className="font-semibold">第 2 步：登记线下本金退款与清理非现金</h3>
      <p className="text-xs text-muted-foreground">先在线下完成人民币转账，再在此一步登记外部凭证号（金额按系统核算的原本金自动填入，重复点击不重复退款）。赠送、积分等非现金权益可点下方按钮清理，或留到完成停业时自动清理。</p>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong className="text-sm">老板钱包可退本金</strong>
        {canManage && <Button size="sm" variant="outline" disabled={busy || !!pendingRetry} onClick={() => setDialog({ kind: "clear-noncash" })}>
          一键清理赠送/积分等非现金（待清 {checklist?.noncash.pendingAccounts ?? 0} 户）
        </Button>}
      </div>
      <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-sm">
        <thead><tr className="border-b text-xs text-muted-foreground"><th className="py-2">老板</th><th>可退本金（人民币）</th><th>赠送/赔付等非现金</th><th>状态</th><th className="text-right">操作</th></tr></thead>
        <tbody>{(refunds?.list || []).map(row => <tr key={row.accountId} className="border-b last:border-0">
          <td className="py-2">{row.label}<p className="text-xs text-muted-foreground">ID {row.accountId}</p></td>
          <td>{row.status === "PAID" || row.status === "TAIL_SETTLED" ? rmb(row.paidFen) : rmb(row.refundFen)}</td>
          <td>{row.giftUnits === null ? "待核" : `${row.giftUnits} 单位`}</td>
          <td><BadgeLabel text={refundStatusLabel(row.status)} /></td>
          <td className="space-x-2 text-right">
            {canManage && (row.status === "READY_TO_PREPARE" || row.status === "FROZEN") && <>
              <Button size="sm" disabled={busy || !!pendingRetry} onClick={() => setDialog({ kind: "refund", row })}>{row.status === "FROZEN" ? "确认已打款" : "登记线下退款"}</Button>
              {row.caseId && <Button size="sm" variant="outline" disabled={busy || !!pendingRetry} onClick={() => void doReleaseRefund(row)}>撤销冻结</Button>}
            </>}
          </td>
        </tr>)}{!refunds?.list.length && <tr><td colSpan={5} className="py-4 text-center text-xs text-muted-foreground">本店暂无老板账户记录。</td></tr>}</tbody>
      </table></div>

      <div className="pt-2"><strong className="text-sm">店存卡未消费本金</strong></div>
      <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-sm">
        <thead><tr className="border-b text-xs text-muted-foreground"><th className="py-2">店存卡 / 持卡人</th><th>卡内本金单位</th><th>预计实退</th><th>状态</th><th className="text-right">操作</th></tr></thead>
        <tbody>{(cards?.list || []).map(row => <tr key={row.cardId} className="border-b last:border-0">
          <td className="py-2">{row.productName}<p className="text-xs text-muted-foreground">{row.bossLabel} · 卡 #{row.cardId}</p></td>
          <td>{row.principalHundredths}</td>
          <td>{row.status === "CLOSED_REFUNDED" ? "已结案" : rmb(row.refundFen)}</td>
          <td><BadgeLabel text={refundStatusLabel(row.status)} /></td>
          <td className="space-x-2 text-right">
            {canManage && (row.status === "READY_TO_REFUND" || row.status === "FROZEN") && <>
              <Button size="sm" disabled={busy || !!pendingRetry} onClick={() => setDialog({ kind: "card", row })}>{row.status === "FROZEN" ? "确认已打款" : "登记线下退卡"}</Button>
              {row.caseId && row.status === "FROZEN" && <Button size="sm" variant="outline" disabled={busy || !!pendingRetry} onClick={() => void doReleaseCard(row)}>撤销退卡</Button>}
            </>}
          </td>
        </tr>)}{!cards?.list.length && <tr><td colSpan={5} className="py-4 text-center text-xs text-muted-foreground">本店暂无店存卡。</td></tr>}</tbody>
      </table></div>
    </section>}

    {closure?.status === "NOTICE_ACTIVE" && <p className="rounded-lg border bg-muted/20 p-4 text-xs text-muted-foreground">当前处于停业公示等待期：已停止新增业务，公示期满自动进入可退款结清阶段，也可点上方「撤销停业恢复营业」。退款登记在结清阶段开放。</p>}

    {(closure?.status === "SETTLEMENT_PENDING" || finalized) && <div className="flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
      <div className="flex items-center gap-2"><span>老板本金分页：第 {refundPage} 页（共 {refunds?.total ?? 0} 户）</span>
        <Button size="sm" variant="outline" disabled={busy || refundPage <= 1} onClick={() => setRefundPage(p => Math.max(1, p - 1))}>上一页</Button>
        <Button size="sm" variant="outline" disabled={busy || !refunds?.hasMore} onClick={() => setRefundPage(p => p + 1)}>下一页</Button>
      </div>
      <div className="flex items-center gap-2"><span>店存卡分页：第 {cardPage} 页（共 {cards?.total ?? 0} 张）</span>
        <Button size="sm" variant="outline" disabled={busy || cardPage <= 1} onClick={() => setCardPage(p => Math.max(1, p - 1))}>上一页</Button>
        <Button size="sm" variant="outline" disabled={busy || !cards?.hasMore} onClick={() => setCardPage(p => p + 1)}>下一页</Button>
      </div>
    </div>}

    {closure && activeClosing && checklist && <section className="space-y-3 rounded-lg border p-4">
      <h3 className="font-semibold">第 3 步：核对未结事项并完成停业</h3>
      <div className="grid gap-2 md:grid-cols-2">
        {checklist.items.map(item => <div key={item.code} className={`rounded border p-2 text-xs ${item.count > 0 ? "border-amber-500/50" : ""}`}>
          <div className="flex items-center justify-between"><span>{item.label}</span><strong className={item.count > 0 ? "text-destructive" : "text-green-700"}>{item.count > 0 ? `${item.count} 项` : "已清"}</strong></div>
          {item.count > 0 && item.blockingCodes.length > 0 && <p className="mt-1 break-all text-muted-foreground">{item.blockingCodes.join(", ")}</p>}
        </div>)}
      </div>
      <p className="text-xs text-muted-foreground">剩余赠送/积分/赔付余额与未核销会员权益会在完成停业时自动作废清零并逐笔写账。完成后门店状态变为已停用，所有人只能用原账号登录查看历史，不能做任何业务写入。</p>
      {canManage && <div className="flex items-center gap-3">
        <Button disabled={busy || !checklist.canFinalize || !!pendingRetry} onClick={() => setDialog({ kind: "finalize" })}>完成停业结清</Button>
        {!checklist.canFinalize && <span className="text-xs text-muted-foreground">仍有未结事项（共 {checklist.totalBlockers} 项），清完后才能关闭门店。</span>}
      </div>}
    </section>}

    {finalized && <Feedback message="本店已完成停业结清：业务写入已全部关闭，老板、陪玩可用原账号密码+短信/验证器登录查看历史订单、钱包流水和退款记录。" />}

    {dialog?.kind === "start" && <StartClosureDialog busy={busy} onClose={() => setDialog(null)} onSubmit={async body => {
      await sendWrite({ label: "发起停业", path: basePath, body })
    }} />}
    {dialog?.kind === "withdraw" && <ReasonDialog title="撤销停业并恢复营业" description="撤销后门店立即恢复新增业务；所有尚未实付的冻结退款单会自动解冻退回原钱包。" submitText="确认撤销停业" onClose={() => setDialog(null)} onSubmit={async reason => {
      await sendWrite({ label: "撤销停业", path: `${basePath}/withdraw`, body: { reason, client_request_id: randomUuid() } })
    }} />}
    {dialog?.kind === "clear-noncash" && <ReasonDialog title="清理非现金余额" description="立即把全店剩余赠送、赔付余额和积分作废清零并写账本流水，同时核销未交付的会员权益记录。不会动老板剩余可退本金。" submitText="确认清理" onClose={() => setDialog(null)} onSubmit={async reason => {
      await sendWrite({ label: "清理非现金权益", path: `${basePath}/clear-noncash`, body: { reason, client_request_id: randomUuid() } })
    }} />}
    {dialog?.kind === "finalize" && <ReasonDialog title="完成停业结清" description="确认完成停业后，门店永久停止业务写入；剩余非现金权益自动清零留账，原账号保留历史查询。此操作不可撤销。" submitText="确认完成停业" destructive onClose={() => setDialog(null)} onSubmit={async reason => {
      await sendWrite({ label: "完成停业结清", path: `${basePath}/finalize`, body: { reason, client_request_id: randomUuid() } })
    }} />}
    {dialog?.kind === "refund" && <OfflineProofDialog
      title={`登记老板本金退款 · ${dialog.row.label}`}
      expectedLabel={dialog.row.refundFen === 0 ? "应退本金不足人民币一分（0 分），无需线下转账，确认后尾差归店结清" : `系统核算应退：${rmb(dialog.row.refundFen)}（将按此金额快照提交，服务端锁内复核）`}
      allowEmpty={dialog.row.refundFen === 0}
      onClose={() => setDialog(null)}
      onSubmit={async reference => {
        await sendWrite({
          label: "登记老板线下退款",
          path: `${basePath}/refunds/confirm-offline`,
          body: buildConfirmRefundBody(dialog.row.accountId, reference, randomUuid(), dialog.row.refundFen, dialog.row.businessCycle),
        })
      }}
    />}
    {dialog?.kind === "card" && <OfflineProofDialog
      title={`登记店存卡退卡 · 卡 #${dialog.row.cardId}`}
      expectedLabel={`卡内本金预计折退：${rmb(dialog.row.refundFen)}（默认无手续费，将按此金额快照提交）`}
      onClose={() => setDialog(null)}
      onSubmit={async reference => {
        await sendWrite({
          label: "登记店存卡线下退款",
          path: `${basePath}/cards/confirm-offline`,
          body: buildConfirmCardBody(dialog.row.cardId, reference, randomUuid(), dialog.row.refundFen),
        })
      }}
    />}
  </div>

  async function doReleaseRefund(row: RefundRow) {
    if (!row.caseId || busy) return
    try {
      await sendWrite({
        label: "撤销退款冻结",
        path: `${basePath}/returns/${row.caseId}/release`,
        body: { reason: "管理员在闭店面板撤销未付退款", client_request_id: randomUuid() },
      })
    } catch { /* 错误已由面板提示或进入待核对恢复 */ }
  }

  async function doReleaseCard(row: CardRefundRow) {
    if (!row.caseId || busy) return
    try {
      await sendWrite({
        label: "撤销店存卡退卡冻结",
        path: `${basePath}/cards/${row.caseId}/release`,
        body: { reason: "管理员在闭店面板撤销未付退卡", client_request_id: randomUuid() },
      })
    } catch { /* 同上 */ }
  }
}

function BadgeLabel({ status, text: label }: { status?: string; text?: string }) {
  return <span className="inline-flex items-center rounded border px-2 py-0.5 text-xs text-muted-foreground">{label || status}</span>
}

function StartClosureDialog({ onClose, onSubmit }: { busy: boolean; onClose: () => void; onSubmit: (body: Record<string, unknown>) => Promise<void> }) {
  const [category, setCategory] = useState<string>("OPERATOR_REQUEST")
  const [reason, setReason] = useState("")
  const [days, setDays] = useState("0")
  const validDays = /^\d+$/.test(days.trim()) && Number(days) <= 30
  const requestId = useState(() => randomUuid())[0]
  return <MutationDialog
    title="发起停业"
    description="发起后立即停止新增下单、预约与充值。默认 0 天即进入结清；如需保留公示期可填 1–30 天，到期自动可结清，无需再手动确认到期。"
    submitText="确认发起停业"
    submitVariant="destructive"
    confirmDiscard
    disabled={!reason.trim() || !validDays}
    onClose={onClose}
    onSubmit={() => onSubmit(buildStartClosureBody(category, reason, Number(days), requestId))}
  >
    <label className="space-y-2 text-sm"><span>原因类别</span>
      <select className="h-10 w-full rounded-md border bg-background px-3" value={category} onChange={e => setCategory(e.target.value)}>
        {CLOSURE_REASON_CATEGORIES.map(c => <option key={c} value={c}>{closureReasonLabels[c]}</option>)}
      </select>
    </label>
    <label className="space-y-2 text-sm"><span>原因（最多 500 字）</span><Textarea value={reason} maxLength={500} onChange={e => setReason(e.target.value)} /></label>
    <label className="space-y-2 text-sm"><span>公示等待天数（0–30，默认 0 立即停业）</span><Input value={days} inputMode="numeric" onChange={e => setDays(e.target.value)} /></label>
  </MutationDialog>
}

function ReasonDialog({ title, description, submitText, destructive, onClose, onSubmit }: {
  title: string
  description: string
  submitText: string
  destructive?: boolean
  onClose: () => void
  onSubmit: (reason: string) => Promise<void>
}) {
  const [reason, setReason] = useState("")
  return <MutationDialog
    title={title} description={description} submitText={submitText}
    submitVariant={destructive ? "destructive" : "default"}
    confirmDiscard disabled={!reason.trim()} onClose={onClose} onSubmit={() => onSubmit(reason)}
  >
    <label className="space-y-2 text-sm"><span>原因（必填，最多 500 字）</span><Textarea value={reason} maxLength={500} onChange={e => setReason(e.target.value)} /></label>
  </MutationDialog>
}

function OfflineProofDialog({ title, expectedLabel, allowEmpty, onClose, onSubmit }: {
  title: string
  expectedLabel: string
  allowEmpty?: boolean
  onClose: () => void
  onSubmit: (reference: string) => Promise<void>
}) {
  const [reference, setReference] = useState("")
  return <MutationDialog
    title={title} description={`${expectedLabel}。请在线下真实转账完成后填写银行或转账流水号；同一凭证号只能退款一次。`}
    submitText={allowEmpty ? "确认零实付尾差结清" : "确认已线下打款并登记"} confirmDiscard
    disabled={!allowEmpty && (!reference.trim() || reference.trim().length < 4)}
    onClose={onClose} onSubmit={() => onSubmit(reference)}
  >
    <label className="space-y-2 text-sm"><span>线下转账外部凭证号</span><Input value={reference} maxLength={120} placeholder="例如银行电子回单号或交易单号" onChange={e => setReference(e.target.value)} /></label>
    <p className="text-xs text-muted-foreground">登记人身份、实付人民币分和凭证摘要会自动留痕；本系统不直接调用银行打款。</p>
  </MutationDialog>
}
