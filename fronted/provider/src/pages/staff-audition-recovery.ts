export type StaffAuditionService = {
  name: string
  fulfillment_provider_count: number
}

export type StaffAuditionSummary = {
  id: number
  status: string
  service: StaffAuditionService
  expires_at: string
}

export type StaffAuditionCandidateMember = {
  account_id: number
  nickname: string
  recording_submitted: boolean
}

export type StaffAuditionCandidate = {
  id: number
  members: StaffAuditionCandidateMember[]
  ready: boolean
  withdrawn: boolean
}

export type StaffAuditionDetail = StaffAuditionSummary & {
  candidates: StaffAuditionCandidate[]
}

export type StaffAuditionTeammate = {
  account_id: number
  nickname: string
}

export type StaffAuditionAction =
  | { kind: "apply" }
  | { kind: "confirm"; id: number }
  | { kind: "withdraw"; id: number }

export type StaffAuditionOperation =
  | { kind: "apply"; recordingId: number; partnerId: number | null }
  | { kind: "confirm"; candidateId: number; recordingId: number }
  | { kind: "withdraw"; candidateId: number }

export type StaffAuditionFailureKind =
  | "expired"
  | "uncertain"
  | "conflict"
  | "correctable"
  | "retryable"
  | "blocked"

export type StaffAuditionActionCheck = {
  allowed: boolean
  expired: boolean
  reason: string
}

export type StaffAuditionConflictDecision =
  | { outcome: "correctable" }
  | { outcome: "expired"; message: string }
  | { outcome: "blocked"; message: string }

export type StaffAuditionRecoveryDecision =
  | { outcome: "applied"; message: string; candidateId: number }
  | { outcome: "retry"; message: string }
  | { outcome: "blocked"; message: string }

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null
}

type FailureInfo = {
  status: number | undefined
  code: number | string | undefined
  errorCode: string | undefined
  text: string
}

function failureInfo(cause: unknown): FailureInfo {
  if (!isRecord(cause))
    return {
      status: undefined,
      code: undefined,
      errorCode: undefined,
      text: "",
    }
  return {
    status: typeof cause.status === "number" ? cause.status : undefined,
    code:
      typeof cause.code === "number" || typeof cause.code === "string"
        ? cause.code
        : undefined,
    errorCode:
      typeof cause.errorCode === "string" ? cause.errorCode : undefined,
    text: typeof cause.message === "string" ? cause.message : "",
  }
}

export function classifyStaffAuditionFailure(
  cause: unknown,
  actionKind?: StaffAuditionAction["kind"],
): StaffAuditionFailureKind {
  const { status, code, errorCode, text } = failureInfo(cause)
  if (
    errorCode === "STAFF_AUDITION_EXPIRED" ||
    (status === 409 && text.includes("委托已超时"))
  )
    return "expired"
  if (
    status === undefined ||
    status <= 0 ||
    status === 408 ||
    status >= 500 ||
    (status >= 200 && status < 300) ||
    (typeof code === "number" && code >= 500)
  )
    return "uncertain"
  if (status === 409) return "conflict"
  if (status === 429) return "retryable"
  if (status === 400 || status === 422) return "correctable"
  if (status === 404)
    return actionKind === "apply" && text.includes("队友")
      ? "correctable"
      : "blocked"
  if (status === 401 || status === 403) return "blocked"
  return "blocked"
}

function isLead(row: StaffAuditionCandidate, accountId: string) {
  const lead = row.members[0]
  return lead !== undefined && String(lead.account_id) === accountId
}

const WAITING_STATUSES = new Set(["REQUESTED", "OPEN", "CONFIRMED"])

export function isStaffAuditionWaiting(status: string): boolean {
  return WAITING_STATUSES.has(status)
}

export function resolveStaffAuditionStatus(
  audition: StaffAuditionSummary | null,
  now: number,
): string | undefined {
  if (!audition) return undefined
  if (!isStaffAuditionWaiting(audition.status)) return audition.status
  const deadline = Date.parse(audition.expires_at)
  return !Number.isFinite(deadline) || deadline <= now
    ? "EXPIRED"
    : audition.status
}

