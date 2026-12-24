import { COIN_UNIT, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/shared"

export const staffAuditionsPath = "/admin/staff-auditions/"

export type StaffAuditionStatus = "REQUESTED" | "OPEN" | "CONFIRMED" | "EXECUTED" | "CANCELLED" | "EXPIRED"

export interface StaffAuditionRow {
  id: number
  status: StaffAuditionStatus
  group_id: number | null
  session_id: number
  service: { name: string; fulfillment_provider_count: number }
  expires_at: string
  order_id: number | null
}

export interface StaffAuditionDetail extends StaffAuditionRow {
  boss_id: number
  details: { game_rounds: number; remark?: string }
  candidates: Array<{
    id: number
    ready: boolean
    withdrawn: boolean
    members: Array<{ account_id: number; nickname: string }>
  }>
  confirmation: {
    id: number
    candidate_id: number
    confirmed_at: string
    quote: {
      amount: number
      coin_units_per_coin?: CoinUnitsPerCoin
      payment_method: "WALLET"
    } | null
  } | null
  execution_request_id?: string | null
}

export interface StaffAuditionReview {
  confirmationId: number
  candidateId: number
  amount: number
  units: CoinUnitsPerCoin
}

export interface StaffAuditionReceipt {
  id: number
  status: "EXECUTED"
  order_id: number
  payment?: { amount: number; coin_units_per_coin: CoinUnitsPerCoin; transaction_id: number }
}

export interface StaffAuditionExecutionRequestInput {
  requestId: string
  payload: Record<string, unknown>
}

export interface StaffAuditionExecutionRequest {
  requestId: string
  confirmationId: number
}

const positiveId = (id: number) => Number.isSafeInteger(id) && id > 0
const expiringStatuses: readonly StaffAuditionStatus[] = ["REQUESTED", "OPEN", "CONFIRMED"]

export function isStaffAuditionExpired(row: Pick<StaffAuditionRow, "status" | "expires_at">, now = Date.now()) {
  if (!expiringStatuses.includes(row.status)) return false
  const deadline = Date.parse(row.expires_at)
  return Number.isFinite(deadline) && now >= deadline
}

export function canOperateStaffAudition(
  detail: Pick<StaffAuditionDetail, "group_id" | "execution_request_id">,
  chat: { can_read: boolean; claimed_by: number | null },
  staffId: number | string,
) {
  if (!chat.can_read || chat.claimed_by === null || String(chat.claimed_by) !== String(staffId)) return false
  return detail.group_id === null || Object.hasOwn(detail, "execution_request_id")
}

function pendingConfirmationId(payload: Record<string, unknown>) {
  if (Object.keys(payload).length !== 1 || !Object.hasOwn(payload, "confirmation_id")) return null
  const value = payload.confirmation_id
  return typeof value === "number" && positiveId(value) ? value : null
}

export function parseStaffAuditionExecutionRequests(
  pending: ReadonlyArray<StaffAuditionExecutionRequestInput>,
): StaffAuditionExecutionRequest[] {
  const requests: StaffAuditionExecutionRequest[] = []
  for (const item of pending) {
    if (!item.requestId) continue
    const confirmationId = pendingConfirmationId(item.payload)
    if (confirmationId !== null) requests.push({ requestId: item.requestId, confirmationId })
  }
  return requests
}

export function staffAuditionPendingExecution<T extends StaffAuditionExecutionRequestInput>(
  pending: ReadonlyArray<T>,
  review: StaffAuditionReview | null,
  status: StaffAuditionStatus | null | undefined,
  executionRequestId?: string | null,
): { request: T; requestId: string; replayable: boolean } | null {
  if (!review || !status) return null
  const request = pending.find(item =>
    item.requestId.length > 0 && pendingConfirmationId(item.payload) === review.confirmationId)
  if (!request) return null
  if (status === "CONFIRMED") return { request, requestId: request.requestId, replayable: true }
  if (status === "EXECUTED") {
    return { request, requestId: request.requestId, replayable: executionRequestId === request.requestId }
  }
  return { request, requestId: request.requestId, replayable: false }
}

export function parseStaffAuditionGroup(groupName: string, memberInput: string) {
  const name = groupName.trim()
  if (!name || name.length > 80) throw new Error("组名须为 1–80 个字符。")
  const parts = memberInput.split(/[\s,，、]+/).filter(Boolean)
  if (!parts.length || parts.some(part => !/^\d+$/.test(part) || !positiveId(Number(part)))) {
    throw new Error("成员账号 ID 须为正整数。")
  }
  const member_ids = [...new Set(parts.map(Number))]
  if (member_ids.length > 50) throw new Error("派单组最多登记 50 名成员。")
  return { name, member_ids }
}

export function reviewStaffAudition(confirmation: StaffAuditionDetail["confirmation"]): StaffAuditionReview | null {
  const quote = confirmation?.quote
  if (!confirmation || !quote || quote.payment_method !== "WALLET") return null
  const units = quote.coin_units_per_coin === undefined ? COIN_UNIT : quote.coin_units_per_coin
  if ((units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) || !Number.isSafeInteger(quote.amount) || quote.amount < 0 ||
      !positiveId(confirmation.id) || !positiveId(confirmation.candidate_id)) return null
  return { confirmationId: confirmation.id, candidateId: confirmation.candidate_id, amount: quote.amount, units }
}

export function sameStaffAuditionReview(reviewed: StaffAuditionReview, current: StaffAuditionReview | null) {
  return current?.confirmationId === reviewed.confirmationId && current.candidateId === reviewed.candidateId &&
    current.amount === reviewed.amount && current.units === reviewed.units
}

export function matchesStaffAuditionReceipt(
  result: StaffAuditionReceipt | null, auditionId: number, orderId: number | null, review: StaffAuditionReview,
) {
  if (result?.id !== auditionId || result.status !== "EXECUTED" || !positiveId(result.order_id) ||
      (orderId !== null && result.order_id !== orderId)) return false
  const payment = result.payment
  if (payment === undefined) return review.units === COIN_UNIT
  return !!payment && payment.amount === review.amount && payment.coin_units_per_coin === review.units &&
    positiveId(payment.transaction_id)
}
