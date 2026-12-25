import { ApiError, type StoreCardTier } from "@pilot/shared"
import {
  defaultPerkTemplateFormRow,
  perkTemplatesToFormRows,
  serviceIdsToText,
  type PerkTemplateFormRow,
} from "./store-card-perks"

export type StoreCardTierFormState = {
  productId: number | null
  expectedVersion: number
  name: string
  openingFen: string
  minimumRenewalFen: string
  principalCeilingFen: string
  priceRate: string
  serviceIds: string
  rows: PerkTemplateFormRow[]
}

export function blankStoreCardTierForm(): StoreCardTierFormState {
  return {
    productId: null, expectedVersion: 0, name: "", openingFen: "", minimumRenewalFen: "",
    principalCeilingFen: "", priceRate: "95", serviceIds: "",
    rows: [{ ...defaultPerkTemplateFormRow(), key: "perk-1" }],
  }
}

export function storeCardTierFormFromRow(tier: StoreCardTier): StoreCardTierFormState {
  return {
    productId: tier.id, expectedVersion: tier.version, name: tier.name,
    openingFen: String(tier.opening_fen), minimumRenewalFen: String(tier.minimum_renewal_fen),
    principalCeilingFen: String(tier.principal_ceiling_fen), priceRate: String(tier.price_rate),
    serviceIds: serviceIdsToText(tier.eligible_service_ids), rows: perkTemplatesToFormRows(tier.promised_perks),
  }
}

/**
 * 服务端版本不符走 ValueError('卡档版本已变化，请重新读取')，统一映射成 HTTP 400。
 * 只认 400/409 且文案含「卡档版本已变化」，普通校验错误不触发重刷。
 */
export function isStoreCardTierVersionConflict(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  if (error.status !== 409 && error.status !== 400) return false
  return error.message.includes("卡档版本已变化")
}

/** 用最新卡档列表回填表单：命中则整体回填服务端最新版本，未命中则清空等待重新选择。 */
export function resolveTierVersionRefresh(
  rows: readonly StoreCardTier[],
  current: StoreCardTierFormState,
): { found: boolean; form: StoreCardTierFormState } {
  const matched = current.productId === null
    ? undefined
    : rows.find((row) => row.id === current.productId)
  return matched
    ? { found: true, form: storeCardTierFormFromRow(matched) }
    : { found: false, form: blankStoreCardTierForm() }
}
