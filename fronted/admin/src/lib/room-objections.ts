export const OBJECTION_TEXT_MAX_LENGTH = 1000
export const OBJECTION_REQUEST_ID_MAX_LENGTH = 64

export interface RoomObjection {
  id: number
  order_id: number
  reason: string
  status: string
  created_at: string
  resolved_at: string | null
  resolution: string | null
  confirmation_ready: boolean | null
  remaining_microseconds: number | null
  resolution_proposal_id: number | null
}

export type ResolvePayload =
  | { resolution: string; client_request_id: string }
  | { resolution: string; client_request_id: string; confirmation_ready: boolean }

export interface ResolvePayloadInput {
  remainingMicroseconds: number | null
  resolution: string
  clientRequestId: string
  confirmationReady?: boolean | null
}

function cleanText(value: string, field: string): string {
  const trimmed = value.trim()
  if (!trimmed) throw new Error(`请填写${field}`)
  if (trimmed.length > OBJECTION_TEXT_MAX_LENGTH)
    throw new Error(`${field}最多 ${OBJECTION_TEXT_MAX_LENGTH} 字`)
  return trimmed
}

function cleanRequestId(value: string): string {
  const trimmed = value.trim()
  if (!trimmed || trimmed.length > OBJECTION_REQUEST_ID_MAX_LENGTH)
    throw new Error("请求编号无效，请刷新后重试")
  return trimmed
}

export function buildResolvePayload(input: ResolvePayloadInput): ResolvePayload {
  const resolution = cleanText(input.resolution, "处理结果")
  const client_request_id = cleanRequestId(input.clientRequestId)
  if (input.remainingMicroseconds === null) return { resolution, client_request_id }
  if (
    typeof input.remainingMicroseconds !== "number" ||
    !Number.isFinite(input.remainingMicroseconds) ||
    input.remainingMicroseconds < 0
  )
    throw new Error("剩余确认计时无效，请刷新后重试")
  if (typeof input.confirmationReady !== "boolean")
    throw new Error("请确认房间是否仍满足结单条件")
  return { resolution, client_request_id, confirmation_ready: input.confirmationReady }
}

export function objectionStatusLabel(status: string): string {
  if (status === "OPEN") return "处理中"
  if (status === "RESOLVED") return "已处理"
  return status || "未知状态"
}

export function formatRemainingDuration(microseconds: number): string {
  if (!Number.isFinite(microseconds) || microseconds <= 0) return "0 秒（已到时）"
  if (microseconds < 1_000_000) return "不足 1 秒"
  const totalSeconds = Math.floor(microseconds / 1_000_000)
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  if (minutes === 0) return `${seconds} 秒`
  if (seconds === 0) return `${minutes} 分钟`
  return `${minutes} 分 ${seconds} 秒`
}

function remainingPhrase(microseconds: number): string {
  if (!Number.isFinite(microseconds) || microseconds <= 0) return "剩余时间已到时"
  if (microseconds < 1_000_000) return "剩余不足 1 秒"
  return `剩余约 ${formatRemainingDuration(microseconds)}`
}

export function objectionTimerLabel(remainingMicroseconds: number | null): string {
  if (remainingMicroseconds === null) return "未关联进行中的确认计时"
  if (!Number.isFinite(remainingMicroseconds) || remainingMicroseconds <= 0)
    return "已暂停确认计时 · 已到时（剩余 0 秒）"
  if (remainingMicroseconds < 1_000_000) return "已暂停确认计时 · 剩余不足 1 秒"
  return `已暂停确认计时 · 剩余约 ${formatRemainingDuration(remainingMicroseconds)}`
}

export function objectionConfirmationNote(input: {
  status: string
  remainingMicroseconds: number | null
  confirmationReady: boolean | null
}): string {
  if (input.status === "OPEN") {
    if (input.remainingMicroseconds === null) return ""
    return `结单确认已暂停（${remainingPhrase(input.remainingMicroseconds)}）`
  }
  if (input.status !== "RESOLVED") return ""
  if (input.confirmationReady === true)
    return input.remainingMicroseconds === null
      ? "已恢复剩余确认计时"
      : `已恢复剩余确认计时（${remainingPhrase(input.remainingMicroseconds)}）`
  if (input.confirmationReady === false)
    return "原确认计时已失效，需陪玩重新提交结单申请核实"
  return ""
}
