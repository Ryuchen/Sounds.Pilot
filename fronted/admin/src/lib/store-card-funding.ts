import {
  ApiError,
  HUNDREDTH_COIN_UNIT,
  formatPilotCoin,
  formatRmbFen,
  getSession,
  getStoreSlug,
  parseRmbFen,
  privateMediaTicket,
  sessionChangedError,
  type SessionUser,
} from "@pilot/shared"

export const STORE_CARD_FUNDING_PATH = "store-card-funding"
export const STORE_CARD_REGISTRAR_ROLE = "store_card_bank_registrar"
export const STORE_CARD_REGISTER_PERMISSION = "store_card_cash:register"
export const STORE_CARD_VERIFIER_ROLE = "store_card_cash_verifier"
export const STORE_CARD_VERIFY_PERMISSION = "store_card_cash:verify"

/** Mirrors wallet.money: 1 yuan = 10 store coins = 100 fen, coins stored in hundredths. */
export const STORE_CARD_COIN_HUNDREDTHS_PER_FEN = 10
export const STORE_CARD_MAX_PAID_FEN = 2_147_483_647
export const STORE_CARD_PROOF_MAX_BYTES = 5 * 1024 * 1024
const STORE_CARD_MAX_VERSION = 2_147_483_647
const RECIPIENT_REF = /^[A-Za-z0-9_.:-]{1,128}$/
const RMB_INPUT = /^\d+(?:\.\d{1,2})?$/
const PROOF_TYPES = new Set(["image/jpeg", "image/png", "image/webp"])

export type StoreCardBankSettlement = "RECEIVED" | "REVERSED"
export type StoreCardProofStatus = "PENDING" | "VERIFIED" | "REVERSED"
export type StoreCardOrderKind = "OPENING" | "RENEWAL"
export type StoreCardHistoryStatus = "VERIFIED" | "REVIEW_REQUIRED"

export type StoreCardBankVerification = {
  id: number
  status: StoreCardProofStatus
  receipt_version: number
  trade_no: string
  bank_entry_id: number
  purchase_order_id: number | null
  verified_by_id: number | null
  verified_cycle: number | null
  verified_at: string | null
  reversed_at: string | null
  policy_version: number | null
  credit_id: number | null
}

export type StoreCardBankEntry = {
  id: number
  trade_no: string
  recipient_ref: string
  paid_fen: number
  currency: "CNY"
  settled_at: string
  settlement: StoreCardBankSettlement
  version: number
  purchase_reference: string
  reverses_trade_no: string | null
  content_sha256: string
  proof_image_url: string
  recorded_by_id: number
  recorded_cycle: number
  recorded_at: string
  checked_by_id: number | null
  checked_cycle: number | null
  checked_at: string | null
  recorded_reversal_fen: number | null
  checked_reversal_fen: number | null
  /** Absent for the registrar API; null or an object for the verifier API. */
  verification?: StoreCardBankVerification | null
}

export type StoreCardPurchaseOrder = {
  id: number
  order_no: string
  kind: StoreCardOrderKind
  boss_id: number
  boss_cycle: number
  product_id: number
  product_version: number
  card_id: number | null
  expected_fen: number
  created_at: string
  created_by_id: number
  created_cycle: number
}

export type StoreCardHistoryItem = {
  credit_id: number | null
  kind: StoreCardOrderKind
  recorded_at: string
  status: StoreCardHistoryStatus
  credited_hundredths: number | null
}

export type StoreCardCreditResult = {
  id: number
  receipt_id: number
  card_id: number
  trade_no: string
  kind: StoreCardOrderKind
  paid_fen: number
  purchase_order_id: number
  cash_proof_id: number
  receipt_version: number
  operator_id: number
  operator_cycle: number
  client_request_id: string
  coin_units_per_coin: typeof HUNDREDTH_COIN_UNIT
  principal_before: number
  credited: number
  principal_after: number
}

export type StoreCardCheck =
  | { ok: true }
  | { ok: false; reason: string }

