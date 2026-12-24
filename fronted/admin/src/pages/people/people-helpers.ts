import { ApiError, rmbToRawAmount } from "@pilot/shared"
import { request } from "@/api/request"
import type { Row } from "@/components/business"
import { amountToPilotCoin } from "@/lib/format"
import {
  clearReview,
  pendingReviews,
  storeReviewKey,
  trackReview,
  type PendingReview,
} from "@/lib/reviews"

export const depositCoins = amountToPilotCoin

export function qualificationText(value: unknown): string {
  return (
    ({
      GUARD: "护航",
      COMPANION: "陪玩",
      GRIND: "代肝",
      RANK: "上分",
      PC: "端游",
      MOBILE: "手游",
      CONFIDENTIAL: "机密",
      TOP_SECRET: "绝密",
      ANY: "不限难度",
    } as Record<string, string>)[String(value)] || String(value || "—")
  )
}

export function providerStatusText(value: string): string {
  return ({ AVAILABLE: "空闲", BUSY: "忙碌", OFFLINE: "离线" } as Record<string, string>)[value] || value
}

export const INITIAL_ESCORT_FILTERS: Row = {
  keyword: "",
  status: "",
  is_verified: "",
  gender: "",
}

export const ESCORT_ADVANCED_FILTER_KEYS = [
  "gender",
  "game_category",
  "provider_kind",
  "platform",
  "security_level",
  "grade",
  "pass_tier",
] as const

export function countEscortAdvancedFilters(draft: Row): number {
  return ESCORT_ADVANCED_FILTER_KEYS.filter((key) => !!draft[key]).length
}

/**
 * 保留 Store-key 与旧版裸路径兜底，避免门店切换前未归属的待核对退押金回执丢失。
 */
export function pendingDepositRefund(profileId: number): PendingReview | undefined {
  const path = `/admin/escorts/${profileId}/deposit-refund/`
  const reviews = pendingReviews()
  return (
    reviews.find((item) => item.key === storeReviewKey(path)) ??
    reviews.find((item) => item.key === path)
  )
}

export function pendingEscortActionReview(actionPath: string): PendingReview | undefined {
  return pendingReviews().find((item) => item.key === storeReviewKey(actionPath))
}

export function extractErrorStatus(cause: unknown): number | undefined {
  if (
    cause &&
    typeof cause === "object" &&
    "status" in cause &&
    typeof (cause as { status: unknown }).status === "number"
  ) {
    return (cause as { status: number }).status
  }
  return undefined
}

export function buildRegistrationReviewDefaults(currentData: Row | null | undefined): Row {
  return currentData
    ? {
        level_id: currentData.level || null,
        identity_confirmed: false,
        deposit_confirmed: false,
        deposit_yuan: currentData.deposit_required / 100,
        review_note: currentData.review_note || "",
      }
    : {
        level_id: null,
        identity_confirmed: false,
        deposit_confirmed: false,
        deposit_yuan: 0,
        review_note: "",
      }
}

export function validateRegistrationDeposit(
  value: string | number | null | undefined,
  required: number,
): { rawAmount: number; error: "" } | { rawAmount: null; error: string } {
  let rawAmount: number
  try {
    rawAmount = rmbToRawAmount(value)
  } catch (cause) {
    if (cause instanceof RangeError) {
      return { rawAmount: null, error: cause.message }
    }
    throw cause
  }
  if (rawAmount < required) {
    return { rawAmount: null, error: "金额不得低于应缴金额" }
  }
  return { rawAmount, error: "" }
}

export interface RegistrationReviewDraft {
  id: unknown
  data: Row
}

/**
 * 审核草稿按登记单序号绑定：换一张登记单就回落到服务端的初始值，等同原来在 effect 里回填。
 */
export function resolveRegistrationReview(
  reviewDraft: RegistrationReviewDraft | null,
  activeId: number | null,
  currentData: Row | null | undefined,
): Row {
  const defaults = buildRegistrationReviewDefaults(currentData)
  return reviewDraft && reviewDraft.id === activeId ? reviewDraft.data : defaults
}

export interface RecruitmentSummary {
  position_code: string
  version: number
}

export interface ReentryStage {
  passed: boolean
  valid_until: string | null
  id?: number
}

export interface ReentryProgress {
  id: number
  business_cycle: number
  revision: number
  position_code: string
  position_version: number
  status: string
  training: ReentryStage | null
  assessment: ReentryStage | null
}

export interface RecruitmentAssessmentContext {
  key: string
  applicationId: number
  revision: number
  positionCode: string
  version: number
  reentryApplicationId?: number
  readOnly: boolean
  mode: "initial" | "reentry" | "history"
  status: string
}

function recordValue(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function positiveInteger(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
    ? value
    : null
}

export function validAssessmentResultId(
  value: number | null | undefined,
): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
    ? value
    : null
}

