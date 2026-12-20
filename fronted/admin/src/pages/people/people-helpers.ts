import type { Row } from "@/components/business"
import { amountToPilotCoin } from "@/lib/format"
import { pendingReviews, storeReviewKey, type PendingReview } from "@/lib/reviews"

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