export type ProofImageLike = {
  name: string
  size: number
  type: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function roleCodes(user: SessionUser | null | undefined): string[] {
  if (!Array.isArray(user?.roles)) return []
  return user.roles.flatMap((role) =>
    typeof role?.code === "string" ? [role.code] : [],
  )
}

function hasPermission(
  user: SessionUser | null | undefined,
  permission: string,
): boolean {
  return (
    Array.isArray(user?.permissions) && user.permissions.includes(permission)
  )
}

export function canRegisterStoreCardBank(
  user: SessionUser | null | undefined,
): boolean {
  return (
    roleCodes(user).includes(STORE_CARD_REGISTRAR_ROLE) &&
    hasPermission(user, STORE_CARD_REGISTER_PERMISSION)
  )
}

export function canVerifyStoreCardBank(
  user: SessionUser | null | undefined,
): boolean {
  return (
    roleCodes(user).includes(STORE_CARD_VERIFIER_ROLE) &&
    hasPermission(user, STORE_CARD_VERIFY_PERMISSION)
  )
}

export function canUseStoreCardFunding(
  user: SessionUser | null | undefined,
): boolean {
  return canRegisterStoreCardBank(user) || canVerifyStoreCardBank(user)
}

export function storeCardFundingScope(
  user: SessionUser | null,
  sessionId: string,
  revision: number,
  storeSlug: string,
): string {
  const roles = roleCodes(user).sort()
  const permissions = Array.isArray(user?.permissions)
    ? [...user.permissions].sort()
    : []
  return JSON.stringify([
    storeSlug,
    sessionId,
    revision,
    user?.id ?? null,
    user?.is_superuser === true,
    roles,
    permissions,
  ])
}

export function assertStoreCardScope(scopeKey: string): void {
  const session = getSession("admin")
  const current = storeCardFundingScope(
    session.user,
    session.sessionId,
    session.revision,
    getStoreSlug(),
  )
  if (current !== scopeKey) throw sessionChangedError()
}

export function normalizeTradeNo(value: string): string | null {
  const trimmed = value.trim()
  return trimmed.length >= 1 && trimmed.length <= 64 ? trimmed : null
}

export function normalizeOrderNo(value: string): string | null {
  const trimmed = value.trim()
  return trimmed.length >= 1 && trimmed.length <= 64 ? trimmed : null
}

export function normalizeRecipientRef(value: string): string | null {
  const trimmed = value.trim()
  return RECIPIENT_REF.test(trimmed) ? trimmed : null
}

export function parseRmbFenInput(value: string): number | null {
  const trimmed = value.trim()
  if (!RMB_INPUT.test(trimmed)) return null
  const fen = parseRmbFen(trimmed)
  if (
    !Number.isSafeInteger(fen) ||
    fen <= 0 ||
    fen > STORE_CARD_MAX_PAID_FEN
  )
    return null
  return fen
}

export function parsePositiveIdInput(value: string): number | null {
  const trimmed = value.trim()
  if (!/^[1-9]\d*$/.test(trimmed)) return null
  const parsed = Number(trimmed)
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
}

export function parseVersionInput(value: string): number | null {
  const parsed = parsePositiveIdInput(value)
  return parsed !== null && parsed <= STORE_CARD_MAX_VERSION ? parsed : null
}

export function settledAtToIso(value: string): string | null {
  const trimmed = value.trim()
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?$/.test(trimmed)) {
    return null
  }
  const date = new Date(trimmed)
  return Number.isFinite(date.getTime()) ? date.toISOString() : null
}

export function validateProofImage(file: ProofImageLike | null): string {
  if (!file) return "请选择银行原凭证图片"
  if (file.size <= 0) return "银行原凭证图片为空"
  if (file.size > STORE_CARD_PROOF_MAX_BYTES)
    return "银行原凭证图片不能超过 5MB"
  if (file.type && !PROOF_TYPES.has(file.type.toLowerCase())) {
    return "仅支持 JPG、PNG 或 WebP 图片"
  }
  return ""
}

export function creditedHundredthsFromFen(fen: number): number | null {
  if (
    !Number.isSafeInteger(fen) ||
    fen <= 0 ||
    fen > STORE_CARD_MAX_PAID_FEN
  )
    return null
  const hundredths = fen * STORE_CARD_COIN_HUNDREDTHS_PER_FEN
  return Number.isSafeInteger(hundredths) ? hundredths : null
}

export function storeCardRmbDetail(fen: unknown): string {
  return typeof fen === "number" &&
    Number.isSafeInteger(fen) &&
    fen >= 0 &&
    fen <= STORE_CARD_MAX_PAID_FEN
    ? `¥${formatRmbFen(fen)}（${fen} 分）`
    : "—"
}

