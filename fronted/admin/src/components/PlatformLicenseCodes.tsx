import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from "react"
import { formatDateTime, formatRmbFen } from "@pilot/shared"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Status } from "@/components/business"
import {
  PLATFORM_AUTHORIZATION_DENIED_EVENT,
  PlatformRequestError,
  PlatformSessionError,
  platformMutationResultUnknown,
  platformRequest,
  platformSession,
  type PlatformProfile,
  type PlatformStore,
} from "@/lib/platform-session"
import {
  EMPTY_ISSUE_FORM,
  KIND_LABELS,
  LICENSE_KINDS,
  LICENSE_TIERS,
  STATUS_LABELS,
  TIER_LABELS,
  buildGraceOverridePayload,
  buildIssuePayload,
  graceChangePlan,
  gracePlanStillCurrent,
  issueFormErrors,
  licenseActivatorPath,
  licenseActivatorsPath,
  licenseContext,
  licenseListPath,
  licenseReissuePath,
  licenseSessionMatches,
  licenseStatusPath,
  licenseVoidPath,
  parseAccountId,
  parseActivatorResult,
  parseGraceDaysOverride,
  parseIssuedCode,
  parseLicenseActivators,
  parseLicensePage,
  parseLicenseStatus,
  parseReason,
  parseTierQuota,
  parseVoidResult,
  pendingVerifyCursor,
  tierQuotaPath,
  verifyActivatorPending,
  verifyCodePending,
  verifyGracePending,
  type GraceChangePlan,
  type GracePending,
  type IssueField,
  type IssueForm,
  type IssuePayload,
  type LicenseActivator,
  type LicenseActivatorList,
  type LicenseCodeRow,
  type LicenseContext,
  type LicensePage,
  type LicensePending,
  type LicenseStatus,
  type LicenseSummary,
  type PendingCheck,
} from "@/lib/platform-license-codes"

type ReadState<T> = { key: string; version: number; data: T | null; error: string }
type ActivatedConfirm = { accountId: number; active: boolean; row: LicenseActivator | null }
type Revealed = { code: string; record: LicenseSummary; action: "issue" | "reissue" }
type GraceConfirm = { storeId: number; plan: GraceChangePlan }
type GraceStage = "idle" | "checking" | "saving" | "verifying"

function messageOf(cause: unknown, fallback = "操作未完成，请重试。"): string {
  return cause instanceof Error && cause.message ? cause.message : fallback
}

function isDeniedCause(cause: unknown): boolean {
  return cause instanceof PlatformSessionError ||
    (cause instanceof PlatformRequestError && (cause.status === 401 || cause.status === 403))
}

function deniedMessage(cause: unknown): string {
  return messageOf(cause, "平台权限或当前登录已变化，已清除本店授权视图，请重新核对权限。")
}

function actorLabel(actor: { id: string; username: string; nickname: string }): string {
  return actor.nickname || actor.username || actor.id
}

function quotaText(value: number | null): string {
  return value === null ? "不限" : value.toLocaleString("zh-CN")
}

function rowStatus(row: LicenseCodeRow): { value: string; label: string; tone: "success" | "warning" | "muted" } {
  if (row.voided_at) return { value: "VOIDED", label: "已作废", tone: "muted" }
  if (row.activated_at) return { value: "ACTIVATED", label: "已激活", tone: "success" }
  return { value: "PENDING_ACTIVATION", label: "待激活", tone: "warning" }
}

function statusTone(status: keyof typeof STATUS_LABELS): "success" | "warning" | "destructive" | "muted" {
  if (status === "ACTIVE") return "success"
  if (status === "GRACE" || status === "NOT_YET_ACTIVE") return "warning"
  if (status === "EXPIRED") return "destructive"
  return "muted"
}

function identityText(status: LicenseActivator["identity_status"], eligible: boolean | null): string {
  if (status === "MATCH") {
    if (eligible === true) return "身份一致 · 可登录后台"
    if (eligible === false) return "身份一致 · 不可登录后台"
    return "身份一致 · 资格待核对"
  }
  if (status === "UNKNOWN") return "身份未知（门店库暂不可用）"
  if (status === "MISSING") return "门店账号不存在"
  return "业务编号不一致"
}

function pendingTitle(pending: LicensePending): string {
  if (pending.kind === "issue") {
    return `签发授权码 · ${TIER_LABELS[pending.payload.tier]} · ${KIND_LABELS[pending.payload.kind]}`
  }
  if (pending.kind === "void") return `作废授权记录 ${pending.codeId}`
  if (pending.kind === "reissue") return `补发授权记录 ${pending.codeId}`
  return `${pending.active ? "授权" : "撤销"}激活经办人 #${pending.accountId}`
}

function pendingDetail(pending: LicensePending): string {
  if (pending.kind === "void") return `作废原因：${pending.reason}`
  if (pending.kind === "activator") return `门店后台账号 #${pending.accountId} · ${pending.active ? "设为激活经办人" : "撤销激活经办人"}`
  if (pending.kind === "issue") {
    const amount = pending.payload.amount_due_fen === undefined
      ? "合同应收按档位默认" : `合同应收 ¥${formatRmbFen(pending.payload.amount_due_fen)}`
    return `${amount}${pending.payload.backdate_reason ? ` · 追溯：${pending.payload.backdate_reason}` : ""}`
  }
  return "沿用原授权条款、合同和收款记录"
}

function graceOverrideSummary(override: number | null): string {
  return override === null ? "平台默认" : `单店覆盖 ${override} 天`
}

function useLicenseRead<T>(key: string | null, load: (() => Promise<T | null>) | null) {
  const [version, setVersion] = useState(0)
  const [state, setState] = useState<ReadState<T>>({ key: "", version: -1, data: null, error: "" })
  const loadRef = useRef(load)
  useEffect(() => {
    loadRef.current = load
  })
  useEffect(() => {
    const load = loadRef.current
    if (key === null || load === null) return
    let active = true
    const currentKey = key
    const currentVersion = version
    void load().then(value => {
      if (!active) return
      setState({ key: currentKey, version: currentVersion, data: value, error: "" })
    }).catch(cause => {
      if (!active) return
      const message = messageOf(cause, "读取失败，请重试")
      setState(prev => ({
        key: currentKey, version: currentVersion,
        data: prev.key === currentKey ? prev.data : null, error: message,
      }))
    })
    return () => { active = false }
  }, [key, version])
  const reload = useCallback(() => setVersion(value => value + 1), [])
  const sameKey = key !== null && state.key === key
  const error = sameKey && state.version === version ? state.error : ""
  return {
    data: sameKey ? state.data : null,
    error,
    loading: key !== null && !error && !(sameKey && state.version === version),
    reload,
  }
}

export function PlatformLicenseCodes({
  profile,
  store,
  onContract,
}: {
  profile: PlatformProfile
  store: PlatformStore
  onContract: (contractId: string) => void
}) {
  const session = platformSession()
  const context = session ? licenseContext(session, profile, store) : null
  if (!context) {
    return <section className="space-y-2" aria-label="门店授权">
      <p role="status" className="text-sm text-muted-foreground">
        {platformSession()
          ? "仅同一平台会话内有效的全局超级管理员（* SUPER_ADMIN）可查看和管理本店授权。"
          : "平台登录已失效或已切换，请重新登录。"}
      </p>
    </section>
  }
  const grantsKey = profile.grants.map(grant => `${grant.role}:${grant.scope_slug}`).sort().join("|")
  return <LicenseWorkspace
    key={`${context.actorId}:${context.sessionId}:${context.storeId}:${context.storeSlug}:${grantsKey}`}
    profile={profile}
    store={store}
    context={context}
    onContract={onContract}
  />
}

