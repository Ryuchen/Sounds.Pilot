import { useEffect, useRef, useState } from "react"
import { formatDateTime, requestId } from "@pilot/shared"
import { ReadErrorNotice } from "@/components/page-data-state"
import { SaasField as Field } from "@/components/SaasField"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import {
  CUSTOMIZATION_EVENT_LABELS,
  CUSTOMIZATION_OPERATION_LABELS,
  CustomizationStorageError,
  clearCustomizationMarker,
  createAcceptIntent,
  createApproveIntent,
  createDeliverIntent,
  createPublishIntent,
  createQuoteIntent,
  createReceiptIntent,
  customizationContext,
  customizationFailure,
  customizationRetryId,
  customizationSessionMatches,
  customizationState,
  customizationWriteMessage,
  formatFen,
  localDateTimeToInstant,
  parseCustomizationDetail,
  parseProjectId,
  parseWriteResponse,
  readCustomizationMarker,
  recoverCustomizationWrite,
  saveCustomizationMarker,
  submitCustomizationWrite,
  type AcceptForm,
  type ApproveForm,
  type CustomizationAction,
  type CustomizationContext,
  type CustomizationDetail,
  type CustomizationEvent,
  type CustomizationIntent,
  type CustomizationMarker,
  type CustomizationOperation,
  type CustomizationResult,
  type DeliverForm,
  type QuoteForm,
  type ReceiptForm,
} from "@/lib/platform-h5-customization"
import { platformRequest, platformSession } from "@/lib/platform-session"

type Mode = "lookup" | "quote"
type ActionFormState = {
  eventAt: string
  evidenceRef: string
  evidenceSha256: string
  artifactRef: string
  artifactSha256: string
  amountYuan: string
}

const EMPTY_QUOTE: QuoteForm = {
  contractNumber: "",
  contractVersion: "",
  scope: "",
  amountYuan: "",
  deliveryDueOn: "",
}
const EMPTY_ACTION: ActionFormState = {
  eventAt: "",
  evidenceRef: "",
  evidenceSha256: "",
  artifactRef: "",
  artifactSha256: "",
  amountYuan: "",
}
const TIME_LABELS: Record<Exclude<CustomizationAction, "publish">, string> = {
  approve: "审批时间",
  receipts: "实收时间",
  deliver: "交付时间",
  accept: "验收时间",
}

function browserStorage(): Storage | undefined {
  try {
    return typeof sessionStorage === "undefined" ? undefined : sessionStorage
  } catch {
    return undefined
  }
}

function errorText(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "操作未完成，请核对后重试"
}

function errorStatus(cause: unknown): number {
  if (typeof cause !== "object" || cause === null || !("status" in cause)) return 0
  return typeof cause.status === "number" ? cause.status : 0
}

function projectsPath(storeSlug: string) {
  return `saas/modules/${storeSlug}/h5-customization-projects` as const
}
function projectPath(storeSlug: string, projectId: string) {
  return `saas/modules/${storeSlug}/h5-customization-projects/${projectId}` as const
}
function actionPath(storeSlug: string, projectId: string, action: CustomizationAction) {
  return `saas/modules/${storeSlug}/h5-customization-projects/${projectId}/${action}` as const
}
function receiptPath(storeSlug: string, requestKey: string) {
  return `saas/modules/${storeSlug}/receipts/${encodeURIComponent(requestKey)}` as const
}

function buildActionIntent(
  context: CustomizationContext,
  detail: CustomizationDetail,
  action: CustomizationAction,
  form: ActionFormState,
  id: string,
  now = Date.now(),
): CustomizationIntent {
  switch (action) {
    case "approve": {
      const input: ApproveForm = {
        signedAt: localDateTimeToInstant(form.eventAt, TIME_LABELS.approve, now),
        evidenceRef: form.evidenceRef,
        evidenceSha256: form.evidenceSha256,
      }
      return createApproveIntent(context, detail, input, id, now)
    }
    case "receipts": {
      const input: ReceiptForm = {
        amountYuan: form.amountYuan,
        receivedAt: localDateTimeToInstant(form.eventAt, TIME_LABELS.receipts, now),
        evidenceRef: form.evidenceRef,
        evidenceSha256: form.evidenceSha256,
      }
      return createReceiptIntent(context, detail, input, id, now)
    }
    case "deliver": {
      const input: DeliverForm = {
        artifactRef: form.artifactRef,
        artifactSha256: form.artifactSha256,
        deliveredAt: localDateTimeToInstant(form.eventAt, TIME_LABELS.deliver, now),
      }
      return createDeliverIntent(context, detail, input, id, now)
    }
    case "accept": {
      const input: AcceptForm = {
        acceptedAt: localDateTimeToInstant(form.eventAt, TIME_LABELS.accept, now),
        evidenceRef: form.evidenceRef,
        evidenceSha256: form.evidenceSha256,
      }
      return createAcceptIntent(context, detail, input, id, now)
    }
    case "publish":
      return createPublishIntent(context, detail, id)
  }
  return createPublishIntent(context, detail, id)
}

