export type RegistrationSmsData = {
  smsChallenge?: unknown
  maskedPhone?: unknown
  retryAfter?: unknown
  expiresIn?: unknown
}

export type RegistrationChallenge = {
  key: string
  phone: string
  maskedPhone: string
  resendAt: number
  expiresAt: number
}

export type RegistrationSuccess = {
  token: string
  refreshToken?: string
  userInfo: {
    id: string | number
    role?: string
    [key: string]: unknown
  }
}

export const REGISTRATION_PHONE_ERROR = "请填写有效的手机号"
export const REGISTRATION_SMS_CODE_ERROR = "请输入 6 位短信验证码"
export const REGISTRATION_USERNAME_ERROR = "登录账号须为 3–32 位字母、数字、点、下划线或短横线"
export const REGISTRATION_NICKNAME_ERROR = "昵称格式不正确"
export const REGISTRATION_PASSWORD_ERROR = "登录密码须为 8–128 位"
export const REGISTRATION_AGREEMENT_ERROR = "请先阅读并同意《隐私保护协议》"
export const REGISTRATION_UNKNOWN_ERROR = "注册结果尚未确认，请先使用该账号和密码登录核对，避免重复提交。"
export const REGISTRATION_EXPIRED_ERROR = "验证码已过期，请重新获取"

const SAFE_5XX_CODES = new Set([
  "WALLET_BOOK_WRITE_PAUSED",
  "DEFAULT_BOSS_TYPE_UNAVAILABLE",
  "STORE_CLOSURE_STATUS_UNAVAILABLE",
])

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null
}

function positiveSeconds(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : fallback
}

export function normalizeRegistrationPhone(value: string): string {
  return value.trim()
}

export function normalizeRegistrationUsername(value: string): string {
  return value.trim()
}

export function registrationPhoneError(value: string): string {
  return /^1[3-9][0-9]{9}$/.test(normalizeRegistrationPhone(value)) ? "" : REGISTRATION_PHONE_ERROR
}

export function registrationSmsCodeError(value: string): string {
  return /^[0-9]{6}$/.test(value.trim()) ? "" : REGISTRATION_SMS_CODE_ERROR
}

export function registrationUsernameError(value: string): string {
  return /^[A-Za-z0-9_.-]{3,32}$/.test(normalizeRegistrationUsername(value)) ? "" : REGISTRATION_USERNAME_ERROR
}

export function registrationNicknameError(value: string): string {
  return Array.from(value.trim()).length <= 50 ? "" : REGISTRATION_NICKNAME_ERROR
}

export function registrationPasswordError(value: string): string {
  const length = Array.from(value).length
  return length >= 8 && length <= 128 ? "" : REGISTRATION_PASSWORD_ERROR
}

export function registrationSmsChallenge(data: RegistrationSmsData | null | undefined): string {
  const value = data?.smsChallenge
  return typeof value === "string" && value.length === 36 ? value : ""
}

export function registrationMaskedPhone(data: RegistrationSmsData | null | undefined): string {
  const value = data?.maskedPhone
  return typeof value === "string" ? value.trim() : ""
}

export function registrationTiming(
  data: RegistrationSmsData | null | undefined,
  now: number,
): { resendAt: number; expiresAt: number } {
  return {
    resendAt: now + positiveSeconds(data?.retryAfter, 60) * 1000,
    expiresAt: now + positiveSeconds(data?.expiresIn, 300) * 1000,
  }
}

export function registrationSeconds(deadline: number, now: number): number {
  return Math.max(0, Math.ceil((deadline - now) / 1000))
}

export function registrationCountdown(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds))
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, "0")}`
}

export function registrationPayload(
  challenge: string,
  smsCode: string,
  username: string,
  nickname: string,
  password: string,
): Record<string, string> {
  return {
    smsChallenge: challenge,
    smsCode: smsCode.trim(),
    username: normalizeRegistrationUsername(username),
    nickname: nickname.trim(),
    password,
  }
}

export function registrationSuccess(value: unknown): value is RegistrationSuccess {
  if (!isRecord(value)) return false
  const { token, refreshToken, userInfo } = value
  if (typeof token !== "string" || !token) return false
  if (refreshToken !== undefined && typeof refreshToken !== "string") return false
  if (!isRecord(userInfo)) return false
  const { id, role } = userInfo
  if (typeof id !== "string" && typeof id !== "number") return false
  if (role !== undefined && typeof role !== "string") return false
  return true
}

export function registrationErrorCode(error: unknown): string {
  if (!isRecord(error)) return ""
  return typeof error.errorCode === "string" ? error.errorCode : ""
}

export function registrationOutcomeUncertain(error: unknown): boolean {
  if (!isRecord(error)) return true
  const status = typeof error.status === "number" ? error.status : 0
  if (status === 0) return true
  if (status < 500) return false
  return !SAFE_5XX_CODES.has(registrationErrorCode(error))
}
