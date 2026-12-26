import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentProps,
  type ComponentType,
  type FormEvent,
} from "react"
import { formatPilotCoin, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/money"
import { createViewScopeGuard } from "./business"
import {
  ApiError,
  createApiClient,
  fundRequest,
  listCoordinatedPendingFundRequests,
  retryPendingFundRequest,
  type PendingFundRequest,
} from "./client"
import { updateFundMarker } from "./fund-marker-storage"
import { useResource } from "./hooks"
import { useSession } from "./session"
import { coinUnit, getStoreSlug } from "./store"

type Role = "boss" | "provider"
type ButtonComponent = ComponentType<ComponentProps<"button"> & { variant?: "default" | "outline" | "ghost" }>
type Order = {
  id: number
  status: string
  escort_mode?: string
  payment_status?: string
  quantity_unit?: string
  game_rounds?: number
  early_completion_hours?: unknown
  early_completion_rounds?: unknown
}
type Props = {
  role: Role
  order: Order
  Button: ButtonComponent
  onChanged: () => void
}

type RoundsFact = {
  id: number
  account_id: number
  business_cycle: number
  completed_rounds: number
  confirmed_at: string
}
type HoursFact = {
  id: number
  account_id: number
  business_cycle: number
  actual_seconds: number
  confirmed_at: string
}
type RoundsStateName = "AWAITING_CONFIRMATIONS" | "AWAITING_OTHER_PARTY" | "DISAGREEMENT" | "AGREED" | "APPLIED"
type HoursStateName = RoundsStateName | "CLOSED_WITHOUT_AGREEMENT"
type RoundsState = {
  kind: "rounds"
  order_id: number
  state: RoundsStateName
  purchased_rounds: number
  agreed_rounds: number | null
  boss_confirmation: RoundsFact | null
  provider_confirmation: RoundsFact | null
  refund_id: number | null
  refund_amount: number | null
  coin_units_per_coin: CoinUnitsPerCoin | null
}
type HoursState = {
  kind: "hours"
  order_id: number
  state: HoursStateName
  purchased_seconds: number
  threshold_seconds: number
  threshold_version: number
  boss_confirmation: HoursFact | null
  provider_confirmation: HoursFact | null
  agreed_seconds: number | null
  billable_seconds: number | null
  refund_amount: number | null
  coin_units_per_coin: CoinUnitsPerCoin | null
}
type EarlyState = RoundsState | HoursState
type ParsedNumber = { ok: true; value: number } | { ok: false; message: string }
type PendingPayload = { kind: "rounds"; value: number } | { kind: "hours"; seconds: number }
type ReadResult =
  | { notOpen: true; pending: PendingFundRequest[] }
  | { notOpen: false; mode: "rounds"; state: RoundsState; pending: PendingFundRequest[] }
  | { notOpen: false; mode: "hours"; state: HoursState; pending: PendingFundRequest[] }
type ReadData = ReadResult

const NOT_OPEN = Symbol("single-early-completion-not-open")
const inputClass = "min-h-11 w-full rounded-md border bg-background px-3 focus-visible:outline-2 focus-visible:outline-ring"
const buttonClass = "min-h-11 max-w-full whitespace-normal text-left"

const positiveInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0
const nonNegativeInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0
const validTime = (value: unknown): value is string =>
  typeof value === "string" && Number.isFinite(Date.parse(value))
const knownUnit = (value: unknown): value is CoinUnitsPerCoin => value === 10 || value === 100
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value)
const isNotFound = (cause: unknown) =>
  cause instanceof ApiError && (cause.status === 404 || cause.code === 404)
const hasKeys = (value: Record<string, unknown>, keys: string[]) =>
  Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key))

/** Only the server-visible single-provider order shapes can enter this component. */
export function singleEarlyCompletionMode(order: Order): "rounds" | "hours" | null {
  if (!positiveInteger(order.id)) return null
  if (order.escort_mode !== undefined && order.escort_mode !== "SINGLE") return null
  if (order.payment_status === "UNPAID") return null
  if (order.quantity_unit === "局") {
    if (!positiveInteger(order.game_rounds)) return null
    if (!isRecord(order.early_completion_rounds)) return null
    if (order.status === "IN_SERVICE") return order.payment_status === "PAID" ? "rounds" : null
    if (order.status === "COMPLETED") {
      return order.payment_status === "PARTIALLY_REFUNDED" || order.payment_status === "REFUNDED" ? "rounds" : null
    }
    return null
  }
  if (order.early_completion_hours === null || order.early_completion_hours === undefined) return null
  if (order.status !== "IN_SERVICE" && order.status !== "COMPLETED") return null
  if (order.status === "IN_SERVICE" && order.payment_status !== undefined && order.payment_status !== "PAID") return null
  return parseHoursSummary(order.early_completion_hours, order.id) === null ? null : "hours"
}

