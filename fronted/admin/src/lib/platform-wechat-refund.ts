import { hasControlCharacter } from "./control-characters.ts"
export type RefundStatus = "READY" | "PENDING" | "PROCESSING" | "ABNORMAL" | "CLOSED" | "SUCCESS" | "SUPERSEDED"
export type RefundProgress = {
  receipt_id: number; amount_fen: number; merchant_refund_no: string | null; status: RefundStatus; refunded_at?: string
}
export type RefundDraft = { amount_fen: number; previous: string | null; client_request_id: string; reason: string }

export function refundReason(value: string) {
  const reason = value.trim()
  return hasControlCharacter(reason) || new TextEncoder().encode(reason).length > 80 ? "" : reason
}

export function matchingRefundDraft(encoded: string | null, progress: RefundProgress): RefundDraft | null {
  if (!encoded || (progress.status !== "READY" && progress.status !== "CLOSED")) return null
  const draft: RefundDraft | null = JSON.parse(encoded)
  if (!draft || draft.amount_fen !== progress.amount_fen || draft.previous !== progress.merchant_refund_no
      || typeof draft.client_request_id !== "string" || !/^[a-zA-Z0-9_.:-]{1,64}$/.test(draft.client_request_id)
      || typeof draft.reason !== "string" || !refundReason(draft.reason) || refundReason(draft.reason) !== draft.reason) return null
  return draft
}

export function checkedRefundProgress(original: Pick<RefundProgress, "receipt_id" | "amount_fen">,
    reply: RefundProgress, expectedNumber?: string) {
  if (reply.receipt_id !== original.receipt_id || reply.amount_fen !== original.amount_fen
      || !Number.isSafeInteger(reply.amount_fen) || reply.amount_fen <= 0
      || (expectedNumber && expectedNumber !== reply.merchant_refund_no)
      || (reply.status === "SUCCESS" && (!reply.refunded_at || !Number.isFinite(Date.parse(reply.refunded_at)) || !reply.merchant_refund_no))) {
    throw new Error("原收款、退款号或全额退款凭证待核对")
  }
  return reply
}