export function storeCardCoinText(
  hundredths: unknown,
  unit: string,
): string {
  return typeof hundredths === "number" &&
    Number.isSafeInteger(hundredths) &&
    hundredths >= 0
    ? `${formatPilotCoin(hundredths, HUNDREDTH_COIN_UNIT)} ${unit}`
    : "—"
}

export function bankSettlementLabel(value: unknown): string {
  if (value === "RECEIVED") return "银行到账"
  if (value === "REVERSED") return "银行冲正"
  return "状态待核对"
}

export function storeCardOrderKindLabel(value: unknown): string {
  if (value === "OPENING") return "开卡"
  if (value === "RENEWAL") return "续充"
  return "用途待核对"
}

export function storeCardProofStatusLabel(value: unknown): string {
  if (value === "PENDING") return "待核对"
  if (value === "VERIFIED") return "已核实"
  if (value === "REVERSED") return "已冲正"
  return "状态待核对"
}

export function storeCardHistoryStatusLabel(value: unknown): string {
  if (value === "VERIFIED") return "已核实"
  if (value === "REVIEW_REQUIRED") return "待核对"
  return "状态待核对"
}

function sameAccount(left: unknown, right: unknown): boolean {
  return (
    (typeof left === "number" || typeof left === "string") &&
    (typeof right === "number" || typeof right === "string") &&
    String(left) === String(right)
  )
}

function ok(): StoreCardCheck {
  return { ok: true }
}

function fail(reason: string): StoreCardCheck {
  return { ok: false, reason }
}

export function storeCardBankVerifyCheck(
  entry: StoreCardBankEntry,
  order: StoreCardPurchaseOrder | null,
  userId: string | number,
): StoreCardCheck {
  if (entry.settlement !== "RECEIVED")
    return fail("请选择银行到账流水，冲正流水须单独核对")
  if (entry.currency !== "CNY") return fail("仅支持人民币银行流水")
  if (
    (entry.recorded_reversal_fen !== null &&
      entry.recorded_reversal_fen > 0) ||
    (entry.checked_reversal_fen !== null && entry.checked_reversal_fen > 0)
  )
    return fail("本笔到账已有冲正登记，不可核证入账")
  if (entry.version !== 1)
    return fail("银行原流水版本已变化，请重新读取")
  if (sameAccount(entry.recorded_by_id, userId))
    return fail("银行登记和核证须由两名不同经办办理")
  if (entry.verification === undefined)
    return fail("当前记录未返回核证信息，请按核证员角色重新读取")
  if (entry.verification !== null)
    return fail("本笔到账已有核证记录，请按原流水状态核对")
  if (entry.purchase_reference.trim() === "")
    return fail("银行原流水未登记用途单号，不能关联本店购卡原单")
  if (!order)
    return fail("请先读取银行用途单号对应的本店购卡原单")
  if (order.order_no !== entry.purchase_reference)
    return fail("购卡原单号与银行原流水用途单号不一致")
  if (order.expected_fen !== entry.paid_fen)
    return fail("购卡原单应收金额与银行实收金额不一致")
  return ok()
}

export function storeCardReversalVerifyCheck(
  entry: StoreCardBankEntry,
  userId: string | number,
): StoreCardCheck {
  if (entry.settlement !== "REVERSED")
    return fail("请选择银行冲正流水，到账流水须单独核证")
  if (!entry.reverses_trade_no)
    return fail("银行冲正未关联原到账流水")
  if (entry.version !== 1)
    return fail("该银行冲正已核对或版本已变化，请重新读取")
  if (entry.checked_by_id !== null)
    return fail("该银行冲正已有核对记录，请按原流水状态核对")
  if (sameAccount(entry.recorded_by_id, userId))
    return fail("银行登记和核证须由两名不同经办办理")
  return ok()
}