export function parseRoundsInput(raw: string, purchasedRounds: number): ParsedNumber {
  if (!positiveInteger(purchasedRounds)) return { ok: false, message: "原购买局数待核对。" }
  const text = raw.trim()
  if (!/^\d+$/.test(text)) return { ok: false, message: `请输入 0 至 ${purchasedRounds - 1} 的整数。` }
  const value = Number(text)
  if (!Number.isSafeInteger(value) || value < 0 || value >= purchasedRounds) {
    return { ok: false, message: `须填写小于购买局数的整数（0 至 ${purchasedRounds - 1} 局）。` }
  }
  return { ok: true, value }
}

export function parseActualSeconds(hours: string, minutes: string, seconds: string): ParsedNumber {
  const part = (raw: string): number | null => {
    const text = raw.trim()
    if (!text) return 0
    if (!/^\d+$/.test(text)) return null
    const value = Number(text)
    return Number.isSafeInteger(value) ? value : null
  }
  const h = part(hours)
  const m = part(minutes)
  const s = part(seconds)
  if (h === null || m === null || s === null) return { ok: false, message: "小时、分、秒须填写非负整数。" }
  if (m > 59 || s > 59) return { ok: false, message: "分和秒须为 0 至 59 的整数，小时请填在小时栏。" }
  const total = h * 3600 + m * 60 + s
  if (!Number.isSafeInteger(total) || total < 1 || total > 2147483647) {
    return { ok: false, message: total < 1 ? "实际服务时长须大于 0 秒。" : "实际服务时长超出支持范围。" }
  }
  return { ok: true, value: total }
}

export function formatDuration(seconds: number): string {
  const whole = Math.max(0, Math.trunc(seconds))
  const h = Math.floor(whole / 3600)
  const m = Math.floor((whole % 3600) / 60)
  const s = whole % 60
  const parts: string[] = []
  if (h) parts.push(`${h} 小时`)
  if (m) parts.push(`${m} 分`)
  if (s) parts.push(`${s} 秒`)
  return parts.join(" ") || "0 秒"
}

function parseRoundsFact(value: unknown, purchasedRounds: number): RoundsFact | null {
  if (!isRecord(value)) return null
  const { id, account_id, business_cycle, completed_rounds, confirmed_at } = value
  if (!positiveInteger(id) || !positiveInteger(account_id) || !positiveInteger(business_cycle) ||
      typeof completed_rounds !== "number" || !Number.isSafeInteger(completed_rounds) ||
      completed_rounds < 0 || completed_rounds >= purchasedRounds || !validTime(confirmed_at)) return null
  return { id, account_id, business_cycle, completed_rounds, confirmed_at }
}

function parseHoursFact(value: unknown): HoursFact | null {
  if (!isRecord(value)) return null
  const { id, account_id, business_cycle, actual_seconds, confirmed_at } = value
  if (!positiveInteger(id) || !positiveInteger(account_id) || !positiveInteger(business_cycle) ||
      !positiveInteger(actual_seconds) || actual_seconds > 2147483647 || !validTime(confirmed_at)) return null
  return { id, account_id, business_cycle, actual_seconds, confirmed_at }
}

