import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import { ArrowRight, CheckCircle2, Eye, EyeOff, LoaderCircle, MessageCircle, Moon, Smartphone, Sun } from "@/components/ui/icons"
import { ApiError, getSession, isAdminEntry, isWechatBrowser, persistSession, useCurrentStore, useH5Auth } from "@pilot/shared"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Feedback } from "@/components/business"
import { StoreLogo } from "@/components/StoreLogo"
import { adminClient, errorMessage } from "@/api/request"
import { parsePlatformProfile, savePlatformSession } from "@/lib/platform-session"
import {
  buildPasswordLoginPayload,
  challengeIdentity,
  loginFailureAction,
  loginResultIdentity,
  normalizeChallengeResult,
  resolveSubmitIdentity,
  type AdminIdentityKind,
  type LoginResult,
} from "./dual-login"

function focusControl(element: HTMLElement | null) {
  if (element && typeof element.focus === "function") element.focus()
}

export default function LoginPage({ dark, onThemeChange }: { dark: boolean; onThemeChange: (value: boolean) => void }) {
  const store = useCurrentStore()
  const alive = useRef(true)
  const attempt = useRef(0)
  const usernameRef = useRef<HTMLInputElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)
  const codeRef = useRef<HTMLInputElement>(null)
  const platformIdentityRef = useRef<HTMLButtonElement>(null)
  const focusCodePending = useRef(false)
  const focusIdentityPending = useRef(false)
  const focusUsernamePending = useRef(false)
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [showPassword, setShowPassword] = useState(false)
  const [challenge, setChallenge] = useState<LoginResult | null>(null)
  const [bindToken, setBindToken] = useState("")
  const [verifiedLogin, setVerifiedLogin] = useState<LoginResult | null>(null)
  const [smsCode, setSmsCode] = useState("")
  const [cooldown, setCooldown] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [identityKind, setIdentityKind] = useState<AdminIdentityKind | "">("")
  const [ambiguous, setAmbiguous] = useState(false)

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false; attempt.current += 1 }
  }, [])
  // 冷却只跟短信挑战绑定（动态口令挑战不设冷却），切换挑战时重新倒计时
  const smsChallenge = challenge?.smsChallenge
  useEffect(() => {
    if (!smsChallenge) return
    const timer = window.setInterval(() => setCooldown(value => Math.max(0, value - 1)), 1000)
    return () => window.clearInterval(timer)
  }, [smsChallenge])
  const startCooldown = useCallback(() => setCooldown(60), [])

  useEffect(() => {
    if (busy || bindToken || !challenge || !focusCodePending.current) return
    focusCodePending.current = false
    focusControl(codeRef.current)
  }, [busy, bindToken, challenge])

  useEffect(() => {
    if (busy || bindToken || challenge) return
    if (ambiguous && focusIdentityPending.current) {
      focusIdentityPending.current = false
      focusUsernamePending.current = false
      focusControl(platformIdentityRef.current)
      return
    }
    if (focusUsernamePending.current) {
      focusUsernamePending.current = false
      focusControl(usernameRef.current)
    }
  }, [busy, bindToken, challenge, ambiguous])

  function finish(result: LoginResult) {
    if (!result.token || !result.refresh || !result.profile) {
      setError("登录验证未完成，请重新登录")
      return
    }
    if (result.profile.identity_type === "platform") {
      savePlatformSession({ token: result.token, refresh: result.refresh, profile: parsePlatformProfile(result.profile) })
      location.hash = "/platform/overview"
      location.reload()
      return
    }
    persistSession("admin", result)
    const next = new URLSearchParams(location.hash.split("?")[1] || "").get("redirect") || "/workspace"
    const destination = next.startsWith("/") && !next.startsWith("//") ? next : "/workspace"
    if (isAdminEntry()) {
      const target = new URL(location.href)
      target.searchParams.delete("store")
      target.hash = destination
      const [route, query = ""] = target.hash.split("?")
      const params = new URLSearchParams(query)
      params.delete("store")
      target.hash = route + (params.size ? `?${params}` : "")
      history.replaceState(history.state, "", target.href)
      location.reload()
    } else location.hash = destination
  }
  const wechat = useH5Auth<LoginResult>("admin", finish)

  function resetDependentLoginState() {
    attempt.current += 1
    setBusy(false)
    setChallenge(null)
    setBindToken("")
    setVerifiedLogin(null)
    setSmsCode("")
    setCooldown(0)
    setError("")
    setFieldErrors({})
    setIdentityKind("")
    setAmbiguous(false)
    focusCodePending.current = false
    focusIdentityPending.current = false
    focusUsernamePending.current = false
    wechat.setError("")
  }

  function handleUsernameChange(value: string) {
    resetDependentLoginState()
    setUsername(value)
  }

  function handlePasswordChange(value: string) {
    resetDependentLoginState()
    setPassword(value)
  }

  function backToCredentials() {
    attempt.current += 1
    setBusy(false)
    setBindToken("")
    setVerifiedLogin(null)
    setChallenge(null)
    setSmsCode("")
    setCooldown(0)
    setError("")
    setFieldErrors({})
    setIdentityKind("")
    wechat.stop()
    wechat.setError("")
    focusCodePending.current = false
    focusIdentityPending.current = ambiguous
    focusUsernamePending.current = !ambiguous
  }

  function selectIdentity(kind: AdminIdentityKind) {
    setIdentityKind(kind)
    setSmsCode("")
    setError("")
    wechat.setError("")
    setFieldErrors(old => ({ ...old, identity: "" }))
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    const errors: Record<string, string> = {}
    if (!username.trim()) errors.username = "请输入管理员账号"
    if (!password) errors.password = "请输入登录密码"
    if (challenge && (challenge.requiresOTP ? !smsCode.trim() : smsCode.length !== 6)) errors.code = challenge.requiresOTP ? "请输入动态验证码" : "请输入 6 位短信验证码"
    const submitIdentity = resolveSubmitIdentity(challenge, ambiguous, identityKind)
    if (submitIdentity === null) errors.identity = "请选择要登录的身份"
    setFieldErrors(errors)
    if (Object.keys(errors).length) {
      const firstInvalid = errors.username ? usernameRef.current : errors.password ? passwordRef.current : errors.code ? codeRef.current : errors.identity ? platformIdentityRef.current : null
      focusControl(firstInvalid)
      return
    }
    const fixedIdentity = challenge ? challengeIdentity(challenge) : null
    const requestedIdentity = fixedIdentity ?? (ambiguous && identityKind ? identityKind : null)
    const payload = buildPasswordLoginPayload({ mode: "submit", username, password, smsCode, challenge, ambiguous, selectedIdentity: identityKind })
    if (!payload) return
    const owner = ++attempt.current
    const revision = getSession("admin").revision
    setBusy(true)
    setError("")
    wechat.setError("")
    try {
      const response = await adminClient.requestEnvelope<LoginResult>("/admin/auth/password-login", {
        method: "POST", public: true,
        data: payload,
      })
      if (!alive.current || attempt.current !== owner || getSession("admin").revision !== revision) return
      const result = response.data
      const actualIdentity = loginResultIdentity(result)
      if (requestedIdentity && actualIdentity && actualIdentity !== requestedIdentity) {
        if (!fixedIdentity) {
          setChallenge(null)
          setSmsCode("")
          setIdentityKind("")
          setAmbiguous(true)
          setFieldErrors({})
          focusIdentityPending.current = true
        }
        setError("登录身份与所选不一致，请返回账号密码重新登录")
        return
      }
      if (result.bindToken && result.token) {
        setVerifiedLogin(result)
        setBindToken(result.bindToken)
        setCooldown(0)
        setChallenge(null)
        setSmsCode("")
        setFieldErrors({})
      } else if (result.requiresSms || result.requiresOTP) {
        const normalized = normalizeChallengeResult(result, requestedIdentity)
        if (!normalized) {
          if (!fixedIdentity) {
            setChallenge(null)
            setSmsCode("")
            setIdentityKind("")
            setAmbiguous(true)
            setFieldErrors({})
            focusIdentityPending.current = true
          }
          setError("登录身份与所选不一致，请返回账号密码重新登录")
          return
        }
        if (!fixedIdentity) focusCodePending.current = true
        if (normalized.requiresSms && normalized.smsChallenge) startCooldown()
        else setCooldown(0)
        setChallenge(normalized)
        setSmsCode("")
        setFieldErrors({})
      } else finish(result)
    } catch (cause) {
      if (alive.current && attempt.current === owner) {
        const action = loginFailureAction(cause instanceof ApiError ? cause.errorCode : undefined, Boolean(fixedIdentity))
        if (action === "identity-ambiguous") {
          setAmbiguous(true)
          setIdentityKind("")
          setChallenge(null)
          setSmsCode("")
          setFieldErrors({})
          focusIdentityPending.current = true
        } else if (action === "store-ambiguous") {
          setAmbiguous(false)
          setIdentityKind("")
          setChallenge(null)
          setSmsCode("")
          setFieldErrors({})
          focusUsernamePending.current = true
        }
        setError(errorMessage(cause))
      }
    } finally {
      if (alive.current && attempt.current === owner) setBusy(false)
    }
  }

  async function resend() {
    if (busy || cooldown || !challenge?.smsChallenge) return
    const fixedIdentity = challengeIdentity(challenge)
    const payload = buildPasswordLoginPayload({ mode: "resend", username, password, smsCode, challenge, ambiguous, selectedIdentity: identityKind })
    if (!payload) return
    const owner = ++attempt.current
    const revision = getSession("admin").revision
    setBusy(true)
    setError("")
    wechat.setError("")
    try {
      const response = await adminClient.requestEnvelope<LoginResult>("/admin/auth/password-login", {
        method: "POST", public: true,
        data: payload,
      })
      if (!alive.current || attempt.current !== owner || getSession("admin").revision !== revision) return
      const normalized = normalizeChallengeResult(response.data, fixedIdentity)
      if (!normalized) {
        setError("登录身份与所选不一致，请返回账号密码重新登录")
        return
      }
      startCooldown()
      focusCodePending.current = true
      setChallenge(normalized)
      setSmsCode("")
      setFieldErrors(old => ({ ...old, code: "" }))
    } catch (cause) {
      if (alive.current && attempt.current === owner) setError(errorMessage(cause))
    } finally {
      if (alive.current && attempt.current === owner) setBusy(false)
    }
  }

  async function switchToSms() {
    if (busy || !challenge) return
    const fixedIdentity = challengeIdentity(challenge)
    const payload = buildPasswordLoginPayload({ mode: "switch-sms", username, password, smsCode, challenge, ambiguous, selectedIdentity: identityKind })
    if (!payload) return
    const owner = ++attempt.current
    const revision = getSession("admin").revision
    setBusy(true); setError("")
    wechat.setError("")
    try {
      const response = await adminClient.requestEnvelope<LoginResult>("/admin/auth/password-login", {
        method: "POST", public: true, data: payload,
      })
      if (!alive.current || attempt.current !== owner || getSession("admin").revision !== revision) return
      const normalized = normalizeChallengeResult(response.data, fixedIdentity)
      if (!normalized) {
        setError("登录身份与所选不一致，请返回账号密码重新登录")
        return
      }
      focusCodePending.current = true; setCooldown(0); setChallenge(normalized); setSmsCode("")
      setFieldErrors(old => ({ ...old, code: "" }))
    } catch (cause) { if (alive.current && attempt.current === owner) setError(errorMessage(cause)) }
    finally { if (alive.current && attempt.current === owner) setBusy(false) }
  }

  const title = bindToken ? "绑定微信" : challenge ? (challenge.requiresOTP ? "输入动态验证码" : "验证手机号") : "管理后台登录"
  const subtitle = bindToken
    ? "身份验证已通过，可绑定微信或直接进入后台。"
    : challenge
      ? challenge.requiresOTP
        ? "请输入动态验证码或恢复码，也可切换为短信验证。"
        : challenge.maskedPhone
          ? `验证码已发送至 ${challenge.maskedPhone}。`
          : "请输入短信中的 6 位验证码。"
      : ""

  return <div className="relative flex min-h-screen min-w-[1366px] flex-col bg-background text-foreground">
    <Button type="button" size="icon" variant="ghost" className="absolute top-6 right-8 duration-[160ms]" aria-label={dark ? "切换为浅色模式" : "切换为深色模式"} onClick={() => onThemeChange(!dark)}>{dark ? <Sun className="size-4" /> : <Moon className="size-4" />}</Button>
    <main id="main-content" tabIndex={-1} className="flex flex-1 items-center justify-center px-6 pb-16">
      <div className="w-full max-w-[400px]">
        <div className="flex min-w-0 items-center gap-2.5">
          <StoreLogo store={store} />
          <span className="min-w-0 truncate text-sm font-semibold">{!store.slug ? `领航 · ${store.name}` : store.name}</span>
        </div>
        <h1 className="mt-6 text-xl leading-7 font-semibold tracking-tight">{title}</h1>
        {subtitle && <p className="mt-2 text-sm leading-6 text-muted-foreground">{subtitle}</p>}
        <div className="mt-6 space-y-4">
          <Feedback message={error || wechat.error} />
          {bindToken ? <section className="space-y-4" aria-label="首次微信绑定">
            <div className="flex items-start gap-2.5">
              <CheckCircle2 className="mt-0.5 size-5 shrink-0 text-success" />
              <div>
                <h2 className="text-sm font-semibold">账号密码与手机号已确认</h2>
                <p className="mt-1 text-xs leading-5 text-muted-foreground">请在微信内打开本页，使用本人微信完成官方 H5 授权。绑定后，下次可直接微信快捷登录。</p>
              </div>
            </div>
            {isWechatBrowser() ? <Button className="h-10 w-full duration-[160ms]" disabled={wechat.busy} onClick={() => wechat.start({ purpose: "bind_wechat", bindToken })}>{wechat.busy ? <LoaderCircle className="size-4 animate-spin motion-reduce:animate-none" /> : <MessageCircle className="size-4" />}绑定当前微信并进入后台</Button> : <p className="flex items-start gap-2 text-sm leading-6 text-muted-foreground"><Smartphone className="mt-1 size-4 shrink-0 text-primary" />微信内打开管理后台可绑定微信，也可直接进入后台。</p>}
            {wechat.flow && <Button asChild variant="outline" className="h-10 w-full duration-[160ms]"><a href={wechat.flow.authorization_url} target="_blank" rel="noopener noreferrer">继续微信授权<ArrowRight className="size-4" /></a></Button>}
            {verifiedLogin && <Button type="button" variant="outline" className="h-10 w-full duration-[160ms]" disabled={wechat.busy} onClick={() => finish(verifiedLogin)}>暂不绑定，进入后台</Button>}
            <Button type="button" variant="ghost" className="h-10 w-full duration-[160ms]" onClick={backToCredentials}>返回账号密码</Button>
          </section> : <>
            <form onSubmit={submit} noValidate className="space-y-4">
              {!challenge ? <>
                <div className="space-y-2">
                  <Label htmlFor="username">管理员账号</Label>
                  <Input ref={usernameRef} id="username" className="h-10 transition-colors duration-[160ms]" autoComplete="username" value={username} disabled={busy} required placeholder="请输入管理员账号" onChange={event => handleUsernameChange(event.target.value)} aria-invalid={!!fieldErrors.username} aria-describedby={`username-help${fieldErrors.username ? " username-error" : ""}`} />
                  {fieldErrors.username && <p id="username-error" role="alert" className="text-xs text-destructive">{fieldErrors.username}</p>}
                  <p id="username-help" className="text-xs leading-5 text-muted-foreground">多店同名账号请用「门店标识/账号」登录。</p>
                </div>
                <div className="space-y-2">
                  <Label htmlFor="password">登录密码</Label>
                  <div className="relative">
                    <Input ref={passwordRef} id="password" type={showPassword ? "text" : "password"} autoComplete="current-password" value={password} disabled={busy} required placeholder="请输入登录密码" className="h-10 pr-11 transition-colors duration-[160ms]" onChange={event => handlePasswordChange(event.target.value)} aria-invalid={!!fieldErrors.password} aria-describedby={fieldErrors.password ? "password-error" : undefined} />
                    <Button type="button" variant="ghost" size="icon" className="absolute top-0 right-0 duration-[160ms]" onClick={() => setShowPassword(!showPassword)} aria-label={showPassword ? "隐藏密码" : "显示密码"}>{showPassword ? <EyeOff className="size-4" /> : <Eye className="size-4" />}</Button>
                  </div>
                  {fieldErrors.password && <p id="password-error" role="alert" className="text-xs text-destructive">{fieldErrors.password}</p>}
                </div>
              </> : <div className="space-y-2">
                <Label htmlFor="sms-code">{challenge.requiresOTP ? "动态验证码或恢复码" : "短信验证码"}</Label>
                <div className="flex gap-2">
                  <Input ref={codeRef} id="sms-code" className="h-10 min-w-0 flex-1 transition-colors duration-[160ms]" inputMode={challenge.requiresOTP ? "text" : "numeric"} autoComplete="one-time-code" maxLength={challenge.requiresOTP ? 32 : 6} value={smsCode} disabled={busy} placeholder={challenge.requiresOTP ? "请输入动态验证码或恢复码" : "请输入 6 位短信验证码"} onChange={event => { setSmsCode(challenge.requiresOTP ? event.target.value : event.target.value.replace(/\D/g, "")); setFieldErrors(old => ({ ...old, code: "" })) }} aria-invalid={!!fieldErrors.code} aria-describedby={fieldErrors.code ? "sms-code-error" : undefined} />
                  {!challenge.requiresOTP && <Button type="button" variant="outline" className="h-10 shrink-0 duration-[160ms]" disabled={busy || cooldown > 0} onClick={resend}>{cooldown > 0 ? `${cooldown} 秒` : "重新发送"}</Button>}
                </div>
                {fieldErrors.code && <p id="sms-code-error" role="alert" className="text-xs text-destructive">{fieldErrors.code}</p>}
                {challenge.requiresOTP && <Button type="button" variant="outline" className="h-10 duration-[160ms]" disabled={busy} onClick={switchToSms}>切换短信验证</Button>}
                <Button type="button" variant="ghost" className="h-10 px-0 duration-[160ms]" disabled={busy} onClick={backToCredentials}>返回账号密码</Button>
              </div>}
              {!challenge && ambiguous && <fieldset className="space-y-2" aria-describedby={fieldErrors.identity ? "identity-error" : undefined}>
                <legend className="text-sm font-medium">选择要登录的身份</legend>
                <div className="flex gap-2">
                  <Button ref={platformIdentityRef} type="button" variant={identityKind === "platform" ? "default" : "outline"} aria-pressed={identityKind === "platform"} disabled={busy} className="duration-[160ms]" onClick={() => selectIdentity("platform")}>平台账号</Button>
                  <Button type="button" variant={identityKind === "store" ? "default" : "outline"} aria-pressed={identityKind === "store"} disabled={busy} className="duration-[160ms]" onClick={() => selectIdentity("store")}>门店账号</Button>
                </div>
                {fieldErrors.identity && <p id="identity-error" role="alert" className="text-xs text-destructive">{fieldErrors.identity}</p>}
              </fieldset>}
              <Button type="submit" disabled={busy} className="h-10 w-full duration-[160ms]">{busy ? <LoaderCircle className="size-4 animate-spin motion-reduce:animate-none" /> : <ArrowRight className="size-4" />}{busy ? "正在验证" : challenge ? "验证并继续" : "下一步"}</Button>
            </form>
            <div className="space-y-3 border-t pt-4">
              {isWechatBrowser() ? <Button type="button" variant="outline" className="h-10 w-full duration-[160ms]" disabled={wechat.busy} onClick={() => wechat.start()}><MessageCircle className="size-4" />{wechat.busy ? "正在打开微信授权…" : "微信快捷登录"}</Button> : <p className="flex items-start gap-2 text-xs leading-5 text-muted-foreground"><Smartphone className="mt-0.5 size-4 shrink-0" />微信内打开本页可使用微信快捷登录。</p>}
              {wechat.flow && <Button asChild variant="ghost" className="h-10 w-full duration-[160ms]"><a href={wechat.flow.authorization_url} target="_blank" rel="noopener noreferrer">继续微信授权<ArrowRight className="size-4" /></a></Button>}
            </div>
          </>}
        </div>
      </div>
    </main>
  </div>
}