function windowState(audition: StaffAuditionSummary, now: number) {
  const deadline = Date.parse(audition.expires_at)
  const valid = Number.isFinite(deadline)
  const waiting = isStaffAuditionWaiting(audition.status)
  const open = audition.status === "OPEN" && valid && deadline > now
  const expired =
    audition.status === "EXPIRED" ||
    (waiting && (!valid || deadline <= now))
  return { open, expired }
}

function inactiveReason(status: string) {
  switch (status) {
    case "CONFIRMED":
      return "委托已确认，等待客服派单，无法继续此操作。"
    case "EXECUTED":
      return "委托已派单，无法继续此操作。"
    case "CANCELLED":
      return "委托已撤回，无法继续此操作。"
    case "REQUESTED":
      return "委托尚未开放报名，请刷新核对最新状态。"
    default:
      return "委托状态已变化，请刷新核对最新状态。"
  }
}

export function checkStaffAuditionAction({
  audition,
  action,
  accountId,
  fresh,
  now,
  auditionId,
}: {
  audition: StaffAuditionDetail | null
  action: StaffAuditionAction | null
  accountId: string
  fresh: boolean
  now: number
  auditionId?: number
}): StaffAuditionActionCheck {
  if (!action) return { allowed: false, expired: false, reason: "" }
  if (!accountId)
    return {
      allowed: false,
      expired: false,
      reason: "未识别当前账号，请重新登录后再操作。",
    }
  if (!fresh)
    return {
      allowed: false,
      expired: false,
      reason: "委托状态尚未读取成功，请先刷新核对后再操作。",
    }
  if (!audition || (auditionId !== undefined && audition.id !== auditionId))
    return {
      allowed: false,
      expired: false,
      reason: "委托信息已变化，请重新读取核对。",
    }
  const { open, expired } = windowState(audition, now)
  if (!open)
    return {
      allowed: false,
      expired,
      reason: expired
        ? "本次委托已结束，可返回查看原报名。"
        : inactiveReason(audition.status),
    }
  if (action.kind === "apply") {
    if (audition.candidates.some(row => isLead(row, accountId)))
      return {
        allowed: false,
        expired: false,
        reason: "已有报名记录，同一领队不能再次报名，请核对原报名。",
      }
    return { allowed: true, expired: false, reason: "" }
  }
  const target = audition.candidates.find(row => row.id === action.id)
  if (!target)
    return {
      allowed: false,
      expired: false,
      reason: "报名记录已变化，请刷新核对。",
    }
  if (action.kind === "confirm") {
    const partner = target.members[1]
    if (!partner || String(partner.account_id) !== accountId)
      return {
        allowed: false,
        expired: false,
        reason: "当前账号不是该报名的队友席位，请核对报名。",
      }
    if (target.withdrawn)
      return {
        allowed: false,
        expired: false,
        reason: "报名已撤回，无法继续操作。",
      }
    if (partner.recording_submitted)
      return {
        allowed: false,
        expired: false,
        reason: "本人录音已提交，请核对原报名。",
      }
    return { allowed: true, expired: false, reason: "" }
  }
  if (!target.members.some(member => String(member.account_id) === accountId))
    return {
      allowed: false,
      expired: false,
      reason: "报名不属于当前账号，请核对报名。",
    }
  if (target.withdrawn)
    return {
      allowed: false,
      expired: false,
      reason: "报名已撤回，无法继续操作。",
    }
  return { allowed: true, expired: false, reason: "" }
}

export function decideStaffAuditionConflict(
  auditionId: number,
  action: StaffAuditionAction,
  fresh: StaffAuditionDetail,
  accountId: string,
  now: number = Date.now(),
): StaffAuditionConflictDecision {
  const check = checkStaffAuditionAction({
    audition: fresh,
    action,
    accountId,
    fresh: true,
    now,
    auditionId,
  })
  if (check.allowed) return { outcome: "correctable" }
  if (check.expired) return { outcome: "expired", message: check.reason }
  return { outcome: "blocked", message: check.reason }
}

function closedMessage(audition: StaffAuditionDetail, now: number) {
  const { expired } = windowState(audition, now)
  return expired
    ? "本次委托已超时，请返回查看原报名。"
    : inactiveReason(audition.status)
}

