import { ApiError, providerOrderActions } from "@pilot/shared"
import type {
  Application,
  Order,
  OrderActionKind,
  OrderActionState,
  ParticipationSegment,
  SegmentReport,
} from "./order-types"

export type RecoveryDecision = {
  outcome: "applied" | "retry" | "blocked"
  message: string
}

export type TransferStartTarget =
  | { kind: "segment"; segmentId: number }
  | { kind: "work_stint"; workStintId: number }

const blocked = (message: string): RecoveryDecision => ({
  outcome: "blocked",
  message,
})
const applied = (message: string): RecoveryDecision => ({
  outcome: "applied",
  message,
})
const retryDecision = (message: string): RecoveryDecision => ({
  outcome: "retry",
  message,
})

export function isSessionChangedError(cause: unknown): boolean {
  return cause instanceof Error && "code" in cause && cause.code === "SESSION_CHANGED"
}

export function isReplayableOrderAction(kind: OrderActionKind): boolean {
  return kind !== "confirm_team" && kind !== "withdraw"
}

function hasAction(order: Order, key: string): boolean {
  return providerOrderActions(order).includes(key)
}

export function isOrderActionAllowed(
  order: Order,
  kind: OrderActionKind,
  application?: Application,
): boolean {
  if (kind === "confirm_team")
    return Boolean(
      application &&
        application.status === "PENDING" &&
        !application.registration_ended &&
        application.is_partner &&
        !application.partner_confirmed,
    )
  if (kind === "withdraw")
    return Boolean(
      application &&
        application.status === "PENDING" &&
        !application.registration_ended,
    )
  if (kind === "grab") {
    if (!hasAction(order, "GRAB")) return false
    if (
      order.requires_boss_selection &&
      order.required_team_size === 2 &&
      order.can_team_apply !== true
    )
      return false
    return true
  }
  if (kind === "start") return hasAction(order, "START")
  if (kind === "transfer_start")
    return hasAction(order, "START_PARTICIPATION")
  return hasAction(order, "COMPLETE")
}

export function getOrderActionBlockedNotice(
  order: Order,
  kind: OrderActionKind,
  application?: Application,
): string {
  if (
    kind === "grab" &&
    order.requires_boss_selection &&
    order.required_team_size === 2 &&
    order.can_team_apply !== true
  )
    return "当前订单暂不可组队，请刷新订单或联系客服。"
  if (!isOrderActionAllowed(order, kind, application))
    return "当前订单状态或本人资格已变化，请刷新订单后核对。"
  return ""
}

export function resolveTransferStartTarget(
  order: Order,
): TransferStartTarget {
  const rows = (order.my_participation_segments || []).filter(
    (row) =>
      row.is_service_transfer && !row.started_at && !row.released_at,
  )
  if (
    rows.length > 1 ||
    (rows.length === 0 && order.my_pending_work_stint == null)
  )
    throw new ApiError("转入记录已变化，请刷新订单。", 400)
  const single = rows[0]
  if (rows.length === 1 && single)
    return { kind: "segment", segmentId: single.id }
  const stintId = order.my_pending_work_stint?.id
  if (
    typeof stintId === "number" &&
    Number.isSafeInteger(stintId) &&
    stintId > 0
  )
    return { kind: "work_stint", workStintId: stintId }
  throw new ApiError("转入记录已变化，请刷新订单。", 400)
}

function sameTransferTarget(
  left: TransferStartTarget,
  right: TransferStartTarget,
): boolean {
  if (left.kind === "segment" && right.kind === "segment")
    return left.segmentId === right.segmentId
  if (left.kind === "work_stint" && right.kind === "work_stint")
    return left.workStintId === right.workStintId
  return false
}

function originalTransferTarget(order: Order): TransferStartTarget | null {
  try {
    return resolveTransferStartTarget(order)
  } catch {
    return null
  }
}

function findApplication(
  order: Order,
  applicationId?: number,
): Application | undefined {
  if (applicationId == null) return undefined
  return (order.my_applications || []).find(
    (row) => row.id === applicationId,
  )
}

function ownTeamSubmission(
  order: Order,
  accountId: string | number | undefined,
  stage: "ENTRY" | "COMPLETION",
): boolean {
  if (accountId == null) return false
  const progress = order.team_progress
  if (!progress || progress.stage !== stage) return false
  return progress.members.some(
    (member) =>
      String(member.id) === String(accountId) && member.submitted,
  )
}

