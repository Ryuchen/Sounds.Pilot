import { useEffect, useRef, useState, type FormEvent } from "react"
import { ArrowLeft, ArrowRight } from "lucide-react"
import { AccountLoginError, AccountLoginField, getSession, getStoreSlug } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Input } from "@pilot/shared/ui/input"
import { api } from "./ui"
import {
  REGISTRATION_AGREEMENT_ERROR,
  REGISTRATION_EXPIRED_ERROR,
  REGISTRATION_UNKNOWN_ERROR,
  normalizeRegistrationPhone,
  normalizeRegistrationUsername,
  registrationCountdown,
  registrationErrorCode,
  registrationMaskedPhone,
  registrationNicknameError,
  registrationOutcomeUncertain,
  registrationPasswordError,
  registrationPayload,
  registrationPhoneError,
  registrationSeconds,
  registrationSmsChallenge,
  registrationSmsCodeError,
  registrationSuccess,
  registrationTiming,
  registrationUsernameError,
  type RegistrationChallenge,
  type RegistrationSmsData,
  type RegistrationSuccess,
} from "./boss-registration-rules"

type BossRegistrationFormProps = {
  agreed: boolean
  onRequireAgreement: () => void
  onCancel: () => void
  onLogin: (username: string, password: string) => void
  onRegistered: (data: RegistrationSuccess) => void
}

function focusElement(element: HTMLElement | null) {
  if (element && typeof element.focus === "function") element.focus()
}

function errorMessage(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message.trim() ? cause.message : fallback
}

function smsButtonLabel(busy: boolean, seconds: number, expired: boolean): string {
  if (busy) return "发送中…"
  if (seconds > 0) return `${seconds} 秒`
  return expired ? "重新获取验证码" : "重新发送"
}

