import { useEffect, useRef, useState, type ComponentProps, type ComponentType } from "react"
import { formatPilotCoin, type CoinUnitsPerCoin } from "@pilot/money"
import { createViewScopeGuard } from "./business"
import {
  ApiError, createApiClient, fundRequest, listCoordinatedPendingFundRequests,
  retryPendingFundRequest, type PendingFundRequest,
} from "./client"
import { updateFundMarker } from "./fund-marker-storage"
import { formatDateTime, useResource } from "./hooks"
import { useSession } from "./session"
import { coinUnit, getStoreSlug } from "./store"

type Role = "boss" | "provider"
type Seat = { number: 1 | 2; account_id: number; status: string; display_name: string }
type Confirmation = { id: number; confirmed_at: string; actual_seconds?: number; client_request_id?: string }
type SegmentConfirmation = { segment_id: number; confirmation: Confirmation | null }
type SeatState = {
  order_id: number
  seat_number: Seat["number"]
  state: "AWAITING_CONFIRMATIONS" | "AWAITING_OTHER_PARTY" | "READY" | "CONFIRMED" | "APPLIED" | "CLOSED"
  actual_seconds: number | null
  boss_confirmation: Confirmation | null
  provider_confirmation?: Confirmation | null
  segment_confirmations?: SegmentConfirmation[]
  coin_units_per_coin: CoinUnitsPerCoin | null
  ready_refund_amount?: number | null
  can_apply_refund?: boolean
  refund_id?: number
  refund_amount?: number
  refunded_at?: string
}
type Order = {
  id: number
  status: string
  escort_mode?: string
  payment_status?: string
  quantity_unit?: string
  reservation_origin?: { id: number; can_open?: boolean } | null
  participants?: { id: number }[]
  my_participation_segments?: {
    id: number
    is_service_transfer: boolean
    completion_image_url?: string
    segment_report_available?: boolean
    segment_report?: { status: string } | null
  }[]
  team_progress?: { stage: string; submitted_count?: number; members: { id: number; submitted: boolean }[] } | null
  allowed_actions?: string[]
}
type Props = {
  role: Role
  order: Order
  Button: ComponentType<ComponentProps<"button"> & { variant?: "default" | "outline" | "ghost" }>
  onChanged: () => void
  onComplete?: () => void
}
type SeatRead = { seat: Seat; state?: SeatState; error?: string }

const hourlyUnits = ["小时", "时", "hour", "人·小时"]
const statusText = {
  AWAITING_CONFIRMATIONS: "等待双方确认",
  AWAITING_OTHER_PARTY: "等待另一方确认",
  READY: "双方已确认，待退差额",
  CONFIRMED: "三方时长已确认",
  APPLIED: "本席已提前完成",
  CLOSED: "本席确认已关闭",
}
const positiveInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0
const validTime = (value: unknown): boolean => typeof value === "string" && Number.isFinite(Date.parse(value))
const validConfirmation = (value: Confirmation | null) =>
  value === null || (positiveInteger(value?.id) && validTime(value.confirmed_at))
const knownUnit = (value: unknown): value is CoinUnitsPerCoin => value === 10 || value === 100
const hasRefund = (value: SeatState) =>
  value.state === "APPLIED" && knownUnit(value.coin_units_per_coin) && positiveInteger(value.refund_id) &&
  positiveInteger(value.refund_amount) && validTime(value.refunded_at)
const matchesSeat = (value: SeatState | null, order: number, seat: Seat["number"]) =>
  value?.order_id === order && value.seat_number === seat
const ownConfirmation = (value: SeatState, role: Role, segmentId?: number) =>
  role === "boss" ? value.boss_confirmation : value.segment_confirmations
    ? value.segment_confirmations.find(part => part.segment_id === segmentId)?.confirmation
    : value.provider_confirmation
