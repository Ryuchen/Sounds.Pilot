import {
  ApiError,
  orderBusinessDetails,
  orderStatusText,
  providerOrderActions,
  type ReservationRequestSnapshot,
} from "@pilot/shared"
import { resolveTransferStartTarget } from "./order-action-recovery"
import type {
  Application,
  Order,
  OrderActionState,
  ParticipationSegment,
} from "./order-types"

export const SEGMENT_REPORT_STATUS: Record<string, string> = {
  DRAFT: "待提交",
  PENDING: "待审核",
  APPROVED: "审核通过",
  REJECTED: "已驳回",
  WITHDRAWN: "已撤回",
}

export const ORDER_TABS = [
  { id: "pending", label: "抢单池" },
  { id: "grabbed", label: orderStatusText("GRABBED", "provider") },
  { id: "in_progress", label: orderStatusText("IN_SERVICE", "provider") },
  { id: "completed", label: orderStatusText("COMPLETED", "provider") },
  { id: "cancelled", label: orderStatusText("CANCELLED", "provider") },
] as const

export const ORDER_TAB_IDS = new Set<string>(ORDER_TABS.map((item) => item.id))

export function resolveOrderTab(value: string): string {
  return ORDER_TAB_IDS.has(value) ? value : "grabbed"
}

export function formatApplicationMembers(row: Application): string {
  return row.members
    .map((member) =>
      typeof member === "string"
        ? member
        : `${member.nickname} · ${member.level}`,
    )
    .join(" + ")
}

const applicationTerminalLabels: Record<string, string> = {
  SELECTED: "曾被选中",
  NOT_SELECTED: "未被选中",
  WITHDRAWN: "已撤回",
}

export function getApplicationStatusLabel(row: Application): string {
  if (row.status !== "PENDING") {
    return applicationTerminalLabels[row.status] || row.status
  }
  if (row.registration_ended) return "报名已结束"
  if (row.members.length > 1 && !row.partner_confirmed) {
    return row.is_partner ? "等待你确认" : "等待队友确认"
  }
  return "等待老板选择"
}

export function filterPendingPoolOrders(orders: Order[], search: string): Order[] {
  const needle = search.trim().toLocaleLowerCase()
  if (!needle) return orders
  return orders.filter((order) =>
    [
      order.order_no,
      order.service_name_snapshot,
      order.service?.name,
      order.service?.game_category_name,
      order.customer?.nickname,
    ]
      .join(" ")
      .toLocaleLowerCase()
      .includes(needle),
  )
}

export function getOrderVisibleNumber(
  order: Pick<Order, "entity_no" | "order_no">,
): string {
  return order.entity_no || order.order_no
}

export function buildOrderListRequest({
  focus,
  activeTab,
  page,
  query,
}: {
  focus: string | null
  activeTab: string
  page: number
  query: string
}): { kind: "focus" | "pool" | "page"; path: string } {
  if (focus && /^[1-9]\d*$/.test(focus)) {
    return { kind: "focus", path: `/orders/orders/${focus}/` }
  }
  if (activeTab === "pending") {
    return { kind: "pool", path: "/orders/orders/?status=pending&role=provider" }
  }
  return {
    kind: "page",
    path: `/orders/orders/?status=${activeTab}&role=provider&page=${page}&page_size=20&q=${encodeURIComponent(query)}`,
  }
}

export function canPerformOrderAction(order: Order, key: string): boolean {
  return providerOrderActions(order).includes(key)
}

export function isGameAccountVisible(
  order: Order,
  userId: string | number | undefined,
): boolean {
  return orderBusinessDetails(order, "provider", userId).showGameAccount
}

export function isOrderReportRelevant(
  order: Order,
  userId: string | number | undefined,
): boolean {
  return (
    ["GRABBED", "IN_SERVICE", "COMPLETED", "CANCELLED"].includes(
      order.status,
    ) &&
    order.my_assignment_departure !== "REJECTED" &&
    !order.is_gift_snapshot &&
    !order.source_order &&
    (Boolean(order.report_entry?.available) ||
      order.my_assignment_released != null ||
      Boolean(order.can_operate) ||
      Boolean(
        order.participants?.some(
          (row) => String(row.id) === String(userId),
        ),
      ))
  )
}

export function getOrderReportRecordDestination(
  order: Order,
  userId: string | number | undefined,
): string {
  if (
    order.status !== "COMPLETED" ||
    (order.payment_status !== "PARTIALLY_REFUNDED" &&
      order.payment_status !== "REFUNDED") ||
    order.report_entry?.available !== false ||
    !Number.isSafeInteger(order.id) ||
    order.id <= 0 ||
    !isOrderReportRelevant(order, userId)
  )
    return ""
  return `/reports?order=${order.id}`
}

export function getOrderDepartureNotice(order: Order): string | null {
  if (!order.my_assignment_released) return null
  const departureText =
    order.my_assignment_departure === "REJECTED"
      ? "本人已拒单"
      : order.my_assignment_departure === "TRANSFERRED"
        ? "本人已转出本单"
        : "本人已退出本单"
  const settlementText = order.my_assignment_settled
    ? " · 个人份额已结算，以钱包为准"
    : " · 个人收益以钱包流水为准"
  return `${departureText}${settlementText}`
}

export function isGrabTeamRequired(
  action: OrderActionState | null,
): boolean {
  return Boolean(
    action?.kind === "grab" &&
      action.order.requires_boss_selection &&
      action.order.required_team_size === 2,
  )
}

