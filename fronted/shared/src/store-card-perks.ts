export const STORE_CARD_PERK_KINDS = ["GIFT", "RESERVATION", "COMPANION"] as const
export type StoreCardPerkKind = (typeof STORE_CARD_PERK_KINDS)[number]

export const STORE_CARD_PERK_KIND_LABELS: Record<StoreCardPerkKind, string> = {
  GIFT: "赠礼",
  RESERVATION: "预约名额",
  COMPANION: "赠陪",
}

export const STORE_CARD_PERK_STATUS_LABELS: Record<string, string> = {
  AVAILABLE: "可申请",
  CLAIMED: "已申请待核销",
  REDEEMED: "已核销",
  EXPIRED: "已过期",
}

export type StoreCardPerkTemplate = {
  key: string
  kind: StoreCardPerkKind
  title: string
  quantity: number
  claim_window_days: number
  service_id: number | null
}

export type StoreCardTier = {
  id: number
  name: string
  version: number
  opening_fen: number
  minimum_renewal_fen: number
  principal_ceiling_fen: number
  price_rate: number
  eligible_service_ids: number[]
  promised_perks: StoreCardPerkTemplate[]
  enabled: boolean
  review: string
}

export type StoreCardPerk = {
  id: number
  card_id: number
  key: string
  kind: StoreCardPerkKind
  title: string
  service_id: number | null
  total_quantity: number
  claimed_quantity: number
  redeemed_quantity: number
  claim_window_days: number
  available_at: string
  notified_at: string | null
  expires_at: string
  status: string
  version: number
  event_id?: number
}

export type StoreCardPerkTemplateDraft = {
  key: string
  kind: string
  title: string
  quantity?: number
  claim_window_days?: number
  service_id?: number | null
}

export type StoreCardPerkTemplateResult =
  | { ok: true; items: StoreCardPerkTemplate[] }
  | { ok: false; message: string }

const TEMPLATE_KEY = /^[a-z0-9][a-z0-9_-]{0,31}$/

export function isStoreCardPerkKind(value: unknown): value is StoreCardPerkKind {
  return typeof value === "string" && (STORE_CARD_PERK_KINDS as readonly string[]).includes(value)
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function positiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value > 0
}

function nonNegativeInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0
}

export function parseStoreCardPerkTemplate(value: unknown): StoreCardPerkTemplate {
  if (!isRecord(value) || typeof value.key !== "string" || !TEMPLATE_KEY.test(value.key)) {
    throw new Error("承诺权益配置项编码无效")
  }
  if (!isStoreCardPerkKind(value.kind)) throw new Error("承诺权益类型无效")
  if (typeof value.title !== "string" || value.title.length < 1 || value.title.length > 80) {
    throw new Error("承诺权益名称无效")
  }
  if (!positiveInt(value.quantity) || value.quantity > 999) throw new Error("承诺权益份数无效")
  if (!positiveInt(value.claim_window_days) || value.claim_window_days > 3650) {
    throw new Error("承诺权益申请期限天数无效")
  }
  if (value.service_id !== null && !positiveInt(value.service_id)) {
    throw new Error("承诺权益适用服务编号无效")
  }
  return {
    key: value.key,
    kind: value.kind,
    title: value.title,
    quantity: value.quantity,
    claim_window_days: value.claim_window_days,
    service_id: value.service_id as number | null,
  }
}

export function parseStoreCardPerk(value: unknown): StoreCardPerk {
  if (!isRecord(value)) throw new Error("承诺权益响应格式无效")
  const template = parseStoreCardPerkTemplate({
    key: value.key,
    kind: value.kind,
    title: value.title,
    quantity: value.total_quantity,
    claim_window_days: value.claim_window_days,
    service_id: value.service_id,
  })
  if (!positiveInt(value.id) || !positiveInt(value.card_id) || !nonNegativeInt(value.claimed_quantity)
      || !nonNegativeInt(value.redeemed_quantity) || value.claimed_quantity > template.quantity
      || value.redeemed_quantity > value.claimed_quantity || !positiveInt(value.version)
      || typeof value.available_at !== "string" || typeof value.expires_at !== "string"
      || !(value.notified_at === null || typeof value.notified_at === "string")
      || typeof value.status !== "string" || !(value.status in STORE_CARD_PERK_STATUS_LABELS)) {
    throw new Error("承诺权益响应字段无效")
  }
  return {
    id: value.id,
    card_id: value.card_id,
    key: template.key,
    kind: template.kind,
    title: template.title,
    service_id: template.service_id,
    total_quantity: template.quantity,
    claimed_quantity: value.claimed_quantity,
    redeemed_quantity: value.redeemed_quantity,
    claim_window_days: template.claim_window_days,
    available_at: value.available_at,
    notified_at: value.notified_at as string | null,
    expires_at: value.expires_at,
    status: value.status,
    version: value.version,
    ...(value.event_id !== undefined ? { event_id: value.event_id as number } : {}),
  }
}