export function registrationHasRecruitment(data: Row | null | undefined): boolean {
  return !!data && data.recruitment != null
}

export function parseRecruitmentSummary(
  value: unknown,
): RecruitmentSummary | null {
  const row = recordValue(value)
  const positionCode =
    typeof row?.position_code === "string" ? row.position_code.trim() : ""
  const version = positiveInteger(row?.version)
  if (!positionCode || version == null) return null
  return { position_code: positionCode, version }
}

export function registrationRecruitment(data: Row | null | undefined): RecruitmentSummary | null {
  return parseRecruitmentSummary(data?.recruitment)
}

export function registrationPositionText(
  data: Row | null | undefined,
): string | null {
  if (!registrationHasRecruitment(data)) return null
  const summary = registrationRecruitment(data)
  return summary
    ? `${summary.position_code} · v${summary.version}`
    : "岗位信息待核对"
}

function readReentryStage(value: unknown): ReentryStage | null {
  if (value == null) return null
  const row = recordValue(value)
  const passed = row?.passed
  if (!row || typeof passed !== "boolean") {
    throw new Error("本期重入实绩回执待核对")
  }
  if (row.valid_until != null && typeof row.valid_until !== "string") {
    throw new Error("本期重入实绩回执待核对")
  }
  const validUntil = typeof row.valid_until === "string" ? row.valid_until : null
  const id = row.id == null ? undefined : positiveInteger(row.id)
  if (row.id != null && id == null) {
    throw new Error("本期重入实绩回执待核对")
  }
  return { passed, valid_until: validUntil, ...(id ? { id } : {}) }
}

export function readReentryProgress(value: unknown): ReentryProgress | null {
  if (value == null) return null
  const row = recordValue(value)
  if (!row) throw new Error("本期重入进度回执待核对")
  const id = positiveInteger(row.id)
  const revision = positiveInteger(row.revision)
  const positionVersion = positiveInteger(row.position_version)
  const positionCode =
    typeof row.position_code === "string" ? row.position_code.trim() : ""
  const businessCycle =
    typeof row.business_cycle === "number" &&
    Number.isSafeInteger(row.business_cycle) &&
    row.business_cycle >= 0
      ? row.business_cycle
      : null
  const status = typeof row.status === "string" ? row.status.trim() : ""
  if (
    id == null ||
    revision == null ||
    positionVersion == null ||
    !positionCode ||
    businessCycle == null ||
    !status
  ) {
    throw new Error("本期重入进度回执待核对")
  }
  return {
    id,
    business_cycle: businessCycle,
    revision,
    position_code: positionCode,
    position_version: positionVersion,
    status,
    training: readReentryStage(row.training),
    assessment: readReentryStage(row.assessment),
  }
}

export function buildRecruitmentAssessmentContext(
  applicationId: number | null,
  data: Row | null | undefined,
  reentry: ReentryProgress | null | undefined,
): RecruitmentAssessmentContext | null {
  if (applicationId == null || !data || !registrationHasRecruitment(data)) {
    return null
  }
  const summary = registrationRecruitment(data)
  const revision = positiveInteger(data.revision)
  if (!summary || revision == null) return null
  if (reentry) {
    return {
      key: `${applicationId}:reentry:${reentry.id}:${reentry.revision}:${reentry.position_code}:${reentry.position_version}`,
      applicationId,
      revision: reentry.revision,
      positionCode: reentry.position_code,
      version: reentry.position_version,
      reentryApplicationId: reentry.id,
      readOnly: reentry.status !== "PENDING",
      mode: "reentry",
      status: reentry.status,
    }
  }
  const status = typeof data.status === "string" ? data.status : ""
  return {
    key: `${applicationId}:initial:${revision}:${summary.position_code}:${summary.version}`,
    applicationId,
    revision,
    positionCode: summary.position_code,
    version: summary.version,
    readOnly: status !== "PENDING",
    mode: status === "PENDING" ? "initial" : "history",
    status,
  }
}

export function hasRecruitmentViewAccess(
  hasPerm: (permission: string) => boolean,
): boolean {
  return hasPerm("registration:view") && hasPerm("recruitment:view")
}

export function hasRecruitmentAdmitAccess(
  hasPerm: (permission: string) => boolean,
): boolean {
  return (
    hasRecruitmentViewAccess(hasPerm) &&
    hasPerm("registration:audit") &&
    hasPerm("recruitment:admit")
  )
}

export function registrationAdmissionPath(id: number): string {
  return `/admin/provider-registrations/${id}/admit/`
}

export function pendingRegistrationAdmission(
  id: number | null,
): PendingReview | undefined {
  if (id == null) return undefined
  const path = registrationAdmissionPath(id)
  const storeKey = storeReviewKey(path)
  return pendingReviews().find(
    (review) => review.key === storeKey || review.key === path,
  )
}

