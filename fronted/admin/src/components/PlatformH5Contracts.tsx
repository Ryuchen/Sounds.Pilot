import {
  Fragment,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from "react"
import { formatDateTime, formatRmbFen, requestId, useResource } from "@pilot/shared"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Pagination, Status } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import {
  buildPaymentPayload,
  buildQuotePayload,
  clearH5ContractMarker,
  H5_CONTRACT_OPERATION_LABELS,
  H5_CONTRACT_QUOTE_OBJECT,
  H5_CONTRACT_STATUS_LABELS,
  parseH5ContractDetail,
  parseH5ContractOperationResult,
  parseH5ContractPage,
  paymentFormErrors,
  quoteFormErrors,
  readH5ContractMarker,
  writeH5ContractMarker,
  type H5Contract,
  type H5PaymentField,
  type H5PaymentFormInput,
  type H5PaymentPayload,
  type H5QuoteField,
  type H5QuoteFormInput,
  type H5QuotePayload,
  type H5ContractDetail,
  type H5ContractMarker,
  type H5ContractOperation,
  type H5ContractOperationResult,
  type H5ContractPage,
  type H5ContractResult,
  type MarkerStorage,
} from "@/lib/h5-contract"
import {
  PlatformNetworkError,
  PlatformRequestError,
  PlatformSessionError,
  platformRequest,
  platformSession,
} from "@/lib/platform-session"

type StoreTarget = { slug: string; name: string }
type SessionLike = { profile: { id: string }; sessionId: string }
type MarkerState = { scopeKey: string; marker: H5ContractMarker | null; error: string }
type WriteOutcome =
  | { kind: "applied"; result: H5ContractResult; warning: string }
  | { kind: "rejected"; message: string; refresh: boolean }
  | { kind: "unknown"; message: string }

const STORE_SLUG = /^[a-z][a-z0-9-]{0,47}$/
const EMPTY_QUOTE_FORM: H5QuoteFormInput = {
  contractNumber: "",
  contractVersion: "1",
  amountYuan: "",
  startsAt: "",
  endsAt: "",
}
const EMPTY_PAYMENT_FORM: H5PaymentFormInput = {
  amountYuan: "",
  receivedAt: "",
  evidenceRef: "",
  evidenceSha256: "",
}
const EMPTY_MARKER_STATE: MarkerState = { scopeKey: "", marker: null, error: "" }

function messageOf(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "操作未完成，请重试。"
}

function contractsPath(storeSlug: string, suffix = ""): `saas/modules/${string}` {
  return `saas/modules/${encodeURIComponent(storeSlug)}/h5-contracts${suffix}`
}

function receiptPath(storeSlug: string, clientRequestId: string): `saas/modules/${string}` {
  return `saas/modules/${encodeURIComponent(storeSlug)}/receipts/${encodeURIComponent(clientRequestId)}`
}

function markerStorage(): MarkerStorage | null {
  return typeof sessionStorage === "undefined" ? null : sessionStorage
}

function markerScopeKey(session: SessionLike, storeSlug: string): string {
  return `${session.profile.id}:${session.sessionId}:${storeSlug}`
}

function readMarkerSnapshot(
  session: SessionLike | null,
  storeSlug: string,
  validStore: boolean
): MarkerState {
  if (!session || !validStore) return EMPTY_MARKER_STATE
  const scopeKey = markerScopeKey(session, storeSlug)
  const storage = markerStorage()
  if (!storage) {
    return {
      scopeKey,
      marker: null,
      error: "浏览器无法读取待核对标记，已暂停提交；请检查浏览器存储后重试。",
    }
  }
  const loaded = readH5ContractMarker(
    storage,
    { actorId: session.profile.id, sessionId: session.sessionId },
    storeSlug
  )
  return { scopeKey, ...loaded }
}

function fieldError<K extends string>(
  errors: Partial<Record<K, string>>,
  touched: Partial<Record<K, boolean>>,
  field: K
): string | undefined {
  return touched[field] ? errors[field] : undefined
}

function statusTone(status: keyof typeof H5_CONTRACT_STATUS_LABELS) {
  if (status === "SCHEDULED") return "warning" as const
  if (status === "NOT_PURCHASED" || status === "EXPIRED") return "muted" as const
  return "success" as const
}