export function parseRoundsState(value: unknown, orderId: number, expectedPurchased?: number): RoundsState | null {
  if (!isRecord(value)) return null
  const {
    order_id, state, purchased_rounds, agreed_rounds, boss_confirmation, provider_confirmation,
  } = value
  if (order_id !== orderId || !positiveInteger(purchased_rounds) || typeof state !== "string") return null
  if (expectedPurchased !== undefined && (!positiveInteger(expectedPurchased) || purchased_rounds !== expectedPurchased)) {
    return null
  }
  const boss = boss_confirmation === null ? null : parseRoundsFact(boss_confirmation, purchased_rounds)
  if (boss_confirmation !== null && !boss) return null
  const provider = provider_confirmation === null ? null : parseRoundsFact(provider_confirmation, purchased_rounds)
  if (provider_confirmation !== null && !provider) return null
  if (agreed_rounds !== null && !nonNegativeInteger(agreed_rounds)) return null
  const base = {
    kind: "rounds" as const,
    order_id: orderId,
    purchased_rounds,
    boss_confirmation: boss,
    provider_confirmation: provider,
    refund_id: null,
    refund_amount: null,
    coin_units_per_coin: null,
  }
  if (state === "AWAITING_CONFIRMATIONS") {
    return boss === null && provider === null && agreed_rounds === null
      ? { ...base, state, agreed_rounds: null } : null
  }
  if (state === "AWAITING_OTHER_PARTY") {
    return (boss === null) !== (provider === null) && agreed_rounds === null
      ? { ...base, state, agreed_rounds: null } : null
  }
  if (state === "DISAGREEMENT") {
    return boss && provider && boss.completed_rounds !== provider.completed_rounds && agreed_rounds === null
      ? { ...base, state, agreed_rounds: null } : null
  }
  if (state === "AGREED") {
    return boss && provider && boss.completed_rounds === provider.completed_rounds &&
      nonNegativeInteger(agreed_rounds) && agreed_rounds === boss.completed_rounds
      ? { ...base, state, agreed_rounds } : null
  }
  if (state === "APPLIED") {
    if (!boss || !provider || boss.completed_rounds !== provider.completed_rounds ||
        !nonNegativeInteger(agreed_rounds) || agreed_rounds !== boss.completed_rounds) return null
    const { refund_id, refund_amount, coin_units_per_coin } = value
    if (!positiveInteger(refund_id) || !positiveInteger(refund_amount) || !knownUnit(coin_units_per_coin)) return null
    if (Object.hasOwn(value, "refund_coins") && !nonNegativeInteger(value.refund_coins)) return null
    return {
      ...base, state, agreed_rounds, refund_id, refund_amount, coin_units_per_coin,
    }
  }
  return null
}

export function parseHoursState(value: unknown, orderId: number): HoursState | null {
  if (!isRecord(value)) return null
  const {
    order_id, state, purchased_seconds, threshold_seconds, threshold_version,
    boss_confirmation, provider_confirmation, agreed_seconds, billable_seconds,
    refund_amount, coin_units_per_coin,
  } = value
  if (order_id !== orderId || !positiveInteger(purchased_seconds) ||
      !positiveInteger(threshold_seconds) || threshold_seconds >= 3600 ||
      typeof threshold_version !== "number" || !Number.isSafeInteger(threshold_version) || threshold_version < 0 ||
      coin_units_per_coin !== HUNDREDTH_COIN_UNIT) return null
  const boss = boss_confirmation === null ? null : parseHoursFact(boss_confirmation)
  if (boss_confirmation !== null && !boss) return null
  const provider = provider_confirmation === null ? null : parseHoursFact(provider_confirmation)
  if (provider_confirmation !== null && !provider) return null
  if (Object.hasOwn(value, "refund_coins") && value.refund_coins !== null && !nonNegativeInteger(value.refund_coins)) {
    return null
  }
  const base = {
    kind: "hours" as const,
    order_id: orderId,
    purchased_seconds,
    threshold_seconds,
    threshold_version,
    boss_confirmation: boss,
    provider_confirmation: provider,
    agreed_seconds: null,
    billable_seconds: null,
    refund_amount: null,
    coin_units_per_coin,
  }
  if (state === "AWAITING_CONFIRMATIONS") {
    return boss === null && provider === null && agreed_seconds === null &&
      billable_seconds === null && refund_amount === null ? { ...base, state } : null
  }
  if (state === "AWAITING_OTHER_PARTY") {
    return (boss === null) !== (provider === null) && agreed_seconds === null &&
      billable_seconds === null && refund_amount === null ? { ...base, state } : null
  }
  if (state === "DISAGREEMENT") {
    return boss && provider && boss.actual_seconds !== provider.actual_seconds && agreed_seconds === null &&
      billable_seconds === null && refund_amount === null ? { ...base, state } : null
  }
  if (state === "CLOSED_WITHOUT_AGREEMENT") {
    return agreed_seconds === null && billable_seconds === null && refund_amount === null &&
      !(boss && provider && boss.actual_seconds === provider.actual_seconds) ? { ...base, state } : null
  }
  if (state === "AGREED" || state === "APPLIED") {
    if (!boss || !provider || boss.actual_seconds !== provider.actual_seconds ||
        !positiveInteger(agreed_seconds) || agreed_seconds !== boss.actual_seconds ||
        !positiveInteger(billable_seconds) || billable_seconds > purchased_seconds ||
        !nonNegativeInteger(refund_amount)) return null
    return {
      ...base,
      state,
      agreed_seconds,
      billable_seconds,
      refund_amount,
    }
  }
  return null
}

