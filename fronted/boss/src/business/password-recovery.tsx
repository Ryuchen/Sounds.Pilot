import { useEffect, useRef, useState, type FormEvent } from "react"
import { ArrowLeft, ArrowRight } from "lucide-react"
import { AccountLoginError, AccountLoginField, getSession, getStoreSlug } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Input } from "@pilot/shared/ui/input"
import { api } from "./ui"
import {
  RECOVERY_PASSWORD_ERROR,
  normalizeRecoveryPhone,
  recoveryCountdown,
  recoveryPasswordError,
  recoveryPhoneError,
  recoveryResetPayload,
  recoverySeconds,
  recoverySmsChallenge,
  recoverySmsCodeError,
  recoveryTiming,
  type RecoveryChallenge,
  type RecoverySmsData,
} from "./password-recovery-rules"

type RequestKind = "sms" | "reset"

function focusElement(element: HTMLElement | null) {
  if (element && typeof element.focus === "function") element.focus()
}

function errorMessage(cause: unknown, fallback: string): string {
  return cause instanceof Error && cause.message.trim() ? cause.message : fallback
}

function smsButtonLabel(busy: boolean, hasChallenge: boolean, expired: boolean, seconds: number): string {
  if (busy) return "发送中…"
  if (!hasChallenge) return "获取验证码"
  if (expired) return "重新获取验证码"
  return seconds > 0 ? `${seconds} 秒` : "重新发送"
}