const seatPath = (orderId: number, seat: Seat["number"]) =>
  `/orders/orders/${orderId}/early-completion/hours/seats/${seat}/`
const seatKey = (seat: Seat) => `${seat.number}:${seat.account_id}`
const inputClass = "min-h-11 w-full rounded-md border bg-background px-3 focus-visible:outline-2 focus-visible:outline-ring"
const buttonClass = "min-h-11 max-w-full whitespace-normal text-left"

function verifiedState(value: SeatState, orderId: number, seat: Seat["number"]): boolean {
  if (!matchesSeat(value, orderId, seat) || !Object.hasOwn(statusText, value.state) ||
      !validConfirmation(value.boss_confirmation)) return false
  if (Object.hasOwn(value, "segment_confirmations")) {
    const parts = value.segment_confirmations
    if (!Array.isArray(parts) || parts.length !== 2 ||
        parts.some(part => !positiveInteger(part?.segment_id) || !validConfirmation(part.confirmation)) ||
        parts[0]?.segment_id === parts[1]?.segment_id ||
        value.actual_seconds !== (value.boss_confirmation?.actual_seconds ?? null)) return false
    const signatures = [value.boss_confirmation, ...parts.map(part => part.confirmation)].filter(part => part !== null)
    if (signatures.some(signature => !positiveInteger(signature.actual_seconds)) ||
        new Set(signatures.map(signature => signature.id)).size !== signatures.length) return false
    if (value.state === "AWAITING_CONFIRMATIONS")
      return signatures.length === 0 && (value.coin_units_per_coin === null || knownUnit(value.coin_units_per_coin))
    if (!knownUnit(value.coin_units_per_coin)) return false
    if (value.state === "AWAITING_OTHER_PARTY") return signatures.length === 1 || signatures.length === 2
    return signatures.length === 3 && (value.state === "CONFIRMED" || hasRefund(value))
  }
  if (!knownUnit(value.coin_units_per_coin) || value.provider_confirmation === undefined ||
      !validConfirmation(value.provider_confirmation)) return false
  const confirmations = Number(!!value.boss_confirmation) + Number(!!value.provider_confirmation)
  if (value.state === "READY" || value.state === "APPLIED") {
    return confirmations === 2 && positiveInteger(value.actual_seconds) &&
      (value.state === "READY" ? positiveInteger(value.ready_refund_amount) : hasRefund(value))
  }
  if (value.state === "AWAITING_OTHER_PARTY") return confirmations === 1 && positiveInteger(value.actual_seconds)
  if (value.state === "CLOSED") return value.actual_seconds === null || positiveInteger(value.actual_seconds)
  return confirmations === 0 && value.actual_seconds === null
}

export function DualHourlyCompletion(props: Props) {
  const { order, role } = props
  const session = useSession(role)
  const accountId = Number(session.user?.id)
  const reservationId = order.reservation_origin?.id
  const segments = (order.my_participation_segments || []).map(segment => segment.id).join(",")
  if (!positiveInteger(accountId) || !positiveInteger(reservationId) || order.escort_mode !== "DOUBLE" ||
      (order.quantity_unit && order.quantity_unit !== "份" && !hourlyUnits.includes(order.quantity_unit)) ||
      (role === "provider" && !order.reservation_origin?.can_open && !segments) ||
      (order.status !== "IN_SERVICE" && !(order.status === "COMPLETED" &&
        (order.payment_status === "PARTIALLY_REFUNDED" || order.payment_status === "PAID")))) return null
  const scope = `${getStoreSlug()}:${role}:${accountId}:${session.revision}:${order.id}:${reservationId}:${segments}`
  return <ScopedDualHourlyCompletion key={scope} {...props} accountId={accountId} reservationId={reservationId} scope={scope} />
}