export function storeCardCreditPostCheck(
  entry: StoreCardBankEntry,
  order: StoreCardPurchaseOrder | null,
  userId: string | number,
): StoreCardCheck {
  if (entry.settlement !== "RECEIVED")
    return fail("只有银行到账流水可办理入卡")
  if (
    (entry.recorded_reversal_fen !== null &&
      entry.recorded_reversal_fen > 0) ||
    (entry.checked_reversal_fen !== null && entry.checked_reversal_fen > 0)
  )
    return fail("本笔到账已登记银行冲正，暂不能入卡")
  const verification = entry.verification
  if (!verification)
    return fail("实收回执尚未关联本店原单并完成核证")
  if (verification.status === "REVERSED") {
    return fail(
      verification.credit_id !== null
        ? `本笔流水已入卡（入账凭证 #${verification.credit_id}）并已冲正，不可重复入卡`
        : "本笔实收已冲正，不可入卡",
    )
  }
  if (verification.status !== "VERIFIED")
    return fail("实收回执尚未核证")
  if (verification.credit_id !== null)
    return fail(`本笔流水已入卡（入账凭证 #${verification.credit_id}），不可重复入卡`)
  if (verification.verified_by_id === null)
    return fail("实收回执未返回核证经办")
  if (!sameAccount(verification.verified_by_id, userId))
    return fail("须由本笔原核证经办入账")
  if (verification.policy_version === null)
    return fail("发卡许可配置版本未返回，不能入卡")
  if (!order)
    return fail("请先读取本笔用途对应的本店购卡原单")
  if (order.id !== verification.purchase_order_id)
    return fail("购卡原单与实收核证不一致")
  if (order.order_no !== entry.purchase_reference)
    return fail("购卡原单号与银行原流水用途单号不一致")
  if (order.expected_fen !== entry.paid_fen)
    return fail("购卡原单应收金额与银行实收金额不一致")
  return ok()
}

export function storeCardCreditRequestSignature(
  entry: StoreCardBankEntry,
): string | null {
  const verification = entry.verification
  if (
    !verification ||
    verification.status !== "VERIFIED" ||
    verification.credit_id !== null ||
    verification.policy_version === null
  )
    return null
  return JSON.stringify([
    entry.trade_no,
    entry.paid_fen,
    entry.purchase_reference,
    entry.content_sha256,
    verification.id,
    verification.receipt_version,
    verification.policy_version,
    verification.purchase_order_id,
  ])
}

export function storeCardWriteBlockedReason(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null
  if (
    (error.status === 403 && /需要本店店存卡/.test(error.message)) ||
    /店存卡发卡尚未开放/.test(error.message)
  ) {
    return `${error.message}；页面已停止写入，请核对门店开关与角色授权后刷新页面。`
  }
  return null
}

export function storeCardWriteUncertain(
  error: unknown,
  requestSent: boolean,
): boolean {
  if (!requestSent) return false
  if (error instanceof ApiError) {
    return (
      error.status === 0 ||
      error.status === 408 ||
      error.status === 429 ||
      error.status >= 500
    )
  }
  return true
}

function invalidResponse(): Error {
  return new Error("店存卡收款响应格式异常，已停止展示，请重试。")
}

function positiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
}

function nonNegativeInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function nonEmptyText(value: unknown): value is string {
  return typeof value === "string" && value.length > 0
}

function dateText(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.trim() !== "" &&
    Number.isFinite(Date.parse(value))
  )
}

function nullableDate(value: unknown): string | null {
  if (value === null) return null
  if (!dateText(value)) throw invalidResponse()
  return value
}

function nullableId(value: unknown): number | null {
  if (value === null) return null
  if (!positiveInt(value)) throw invalidResponse()
  return value
}

function isOrderKind(value: unknown): value is StoreCardOrderKind {
  return value === "OPENING" || value === "RENEWAL"
}

function parseProofStatus(value: unknown): StoreCardProofStatus {
  if (value === "PENDING" || value === "VERIFIED" || value === "REVERSED")
    return value
  throw invalidResponse()
}

export function parseStoreCardVerification(
  value: unknown,
): StoreCardBankVerification {
  if (!isRecord(value)) throw invalidResponse()
  const {
    id,
    status,
    receipt_version,
    trade_no,
    bank_entry_id,
    purchase_order_id,
    verified_by_id,
    verified_cycle,
    verified_at,
    reversed_at,
    policy_version,
    credit_id,
  } = value
  if (
    !positiveInt(id) ||
    !positiveInt(receipt_version) ||
    !nonEmptyText(trade_no) ||
    trade_no.length > 64 ||
    !positiveInt(bank_entry_id) ||
    !(purchase_order_id === null || positiveInt(purchase_order_id)) ||
    !(verified_by_id === null || positiveInt(verified_by_id)) ||
    !(verified_cycle === null || positiveInt(verified_cycle)) ||
    !(policy_version === null || positiveInt(policy_version)) ||
    !(credit_id === null || positiveInt(credit_id))
  )
    throw invalidResponse()
  return {
    id,
    status: parseProofStatus(status),
    receipt_version,
    trade_no,
    bank_entry_id,
    purchase_order_id: nullableId(purchase_order_id),
    verified_by_id: nullableId(verified_by_id),
    verified_cycle: nullableId(verified_cycle),
    verified_at: nullableDate(verified_at),
    reversed_at: nullableDate(reversed_at),
    policy_version: nullableId(policy_version),
    credit_id: nullableId(credit_id),
  }
}