export function decideOrderActionRecovery(
  action: OrderActionState,
  fresh: Order,
  accountId?: string | number,
): RecoveryDecision {
  if (fresh.id !== action.order.id)
    return blocked("订单记录已变化，请重新读取订单核对。")
  if (action.kind === "grab") {
    if (fresh.my_assignment_released === true)
      return blocked("本人已不在本单当前履约中，请核对订单状态。")
    const hadPending = (action.order.my_applications || []).some(
      (row) => row.status === "PENDING",
    )
    const hasPending = (fresh.my_applications || []).some(
      (row) => row.status === "PENDING",
    )
    if (!hadPending && hasPending)
      return applied("已重新读取订单，报名已提交，请核对报名与组队状态。")
    if (fresh.status === "PENDING" && hasAction(fresh, "GRAB")) {
      if (
        fresh.requires_boss_selection &&
        fresh.required_team_size === 2 &&
        fresh.can_team_apply !== true
      )
        return blocked("当前订单暂不可组队，请刷新订单后核对。")
      return retryDecision(
        "操作结果未确认，已重新读取订单，可保持原内容按原请求重试。",
      )
    }
    if (
      fresh.status !== "PENDING" &&
      fresh.my_assignment_released === false
    )
      return applied("已重新读取订单，接单已生效，请核对订单状态。")
    if (fresh.status !== "PENDING")
      return blocked("订单状态已变化，请核对订单后再操作。")
    return blocked("当前订单或本人资格已变化，请重新读取订单核对。")
  }
  if (action.kind === "start") {
    if (fresh.my_assignment_released !== false)
      return blocked("本人已不在本单当前履约中，请核对订单状态。")
    if (["IN_SERVICE", "COMPLETED"].includes(fresh.status))
      return applied("已重新读取订单，服务已开始，请核对最新状态。")
    if (ownTeamSubmission(fresh, accountId, "ENTRY"))
      return applied("已重新读取订单，本人入队截图已提交，请核对双方进度。")
    if (fresh.status === "GRABBED" && hasAction(fresh, "START"))
      return retryDecision(
        "操作结果未确认，已重新读取订单，可保持原图片按原请求重试。",
      )
    return blocked("订单状态或本人履约权限已变化，请核对订单后再操作。")
  }
  if (action.kind === "transfer_start") {
    if (fresh.my_assignment_released !== false)
      return blocked("本人已不在本单当前履约中，请核对订单状态。")
    const original = originalTransferTarget(action.order)
    if (original?.kind === "segment") {
      const segment = (fresh.my_participation_segments || []).find(
        (row) => row.id === original.segmentId,
      )
      if (segment?.started_at)
        return applied("已重新读取订单，本次入队已记录。")
    } else if (original?.kind === "work_stint") {
      if (
        !fresh.my_pending_work_stint?.id &&
        fresh.status === "IN_SERVICE"
      )
        return applied("已重新读取订单，本次入队已记录。")
    }
    if (
      fresh.status === "IN_SERVICE" &&
      hasAction(fresh, "START_PARTICIPATION")
    ) {
      const freshTarget = originalTransferTarget(fresh)
      if (original && freshTarget && sameTransferTarget(original, freshTarget))
        return retryDecision(
          "操作结果未确认，已重新读取订单，可保持原图片按原请求重试。",
        )
      if (original && freshTarget)
        return blocked("本次转入记录已接替或变化，请按最新订单重新操作。")
      return blocked("本次转入记录已变化，请重新读取订单核对。")
    }
    return blocked("订单状态或本人履约权限已变化，请核对订单后再操作。")
  }
  if (action.kind === "complete") {
    if (fresh.my_assignment_released !== false)
      return blocked("本人已不在本单当前履约中，请核对订单状态。")
    if (fresh.status === "COMPLETED")
      return applied("已重新读取订单，结单已完成，请核对最新状态。")
    if (ownTeamSubmission(fresh, accountId, "COMPLETION"))
      return applied("已重新读取订单，本人结单截图已提交，请核对双方进度。")
    if (fresh.status === "IN_SERVICE" && hasAction(fresh, "COMPLETE"))
      return retryDecision(
        "操作结果未确认，已重新读取订单，可保持原图片按原请求重试。",
      )
    return blocked("订单状态或本人结单权限已变化，请核对订单后再操作。")
  }
  if (action.kind === "confirm_team") {
    const row = findApplication(fresh, action.application?.id)
    if (!row) return blocked("报名记录已变化，请重新读取订单核对。")
    if (row.partner_confirmed && row.is_partner)
      return applied("已重新读取订单，组队已确认。")
    if (
      row.status === "PENDING" &&
      row.is_partner &&
      !row.partner_confirmed
    )
      return retryDecision(
        "操作结果未确认，已重新读取报名状态，确认无误后可重试组队确认。",
      )
    return blocked("报名状态已变化，请核对报名详情。")
  }
  const row = findApplication(fresh, action.application?.id)
  if (!row) return blocked("报名记录已变化，请重新读取订单核对。")
  if (row.status === "WITHDRAWN")
    return applied("已重新读取订单，报名已撤回。")
  if (row.status === "PENDING")
    return retryDecision(
      "操作结果未确认，已重新读取报名状态，确认无误后可重试撤回报名。",
    )
  return blocked("报名状态已变化，请核对报名详情。")
}

