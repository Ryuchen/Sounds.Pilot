import { HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import type { Row } from "@/components/business"
import { pendingReviews, storeReviewKey } from "@/lib/reviews"

export type OrderOperation = {
  kind: string
  row?: Row
}

const PRIMARY_OR_ROUTE_FILTER_KEYS = new Set([
  "keyword",
  "order_status",
  "status",
  "queue",
  "actionable_staff",
  "detail",
  "dispatch",
  "page",
  "page_size",
])

export function isQueueLockedStatus(queue: unknown): boolean {
  return queue === "paid_pending" || queue === "unpaid_pending"
}

export function orderQuery(input: Row): Row {
  const query = { ...input }
  if (query.order_status) query.status = query.order_status
  if (query.find_order) query.order_no_exact = query.find_order
  if (query.aftersale_status === "OPEN") query.aftersale_open = "1"
  if (query.queue === "paid_pending") {
    Object.assign(query, { status: "PENDING", payment_status: "PAID" })
  }
  if (query.queue === "unpaid_pending") {
    Object.assign(query, { status: "PENDING", payment_status: "UNPAID" })
  }
  if (query.queue === "staff_dispatch") query.actionable_staff = "1"
  delete query.order_status
  delete query.find_order
  delete query.aftersale_status
  delete query.queue
  delete query.detail
  delete query.dispatch
  return query
}

export function countActiveOrderFilters(draft: Row): number {
  return Object.entries(draft).filter(
    ([key, value]) =>
      !PRIMARY_OR_ROUTE_FILTER_KEYS.has(key) &&
      value != null &&
      value !== "" &&
      value !== false,
  ).length
}

export function orderCancellationPath(orderId: number): string {
  return `/admin/orders/${orderId}/cancel/`
}

export function pendingOrderCancellation(orderId: number): Row | null {
  const pending = pendingReviews().find(
    (item) => item.key === storeReviewKey(orderCancellationPath(orderId)),
  )
  const payload = pending?.originalPayload
  return typeof payload?.reason === "string" && payload.client_request_id === pending?.requestId
    ? payload
    : null
}

export function transferPath(orderId: number): string {
  return `/admin/orders/${orderId}/transfer/`
}

export function pendingTransfer(orderId: number): Row | null {
  const pending = pendingReviews().find(
    (item) => item.key === storeReviewKey(transferPath(orderId)),
  )
  const payload = pending?.originalPayload
  return payload &&
    ((payload.prestart_handoff === true && payload.coin_units_per_coin === HUNDREDTH_COIN_UNIT) ||
      payload.penalty_coin_units_per_coin === HUNDREDTH_COIN_UNIT) &&
    payload.client_request_id === pending?.requestId
    ? payload
    : null
}

export function isUnknownNetworkOrServerError(error: unknown): boolean {
  const status = (error as { status?: number } | null | undefined)?.status
  return !status || status >= 500
}

export function responsibleStaffId(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
    ? value
    : null
}

export function responsibleStaffNo(value: unknown): string {
  const id = responsibleStaffId(value)
  return id === null ? "" : `客服编号 ${id}`
}

export function supportContactName(
  snapshot: unknown,
  supportContact: unknown,
): string {
  if (typeof snapshot === "string" && snapshot.trim() !== "") return snapshot
  if (
    typeof supportContact === "object" &&
    supportContact !== null &&
    "name" in supportContact
  ) {
    const name = supportContact.name
    if (typeof name === "string" && name.trim() !== "") return name
  }
  return ""
}
