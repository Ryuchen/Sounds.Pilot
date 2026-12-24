import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react"
import { apiErrorMessage, formatDateTime, formatRmbFen, randomUuid, useResource } from "@pilot/shared"
import { MutationDialog, Status } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import {
  PLATFORM_AUTHORIZATION_DENIED_EVENT, PlatformRequestError, PlatformSessionError,
  platformMutationResultUnknown, platformRequest, platformSession,
  type PlatformProfile, type PlatformStore,
} from "@/lib/platform-session"
import {
  LICENSE_CONTRACT_STATUS_LABELS, billingScopeAllowed, buildDuePayload, buildReceiptPayload,
  buildVoidPayload, dueInputError, latestAuditEventId, licenseBillingAccess, licenseContractPath,
  licenseContractReceiptsPath, licenseReceiptVoidPath, parseLicenseContractDetail,
  parseLicenseContractUpdateResult, parseLicenseReceiptResult, parseLicenseReceiptVoidResult,
  parsePendingMarker, parseYuanTextToFen, pendingMarkerKey, receiptInputError, validLicenseTarget, verifyPendingMarker,
  voidInputError,
  type BillingScope, type DueForm, type DuePayload, type LicenseAuditEvent, type LicenseContractDetail,
  type LicenseContractStatus, type LicensePendingMarker, type LicenseReceipt, type ReceiptForm,
  type ReceiptPayload,
} from "@/lib/platform-license-billing"

type ConfirmState =
  | { kind: "due"; payload: DuePayload; baselineAuditId: number }
  | { kind: "receipt"; payload: ReceiptPayload }
  | { kind: "void"; receipt: LicenseReceipt }

const EMPTY_DUE: DueForm = { amountYuan: "", reason: "" }
const EMPTY_RECEIPT: ReceiptForm = { amountYuan: "", receivedOn: "", note: "" }

function storageNow(): Storage | null {
  return typeof sessionStorage === "undefined" ? null : sessionStorage
}
function readPendingSnapshot(scope: BillingScope): { marker: LicensePendingMarker | null; error: string } {
  const storage = storageNow()
  if (!storage) return { marker: null, error: "" }
  try {
    return { marker: parsePendingMarker(storage.getItem(pendingMarkerKey(scope)), scope), error: "" }
  } catch (cause) {
    return { marker: null, error: apiErrorMessage(cause) }
  }
}
function isAccessLost(cause: unknown): boolean {
  return cause instanceof PlatformSessionError ||
    (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403))
}
async function requestScoped<T>(
  scope: BillingScope, path: Parameters<typeof platformRequest>[0],
  options: Parameters<typeof platformRequest>[1], write: boolean,
): Promise<T> {
  if (!billingScopeAllowed(scope, platformSession())) {
    throw new PlatformSessionError("平台登录或授权已变化，请重新进入。")
  }
  const result = await platformRequest<T>(path, options)
  if (!billingScopeAllowed(scope, platformSession())) {
    if (write) throw new Error("平台登录或授权已变化，操作结果尚未确认，请重新登录后核对原合同。")
    throw new PlatformSessionError("平台登录或授权已变化，请重新进入。")
  }
  return result
}
function statusTone(status: LicenseContractStatus): "success" | "warning" | "primary" {
  return status === "PAID" ? "success" : status === "UNPAID" ? "warning" : "primary"
}
function auditText(event: LicenseAuditEvent): string {
  if (event.action === "license.contract_amount_changed") {
    return `合同应收 ¥${formatRmbFen(event.detail.before_fen)} → ¥${formatRmbFen(event.detail.after_fen)}；原因：${event.detail.reason}`
  }
  if (event.action === "license.receipt_recorded") {
    return `登记线下到账 ¥${formatRmbFen(event.detail.amount_fen)}（到账日 ${event.detail.received_on}）${event.detail.note ? `；备注：${event.detail.note}` : ""}；收据 ${event.target_id}`
  }
  return `作废收据 ${event.target_id}；原因：${event.detail.reason}`
}
function pendingTitle(marker: LicensePendingMarker): string {
  return marker.kind === "due" ? "调整合同应收" : marker.kind === "receipt" ? "登记线下到账" : "作废收据"
}
function LicenseBillingFrame({ onBack, busy = false, meta, actions, children }: {
  onBack: () => void; busy?: boolean; meta?: ReactNode; actions?: ReactNode; children: ReactNode
}) {
  const titleId = useId()
  return (
    <section className="min-w-0 space-y-3" aria-labelledby={titleId}>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b pb-3">
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
          <h2 id={titleId} className="text-base leading-6 font-semibold">授权合同</h2>
          {meta}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {actions}
          <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onBack}>返回授权列表</Button>
        </div>
      </div>
      {children}
    </section>
  )
}