export function decideSegmentCompletionRecovery(
  originalVersion: string | undefined,
  freshSegment: ParticipationSegment | undefined,
): RecoveryDecision {
  if (!freshSegment)
    return blocked("本人履约记录已变化，请重新读取订单核对。")
  // 签名链接每次读取都会变，只有稳定的图片版本能证明本次上传已落库。
  const freshVersion = freshSegment.completion_image_version
  if (
    typeof originalVersion === "string" &&
    typeof freshVersion === "string" &&
    freshVersion !== "" &&
    freshVersion !== originalVersion
  )
    return applied("已重新读取订单，本次结单截图已保存。")
  if (!freshSegment.can_upload_completion)
    return blocked("本次履约记录当前不可再上传结单截图，请重新读取订单核对。")
  return retryDecision(
    "操作结果未确认，已重新读取订单，可保持原图片按原请求重试。",
  )
}

export type SegmentReportAction =
  | "open"
  | "upload"
  | "delete"
  | "submit"
  | "withdraw"

export function decideSegmentReportRecovery(
  action: SegmentReportAction,
  imageId: number | undefined,
  originalReport: SegmentReport | null | undefined,
  freshSegment: ParticipationSegment | undefined,
): RecoveryDecision {
  if (!freshSegment || !freshSegment.segment_report_available)
    return blocked("本次履约报单当前不可操作，请重新读取订单核对。")
  const fresh = freshSegment.segment_report ?? null
  if (action === "open")
    return fresh
      ? applied("已重新读取订单，本次履约报单已创建。")
      : retryDecision(
          "操作结果未确认，已重新读取订单，可重试创建本次履约报单。",
        )
  if (!fresh)
    return blocked("本次履约报单不存在，请重新读取订单核对。")
  const editable = ["DRAFT", "REJECTED"].includes(fresh.status)
  const original = originalReport ?? null
  if (action === "upload") {
    const before = new Set((original?.draft_images ?? []).map((row) => row.id))
    if ((fresh.draft_images ?? []).some((row) => !before.has(row.id)))
      return applied("已重新读取订单，本次战绩截图已上传。")
    if (!editable)
      return blocked("本次履约报单当前不可修改，请重新读取订单核对。")
    return retryDecision(
      "操作结果未确认，已重新读取订单，可保持原图片按原请求重试。",
    )
  }
  if (action === "delete") {
    const had = (original?.draft_images ?? []).some(
      (row) => row.id === imageId,
    )
    const still = (fresh.draft_images ?? []).some(
      (row) => row.id === imageId,
    )
    if (had && !still)
      return applied("已重新读取订单，战绩截图已删除。")
    if (!editable)
      return blocked("本次履约报单当前不可修改，请重新读取订单核对。")
    return retryDecision(
      "操作结果未确认，已重新读取订单，可按原请求重试。",
    )
  }
  if (action === "submit") {
    const originalVersion = original?.version ?? 0
    if (
      (fresh.status === "PENDING" || fresh.status === "APPROVED") &&
      fresh.version === originalVersion + 1
    )
      return applied("已重新读取订单，本次履约报单已提交审核。")
    if (fresh.version !== originalVersion)
      return blocked("本次履约报单已更新，请重新读取订单核对。")
    if (!editable)
      return blocked("本次履约报单当前不可提交，请重新读取订单核对。")
    return retryDecision(
      "操作结果未确认，已重新读取订单，可保持原内容按原请求重试。",
    )
  }
  if (
    original?.status === "PENDING" &&
    fresh.status === "DRAFT" &&
    fresh.version === original.version
  )
    return applied("已重新读取订单，本次报单已撤回。")
  if (
    fresh.status === "PENDING" &&
    fresh.version === (original?.version ?? fresh.version)
  )
    return retryDecision(
      "操作结果未确认，已重新读取订单，可按原请求重试。",
    )
  return blocked("本次履约报单状态已变化，请重新读取订单核对。")
}