export function decideStaffAuditionRecovery(
  auditionId: number,
  operation: StaffAuditionOperation,
  fresh: StaffAuditionDetail,
  accountId: string,
  now: number = Date.now(),
): StaffAuditionRecoveryDecision {
  if (!accountId)
    return {
      outcome: "blocked",
      message: "未识别当前账号，请重新登录后核对。",
    }
  if (fresh.id !== auditionId)
    return {
      outcome: "blocked",
      message: "委托信息已变化，请刷新核对。",
    }
  const { open } = windowState(fresh, now)
  if (operation.kind === "apply") {
    const double = fresh.service.fulfillment_provider_count === 2
    const lead = fresh.candidates.find(row => isLead(row, accountId))
    if (!lead) {
      if (open)
        return {
          outcome: "retry",
          message:
            "操作结果未确认，已重新读取委托，尚未发现本人报名；可核对后重试。",
        }
      return { outcome: "blocked", message: closedMessage(fresh, now) }
    }
    if (lead.withdrawn)
      return {
        outcome: "blocked",
        message: "原报名已撤回，同一领队不能再次报名，请核对原报名。",
      }
    if (double) {
      const partner = lead.members[1]
      if (
        lead.members.length !== 2 ||
        !partner ||
        operation.partnerId === null ||
        partner.account_id !== operation.partnerId
      )
        return {
          outcome: "blocked",
          message: "委托中已有其他报名，请核对原报名。",
        }
    } else if (lead.members.length !== 1 || operation.partnerId !== null)
      return {
        outcome: "blocked",
        message: "委托人数或报名记录已变化，请核对原报名。",
      }
    return {
      outcome: "applied",
      message: `已重新读取委托，报名已提交 · 报名 #${lead.id}`,
      candidateId: lead.id,
    }
  }
  const row = fresh.candidates.find(
    candidate => candidate.id === operation.candidateId,
  )
  if (!row)
    return {
      outcome: "blocked",
      message: "报名记录已变化，请刷新核对。",
    }
  if (operation.kind === "confirm") {
    const partner = row.members[1]
    if (!partner || String(partner.account_id) !== accountId)
      return {
        outcome: "blocked",
        message: "当前账号不是该报名的队友席位，请核对报名。",
      }
    if (row.withdrawn)
      return {
        outcome: "blocked",
        message: "原报名已撤回，无法确认。",
      }
    if (partner.recording_submitted)
      return {
        outcome: "applied",
        message: `已重新读取委托，本人录音已提交 · 报名 #${row.id}`,
        candidateId: row.id,
      }
    if (open)
      return {
        outcome: "retry",
        message:
          "操作结果未确认，已重新读取委托，本人席位尚未提交录音；可核对后重试确认。",
      }
    return { outcome: "blocked", message: closedMessage(fresh, now) }
  }
  if (!row.members.some(member => String(member.account_id) === accountId))
    return {
      outcome: "blocked",
      message: "报名不属于当前账号，请核对报名。",
    }
  if (row.withdrawn)
    return {
      outcome: "applied",
      message: `已重新读取委托，报名已撤回 · 报名 #${row.id}`,
      candidateId: row.id,
    }
  if (open)
    return {
      outcome: "retry",
      message:
        "操作结果未确认，已重新读取委托，报名仍未撤回；可核对后重试撤回。",
    }
  return { outcome: "blocked", message: closedMessage(fresh, now) }
}

export function matchesStaffAuditionResult(
  operation: StaffAuditionOperation,
  row: StaffAuditionCandidate,
  accountId: string,
): boolean {
  if (!Number.isSafeInteger(row.id) || row.id <= 0) return false
  switch (operation.kind) {
    case "apply": {
      const lead = row.members[0]
      if (!lead || String(lead.account_id) !== accountId || row.withdrawn)
        return false
      if (operation.partnerId === null) return row.members.length === 1
      const partner = row.members[1]
      return (
        row.members.length === 2 &&
        partner !== undefined &&
        partner.account_id === operation.partnerId
      )
    }
    case "confirm": {
      const partner = row.members[1]
      return (
        row.id === operation.candidateId &&
        !row.withdrawn &&
        partner !== undefined &&
        String(partner.account_id) === accountId &&
        partner.recording_submitted
      )
    }
    case "withdraw":
      return (
        row.id === operation.candidateId &&
        row.withdrawn &&
        row.members.some(member => String(member.account_id) === accountId)
      )
  }
}