export function parseStoreCardBankEntry(value: unknown): StoreCardBankEntry {
  if (!isRecord(value)) throw invalidResponse()
  const {
    id,
    trade_no,
    recipient_ref,
    paid_fen,
    currency,
    settled_at,
    settlement,
    version,
    purchase_reference,
    reverses_trade_no,
    content_sha256,
    proof_image_url,
    recorded_by_id,
    recorded_cycle,
    recorded_at,
    checked_by_id,
    checked_cycle,
    checked_at,
    recorded_reversal_fen,
    checked_reversal_fen,
    verification,
  } = value
  if (
    !positiveInt(id) ||
    !nonEmptyText(trade_no) ||
    trade_no.length > 64 ||
    !nonEmptyText(recipient_ref) ||
    !RECIPIENT_REF.test(recipient_ref) ||
    !positiveInt(paid_fen) ||
    paid_fen > STORE_CARD_MAX_PAID_FEN ||
    currency !== "CNY" ||
    !dateText(settled_at) ||
    (settlement !== "RECEIVED" && settlement !== "REVERSED") ||
    !positiveInt(version) ||
    typeof purchase_reference !== "string" ||
    purchase_reference.length > 64 ||
    typeof content_sha256 !== "string" ||
    !/^[0-9a-f]{64}$/.test(content_sha256) ||
    typeof proof_image_url !== "string" ||
    privateMediaTicket(proof_image_url) === null ||
    !positiveInt(recorded_by_id) ||
    !positiveInt(recorded_cycle) ||
    !dateText(recorded_at) ||
    !(checked_by_id === null || positiveInt(checked_by_id)) ||
    !(checked_cycle === null || positiveInt(checked_cycle)) ||
    !(checked_at === null || dateText(checked_at))
  )
    throw invalidResponse()
  const parsedSettlement: StoreCardBankSettlement =
    settlement === "REVERSED" ? "REVERSED" : "RECEIVED"
  if (parsedSettlement === "REVERSED") {
    if (typeof reverses_trade_no !== "string" || reverses_trade_no.length === 0)
      throw invalidResponse()
    if (purchase_reference !== "") throw invalidResponse()
  } else if (reverses_trade_no !== null) {
    throw invalidResponse()
  }
  if (
    parsedSettlement === "RECEIVED" &&
    (!nonNegativeInt(recorded_reversal_fen) ||
      !nonNegativeInt(checked_reversal_fen))
  )
    throw invalidResponse()
  let parsedVerification: StoreCardBankVerification | null | undefined
  if (verification !== undefined) {
    parsedVerification =
      verification === null
        ? null
        : parseStoreCardVerification(verification)
  }
  return {
    id,
    trade_no,
    recipient_ref,
    paid_fen,
    currency: "CNY",
    settled_at,
    settlement: parsedSettlement,
    version,
    purchase_reference,
    reverses_trade_no:
      typeof reverses_trade_no === "string" ? reverses_trade_no : null,
    content_sha256,
    proof_image_url,
    recorded_by_id,
    recorded_cycle,
    recorded_at,
    checked_by_id: nullableId(checked_by_id),
    checked_cycle: nullableId(checked_cycle),
    checked_at: nullableDate(checked_at),
    recorded_reversal_fen:
      typeof recorded_reversal_fen === "number" ? recorded_reversal_fen : null,
    checked_reversal_fen:
      typeof checked_reversal_fen === "number" ? checked_reversal_fen : null,
    verification: parsedVerification,
  }
}