export function parseHoursSummary(value: unknown, orderId: number): HoursState | "REVIEW" | null {
  if (!isRecord(value)) return null
  if (value.state === "REVIEW") return "REVIEW"
  return parseHoursState(value, orderId)
}

function ownConfirmation(state: EarlyState, role: Role): { account_id: number; value: number } | null {
  if (state.kind === "rounds") {
    const fact = role === "boss" ? state.boss_confirmation : state.provider_confirmation
    return fact ? { account_id: fact.account_id, value: fact.completed_rounds } : null
  }
  const fact = role === "boss" ? state.boss_confirmation : state.provider_confirmation
  return fact ? { account_id: fact.account_id, value: fact.actual_seconds } : null
}

function stateAllowsConfirm(state: EarlyState, role: Role): boolean {
  if (state.state === "AWAITING_CONFIRMATIONS" || state.state === "DISAGREEMENT") return true
  if (state.state === "AWAITING_OTHER_PARTY") return ownConfirmation(state, role) === null
  return false
}

function stateAllowsRecovery(state: EarlyState): boolean {
  return state.state === "AWAITING_CONFIRMATIONS" || state.state === "AWAITING_OTHER_PARTY" ||
    state.state === "DISAGREEMENT"
}

function orderAllowsAction(kind: EarlyState["kind"], order: Order): boolean {
  if (order.status !== "IN_SERVICE") return false
  if (order.payment_status === "PAID") return true
  return kind === "hours" && order.payment_status === undefined
}

function parsePendingPayload(payload: Record<string, unknown>, state: EarlyState): PendingPayload | null {
  if (state.kind === "rounds") {
    if (!hasKeys(payload, ["completed_rounds"]) || typeof payload.completed_rounds !== "number" ||
        !Number.isSafeInteger(payload.completed_rounds) || payload.completed_rounds < 0 ||
        payload.completed_rounds >= state.purchased_rounds) return null
    return { kind: "rounds", value: payload.completed_rounds }
  }
  if (!hasKeys(payload, ["actual_seconds"]) || !positiveInteger(payload.actual_seconds) ||
      payload.actual_seconds > 2147483647) return null
  return { kind: "hours", seconds: payload.actual_seconds }
}

function statusText(state: EarlyState, role: Role): string {
  if (state.state === "AWAITING_CONFIRMATIONS") {
    return state.kind === "rounds" ? "等待双方确认实际完成局数" : "等待双方确认实际服务时长"
  }
  if (state.state === "AWAITING_OTHER_PARTY") {
    return ownConfirmation(state, role) ? "本人已确认，等待另一方确认" : "另一方已确认，等待本人确认"
  }
  if (state.state === "DISAGREEMENT") return "双方填报不一致，请核对后重新确认"
  if (state.state === "AGREED") return "双方已达成一致，尚未入账"
  if (state.state === "APPLIED") return "提前完成已入账"
  if (state.state === "CLOSED_WITHOUT_AGREEMENT") return "订单已完成服务，未达成提前完成协议"
  return ""
}

async function clearPendingRequest(pending: PendingFundRequest, active: () => boolean): Promise<void> {
  try {
    await updateFundMarker(pending.key, id => {
      const mirror = localStorage.getItem(pending.key)
      if (!active() || (id !== null && id !== pending.requestId) ||
          (mirror !== null && mirror !== pending.requestId)) return { id, value: undefined }
      if (mirror === pending.requestId) localStorage.removeItem(pending.key)
      return { id: id === pending.requestId ? null : id, value: undefined }
    })
  } catch {
    // Keep the original request when cleanup cannot be verified.
  }
}

