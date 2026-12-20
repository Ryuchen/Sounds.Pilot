import { parseRmbFen } from "@pilot/money"

export type RechargeAttempt = { client_request_id: string; amount_fen: number; id?: number }
export type RechargeStatus = "PAYABLE" | "PENDING" | "UNSUBMITTED" | "UNPAID" | "RETRYABLE"
  | "AWAITING_STAFF" | "POSTED" | "REFUNDED" | "CLOSED"
export type WeChatPayment = Record<"appId" | "timeStamp" | "nonceStr" | "package" | "signType" | "paySign", string>
export type RechargeReply = { id: number; amount_fen: number; status: RechargeStatus; payment: WeChatPayment | null }

const maxFen = 2_147_483_647
const validFen = (value: number) => Number.isSafeInteger(value) && value > 0 && value <= maxFen
const validId = (value: number) => Number.isSafeInteger(value) && value > 0

export function rechargeFen(text: string) {
  const fen = parseRmbFen(text)
  return validFen(fen) ? fen : 0
}

export function encodeRechargeMarker(attempt: RechargeAttempt) {
  return `${attempt.client_request_id}:${attempt.amount_fen}:${attempt.id?.toString(36) ?? ""}`
}

export function decodeRechargeMarker(value: string): RechargeAttempt {
  const match = /^(wx-[a-f0-9-]{36}):([1-9]\d{0,9}):([1-9a-z][0-9a-z]{0,10})?$/.exec(value)
  const requestId = match?.[1]
  const amountFen = match?.[2]
  const id = match?.[3] ? Number.parseInt(match[3], 36) : undefined
  if (!requestId || !amountFen || !validFen(Number(amountFen)) || (id !== undefined && !validId(id))) {
    throw new Error("本机充值记录待核对，请联系充值客服")
  }
  return { client_request_id: requestId, amount_fen: Number(amountFen), id }
}

export function acceptRecharge(original: RechargeAttempt, reply: Pick<RechargeReply, "id" | "amount_fen">) {
  if (!validId(reply.id) || reply.amount_fen !== original.amount_fen || (original.id && original.id !== reply.id)) {
    throw new Error("原充值编号或金额待核对，请联系充值客服")
  }
  return { ...original, id: reply.id }
}

export const resumeCheckout = (status: RechargeStatus | undefined) =>
  status === "UNSUBMITTED" || status === "UNPAID" || status === "RETRYABLE"

export const terminalRecharge = (status: RechargeStatus) =>
  status === "POSTED" || status === "REFUNDED" || status === "CLOSED"

export function armCashier(marker: string | null, nonce: string, reviewed?: string) {
  const allowed = marker !== "final" && (!marker || marker.startsWith("ready:") || marker === reviewed)
  return { id: allowed ? `ready:${nonce}` : marker, value: allowed }
}

export function reserveCashier(marker: string | null, nonce: string) {
  const allowed = marker === `ready:${nonce}`
  return { id: allowed ? `open:${nonce}` : marker, value: allowed }
}

export function returnCashier(marker: string | null, nonce: string) {
  return { id: marker === `open:${nonce}` ? `returned:${nonce}` : marker, value: null }
}
