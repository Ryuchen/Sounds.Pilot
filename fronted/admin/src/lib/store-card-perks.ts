import type { SessionUser } from "@pilot/shared"
import {
  STORE_CARD_PERK_KINDS,
  normalizeStoreCardPerkTemplates,
  type StoreCardPerkTemplate,
  type StoreCardPerkTemplateDraft,
  type StoreCardPerkTemplateResult,
} from "@pilot/shared"
import { canUseStoreCardFunding } from "./store-card-funding"

export type PerkTemplateFormRow = {
  key: string
  kind: string
  title: string
  quantity: string
  claim_window_days: string
  service_id: string
}

export type PositiveInputResult = { ok: true; value: number } | { ok: false; message: string }

const INTEGER_RE = /^\d+$/

export function parsePositiveIntegerText(raw: string, minimum: number, maximum: number, label: string): PositiveInputResult {
  const text = raw.trim()
  if (!INTEGER_RE.test(text)) return { ok: false, message: `${label}须为非负整数字符串` }
  const value = Number(text)
  if (!Number.isSafeInteger(value) || value < minimum || value > maximum) {
    return { ok: false, message: `${label}须在 ${minimum} 至 ${maximum} 之间` }
  }
  return { ok: true, value }
}

export type ServiceIdsInputResult = { ok: true; value: number[] } | { ok: false; message: string }

export function parseServiceIdsText(raw: string): ServiceIdsInputResult {
  const text = raw.trim()
  if (!text) return { ok: true, value: [] }
  const parts = text.split(/[,，\s]+/).filter(Boolean)
  const ids: number[] = []
  for (const part of parts) {
    if (!INTEGER_RE.test(part)) return { ok: false, message: "适用服务编号须为逗号分隔的正整数" }
    const id = Number(part)
    if (!Number.isSafeInteger(id) || id <= 0) return { ok: false, message: "适用服务编号须为正整数" }
    if (!ids.includes(id)) ids.push(id)
  }
  return { ok: true, value: ids }
}

export function serviceIdsToText(ids: number[]): string {
  return ids.join(", ")
}

export function perkTemplatesToFormRows(items: StoreCardPerkTemplate[]): PerkTemplateFormRow[] {
  return items.map((item) => ({
    key: item.key,
    kind: item.kind,
    title: item.title,
    quantity: String(item.quantity),
    claim_window_days: String(item.claim_window_days),
    service_id: item.service_id === null ? "" : String(item.service_id),
  }))
}

export function defaultPerkTemplateFormRow(): PerkTemplateFormRow {
  return { key: "gift-1", kind: "GIFT", title: "", quantity: "1", claim_window_days: "180", service_id: "" }
}

export function validatePerkTemplateFormRows(rows: PerkTemplateFormRow[]): StoreCardPerkTemplateResult {
  const items: StoreCardPerkTemplateDraft[] = []
  for (const [index, row] of rows.entries()) {
    const quantity = parsePositiveIntegerText(row.quantity, 1, 999, `第 ${index + 1} 项份数`)
    if (!quantity.ok) return { ok: false, message: quantity.message }
    const days = parsePositiveIntegerText(row.claim_window_days, 1, 3650, `第 ${index + 1} 项申请窗口天数`)
    if (!days.ok) return { ok: false, message: days.message }
    const serviceId = row.service_id.trim()
      ? parsePositiveIntegerText(row.service_id, 1, Number.MAX_SAFE_INTEGER, "适用服务编号")
      : null
    if (serviceId && !serviceId.ok) return { ok: false, message: serviceId.message }
    items.push({
      key: row.key,
      kind: row.kind,
      title: row.title,
      quantity: quantity.value,
      claim_window_days: days.value,
      service_id: serviceId ? serviceId.value : null,
    })
  }
  return normalizeStoreCardPerkTemplates(items)
}

export function isPerkKindOption(value: string): boolean {
  return (STORE_CARD_PERK_KINDS as readonly string[]).includes(value)
}

function hasPermission(user: SessionUser | null | undefined, permission: string): boolean {
  return Array.isArray(user?.permissions) && user.permissions.includes(permission)
}

export function canEditStoreCardTiers(user: SessionUser | null | undefined): boolean {
  return hasPermission(user, "dictionary:edit")
}

export function canReadStoreCardTiers(user: SessionUser | null | undefined): boolean {
  return ["dictionary:view", "dictionary:edit", "engagement:fulfill", "store_card_cash:verify", "store_card_cash:register"]
    .some((permission) => hasPermission(user, permission))
}

export function canFulfillStoreCardPerks(user: SessionUser | null | undefined): boolean {
  return hasPermission(user, "engagement:fulfill")
}

export function canUseStoreCardPerksPage(user: SessionUser | null | undefined): boolean {
  return canEditStoreCardTiers(user) || canFulfillStoreCardPerks(user) || canUseStoreCardFunding(user)
}

export type PerkRedeemPayload = {
  quantity: number
  expected_version: number
  client_request_id: string
  note: string
}

export function buildPerkRedeemPayload(input: {
  quantityText: string
  pendingQuantity: number
  expectedVersion: number
  clientRequestId: string
  note: string
}): { ok: true; value: PerkRedeemPayload } | { ok: false; message: string } {
  const quantity = parsePositiveIntegerText(input.quantityText, 1, input.pendingQuantity, "核销份数")
  if (!quantity.ok) return { ok: false, message: `核销份数须为 1 至 ${input.pendingQuantity} 的整数（不超过已申请未核销份额）` }
  if (!Number.isSafeInteger(input.expectedVersion) || input.expectedVersion < 1) return { ok: false, message: "版本号无效，请重新查询" }
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(input.clientRequestId)) return { ok: false, message: "请求编号格式无效" }
  const note = input.note.trim()
  if (note.length < 2 || note.length > 200) return { ok: false, message: "核销凭证说明须为 2 至 200 字" }
  return {
    ok: true,
    value: { quantity: quantity.value, expected_version: input.expectedVersion, client_request_id: input.clientRequestId, note },
  }
}

export type PerkExtendPayload = {
  days: number
  reason_source: "STORE" | "PLATFORM"
  reason: string
  expected_version: number
  client_request_id: string
}

export function buildPerkExtendPayload(input: {
  daysText: string
  reasonSource: string
  reason: string
  expectedVersion: number
  clientRequestId: string
}): { ok: true; value: PerkExtendPayload } | { ok: false; message: string } {
  const days = parsePositiveIntegerText(input.daysText, 1, 3650, "顺延天数")
  if (!days.ok) return { ok: false, message: "顺延天数须为 1 至 3650 的整数" }
  if (input.reasonSource !== "STORE" && input.reasonSource !== "PLATFORM") return { ok: false, message: "请选择门店原因或平台原因" }
  if (!Number.isSafeInteger(input.expectedVersion) || input.expectedVersion < 1) return { ok: false, message: "版本号无效，请重新查询" }
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(input.clientRequestId)) return { ok: false, message: "请求编号格式无效" }
  const reason = input.reason.trim()
  if (reason.length < 2 || reason.length > 200) return { ok: false, message: "顺延原因须为 2 至 200 字" }
  return {
    ok: true,
    value: {
      days: days.value, reason_source: input.reasonSource, reason,
      expected_version: input.expectedVersion, client_request_id: input.clientRequestId,
    },
  }
}
