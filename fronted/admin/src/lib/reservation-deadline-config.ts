export const RESERVATION_SLOT_OPTIONS = [1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60] as const
export const MAX_RESERVATION_MINUTES = 43200
export const MAX_RESERVATION_VERSION = 2147483647

export interface ReservationDeadlineRules {
  confirmation_minutes: number | null
  payment_minutes: number | null
  version: number
  slot_minutes: number
  min_duration_minutes: number
  max_duration_minutes: number
  max_advance_days: number
}

export interface ReservationDeadlineInput {
  confirmation_minutes?: unknown
  payment_minutes?: unknown
  slot_minutes?: unknown
  min_duration_minutes?: unknown
  max_duration_minutes?: unknown
  max_advance_days?: unknown
}

export interface ReservationDeadlinePayload {
  confirmation_minutes: number
  payment_minutes: number
  slot_minutes: number
  min_duration_minutes: number
  max_duration_minutes: number
  max_advance_days: number
  version: number
}

const SLOT_ERROR = "预约时间粒度须选择规定的分钟档位"
const MIN_INTEGER_ERROR = "最短时长须为整数分钟"
const MIN_RULE_ERROR = "最短时长须不小于预约时间粒度且为粒度的整数倍"
const MAX_INTEGER_ERROR = "最长时长须为整数分钟"
const MAX_RULE_ERROR = `最长时长须不小于最短时长、不超过 ${MAX_RESERVATION_MINUTES} 分钟且为粒度的整数倍`
const ADVANCE_ERROR = "可提前天数须为 1–365 的整数"
const CONFIRMATION_ERROR = `确认时限须为 1–${MAX_RESERVATION_MINUTES} 的整数分钟`
const PAYMENT_ERROR = `付款时限须为 1–${MAX_RESERVATION_MINUTES} 的整数分钟`
const VERSION_ERROR = "当前配置版本无效，请重新加载后再保存"

function parseIntegerInput(input: unknown, message: string): number {
  let value: number
  if (typeof input === "string") {
    const trimmed = input.trim()
    if (!/^\d+$/.test(trimmed)) throw new Error(message)
    value = Number(trimmed)
  } else if (typeof input === "number") {
    value = input
  } else {
    throw new Error(message)
  }
  if (!Number.isSafeInteger(value)) throw new Error(message)
  return value
}

function parseDeadline(input: unknown, message: string): number {
  const value = parseIntegerInput(input, message)
  if (value < 1 || value > MAX_RESERVATION_MINUTES) throw new Error(message)
  return value
}

export function parseReservationVersionInput(input: unknown): number {
  if (
    typeof input === "number" &&
    Number.isInteger(input) &&
    input >= 0 &&
    input < MAX_RESERVATION_VERSION
  ) {
    return input
  }
  throw new Error(VERSION_ERROR)
}

export function buildReservationDeadlinePayload(
  input: ReservationDeadlineInput,
  currentVersion: unknown,
): ReservationDeadlinePayload {
  const source = input ?? {}
  const slot = parseIntegerInput(source.slot_minutes, SLOT_ERROR)
  if (!(RESERVATION_SLOT_OPTIONS as readonly number[]).includes(slot)) throw new Error(SLOT_ERROR)
  const minimum = parseIntegerInput(source.min_duration_minutes, MIN_INTEGER_ERROR)
  if (minimum < slot || minimum % slot !== 0) throw new Error(MIN_RULE_ERROR)
  const maximum = parseIntegerInput(source.max_duration_minutes, MAX_INTEGER_ERROR)
  if (maximum < minimum || maximum > MAX_RESERVATION_MINUTES || maximum % slot !== 0) {
    throw new Error(MAX_RULE_ERROR)
  }
  const advance = parseIntegerInput(source.max_advance_days, ADVANCE_ERROR)
  if (advance < 1 || advance > 365) throw new Error(ADVANCE_ERROR)
  return {
    confirmation_minutes: parseDeadline(source.confirmation_minutes, CONFIRMATION_ERROR),
    payment_minutes: parseDeadline(source.payment_minutes, PAYMENT_ERROR),
    slot_minutes: slot,
    min_duration_minutes: minimum,
    max_duration_minutes: maximum,
    max_advance_days: advance,
    version: parseReservationVersionInput(currentVersion),
  }
}