function ScopedDualHourlyCompletion({
  role, order, Button, onChanged, onComplete, accountId, reservationId, scope,
}: Props & { accountId: number; reservationId: number; scope: string }) {
  const api = createApiClient(role)
  const [guard] = useState(() => createViewScopeGuard(role, scope))
  const [selected, setSelected] = useState("")
  const [minutes, setMinutes] = useState("")
  const [seconds, setSeconds] = useState("")
  const [reviewRefund, setReviewRefund] = useState(false)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const sending = useRef(false)
  useEffect(() => {
    guard.activate()
    return () => guard.dispose()
  }, [guard])

  const read = useResource(async () => {
    const ownSegments = order.my_participation_segments || []
    const reservation = await api.get<{ id: number; order: number; status: string; seats: Seat[] }>(
      `/orders/reservations/${reservationId}/`,
    ).catch(cause => {
      if (role === "provider" && ownSegments.length && cause instanceof ApiError &&
          (cause.status === 404 || cause.code === 404)) return null
      throw cause
    })
    const seats: Seat[] = reservation?.seats ?? [
      { number: 1, account_id: 0, status: "", display_name: "" },
      { number: 2, account_id: 0, status: "", display_name: "" },
    ]
    const participants = order.participants || []
    if (reservation && (reservation.id !== reservationId || reservation.order !== order.id || reservation.status !== "CONVERTED" ||
        !Array.isArray(seats) || seats.length !== 2 || !seats.some(seat => seat.number === 1) ||
        !seats.some(seat => seat.number === 2) || seats[0]?.account_id === seats[1]?.account_id ||
        seats.some(seat => !positiveInteger(seat.account_id) ||
          seat.status !== "CONFIRMED"))) {
      throw new Error("双陪席位待核对，请刷新订单。")
    }
    const visible = role === "boss" || ownSegments.some(segment => segment.is_service_transfer)
      ? seats : seats.filter(seat => seat.account_id === accountId)
    const paths = visible.map(seat => seatPath(order.id, seat.number))
    const [current, pending] = await Promise.all([
      Promise.all(visible.map(async (seat): Promise<SeatRead> => {
        try {
          const state = await api.get<SeatState>(seatPath(order.id, seat.number))
          if (!verifiedState(state, order.id, seat.number)) throw new Error("席位回执待核对，请刷新。")
          if (state.segment_confirmations) {
            if (role === "provider" && ownSegments.filter(segment => state.segment_confirmations!
                .some(part => part.segment_id === segment.id)).length !== 1) return { seat }
          } else if (!reservation || participants.length !== 2 ||
              (order.status === "COMPLETED" && order.payment_status !== "PARTIALLY_REFUNDED") ||
              seats.some(entry => !participants.some(person => person.id === entry.account_id)) ||
              (role === "provider" && (seat.account_id !== accountId || !order.reservation_origin?.can_open))) return { seat }
          return { seat, state }
        } catch (cause) {
          if ((cause instanceof ApiError && (cause.status === 404 || cause.code === 404)) ||
              (role === "provider" && seat.account_id !== accountId)) return { seat }
          return { seat, error: cause instanceof Error ? cause.message : "席位状态暂不可用" }
        }
      })),
      listCoordinatedPendingFundRequests(role, path => paths.some(target => target === path || target + "refund/" === path)),
    ])
    return { seats, current, pending }
  }, [order.status, order.payment_status, order.team_progress?.submitted_count, order.reservation_origin?.can_open,
    (order.participants || []).map(person => person.id).join(","),
    (order.my_participation_segments || []).map(segment => segment.segment_report?.status || "").join(",")])

  const rows = read.data?.current || []
  const inProgress = rows.filter(row => row.state && row.state.state !== "CLOSED" &&
    (row.state.actual_seconds !== null || row.state.segment_confirmations?.some(part => part.confirmation)))
  const current = inProgress.length === 1 ? inProgress[0] :
    role === "provider" ? rows.find(row => row.state || row.error) : rows.find(row => seatKey(row.seat) === selected)
  const state = current?.state
  const path = current && seatPath(order.id, current.seat.number)
  const other = current && read.data?.seats.find(seat => seat.number !== current.seat.number)
  const transferred = !!state?.segment_confirmations
  const status = state && (transferred && state.state === "AWAITING_CONFIRMATIONS" ? "等待三方确认" :
    transferred && state.state === "AWAITING_OTHER_PARTY" ? "等待其余签认" : statusText[state.state])
  const ownSegment = role === "provider" && state?.segment_confirmations
    ? order.my_participation_segments?.find(segment => state.segment_confirmations!.some(part => part.segment_id === segment.id))
    : undefined
  const ownProgress = current && order.team_progress?.stage === "COMPLETION"
    ? order.team_progress.members.find(member => member.id === current.seat.account_id)
    : undefined
  const otherProgress = other && order.team_progress?.stage === "COMPLETION"
    ? order.team_progress.members.find(member => member.id === other.account_id)
    : undefined
  const otherStatus = order.status === "COMPLETED" ? "已完成服务" :
    otherProgress ? (otherProgress.submitted ? "已提交结单截图" : "服务中") : ""
  const pendingConfirmations = read.data?.pending.filter(item => item.path === path) || []
  const solePending = pendingConfirmations[0]
  const confirmPending = solePending && positiveInteger(solePending.payload.actual_seconds) &&
    Object.keys(solePending.payload).length === 1 ? solePending : undefined
  const refundPending = state && read.data?.pending.find(item => item.path === path + "refund/" &&
    Object.keys(item.payload).length === 0)
  const shownDuration = state && transferred && role === "provider"
    ? ownConfirmation(state, role, ownSegment?.id)?.actual_seconds ?? null : state?.actual_seconds ?? null
  const duration = shownDuration ?? (Number(minutes) * 60 + Number(seconds))
  const canConfirm = state && !ownConfirmation(state, role, ownSegment?.id) &&
    (state.state === "AWAITING_CONFIRMATIONS" || state.state === "AWAITING_OTHER_PARTY")
  const actionsBlocked = read.loading || busy || !!read.error || inProgress.length > 1 || pendingConfirmations.length > 1
  const transferQuoteVisible = transferred && state?.state === "CONFIRMED" && (role === "boss"
    ? state.can_apply_refund === false : ownSegment?.is_service_transfer === true && state.can_apply_refund === true)
  const readyAmount = state && knownUnit(state.coin_units_per_coin) && positiveInteger(state.ready_refund_amount) &&
    (state.state === "READY" || transferQuoteVisible)
    ? state.ready_refund_amount : null
  const canApply = readyAmount !== null && (transferred
    ? ownSegment?.is_service_transfer === true && state?.can_apply_refund === true : !!ownProgress?.submitted)
  const canRecoverRefund = state?.state === "APPLIED" ? (!transferred || !!ownSegment?.is_service_transfer) : canApply

  async function submit(action: "confirm" | "refund", original?: PendingFundRequest) {
    if (!current || !state || !path || actionsBlocked || sending.current) return
    const active = guard.capture()
    const endpoint = action === "confirm" ? path : path + "refund/"
    const actual = original?.payload.actual_seconds ?? duration
    if (action === "confirm" && !positiveInteger(actual)) return
    sending.current = true
    setBusy(true)
    setError("")
    try {
      const fresh = await read.reload()
      if (!active()) return
      const checked = fresh?.current.find(row => seatKey(row.seat) === seatKey(current.seat))?.state
      if (!checked || checked.segment_confirmations?.map(part => part.segment_id).join(",") !==
          state.segment_confirmations?.map(part => part.segment_id).join(","))
        throw new Error("席位状态已变化，请核对后继续。")
      if (action === "confirm") {
        const signed = ownConfirmation(checked, role, ownSegment?.id)
        const checkedSeconds = transferred ? signed?.actual_seconds : checked.actual_seconds
        if (checkedSeconds != null && checkedSeconds !== actual)
          throw new Error("本席实际时长已变化，请核对后继续。")
        if (!original && (signed || fresh?.pending.some(item => item.path === endpoint) ||
            !["AWAITING_CONFIRMATIONS", "AWAITING_OTHER_PARTY"].includes(checked.state)))
          throw new Error("本席确认状态已变化，请核对。")
      } else {
        const ready = canApply && (transferred
          ? checked.state === "CONFIRMED" && checked.can_apply_refund === true : checked.state === "READY") &&
          checked.actual_seconds === state.actual_seconds &&
          checked.ready_refund_amount === readyAmount &&
          checked.coin_units_per_coin === state.coin_units_per_coin
        if ((!original && fresh?.pending.some(item => item.path === endpoint)) ||
            (!ready && !(original && checked.state === "APPLIED")))
          throw new Error("本席退款状态已变化，请核对。")
      }
      const accepts = (result: SeatState) => {
        if (!matchesSeat(result, order.id, current.seat.number) ||
            (checked.coin_units_per_coin !== null && result.coin_units_per_coin !== checked.coin_units_per_coin))
          return false
        if (action === "refund") {
          return hasRefund(result) && (checked.state === "APPLIED"
            ? result.refund_id === checked.refund_id && result.refund_amount === checked.refund_amount && result.refunded_at === checked.refunded_at
            : result.refund_amount === checked.ready_refund_amount)
        }
        const signed = ownConfirmation(result, role, ownSegment?.id)
        return verifiedState(result, order.id, current.seat.number) && !!signed && (transferred
          ? signed.actual_seconds === actual && typeof signed.client_request_id === "string" &&
            (original ? signed.client_request_id === original.requestId : !!signed.client_request_id) &&
            ["AWAITING_OTHER_PARTY", "CONFIRMED"].includes(result.state)
          : result.actual_seconds === actual && ["AWAITING_OTHER_PARTY", "READY"].includes(result.state))
      }
      if (original) {
        await retryPendingFundRequest(role, original, accepts, { coordinateAcrossTabs: true })
      } else {
        const payload = action === "confirm" ? { actual_seconds: actual } : {}
        await fundRequest(role, endpoint, payload, { coordinateAcrossTabs: true, acceptsResult: accepts })
      }
      if (!active()) return
      setReviewRefund(false)
      onChanged()
    } catch (cause) {
      if (active() && action === "confirm" && transferred && cause instanceof ApiError &&
          cause.status === 409 && cause.code === 409 &&
          cause.errorCode === "EARLY_COMPLETION_DURATION_OUT_OF_RANGE") {
        const requestId = cause.data?.client_request_id
        if (typeof requestId === "string" && (!original || original.requestId === requestId)) {
          try {
            const pending = (await listCoordinatedPendingFundRequests(role, itemPath => itemPath === endpoint))
              .find(item => item.requestId === requestId && item.payload.actual_seconds === actual &&
                Object.keys(item.payload).length === 1)
            if (pending && active()) {
              await updateFundMarker(pending.key, id => {
                const mirror = localStorage.getItem(pending.key)
                if (!active() || id !== requestId || (mirror !== null && mirror !== requestId)) return { id, value: undefined }
                localStorage.removeItem(pending.key)
                return { id: null, value: undefined }
              })
            }
          } catch {
            // If cleanup cannot be verified, keep the coordinated request for retry.
          }
        }
      }
      if (active()) setError(cause instanceof Error ? cause.message : "结果待核对，请按原号重试。")
    } finally {
      if (active()) {
        await read.reload()
        if (active()) setBusy(false)
      }
      sending.current = false
    }
  }

  if (!read.loading && !read.error && !rows.some(row => row.state || row.error)) return null
  const available = rows.filter(row => row.state || row.error)
  return (
    <section aria-label="按席提前完成" className="space-y-3 rounded-[8px] border p-4 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">按席提前完成</h2>
        <Button type="button" className={buttonClass} variant="ghost" disabled={read.loading || busy}
          onClick={() => { setError(""); setReviewRefund(false); void read.reload(); onChanged() }}>刷新状态</Button>
      </div>
      {read.loading && <p role="status" className="text-muted-foreground">正在核对席位…</p>}
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {read.error && <p role="alert" className="text-destructive">提前完成待核对。{read.error.message}</p>}
      {!read.loading && !read.error && inProgress.length > 1 && <p role="alert">两席状态待核对，请联系客服。</p>}
      {!read.loading && !read.error && inProgress.length <= 1 && <>
        {role === "boss" && !inProgress.length && (
          <div className="flex flex-wrap gap-2" role="group" aria-label="选择提前完成的席位">
            {available.map(({ seat }) => (
              <Button key={seatKey(seat)} type="button" variant={current?.seat === seat ? "default" : "outline"}
                aria-pressed={current?.seat === seat} className={buttonClass} disabled={busy}
                onClick={() => { setSelected(seatKey(seat)); setMinutes(""); setSeconds(""); setError("") }}>
                {seat.number}号席 {seat.display_name}
              </Button>
            ))}
          </div>
        )}
        {current && <div className="space-y-3">
          <p><strong>{role === "provider" ? "本席" : "所选席位"} · {current.seat.number}号席
            {current.seat.display_name && (transferred ? ` · 原预约 ${current.seat.display_name}` : ` ${current.seat.display_name}`)}
          </strong></p>
          {other?.display_name && <p className="text-muted-foreground">
            另一席 · {other.number}号席 {other.display_name}{otherStatus && ` · ${otherStatus}`}
          </p>}
          {current.error && <>
            <p role="status">本席提前完成待核对。{current.error}</p>
            {role === "provider" && ownProgress && !ownProgress.submitted && order.allowed_actions?.includes("COMPLETE") &&
              <p>本席服务中，可按原订单提交结单截图。</p>}
          </>}
          {state && <>
            <p role="status">{status}</p>
            {state.state !== "CLOSED" && <p className="text-muted-foreground">
              老板{state.boss_confirmation ? "已确认" : "待确认"}
              {state.segment_confirmations
                ? state.segment_confirmations.map((part, index) => <span key={part.segment_id}>
                  {" · "}{part.segment_id === ownSegment?.id ? "本人" : index === 0 ? "原陪玩" : "接替陪玩"}
                  {part.confirmation ? "已确认" : "待确认"}
                </span>)
                : ` · 本席陪玩${state.provider_confirmation ? "已确认" : "待确认"}`}
            </p>}
            {shownDuration !== null && <p>{transferred
              ? role === "boss" ? "本席合计" : "本人服务"
              : "实际服务"} {Math.floor(shownDuration / 60)} 分 {shownDuration % 60} 秒</p>}
            {canConfirm && !pendingConfirmations.length && (
              <form className="space-y-3" onSubmit={event => { event.preventDefault(); void submit("confirm") }}>
                {shownDuration === null && <div className="grid grid-cols-2 gap-3">
                  <label className="space-y-1"><span>{transferred
                    ? role === "boss" ? "本席合计分钟" : "本人服务分钟"
                    : "实际服务分钟"}</span>
                    <input type="number" inputMode="numeric" min={0} step={1} required className={inputClass}
                      value={minutes} onChange={event => setMinutes(event.target.value)} />
                  </label>
                  <label className="space-y-1"><span>秒（选填）</span>
                    <input type="number" inputMode="numeric" min={0} max={59} step={1} className={inputClass}
                      value={seconds} onChange={event => setSeconds(event.target.value)} />
                  </label>
                </div>}
                <Button type="submit" className={buttonClass} disabled={actionsBlocked || !positiveInteger(duration)}>
                  {transferred ? role === "boss" ? "确认本席合计时长" : "确认本人履约时长" : "确认本席实际时长"}
                </Button>
              </form>
            )}
            {confirmPending && shownDuration === null && <p>
              原请求时长 {Math.floor(Number(confirmPending.payload.actual_seconds) / 60)} 分 {Number(confirmPending.payload.actual_seconds) % 60} 秒
            </p>}
            {confirmPending && <Button type="button" variant="outline" className={buttonClass} disabled={actionsBlocked}
              onClick={() => void submit("confirm", confirmPending)}>按原号核对确认</Button>}
            {!!pendingConfirmations.length && !confirmPending &&
              <p role="status">原确认请求待核对，请刷新或联系客服。</p>}
            {readyAmount !== null && knownUnit(state.coin_units_per_coin) &&
              <p>待退差额 {formatPilotCoin(readyAmount, state.coin_units_per_coin)} {coinUnit()}</p>}
            {state.state === "CONFIRMED" && readyAmount === null && (role === "boss" || ownSegment?.is_service_transfer) &&
              <p role="status">{ownSegment?.segment_report?.status === "PENDING" && "本人报单待审核。"}退款条件待核对。</p>}
            {transferred && ownSegment?.is_service_transfer && state.state !== "APPLIED" &&
              !ownSegment.completion_image_url && onComplete && order.allowed_actions?.includes("COMPLETE") && (
                <Button type="button" className={buttonClass} disabled={actionsBlocked} onClick={onComplete}>提交本人结单截图</Button>
              )}
            {transferred && ownSegment?.is_service_transfer && ownSegment.segment_report_available && state.state !== "APPLIED" &&
              <Button type="button" variant="outline" className={buttonClass} disabled={actionsBlocked}
                onClick={() => {
                  const report = document.getElementById(`hourly-report-${order.id}-${ownSegment.id}`)
                  report?.focus()
                }}>查看本人履约报单</Button>}
            {state.state === "READY" && role === "provider" && !ownProgress?.submitted &&
              <p>请先提交本席结单截图，再办理实退。</p>}
            {state.state === "READY" && role === "provider" && !ownProgress?.submitted &&
              onComplete && order.allowed_actions?.includes("COMPLETE") && (
                <Button type="button" className={buttonClass} disabled={actionsBlocked} onClick={onComplete}>提交本席结单截图</Button>
              )}
            {role === "provider" && canApply && !refundPending &&
              (reviewRefund ? <div className="space-y-2" role="group" aria-label="核对本席退款">
                <p>将本席差额退回老板原付款钱包。另一席按原订单继续。</p>
                <div className="flex flex-wrap gap-2">
                  <Button type="button" className={buttonClass} disabled={actionsBlocked} onClick={() => void submit("refund")}>确认退回原付款</Button>
                  <Button type="button" className={buttonClass} variant="outline" onClick={() => setReviewRefund(false)}>取消</Button>
                </div>
              </div> : <Button type="button" className={buttonClass} disabled={actionsBlocked} onClick={() => setReviewRefund(true)}>办理本席退款</Button>)}
            {role === "provider" && refundPending && canRecoverRefund &&
              <Button type="button" variant="outline" className={buttonClass} disabled={actionsBlocked}
                onClick={() => void submit("refund", refundPending)}>按原号核对退款</Button>}
            {role === "provider" && refundPending && !canRecoverRefund &&
              <p role="status">原退款请求待核对，请刷新状态。</p>}
            {state.state === "APPLIED" && knownUnit(state.coin_units_per_coin) && <p>
              已退回老板原付款钱包 {formatPilotCoin(state.refund_amount, state.coin_units_per_coin)} {coinUnit()}
              <span className="block text-muted-foreground">退款 #{state.refund_id} · {formatDateTime(state.refunded_at)}</span>
            </p>}
          </>}
        </div>}
      </>}
    </section>
  )
}