export function admissionPayloadFromReview(
  review: PendingReview | null | undefined,
): Record<string, unknown> | null {
  return recordValue(review?.originalPayload)
}

export function buildInitialAdmissionPayload(input: {
  revision: number
  levelId: number
  identityConfirmed: boolean
  depositConfirmed: boolean
  depositPaid: number
  assessmentResultId: number
  clientRequestId: string
  reviewNote: string
}): Record<string, unknown> {
  return {
    revision: input.revision,
    review_note: input.reviewNote,
    level_id: input.levelId,
    identity_confirmed: input.identityConfirmed,
    deposit_confirmed: input.depositConfirmed,
    deposit_paid: input.depositPaid,
    assessment_result_id: input.assessmentResultId,
    client_request_id: input.clientRequestId,
  }
}

export function buildReentryAdmissionPayload(input: {
  reentryApplicationId: number
  revision: number
  assessmentResultId: number
  clientRequestId: string
}): Record<string, unknown> {
  return {
    reentry_application_id: input.reentryApplicationId,
    revision: input.revision,
    assessment_result_id: input.assessmentResultId,
    client_request_id: input.clientRequestId,
  }
}

export function parseAdmissionReceipt(
  value: unknown,
  expected: {
    applicationId: number
    assessmentResultId: number
    reentryApplicationId?: number
  },
): Record<string, unknown> {
  const row = recordValue(value)
  const admissionId = positiveInteger(row?.admission_id)
  const accountId = positiveInteger(row?.account_id)
  const assessmentId = positiveInteger(row?.assessment_result_id)
  const businessCycle = positiveInteger(row?.business_cycle)
  const admittedBy = positiveInteger(row?.admitted_by_id)
  const receiptId = positiveInteger(row?.id)
  if (
    !row ||
    receiptId == null ||
    admissionId == null ||
    accountId == null ||
    assessmentId == null ||
    businessCycle == null ||
    admittedBy == null ||
    row.status !== "APPROVED" ||
    typeof row.admitted_at !== "string" ||
    assessmentId !== expected.assessmentResultId
  ) {
    throw new Error("录取回执待核对，请保留原请求编号")
  }
  if (expected.reentryApplicationId != null) {
    if (
      positiveInteger(row.reentry_application_id) !==
        expected.reentryApplicationId ||
      receiptId !== expected.reentryApplicationId
    ) {
      throw new Error("本期重入录取回执待核对，请保留原请求编号")
    }
  } else if (
    receiptId !== expected.applicationId ||
    row.reentry_application_id != null
  ) {
    throw new Error("录取回执待核对，请保留原请求编号")
  }
  return row
}

const NO_WRITE_ADMISSION_CONFLICTS = new Set([
  "请求编号已用于其他录取或业务",
  "申请资料或状态已变化，请刷新后录取",
  "当前资料缺少配对且仍有效的培训及考核实绩",
  "重入申请或账号周期已变化",
  "原陪玩资料待核对",
  "岗位规则已更新，请本人确认当前规则后重新提交",
  "本店岗位已暂停报名",
])

export async function submitRegistrationAdmission(input: {
  id: number
  payload: Record<string, unknown>
  resume: boolean
}): Promise<Record<string, unknown>> {
  const path = registrationAdmissionPath(input.id)
  const requestId =
    typeof input.payload.client_request_id === "string"
      ? input.payload.client_request_id
      : ""
  const assessmentResultId = positiveInteger(
    input.payload.assessment_result_id,
  )
  const reentryApplicationId =
    positiveInteger(input.payload.reentry_application_id) ?? undefined
  if (!requestId || assessmentResultId == null) {
    throw new Error("原录取请求内容待核对")
  }
  const description = reentryApplicationId
    ? `陪玩注册 #${input.id} 本期重入录取`
    : `陪玩注册 #${input.id} 招聘录取`
  try {
    return await trackReview<Record<string, unknown>>(
      path,
      { description, path: "/provider-registrations" },
      requestId,
      async () => {
        const response = await request<unknown>({
          url: path,
          method: "POST",
          data: input.payload,
        })
        return parseAdmissionReceipt(response.data, {
          applicationId: input.id,
          assessmentResultId,
          ...(reentryApplicationId != null
            ? { reentryApplicationId }
            : {}),
        })
      },
      { originalPayload: input.payload, resume: input.resume },
    )
  } catch (cause) {
    if (
      cause instanceof ApiError &&
      (cause.status === 404 ||
        (cause.status === 409 &&
          NO_WRITE_ADMISSION_CONFLICTS.has(cause.message)))
    ) {
      clearReview(storeReviewKey(path), requestId)
    }
    throw cause
  }
}