function successText(result: CustomizationResult): string {
  if (result.operation === "quote") {
    return `报价已登记：合同 ${result.project.contract_number} v${result.project.contract_version}，项目编号 ${result.project.id}。`
  }
  if (result.operation === "receipts") {
    return `已核对收款 ${formatFen(result.receipt.amount_fen)}，累计实收 ${formatFen(result.amountReceivedFen)}。`
  }
  const label = CUSTOMIZATION_OPERATION_LABELS[result.operation]
  return result.event.version > 0
    ? `${label}已登记（v${result.event.version}）。`
    : `${label}已登记。`
}

export function PlatformH5Customization({
  storeSlug,
  storeName,
}: {
  storeSlug: string
  storeName: string
}) {
  const session = platformSession()
  const context = customizationContext(session, storeSlug)
  if (!context) {
    return (
      <details className="rounded-lg border border-border bg-card">
        <summary className="cursor-pointer px-4 py-3 text-sm font-semibold outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
          私人定制
        </summary>
        <p className="border-t border-border px-4 py-3 text-sm text-muted-foreground">
          当前平台身份、模块能力或登录状态不可用，未读取或写入私人定制项目。
        </p>
      </details>
    )
  }
  return (
    <CustomizationPanel
      key={`${context.storeSlug}:${context.actorId}:${context.sessionId}`}
      context={context}
      storeName={storeName}
    />
  )
}

