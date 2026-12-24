export type RecoverySmsData = {
  smsChallenge?: unknown
  retryAfter?: unknown
  expiresIn?: unknown
}

export type RecoveryChallenge = {
  key: string
  phone: string
  resendAt: number
  expiresAt: number
}

export const RECOVERY_PASSWORD_MIN = 8
export const RECOVERY_PASSWORD_MAX = 128
export const RECOVERY_PHONE_ERROR = "请填写有效的手机号"
export const RECOVERY_SMS_CODE_ERROR = "请输入 6 位短信验证码"
export const RECOVERY_PASSWORD_ERROR = "登录密码须为 8–128 位"
export const RECOVERY_CONFIRM_ERROR = "两次输入的密码不一致"

export function normalizeRecoveryPhone(value: string): string {
  return value.trim()
}

export function validRecoveryPhone(value: string): boolean {
  return /^[0-9]{5,20}$/.test(normalizeRecoveryPhone(value))
}

export function recoveryPhoneError(value: string): string {
  return validRecoveryPhone(value) ? "" : RECOVERY_PHONE_ERROR
}

export function recoverySmsCodeError(value: string): string {
  return /^[0-9]{6}$/.test(value.trim()) ? "" : RECOVERY_SMS_CODE_ERROR
}

export function recoveryPasswordError(password: string, confirmation: string): string {
  const length = Array.from(password).length
  if (length < RECOVERY_PASSWORD_MIN || length > RECOVERY_PASSWORD_MAX) return RECOVERY_PASSWORD_ERROR
  return password === confirmation ? "" : RECOVERY_CONFIRM_ERROR
}

export function recoverySmsChallenge(data: RecoverySmsData | null | undefined): string {
  const value = data?.smsChallenge
  return typeof value === "string" && value.length === 36 ? value : ""
}

function positiveSeconds(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : fallback
}

export function recoveryTiming(
  data: RecoverySmsData | null | undefined,
  now: number,
): { resendAt: number; expiresAt: number } {
  return {
    resendAt: now + positiveSeconds(data?.retryAfter, 60) * 1000,
    expiresAt: now + positiveSeconds(data?.expiresIn, 300) * 1000,
  }
}

export function recoverySeconds(deadline: number, now: number): number {
  return Math.max(0, Math.ceil((deadline - now) / 1000))
}

export function recoveryCountdown(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds))
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, "0")}`
}

export function recoveryResetPayload(
  challenge: string,
  smsCode: string,
  password: string,
  otpCode: string,
): Record<string, string> {
  const payload: Record<string, string> = {
    smsChallenge: challenge,
    smsCode: smsCode.trim(),
    password,
  }
  const otp = otpCode.trim()
  if (otp) payload.otpCode = otp
  return payload
}