export function parseStoreCardPerkList(value: unknown): StoreCardPerk[] {
  if (!Array.isArray(value)) throw new Error("承诺权益列表响应格式无效")
  return value.map(parseStoreCardPerk)
}

export function parseStoreCardTier(value: unknown): StoreCardTier {
  if (!isRecord(value) || !positiveInt(value.id) || typeof value.name !== "string"
      || !positiveInt(value.version) || typeof value.opening_fen !== "number"
      || typeof value.minimum_renewal_fen !== "number" || typeof value.principal_ceiling_fen !== "number"
      || typeof value.price_rate !== "number" || !Array.isArray(value.eligible_service_ids)
      || !value.eligible_service_ids.every(positiveInt) || typeof value.enabled !== "boolean"
      || typeof value.review !== "string" || !Array.isArray(value.promised_perks)) {
    throw new Error("卡档响应格式无效")
  }
  return {
    id: value.id,
    name: value.name,
    version: value.version,
    opening_fen: value.opening_fen,
    minimum_renewal_fen: value.minimum_renewal_fen,
    principal_ceiling_fen: value.principal_ceiling_fen,
    price_rate: value.price_rate,
    eligible_service_ids: value.eligible_service_ids,
    promised_perks: value.promised_perks.map(parseStoreCardPerkTemplate),
    enabled: value.enabled,
    review: value.review,
  }
}

export function parseStoreCardTierList(value: unknown): StoreCardTier[] {
  if (!isRecord(value) || !Array.isArray(value.results)) throw new Error("卡档列表响应格式无效")
  return value.results.map(parseStoreCardTier)
}

export function normalizeStoreCardPerkTemplates(
  rows: StoreCardPerkTemplateDraft[],
): StoreCardPerkTemplateResult {
  if (rows.length > 20) return { ok: false, message: "承诺权益最多配置 20 项" }
  const seen = new Set<string>()
  const items: StoreCardPerkTemplate[] = []
  for (const [index, row] of rows.entries()) {
    const label = `第 ${index + 1} 项承诺权益`
    if (!TEMPLATE_KEY.test(row.key)) {
      return { ok: false, message: `${label}编码须以小写字母或数字开头，仅含小写字母、数字、短横线或下划线` }
    }
    if (seen.has(row.key)) return { ok: false, message: `承诺权益编码 ${row.key} 重复` }
    seen.add(row.key)
    if (!isStoreCardPerkKind(row.kind)) return { ok: false, message: `${label}类型须为赠礼、预约名额或赠陪` }
    if (typeof row.title !== "string" || !row.title.trim() || row.title.trim().length > 80) {
      return { ok: false, message: `${label}名称须为 1 至 80 字` }
    }
    if (!positiveInt(row.quantity) || row.quantity > 999) {
      return { ok: false, message: `${label}份数须为 1 至 999 的整数` }
    }
    const days = row.claim_window_days === undefined ? 180 : row.claim_window_days
    if (!positiveInt(days) || days > 3650) {
      return { ok: false, message: `${label}申请窗口天数须为 1 至 3650 的整数` }
    }
    const serviceId = row.service_id ?? null
    if (serviceId !== null && !positiveInt(serviceId)) {
      return { ok: false, message: `${label}适用服务编号须为正整数或留空` }
    }
    items.push({
      key: row.key, kind: row.kind, title: row.title.trim(), quantity: row.quantity,
      claim_window_days: days, service_id: serviceId,
    })
  }
  return { ok: true, items }
}
