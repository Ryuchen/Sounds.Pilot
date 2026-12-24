export type AdminIdentityKind = "platform" | "store"

export type LoginProfile = {
  id: string | number
  username?: string
  identity_type?: string
  [key: string]: unknown
}

export type LoginResult = {
  store_slug?: string
  identity_kind?: AdminIdentityKind
  requiresSms?: boolean
  requiresOTP?: boolean
  otpChallenge?: string
  smsChallenge?: string
  maskedPhone?: string
  requiresWechatBinding?: boolean
  bindToken?: string
  token?: string
  refresh?: string
  profile?: LoginProfile
}

export type PasswordLoginPayload = {
  username: string
  password: string
  identityKind?: AdminIdentityKind
  smsChallenge?: string
  smsCode?: string
  otpChallenge?: string
  otpCode?: string
  resend?: true
  verificationMethod?: "sms"
}

export type LoginFailureAction = "identity-ambiguous" | "store-ambiguous" | "message"

export function loginResultIdentity(
  result: Pick<LoginResult, "identity_kind" | "profile" | "store_slug">,
): AdminIdentityKind | null {
  if (result.identity_kind === "platform" || result.profile?.identity_type === "platform") return "platform"
  if (result.identity_kind === "store" || result.profile?.identity_type === "store" || result.store_slug) return "store"
  return null
}

export function normalizeChallengeResult(
  result: LoginResult,
  expected: AdminIdentityKind | null = null,
): LoginResult | null {
  const actual = loginResultIdentity(result)
  if (expected && actual && actual !== expected) return null
  return { ...result, identity_kind: actual ?? expected ?? "store" }
}

export function challengeIdentity(challenge: LoginResult): AdminIdentityKind {
  return loginResultIdentity(challenge) ?? "store"
}

export function resolveSubmitIdentity(
  challenge: LoginResult | null,
  ambiguous: boolean,
  selectedIdentity: AdminIdentityKind | "",
): AdminIdentityKind | null | undefined {
  if (challenge) return challengeIdentity(challenge)
  if (ambiguous) return selectedIdentity || null
  return undefined
}

export function buildPasswordLoginPayload(input: {
  mode: "submit" | "resend" | "switch-sms"
  username: string
  password: string
  smsCode: string
  challenge: LoginResult | null
  ambiguous: boolean
  selectedIdentity: AdminIdentityKind | ""
}): PasswordLoginPayload | null {
  const { mode, username, password, smsCode, challenge, ambiguous, selectedIdentity } = input
  if (mode === "submit") {
    const identity = resolveSubmitIdentity(challenge, ambiguous, selectedIdentity)
    if (identity === null) return null
    if (!challenge) return { username: username.trim(), password, identityKind: identity }
    return {
      username: username.trim(),
      password,
      identityKind: identity,
      smsChallenge: challenge.smsChallenge,
      smsCode: challenge.requiresOTP ? undefined : smsCode.trim(),
      otpChallenge: challenge.otpChallenge,
      otpCode: challenge.requiresOTP ? smsCode.trim() : undefined,
    }
  }
  if (!challenge) return null
  const identityKind = challengeIdentity(challenge)
  if (mode === "resend") {
    return {
      username: username.trim(),
      password,
      identityKind,
      smsChallenge: challenge.smsChallenge,
      resend: true,
    }
  }
  return {
    username: username.trim(),
    password,
    identityKind,
    verificationMethod: "sms",
  }
}

export function loginFailureAction(errorCode: string | undefined, hasChallenge: boolean): LoginFailureAction {
  if (hasChallenge) return "message"
  if (errorCode === "ADMIN_IDENTITY_AMBIGUOUS") return "identity-ambiguous"
  if (errorCode === "ADMIN_STORE_AMBIGUOUS") return "store-ambiguous"
  return "message"
}