function LicenseWorkspace({
  profile,
  store,
  context,
  onContract,
}: {
  profile: PlatformProfile
  store: PlatformStore
  context: LicenseContext
  onContract: (contractId: string) => void
}) {
  const [now, setNow] = useState(() => Date.now())
  const formPrefix = useId()
  const activatorPanelId = useId()
  const mounted = useRef(true)
  const busyRef = useRef(false)
  const latest = useRef({ profile, store, context })
  useEffect(() => {
    latest.current = { profile, store, context }
  })
  const [attempt, setAttempt] = useState(0)
  const [denied, setDenied] = useState("")
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [actionError, setActionError] = useState("")
  const [pending, setPending] = useState<LicensePending | null>(null)
  const [pendingMessage, setPendingMessage] = useState("")
  const [revealed, setRevealed] = useState<Revealed | null>(null)
  const [cursorStack, setCursorStack] = useState<(string | null)[]>([null])
  const [listVersion, setListVersion] = useState(0)
  const [statusVersion, setStatusVersion] = useState(0)
  const [tierVersion, setTierVersion] = useState(0)
  const [activatorVersion, setActivatorVersion] = useState(0)
  const [activatorOpen, setActivatorOpen] = useState(false)
  const [issueOpen, setIssueOpen] = useState(false)
  const [issueForm, setIssueForm] = useState<IssueForm>({ ...EMPTY_ISSUE_FORM })
  const [issueTouched, setIssueTouched] = useState<Partial<Record<IssueField, boolean>>>({})
  const [issueDraft, setIssueDraft] = useState<IssuePayload | null>(null)
  const [voidTarget, setVoidTarget] = useState<LicenseCodeRow | null>(null)
  const [voidReason, setVoidReason] = useState("")
  const [voidTouched, setVoidTouched] = useState(false)
  const [reissueTarget, setReissueTarget] = useState<LicenseCodeRow | null>(null)
  const [activatorInput, setActivatorInput] = useState("")
  const [activatorTouched, setActivatorTouched] = useState(false)
  const [activatorConfirm, setActivatorConfirm] = useState<ActivatedConfirm | null>(null)
  const [graceOpen, setGraceOpen] = useState(false)
  const [graceInput, setGraceInput] = useState("")
  const [graceTouched, setGraceTouched] = useState(false)
  const [graceConfirm, setGraceConfirm] = useState<GraceConfirm | null>(null)
  const [gracePending, setGracePending] = useState<GracePending | null>(null)
  const [gracePendingMessage, setGracePendingMessage] = useState("")
  const [graceStage, setGraceStage] = useState<GraceStage>("idle")
  const currentCursor = cursorStack[cursorStack.length - 1] ?? null

  const deny = useCallback((message: string) => {
    setDenied(message)
    setRevealed(null)
    setPending(null)
    setPendingMessage("")
    setNotice("")
    setActionError("")
    setIssueOpen(false)
    setIssueDraft(null)
    setIssueForm({ ...EMPTY_ISSUE_FORM })
    setIssueTouched({})
    setVoidTarget(null)
    setVoidReason("")
    setVoidTouched(false)
    setReissueTarget(null)
    setActivatorOpen(false)
    setActivatorInput("")
    setActivatorTouched(false)
    setActivatorConfirm(null)
    setGraceOpen(false)
    setGraceInput("")
    setGraceTouched(false)
    setGraceConfirm(null)
    setGracePending(null)
    setGracePendingMessage("")
    setGraceStage("idle")
  }, [])

  useEffect(() => {
    mounted.current = true
    const listener = () => deny("平台授权已被拒绝或登录已变化，已清除本店授权视图，请重新核对权限。")
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, listener)
    return () => {
      mounted.current = false
      globalThis.removeEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, listener)
    }
  }, [deny])

  function sessionMatches(): boolean {
    const current = latest.current
    return licenseSessionMatches(platformSession(), current.profile, current.store, current.context)
  }

  async function checked<T>(request: () => Promise<T>): Promise<T | null> {
    if (!sessionMatches()) {
      deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。")
      return null
    }
    try {
      const value = await request()
      if (!sessionMatches()) {
        deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。")
        return null
      }
      return value
    } catch (cause) {
      if (!sessionMatches() || isDeniedCause(cause)) {
        deny(deniedMessage(cause))
        return null
      }
      throw cause
    }
  }

  const keyPrefix = `${context.actorId}:${context.sessionId}:${context.storeId}:${context.storeSlug}:${attempt}`
  const listKey = denied ? null : `${keyPrefix}:list:${currentCursor ?? ""}:${listVersion}`
  const statusKey = denied ? null : `${keyPrefix}:status:${statusVersion}`
  const tierKey = denied ? null : `${keyPrefix}:tiers:${tierVersion}`
  const activatorKey = denied || !activatorOpen ? null : `${keyPrefix}:activators:${activatorVersion}`

  const listRead = useLicenseRead(listKey, listKey === null ? null : () => checked(async () =>
    parseLicensePage(await platformRequest<unknown>(licenseListPath(store.id, currentCursor)), { storeSlug: store.slug })))
  const statusRead = useLicenseRead(statusKey, statusKey === null ? null : () => checked(async () =>
    parseLicenseStatus(await platformRequest<unknown>(licenseStatusPath(store.id)))))
  const tierRead = useLicenseRead(tierKey, tierKey === null ? null : () => checked(async () =>
    Promise.all(LICENSE_TIERS.map(async tier =>
      parseTierQuota(await platformRequest<unknown>(tierQuotaPath(tier)), tier)))))
  const activatorRead = useLicenseRead(activatorKey, activatorKey === null ? null : () => checked(async () =>
    parseLicenseActivators(await platformRequest<unknown>(licenseActivatorsPath(store.id)), { storeSlug: store.slug })))

  const listData = listRead.data
  const statusData = statusRead.data
  const tierData = tierRead.data
  const activatorData = activatorRead.data
  const statusTier = statusData?.tier ?? null
  const ownTierQuota = statusTier && tierData
    ? tierData.find(item => item.tier === statusTier) ?? null : null
  const issueErrors = issueFormErrors(issueForm)
  const issueError = (field: IssueField) => issueTouched[field] ? issueErrors[field] : undefined
  const voidReasonError = (() => {
    try { parseReason(voidReason, "作废原因"); return "" }
    catch (cause) { return messageOf(cause) }
  })()
  const activatorInputError = (() => {
    try { parseAccountId(activatorInput); return "" }
    catch (cause) { return messageOf(cause) }
  })()
  const graceInputError = (() => {
    try { parseGraceDaysOverride(graceInput); return "" }
    catch (cause) { return messageOf(cause) }
  })()
  const dialogOpen = Boolean(issueDraft || voidTarget || reissueTarget || activatorConfirm || graceConfirm)
  const writesBlocked = busy || Boolean(pending) || Boolean(gracePending)

  function blockedWriteMessage(): string | null {
    if (!sessionMatches()) {
      deny("平台登录、授权或当前门店已变化，本次未发送，请重新进入。")
      return "登录状态已变化，本次未发送。"
    }
    if (busyRef.current) return "正在处理，请稍候。"
    if (pending) return "有尚未核对的授权操作，请先核对原记录。"
    if (gracePending) return "有尚未核对的本店宽限期调整，请先核对原店配置。"
    return null
  }

  function handleWriteFailure(cause: unknown, pendingValue: LicensePending): "denied" | "uncertain" | "rejected" {
    if (!sessionMatches() || isDeniedCause(cause)) {
      deny(deniedMessage(cause))
      return "denied"
    }
    if (platformMutationResultUnknown(cause)) {
      setPending(pendingValue)
      setPendingMessage(`${messageOf(cause)}；结果尚未确认，请先核对原记录，不要重复提交。`)
      return "uncertain"
    }
    setActionError(messageOf(cause))
    return "rejected"
  }

  function handleParseUnknown(cause: unknown, pendingValue: LicensePending): void {
    setPending(pendingValue)
    setPendingMessage(`${messageOf(cause, "响应未确认")}；结果尚未确认，请先核对原记录，不要重复提交。`)
  }

  function changeIssue(field: IssueField, value: string) {
    setIssueForm(old => ({ ...old, [field]: value }))
  }
  function touchIssue(field: IssueField) {
    setIssueTouched(old => ({ ...old, [field]: true }))
  }

  function openIssueConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busyRef.current || pending || gracePending) return
    setIssueTouched({ amountYuan: true, startsAt: true, endsAt: true, backdateReason: true, tier: true, kind: true })
    if (Object.values(issueErrors).some(Boolean)) return
    try {
      const payload = buildIssuePayload(issueForm)
      setActionError("")
      setNotice("")
      setIssueDraft(payload)
    } catch (cause) {
      setActionError(messageOf(cause))
    }
  }

  async function submitIssue() {
    const payload = issueDraft
    if (!payload || busyRef.current) return
    const blocked = blockedWriteMessage()
    if (blocked) { setActionError(blocked); return }
    busyRef.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    try {
      let baselineRaw: unknown
      try {
        baselineRaw = await platformRequest<unknown>(licenseListPath(store.id, null))
      } catch (cause) {
        if (!sessionMatches() || isDeniedCause(cause)) deny(deniedMessage(cause))
        else setActionError(`无法核对签发前授权记录，本次未发送：${messageOf(cause)}`)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let baseline: LicensePage
      try { baseline = parseLicensePage(baselineRaw, { storeSlug: store.slug }) }
      catch (cause) { setActionError(`签发前授权记录格式异常，本次未发送：${messageOf(cause)}`); return }
      const pendingValue: LicensePending = {
        kind: "issue", payload, baselineIds: baseline.results.map(row => row.id), actorId: context.actorId,
      }
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(licenseListPath(store.id, null), { method: "POST", data: payload })
      } catch (cause) {
        if (handleWriteFailure(cause, pendingValue) === "uncertain") setIssueDraft(null)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let parsed: ReturnType<typeof parseIssuedCode>
      try {
        parsed = parseIssuedCode(raw, { storeSlug: store.slug, tier: payload.tier, kind: payload.kind })
      } catch (cause) {
        handleParseUnknown(cause, pendingValue)
        setIssueDraft(null)
        return
      }
      setPending(null)
      setPendingMessage("")
      setIssueDraft(null)
      setIssueOpen(false)
      setIssueForm({ ...EMPTY_ISSUE_FORM })
      setIssueTouched({})
      setRevealed({ code: parsed.license_code, record: parsed.record, action: "issue" })
      setCursorStack([null])
      setListVersion(value => value + 1)
      setStatusVersion(value => value + 1)
    } finally {
      busyRef.current = false
      if (mounted.current) setBusy(false)
    }
  }

  async function submitVoid() {
    const target = voidTarget
    if (!target || busyRef.current) return
    const blocked = blockedWriteMessage()
    if (blocked) { setActionError(blocked); return }
    let reason: string
    try { reason = parseReason(voidReason, "作废原因") }
    catch (cause) { setVoidTouched(true); setActionError(messageOf(cause)); return }
    const pendingValue: LicensePending = { kind: "void", codeId: target.id, reason, cursor: currentCursor }
    busyRef.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    try {
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(licenseVoidPath(target.id), { method: "POST", data: { reason } })
      } catch (cause) {
        if (handleWriteFailure(cause, pendingValue) === "uncertain") {
          setVoidTarget(null)
          setVoidReason("")
          setVoidTouched(false)
        }
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      try { parseVoidResult(raw, { storeSlug: store.slug, codeId: target.id }) }
      catch (cause) {
        handleParseUnknown(cause, pendingValue)
        setVoidTarget(null)
        setVoidReason("")
        setVoidTouched(false)
        return
      }
      setPending(null)
      setPendingMessage("")
      setVoidTarget(null)
      setVoidReason("")
      setVoidTouched(false)
      setNotice("授权记录已作废。")
      setListVersion(value => value + 1)
      setStatusVersion(value => value + 1)
    } finally {
      busyRef.current = false
      if (mounted.current) setBusy(false)
    }
  }

  async function submitReissue() {
    const target = reissueTarget
    if (!target || busyRef.current) return
    if (Date.parse(target.ends_at) <= Date.now()) {
      setActionError("授权有效期已到期，不能补发，请刷新记录核对")
      setReissueTarget(null)
      setListVersion(value => value + 1)
      return
    }
    const blocked = blockedWriteMessage()
    if (blocked) { setActionError(blocked); return }
    const pendingValue: LicensePending = { kind: "reissue", codeId: target.id }
    busyRef.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    try {
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(licenseReissuePath(target.id), { method: "POST", data: {} })
      } catch (cause) {
        if (handleWriteFailure(cause, pendingValue) === "uncertain") setReissueTarget(null)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let parsed: ReturnType<typeof parseIssuedCode>
      try {
        parsed = parseIssuedCode(raw, { storeSlug: store.slug, fromId: target.id })
      } catch (cause) {
        handleParseUnknown(cause, pendingValue)
        setReissueTarget(null)
        return
      }
      setPending(null)
      setPendingMessage("")
      setReissueTarget(null)
      setRevealed({ code: parsed.license_code, record: parsed.record, action: "reissue" })
      setCursorStack([null])
      setListVersion(value => value + 1)
      setStatusVersion(value => value + 1)
    } finally {
      busyRef.current = false
      if (mounted.current) setBusy(false)
    }
  }

  async function submitActivator() {
    const target = activatorConfirm
    if (!target || busyRef.current) return
    const blocked = blockedWriteMessage()
    if (blocked) { setActionError(blocked); return }
    const pendingValue: LicensePending = { kind: "activator", accountId: target.accountId, active: target.active }
    busyRef.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    try {
      const path = licenseActivatorPath(store.id, target.accountId)
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(path, target.active ? { method: "PUT" } : { method: "DELETE" })
      } catch (cause) {
        if (handleWriteFailure(cause, pendingValue) === "uncertain") setActivatorConfirm(null)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      try { parseActivatorResult(raw, { storeSlug: store.slug, accountId: target.accountId, active: target.active }) }
      catch (cause) {
        handleParseUnknown(cause, pendingValue)
        setActivatorConfirm(null)
        return
      }
      setPending(null)
      setPendingMessage("")
      setActivatorConfirm(null)
      setActivatorInput("")
      setActivatorTouched(false)
      setActivatorVersion(value => value + 1)
      setNotice(target.active ? "已授权该账号为激活经办人。" : "已撤销该账号的激活经办人授权。")
    } finally {
      busyRef.current = false
      if (mounted.current) setBusy(false)
    }
  }

  function openGraceConfirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busyRef.current || pending || gracePending) return
    if (!sessionMatches()) {
      deny("平台登录、授权或当前门店已变化，本次未发送，请重新进入。")
      return
    }
    setGraceTouched(true)
    let target: number | null
    try { target = parseGraceDaysOverride(graceInput) }
    catch { return }
    if (!statusData || statusRead.error || statusRead.loading) {
      setActionError("当前授权状态尚未可靠读取，请刷新后重试。")
      return
    }
    const plan = graceChangePlan(statusData, target)
    if (plan.unchanged) {
      setActionError(target === null ? "本店已使用平台默认宽限期，无需恢复。" : `本店宽限期已覆盖为 ${target} 天，无需调整。`)
      return
    }
    setActionError("")
    setNotice("")
    setGraceConfirm({ storeId: store.id, plan })
  }

  function toggleGraceForm() {
    if (busyRef.current) return
    setActionError("")
    setNotice("")
    if (graceOpen) {
      setGraceOpen(false)
      setGraceConfirm(null)
      return
    }
    if (pending || gracePending || !statusData || statusRead.error || statusRead.loading) return
    if (!sessionMatches()) {
      deny("平台登录、授权或当前门店已变化，请重新进入。")
      return
    }
    setGraceInput(statusData.grace_days_override === null ? "" : String(statusData.grace_days_override))
    setGraceTouched(false)
    setGraceOpen(true)
  }

  function closeGraceForm() {
    if (busy) return
    setGraceOpen(false)
    setGraceConfirm(null)
    setActionError("")
  }

  function closeGraceConfirm() {
    if (busy) return
    setGraceConfirm(null)
    setActionError("")
  }

  async function submitGrace() {
    const confirm = graceConfirm
    if (!confirm || busyRef.current) return
    const blocked = blockedWriteMessage()
    if (blocked) { setActionError(blocked); return }
    if (confirm.storeId !== store.id) {
      setGraceConfirm(null)
      setActionError("当前门店已变化，本次未发送。")
      return
    }
    const pendingValue: GracePending = {
      kind: "grace", storeId: confirm.storeId,
      baselineOverride: confirm.plan.beforeOverride, targetOverride: confirm.plan.afterOverride,
    }
    busyRef.current = true
    setBusy(true)
    setGraceStage("checking")
    setActionError("")
    setNotice("")
    try {
      let currentRaw: unknown
      try {
        currentRaw = await platformRequest<unknown>(licenseStatusPath(store.id))
      } catch (cause) {
        if (!sessionMatches() || isDeniedCause(cause)) deny(deniedMessage(cause))
        else setActionError(`无法核对原店当前宽限期，本次未发送：${messageOf(cause)}`)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let currentStatus: LicenseStatus
      try { currentStatus = parseLicenseStatus(currentRaw) }
      catch (cause) {
        setActionError(`原店当前宽限期格式异常，本次未发送：${messageOf(cause)}`)
        return
      }
      if (!gracePlanStillCurrent(confirm.plan, currentStatus)) {
        setGraceConfirm(null)
        setStatusVersion(value => value + 1)
        setActionError("原店宽限期或平台默认已变化，本次未发送，请核对最新天数后重新调整。")
        return
      }
      setGraceStage("saving")
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(licenseStatusPath(store.id), {
          method: "PUT",
          data: buildGraceOverridePayload(confirm.plan.afterOverride),
        })
      } catch (cause) {
        if (!sessionMatches() || isDeniedCause(cause)) {
          deny(deniedMessage(cause))
          return
        }
        if (platformMutationResultUnknown(cause)) {
          setGracePending(pendingValue)
          setGracePendingMessage(`${messageOf(cause)}；结果尚未确认，请核对原店配置，不要重复提交。`)
          setGraceConfirm(null)
        } else {
          setActionError(messageOf(cause))
        }
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let parsed: LicenseStatus
      try { parsed = parseLicenseStatus(raw) }
      catch (cause) {
        setGracePending(pendingValue)
        setGracePendingMessage(`${messageOf(cause, "响应未确认")}；结果尚未确认，请核对原店配置，不要重复提交。`)
        setGraceConfirm(null)
        return
      }
      if (parsed.grace_days_override !== confirm.plan.afterOverride) {
        setGracePending(pendingValue)
        setGracePendingMessage("门店宽限期响应与本次调整不一致；结果尚未确认，请核对原店配置，不要重复提交。")
        setGraceConfirm(null)
        return
      }
      setGracePending(null)
      setGracePendingMessage("")
      setGraceConfirm(null)
      setGraceOpen(false)
      setGraceInput("")
      setGraceTouched(false)
      setNotice(confirm.plan.afterOverride === null
        ? `本店宽限期已恢复平台默认（${parsed.grace_days} 天）。`
        : `本店宽限期已调整为 ${confirm.plan.afterOverride} 天。`)
      setStatusVersion(value => value + 1)
    } finally {
      busyRef.current = false
      if (mounted.current) { setBusy(false); setGraceStage("idle") }
    }
  }

  async function verifyGraceAdjustment() {
    const current = gracePending
    if (!current || busyRef.current) return
    if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
    if (current.storeId !== store.id) {
      setGracePending(null)
      setGracePendingMessage("")
      setActionError("当前门店已变化，已清除待核对的宽限期调整。")
      return
    }
    busyRef.current = true
    setBusy(true)
    setGraceStage("verifying")
    setActionError("")
    setNotice("")
    try {
      let raw: unknown
      try { raw = await platformRequest<unknown>(licenseStatusPath(current.storeId)) }
      catch (cause) {
        if (!sessionMatches() || isDeniedCause(cause)) deny(deniedMessage(cause))
        else setActionError(`核对原店配置失败：${messageOf(cause)}`)
        return
      }
      if (!mounted.current) return
      if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
      let parsed: LicenseStatus
      try { parsed = parseLicenseStatus(raw) }
      catch (cause) {
        setActionError(`核对原店配置失败：${messageOf(cause)}`)
        return
      }
      const check = verifyGracePending(current, parsed)
      setGracePending(null)
      setGracePendingMessage("")
      setStatusVersion(value => value + 1)
      if (check.status === "applied") {
        setGraceConfirm(null)
        setGraceOpen(false)
        setGraceInput("")
        setGraceTouched(false)
        setNotice(check.message)
      } else {
        setActionError(check.message)
      }
    } finally {
      busyRef.current = false
      if (mounted.current) { setBusy(false); setGraceStage("idle") }
    }
  }

  async function verifyPending() {
    const current = pending
    if (!current || busyRef.current) return
    if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
    busyRef.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    try {
      let check: PendingCheck
      if (current.kind === "activator") {
        let raw: unknown
        try { raw = await platformRequest<unknown>(licenseActivatorsPath(store.id)) }
        catch (cause) {
          if (!sessionMatches() || isDeniedCause(cause)) deny(deniedMessage(cause))
          else setActionError(`核对原记录失败：${messageOf(cause)}`)
          return
        }
        if (!mounted.current) return
        if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
        let parsed: LicenseActivatorList
        try { parsed = parseLicenseActivators(raw, { storeSlug: store.slug }) }
        catch (cause) { setActionError(`核对原记录失败：${messageOf(cause)}`); return }
        check = verifyActivatorPending(current, parsed)
        setActivatorOpen(true)
        setActivatorVersion(value => value + 1)
      } else {
        const cursor = pendingVerifyCursor(current)
        let raw: unknown
        try { raw = await platformRequest<unknown>(licenseListPath(store.id, cursor)) }
        catch (cause) {
          if (!sessionMatches() || isDeniedCause(cause)) deny(deniedMessage(cause))
          else setActionError(`核对原记录失败：${messageOf(cause)}`)
          return
        }
        if (!mounted.current) return
        if (!sessionMatches()) { deny("平台登录、授权或当前门店已变化，已清除本店授权视图，请重新进入。"); return }
        let parsed: LicensePage
        try { parsed = parseLicensePage(raw, { storeSlug: store.slug }) }
        catch (cause) { setActionError(`核对原记录失败：${messageOf(cause)}`); return }
        check = verifyCodePending(current, parsed)
        if ((current.kind === "issue" || current.kind === "reissue") &&
            (check.status === "matched" || check.status === "applied")) setCursorStack([null])
        setListVersion(value => value + 1)
        setStatusVersion(value => value + 1)
      }
      setPending(null)
      setPendingMessage("")
      if (check.status === "applied") setNotice(check.message)
      else setActionError(check.message)
    } finally {
      busyRef.current = false
      if (mounted.current) setBusy(false)
    }
  }

  function closeIssueDraft() {
    if (busy) return
    setIssueDraft(null)
    setActionError("")
  }
  function closeVoidTarget() {
    if (busy) return
    setVoidTarget(null)
    setVoidReason("")
    setVoidTouched(false)
    setActionError("")
  }
  function closeReissueTarget() {
    if (busy) return
    setReissueTarget(null)
    setActionError("")
  }
  function closeActivatorConfirm() {
    if (busy) return
    setActivatorConfirm(null)
    setActionError("")
  }

  function submitNewActivator(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busyRef.current || pending || gracePending) return
    setActivatorTouched(true)
    let accountId: number
    try { accountId = parseAccountId(activatorInput) }
    catch (cause) { setActionError(messageOf(cause)); return }
    setActionError("")
    setNotice("")
    setActivatorConfirm({ accountId, active: true, row: null })
  }

  if (denied) {
    const canRetry = !!platformSession()
    return <section className="space-y-2" aria-label="门店授权">
      <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm">
        <span className="min-w-0">平台操作未获授权或登录已变化，已清除本店授权视图。{denied}</span>
        {canRetry && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => {
          setDenied("")
          setAttempt(value => value + 1)
        }}>重新核对权限</Button>}
      </div>
    </section>
  }

  return <section className="space-y-3" aria-label="门店授权">
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h3 className="text-sm font-medium">授权状态与额度</h3>
          <p className="text-xs text-muted-foreground">明文授权码仅在签发或补发成功时显示一次。</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => {
            setStatusVersion(value => value + 1)
            setTierVersion(value => value + 1)
            setListVersion(value => value + 1)
          }}>刷新</Button>
          <Button type="button" size="sm" disabled={writesBlocked} aria-expanded={issueOpen}
            aria-controls={`${formPrefix}-issue`} onClick={() => {
              setIssueOpen(value => !value)
              setActionError("")
              setNotice("")
            }}>{issueOpen ? "收起签发" : "签发授权码"}</Button>
        </div>
      </div>
      {!dialogOpen && actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
      {notice && <p role="status" className="rounded-md border bg-muted/20 px-3 py-2 text-sm">{notice}</p>}
      {pending && <div role="alert" className="space-y-2 rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
        <p className="font-medium">待核对：{pendingTitle(pending)}</p>
        <p className="text-xs text-muted-foreground">{pendingDetail(pending)}</p>
        {pendingMessage && <p className="text-xs">{pendingMessage}</p>}
        <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void verifyPending()}>
          {busy ? "正在核对…" : "核对原记录"}
        </Button>
      </div>}
      {gracePending && <div role="alert" className="space-y-2 rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
        <p className="font-medium">待核对：本店宽限期调整（{gracePending.targetOverride === null ? "恢复平台默认" : `覆盖为 ${gracePending.targetOverride} 天`}）</p>
        <p className="text-xs text-muted-foreground">原设置：{graceOverrideSummary(gracePending.baselineOverride)} · 结果尚未确认，请读取原店配置核对，不要重复提交。</p>
        {gracePendingMessage && <p className="text-xs">{gracePendingMessage}</p>}
        <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void verifyGraceAdjustment()}>
          {busy && graceStage === "verifying" ? "正在核对…" : "核对原店配置"}
        </Button>
      </div>}
      {statusRead.error && <ReadErrorNotice error={statusRead.error} retry={statusRead.reload} hasSnapshot={!!statusData} />}
      {!statusData && !statusRead.error && <p role="status" className="text-sm text-muted-foreground">正在读取授权状态…</p>}
      {statusData && <dl className="grid grid-cols-4 gap-x-6 gap-y-2 text-sm">
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">授权状态</dt>
          <dd className="mt-0.5"><Status value={statusData.status} label={STATUS_LABELS[statusData.status]} tone={statusTone(statusData.status)} /></dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">当前档位</dt>
          <dd className="mt-0.5">{statusData.tier ? TIER_LABELS[statusData.tier] : "—"}</dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">宽限期</dt>
          <dd className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 tabular-nums">
            <span>{statusData.grace_days} 天{statusData.grace_days_override === null ? `（平台默认 ${statusData.default_grace_days} 天）` : `（单店覆盖，平台默认 ${statusData.default_grace_days} 天）`}</span>
            {!statusRead.error && <Button type="button" size="sm" variant="outline" actionTone="adjust"
              aria-label="调整本店宽限期" aria-expanded={graceOpen} aria-controls={`${formPrefix}-grace-form`}
              disabled={writesBlocked || statusRead.loading} onClick={toggleGraceForm}>调整</Button>}
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-muted-foreground">新增账号 / 新增权益 / 开业</dt>
          <dd className="mt-0.5">{statusData.allow_new_accounts ? "允许" : "不允许"} / {statusData.allow_new_benefits ? "允许" : "不允许"} / {statusData.can_open_store ? "允许" : "不允许"}</dd>
        </div>
        <div className="col-span-2 min-w-0">
          <dt className="text-xs text-muted-foreground">当前生效授权</dt>
          <dd className="mt-0.5 break-words">{statusData.current
          ? `${TIER_LABELS[statusData.current.tier]} · ${KIND_LABELS[statusData.current.kind]} · ${formatDateTime(statusData.current.starts_at)} 至 ${formatDateTime(statusData.current.ends_at)}`
          : "—"}</dd>
        </div>
        <div className="col-span-2 min-w-0">
          <dt className="text-xs text-muted-foreground">未来授权安排</dt>
          <dd className="mt-0.5 break-words">{statusData.scheduled
          ? `${TIER_LABELS[statusData.scheduled.tier]} · ${KIND_LABELS[statusData.scheduled.kind]} · ${formatDateTime(statusData.scheduled.starts_at)} 起`
          : "无"}</dd>
        </div>
        {ownTierQuota && <div className="col-span-2 min-w-0">
          <dt className="text-xs text-muted-foreground">当前档位额度</dt>
          <dd className="mt-0.5 tabular-nums">老板 {quotaText(ownTierQuota.boss_limit)} · 陪玩 {quotaText(ownTierQuota.provider_limit)} · 年费 ¥{formatRmbFen(ownTierQuota.annual_price_fen)}</dd>
        </div>}
      </dl>}
      {statusData && !statusRead.error && graceOpen && <form id={`${formPrefix}-grace-form`}
        className="flex flex-wrap items-start gap-3 border-t pt-3" onSubmit={openGraceConfirm} noValidate>
        <div className="grid w-72 max-w-full gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-grace-days`}>本店宽限期（天）</label>
          <Input id={`${formPrefix}-grace-days`} inputMode="numeric" maxLength={16} value={graceInput}
            disabled={writesBlocked} placeholder={`留空恢复平台默认（${statusData.default_grace_days} 天）`}
            aria-invalid={graceTouched && !!graceInputError}
            aria-describedby={`${formPrefix}-grace-hint${graceTouched && graceInputError ? ` ${formPrefix}-grace-error` : ""}`}
            onBlur={() => setGraceTouched(true)} onChange={event => setGraceInput(event.target.value)} />
          <p id={`${formPrefix}-grace-hint`} className="text-xs text-muted-foreground">留空恢复平台默认（{statusData.default_grace_days} 天）；0 表示本店覆盖 0 天。</p>
          {graceTouched && graceInputError && <p id={`${formPrefix}-grace-error`} className="text-xs text-destructive">{graceInputError}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-2 pt-6">
          <Button type="submit" size="sm" actionTone="adjust" disabled={writesBlocked || statusRead.loading}>核对并调整</Button>
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={closeGraceForm}>收起</Button>
        </div>
      </form>}
      {tierRead.error && <ReadErrorNotice error={tierRead.error} retry={tierRead.reload} hasSnapshot={!!tierData} />}
      {!tierData && !tierRead.error && <p role="status" className="text-xs text-muted-foreground">正在读取档位额度…</p>}
      {tierData && <div className="overflow-x-auto">
        <table className="saas-table">
          <caption className="sr-only">服务端授权档位年费与账号额度</caption>
          <thead><tr><th scope="col">档位</th><th scope="col" className="text-right">年费</th><th scope="col" className="text-right">老板额度</th><th scope="col" className="text-right">陪玩额度</th></tr></thead>
          <tbody>{tierData.map(item => <tr key={item.tier}>
            <th scope="row">{TIER_LABELS[item.tier]}</th>
            <td className="whitespace-nowrap text-right tabular-nums">¥{formatRmbFen(item.annual_price_fen)}</td>
            <td className="whitespace-nowrap text-right tabular-nums">{quotaText(item.boss_limit)}</td>
            <td className="whitespace-nowrap text-right tabular-nums">{quotaText(item.provider_limit)}</td>
          </tr>)}</tbody>
        </table>
      </div>}
    </div>

    {issueOpen && <form id={`${formPrefix}-issue`} className="space-y-3 border-t pt-3" onSubmit={openIssueConfirm} noValidate>
      <h3 className="text-sm font-medium">签发授权码</h3>
      <div className="grid grid-cols-2 gap-3">
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-tier`}>授权档位</label>
          <select id={`${formPrefix}-tier`} className="saas-select" value={issueForm.tier} disabled={writesBlocked}
            aria-invalid={!!issueError("tier")} onBlur={() => touchIssue("tier")} onChange={event => changeIssue("tier", event.target.value)}>
            {LICENSE_TIERS.map(tier => <option key={tier} value={tier}>{TIER_LABELS[tier]}</option>)}
          </select>
          {issueError("tier") && <p className="text-xs text-destructive">{issueError("tier")}</p>}
        </div>
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-kind`}>授权类型</label>
          <select id={`${formPrefix}-kind`} className="saas-select" value={issueForm.kind} disabled={writesBlocked}
            aria-invalid={!!issueError("kind")} onBlur={() => touchIssue("kind")} onChange={event => changeIssue("kind", event.target.value)}>
            {LICENSE_KINDS.map(kind => <option key={kind} value={kind}>{KIND_LABELS[kind]}</option>)}
          </select>
          {issueError("kind") && <p className="text-xs text-destructive">{issueError("kind")}</p>}
        </div>
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-amount`}>合同应收（人民币元）</label>
          <Input id={`${formPrefix}-amount`} inputMode="decimal" maxLength={24} placeholder="留空按档位默认年费"
            value={issueForm.amountYuan} disabled={writesBlocked} aria-invalid={!!issueError("amountYuan")}
            aria-describedby={issueError("amountYuan") ? `${formPrefix}-amount-error` : undefined}
            onBlur={() => touchIssue("amountYuan")} onChange={event => changeIssue("amountYuan", event.target.value)} />
          {issueError("amountYuan") && <p id={`${formPrefix}-amount-error`} className="text-xs text-destructive">{issueError("amountYuan")}</p>}
        </div>
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-starts`}>开始时间（本机时间，可留空）</label>
          <Input id={`${formPrefix}-starts`} type="datetime-local" value={issueForm.startsAt} disabled={writesBlocked}
            aria-invalid={!!issueError("startsAt")} aria-describedby={issueError("startsAt") ? `${formPrefix}-starts-error` : undefined}
            onBlur={() => touchIssue("startsAt")} onChange={event => changeIssue("startsAt", event.target.value)} />
          {issueError("startsAt") && <p id={`${formPrefix}-starts-error`} className="text-xs text-destructive">{issueError("startsAt")}</p>}
        </div>
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-ends`}>结束时间（本机时间，可留空）</label>
          <Input id={`${formPrefix}-ends`} type="datetime-local" value={issueForm.endsAt} disabled={writesBlocked}
            aria-invalid={!!issueError("endsAt")} aria-describedby={issueError("endsAt") ? `${formPrefix}-ends-error` : undefined}
            onBlur={() => touchIssue("endsAt")} onChange={event => changeIssue("endsAt", event.target.value)} />
          {issueError("endsAt") && <p id={`${formPrefix}-ends-error`} className="text-xs text-destructive">{issueError("endsAt")}</p>}
        </div>
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-backdate`}>追溯原因（过去生效须填写）</label>
          <Input id={`${formPrefix}-backdate`} maxLength={200} value={issueForm.backdateReason} disabled={writesBlocked}
            aria-invalid={!!issueError("backdateReason")} aria-describedby={issueError("backdateReason") ? `${formPrefix}-backdate-error` : undefined}
            onBlur={() => touchIssue("backdateReason")} onChange={event => changeIssue("backdateReason", event.target.value)} />
          {issueError("backdateReason") && <p id={`${formPrefix}-backdate-error`} className="text-xs text-destructive">{issueError("backdateReason")}</p>}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" size="sm" disabled={writesBlocked || Object.values(issueErrors).some(Boolean)}>核对并签发</Button>
        <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => {
          setIssueOpen(false)
          setActionError("")
        }}>收起</Button>
      </div>
    </form>}

    <div className="space-y-2 border-t pt-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h3 className="text-sm font-medium">授权记录与审计</h3>
        <Button type="button" size="sm" variant="outline" disabled={listRead.loading} onClick={() => { setNow(Date.now()); setListVersion(value => value + 1) }}>刷新记录</Button>
      </div>
      {listRead.error && <ReadErrorNotice error={listRead.error} retry={listRead.reload} hasSnapshot={!!listData} />}
      {!listData && !listRead.error && <p role="status" className="text-sm text-muted-foreground">正在读取授权记录…</p>}
      {listData && <div className="overflow-x-auto" aria-busy={listRead.loading || undefined}>
        <table className="saas-table">
          <caption className="sr-only">本店授权记录、追溯与操作者</caption>
          <thead><tr>
            <th scope="col">授权记录</th><th scope="col">档位 / 类型</th><th scope="col">授权期</th>
            <th scope="col">状态</th><th scope="col">审计</th><th scope="col" data-table-action>操作</th>
          </tr></thead>
          <tbody>
            {listData.results.length === 0 && <tr><td colSpan={6}>{listRead.loading ? "正在刷新授权记录…" : "本店尚无授权记录。"}</td></tr>}
            {listData.results.map(row => {
              const state = rowStatus(row)
              return <tr key={row.id}>
                <th scope="row" className="font-mono text-xs break-all">{row.id}</th>
                <td>{TIER_LABELS[row.tier]} · {KIND_LABELS[row.kind]}
                  {row.backdate_reason && <span className="block text-xs text-muted-foreground">追溯原因：{row.backdate_reason}</span>}
                </td>
                <td className="whitespace-nowrap text-xs">{formatDateTime(row.starts_at)}<span className="block text-muted-foreground">至 {formatDateTime(row.ends_at)}</span></td>
                <td><Status value={state.value} label={state.label} tone={state.tone} />
                  {row.activated_at && <span className="block text-xs text-muted-foreground">激活 {formatDateTime(row.activated_at)}</span>}
                  {row.voided_at && <span className="block text-xs text-muted-foreground">作废 {formatDateTime(row.voided_at)}</span>}
                </td>
                <td className="text-xs text-muted-foreground">
                  <span className="block">签发 {formatDateTime(row.created_at)} · {actorLabel(row.created_by)}</span>
                  {row.activated_by_account_id !== null && <span className="block">激活经办账号 #{row.activated_by_account_id}</span>}
                  {row.voided_at && <span className="block">作废人 {row.voided_by ? actorLabel(row.voided_by) : "—"}{row.void_reason ? ` · ${row.void_reason}` : ""}</span>}
                  {row.reissued_from && <span className="block break-all">补发自 {row.reissued_from}</span>}
                </td>
                <td data-table-action>
                  <div className="admin-table-actions ml-auto flex flex-wrap justify-end gap-1">
                    <Button type="button" size="sm" variant="outline" onClick={() => onContract(row.contract_id)}>查看合同</Button>
                    {!row.voided_at && <Button type="button" size="sm" variant="outline" disabled={writesBlocked} onClick={() => {
                      setActionError("")
                      setNotice("")
                      setVoidReason("")
                      setVoidTouched(false)
                      setVoidTarget(row)
                    }}>作废</Button>}
                    {row.voided_at && Date.parse(row.ends_at) > now && <Button type="button" size="sm" variant="outline" disabled={writesBlocked} onClick={() => {
                      const current = Date.now()
                      setNow(current)
                      if (Date.parse(row.ends_at) <= current) {
                        setActionError("授权有效期已变化，请刷新记录后核对")
                        return
                      }
                      setActionError("")
                      setNotice("")
                      setReissueTarget(row)
                    }}>补发</Button>}
                  </div>
                </td>
              </tr>
            })}
          </tbody>
        </table>
      </div>}
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>{listData ? `本页 ${listData.results.length} 条` : "记录未读取"}</span>
        <div className="flex items-center gap-2">
          <Button type="button" size="sm" variant="outline" disabled={cursorStack.length <= 1 || listRead.loading}
            onClick={() => setCursorStack(stack => stack.slice(0, -1))}>上一页</Button>
          <Button type="button" size="sm" variant="outline" disabled={!listData?.next_cursor || listRead.loading}
            onClick={() => {
              const next = listData?.next_cursor
              if (next) setCursorStack(stack => [...stack, next])
            }}>下一页</Button>
        </div>
      </div>
    </div>

    <div className="space-y-2 border-t pt-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h3 className="text-sm font-medium">激活经办人</h3>
        <Button type="button" size="sm" variant="outline" aria-expanded={activatorOpen} aria-controls={activatorPanelId}
          disabled={busy} onClick={() => {
            setActivatorOpen(value => !value)
            setActionError("")
            setNotice("")
          }}>{activatorOpen ? "收起激活经办人" : "读取激活经办人"}</Button>
      </div>
      {activatorOpen && <div id={activatorPanelId} className="space-y-3">
        <form className="flex flex-wrap items-end gap-2" onSubmit={submitNewActivator} noValidate>
          <div className="grid gap-1.5">
            <label className="text-sm font-medium" htmlFor={`${formPrefix}-activator`}>门店后台账号编号</label>
            <Input id={`${formPrefix}-activator`} inputMode="numeric" maxLength={20} value={activatorInput}
              disabled={writesBlocked} aria-invalid={activatorTouched && !!activatorInputError}
              onBlur={() => setActivatorTouched(true)} onChange={event => setActivatorInput(event.target.value)} />
            {activatorTouched && activatorInputError && <p className="text-xs text-destructive">{activatorInputError}</p>}
          </div>
          <Button type="submit" size="sm" disabled={writesBlocked || (activatorTouched && !!activatorInputError)}>核对并授权</Button>
          <p className="w-full text-xs text-muted-foreground">仅本店可登录后台的账号可设为激活经办人；门店库不可用时显示身份未知。</p>
        </form>
        {activatorRead.error && <ReadErrorNotice error={activatorRead.error} retry={activatorRead.reload} hasSnapshot={!!activatorData} />}
        {!activatorData && !activatorRead.error && <p role="status" className="text-sm text-muted-foreground">正在读取激活经办人…</p>}
        {activatorData && <div className="overflow-x-auto" aria-busy={activatorRead.loading || undefined}>
          <table className="saas-table">
            <caption className="sr-only">本店激活经办人授权与身份核验</caption>
            <thead><tr><th scope="col">账号</th><th scope="col">昵称 / 业务编号</th><th scope="col">授权状态</th><th scope="col">身份核验</th><th scope="col" data-table-action>操作</th></tr></thead>
            <tbody>
              {activatorData.results.length === 0 && <tr><td colSpan={5}>{activatorRead.loading ? "正在刷新激活经办人…" : "本店尚无激活经办人授权记录。"}</td></tr>}
              {activatorData.results.map(row => <tr key={row.account_id}>
                <th scope="row">#{row.account_id}</th>
                <td>{row.nickname || "—"}<span className="block font-mono text-xs text-muted-foreground">{row.account_no}</span></td>
                <td><Status value={row.grant_active} label={row.grant_active ? "已授权" : "已撤销"} tone={row.grant_active ? "success" : "muted"} /></td>
                <td className="text-xs">{identityText(row.identity_status, row.account_eligible)}</td>
                <td data-table-action>
                  <div className="admin-table-actions ml-auto flex justify-end gap-1">
                    {row.grant_active
                      ? <Button type="button" size="sm" variant="outline" disabled={writesBlocked} onClick={() => {
                        setActionError("")
                        setNotice("")
                        setActivatorConfirm({ accountId: row.account_id, active: false, row })
                      }}>撤销</Button>
                      : <Button type="button" size="sm" variant="outline" disabled={writesBlocked || row.account_eligible === false} onClick={() => {
                        setActionError("")
                        setNotice("")
                        setActivatorConfirm({ accountId: row.account_id, active: true, row })
                      }}>授权</Button>}
                  </div>
                </td>
              </tr>)}
            </tbody>
          </table>
        </div>}
      </div>}
    </div>

    <Dialog open={Boolean(issueDraft)} onOpenChange={next => { if (!next) closeIssueDraft() }}>
      <DialogContent closeDisabled={busy} className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>确认签发授权码</DialogTitle>
          <DialogDescription>请核对门店、档位、合同应收和授权期。确认后生成明文授权码，仅显示一次。</DialogDescription>
        </DialogHeader>
        {issueDraft && <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
          <div><dt className="text-xs text-muted-foreground">档位 / 类型</dt><dd>{TIER_LABELS[issueDraft.tier]} · {KIND_LABELS[issueDraft.kind]}</dd></div>
          <div><dt className="text-xs text-muted-foreground">合同应收</dt><dd className="tabular-nums">{issueDraft.amount_due_fen === undefined ? "按档位默认年费" : `¥${formatRmbFen(issueDraft.amount_due_fen)}`}</dd></div>
          <div><dt className="text-xs text-muted-foreground">开始时间</dt><dd>{issueDraft.starts_at ? formatDateTime(issueDraft.starts_at) : "服务端默认"}</dd></div>
          <div><dt className="text-xs text-muted-foreground">结束时间</dt><dd>{issueDraft.ends_at ? formatDateTime(issueDraft.ends_at) : "服务端默认"}</dd></div>
          {issueDraft.backdate_reason && <div className="col-span-2"><dt className="text-xs text-muted-foreground">追溯原因</dt><dd>{issueDraft.backdate_reason}</dd></div>}
        </dl>}
        {actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
        <p className="text-xs leading-5 text-muted-foreground">同一门店已有待生效或待激活授权时服务端会拒绝；结果未确认时不会自动重试或补发。过去生效时间以服务端规则和追溯原因留审计。</p>
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={closeIssueDraft}>返回修改</Button>
          <Button type="button" disabled={busy || writesBlocked || !issueDraft} onClick={() => void submitIssue()}>{busy ? "正在签发…" : "确认签发"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={Boolean(voidTarget)} onOpenChange={next => { if (!next) closeVoidTarget() }}>
      <DialogContent closeDisabled={busy} className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>确认作废授权记录</DialogTitle>
          <DialogDescription>作废后该授权码不能用于激活；已生效的授权不能通过作废取消。请填写原因并核对原记录。</DialogDescription>
        </DialogHeader>
        {voidTarget && <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
          <div><dt className="text-xs text-muted-foreground">档位 / 类型</dt><dd>{TIER_LABELS[voidTarget.tier]} · {KIND_LABELS[voidTarget.kind]}</dd></div>
          <div><dt className="text-xs text-muted-foreground">授权期</dt><dd>{formatDateTime(voidTarget.starts_at)} 至 {formatDateTime(voidTarget.ends_at)}</dd></div>
          <div><dt className="text-xs text-muted-foreground">记录编号</dt><dd className="break-all font-mono text-xs">{voidTarget.id}</dd></div>
        </dl>}
        <div className="grid gap-1.5">
          <label className="text-sm font-medium" htmlFor={`${formPrefix}-void-reason`}>作废原因（必填，不超过200字）</label>
          <Textarea id={`${formPrefix}-void-reason`} maxLength={200} value={voidReason} disabled={busy || writesBlocked}
            aria-invalid={voidTouched && !!voidReasonError} onBlur={() => setVoidTouched(true)}
            onChange={event => setVoidReason(event.target.value)} />
          {voidTouched && voidReasonError && <p className="text-xs text-destructive">{voidReasonError}</p>}
        </div>
        {actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={closeVoidTarget}>取消</Button>
          <Button type="button" variant="destructive" disabled={busy || writesBlocked || !!voidReasonError}
            onClick={() => void submitVoid()}>{busy ? "正在作废…" : "确认作废"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={Boolean(reissueTarget)} onOpenChange={next => { if (!next) closeReissueTarget() }}>
      <DialogContent closeDisabled={busy} className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>确认补发授权码</DialogTitle>
          <DialogDescription>补发沿用原授权条款、合同和全部收款记录；原码保持作废，新明文码仅显示一次。</DialogDescription>
        </DialogHeader>
        {reissueTarget && <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
          <div><dt className="text-xs text-muted-foreground">档位 / 类型</dt><dd>{TIER_LABELS[reissueTarget.tier]} · {KIND_LABELS[reissueTarget.kind]}</dd></div>
          <div><dt className="text-xs text-muted-foreground">授权期</dt><dd>{formatDateTime(reissueTarget.starts_at)} 至 {formatDateTime(reissueTarget.ends_at)}</dd></div>
          <div><dt className="text-xs text-muted-foreground">合同编号</dt><dd className="break-all font-mono text-xs">{reissueTarget.contract_id}</dd></div>
        </dl>}
        {actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={closeReissueTarget}>取消</Button>
          <Button type="button" disabled={busy || writesBlocked || !reissueTarget} onClick={() => void submitReissue()}>{busy ? "正在补发…" : "确认补发"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={Boolean(activatorConfirm)} onOpenChange={next => { if (!next) closeActivatorConfirm() }}>
      <DialogContent closeDisabled={busy} className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{activatorConfirm?.active ? "确认授权激活经办人" : "确认撤销激活经办人"}</DialogTitle>
          <DialogDescription>请核对门店和门店后台账号；只有本店可登录后台的账号可激活授权码。</DialogDescription>
        </DialogHeader>
        {activatorConfirm && <dl className="grid grid-cols-2 gap-2 text-sm">
          <div><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
          <div><dt className="text-xs text-muted-foreground">门店后台账号</dt><dd>#{activatorConfirm.accountId}</dd></div>
          {activatorConfirm.row && <div className="col-span-2"><dt className="text-xs text-muted-foreground">当前记录</dt><dd>{activatorConfirm.row.nickname || "—"} · {activatorConfirm.row.account_no} · {identityText(activatorConfirm.row.identity_status, activatorConfirm.row.account_eligible)}</dd></div>}
          <div className="col-span-2"><dt className="text-xs text-muted-foreground">操作</dt><dd>{activatorConfirm.active ? "设为本店激活经办人" : "撤销本店激活经办人授权"}</dd></div>
        </dl>}
        {actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={closeActivatorConfirm}>取消</Button>
          <Button type="button" variant={activatorConfirm?.active ? "default" : "destructive"} disabled={busy || writesBlocked || !activatorConfirm}
            onClick={() => void submitActivator()}>{busy ? "正在保存…" : activatorConfirm?.active ? "确认授权" : "确认撤销"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={Boolean(graceConfirm)} onOpenChange={next => { if (!next) closeGraceConfirm() }}>
      <DialogContent closeDisabled={busy} className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>确认调整本店宽限期</DialogTitle>
          <DialogDescription>仅影响本店，平台默认和其他门店不变。请核对调整前后的天数和缩短风险。</DialogDescription>
        </DialogHeader>
        {graceConfirm && <dl className="grid grid-cols-2 gap-2 text-sm">
          <div className="col-span-2"><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
          <div>
            <dt className="text-xs text-muted-foreground">调整前</dt>
            <dd className="tabular-nums">{graceConfirm.plan.beforeDays} 天（{graceConfirm.plan.beforeOverride === null ? "平台默认" : "单店覆盖"}）</dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">调整后</dt>
            <dd className="tabular-nums">{graceConfirm.plan.afterDays} 天（{graceConfirm.plan.afterOverride === null ? "恢复平台默认" : "单店覆盖"}）</dd>
          </div>
          <div className="col-span-2">
            <dt className="text-xs text-muted-foreground">影响范围</dt>
            <dd>仅本店生效；平台默认和其他门店不受影响。
              {graceConfirm.plan.afterOverride !== null && graceConfirm.plan.beforeOverride === null &&
                <span className="block text-xs text-muted-foreground">改为单店覆盖后，本店不再跟随平台默认宽限期。</span>}
            </dd>
          </div>
          {graceConfirm.plan.shortens && <div className="col-span-2">
            <dt className="text-xs text-muted-foreground">缩短风险</dt>
            <dd className="text-destructive">本店宽限期从 {graceConfirm.plan.beforeDays} 天缩短为 {graceConfirm.plan.afterDays} 天（减少 {graceConfirm.plan.beforeDays - graceConfirm.plan.afterDays} 天），本店授权可能更早进入已到期或受限状态。</dd>
          </div>}
        </dl>}
        {actionError && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{actionError}</p>}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={closeGraceConfirm}>取消</Button>
          <Button type="button" variant={graceConfirm?.plan.shortens ? "destructive" : "default"}
            disabled={busy || writesBlocked || !graceConfirm} onClick={() => void submitGrace()}>
            {busy
              ? (graceStage === "checking" ? "正在核对原值…" : "正在保存…")
              : (graceConfirm?.plan.afterOverride === null ? "确认恢复默认" : "确认调整")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={Boolean(revealed)} onOpenChange={next => { if (!next) setRevealed(null) }}>
      <DialogContent closeDisabled={false} className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{revealed?.action === "reissue" ? "授权码已补发" : "授权码已签发"}</DialogTitle>
          <DialogDescription>明文授权码仅显示这一次。请当场记录或复制给门店激活；关闭后本次视图即忘记，不能再次查看。</DialogDescription>
        </DialogHeader>
        {revealed && <div className="space-y-3">
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <div><dt className="text-xs text-muted-foreground">门店</dt><dd>{store.name}（{store.slug}）</dd></div>
            <div><dt className="text-xs text-muted-foreground">档位 / 类型</dt><dd>{TIER_LABELS[revealed.record.tier]} · {KIND_LABELS[revealed.record.kind]}</dd></div>
            <div><dt className="text-xs text-muted-foreground">授权期</dt><dd>{formatDateTime(revealed.record.starts_at)} 至 {formatDateTime(revealed.record.ends_at)}</dd></div>
            <div><dt className="text-xs text-muted-foreground">合同编号</dt><dd className="break-all font-mono text-xs">{revealed.record.contract_id}</dd></div>
          </dl>
          <div className="rounded-md border bg-muted/20 p-3">
            <p className="text-xs text-muted-foreground">明文授权码（不自动复制、不持久化、不进入页面历史）</p>
            <code className="mt-1 block select-all break-all font-mono text-sm">{revealed.code}</code>
          </div>
          <p className="text-xs leading-5 text-muted-foreground">系统只保存摘要，不保存明文，也不会在列表或日志中回显。丢失后请核对原记录并作废补发。</p>
        </div>}
        <DialogFooter>
          <Button type="button" onClick={() => setRevealed(null)}>已记录并关闭</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </section>
}