export default function PlatformH5Contracts({
  store,
  authorized,
  onModuleRefresh,
}: {
  store: StoreTarget
  authorized: boolean
  onModuleRefresh?: () => void | Promise<unknown>
}) {
  const headingId = useId()
  const quoteFormId = useId()
  const quoteFieldPrefix = useId()
  const mounted = useRef(true)
  const working = useRef(false)
  const session = platformSession()
  const validStore = STORE_SLUG.test(store.slug)
  const actorId = session?.profile.id ?? ""
  const sessionId = session?.sessionId ?? ""
  const currentScopeKey = actorId && sessionId ? `${actorId}:${sessionId}:${store.slug}` : ""
  const [denied, setDenied] = useState(false)
  const enabled = authorized && validStore && !!session && !denied
  const [busy, setBusy] = useState(false)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(10)
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [panelReset, setPanelReset] = useState(0)
  const [quoteOpen, setQuoteOpen] = useState(false)
  const [quoteForm, setQuoteForm] = useState<H5QuoteFormInput>({ ...EMPTY_QUOTE_FORM })
  const [quoteTouched, setQuoteTouched] = useState<Partial<Record<H5QuoteField, boolean>>>({})
  const [quoteError, setQuoteError] = useState("")
  const [error, setError] = useState("")
  const [success, setSuccess] = useState("")
  const [markerMessage, setMarkerMessage] = useState("")
  const [markerState, setMarkerState] = useState<MarkerState>(() =>
    readMarkerSnapshot(session, store.slug, validStore)
  )

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const markerStateNow =
    markerState.scopeKey === currentScopeKey ? markerState : EMPTY_MARKER_STATE
  const marker = markerStateNow.marker
  const markerError = markerStateNow.error

  const list = useResource<H5ContractPage | null>(
    async () =>
      enabled
        ? parseH5ContractPage(
            await platformRequest<unknown>(
              contractsPath(store.slug, `?page=${page}&page_size=${pageSize}`)
            )
          )
        : null,
    [enabled, store.slug, page, pageSize]
  )
  const pageData =
    list.data && list.data.page === page && list.data.page_size === pageSize
      ? list.data
      : null

  const detail = useResource<H5ContractDetail | null>(
    async () =>
      enabled && expandedId
        ? parseH5ContractDetail(
            await platformRequest<unknown>(
              contractsPath(store.slug, `/${encodeURIComponent(expandedId)}`)
            ),
            { storeSlug: store.slug, contractId: expandedId }
          )
        : null,
    [enabled, store.slug, expandedId]
  )
  const detailData =
    detail.data &&
    detail.data.store_slug === store.slug &&
    detail.data.contract.id === expandedId
      ? detail.data
      : null
  const detailReady = !!detailData && !detail.loading && !detail.error

  const quoteErrors = quoteFormErrors(quoteForm)
  const quoteInvalid = Object.keys(quoteErrors).length > 0
  const writeBlocked = busy || !enabled || !!markerError || !!marker

  function changePage(next: number) {
    setPage(next)
    setExpandedId(null)
  }

  function changePageSize(next: number) {
    setPageSize(next)
    setPage(1)
    setExpandedId(null)
  }

  function notifyModuleRefresh() {
    try {
      void Promise.resolve(onModuleRefresh?.()).catch(() => undefined)
    } catch {
      /* The module may already be unmounted; the contract result remains authoritative. */
    }
  }

  function releaseMarker(markerToClear: H5ContractMarker): { ok: boolean; error: string } {
    const storage = markerStorage()
    if (!storage) {
      return {
        ok: false,
        error: "浏览器无法使用会话存储，待核对标记未能解除，请刷新后核对。",
      }
    }
    try {
      clearH5ContractMarker(storage, markerToClear)
      if (mounted.current)
        setMarkerState({ scopeKey: currentScopeKey, marker: null, error: "" })
      return { ok: true, error: "" }
    } catch (cause) {
      const message = messageOf(cause)
      if (mounted.current)
        setMarkerState({ scopeKey: currentScopeKey, marker: markerToClear, error: message })
      return { ok: false, error: message }
    }
  }

  function blockedWriteMessage(): string {
    if (!authorized || !validStore) return "当前门店或平台授权无效，不能提交年度合同。"
    if (denied) return "平台授权已被拒绝或失效，不能提交年度合同。"
    const current = platformSession()
    if (!session || !current || current.sessionId !== session.sessionId || current.profile.id !== session.profile.id)
      return "平台登录状态已变化，本次未发送，请重新进入后重试。"
    if (markerError) return markerError
    if (marker) return "有一笔年度合同操作结果待核对，请先核对原回执。"
    return ""
  }

  async function runWrite(
    operation: H5ContractOperation,
    objectId: string,
    path: `saas/modules/${string}`,
    payload: H5QuotePayload | H5PaymentPayload
  ): Promise<WriteOutcome> {
    if (working.current) return { kind: "rejected", message: "正在处理，请稍候。", refresh: false }
    const blocked = blockedWriteMessage()
    if (blocked) return { kind: "rejected", message: blocked, refresh: false }
    if (!session) return { kind: "rejected", message: "平台登录已失效，请重新登录。", refresh: false }
    const storage = markerStorage()
    if (!storage)
      return {
        kind: "rejected",
        message: "浏览器无法使用会话存储，本次未发送，请检查浏览器设置后重试。",
        refresh: false,
      }
    const markerToSave: H5ContractMarker = {
      actorId: session.profile.id,
      sessionId: session.sessionId,
      storeSlug: store.slug,
      operation,
      objectId,
      clientRequestId: payload.client_request_id,
    }
    working.current = true
    if (mounted.current) setBusy(true)
    try {
      writeH5ContractMarker(storage, markerToSave)
    } catch (cause) {
      working.current = false
      if (mounted.current) setBusy(false)
      return { kind: "rejected", message: messageOf(cause), refresh: false }
    }
    if (mounted.current)
      setMarkerState({ scopeKey: currentScopeKey, marker: markerToSave, error: "" })
    if (mounted.current) setMarkerMessage("")
    try {
      let raw: unknown
      try {
        raw = await platformRequest<unknown>(path, { method: "POST", data: payload })
      } catch (cause) {
        if (cause instanceof PlatformRequestError) {
          const message = cause.message || "平台拒绝本次操作。"
          if (cause.status === 403 || cause.status === 401) {
            if (mounted.current) setDenied(true)
            const released = releaseMarker(markerToSave)
            const suffix = cause.status === 401 ? "请重新登录平台后核对。" : "平台授权已失效，写入已暂停。"
            return {
              kind: "rejected",
              message: `${message}；${suffix}${released.ok ? "" : ` ${released.error}`}`,
              refresh: false,
            }
          }
          if (cause.status === 409 && cause.code === "REQUEST_ID_CONFLICT") {
            return {
              kind: "rejected",
              message: `${message}；请求编号可能对应原操作，请先核对原回执，不要换号提交。`,
              refresh: false,
            }
          }
          if (cause.status >= 400 && cause.status < 500) {
            const released = releaseMarker(markerToSave)
            const text = cause.status === 409 ? `${message}；本次未登记。` : message
            return {
              kind: "rejected",
              message: `${text}${released.ok ? "" : ` ${released.error}`}`,
              refresh: cause.status === 409,
            }
          }
          return {
            kind: "unknown",
            message: `${message || "操作结果尚未确认"}；请先核对原回执，不要重复提交。`,
          }
        }
        if (cause instanceof PlatformSessionError) {
          return {
            kind: "unknown",
            message: `${messageOf(cause)}；请重新登录后核对原回执，不要重复提交。`,
          }
        }
        if (cause instanceof PlatformNetworkError) {
          return {
            kind: "unknown",
            message: `${messageOf(cause)}；请先核对原回执，不要重复提交。`,
          }
        }
        return {
          kind: "unknown",
          message: `${messageOf(cause)}；操作结果尚未确认，请先核对原回执，不要重复提交。`,
        }
      }
      let parsed: H5ContractOperationResult
      try {
        parsed = parseH5ContractOperationResult(raw, {
          storeSlug: store.slug,
          clientRequestId: payload.client_request_id,
          operation,
          ...(operation === "payment" ? { objectId } : {}),
        })
      } catch (cause) {
        return {
          kind: "unknown",
          message: `${messageOf(cause)}；操作结果尚未确认，请先核对原回执，不要重复提交。`,
        }
      }
      if (parsed.kind !== "applied")
        return {
          kind: "unknown",
          message: "平台回执未确认本次操作，请先核对原回执，不要重复提交。",
        }
      const released = releaseMarker(markerToSave)
      return { kind: "applied", result: parsed.result, warning: released.ok ? "" : released.error }
    } finally {
      working.current = false
      if (mounted.current) setBusy(false)
    }
  }

  async function submitQuote() {
    if (quoteInvalid) {
      setQuoteTouched({
        contractNumber: true,
        contractVersion: true,
        amountYuan: true,
        startsAt: true,
        endsAt: true,
      })
      return
    }
    if (working.current) return
    setQuoteError("")
    setError("")
    setSuccess("")
    let payload: H5QuotePayload
    try {
      payload = buildQuotePayload(quoteForm, requestId("h5-contract"))
    } catch (cause) {
      setQuoteError(messageOf(cause))
      return
    }
    const outcome = await runWrite(
      "quote",
      H5_CONTRACT_QUOTE_OBJECT,
      contractsPath(store.slug),
      payload
    )
    if (!mounted.current) return
    if (outcome.kind === "applied") {
      setQuoteForm({ ...EMPTY_QUOTE_FORM })
      setQuoteTouched({})
      setQuoteOpen(false)
      setExpandedId(null)
      setError(outcome.warning)
      setSuccess("年度合同报价已登记。")
      if (page !== 1) setPage(1)
      else void list.reload()
      notifyModuleRefresh()
    } else {
      setQuoteError(outcome.message)
      if (outcome.kind === "rejected" && outcome.refresh) void list.reload()
    }
  }

  async function submitPayment(contractId: string, payload: H5PaymentPayload): Promise<WriteOutcome> {
    if (mounted.current) {
      setError("")
      setSuccess("")
    }
    const outcome = await runWrite(
      "payment",
      contractId,
      contractsPath(store.slug, `/${encodeURIComponent(contractId)}/receipts`),
      payload
    )
    if (!mounted.current) return outcome
    if (outcome.kind === "applied") {
      const reusedReceipt = outcome.result.receipt
        ? outcome.result.receipt.client_request_id !== payload.client_request_id
        : false
      setError(outcome.warning)
      setSuccess(
        reusedReceipt
          ? "原收款凭证已有登记回执，本次未重复登记；合同金额与授权以下方刷新结果为准。"
          : outcome.result.authorization
            ? "实收已核对登记，平台后台已签发年度授权。"
            : `实收已核对登记；合同已收 ¥${formatRmbFen(outcome.result.contract.amount_received_fen)}，剩余 ¥${formatRmbFen(outcome.result.contract.amount_remaining_fen)}。`
      )
      if (expandedId === contractId) void detail.reload()
      void list.reload()
      notifyModuleRefresh()
    } else if (outcome.kind === "rejected" && outcome.refresh) {
      if (expandedId === contractId) void detail.reload()
      void list.reload()
    }
    return outcome
  }

  async function verifyMarker() {
    const currentMarker = markerStateNow.marker
    if (!currentMarker || working.current) return
    if (!enabled || !session) {
      setError("当前平台登录或授权无效，不能核对原回执。")
      return
    }
    working.current = true
    if (mounted.current) {
      setBusy(true)
      setError("")
      setMarkerMessage("")
    }
    try {
      const raw = await platformRequest<unknown>(
        receiptPath(store.slug, currentMarker.clientRequestId)
      )
      const parsed = parseH5ContractOperationResult(raw, {
        storeSlug: store.slug,
        clientRequestId: currentMarker.clientRequestId,
        operation: currentMarker.operation,
        ...(currentMarker.operation === "payment" ? { objectId: currentMarker.objectId } : {}),
      })
      if (!mounted.current) {
        if (parsed.kind === "applied" || parsed.kind === "rejected") {
          try {
            const storage = markerStorage()
            if (storage) clearH5ContractMarker(storage, currentMarker)
          } catch {
            /* The original marker stays for a later local check. */
          }
        }
        return
      }
      if (parsed.kind === "not_found") {
        setMarkerMessage(
          "原请求编号尚未找到执行记录，未确认生效或未执行；请保留原请求并稍后再次核对，未确认前不会重复提交。"
        )
        return
      }
      const released = releaseMarker(currentMarker)
      if (parsed.kind === "rejected") {
        setSuccess("")
        setError(`${parsed.message}${released.ok ? "" : ` ${released.error}`}`)
        return
      }
      setError(released.ok ? "" : released.error)
      if (currentMarker.operation === "quote") {
        setSuccess("原报价请求已登记生效。")
        setQuoteForm({ ...EMPTY_QUOTE_FORM })
        setQuoteTouched({})
        setQuoteOpen(false)
        setExpandedId(null)
        if (page !== 1) setPage(1)
        else void list.reload()
      } else {
        setSuccess(
          parsed.result.authorization
            ? "原收款请求已核对登记，平台后台已签发年度授权。"
            : `原收款请求已核对登记；该回执时合同已收 ¥${formatRmbFen(parsed.result.contract.amount_received_fen)}，剩余 ¥${formatRmbFen(parsed.result.contract.amount_remaining_fen)}。`
        )
        setPanelReset((value) => value + 1)
        void list.reload()
        if (expandedId === currentMarker.objectId) void detail.reload()
      }
      notifyModuleRefresh()
    } catch (cause) {
      if (!mounted.current) return
      if (cause instanceof PlatformRequestError) {
        if (cause.status === 403 || cause.status === 401) {
          setDenied(true)
          setError(`${cause.message}；平台授权已失效，请重新登录后核对原回执。`)
        } else {
          setError(`${cause.message}；原请求仍待核对，请重试读取回执。`)
        }
      } else if (cause instanceof PlatformSessionError) {
        setError(`${messageOf(cause)}；请重新登录后核对原回执。`)
      } else if (cause instanceof PlatformNetworkError) {
        setError(`${messageOf(cause)}；原请求仍保留，请稍后重试核对。`)
      } else {
        setError(`${messageOf(cause)}；原请求仍保留，请稍后重试核对。`)
      }
    } finally {
      working.current = false
      if (mounted.current) setBusy(false)
    }
  }

  if (!authorized || !validStore) {
    return (
      <section className="saas-section">
        <h2>年度合同</h2>
        <p role="status" className="saas-note">
          当前门店或平台授权无效，未读取年度合同。
        </p>
      </section>
    )
  }
  if (!session) {
    return (
      <section className="saas-section">
        <h2>年度合同</h2>
        <p role="status" className="saas-note">
          平台登录已失效，请重新登录后再核对年度合同。
        </p>
      </section>
    )
  }
  if (denied) {
    return (
      <section className="saas-section">
        <h2>年度合同</h2>
        <p role="alert" className="saas-note">
          平台授权已被拒绝或失效，已停止读取与提交年度合同，请重新核对平台授权。
        </p>
      </section>
    )
  }

  return (
    <section className="saas-section space-y-3" aria-labelledby={headingId}>
      <div className="flex items-center justify-between gap-4">
        <h2 id={headingId}>年度合同</h2>
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-expanded={quoteOpen}
          aria-controls={quoteFormId}
          disabled={busy}
          onClick={() => {
            setQuoteOpen((old) => !old)
            setQuoteError("")
          }}
        >
          {quoteOpen ? "收起报价" : "录入报价"}
        </Button>
      </div>
      <p className="saas-note">
        按平台真实收款凭证登记到账；合同授权以后台签发结果为准。
      </p>
      {markerError && (
        <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm">
          {markerError}
        </p>
      )}
      {marker && (
        <div role="alert" className="space-y-2 rounded-md border border-amber-500/50 bg-amber-500/5 px-3 py-2 text-sm">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 space-y-1">
              <p className="font-medium">
                {H5_CONTRACT_OPERATION_LABELS[marker.operation]}结果待核对 · {store.name}
              </p>
              <p className="text-xs text-muted-foreground">
                合同：
                {marker.operation === "quote"
                  ? "新合同报价"
                  : pageData?.list.find((row) => row.id === marker.objectId)?.contract_number ||
                    marker.objectId}
              </p>
              <p className="break-all font-mono text-xs">请求编号 {marker.clientRequestId}</p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy || !enabled}
              onClick={() => void verifyMarker()}
            >
              核对原回执
            </Button>
          </div>
          {markerMessage && <p className="text-xs leading-5 text-muted-foreground">{markerMessage}</p>}
        </div>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {success && (
        <p role="status" className="text-sm">
          {success}
        </p>
      )}
      {quoteOpen && (
        <form
          id={quoteFormId}
          className="space-y-3 rounded-md border p-3"
          onSubmit={(event) => {
            event.preventDefault()
            void submitQuote()
          }}
        >
          <fieldset disabled={writeBlocked} className="grid grid-cols-2 gap-3">
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${quoteFieldPrefix}-number`}>
                合同编号
              </label>
              <Input
                id={`${quoteFieldPrefix}-number`}
                value={quoteForm.contractNumber}
                maxLength={80}
                disabled={writeBlocked}
                aria-invalid={!!fieldError(quoteErrors, quoteTouched, "contractNumber")}
                aria-describedby={quoteErrors.contractNumber && quoteTouched.contractNumber ? `${quoteFieldPrefix}-number-error` : undefined}
                onBlur={() => setQuoteTouched((old) => ({ ...old, contractNumber: true }))}
                onChange={(event) => {
                  setQuoteForm((old) => ({ ...old, contractNumber: event.target.value }))
                  setQuoteError("")
                  setSuccess("")
                }}
              />
              {fieldError(quoteErrors, quoteTouched, "contractNumber") && (
                <p id={`${quoteFieldPrefix}-number-error`} className="text-xs text-destructive">
                  {fieldError(quoteErrors, quoteTouched, "contractNumber")}
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${quoteFieldPrefix}-version`}>
                合同版本
              </label>
              <Input
                id={`${quoteFieldPrefix}-version`}
                inputMode="numeric"
                value={quoteForm.contractVersion}
                maxLength={10}
                disabled={writeBlocked}
                aria-invalid={!!fieldError(quoteErrors, quoteTouched, "contractVersion")}
                aria-describedby={quoteErrors.contractVersion && quoteTouched.contractVersion ? `${quoteFieldPrefix}-version-error` : undefined}
                onBlur={() => setQuoteTouched((old) => ({ ...old, contractVersion: true }))}
                onChange={(event) => {
                  setQuoteForm((old) => ({ ...old, contractVersion: event.target.value }))
                  setQuoteError("")
                  setSuccess("")
                }}
              />
              {fieldError(quoteErrors, quoteTouched, "contractVersion") && (
                <p id={`${quoteFieldPrefix}-version-error`} className="text-xs text-destructive">
                  {fieldError(quoteErrors, quoteTouched, "contractVersion")}
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${quoteFieldPrefix}-amount`}>
                合同金额（人民币元）
              </label>
              <Input
                id={`${quoteFieldPrefix}-amount`}
                inputMode="decimal"
                value={quoteForm.amountYuan}
                placeholder="0.00"
                disabled={writeBlocked}
                aria-invalid={!!fieldError(quoteErrors, quoteTouched, "amountYuan")}
                aria-describedby={quoteErrors.amountYuan && quoteTouched.amountYuan ? `${quoteFieldPrefix}-amount-error` : undefined}
                onBlur={() => setQuoteTouched((old) => ({ ...old, amountYuan: true }))}
                onChange={(event) => {
                  setQuoteForm((old) => ({ ...old, amountYuan: event.target.value }))
                  setQuoteError("")
                  setSuccess("")
                }}
              />
              {fieldError(quoteErrors, quoteTouched, "amountYuan") && (
                <p id={`${quoteFieldPrefix}-amount-error`} className="text-xs text-destructive">
                  {fieldError(quoteErrors, quoteTouched, "amountYuan")}
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${quoteFieldPrefix}-starts`}>
                授权开始时间（本机时区）
              </label>
              <Input
                id={`${quoteFieldPrefix}-starts`}
                type="datetime-local"
                value={quoteForm.startsAt}
                disabled={writeBlocked}
                aria-invalid={!!fieldError(quoteErrors, quoteTouched, "startsAt")}
                aria-describedby={quoteErrors.startsAt && quoteTouched.startsAt ? `${quoteFieldPrefix}-starts-error` : undefined}
                onBlur={() => setQuoteTouched((old) => ({ ...old, startsAt: true }))}
                onChange={(event) => {
                  setQuoteForm((old) => ({ ...old, startsAt: event.target.value }))
                  setQuoteError("")
                  setSuccess("")
                }}
              />
              {fieldError(quoteErrors, quoteTouched, "startsAt") && (
                <p id={`${quoteFieldPrefix}-starts-error`} className="text-xs text-destructive">
                  {fieldError(quoteErrors, quoteTouched, "startsAt")}
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${quoteFieldPrefix}-ends`}>
                授权结束时间（本机时区）
              </label>
              <Input
                id={`${quoteFieldPrefix}-ends`}
                type="datetime-local"
                value={quoteForm.endsAt}
                disabled={writeBlocked}
                aria-invalid={!!(quoteErrors.endsAt && (quoteTouched.endsAt || quoteTouched.startsAt))}
                aria-describedby={
                  quoteErrors.endsAt && (quoteTouched.endsAt || quoteTouched.startsAt)
                    ? `${quoteFieldPrefix}-ends-error`
                    : undefined
                }
                onBlur={() => setQuoteTouched((old) => ({ ...old, endsAt: true }))}
                onChange={(event) => {
                  setQuoteForm((old) => ({ ...old, endsAt: event.target.value }))
                  setQuoteError("")
                  setSuccess("")
                }}
              />
              {quoteErrors.endsAt && (quoteTouched.endsAt || quoteTouched.startsAt) && (
                <p id={`${quoteFieldPrefix}-ends-error`} className="text-xs text-destructive">
                  {quoteErrors.endsAt}
                </p>
              )}
            </div>
          </fieldset>
          {quoteError && (
            <p role="alert" className="text-sm text-destructive">
              {quoteError}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" size="sm" disabled={writeBlocked || quoteInvalid || busy}>
              {busy ? "正在登记…" : "登记报价"}
            </Button>
            <span className="text-xs text-muted-foreground">
              金额最多两位小数，以人民币分提交；授权期不得与已登记合同重叠。
            </span>
          </div>
        </form>
      )}
      {list.error && (
        <ReadErrorNotice
          error={list.error.message}
          retry={() => void list.reload()}
          hasSnapshot={!!pageData}
        />
      )}
      {!pageData && !list.error && (
        <p role="status" className="text-sm text-muted-foreground">
          正在读取年度合同…
        </p>
      )}
      {pageData && (
        <>
          <div className="overflow-x-auto" aria-busy={list.loading || undefined}>
            <table className="saas-table">
              <caption className="sr-only">本店年度合同列表</caption>
              <thead>
                <tr>
                  <th scope="col">合同编号</th>
                  <th scope="col">授权期</th>
                  <th scope="col" className="text-right">合同应收</th>
                  <th scope="col" className="text-right">已收</th>
                  <th scope="col" className="text-right">剩余</th>
                  <th scope="col">状态</th>
                  <th scope="col">操作</th>
                </tr>
              </thead>
              <tbody>
                {pageData.list.length === 0 && (
                  <tr>
                    <td colSpan={7}>
                      {list.loading ? "正在刷新年度合同…" : "本店尚未登记年度合同。"}
                    </td>
                  </tr>
                )}
                {pageData.list.map((contract) => {
                  const expanded = expandedId === contract.id
                  const detailPanelId = `${quoteFieldPrefix}-detail-${contract.id}`
                  return (
                    <Fragment key={contract.id}>
                      <tr>
                        <th scope="row">
                          {contract.contract_number}
                          <span className="block text-xs font-normal text-muted-foreground">
                            v{contract.contract_version}
                          </span>
                        </th>
                        <td className="text-xs">
                          {formatDateTime(contract.starts_at)}
                          <span className="block text-muted-foreground">
                            至 {formatDateTime(contract.ends_at)}
                          </span>
                        </td>
                        <td className="whitespace-nowrap text-right tabular-nums">
                          ¥{formatRmbFen(contract.amount_due_fen)}
                        </td>
                        <td className="whitespace-nowrap text-right tabular-nums">
                          ¥{formatRmbFen(contract.amount_received_fen)}
                        </td>
                        <td className="whitespace-nowrap text-right tabular-nums">
                          ¥{formatRmbFen(contract.amount_remaining_fen)}
                        </td>
                        <td>
                          <Status
                            value={contract.status}
                            label={H5_CONTRACT_STATUS_LABELS[contract.status]}
                            tone={statusTone(contract.status)}
                          />
                        </td>
                        <td>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            aria-expanded={expanded}
                            aria-controls={detailPanelId}
                            aria-label={`${expanded ? "收起" : "查看"}合同 ${contract.contract_number} 详情`}
                            onClick={() =>
                              setExpandedId((current) => (current === contract.id ? null : contract.id))
                            }
                          >
                            {expanded ? "收起详情" : "查看详情"}
                          </Button>
                        </td>
                      </tr>
                      {expanded && (
                        <tr>
                          <td colSpan={7} id={detailPanelId} className="bg-muted/20">
                            {detail.error && (
                              <ReadErrorNotice
                                error={detail.error.message}
                                retry={() => void detail.reload()}
                                hasSnapshot={!!detailData}
                              />
                            )}
                            {!detailData && !detail.error && (
                              <p role="status" className="text-sm text-muted-foreground">
                                正在读取合同详情…
                              </p>
                            )}
                            {detailData && (
                              <div className="space-y-3">
                                <dl className="flex flex-wrap gap-x-8 gap-y-3 text-sm">
                                  <div>
                                    <dt className="text-xs text-muted-foreground">门店</dt>
                                    <dd>{store.name}（{store.slug}）</dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">合同编号</dt>
                                    <dd>
                                      {detailData.contract.contract_number} · v
                                      {detailData.contract.contract_version}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">授权期</dt>
                                    <dd>
                                      {formatDateTime(detailData.contract.starts_at)} 至{" "}
                                      {formatDateTime(detailData.contract.ends_at)}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">合同应收</dt>
                                    <dd className="tabular-nums">
                                      ¥{formatRmbFen(detailData.contract.amount_due_fen)}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">累计实收</dt>
                                    <dd className="tabular-nums">
                                      ¥{formatRmbFen(detailData.contract.amount_received_fen)}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">剩余应收</dt>
                                    <dd className="tabular-nums">
                                      ¥{formatRmbFen(detailData.contract.amount_remaining_fen)}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">后台授权</dt>
                                    <dd>
                                      {detailData.authorization ? (
                                        <Status value="AUTHORIZED" label="已签发授权" tone="success" />
                                      ) : (
                                        <Status value="NOT_ISSUED" label="尚未签发授权" tone="muted" />
                                      )}
                                    </dd>
                                  </div>
                                  <div>
                                    <dt className="text-xs text-muted-foreground">合同 ID</dt>
                                    <dd className="break-all font-mono text-xs">{detailData.contract.id}</dd>
                                  </div>
                                </dl>
                                {detailData.authorization && (
                                  <p className="text-xs text-muted-foreground">
                                    授权签发 {formatDateTime(detailData.authorization.issued_at)} · 终笔实收{" "}
                                    <span className="break-all font-mono">
                                      {detailData.authorization.final_payment_id}
                                    </span>
                                  </p>
                                )}
                                <div>
                                  <h3 className="text-sm font-medium">已核验到账凭证</h3>
                                  <div className="overflow-x-auto">
                                    <table className="saas-table">
                                      <caption className="sr-only">原合同到账凭证</caption>
                                      <thead>
                                        <tr>
                                          <th scope="col" className="text-right">到账金额</th>
                                          <th scope="col">实收时间</th>
                                          <th scope="col">凭证引用</th>
                                          <th scope="col">凭证摘要</th>
                                          <th scope="col">登记记录</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {detailData.receipts.length === 0 && (
                                          <tr>
                                            <td colSpan={5}>暂无已核验到账凭证。</td>
                                          </tr>
                                        )}
                                        {detailData.receipts.map((receipt) => (
                                          <tr key={receipt.id}>
                                            <td className="whitespace-nowrap text-right tabular-nums">
                                              ¥{formatRmbFen(receipt.amount_fen)}
                                            </td>
                                            <td>{formatDateTime(receipt.received_at)}</td>
                                            <td className="break-all font-mono text-xs">
                                              {receipt.evidence_ref}
                                            </td>
                                            <td className="break-all font-mono text-xs">
                                              {receipt.evidence_sha256}
                                            </td>
                                            <td className="text-xs">
                                              {formatDateTime(receipt.verified_at)}
                                              <span className="block break-all text-muted-foreground">
                                                {receipt.verified_by_id}
                                              </span>
                                            </td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>
                                </div>
                                {detailData.authorization ? (
                                  <p className="saas-note">
                                    后台已记录足额实收并签发授权，不能继续登记实收。
                                  </p>
                                ) : detailData.contract.amount_remaining_fen <= 0 ? (
                                  <p className="saas-note">
                                    合同剩余应收为 ¥0.00，不能继续登记；授权状态以后台记录为准。
                                  </p>
                                ) : (
                                  <PaymentPanel
                                    key={`${detailData.contract.id}:${panelReset}`}
                                    store={store}
                                    contract={detailData.contract}
                                    writeBlocked={writeBlocked}
                                    dataReady={detailReady}
                                    busy={busy}
                                    onSubmit={(payload) =>
                                      submitPayment(detailData.contract.id, payload)
                                    }
                                  />
                                )}
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>
          <Pagination
            page={page}
            total={pageData.total}
            pageSize={pageSize}
            loading={list.loading}
            snapshotAvailable={!!pageData}
            onChange={changePage}
            onPageSizeChange={changePageSize}
          />
        </>
      )}
    </section>
  )
}

function PaymentPanel({
  store,
  contract,
  writeBlocked,
  dataReady,
  busy,
  onSubmit,
}: {
  store: StoreTarget
  contract: H5Contract
  writeBlocked: boolean
  dataReady: boolean
  busy: boolean
  onSubmit: (payload: H5PaymentPayload) => Promise<WriteOutcome>
}) {
  const panelId = useId()
  const fieldPrefix = useId()
  const mounted = useRef(true)
  const [open, setOpen] = useState(false)
  const [form, setForm] = useState<H5PaymentFormInput>({ ...EMPTY_PAYMENT_FORM })
  const [touched, setTouched] = useState<Partial<Record<H5PaymentField, boolean>>>({})
  const [localError, setLocalError] = useState("")
  const [confirm, setConfirm] = useState<H5PaymentPayload | null>(null)
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const errors = paymentFormErrors(form, contract.amount_remaining_fen)
  const invalid = Object.keys(errors).length > 0
  const blocked = writeBlocked || !dataReady || busy

  function change(field: H5PaymentField, value: string) {
    setForm((old) => ({ ...old, [field]: value }))
    setLocalError("")
  }

  function markTouched(field: H5PaymentField) {
    setTouched((old) => ({ ...old, [field]: true }))
  }

  function submitForm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (invalid) {
      setTouched({
        amountYuan: true,
        receivedAt: true,
        evidenceRef: true,
        evidenceSha256: true,
      })
      return
    }
    if (blocked || submitting) return
    try {
      const payload = buildPaymentPayload(
        form,
        requestId("h5-contract"),
        contract.amount_remaining_fen
      )
      setLocalError("")
      setConfirm(payload)
    } catch (cause) {
      setLocalError(messageOf(cause))
    }
  }

  async function submitConfirm() {
    if (!confirm || submitting || blocked) return
    setSubmitting(true)
    setLocalError("")
    try {
      const outcome = await onSubmit(confirm)
      if (!mounted.current) return
      setSubmitting(false)
      setConfirm(null)
      if (outcome.kind === "applied") {
        setForm({ ...EMPTY_PAYMENT_FORM })
        setTouched({})
        setOpen(false)
      } else {
        setLocalError(outcome.message)
      }
    } catch (cause) {
      if (!mounted.current) return
      setSubmitting(false)
      setConfirm(null)
      setLocalError(messageOf(cause))
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-3">
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-expanded={open}
          aria-controls={panelId}
          disabled={blocked}
          onClick={() => {
            setOpen((old) => !old)
            setLocalError("")
          }}
        >
          {open ? "收起收款" : "核对收款"}
        </Button>
        <span className="text-xs text-muted-foreground">
          当前剩余应收 ¥{formatRmbFen(contract.amount_remaining_fen)}
        </span>
      </div>
      {!dataReady && (
        <p role="status" className="text-xs text-muted-foreground">
          合同详情尚未完整读取，暂不能登记实收。
        </p>
      )}
      {writeBlocked && (
        <p role="status" className="text-xs text-muted-foreground">
          待核对或处理中的请求未完成前，不能登记新的收款。
        </p>
      )}
      {open && (
        <form id={panelId} className="space-y-3 rounded-md border p-3" onSubmit={submitForm}>
          <fieldset disabled={blocked || submitting} className="grid grid-cols-2 gap-3">
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${fieldPrefix}-amount`}>
                实收金额（人民币元）
              </label>
              <Input
                id={`${fieldPrefix}-amount`}
                inputMode="decimal"
                value={form.amountYuan}
                placeholder="0.00"
                disabled={blocked || submitting}
                aria-invalid={!!fieldError(errors, touched, "amountYuan")}
                aria-describedby={errors.amountYuan && touched.amountYuan ? `${fieldPrefix}-amount-error` : undefined}
                onBlur={() => markTouched("amountYuan")}
                onChange={(event) => change("amountYuan", event.target.value)}
              />
              {fieldError(errors, touched, "amountYuan") && (
                <p id={`${fieldPrefix}-amount-error`} className="text-xs text-destructive">
                  {fieldError(errors, touched, "amountYuan")}
                </p>
              )}
            </div>
            <div className="grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${fieldPrefix}-received`}>
                实收时间（本机时区）
              </label>
              <Input
                id={`${fieldPrefix}-received`}
                type="datetime-local"
                value={form.receivedAt}
                disabled={blocked || submitting}
                aria-invalid={!!fieldError(errors, touched, "receivedAt")}
                aria-describedby={errors.receivedAt && touched.receivedAt ? `${fieldPrefix}-received-error` : undefined}
                onBlur={() => markTouched("receivedAt")}
                onChange={(event) => change("receivedAt", event.target.value)}
              />
              {fieldError(errors, touched, "receivedAt") && (
                <p id={`${fieldPrefix}-received-error`} className="text-xs text-destructive">
                  {fieldError(errors, touched, "receivedAt")}
                </p>
              )}
            </div>
            <div className="col-span-2 grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${fieldPrefix}-ref`}>
                凭证引用（出票方:原收款凭证编号）
              </label>
              <Input
                id={`${fieldPrefix}-ref`}
                className="font-mono"
                maxLength={200}
                value={form.evidenceRef}
                placeholder="clearing:transfer-001"
                disabled={blocked || submitting}
                aria-invalid={!!fieldError(errors, touched, "evidenceRef")}
                aria-describedby={errors.evidenceRef && touched.evidenceRef ? `${fieldPrefix}-ref-error` : undefined}
                onBlur={() => markTouched("evidenceRef")}
                onChange={(event) => change("evidenceRef", event.target.value)}
              />
              {fieldError(errors, touched, "evidenceRef") && (
                <p id={`${fieldPrefix}-ref-error`} className="text-xs text-destructive">
                  {fieldError(errors, touched, "evidenceRef")}
                </p>
              )}
            </div>
            <div className="col-span-2 grid gap-2">
              <label className="text-sm font-medium" htmlFor={`${fieldPrefix}-sha`}>
                凭证 SHA-256（只填摘要，不填凭证正文）
              </label>
              <Input
                id={`${fieldPrefix}-sha`}
                className="font-mono"
                maxLength={64}
                value={form.evidenceSha256}
                disabled={blocked || submitting}
                aria-invalid={!!fieldError(errors, touched, "evidenceSha256")}
                aria-describedby={errors.evidenceSha256 && touched.evidenceSha256 ? `${fieldPrefix}-sha-error` : undefined}
                onBlur={() => markTouched("evidenceSha256")}
                onChange={(event) => change("evidenceSha256", event.target.value)}
              />
              {fieldError(errors, touched, "evidenceSha256") && (
                <p id={`${fieldPrefix}-sha-error`} className="text-xs text-destructive">
                  {fieldError(errors, touched, "evidenceSha256")}
                </p>
              )}
            </div>
          </fieldset>
          {localError && (
            <p role="alert" className="text-sm text-destructive">
              {localError}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" size="sm" disabled={blocked || invalid || submitting}>
              {submitting ? "正在登记…" : "登记实收"}
            </Button>
            <span className="text-xs text-muted-foreground">
              按真实到账凭证登记，提交前会再次确认门店、合同号、实收与剩余。
            </span>
          </div>
        </form>
      )}
      <Dialog
        open={!!confirm}
        onOpenChange={(next) => {
          if (!next && !submitting && !busy) setConfirm(null)
        }}
      >
        <DialogContent closeDisabled={submitting || busy}>
          <DialogHeader>
            <DialogTitle>确认登记实收</DialogTitle>
            <DialogDescription>
              请核对门店、合同号、实收金额与剩余应收。
            </DialogDescription>
          </DialogHeader>
          {confirm && (
            <dl className="grid grid-cols-2 gap-2 text-sm">
              <div>
                <dt className="text-xs text-muted-foreground">门店</dt>
                <dd>
                  {store.name}（{store.slug}）
                </dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">合同号</dt>
                <dd>
                  {contract.contract_number} · v{contract.contract_version}
                </dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">本次实收</dt>
                <dd className="tabular-nums">¥{formatRmbFen(confirm.amount_fen)}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">当前剩余应收</dt>
                <dd className="tabular-nums">¥{formatRmbFen(contract.amount_remaining_fen)}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">登记后剩余</dt>
                <dd className="tabular-nums">
                  ¥{formatRmbFen(contract.amount_remaining_fen - confirm.amount_fen)}
                </dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">实收时间</dt>
                <dd>{formatDateTime(confirm.received_at)}</dd>
              </div>
              <div className="col-span-2">
                <dt className="text-xs text-muted-foreground">凭证引用</dt>
                <dd className="break-all font-mono text-xs">{confirm.evidence_ref}</dd>
              </div>
              <div className="col-span-2">
                <dt className="text-xs text-muted-foreground">凭证摘要</dt>
                <dd className="break-all font-mono text-xs">{confirm.evidence_sha256}</dd>
              </div>
            </dl>
          )}
          <p className="text-xs leading-5 text-muted-foreground">
            登记后由平台后台按累计实收判断是否签发授权；本页不直接认定到账或开通。
          </p>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={submitting || busy}
              onClick={() => setConfirm(null)}
            >
              返回修改
            </Button>
            <Button
              type="button"
              disabled={submitting || busy || blocked || !confirm}
              onClick={() => void submitConfirm()}
            >
              {submitting ? "正在登记…" : "确认登记实收"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