export function parseStoreCardPurchaseOrder(
  value: unknown,
): StoreCardPurchaseOrder {
  if (!isRecord(value)) throw invalidResponse()
  const {
    id,
    order_no,
    kind,
    boss_id,
    boss_cycle,
    product_id,
    product_version,
    card_id,
    expected_fen,
    created_at,
    created_by_id,
    created_cycle,
  } = value
  if (
    !positiveInt(id) ||
    !nonEmptyText(order_no) ||
    order_no.length > 64 ||
    !isOrderKind(kind) ||
    !positiveInt(boss_id) ||
    !positiveInt(boss_cycle) ||
    !positiveInt(product_id) ||
    !positiveInt(product_version) ||
    !(card_id === null || positiveInt(card_id)) ||
    !positiveInt(expected_fen) ||
    expected_fen > STORE_CARD_MAX_PAID_FEN ||
    !dateText(created_at) ||
    !positiveInt(created_by_id) ||
    !positiveInt(created_cycle)
  )
    throw invalidResponse()
  if ((kind === "OPENING") !== (card_id === null)) throw invalidResponse()
  return {
    id,
    order_no,
    kind,
    boss_id,
    boss_cycle,
    product_id,
    product_version,
    card_id: nullableId(card_id),
    expected_fen,
    created_at,
    created_by_id,
    created_cycle,
  }
}

export function parseStoreCardHistory(
  value: unknown,
): StoreCardHistoryItem[] {
  if (!Array.isArray(value)) throw invalidResponse()
  return value.map((item) => {
    if (!isRecord(item)) throw invalidResponse()
    const { credit_id, kind, recorded_at, status, credited_hundredths } = item
    if (
      !(credit_id === null || positiveInt(credit_id)) ||
      !isOrderKind(kind) ||
      !dateText(recorded_at) ||
      (status !== "VERIFIED" && status !== "REVIEW_REQUIRED") ||
      !(credited_hundredths === null || nonNegativeInt(credited_hundredths))
    )
      throw invalidResponse()
    if (status === "VERIFIED" && credited_hundredths === null)
      throw invalidResponse()
    if (status === "REVIEW_REQUIRED" && credited_hundredths !== null)
      throw invalidResponse()
    const parsedStatus: StoreCardHistoryStatus =
      status === "VERIFIED" ? "VERIFIED" : "REVIEW_REQUIRED"
    return {
      credit_id: nullableId(credit_id),
      kind,
      recorded_at,
      status: parsedStatus,
      credited_hundredths:
        typeof credited_hundredths === "number" ? credited_hundredths : null,
    }
  })
}

export function parseStoreCardCreditResult(
  value: unknown,
): StoreCardCreditResult {
  if (!isRecord(value)) throw invalidResponse()
  const {
    id,
    receipt_id,
    card_id,
    trade_no,
    kind,
    paid_fen,
    purchase_order_id,
    cash_proof_id,
    receipt_version,
    operator_id,
    operator_cycle,
    client_request_id,
    coin_units_per_coin,
    principal_before,
    credited,
    principal_after,
  } = value
  if (
    !positiveInt(id) ||
    !positiveInt(receipt_id) ||
    !positiveInt(card_id) ||
    !nonEmptyText(trade_no) ||
    trade_no.length > 64 ||
    !isOrderKind(kind) ||
    !positiveInt(paid_fen) ||
    paid_fen > STORE_CARD_MAX_PAID_FEN ||
    !positiveInt(purchase_order_id) ||
    !positiveInt(cash_proof_id) ||
    !positiveInt(receipt_version) ||
    !positiveInt(operator_id) ||
    !positiveInt(operator_cycle) ||
    !nonEmptyText(client_request_id) ||
    client_request_id.length > 64 ||
    coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
    !nonNegativeInt(principal_before) ||
    !positiveInt(credited) ||
    !nonNegativeInt(principal_after)
  )
    throw invalidResponse()
  if (
    credited !== paid_fen * STORE_CARD_COIN_HUNDREDTHS_PER_FEN ||
    principal_after !== principal_before + credited
  )
    throw invalidResponse()
  return {
    id,
    receipt_id,
    card_id,
    trade_no,
    kind,
    paid_fen,
    purchase_order_id,
    cash_proof_id,
    receipt_version,
    operator_id,
    operator_cycle,
    client_request_id,
    coin_units_per_coin: HUNDREDTH_COIN_UNIT,
    principal_before,
    credited,
    principal_after,
  }
}