function CustomizationPanel({
  context,
  storeName,
}: {
  context: CustomizationContext
  storeName: string
}) {
  const storage = browserStorage()
  const [initial] = useState<{ marker: CustomizationMarker | null; error: string }>(() => {
    try {
      return { marker: readCustomizationMarker(storage, context), error: "" }
    } catch (cause) {
      return { marker: null, error: errorText(cause) }
    }
  })
  const [pending, setPending] = useState<CustomizationMarker | null>(initial.marker)
  const [storageError] = useState(initial.error)
  const [pendingNotFound, setPendingNotFound] = useState(false)
  const [recoveryMessage, setRecoveryMessage] = useState("")
  const [recoveryBusy, setRecoveryBusy] = useState(false)
  const [mode, setMode] = useState<Mode>(initial.marker?.operation === "quote" ? "quote" : "lookup")
  const [lookupInput, setLookupInput] = useState(initial.marker?.projectId ?? "")
  const [lookupTarget, setLookupTarget] = useState("")
  const [lookupTouched, setLookupTouched] = useState(false)
  const [detail, setDetail] = useState<CustomizationDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState("")
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState("")
  const [success, setSuccess] = useState("")
  const [denied, setDenied] = useState(false)
  const [quoteForm, setQuoteForm] = useState<QuoteForm>(EMPTY_QUOTE)
  const [quoteTouched, setQuoteTouched] = useState(false)
  const [quoteConfirm, setQuoteConfirm] = useState(false)
  const [action, setAction] = useState<CustomizationAction | null>(null)
  const [actionForm, setActionForm] = useState<ActionFormState>(EMPTY_ACTION)
  const [actionTouched, setActionTouched] = useState(false)
  const [actionConfirm, setActionConfirm] = useState(false)
  const mounted = useRef(true)
  const readSequence = useRef(0)
  const writeSequence = useRef(0)
  const activeRequestId = useRef(requestId("h5-customization"))

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      readSequence.current += 1
      writeSequence.current += 1
    }
  }, [])

  function sessionStillAllowed(): boolean {
    const session = platformSession()
    return customizationSessionMatches(session, context)
  }
  function readLive(sequence: number): boolean {
    return mounted.current && sequence === readSequence.current && sessionStillAllowed()
  }
  function deny(message = "当前平台权限或登录状态已变化，已停止读写；原请求标记未清除。") {
    if (!mounted.current) return
    setDenied(true)
    setDetail(null)
    setAction(null)
    setSuccess("")
    setActionError(message)
  }
  function denyIfSessionLost(): boolean {
    if (sessionStillAllowed()) return false
    deny()
    return true
  }

  async function loadProject(rawId: string) {
    if (denied || !sessionStillAllowed()) {
      denyIfSessionLost()
      return
    }
    let projectId: string
    try {
      projectId = parseProjectId(rawId)
    } catch (cause) {
      setLookupTouched(true)
      setDetailError(errorText(cause))
      return
    }
    const sequence = ++readSequence.current
    setLookupInput(projectId)
    setLookupTarget(projectId)
    setLookupTouched(true)
    setDetailLoading(true)
    setDetailError("")
    setDetail(previous => previous?.project.id.toLowerCase() === projectId ? previous : null)
    try {
      const raw = await platformRequest<unknown>(projectPath(context.storeSlug, projectId))
      const parsed = parseCustomizationDetail(raw, { storeSlug: context.storeSlug, projectId })
      if (!readLive(sequence)) return
      setDetail(parsed)
    } catch (cause) {
      if (!mounted.current || sequence !== readSequence.current) return
      if (denyIfSessionLost()) return
      if (errorStatus(cause) === 403 || errorStatus(cause) === 401) {
        deny(customizationWriteMessage(cause))
        return
      }
      setDetailError(errorText(cause))
    } finally {
      if (mounted.current && sequence === readSequence.current) setDetailLoading(false)
    }
  }

  function canAttempt(operation: CustomizationOperation, projectId: string | null): boolean {
    if (busy || recoveryBusy || denied || storageError) return false
    if (!pending) return true
    return pendingNotFound && pending.operation === operation && pending.projectId === projectId
  }

  function requestIdFor(operation: CustomizationOperation, projectId: string | null): string | null {
    return customizationRetryId(pending, pendingNotFound, operation, projectId, activeRequestId.current)
  }

  async function performWrite(intent: CustomizationIntent) {
    const sequence = ++writeSequence.current
    let lastClear = true
    setBusy(true)
    setActionError("")
    setSuccess("")
    setQuoteConfirm(false)
    setActionConfirm(false)
    try {
      const outcome = await submitCustomizationWrite(intent, {
        save: marker => {
          saveCustomizationMarker(storage, context, marker)
          if (mounted.current && sequence === writeSequence.current) {
            setPending(marker)
            setPendingNotFound(false)
            setRecoveryMessage("")
          }
        },
        send: async current => {
          if (!sessionStillAllowed()) throw new Error("平台登录或权限已变化，本次未发送")
          if (current.operation === "quote") {
            const raw = await platformRequest<unknown>(projectsPath(context.storeSlug), {
              method: "POST",
              data: current.payload,
            })
            return parseWriteResponse(raw, current)
          }
          const raw = await platformRequest<unknown>(
            actionPath(context.storeSlug, current.projectId, current.operation),
            { method: "POST", data: current.payload },
          )
          return parseWriteResponse(raw, current)
        },
        clear: marker => {
          lastClear = clearCustomizationMarker(storage, context, marker)
          return lastClear
        },
      })
      if (!mounted.current || sequence !== writeSequence.current) return
      if (denyIfSessionLost()) return
      if (outcome.cleared) {
        setPending(null)
        setPendingNotFound(false)
        setRecoveryMessage("")
        activeRequestId.current = requestId("h5-customization")
      } else {
        setActionError("已收到成功回执，但浏览器未能清除核对标记；请勿重复提交，刷新后按原请求号查回。")
      }
      setSuccess(successText(outcome.result))
      if (intent.operation === "quote") {
        setQuoteForm(EMPTY_QUOTE)
        setQuoteTouched(false)
        if (outcome.result.operation === "quote") {
          setLookupInput(outcome.result.project.id)
          setLookupTarget(outcome.result.project.id)
          setMode("lookup")
          if (outcome.cleared) await loadProject(outcome.result.project.id)
        }
      } else {
        setActionForm(EMPTY_ACTION)
        setActionTouched(false)
        setAction(null)
        if (detail && detail.project.id === intent.projectId && outcome.cleared) {
          await loadProject(intent.projectId)
        }
      }
    } catch (cause) {
      if (!mounted.current || sequence !== writeSequence.current) return
      if (denyIfSessionLost()) return
      if (cause instanceof CustomizationStorageError) {
        setActionError(cause.message)
        return
      }
      const failure = customizationFailure(cause)
      if (failure.kind === "denied") {
        deny(customizationWriteMessage(cause))
        return
      }
      if (failure.clear) {
        if (lastClear) {
          setPending(null)
          setPendingNotFound(false)
          setRecoveryMessage("")
          activeRequestId.current = requestId("h5-customization")
        } else {
          setActionError("操作被拒绝，但浏览器未能清除核对标记；请刷新后按原请求号查回。")
          return
        }
      }
      setActionError(customizationWriteMessage(cause))
    } finally {
      if (mounted.current && sequence === writeSequence.current) setBusy(false)
    }
  }

  async function submitQuote() {
    if (!canAttempt("quote", null)) return
    const id = requestIdFor("quote", null)
    if (!id) return
    let intent: CustomizationIntent
    try {
      intent = createQuoteIntent(context, quoteForm, id)
    } catch (cause) {
      setQuoteTouched(true)
      setActionError(errorText(cause))
      return
    }
    await performWrite(intent)
  }

  async function submitAction() {
    if (!detail || !action || !canAttempt(action, detail.project.id)) return
    const id = requestIdFor(action, detail.project.id)
    if (!id) return
    let intent: CustomizationIntent
    try {
      intent = buildActionIntent(context, detail, action, actionForm, id)
    } catch (cause) {
      setActionTouched(true)
      setActionError(errorText(cause))
      return
    }
    await performWrite(intent)
  }

  async function recoverPending() {
    const marker = pending
    if (!marker || recoveryBusy || denied || storageError || !sessionStillAllowed()) return
    const sequence = ++writeSequence.current
    setRecoveryBusy(true)
    setActionError("")
    setSuccess("")
    setRecoveryMessage("")
    try {
      const outcome = await recoverCustomizationWrite(marker, {
        read: async current => {
          if (!sessionStillAllowed()) throw new Error("平台登录或权限已变化，未读取回执")
          return platformRequest<unknown>(receiptPath(context.storeSlug, current.client_request_id))
        },
        clear: current => clearCustomizationMarker(storage, context, current),
      })
      if (!mounted.current || sequence !== writeSequence.current) return
      if (denyIfSessionLost()) return
      if (outcome.status === "NOT_FOUND") {
        setPendingNotFound(true)
        setRecoveryMessage("未找到原请求结果；原请求编号继续保留。核对后可重新填写原内容并用原请求号重试，不会换号。")
        const markerOperation = marker.operation
        if (markerOperation === "quote") {
          setMode("quote")
        } else if (detail && detail.project.id === marker.projectId && action === null) {
          setAction(markerOperation)
          setActionForm(EMPTY_ACTION)
          setActionTouched(false)
          setActionConfirm(false)
        }
        return
      }
      if (outcome.cleared) {
        setPending(null)
        setPendingNotFound(false)
        activeRequestId.current = requestId("h5-customization")
      } else {
        setActionError("已确认原请求成功，但浏览器未能清除核对标记；请勿重复提交。")
      }
      setRecoveryMessage("已按原请求号查回成功回执，未重复写入。")
      setSuccess(successText(outcome.result))
      if (marker.operation === "quote") {
        setQuoteForm(EMPTY_QUOTE)
        setQuoteTouched(false)
        setQuoteConfirm(false)
      } else {
        setActionForm(EMPTY_ACTION)
        setActionTouched(false)
        setActionConfirm(false)
        setAction(null)
      }
      if (outcome.result.operation === "quote") {
        setLookupInput(outcome.result.project.id)
        setLookupTarget(outcome.result.project.id)
        setMode("lookup")
        if (outcome.cleared) await loadProject(outcome.result.project.id)
      } else if (marker.projectId && outcome.cleared) {
        setLookupInput(marker.projectId)
        setLookupTarget(marker.projectId)
        setMode("lookup")
        await loadProject(marker.projectId)
      }
    } catch (cause) {
      if (!mounted.current || sequence !== writeSequence.current) return
      if (denyIfSessionLost()) return
      if (cause instanceof CustomizationStorageError) {
        setActionError(cause.message)
        return
      }
      const failure = customizationFailure(cause)
      if (failure.kind === "denied") {
        deny(customizationWriteMessage(cause))
        return
      }
      setActionError(`${customizationWriteMessage(cause)} 原请求标记仍保留。`)
    } finally {
      if (mounted.current && sequence === writeSequence.current) setRecoveryBusy(false)
    }
  }

  const lookupText = lookupInput.trim()
  let lookupIssue: string | null = null
  if (!lookupText) lookupIssue = "请填写项目编号"
  else {
    try {
      parseProjectId(lookupText)
    } catch (cause) {
      lookupIssue = errorText(cause)
    }
  }
  const snapshotMatches = detail !== null && lookupTarget !== "" &&
    detail.project.id.toLowerCase() === lookupTarget.toLowerCase()
  const state = detail ? customizationState(detail) : null
  const availableActions: CustomizationAction[] = []
  if (state && detail) {
    if (state.canApprove) availableActions.push("approve")
    if (state.canRecordPayment) availableActions.push("receipts")
    if (state.canDeliver) availableActions.push("deliver")
    if (state.canAccept) availableActions.push("accept")
    if (state.canPublish) availableActions.push("publish")
  }
  let quoteIssue: string | null = null
  try {
    createQuoteIntent(context, quoteForm, "validate-quote")
  } catch (cause) {
    quoteIssue = errorText(cause)
  }
  let actionIssue: string | null = null
  if (detail && action) {
    try {
      buildActionIntent(context, detail, action, actionForm, "validate-action")
    } catch (cause) {
      actionIssue = errorText(cause)
    }
  }
  const quoteBlocked = busy || recoveryBusy || denied || !!storageError || !canAttempt("quote", null)
  const actionBlocked = busy || recoveryBusy || denied || !!storageError ||
    !detail || !action || !canAttempt(action, detail.project.id)
  const canSubmitQuote = !quoteBlocked && quoteConfirm && quoteIssue === null
  const canSubmitAction = !actionBlocked && actionConfirm && actionIssue === null

  function updateQuote<K extends keyof QuoteForm>(key: K, value: QuoteForm[K]) {
    setQuoteForm(old => ({ ...old, [key]: value }))
    setQuoteTouched(true)
    setQuoteConfirm(false)
    setActionError("")
    setSuccess("")
  }
  function updateAction<K extends keyof ActionFormState>(key: K, value: ActionFormState[K]) {
    setActionForm(old => ({ ...old, [key]: value }))
    setActionTouched(true)
    setActionConfirm(false)
    setActionError("")
    setSuccess("")
  }
  function selectAction(next: CustomizationAction) {
    if (!detail || busy || recoveryBusy || denied || storageError || !canAttempt(next, detail.project.id)) return
    if (action === next) return
    setAction(next)
    setActionForm(EMPTY_ACTION)
    setActionTouched(false)
    setActionConfirm(false)
    setActionError("")
    setSuccess("")
  }

  const timeLabel = action && action !== "publish" ? TIME_LABELS[action] : ""
  const targetProject = detail?.project
  const latestDelivery = state?.latestDelivery ?? null

  return (
    <details
      className="rounded-lg border border-border bg-card"
      aria-busy={busy || recoveryBusy || detailLoading || undefined}
    >
      <summary className="cursor-pointer rounded-sm px-4 py-3 text-sm font-semibold outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
        私人定制
        <span className="ml-2 text-xs font-normal text-muted-foreground">
          独立 H5 项目合同、收款、交付验收与发布
        </span>
        {pending && (
          <span className="ml-2 text-xs font-medium text-amber-700 dark:text-amber-400">
            原请求待核对
          </span>
        )}
      </summary>
      <div className="space-y-4 border-t border-border px-4 py-3">
        {pending && (
          <section role="alert" className="rounded-md border border-amber-500/50 bg-amber-500/5 px-3 py-2 text-sm">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0">
                <p className="font-medium">
                  原请求结果待核对 · {CUSTOMIZATION_OPERATION_LABELS[pending.operation]}
                </p>
                <p className="mt-1 break-all font-mono text-xs">
                  请求编号 {pending.client_request_id}
                  {pending.projectId && ` · 项目 ${pending.projectId}`}
                </p>
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={recoveryBusy || denied || !!storageError || busy}
                onClick={() => void recoverPending()}
              >
                {recoveryBusy ? "核对中…" : "按原请求号查回"}
              </Button>
            </div>
            {recoveryMessage && <p className="mt-2 text-xs leading-5 text-muted-foreground">{recoveryMessage}</p>}
            <p className="mt-2 text-xs leading-5 text-muted-foreground">
              仅保留原请求编号、操作和门店账号等最小核对标记，不保存凭证；未取得回执前不会换号重试或视为成功。
            </p>
          </section>
        )}
        {storageError && (
          <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {storageError}
          </p>
        )}
        {denied && (
          <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            当前平台权限或登录状态已变化，已停止读写并清除旧项目快照；原请求标记未清除。
          </p>
        )}
        {actionError && (
          <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {actionError}
          </p>
        )}
        {success && (
          <p role="status" className="rounded-md border border-success/30 bg-success/5 px-3 py-2 text-sm">
            {success}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant={mode === "lookup" ? "default" : "outline"}
            aria-pressed={mode === "lookup"}
            disabled={busy || recoveryBusy}
            onClick={() => setMode("lookup")}
          >
            按项目编号查看
          </Button>
          <Button
            type="button"
            size="sm"
            variant={mode === "quote" ? "default" : "outline"}
            aria-pressed={mode === "quote"}
            disabled={busy || recoveryBusy}
            onClick={() => setMode("quote")}
          >
            录入定制报价
          </Button>
          <span className="text-xs text-muted-foreground">
            当前门店：{storeName}（{context.storeSlug}）
          </span>
        </div>
        {mode === "lookup" ? (
          <>
            <form
              className="flex items-end gap-2"
              onSubmit={event => {
                event.preventDefault()
                void loadProject(lookupInput)
              }}
            >
              <div className="min-w-0 flex-1">
                <Field label="项目编号">
                  <Input
                    value={lookupInput}
                    placeholder="项目 UUID"
                    className="font-mono"
                    aria-invalid={lookupTouched && lookupIssue !== null}
                    onChange={event => {
                      setLookupInput(event.target.value)
                      setLookupTouched(true)
                    }}
                  />
                </Field>
              </div>
              <Button
                type="submit"
                variant="outline"
                disabled={detailLoading || busy || recoveryBusy || denied || lookupIssue !== null}
              >
                {detailLoading ? "查询中…" : "查询项目"}
              </Button>
            </form>
            {lookupTouched && lookupIssue && (
              <p role="alert" className="text-xs text-destructive">{lookupIssue}</p>
            )}
            <ReadErrorNotice
              error={detailError}
              retry={() => void loadProject(lookupTarget || lookupInput)}
              hasSnapshot={snapshotMatches}
            />
            {!detail && !detailLoading && !detailError && (
              <p className="rounded-md bg-muted/30 px-3 py-2 text-xs leading-5 text-muted-foreground">
                按项目编号查询已有定制项目。
              </p>
            )}
            {detail && targetProject && state && (
              <section className="space-y-3" aria-label="定制项目详情">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold">项目详情</h3>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={detailLoading || busy || recoveryBusy || denied}
                    onClick={() => void loadProject(detail.project.id)}
                  >
                    {detailLoading ? "刷新中…" : "刷新项目"}
                  </Button>
                </div>
                <dl className="grid grid-cols-3 gap-x-6 gap-y-2 text-sm">
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">项目编号</dt>
                    <dd className="break-all font-mono text-xs">{targetProject.id}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">合同编号 / 版本</dt>
                    <dd className="break-words">{targetProject.contract_number} v{targetProject.contract_version}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">交付日期</dt>
                    <dd>{targetProject.delivery_due_on}</dd>
                  </div>
                  <div className="col-span-3 min-w-0">
                    <dt className="text-xs text-muted-foreground">合同范围</dt>
                    <dd className="whitespace-pre-wrap break-words">{targetProject.scope}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">合同价</dt>
                    <dd className="tabular-nums">{formatFen(targetProject.amount_due_fen)}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">累计实收</dt>
                    <dd className="tabular-nums">{formatFen(targetProject.amount_received_fen)}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">待核余额</dt>
                    <dd className="tabular-nums">{formatFen(targetProject.amount_remaining_fen)}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">报价时间</dt>
                    <dd>{formatDateTime(targetProject.created_at)}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">当前发布</dt>
                    <dd>{detail.current_publication ? `v${detail.current_publication.version}` : "尚未发布"}</dd>
                  </div>
                  <div className="min-w-0">
                    <dt className="text-xs text-muted-foreground">最新交付 / 验收</dt>
                    <dd>
                      {state.latestDelivery ? `v${state.latestDelivery.version}` : "尚未交付"}
                      {" / "}
                      {state.latestAcceptance ? `v${state.latestAcceptance.version}` : "尚未验收"}
                    </dd>
                  </div>
                </dl>
                <section aria-label="收款凭证">
                  <h4 className="text-xs font-medium text-muted-foreground">收款凭证</h4>
                  {detail.receipts.length === 0 ? (
                    <p className="mt-2 rounded-md border border-dashed border-border px-3 py-2 text-xs text-muted-foreground">
                      暂无已核收款凭证。
                    </p>
                  ) : (
                    <div className="mt-2 overflow-x-auto rounded-md border border-border">
                      <table className="w-full border-collapse text-left text-sm">
                        <caption className="sr-only">项目收款凭证</caption>
                        <thead className="bg-muted/30 text-xs text-muted-foreground">
                          <tr>
                            <th scope="col" className="px-3 py-2 font-medium">金额</th>
                            <th scope="col" className="px-3 py-2 font-medium">收到时间</th>
                            <th scope="col" className="px-3 py-2 font-medium">请求编号</th>
                            <th scope="col" className="px-3 py-2 font-medium">凭证引用</th>
                            <th scope="col" className="px-3 py-2 font-medium">凭证 SHA-256</th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail.receipts.map(receipt => (
                            <tr key={receipt.id} className="border-t border-border align-top">
                              <td className="px-3 py-2 text-right whitespace-nowrap tabular-nums">{formatFen(receipt.amount_fen)}</td>
                              <td className="px-3 py-2 whitespace-nowrap">{formatDateTime(receipt.received_at)}</td>
                              <td className="px-3 py-2 break-all font-mono text-xs">{receipt.client_request_id}</td>
                              <td className="px-3 py-2 break-all text-xs">{receipt.evidence_ref}</td>
                              <td className="px-3 py-2 break-all font-mono text-xs">{receipt.evidence_sha256}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
                <section aria-label="合同审批、交付、验收与发布记录">
                  <h4 className="text-xs font-medium text-muted-foreground">审批、交付、验收与发布记录</h4>
                  {detail.events.length === 0 ? (
                    <p className="mt-2 rounded-md border border-dashed border-border px-3 py-2 text-xs text-muted-foreground">
                      暂无审批、交付、验收或发布记录。
                    </p>
                  ) : (
                    <div className="mt-2 overflow-x-auto rounded-md border border-border">
                      <table className="w-full border-collapse text-left text-sm">
                        <caption className="sr-only">项目事件记录</caption>
                        <thead className="bg-muted/30 text-xs text-muted-foreground">
                          <tr>
                            <th scope="col" className="px-3 py-2 font-medium">发生时间</th>
                            <th scope="col" className="px-3 py-2 font-medium">事件</th>
                            <th scope="col" className="px-3 py-2 font-medium">版本</th>
                            <th scope="col" className="px-3 py-2 font-medium">依据</th>
                            <th scope="col" className="px-3 py-2 font-medium">凭证 / 原件</th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail.events.map(event => (
                            <EventRow key={event.id} event={event} />
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
                <section aria-label="项目操作" className="space-y-3 border-t border-border pt-3">
                  <div className="flex flex-wrap items-center gap-2">
                    {availableActions.map(operation => (
                      <Button
                        key={operation}
                        type="button"
                        size="sm"
                        variant={action === operation ? "default" : "outline"}
                        aria-pressed={action === operation}
                        disabled={!canAttempt(operation, detail.project.id)}
                        onClick={() => selectAction(operation)}
                      >
                        {CUSTOMIZATION_OPERATION_LABELS[operation]}
                      </Button>
                    ))}
                    {availableActions.length === 0 && (
                      <span className="text-xs text-muted-foreground">当前项目暂无可登记动作。</span>
                    )}
                    {state.remainingFen === 0 && state.approval && (
                      <span className="text-xs text-muted-foreground">合同款已核清</span>
                    )}
                  </div>
                  {action && (
                    <form
                      className="space-y-3 border-t border-border pt-3"
                      onSubmit={event => {
                        event.preventDefault()
                        void submitAction()
                      }}
                    >
                      <h4 className="text-sm font-semibold">{CUSTOMIZATION_OPERATION_LABELS[action]}</h4>
                      <div className="rounded-md bg-muted/30 px-3 py-2 text-xs leading-5">
                        <p>门店：{storeName}（{context.storeSlug}）· 项目 {targetProject.id}</p>
                        <p>
                          合同：{targetProject.contract_number} v{targetProject.contract_version} · 合同价 {formatFen(targetProject.amount_due_fen)} · 待核 {formatFen(targetProject.amount_remaining_fen)}
                        </p>
                        {action === "receipts" && (
                          <p>本次核验实收不能超过待核余额 {formatFen(state.remainingFen)}；同一原收款凭证只登记一次。</p>
                        )}
                        {action === "deliver" && <p>本次交付版本：v{state.nextDeliveryVersion}</p>}
                        {action === "accept" && latestDelivery && (
                          <p className="break-all">
                            验收目标：v{latestDelivery.version} · delivery_id {latestDelivery.id} · 原件 SHA-256 {latestDelivery.artifact_sha256}
                          </p>
                        )}
                        {action === "publish" && state.latestAcceptance && latestDelivery && (
                          <>
                            <p className="break-all">
                              发布目标：v{latestDelivery.version} · 当前已发布 v{state.currentPublication?.version ?? 0} · acceptance_id {state.latestAcceptance.id}
                            </p>
                            <p className="break-all">
                              验收凭证：{state.latestAcceptance.evidence_ref} · {state.latestAcceptance.evidence_sha256}
                            </p>
                          </>
                        )}
                      </div>
                      <fieldset disabled={actionBlocked} className="grid grid-cols-2 gap-3">
                        {action !== "publish" && (
                          <Field label={`${timeLabel}（本地时区）`}>
                            <Input
                              type="datetime-local"
                              step={1}
                              value={actionForm.eventAt}
                              onChange={event => updateAction("eventAt", event.target.value)}
                            />
                          </Field>
                        )}
                        {action === "receipts" && (
                          <Field label="本次核验实收（元）">
                            <Input
                              inputMode="decimal"
                              placeholder="0.00"
                              value={actionForm.amountYuan}
                              onChange={event => updateAction("amountYuan", event.target.value)}
                            />
                          </Field>
                        )}
                        {(action === "approve" || action === "receipts" || action === "accept") && (
                          <>
                            <Field label="凭证引用（出票方:编号）">
                              <Input
                                maxLength={200}
                                value={actionForm.evidenceRef}
                                placeholder="offline:2026/11/receipt-0001"
                                onChange={event => updateAction("evidenceRef", event.target.value)}
                              />
                            </Field>
                            <Field label="凭证 SHA-256（64 位十六进制）">
                              <Input
                                maxLength={64}
                                className="font-mono"
                                value={actionForm.evidenceSha256}
                                onChange={event => updateAction("evidenceSha256", event.target.value)}
                              />
                            </Field>
                          </>
                        )}
                        {action === "deliver" && (
                          <>
                            <Field label="交付原件引用（出票方:编号）">
                              <Input
                                maxLength={200}
                                value={actionForm.artifactRef}
                                placeholder="artifact:boss-home-v1"
                                onChange={event => updateAction("artifactRef", event.target.value)}
                              />
                            </Field>
                            <Field label="交付原件 SHA-256（64 位十六进制）">
                              <Input
                                maxLength={64}
                                className="font-mono"
                                value={actionForm.artifactSha256}
                                onChange={event => updateAction("artifactSha256", event.target.value)}
                              />
                            </Field>
                          </>
                        )}
                      </fieldset>
                      <label className="flex items-start gap-2 text-xs leading-5">
                        <input
                          type="checkbox"
                          className="mt-0.5 size-4 accent-primary"
                          checked={actionConfirm}
                          disabled={actionBlocked}
                          onChange={event => {
                            setActionConfirm(event.target.checked)
                            setActionTouched(true)
                          }}
                        />
                        <span>
                          {action === "approve" && "已核对门店、项目、合同范围与审批凭证；审批登记后不可重复。"}
                          {action === "receipts" && "已核对门店、项目、本次实收金额、发生时间与凭证原件；不会重复登记。"}
                          {action === "deliver" && "已核对门店、项目、下一交付版本与交付原件。"}
                          {action === "accept" && "已核对门店、项目、当前交付版本、交付编号与验收凭证。"}
                          {action === "publish" && "已核对门店、项目、发布版本、当前已发布版本与验收凭证；发布仅影响客户侧展示。"}
                        </span>
                      </label>
                      {actionTouched && actionIssue && (
                        <p role="alert" className="text-xs text-destructive">{actionIssue}</p>
                      )}
                      <div className="flex flex-wrap items-center gap-3">
                        <Button type="submit" disabled={!canSubmitAction}>
                          {busy ? "提交中…" : `确认${CUSTOMIZATION_OPERATION_LABELS[action]}`}
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={busy || recoveryBusy || !!pending}
                          onClick={() => {
                            setAction(null)
                            setActionForm(EMPTY_ACTION)
                            setActionTouched(false)
                            setActionConfirm(false)
                            setActionError("")
                          }}
                        >
                          收起操作
                        </Button>
                      </div>
                    </form>
                  )}
                </section>
              </section>
            )}
          </>
        ) : (
          <form
            className="space-y-3"
            onSubmit={event => {
              event.preventDefault()
              void submitQuote()
            }}
          >
            <p className="text-xs leading-5 text-muted-foreground">
              目标门店：{storeName}（{context.storeSlug}）。仅登记独立私人定制项目报价，不办理年度 H5 合同。
            </p>
            <fieldset disabled={quoteBlocked} className="grid grid-cols-2 gap-3">
              <Field label="项目合同编号">
                <Input
                  maxLength={80}
                  value={quoteForm.contractNumber}
                  onChange={event => updateQuote("contractNumber", event.target.value)}
                />
              </Field>
              <Field label="合同版本（正整数）">
                <Input
                  inputMode="numeric"
                  value={quoteForm.contractVersion}
                  onChange={event => updateQuote("contractVersion", event.target.value)}
                />
              </Field>
              <Field label="合同金额（元）">
                <Input
                  inputMode="decimal"
                  placeholder="0.00"
                  value={quoteForm.amountYuan}
                  onChange={event => updateQuote("amountYuan", event.target.value)}
                />
              </Field>
              <Field label="交付日期">
                <Input
                  type="date"
                  value={quoteForm.deliveryDueOn}
                  onChange={event => updateQuote("deliveryDueOn", event.target.value)}
                />
              </Field>
              <div className="col-span-2">
                <Field label="合同范围">
                  <Textarea
                    maxLength={1000}
                    className="min-h-20"
                    value={quoteForm.scope}
                    placeholder="填写客户侧布局、展示范围与交付边界"
                    onChange={event => updateQuote("scope", event.target.value)}
                  />
                </Field>
              </div>
            </fieldset>
            <label className="flex items-start gap-2 text-xs leading-5">
              <input
                type="checkbox"
                className="mt-0.5 size-4 accent-primary"
                checked={quoteConfirm}
                disabled={quoteBlocked}
                onChange={event => {
                  setQuoteConfirm(event.target.checked)
                  setQuoteTouched(true)
                }}
              />
              <span>已核对门店、合同编号、范围、整数分金额与交付日期，报价登记后按项目编号办理后续动作。</span>
            </label>
            {quoteTouched && quoteIssue && (
              <p role="alert" className="text-xs text-destructive">{quoteIssue}</p>
            )}
            <Button type="submit" disabled={!canSubmitQuote}>
              {busy ? "提交中…" : "提交定制报价"}
            </Button>
          </form>
        )}
      </div>
    </details>
  )
}

function EventRow({ event }: { event: CustomizationEvent }) {
  return (
    <tr className="border-t border-border align-top">
      <td className="px-3 py-2 whitespace-nowrap">{formatDateTime(event.occurred_at)}</td>
      <td className="px-3 py-2 whitespace-nowrap">{CUSTOMIZATION_EVENT_LABELS[event.kind]}</td>
      <td className="px-3 py-2 whitespace-nowrap tabular-nums">v{event.version}</td>
      <td className="px-3 py-2 break-all font-mono text-xs">{event.basis_id ?? "—"}</td>
      <td className="px-3 py-2 text-xs">
        {event.kind === "PUBLISHED" ? (
          <>
            <p className="break-all">交付 {event.delivery_id}</p>
            <p className="break-all">{event.artifact_ref}</p>
            <p className="break-all font-mono">{event.artifact_sha256}</p>
          </>
        ) : event.kind === "DELIVERED" ? (
          <>
            <p className="break-all">{event.artifact_ref}</p>
            <p className="break-all font-mono">{event.artifact_sha256}</p>
          </>
        ) : (
          <>
            <p className="break-all">{event.evidence_ref}</p>
            <p className="break-all font-mono">{event.evidence_sha256}</p>
          </>
        )}
      </td>
    </tr>
  )
}