export function PlatformLicenseBilling({
  profile, store, contractId, onBack,
}: {
  profile: PlatformProfile; store: PlatformStore; contractId: string; onBack: () => void
}) {
  const session = platformSession()
  if (!validLicenseTarget(store, contractId)) {
    return <LicenseBillingFrame onBack={onBack}>
      <p role="alert" className="text-sm text-destructive">当前门店或合同标识无效，未读取授权合同。</p>
    </LicenseBillingFrame>
  }
  if (!session || !licenseBillingAccess(profile) || session.profile.id !== profile.id ||
      !licenseBillingAccess(session.profile)) {
    return <LicenseBillingFrame onBack={onBack}>
      <p role="alert" className="text-sm text-destructive">
        仅同一平台登录会话中的全局平台超级管理员可管理授权合同，请重新登录或刷新授权。
      </p>
    </LicenseBillingFrame>
  }
  return <LicenseBillingWorkspace
    key={`${session.sessionId}:${session.profile.id}:${store.id}:${store.slug}:${contractId}`}
    actorId={profile.id} sessionId={session.sessionId} store={store} contractId={contractId} onBack={onBack}
  />
}

function LicenseBillingWorkspace({
  actorId, sessionId, store, contractId, onBack,
}: {
  actorId: string; sessionId: string; store: PlatformStore; contractId: string; onBack: () => void
}) {
  const fieldId = useId()
  const mounted = useRef(true)
  const working = useRef(false)
  const scope = useMemo<BillingScope>(
    () => ({ actorId, sessionId, storeId: store.id, storeSlug: store.slug, contractId }),
    [actorId, sessionId, store.id, store.slug, contractId],
  )
  const markerKey = pendingMarkerKey(scope)
  const [restored] = useState(() => readPendingSnapshot(scope))
  const markerError = restored.error
  const [pending, setPending] = useState<LicensePendingMarker | null>(restored.marker)
  const [pendingNote, setPendingNote] = useState("")
  const [pendingCanClear, setPendingCanClear] = useState(false)
  const [busy, setBusy] = useState(false)
  const [denied, setDenied] = useState(false)
  const [notice, setNotice] = useState("")
  const [error, setError] = useState("")
  const [confirm, setConfirm] = useState<ConfirmState | null>(null)
  const [dueForm, setDueForm] = useState<DueForm>({ ...EMPTY_DUE })
  const [dueTouched, setDueTouched] = useState(false)
  const [receiptForm, setReceiptForm] = useState<ReceiptForm>({ ...EMPTY_RECEIPT })
  const [receiptTouched, setReceiptTouched] = useState(false)
  const [voidReason, setVoidReason] = useState("")
  const [voidTouched, setVoidTouched] = useState(false)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useEffect(() => {
    const onDenied = () => setDenied(true)
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, onDenied)
    return () => globalThis.removeEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, onDenied)
  }, [])

  const detail = useResource<LicenseContractDetail | null>(async () => {
    if (denied) return null
    try {
      const raw = await requestScoped<unknown>(scope, licenseContractPath(scope.contractId), {}, false)
      return parseLicenseContractDetail(raw, { storeSlug: scope.storeSlug, contractId: scope.contractId })
    } catch (cause) {
      if (isAccessLost(cause) && mounted.current) setDenied(true)
      throw cause
    }
  }, [scope, denied])

  const detailData = detail.data ?? null
  const detailErrorMessage = detail.error?.message ?? ""
  const writeReady = !!detailData && !detail.loading && !detail.error
  const writeBlocked = busy || !!pending || !!markerError || denied || !writeReady
  const dueError = detailData ? dueInputError(dueForm, detailData.amount_received_fen) : ""
  const receiptError = detailData ? receiptInputError(receiptForm, detailData.amount_remaining_fen) : ""
  const voidError = voidInputError(voidReason)
  const settled = detailData?.amount_remaining_fen === 0
  const statusLabel = detailData
    ? detailData.amount_remaining_fen === 0
      ? "已结清"
      : LICENSE_CONTRACT_STATUS_LABELS[detailData.status]
    : ""

  function changeDue(field: keyof DueForm, value: string) {
    setDueForm(old => field === "amountYuan" ? { ...old, amountYuan: value } : { ...old, reason: value })
    if (field === "amountYuan" && value.trim() !== "" && parseYuanTextToFen(value, true) === null) {
      setDueTouched(true)
    }
    setNotice("")
    setError("")
  }
  function changeReceipt(field: keyof ReceiptForm, value: string) {
    setReceiptForm(old => ({
      ...old,
      ...(field === "amountYuan" ? { amountYuan: value } : field === "receivedOn" ? { receivedOn: value } : { note: value }),
    }))
    if (field === "amountYuan" && value.trim() !== "" && parseYuanTextToFen(value, false) === null) {
      setReceiptTouched(true)
    }
    setNotice("")
    setError("")
  }
  function savePending(marker: LicensePendingMarker) {
    const storage = storageNow()
    if (!storage) throw new Error("浏览器无法保存待核对记录，本次未发送；请检查浏览器存储后重试。")
    try {
      storage.setItem(markerKey, JSON.stringify(marker))
    } catch {
      throw new Error("浏览器无法保存待核对记录，本次未发送；请检查浏览器存储后重试。")
    }
  }
  function forgetPending(): boolean {
    const storage = storageNow()
    if (!storage) return false
    try {
      storage.removeItem(markerKey)
      return true
    } catch {
      return false
    }
  }
  function resetForm(kind: LicensePendingMarker["kind"]) {
    if (kind === "due") {
      setDueForm({ ...EMPTY_DUE })
      setDueTouched(false)
    } else if (kind === "receipt") {
      setReceiptForm({ ...EMPTY_RECEIPT })
      setReceiptTouched(false)
    } else {
      setVoidReason("")
      setVoidTouched(false)
    }
  }
  async function checkMarker(marker: LicensePendingMarker) {
    const fresh = await detail.reload()
    if (!mounted.current) return
    if (!fresh) {
      setPendingNote("同一合同最新清单读取失败，原操作结果仍待核对；请重试读取后再核对。")
      setPendingCanClear(false)
      return
    }
    const result = verifyPendingMarker(fresh, marker)
    if (result.status === "confirmed") {
      const cleared = forgetPending()
      setPending(null)
      setPendingNote("")
      setPendingCanClear(false)
      setNotice(`${result.message}${cleared ? "" : " 本机待核对记录未能清除，请刷新后核对。"}`)
      return
    }
    setPendingNote(result.message)
    setPendingCanClear(result.status === "absent")
  }
  async function verifyPending() {
    if (!pending || working.current) return
    working.current = true
    if (mounted.current) {
      setBusy(true)
      setError("")
      setPendingCanClear(false)
      setPendingNote("正在读取同一合同最新清单核对…")
    }
    try {
      await checkMarker(pending)
    } finally {
      working.current = false
      if (mounted.current) setBusy(false)
    }
  }
  function releasePending() {
    if (!pending || !pendingCanClear || working.current) return
    if (!forgetPending()) {
      setPendingNote("本机待核对记录未能清除，请检查浏览器存储后重试。")
      return
    }
    setPending(null)
    setPendingNote("")
    setPendingCanClear(false)
    setNotice("已解除待核对，未发现原操作登记；请以最新合同清单为准。")
  }
  async function runWrite(
    marker: LicensePendingMarker, path: Parameters<typeof platformRequest>[0],
    options: Parameters<typeof platformRequest>[1], confirmResult: (raw: unknown) => string,
  ): Promise<void> {
    if (working.current) throw new Error("正在处理，请稍候。")
    if (writeBlocked) throw new Error("当前合同清单未就绪或有待核对操作，暂不能提交。")
    if (!billingScopeAllowed(scope, platformSession())) {
      setDenied(true)
      return
    }
    working.current = true
    if (mounted.current) {
      setBusy(true)
      setNotice("")
      setError("")
    }
    try {
      savePending(marker)
      if (mounted.current) {
        setPending(marker)
        setPendingNote("")
        setPendingCanClear(false)
      }
      let raw: unknown
      try {
        raw = await requestScoped<unknown>(scope, path, options, true)
      } catch (cause) {
        if (isAccessLost(cause)) {
          forgetPending()
          if (mounted.current) {
            setPending(null)
            setPendingNote("")
            setPendingCanClear(false)
            setDenied(true)
          }
          return
        }
        if (platformMutationResultUnknown(cause)) {
          if (mounted.current) setPendingNote(`${apiErrorMessage(cause)}；正在读取同一合同最新清单核对，请勿重复提交。`)
          await checkMarker(marker)
          return
        }
        forgetPending()
        if (mounted.current) {
          setPending(null)
          setPendingNote("")
          setPendingCanClear(false)
        }
        throw cause
      }
      let success: string
      try {
        success = confirmResult(raw)
      } catch (cause) {
        if (mounted.current) setPendingNote(`${apiErrorMessage(cause)}；正在读取同一合同最新清单核对，请勿重复提交。`)
        await checkMarker(marker)
        return
      }
      forgetPending()
      if (mounted.current) {
        setPending(null)
        setPendingNote("")
        setPendingCanClear(false)
        resetForm(marker.kind)
      }
      const fresh = await detail.reload()
      if (mounted.current) setNotice(`${success}${fresh ? "" : " 合同最新清单读取失败，请重试读取核对。"}`)
    } finally {
      working.current = false
      if (mounted.current) setBusy(false)
    }
  }
  function submitDue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (working.current) return
    setDueTouched(true)
    if (!detailData || writeBlocked || dueError) return
    setNotice("")
    setError("")
    try {
      const payload = buildDuePayload(dueForm, detailData.amount_received_fen)
      setConfirm({ kind: "due", payload, baselineAuditId: latestAuditEventId(detailData) })
    } catch (cause) {
      setError(apiErrorMessage(cause))
    }
  }
  function submitReceipt(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (working.current) return
    setReceiptTouched(true)
    if (!detailData || writeBlocked || receiptError) return
    setNotice("")
    setError("")
    try {
      const payload = buildReceiptPayload(receiptForm, randomUuid(), detailData.amount_remaining_fen)
      setConfirm({ kind: "receipt", payload })
    } catch (cause) {
      setError(apiErrorMessage(cause))
    }
  }
  function openVoid(receipt: LicenseReceipt) {
    if (writeBlocked || working.current) return
    setNotice("")
    setError("")
    setVoidReason("")
    setVoidTouched(false)
    setConfirm({ kind: "void", receipt })
  }
  async function submitConfirm(choice: ConfirmState) {
    if (choice.kind === "due") {
      const marker: LicensePendingMarker = {
        version: 1, scope, kind: "due", payload: choice.payload, baselineAuditId: choice.baselineAuditId,
      }
      await runWrite(marker, licenseContractPath(contractId), { method: "PATCH", data: choice.payload }, raw => {
        const summary = parseLicenseContractUpdateResult(raw, {
          storeSlug: store.slug, contractId, amountDueFen: choice.payload.amount_due_fen,
        })
        return `合同应收已调整为 ¥${formatRmbFen(summary.amount_due_fen)}，原变更已记录。`
      })
      return
    }
    if (choice.kind === "receipt") {
      const marker: LicensePendingMarker = { version: 1, scope, kind: "receipt", payload: choice.payload }
      await runWrite(marker, licenseContractReceiptsPath(contractId), { method: "POST", data: choice.payload }, raw => {
        const receipt = parseLicenseReceiptResult(raw, choice.payload)
        return receipt.newly_recorded
          ? `已登记线下到账 ¥${formatRmbFen(receipt.amount_fen)}（收据 ${receipt.id}）；是否结清以合同最新清单为准。`
          : `原收款请求已有登记记录（收据 ${receipt.id}），本次未重复登记。`
      })
      return
    }
    const reasonError = voidInputError(voidReason)
    if (reasonError) {
      setVoidTouched(true)
      throw new Error(reasonError)
    }
    const payload = buildVoidPayload(voidReason)
    const marker: LicensePendingMarker = {
      version: 1, scope, kind: "void", receiptId: choice.receipt.id, reason: payload.reason,
    }
    await runWrite(marker, licenseReceiptVoidPath(choice.receipt.id), { method: "POST", data: payload }, raw => {
      const receipt = parseLicenseReceiptVoidResult(raw, { receipt: choice.receipt, reason: payload.reason })
      return `收据 ${receipt.id} 已作废，原记录与审计已保留。`
    })
  }

  if (denied) {
    return <LicenseBillingFrame onBack={onBack} busy={busy}>
      <p role="alert" className="text-sm text-destructive">
        平台授权已被拒绝或失效，已停止读取与提交授权合同，请重新登录或刷新授权。
      </p>
    </LicenseBillingFrame>
  }

  return (
    <LicenseBillingFrame
      onBack={onBack}
      busy={busy}
      meta={<>
        <p className="min-w-0 text-sm text-muted-foreground">
          门店 {store.name}（{store.slug}，ID {store.id}） · 合同 <span className="break-all font-mono text-xs">{contractId}</span>
        </p>
        {detailData && <Status value={detailData.status} label={statusLabel} tone={statusTone(detailData.status)} />}
      </>}
      actions={<Button type="button" variant="outline" size="sm" disabled={busy || detail.loading || denied}
        onClick={() => void detail.reload()}>刷新合同</Button>}
    >
      {markerError && <p role="alert" className="text-sm text-destructive">{markerError}</p>}
      {pending && (
        <div role="alert" className="space-y-2 rounded-md border border-amber-500/50 bg-amber-500/5 px-3 py-2 text-sm">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 space-y-1">
              <p className="font-medium">{pendingTitle(pending)}结果待核对</p>
              <p className="text-xs text-muted-foreground">
                门店 {store.name}（{store.slug}，ID {store.id}） · 合同 {contractId}
              </p>
              {pending.kind === "receipt" && <p className="break-all font-mono text-xs text-muted-foreground">
                原请求编号 {pending.payload.request_id}
              </p>}
              {pending.kind === "void" && <p className="break-all font-mono text-xs text-muted-foreground">
                原收据 {pending.receiptId}
              </p>}
            </div>
            <div className="flex flex-wrap gap-2">
              <Button type="button" variant="outline" size="sm" disabled={busy}
                onClick={() => void verifyPending()}>核对合同清单</Button>
              {pendingCanClear && <Button type="button" variant="outline" size="sm" disabled={busy}
                onClick={releasePending}>解除待核对</Button>}
            </div>
          </div>
          {pendingNote && <p className="text-xs leading-5 text-muted-foreground">{pendingNote}</p>}
        </div>
      )}
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {notice && <p role="status" className="text-sm">{notice}</p>}
      {detailErrorMessage && <ReadErrorNotice error={detailErrorMessage} retry={() => void detail.reload()} hasSnapshot={!!detailData} />}
      {!detailData && !detail.error && <p role="status" className="text-sm text-muted-foreground">正在读取授权合同…</p>}
      {detailData && detail.loading && <p role="status" className="text-xs text-muted-foreground">正在刷新合同清单…</p>}
      {detailData && detail.error && <p role="status" className="text-xs text-muted-foreground">
        合同清单读取失败或刷新中，已暂停写入。
      </p>}
      {detailData && (
        <>
          <dl className="grid max-w-2xl grid-cols-3 gap-3 text-sm">
            <div>
              <dt className="text-xs text-muted-foreground">合同应收</dt>
              <dd className="font-medium tabular-nums">¥{formatRmbFen(detailData.amount_due_fen)}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">累计实收</dt>
              <dd className="font-medium tabular-nums">¥{formatRmbFen(detailData.amount_received_fen)}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">剩余应收</dt>
              <dd className="font-medium tabular-nums">¥{formatRmbFen(detailData.amount_remaining_fen)}</dd>
            </div>
          </dl>
          <section className="space-y-2 border-t pt-3" aria-label="调整合同应收">
            <h3 className="text-sm font-semibold">调整合同应收</h3>
            <form className="space-y-2" onSubmit={submitDue}>
              <div className="grid grid-cols-[220px_minmax(0,1fr)_auto] items-end gap-3">
                <div className="grid gap-1.5">
                  <label htmlFor={`${fieldId}-due-amount`} className="text-sm">合同应收（人民币元）</label>
                  <Input id={`${fieldId}-due-amount`} inputMode="decimal" value={dueForm.amountYuan}
                    placeholder="0.00" maxLength={20} disabled={writeBlocked}
                    aria-invalid={dueTouched && !!dueError}
                    aria-describedby={dueTouched && dueError ? `${fieldId}-due-error` : undefined}
                    onBlur={() => setDueTouched(true)}
                    onChange={event => changeDue("amountYuan", event.target.value)} />
                </div>
                <div className="grid gap-1.5">
                  <label htmlFor={`${fieldId}-due-reason`} className="text-sm">变更原因（最多 200 字）</label>
                  <Input id={`${fieldId}-due-reason`} value={dueForm.reason} maxLength={200} disabled={writeBlocked}
                    aria-invalid={dueTouched && !!dueError}
                    aria-describedby={dueTouched && dueError ? `${fieldId}-due-error` : undefined}
                    onBlur={() => setDueTouched(true)}
                    onChange={event => changeDue("reason", event.target.value)} />
                </div>
                <Button type="submit" size="sm" disabled={writeBlocked || !!dueError}>调整应收</Button>
              </div>
              {dueTouched && dueError && <p id={`${fieldId}-due-error`} role="alert" className="text-xs text-destructive">
                {dueError}
              </p>}
            </form>
          </section>
          {settled && !pending && !markerError ? (
            <section className="border-t pt-3" aria-label="登记线下到账">
              <p className="text-sm text-muted-foreground">当前无需登记到账。</p>
            </section>
          ) : (
            <section className="space-y-2 border-t pt-3" aria-label="登记线下到账">
              <h3 className="text-sm font-semibold">登记线下到账</h3>
              <form className="space-y-2" onSubmit={submitReceipt}>
                <div className="grid grid-cols-[200px_160px_minmax(0,1fr)_auto] items-end gap-3">
                  <div className="grid gap-1.5">
                    <label htmlFor={`${fieldId}-receipt-amount`} className="text-sm">到账金额（人民币元）</label>
                    <Input id={`${fieldId}-receipt-amount`} inputMode="decimal" value={receiptForm.amountYuan}
                      placeholder="0.00" maxLength={20} disabled={writeBlocked}
                      aria-invalid={receiptTouched && !!receiptError}
                      aria-describedby={receiptTouched && receiptError ? `${fieldId}-receipt-error` : undefined}
                      onBlur={() => setReceiptTouched(true)}
                      onChange={event => changeReceipt("amountYuan", event.target.value)} />
                  </div>
                  <div className="grid gap-1.5">
                    <label htmlFor={`${fieldId}-receipt-date`} className="text-sm">到账日期</label>
                    <Input id={`${fieldId}-receipt-date`} type="date" value={receiptForm.receivedOn}
                      disabled={writeBlocked} aria-invalid={receiptTouched && !!receiptError}
                      aria-describedby={receiptTouched && receiptError ? `${fieldId}-receipt-error` : undefined}
                      onBlur={() => setReceiptTouched(true)}
                      onChange={event => changeReceipt("receivedOn", event.target.value)} />
                  </div>
                  <div className="grid gap-1.5">
                    <label htmlFor={`${fieldId}-receipt-note`} className="text-sm">备注（选填，最多 200 字）</label>
                    <Input id={`${fieldId}-receipt-note`} value={receiptForm.note} maxLength={200}
                      disabled={writeBlocked} onBlur={() => setReceiptTouched(true)}
                      onChange={event => changeReceipt("note", event.target.value)} />
                  </div>
                  <Button type="submit" size="sm" disabled={writeBlocked || !!receiptError}>登记到账</Button>
                </div>
                {receiptTouched && receiptError && <p id={`${fieldId}-receipt-error`} role="alert"
                  className="text-xs text-destructive">{receiptError}</p>}
              </form>
            </section>
          )}
          <section className="space-y-2 border-t pt-3" aria-label="线下到账收据">
            <h3 className="text-sm font-semibold">线下到账收据</h3>
            <div className="overflow-x-auto">
              <table className="saas-table">
                <caption className="sr-only">本授权合同线下到账收据</caption>
                <thead>
                  <tr>
                    <th scope="col">到账日期</th>
                    <th scope="col" className="text-right">金额</th>
                    <th scope="col">备注</th>
                    <th scope="col">收据与请求</th>
                    <th scope="col">状态</th>
                    <th scope="col" data-table-action={true} className="text-center">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {detailData.receipts.length === 0 && <tr><td colSpan={6}>暂无线下到账收据。</td></tr>}
                  {detailData.receipts.map(receipt => (
                    <tr key={receipt.id}>
                      <td className="whitespace-nowrap tabular-nums">{receipt.received_on}</td>
                      <td className="whitespace-nowrap text-right tabular-nums">¥{formatRmbFen(receipt.amount_fen)}</td>
                      <td>{receipt.note || "—"}</td>
                      <td className="text-xs">
                        <span className="block break-all font-mono text-muted-foreground">{receipt.id}</span>
                        <span className="block break-all font-mono text-muted-foreground">请求 {receipt.request_id}</span>
                      </td>
                      <td>
                        {receipt.voided_at ? <>
                          <Status value="VOIDED" label="已作废" tone="muted" />
                          <span className="block text-xs text-muted-foreground">
                            {formatDateTime(receipt.voided_at)} · {receipt.void_reason}
                          </span>
                        </> : <Status value="RECORDED" label="已登记" tone="success" />}
                      </td>
                      <td data-table-action={true} className="text-center">
                        {!receipt.voided_at && <Button type="button" variant="outline" size="sm"
                          actionTone="reject" disabled={writeBlocked} onClick={() => openVoid(receipt)}>作废收据</Button>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
          <section className="space-y-2 border-t pt-3" aria-label="授权合同审计事实">
            <h3 className="text-sm font-semibold">审计事实</h3>
            <div className="overflow-x-auto">
              <table className="saas-table">
                <caption className="sr-only">授权合同金额调整、收款登记与作废审计</caption>
                <thead>
                  <tr>
                    <th scope="col">时间</th>
                    <th scope="col">事实</th>
                    <th scope="col">操作人</th>
                  </tr>
                </thead>
                <tbody>
                  {detailData.audit_events.length === 0 && <tr><td colSpan={3}>暂无审计记录。</td></tr>}
                  {detailData.audit_events.map(event => (
                    <tr key={event.id}>
                      <td className="whitespace-nowrap tabular-nums">{formatDateTime(event.created_at)}</td>
                      <td>{auditText(event)}</td>
                      <td>
                        <span className="block">{event.actor.nickname || event.actor.username}</span>
                        <span className="block break-all text-xs text-muted-foreground">{event.actor.username}</span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
      {confirm && (
        <MutationDialog
          title={confirm.kind === "due" ? "确认调整合同应收" : confirm.kind === "receipt" ? "确认登记线下到账" : "确认作废收据"}
          description={
            confirm.kind === "due"
              ? "调整后应收不得低于累计实收；原金额、新金额、原因和操作人将写入审计。"
              : confirm.kind === "receipt"
                ? "仅登记线下实际到账，不发起支付，不自动确认或签发授权。"
                : "作废后原收据与流水保留，仅追加作废原因与审计；不能恢复。"
          }
          onClose={() => { if (!working.current) setConfirm(null) }}
          onSubmit={() => submitConfirm(confirm)}
          submitText={confirm.kind === "due" ? "确认调整应收" : confirm.kind === "receipt" ? "确认登记到账" : "确认作废"}
          submitVariant={confirm.kind === "void" ? "destructive" : "default"}
          disabled={busy || writeBlocked || (confirm.kind === "void" && !!voidError)}
        >
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <div>
              <dt className="text-xs text-muted-foreground">门店</dt>
              <dd>{store.name}（{store.slug}，ID {store.id}）</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">合同</dt>
              <dd className="break-all font-mono text-xs">{contractId}</dd>
            </div>
            {confirm.kind === "due" && <>
              <div>
                <dt className="text-xs text-muted-foreground">当前应收</dt>
                <dd className="tabular-nums">{detailData ? `¥${formatRmbFen(detailData.amount_due_fen)}` : "—"}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">调整后应收</dt>
                <dd className="tabular-nums">¥{formatRmbFen(confirm.payload.amount_due_fen)}</dd>
              </div>
              <div className="col-span-2">
                <dt className="text-xs text-muted-foreground">变更原因</dt>
                <dd className="break-words">{confirm.payload.reason}</dd>
              </div>
            </>}
            {confirm.kind === "receipt" && <>
              <div>
                <dt className="text-xs text-muted-foreground">本次到账</dt>
                <dd className="tabular-nums">¥{formatRmbFen(confirm.payload.amount_fen)}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">到账日期</dt>
                <dd>{confirm.payload.received_on}</dd>
              </div>
              <div className="col-span-2">
                <dt className="text-xs text-muted-foreground">备注</dt>
                <dd className="break-words">{confirm.payload.note || "—"}</dd>
              </div>
            </>}
            {confirm.kind === "void" && <div className="col-span-2">
              <dt className="text-xs text-muted-foreground">原收据</dt>
              <dd className="break-all text-xs">
                {confirm.receipt.id} · ¥{formatRmbFen(confirm.receipt.amount_fen)} · 到账日 {confirm.receipt.received_on}
              </dd>
            </div>}
          </dl>
          {confirm.kind === "void" && (
            <div className="grid gap-1.5">
              <label htmlFor={`${fieldId}-void-reason`} className="text-sm">作废原因（最多 200 字）</label>
              <Textarea id={`${fieldId}-void-reason`} value={voidReason} maxLength={200} disabled={busy}
                aria-invalid={voidTouched && !!voidError}
                aria-describedby={voidTouched && voidError ? `${fieldId}-void-error` : undefined}
                onBlur={() => setVoidTouched(true)}
                onChange={event => {
                  setVoidReason(event.target.value)
                  setNotice("")
                  setError("")
                }} />
              {voidTouched && voidError && <p id={`${fieldId}-void-error`} role="alert"
                className="text-xs text-destructive">{voidError}</p>}
            </div>
          )}
        </MutationDialog>
      )}
    </LicenseBillingFrame>
  )
}