export function SingleEarlyCompletion(props: Props) {
  const { role, order } = props
  const session = useSession(role)
  const accountId = Number(session.user?.id)
  const mode = singleEarlyCompletionMode(order)
  if (!mode || !positiveInteger(accountId)) return null
  const scope = `${getStoreSlug()}:${role}:${accountId}:${session.revision}:${order.id}:${mode}`
  return <ScopedSingleEarlyCompletion key={scope} {...props} mode={mode} accountId={accountId} scope={scope} />
}

function ScopedSingleEarlyCompletion({
  role, order, Button, onChanged, mode, accountId, scope,
}: Props & { mode: "rounds" | "hours"; accountId: number; scope: string }) {
  const api = useMemo(() => createApiClient(role), [role])
  const [guard] = useState(() => createViewScopeGuard(role, scope))
  const sending = useRef(false)
  const [roundsDraft, setRoundsDraft] = useState("")
  const [hoursDraft, setHoursDraft] = useState("")
  const [minutesDraft, setMinutesDraft] = useState("")
  const [secondsDraft, setSecondsDraft] = useState("")
  const [review, setReview] = useState<number | null>(null)
  const [draftTouched, setDraftTouched] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")
  const path = `/orders/orders/${order.id}/early-completion/${mode}/`
  const summary = mode === "hours" ? parseHoursSummary(order.early_completion_hours, order.id) : null
  const summaryKey = mode === "hours" ? JSON.stringify(summary ?? null) : ""

  useEffect(() => {
    guard.activate()
    return () => guard.dispose()
  }, [guard])

  const read = useResource<ReadData>(async () => {
    const [raw, pending] = await Promise.all([
      api.get<unknown>(path).catch(cause => {
        if (isNotFound(cause)) return NOT_OPEN
        throw cause
      }),
      listCoordinatedPendingFundRequests(role, candidate => candidate === path),
    ])
    if (raw === NOT_OPEN) return { notOpen: true as const, pending }
    if (mode === "rounds") {
      const state = parseRoundsState(raw, order.id, order.game_rounds)
      if (!state) throw new Error("提前完成回执待核对，请刷新。")
      if (order.status === "COMPLETED" && state.state !== "APPLIED") {
        throw new Error("提前完成入账凭证待核对，请刷新。")
      }
      return { notOpen: false as const, mode: "rounds" as const, state, pending }
    }
    const state = parseHoursState(raw, order.id)
    if (!state) throw new Error("提前完成回执待核对，请刷新。")
    return { notOpen: false as const, mode: "hours" as const, state, pending }
  }, [api, mode, order.id, order.status, order.payment_status, order.quantity_unit, order.game_rounds,
    order.escort_mode, summaryKey])

  const data = read.data
  if (data?.notOpen) return null
  const state: EarlyState | undefined = data && !data.notOpen ? data.state : undefined
  const pendingRequests = data && !data.notOpen ? data.pending : []
  const solePending = pendingRequests.length === 1 ? pendingRequests[0] : undefined
  const pendingParsed = solePending && state ? parsePendingPayload(solePending.payload, state) : null
  const pendingSummary = pendingParsed
    ? pendingParsed.kind === "rounds" ? `已完成 ${pendingParsed.value} 局` : `实际服务 ${formatDuration(pendingParsed.seconds)}`
    : null
  const roundsCheck = state?.kind === "rounds" ? parseRoundsInput(roundsDraft, state.purchased_rounds) : null
  const durationCheck = state?.kind === "hours" ? parseActualSeconds(hoursDraft, minutesDraft, secondsDraft) : null
  const draftCheck = state?.kind === "rounds" ? roundsCheck : durationCheck
  const pending = pendingRequests.length
  const unavailable = read.loading || busy || !!read.error
  const blocked = unavailable || pending > 0
  const editable = !!state && stateAllowsConfirm(state, role) && orderAllowsAction(state.kind, order) && pending === 0
  const canEdit = editable && !blocked
  const amountText = (amount: number, units: CoinUnitsPerCoin) =>
    `${formatPilotCoin(amount, units)} ${coinUnit()}`

  function clearDraft() {
    setRoundsDraft("")
    setHoursDraft("")
    setMinutesDraft("")
    setSecondsDraft("")
    setReview(null)
    setDraftTouched(false)
    setError("")
  }

  function prepareReview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!state || !canEdit || sending.current || !stateAllowsConfirm(state, role)) return
    setDraftTouched(true)
    setError("")
    setNotice("")
    if (state.kind === "rounds") {
      const checked = parseRoundsInput(roundsDraft, state.purchased_rounds)
      if (!checked.ok) {
        setReview(null)
        setError(checked.message)
        return
      }
      setReview(checked.value)
      return
    }
    const checked = parseActualSeconds(hoursDraft, minutesDraft, secondsDraft)
    if (!checked.ok) {
      setReview(null)
      setError(checked.message)
      return
    }
    setReview(checked.value)
  }

  async function submit(original?: PendingFundRequest) {
    if (sending.current || busy || read.loading || !!read.error || !state || state.kind !== mode) return
    const active = guard.capture()
    if (!active()) return
    let value: number
    if (original) {
      if (pendingRequests.length !== 1 || pendingRequests[0]?.key !== original.key) return
      const parsed = parsePendingPayload(original.payload, state)
      if (!parsed || parsed.kind !== state.kind) {
        setError("原确认请求内容待核对，请联系客服。")
        return
      }
      value = parsed.kind === "rounds" ? parsed.value : parsed.seconds
    } else {
      if (pending > 0 || !orderAllowsAction(state.kind, order) || !stateAllowsConfirm(state, role) || review === null) return
      if (state.kind === "rounds") {
        const checked = parseRoundsInput(String(review), state.purchased_rounds)
        if (!checked.ok) {
          setReview(null)
          setError(checked.message)
          return
        }
        value = checked.value
      } else {
        if (!positiveInteger(review) || review > 2147483647) {
          setReview(null)
          setError("实际服务时长须为 1 至 2147483647 的整数秒。")
          return
        }
        value = review
      }
    }
    const payload = state.kind === "rounds" ? { completed_rounds: value } : { actual_seconds: value }
    const accepts = (raw: unknown): boolean => {
      const parsed = state.kind === "rounds"
        ? parseRoundsState(raw, order.id, state.purchased_rounds)
        : parseHoursState(raw, order.id)
      if (!parsed || parsed.kind !== state.kind) return false
      if (parsed.state !== "AWAITING_OTHER_PARTY" && parsed.state !== "DISAGREEMENT" && parsed.state !== "AGREED") {
        return false
      }
      const own = ownConfirmation(parsed, role)
      return !!own && own.account_id === accountId && own.value === value
    }
    const matchesOriginal = (fresh: EarlyState) => {
      const own = ownConfirmation(fresh, role)
      return !!own && own.account_id === accountId && own.value === value
    }
    sending.current = true
    setBusy(true)
    setError("")
    setNotice("")
    try {
      const fresh = await read.reload()
      if (!active()) return
      if (!fresh || fresh.notOpen || fresh.mode !== state.kind) {
        throw new Error("提前完成状态已变化，请核对后继续。")
      }
      const freshState = fresh.state
      if (freshState.kind !== state.kind) throw new Error("提前完成状态已变化，请核对后继续。")
      if (original) {
        const others = fresh.pending.filter(item => item.key !== original.key)
        if (others.length) throw new Error("存在其他待核对的原确认请求，请先联系客服核对。")
        if (matchesOriginal(freshState)) {
          await clearPendingRequest(original, active)
          if (!active()) return
          clearDraft()
          setNotice("已核对原确认记录。")
          onChanged()
          return
        }
        if (!stateAllowsRecovery(freshState) || !orderAllowsAction(freshState.kind, order)) {
          await clearPendingRequest(original, active)
          if (!active()) return
          setReview(null)
          setError("原确认请求未生效，当前状态已变化，请核对最新记录。")
          return
        }
        const checkedPending = parsePendingPayload(original.payload, freshState)
        if (!checkedPending || checkedPending.kind !== freshState.kind) {
          throw new Error("原确认请求内容待核对，请联系客服。")
        }
        await retryPendingFundRequest(role, original, accepts, { coordinateAcrossTabs: true })
        if (!active()) return
        clearDraft()
        setNotice("本人确认已记录。")
        onChanged()
        return
      }
      if (fresh.pending.length) throw new Error("原确认请求待核对，请先核对原请求。")
      if (!orderAllowsAction(freshState.kind, order) || !stateAllowsConfirm(freshState, role)) {
        throw new Error("提前完成状态已变化，请核对后继续。")
      }
      if (freshState.kind === "rounds") {
        const checked = parseRoundsInput(String(value), freshState.purchased_rounds)
        if (!checked.ok) throw new Error(checked.message)
      }
      await fundRequest(role, path, payload, { coordinateAcrossTabs: true, acceptsResult: accepts })
      if (!active()) return
      clearDraft()
      setNotice("本人确认已记录。")
      onChanged()
    } catch (cause) {
      if (!active()) return
      setReview(null)
      setError(cause instanceof Error ? cause.message : "结果待核对，请按原号重试。")
    } finally {
      if (active()) {
        await read.reload()
        if (active()) setBusy(false)
      }
      sending.current = false
    }
  }

  const reviewLabel = review === null
    ? ""
    : state?.kind === "rounds" ? `实际完成 ${review} 局` : `实际服务 ${formatDuration(review)}`

  return (
    <section aria-label="提前完成" className="space-y-3 rounded-[8px] border p-4 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">提前完成</h2>
        <Button type="button" variant="ghost" className={buttonClass} disabled={read.loading || busy}
          onClick={() => { setError(""); setNotice(""); setReview(null); void read.reload().catch(() => {}); onChanged() }}>
          刷新状态
        </Button>
      </div>
      {read.loading && <p role="status" className="text-muted-foreground">正在核对提前完成记录…</p>}
      {read.error && <p role="alert" className="text-destructive">提前完成暂不可用。{read.error.message}</p>}
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {notice && <p role="status" className="text-muted-foreground">{notice}</p>}
      {state && <>
        <p role="status">{statusText(state, role)}</p>
        {state.kind === "rounds" ? <>
          <p className="text-muted-foreground">原购买 {state.purchased_rounds} 局</p>
          <div className="space-y-1">
            <p className="text-muted-foreground">
              {`老板${role === "boss" ? "（本人）" : "（另一方）"}：${
                state.boss_confirmation ? `已确认 ${state.boss_confirmation.completed_rounds} 局` : "待确认"
              }`}
            </p>
            <p className="text-muted-foreground">
              {`陪玩${role === "provider" ? "（本人）" : "（另一方）"}：${
                state.provider_confirmation ? `已确认 ${state.provider_confirmation.completed_rounds} 局` : "待确认"
              }`}
            </p>
          </div>
          {state.state === "AGREED" && state.agreed_rounds !== null && <p>
            双方确认完成 {state.agreed_rounds} 局。尚未入账，待原订单完成后由服务端按确认局数结算。
          </p>}
          {state.state === "APPLIED" && state.coin_units_per_coin !== null && state.refund_amount !== null &&
            role === "boss" && <p>
              已退回原付款钱包 {amountText(state.refund_amount, state.coin_units_per_coin)}
            </p>}
        </> : <>
          <p className="text-muted-foreground">原购买 {formatDuration(state.purchased_seconds)}</p>
          <div className="space-y-1">
            <p className="text-muted-foreground">
              {`老板${role === "boss" ? "（本人）" : "（另一方）"}：${
                state.boss_confirmation ? `已确认 ${formatDuration(state.boss_confirmation.actual_seconds)}` : "待确认"
              }`}
            </p>
            <p className="text-muted-foreground">
              {`陪玩${role === "provider" ? "（本人）" : "（另一方）"}：${
                state.provider_confirmation ? `已确认 ${formatDuration(state.provider_confirmation.actual_seconds)}` : "待确认"
              }`}
            </p>
          </div>
          {(state.state === "AGREED" || state.state === "APPLIED") &&
            state.agreed_seconds !== null && state.billable_seconds !== null && <p>
              实际服务 {formatDuration(state.agreed_seconds)}，按 {formatDuration(state.billable_seconds)}计费。
            </p>}
          {state.state === "AGREED" && state.refund_amount !== null && state.coin_units_per_coin !== null && <>
            {role === "boss" && (state.refund_amount > 0
              ? <p>待入账退差 {amountText(state.refund_amount, state.coin_units_per_coin)}</p>
              : <p>本次无退差</p>)}
          </>}
          {state.state === "APPLIED" && state.refund_amount !== null && state.coin_units_per_coin !== null && <>
            {state.refund_amount > 0
              ? role === "boss" && <p>
                已退回原付款钱包 {amountText(state.refund_amount, state.coin_units_per_coin)}
              </p>
              : <p>本次无退差</p>}
          </>}
        </>}
        {pendingRequests.length > 0 && <div className="space-y-2 rounded-md border p-3" role="group" aria-label="待核对的原确认请求">
          {pendingRequests.length > 1
            ? <p role="alert" className="text-destructive">存在多笔待核对的原确认请求，请联系客服核对后再操作。</p>
            : solePending && <p role="status">
              原确认请求待核对{pendingSummary ? `：${pendingSummary}` : "，内容待核对。"}
            </p>}
          {solePending && !pendingSummary &&
            <p role="alert" className="text-destructive">原确认请求内容无法核对，请联系客服。</p>}
          {solePending && pendingSummary &&
            <Button type="button" variant="outline" className={buttonClass} disabled={unavailable}
              onClick={() => void submit(solePending)}>
              {busy ? "正在核对…" : "按原号核对确认"}
            </Button>}
        </div>}
        {editable && review !== null && <div className="space-y-2 rounded-md bg-muted p-3" role="group" aria-label="确认提前完成">
          <p>请核对：{reviewLabel}</p>
          <p className="text-muted-foreground">本次只记录本人确认，不自动结单或退款。</p>
          <div className="flex flex-wrap gap-2">
            <Button type="button" className={buttonClass} disabled={!canEdit} aria-busy={busy}
              onClick={() => void submit()}>
              {busy ? "正在提交…" : "确认提交"}
            </Button>
            <Button type="button" variant="outline" className={buttonClass} disabled={busy}
              onClick={() => { setReview(null); setError(""); setNotice("") }}>
              返回修改
            </Button>
          </div>
        </div>}
        {editable && review === null && <form className="space-y-3" onSubmit={prepareReview}>
          {state.kind === "rounds" ? <label className="block space-y-1">
            <span className="block font-medium">实际完成局数（共购买 {state.purchased_rounds} 局）</span>
            <input type="number" inputMode="numeric" min={0} max={Math.max(0, state.purchased_rounds - 1)} step={1}
              className={inputClass} value={roundsDraft} disabled={blocked}
              aria-invalid={draftTouched && draftCheck && !draftCheck.ok ? true : undefined}
              onChange={event => {
                setRoundsDraft(event.target.value)
                setDraftTouched(true)
                setError("")
                setNotice("")
              }} />
            <span className="block text-muted-foreground">可填 0 至 {state.purchased_rounds - 1} 局；0 局表示尚未打完。</span>
          </label> : <fieldset className="space-y-1">
            <legend className="font-medium">实际服务时长（原购买 {formatDuration(state.purchased_seconds)}）</legend>
            <div className="grid grid-cols-3 gap-2">
              <label className="space-y-1"><span>小时</span>
                <input type="number" inputMode="numeric" min={0} step={1} className={inputClass}
                  value={hoursDraft} disabled={blocked}
                  onChange={event => {
                    setHoursDraft(event.target.value)
                    setDraftTouched(true)
                    setError("")
                    setNotice("")
                  }} />
              </label>
              <label className="space-y-1"><span>分</span>
                <input type="number" inputMode="numeric" min={0} max={59} step={1} className={inputClass}
                  value={minutesDraft} disabled={blocked}
                  onChange={event => {
                    setMinutesDraft(event.target.value)
                    setDraftTouched(true)
                    setError("")
                    setNotice("")
                  }} />
              </label>
              <label className="space-y-1"><span>秒</span>
                <input type="number" inputMode="numeric" min={0} max={59} step={1} className={inputClass}
                  value={secondsDraft} disabled={blocked}
                  onChange={event => {
                    setSecondsDraft(event.target.value)
                    setDraftTouched(true)
                    setError("")
                    setNotice("")
                  }} />
              </label>
            </div>
          </fieldset>}
          {draftTouched && draftCheck && !draftCheck.ok &&
            <p role="alert" className="text-destructive">{draftCheck.message}</p>}
          <Button type="submit" className={buttonClass} disabled={!canEdit || !draftCheck || !draftCheck.ok}>
            {busy ? "正在提交…" : "核对确认"}
          </Button>
        </form>}
      </>}
    </section>
  )
}