export function BossRegistrationForm({
  agreed,
  onRequireAgreement,
  onCancel,
  onLogin,
  onRegistered,
}: BossRegistrationFormProps) {
  const [phone, setPhone] = useState("")
  const [smsCode, setSmsCode] = useState("")
  const [username, setUsername] = useState("")
  const [nickname, setNickname] = useState("")
  const [password, setPassword] = useState("")
  const [challenge, setChallenge] = useState<RegistrationChallenge | null>(null)
  const [smsNotice, setSmsNotice] = useState("")
  const [error, setError] = useState("")
  const [smsBusy, setSmsBusy] = useState(false)
  const [submitBusy, setSubmitBusy] = useState(false)
  const [uncertain, setUncertain] = useState(false)
  const [now, setNow] = useState(0)
  const generation = useRef(0)
  const mounted = useRef(true)
  const abortRef = useRef<AbortController | null>(null)
  const smsBusyRef = useRef(false)
  const submitBusyRef = useRef(false)
  const phoneRef = useRef<HTMLInputElement>(null)
  const smsCodeRef = useRef<HTMLInputElement>(null)
  const usernameRef = useRef<HTMLInputElement>(null)
  const nicknameRef = useRef<HTMLInputElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)

  const challengeKey = challenge?.key || ""
  const expiresLeft = challenge ? registrationSeconds(challenge.expiresAt, now) : 0
  const resendIn = challenge ? registrationSeconds(challenge.resendAt, now) : 0
  const expired = !!challenge && expiresLeft <= 0
  const resendActive = resendIn > 0

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      generation.current += 1
      const controller = abortRef.current
      abortRef.current = null
      smsBusyRef.current = false
      submitBusyRef.current = false
      controller?.abort()
    }
  }, [])

  useEffect(() => {
    focusElement(phoneRef.current)
  }, [])

  useEffect(() => {
    if (challengeKey) focusElement(smsCodeRef.current)
  }, [challengeKey])

  useEffect(() => {
    if (!challenge || (expired && !resendActive)) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [challenge, expired, resendActive])

  function isCurrent(token: number, revision: number, store: string): boolean {
    return mounted.current && generation.current === token &&
      getSession("boss").revision === revision && getStoreSlug() === store
  }

  function invalidatePending() {
    generation.current += 1
    const controller = abortRef.current
    abortRef.current = null
    smsBusyRef.current = false
    submitBusyRef.current = false
    controller?.abort()
    if (!mounted.current) return
    setSmsBusy(false)
    setSubmitBusy(false)
  }

  function release(kind: "sms" | "submit", controller: AbortController) {
    if (abortRef.current !== controller) return
    abortRef.current = null
    if (kind === "sms") smsBusyRef.current = false
    else submitBusyRef.current = false
    if (!mounted.current) return
    if (kind === "sms") setSmsBusy(false)
    else setSubmitBusy(false)
  }

  function requireAgreement(): boolean {
    if (agreed) return true
    setError(REGISTRATION_AGREEMENT_ERROR)
    onRequireAgreement()
    return false
  }

  function handlePhoneChange(value: string) {
    setPhone(value)
    setError("")
    setUncertain(false)
    if (challenge || smsBusyRef.current || submitBusyRef.current) {
      invalidatePending()
      setChallenge(null)
      setSmsCode("")
      setSmsNotice("")
      setNow(0)
    }
  }

  function updateField(setter: (value: string) => void, value: string) {
    setter(value)
    setError("")
  }

  function expireChallenge() {
    setChallenge(current => current ? { ...current, expiresAt: 0 } : current)
  }

  async function requestSms() {
    if (smsBusyRef.current || submitBusyRef.current) return
    if (challenge && Date.now() < challenge.resendAt) return
    if (!requireAgreement()) return
    const phoneValue = normalizeRegistrationPhone(phone)
    const phoneIssue = registrationPhoneError(phoneValue)
    if (phoneIssue) {
      setError(phoneIssue)
      focusElement(phoneRef.current)
      return
    }
    const token = ++generation.current
    const revision = getSession("boss").revision
    const store = getStoreSlug()
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    smsBusyRef.current = true
    setSmsBusy(true)
    setError("")
    setUncertain(false)
    try {
      const data = await api.post<RegistrationSmsData | null>("/users/boss-registration/sms/", {
        phone: phoneValue,
      }, { public: true, signal: controller.signal })
      if (!isCurrent(token, revision, store)) return
      const key = registrationSmsChallenge(data)
      if (!key) throw new Error("验证码发送失败，请重试")
      const startedAt = Date.now()
      const maskedPhone = registrationMaskedPhone(data)
      setNow(startedAt)
      setChallenge({ key, phone: phoneValue, maskedPhone, ...registrationTiming(data, startedAt) })
      setSmsCode("")
      setSmsNotice(maskedPhone ? `验证码已发送至 ${maskedPhone}，请注意查收。` : "验证码已发送，请注意查收。")
    } catch (cause: unknown) {
      if (!isCurrent(token, revision, store)) return
      setError(errorMessage(cause, "验证码发送失败，请重试"))
    } finally {
      release("sms", controller)
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (smsBusyRef.current || submitBusyRef.current) return
    if (!challenge) {
      await requestSms()
      return
    }
    if (uncertain) return
    if (!requireAgreement()) return
    const phoneValue = normalizeRegistrationPhone(phone)
    if (phoneValue !== challenge.phone) {
      invalidatePending()
      setChallenge(null)
      setSmsCode("")
      setSmsNotice("")
      setError("请重新获取短信验证码")
      focusElement(phoneRef.current)
      return
    }
    if (expired || Date.now() >= challenge.expiresAt) {
      expireChallenge()
      setError(REGISTRATION_EXPIRED_ERROR)
      return
    }
    const smsIssue = registrationSmsCodeError(smsCode)
    if (smsIssue) {
      setError(smsIssue)
      focusElement(smsCodeRef.current)
      return
    }
    const usernameValue = normalizeRegistrationUsername(username)
    const usernameIssue = registrationUsernameError(usernameValue)
    if (usernameIssue) {
      setError(usernameIssue)
      focusElement(usernameRef.current)
      return
    }
    const nicknameIssue = registrationNicknameError(nickname)
    if (nicknameIssue) {
      setError(nicknameIssue)
      focusElement(nicknameRef.current)
      return
    }
    const passwordIssue = registrationPasswordError(password)
    if (passwordIssue) {
      setError(passwordIssue)
      focusElement(passwordRef.current)
      return
    }
    const payload = registrationPayload(challenge.key, smsCode, usernameValue, nickname, password)
    const token = ++generation.current
    const revision = getSession("boss").revision
    const store = getStoreSlug()
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    submitBusyRef.current = true
    setSubmitBusy(true)
    setError("")
    setUncertain(false)
    try {
      const result = await api.post<unknown>("/users/boss-registration/", payload, {
        public: true,
        signal: controller.signal,
      })
      if (!isCurrent(token, revision, store)) return
      if (!registrationSuccess(result)) throw new Error(REGISTRATION_UNKNOWN_ERROR)
      onRegistered(result)
    } catch (cause: unknown) {
      if (!isCurrent(token, revision, store)) return
      if (registrationOutcomeUncertain(cause)) {
        setUncertain(true)
        const message = errorMessage(cause, REGISTRATION_UNKNOWN_ERROR)
        const suffix = "请先使用该账号和密码登录核对，避免重复提交。"
        const separator = /[。！？.!?]$/.test(message) ? "" : "。"
        setError(message.includes("登录核对") ? message : `${message}${separator}${suffix}`)
      } else {
        setUncertain(false)
        if (registrationErrorCode(cause) === "SMS_CODE_EXPIRED") expireChallenge()
        setError(errorMessage(cause, "注册失败，请核对后重试"))
      }
    } finally {
      release("submit", controller)
    }
  }

  function cancel() {
    invalidatePending()
    onCancel()
  }

  function verifyLogin() {
    onLogin(normalizeRegistrationUsername(username), password)
  }

  return <form className="grid gap-4" onSubmit={submit}>
    <AccountLoginError message={error} />
    {uncertain && <Button type="button" variant="outline" className="h-11 w-full rounded-[8px]" onClick={verifyLogin}><ArrowRight className="size-4" />去登录核对</Button>}
    <AccountLoginField label="手机号" htmlFor="register-phone">
      <Input
        ref={phoneRef}
        id="register-phone"
        className="h-11 rounded-[8px]"
        inputMode="tel"
        autoComplete="tel"
        value={phone}
        disabled={submitBusy || uncertain}
        onChange={event => handlePhoneChange(event.target.value)}
        placeholder="请输入手机号…"
      />
    </AccountLoginField>
    {challenge && <>
      <AccountLoginField label="短信验证码" htmlFor="register-sms-code">
        <div className="flex gap-2">
          <Input
            ref={smsCodeRef}
            id="register-sms-code"
            className="h-11 min-w-0 flex-1 rounded-[8px]"
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            value={smsCode}
            disabled={submitBusy || uncertain}
            onChange={event => updateField(setSmsCode, event.target.value.replace(/\D/g, ""))}
            placeholder="6 位短信验证码"
          />
          <Button
            type="button"
            variant="outline"
            className="h-11 shrink-0 rounded-[8px]"
            disabled={smsBusy || submitBusy || uncertain || resendIn > 0}
            onClick={() => void requestSms()}
          >
            {smsButtonLabel(smsBusy, resendIn, expired)}
          </Button>
        </div>
      </AccountLoginField>
      {smsNotice && <p role="status" className="-mt-2 text-xs leading-5 text-muted-foreground">{smsNotice}</p>}
      {expired
        ? <p role="status" className="-mt-2 text-xs leading-5 text-muted-foreground">验证码已过期，请重新获取。</p>
        : <p className="-mt-2 text-xs leading-5 text-muted-foreground">验证码有效期剩余 {registrationCountdown(expiresLeft)}</p>}
    </>}
    <AccountLoginField label="登录账号" htmlFor="register-username">
      <Input
        ref={usernameRef}
        id="register-username"
        className="h-11 rounded-[8px]"
        autoComplete="username"
        value={username}
        disabled={submitBusy || uncertain}
        onChange={event => updateField(setUsername, event.target.value)}
        placeholder="3–32 位字母、数字、点、下划线或短横线"
      />
    </AccountLoginField>
    <AccountLoginField label="昵称（选填）" htmlFor="register-nickname">
      <Input
        ref={nicknameRef}
        id="register-nickname"
        className="h-11 rounded-[8px]"
        autoComplete="nickname"
        value={nickname}
        disabled={submitBusy || uncertain}
        onChange={event => updateField(setNickname, event.target.value)}
        placeholder="不填则使用登录账号"
      />
    </AccountLoginField>
    <AccountLoginField label="登录密码" htmlFor="register-password">
      <Input
        ref={passwordRef}
        id="register-password"
        type="password"
        className="h-11 rounded-[8px]"
        autoComplete="new-password"
        value={password}
        disabled={submitBusy || uncertain}
        onChange={event => updateField(setPassword, event.target.value)}
        placeholder="8–128 位登录密码"
      />
    </AccountLoginField>
    {!challenge ? <Button type="submit" className="h-12 w-full rounded-[8px]" disabled={smsBusy || submitBusy}>
      {smsBusy ? "发送中…" : "获取验证码"}{!smsBusy && <ArrowRight className="size-4" />}
    </Button> : <>
      <Button type="submit" className="h-12 w-full rounded-[8px]" disabled={smsBusy || submitBusy || expired || uncertain}>
        {submitBusy ? "正在注册…" : "注册并登录"}{!submitBusy && <ArrowRight className="size-4" />}
      </Button>
    </>}
    <Button type="button" variant="outline" className="h-11 w-full rounded-[8px]" onClick={cancel}>
      <ArrowLeft className="size-4" />返回账号登录
    </Button>
  </form>
}