export function PasswordRecoveryForm({
  onCancel,
  onSuccess,
}: {
  onCancel: () => void
  onSuccess: (message: string) => void
}) {
  const [phone, setPhone] = useState("")
  const [smsCode, setSmsCode] = useState("")
  const [otpCode, setOtpCode] = useState("")
  const [password, setPassword] = useState("")
  const [confirmation, setConfirmation] = useState("")
  const [challenge, setChallenge] = useState<RecoveryChallenge | null>(null)
  const [smsNotice, setSmsNotice] = useState("")
  const [error, setError] = useState("")
  const [smsBusy, setSmsBusy] = useState(false)
  const [resetBusy, setResetBusy] = useState(false)
  const [now, setNow] = useState(0)
  const generation = useRef(0)
  const mounted = useRef(true)
  const abortRef = useRef<AbortController | null>(null)
  const smsBusyRef = useRef(false)
  const resetBusyRef = useRef(false)
  const phoneRef = useRef<HTMLInputElement>(null)
  const smsCodeRef = useRef<HTMLInputElement>(null)
  const otpCodeRef = useRef<HTMLInputElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)
  const confirmationRef = useRef<HTMLInputElement>(null)

  const expiresLeft = challenge ? recoverySeconds(challenge.expiresAt, now) : 0
  const resendIn = challenge ? recoverySeconds(challenge.resendAt, now) : 0
  const expired = !!challenge && expiresLeft <= 0
  const resendDisabled = smsBusy || resetBusy || (!!challenge && !expired && resendIn > 0)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      generation.current += 1
      const controller = abortRef.current
      abortRef.current = null
      smsBusyRef.current = false
      resetBusyRef.current = false
      controller?.abort()
    }
  }, [])

  useEffect(() => {
    focusElement(phoneRef.current)
  }, [])

  useEffect(() => {
    if (!challenge) return
    focusElement(smsCodeRef.current)
  }, [challenge])

  useEffect(() => {
    if (!challenge || expired) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [challenge, expired])

  function isCurrent(token: number, revision: number, store: string): boolean {
    return mounted.current && generation.current === token &&
      getSession("boss").revision === revision && getStoreSlug() === store
  }

  function invalidatePending() {
    generation.current += 1
    const controller = abortRef.current
    abortRef.current = null
    smsBusyRef.current = false
    resetBusyRef.current = false
    controller?.abort()
    if (!mounted.current) return
    setSmsBusy(false)
    setResetBusy(false)
  }

  function release(kind: RequestKind, controller: AbortController) {
    if (abortRef.current !== controller) return
    abortRef.current = null
    if (kind === "sms") smsBusyRef.current = false
    else resetBusyRef.current = false
    if (!mounted.current) return
    if (kind === "sms") setSmsBusy(false)
    else setResetBusy(false)
  }

  function handlePhoneChange(value: string) {
    setPhone(value)
    setError("")
    if (challenge || smsBusyRef.current || resetBusyRef.current) {
      invalidatePending()
      setChallenge(null)
      setSmsCode("")
      setOtpCode("")
      setSmsNotice("")
    }
  }

  async function requestSms() {
    if (smsBusyRef.current || resetBusyRef.current) return
    const requestNow = Date.now()
    if (challenge && requestNow < challenge.expiresAt && requestNow < challenge.resendAt) return
    const phoneValue = normalizeRecoveryPhone(phone)
    const phoneIssue = recoveryPhoneError(phoneValue)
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
    try {
      const envelope = await api.requestEnvelope<RecoverySmsData>("/users/boss-password-recovery/sms/", {
        method: "POST",
        data: { phone: phoneValue },
        public: true,
        signal: controller.signal,
      })
      if (!isCurrent(token, revision, store)) return
      const key = recoverySmsChallenge(envelope.data)
      if (!key) throw new Error("验证码发送失败，请重试")
      const startedAt = Date.now()
      const timing = recoveryTiming(envelope.data, startedAt)
      setNow(startedAt)
      setChallenge({ key, phone: phoneValue, ...timing })
      setSmsCode("")
      setSmsNotice(envelope.msg?.trim() || "请留意本机短信，稍后可重新申请。")
    } catch (cause: unknown) {
      if (!isCurrent(token, revision, store)) return
      setError(errorMessage(cause, "验证码发送失败，请重试"))
    } finally {
      release("sms", controller)
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (smsBusyRef.current || resetBusyRef.current) return
    if (!challenge) {
      await requestSms()
      return
    }
    const phoneValue = normalizeRecoveryPhone(phone)
    if (phoneValue !== challenge.phone) {
      invalidatePending()
      setChallenge(null)
      setSmsCode("")
      setOtpCode("")
      setSmsNotice("")
      setError("请重新获取短信验证码")
      focusElement(phoneRef.current)
      return
    }
    if (Date.now() >= challenge.expiresAt) {
      setError("验证码已过期，请重新获取")
      return
    }
    const smsIssue = recoverySmsCodeError(smsCode)
    if (smsIssue) {
      setError(smsIssue)
      focusElement(smsCodeRef.current)
      return
    }
    const passwordIssue = recoveryPasswordError(password, confirmation)
    if (passwordIssue) {
      setError(passwordIssue)
      focusElement(passwordIssue === RECOVERY_PASSWORD_ERROR ? passwordRef.current : confirmationRef.current)
      return
    }
    const payload = recoveryResetPayload(challenge.key, smsCode, password, otpCode)
    const token = ++generation.current
    const revision = getSession("boss").revision
    const store = getStoreSlug()
    const controller = new AbortController()
    abortRef.current?.abort()
    abortRef.current = controller
    resetBusyRef.current = true
    setResetBusy(true)
    setError("")
    try {
      const envelope = await api.requestEnvelope<void>("/users/boss-password-recovery/", {
        method: "POST",
        data: payload,
        public: true,
        signal: controller.signal,
      })
      if (!isCurrent(token, revision, store)) return
      const message = envelope.msg?.trim() || "密码已设置，请重新登录。"
      abortRef.current = null
      resetBusyRef.current = false
      setResetBusy(false)
      setPhone("")
      setSmsCode("")
      setOtpCode("")
      setPassword("")
      setConfirmation("")
      setChallenge(null)
      setSmsNotice("")
      setError("")
      onSuccess(message)
    } catch (cause: unknown) {
      if (!isCurrent(token, revision, store)) return
      setError(errorMessage(cause, "验证未通过，请核对输入或重新申请。"))
    } finally {
      release("reset", controller)
    }
  }

  function cancel() {
    invalidatePending()
    setPhone("")
    setSmsCode("")
    setOtpCode("")
    setPassword("")
    setConfirmation("")
    setChallenge(null)
    setSmsNotice("")
    setError("")
    onCancel()
  }

  return <form className="grid gap-4" onSubmit={submit}>
    <AccountLoginError message={error} />
    <AccountLoginField label="手机号" htmlFor="recovery-phone">
      <Input
        ref={phoneRef}
        id="recovery-phone"
        className="h-11 rounded-[8px]"
        inputMode="tel"
        autoComplete="tel"
        value={phone}
        disabled={resetBusy}
        onChange={event => handlePhoneChange(event.target.value)}
        placeholder="请输入已核验的手机号…"
      />
    </AccountLoginField>
    {!challenge ? <Button type="submit" className="h-12 w-full rounded-[8px]" disabled={smsBusy || resetBusy}>
      {smsButtonLabel(smsBusy, false, false, 0)}{!smsBusy && <ArrowRight className="size-4" />}
    </Button> : <>
      <AccountLoginField label="短信验证码" htmlFor="recovery-sms-code">
        <div className="flex gap-2">
          <Input
            ref={smsCodeRef}
            id="recovery-sms-code"
            className="h-11 min-w-0 flex-1 rounded-[8px]"
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            value={smsCode}
            disabled={resetBusy}
            onChange={event => setSmsCode(event.target.value.replace(/\D/g, ""))}
            placeholder="6 位短信验证码"
          />
          <Button
            type="button"
            variant="outline"
            className="h-11 shrink-0 rounded-[8px]"
            disabled={resendDisabled}
            onClick={() => void requestSms()}
          >
            {smsButtonLabel(smsBusy, true, expired, resendIn)}
          </Button>
        </div>
      </AccountLoginField>
      {smsNotice && <p role="status" className="-mt-2 text-xs leading-5 text-muted-foreground">{smsNotice}</p>}
      {expired
        ? <p role="status" className="-mt-2 text-xs leading-5 text-muted-foreground">验证码已过期，请重新获取。</p>
        : <p className="-mt-2 text-xs leading-5 text-muted-foreground">验证码有效期剩余 {recoveryCountdown(expiresLeft)}</p>}
      <AccountLoginField label="动态验证码或恢复码（选填）" htmlFor="recovery-otp">
        <Input
          ref={otpCodeRef}
          id="recovery-otp"
          className="h-11 rounded-[8px]"
          autoComplete="one-time-code"
          maxLength={32}
          value={otpCode}
          disabled={resetBusy}
          onChange={event => setOtpCode(event.target.value)}
          placeholder="已绑定验证器时填写"
          aria-describedby="recovery-otp-hint"
        />
      </AccountLoginField>
      <p id="recovery-otp-hint" className="-mt-2 text-xs leading-5 text-muted-foreground">已绑定验证器的账号必填：请填写验证器动态码或一枚未使用的恢复码。</p>
      <AccountLoginField label="新密码" htmlFor="recovery-password">
        <Input
          ref={passwordRef}
          id="recovery-password"
          type="password"
          className="h-11 rounded-[8px]"
          autoComplete="new-password"
          value={password}
          disabled={resetBusy}
          onChange={event => setPassword(event.target.value)}
          placeholder="8–128 位新密码"
        />
      </AccountLoginField>
      <AccountLoginField label="确认新密码" htmlFor="recovery-confirmation">
        <Input
          ref={confirmationRef}
          id="recovery-confirmation"
          type="password"
          className="h-11 rounded-[8px]"
          autoComplete="new-password"
          value={confirmation}
          disabled={resetBusy}
          onChange={event => setConfirmation(event.target.value)}
          placeholder="再次输入新密码"
        />
      </AccountLoginField>
      <Button type="submit" className="h-12 w-full rounded-[8px]" disabled={smsBusy || resetBusy || expired}>
        {resetBusy ? "正在提交…" : "设置新密码"}{!resetBusy && <ArrowRight className="size-4" />}
      </Button>
    </>}
    <Button type="button" variant="outline" className="h-11 w-full rounded-[8px]" onClick={cancel}>
      <ArrowLeft className="size-4" />返回密码登录
    </Button>
  </form>
}
