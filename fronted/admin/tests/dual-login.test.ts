import assert from "node:assert/strict"
import { test } from "node:test"
import {
  buildPasswordLoginPayload,
  challengeIdentity,
  loginFailureAction,
  loginResultIdentity,
  normalizeChallengeResult,
  resolveSubmitIdentity,
  type LoginResult,
} from "../src/pages/dual-login.ts"

const storeSmsChallenge: LoginResult = {
  store_slug: "shenglang",
  requiresSms: true,
  smsChallenge: "signed-store-sms",
  maskedPhone: "138****0000",
}

test("两种身份消歧错误码只在账号密码步骤触发对应处理", () => {
  assert.equal(loginFailureAction("ADMIN_IDENTITY_AMBIGUOUS", false), "identity-ambiguous")
  assert.equal(loginFailureAction("ADMIN_STORE_AMBIGUOUS", false), "store-ambiguous")
  assert.equal(loginFailureAction("ADMIN_IDENTITY_AMBIGUOUS", true), "message")
  assert.equal(loginFailureAction("ADMIN_STORE_AMBIGUOUS", true), "message")
  assert.equal(loginFailureAction("SMS_CODE_EXPIRED", false), "message")
  assert.equal(loginFailureAction("OTP_INVALID", true), "message")
  assert.equal(loginFailureAction(undefined, false), "message")
})

test("同凭证消歧未选择身份时不能提交，选择后显式携带身份且不携带旧验证码", () => {
  assert.equal(
    buildPasswordLoginPayload({
      mode: "submit",
      username: "same-name",
      password: "password",
      smsCode: "123456",
      challenge: null,
      ambiguous: true,
      selectedIdentity: "",
    }),
    null,
  )
  assert.equal(resolveSubmitIdentity(null, true, ""), null)
  const store = buildPasswordLoginPayload({
    mode: "submit",
    username: " same-name ",
    password: "password",
    smsCode: "123456",
    challenge: null,
    ambiguous: true,
    selectedIdentity: "store",
  })
  assert.equal(store?.username, "same-name")
  assert.equal(store?.identityKind, "store")
  assert.equal("smsCode" in (store ?? {}), false)
  assert.equal("smsChallenge" in (store ?? {}), false)
  assert.equal("otpChallenge" in (store ?? {}), false)
  const platform = buildPasswordLoginPayload({
    mode: "submit",
    username: "same-name",
    password: "password",
    smsCode: "",
    challenge: null,
    ambiguous: true,
    selectedIdentity: "platform",
  })
  assert.equal(platform?.identityKind, "platform")
  const automatic = buildPasswordLoginPayload({
    mode: "submit",
    username: "unique-name",
    password: "password",
    smsCode: "",
    challenge: null,
    ambiguous: false,
    selectedIdentity: "platform",
  })
  assert.equal(automatic?.identityKind, undefined)
})

test("门店挑战补齐固定身份，平台挑战保持平台身份，响应换域时拒绝切换", () => {
  const storeChallenge = normalizeChallengeResult(storeSmsChallenge)
  assert.equal(storeChallenge?.identity_kind, "store")
  assert.equal(challengeIdentity(storeChallenge ?? {}), "store")
  const platformChallenge = normalizeChallengeResult({
    identity_kind: "platform",
    requiresSms: true,
    smsChallenge: "platform-sms-uuid",
  })
  assert.equal(platformChallenge?.identity_kind, "platform")
  assert.equal(challengeIdentity(platformChallenge ?? {}), "platform")
  assert.equal(normalizeChallengeResult(storeSmsChallenge, "platform"), null)
  assert.equal(normalizeChallengeResult(platformChallenge ?? {}, "store"), null)
  const storeResend = normalizeChallengeResult({ requiresSms: true, smsChallenge: "resend-signed" }, "store")
  assert.equal(storeResend?.identity_kind, "store")
})

test("二次验证中提交、重发和切换短信都使用挑战固定身份，忽略后续选择状态", () => {
  const storeOtp = normalizeChallengeResult({
    store_slug: "shenglang",
    requiresOTP: true,
    otpChallenge: "signed-store-otp",
  })
  assert.equal(storeOtp?.identity_kind, "store")
  const submit = buildPasswordLoginPayload({
    mode: "submit",
    username: "shenglang/admin",
    password: "password",
    smsCode: "654321",
    challenge: storeOtp,
    ambiguous: true,
    selectedIdentity: "platform",
  })
  assert.equal(submit?.identityKind, "store")
  assert.equal(submit?.otpChallenge, "signed-store-otp")
  assert.equal(submit?.otpCode, "654321")
  assert.equal(submit?.smsChallenge, undefined)
  assert.equal(submit?.smsCode, undefined)
  const storeSms = normalizeChallengeResult(storeSmsChallenge)
  assert.ok(storeSms)
  const resend = buildPasswordLoginPayload({
    mode: "resend",
    username: "shenglang/admin",
    password: "password",
    smsCode: "111111",
    challenge: storeSms,
    ambiguous: true,
    selectedIdentity: "platform",
  })
  assert.equal(resend?.identityKind, "store")
  assert.equal(resend?.smsChallenge, "signed-store-sms")
  assert.equal(resend?.resend, true)
  assert.equal("smsCode" in (resend ?? {}), false)
  const switched = buildPasswordLoginPayload({
    mode: "switch-sms",
    username: "shenglang/admin",
    password: "password",
    smsCode: "111111",
    challenge: storeOtp,
    ambiguous: true,
    selectedIdentity: "platform",
  })
  assert.equal(switched?.identityKind, "store")
  assert.equal(switched?.verificationMethod, "sms")
  assert.equal("smsCode" in (switched ?? {}), false)
  assert.equal("otpCode" in (switched ?? {}), false)
  const platformSwitch = buildPasswordLoginPayload({
    mode: "switch-sms",
    username: "plat",
    password: "password",
    smsCode: "",
    challenge: normalizeChallengeResult({
      identity_kind: "platform",
      requiresOTP: true,
      otpChallenge: "platform-otp-uuid",
    }),
    ambiguous: false,
    selectedIdentity: "",
  })
  assert.equal(platformSwitch?.identityKind, "platform")
})

test("成功回包按身份校验，未标明身份时保持兼容", () => {
  assert.equal(loginResultIdentity({ identity_kind: "platform" }), "platform")
  assert.equal(loginResultIdentity({ profile: { id: "platform-id", identity_type: "platform" } }), "platform")
  assert.equal(loginResultIdentity({ store_slug: "xinan", profile: { id: 7 } }), "store")
  assert.equal(loginResultIdentity({ profile: { id: 7 } }), null)
})