export function findPendingTransferSegment(
  order: Order,
): ParticipationSegment {
  const segments = (order.my_participation_segments || []).filter(
    (row) => row.is_service_transfer && !row.started_at && !row.released_at,
  )
  if (segments.length !== 1 || !segments[0]) {
    throw new Error("转入记录已变化，请刷新订单。")
  }
  return segments[0]
}

export function isOrderActionConfirmDisabled({
  action,
  teammateLoading,
  recordingBusy,
  recording,
  partner,
  file,
}: {
  action: OrderActionState | null
  teammateLoading: boolean
  recordingBusy: boolean
  recording: number | null
  partner: string
  file: File | null
}): boolean {
  if (teammateLoading || recordingBusy) return true
  if (
    action?.order.audition_recordings_required &&
    ["grab", "confirm_team"].includes(action.kind) &&
    !recording
  ) {
    return true
  }
  if (isGrabTeamRequired(action) && !partner) return true
  if (
    ["start", "transfer_start", "complete"].includes(action?.kind || "") &&
    !file
  ) {
    return true
  }
  return false
}

export type OrderActionCopy = {
  label: string
  title: string
  description: string
  confirmVariant: "default" | "destructive"
}

export function getOrderActionCopy(
  action: OrderActionState | null,
): OrderActionCopy {
  if (!action) {
    return {
      label: "确认撤回",
      title: "撤回报名",
      description: "请核对订单及本次操作内容。",
      confirmVariant: "default",
    }
  }
  switch (action.kind) {
    case "grab":
      return action.order.requires_boss_selection
        ? {
            label: "提交报名",
            title: "报名抢单",
            description: "组队确认且老板选定后才正式接单。",
            confirmVariant: "default",
          }
        : {
            label: "确认接单",
            title: "确认接单",
            description: "确认接单后请按要求提交入队凭证。",
            confirmVariant: "default",
          }
    case "transfer_start":
      return {
        label: "确认入队",
        title: "确认转入入队",
        description: "请上传本次转入后的入队截图，确认本人开始履约。",
        confirmVariant: "default",
      }
    case "start":
      return {
        label: "确认开始",
        title: "开始服务",
        description: "请核对订单及本次操作内容。",
        confirmVariant: "default",
      }
    case "complete":
      return {
        label: "确认完成",
        title: "完成订单",
        description: "请核对订单及本次操作内容。",
        confirmVariant: "default",
      }
    case "confirm_team":
      return {
        label: "确认组队",
        title: "确认组队",
        description: "请核对订单及本次操作内容。",
        confirmVariant: "default",
      }
    case "withdraw":
      return {
        label: "确认撤回",
        title: "撤回报名",
        description: "请核对订单及本次操作内容。",
        confirmVariant: "destructive",
      }
  }
}

export function isReservationRequestBlocked(
  requestValue: ReservationRequestSnapshot,
): boolean {
  const pendingRequest = requestValue.intent
  return Boolean(
    requestValue.error || pendingRequest?.review || pendingRequest?.blocked,
  )
}

export async function executeProviderOrderAction({
  action,
  needsTeam,
  recording,
  partner,
  file,
  post,
}: {
  action: OrderActionState
  needsTeam: boolean
  recording: number | null
  partner: string
  file: File | null
  post: (path: string, init: { method: "POST"; data: unknown }) => Promise<unknown>
}): Promise<string> {
  const { order, kind } = action
  const requireImage = (label: string): File => {
    if (!file) throw new ApiError(`请选择${label}后重试。`, 400)
    return file
  }
  if (kind === "grab") {
    await post(`/orders/orders/${order.id}/grab/`, {
      method: "POST",
      data: {
        team_size: needsTeam ? 2 : 1,
        ...(order.audition_recordings_required
          ? { recording_id: recording }
          : {}),
        ...(needsTeam ? { partner_id: Number(partner) } : {}),
        client_request_id: action.requestId,
      },
    })
    return order.requires_boss_selection
      ? "报名已提交，请关注老板选择与队友确认。"
      : "接单请求已处理，请核对最新订单状态。"
  }
  if (kind === "confirm_team" || kind === "withdraw") {
    await post(
      `/orders/orders/${order.id}/applications/${action.application?.id}/action/`,
      {
        method: "POST",
        data: {
          action: kind === "confirm_team" ? "CONFIRM_TEAM" : "WITHDRAW",
          ...(kind === "confirm_team" && order.audition_recordings_required
            ? { recording_id: recording }
            : {}),
        },
      },
    )
    return kind === "confirm_team" ? "组队已确认" : "已撤回报名"
  }
  if (kind === "transfer_start") {
    const target = resolveTransferStartTarget(order)
    const image = requireImage("本次入队截图")
    const form = new FormData()
    if (target.kind === "segment")
      form.append("segment_id", String(target.segmentId))
    else form.append("work_stint_id", String(target.workStintId))
    form.append("entry_image", image)
    form.append("client_request_id", action.requestId)
    await post(`/orders/orders/${order.id}/participation-start/`, {
      method: "POST",
      data: form,
    })
    return "本次入队已记录。"
  }
  const image = requireImage(kind === "start" ? "入队截图" : "结单截图")
  const form = new FormData()
  form.append(kind === "start" ? "entry_image" : "completion_image", image)
  form.append("client_request_id", action.requestId)
  await post(
    `/orders/orders/${order.id}/${kind === "start" ? "start-service" : "complete"}/`,
    { method: "POST", data: form },
  )
  return "截图已提交，请核对双方进度和订单状态。"
}
