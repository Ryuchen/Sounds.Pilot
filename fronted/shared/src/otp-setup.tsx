import { useEffect, useId, useMemo, useState, type FormEvent } from "react"
import { useNavigate } from "react-router"
import { ApiError, createApiClient } from "./client"
import { clearSession } from "./session"

type OtpSetupData = {
  isOtpBound?: boolean
  requiresOTPSetup?: boolean
  otpChallenge?: string
  otpQr?: string
  otpSecret?: string
  expiresIn?: number
  recoveryCodes?: string[]
}

type ReplaceStage = "off" | "current" | "scan" | "done"

const inputClass = "mt-1 block w-full rounded-md border bg-background px-3 py-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50"
const buttonClass = "rounded-md border px-3 py-2 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50"
const primaryButtonClass = "rounded-md bg-primary px-3 py-2 text-sm text-primary-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-50"

export function otpReplaceErrorMessage(cause: unknown): string {
  if (cause instanceof ApiError) {
    const message = typeof cause.body?.msg === "string" ? cause.body.msg.trim() : ""
    if (message) return message
    if (cause.errorCode === "OTP_REPLACE_COOLDOWN") return "换绑过于频繁，请10分钟后再试"
    if (cause.errorCode === "OTP_REPLACE_LIMIT") return "换绑请求过多，请稍后再试"
  }
  return cause instanceof Error && cause.message ? cause.message : "验证器换绑失败，请重试"
}

export function isReplaceChallengeInvalid(cause: unknown): boolean {
  if (!(cause instanceof ApiError) || cause.errorCode !== "OTP_INVALID") return false
  return /重新发起|已失效|状态已变化|换绑请求无效|尝试过多/.test(otpReplaceErrorMessage(cause))
}

export function isReplaceStartCode(code: string): boolean {
  const trimmed = code.trim()
  if (/^\d{6}$/.test(trimmed)) return true
  const compact = trimmed.replace(/[\s-]/g, "")
  return compact.length === 16 && /^[0-9a-fA-F]{16}$/.test(compact)
}

/** Authenticated enrollment and two-step authenticator replacement; recovery codes are displayed only in this session. */
export function OtpSetupPanel({ role }: { role: "boss" | "provider" | "admin" }) {
  const client = useMemo(() => createApiClient(role), [role])
  const path = role === "admin" ? "/admin/auth/otp-setup" : "/users/otp-setup/"
  const navigate = useNavigate()
  const fieldPrefix = useId()
  const currentCodeId = `${fieldPrefix}-current-code`
  const newCodeId = `${fieldPrefix}-new-code`
  const errorId = `${fieldPrefix}-otp-error`
  const [bound, setBound] = useState<boolean | null>(null)
  const [draft, setDraft] = useState<OtpSetupData | null>(null)
  const [code, setCode] = useState("")
  const [recovery, setRecovery] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [replaceStage, setReplaceStage] = useState<ReplaceStage>("off")
  const [replaceDraft, setReplaceDraft] = useState<OtpSetupData | null>(null)
  const [challengeInvalid, setChallengeInvalid] = useState(false)
  const [copyStatus, setCopyStatus] = useState("")

  useEffect(() => {
    let active = true
    client.get<OtpSetupData>(path).then(data => { if (active) setBound(Boolean(data.isOtpBound)) })
      .catch((cause: Error) => { if (active) setError(cause.message || "无法读取验证器状态") })
    return () => { active = false }
  }, [client, path])

  async function submitEnrollment(event?: FormEvent) {
    event?.preventDefault()
    if (busy) return
    setBusy(true); setError("")
    try {
      const data = await client.post<OtpSetupData>(path, draft ? { otpChallenge: draft.otpChallenge, otpCode: code.trim() } : {})
      if (data.isOtpBound) {
        setBound(true); setDraft(null); setCode(""); setRecovery(data.recoveryCodes || [])
      } else setDraft(data)
    } catch (cause) { setError(cause instanceof Error ? cause.message : "验证器绑定失败") }
    finally { setBusy(false) }
  }

  function resetReplace() {
    setReplaceStage("off")
    setReplaceDraft(null)
    setChallengeInvalid(false)
    setCopyStatus("")
    setCode("")
    setError("")
  }

  function enterReplaceStart() {
    setReplaceStage("current")
    setReplaceDraft(null)
    setChallengeInvalid(false)
    setCopyStatus("")
    setCode("")
    setError("")
  }

  function updateCode(value: string, numeric: boolean) {
    setCode(numeric ? value.replace(/\D/g, "") : value)
    if (error) setError("")
  }

  async function submitReplaceStart(event?: FormEvent) {
    event?.preventDefault()
    if (busy) return
    const otpCode = code.trim()
    if (!isReplaceStartCode(otpCode)) {
      setError("请输入当前验证器的 6 位动态码或 16 位恢复码")
      return
    }
    setBusy(true); setError(""); setChallengeInvalid(false)
    try {
      const data = await client.post<OtpSetupData>(path, { action: "replace", otpCode })
      if (!data.otpChallenge) {
        setError("换绑请求返回不完整，请重试")
        return
      }
      setReplaceDraft(data)
      setReplaceStage("scan")
      setCode("")
    } catch (cause) {
      setError(otpReplaceErrorMessage(cause))
    } finally {
      setBusy(false)
    }
  }

  async function submitReplaceConfirm(event?: FormEvent) {
    event?.preventDefault()
    if (busy) return
    const challenge = replaceDraft?.otpChallenge
    if (!challenge) {
      enterReplaceStart()
      setError("换绑请求已失效，请重新发起换绑")
      return
    }
    const otpCode = code.trim()
    if (otpCode.length !== 6) {
      setError("请输入新验证器的 6 位动态码")
      return
    }
    setBusy(true); setError(""); setChallengeInvalid(false)
    try {
      const data = await client.post<OtpSetupData>(path, {
        action: "replace",
        step: "confirm",
        otpChallenge: challenge,
        otpCode,
      })
      setBound(true)
      setReplaceStage("done")
      setReplaceDraft(null)
      setCode("")
      setRecovery(data.recoveryCodes || [])
      setCopyStatus("")
    } catch (cause) {
      if (isReplaceChallengeInvalid(cause)) setChallengeInvalid(true)
      setError(otpReplaceErrorMessage(cause))
    } finally {
      setBusy(false)
    }
  }

  async function copyRecoveryCodes() {
    if (!recovery.length) return
    try {
      if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) throw new Error("clipboard unavailable")
      await navigator.clipboard.writeText(recovery.join("\n"))
      setCopyStatus("恢复码已复制")
    } catch {
      setCopyStatus("复制失败，请手动选择并保存恢复码")
    }
  }

  function signOutToLogin() {
    try {
      clearSession(role)
    } catch {
      /* Local cleanup must not block returning to login. */
    }
    setRecovery([])
    setCopyStatus("")
    setReplaceStage("off")
    void navigate("/login", { replace: true })
  }

  const errorAlert = error ? <p id={errorId} role="alert" className="text-sm text-destructive">{error}</p> : null
  const expiryMinutes = Math.max(1, Math.round((replaceDraft?.expiresIn || 600) / 60))

  return <section className="space-y-3 rounded-lg border p-4" aria-label="验证器设置">
    <h2 className="font-semibold">手机验证器</h2>
    <p className="text-sm">{bound === null ? "正在读取绑定状态" : bound ? "已绑定，下次密码登录默认使用动态验证码。" : "绑定后密码登录默认使用动态验证码，也可切换短信。"}</p>
    {bound === true && replaceStage === "current" && <form onSubmit={submitReplaceStart} className="space-y-3">
      <p className="text-sm">输入当前验证器的 6 位动态码（或 16 位恢复码）以确认本人身份。</p>
      {errorAlert}
      <label className="block text-sm" htmlFor={currentCodeId}>当前验证器动态码或恢复码
        <input id={currentCodeId} className={inputClass} autoComplete="off" inputMode="text" maxLength={32} placeholder="6 位动态码或 16 位恢复码" value={code} disabled={busy} aria-invalid={error ? true : undefined} aria-describedby={error ? errorId : undefined} onChange={event => updateCode(event.target.value, false)} />
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={primaryButtonClass} disabled={busy || !isReplaceStartCode(code)} aria-busy={busy}>{busy ? "正在验证…" : "下一步"}</button>
        <button type="button" className={buttonClass} disabled={busy} onClick={resetReplace}>取消换绑</button>
      </div>
    </form>}
    {bound === true && replaceStage === "scan" && replaceDraft && <form onSubmit={submitReplaceConfirm} className="space-y-3">
      <p className="text-sm">使用新验证器扫描二维码，或手动输入密钥，再输入新验证器当前 6 位动态码确认换绑。</p>
      {replaceDraft.otpQr && <img className="size-40" src={replaceDraft.otpQr} alt="新验证器换绑二维码" width={160} height={160} />}
      {replaceDraft.otpSecret && <details className="text-sm"><summary className="cursor-pointer rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">无法扫码？手动输入密钥</summary><p className="mt-1 break-all text-xs">密钥：<code>{replaceDraft.otpSecret}</code></p></details>}
      <p className="text-xs text-muted-foreground">二维码和密钥 {expiryMinutes} 分钟内有效；确认后旧验证器与旧恢复码立即失效。</p>
      {errorAlert}
      {challengeInvalid ? <div className="flex flex-wrap gap-2">
        <button type="button" className={primaryButtonClass} disabled={busy} onClick={enterReplaceStart}>重新发起换绑</button>
        <button type="button" className={buttonClass} disabled={busy} onClick={resetReplace}>取消换绑</button>
      </div> : <>
        <label className="block text-sm" htmlFor={newCodeId}>新验证器动态码
          <input id={newCodeId} className={inputClass} autoComplete="one-time-code" inputMode="numeric" maxLength={6} value={code} disabled={busy} aria-invalid={error ? true : undefined} aria-describedby={error ? errorId : undefined} onChange={event => updateCode(event.target.value, true)} />
        </label>
        <div className="flex flex-wrap gap-2">
          <button type="submit" className={primaryButtonClass} disabled={busy || code.length !== 6} aria-busy={busy}>{busy ? "正在确认…" : "确认换绑"}</button>
          <button type="button" className={buttonClass} disabled={busy} onClick={resetReplace}>取消换绑</button>
        </div>
      </>}
    </form>}
    {bound === true && replaceStage === "done" && <div role="status" className="space-y-3 text-sm">
      <p className="font-medium text-destructive">验证器换绑成功。旧恢复码已失效，请立即保存新恢复码；保存后请重新登录。</p>
      {recovery.length > 0 && <>
        <h3 className="font-medium">新恢复码（仅显示一次）</h3>
        <ul className="grid grid-cols-2 gap-1">{recovery.map(item => <li key={item}><code>{item}</code></li>)}</ul>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={buttonClass} onClick={() => void copyRecoveryCodes()}>复制全部恢复码</button>
          {copyStatus && <span role="status" className="text-xs text-muted-foreground">{copyStatus}</span>}
        </div>
        <p className="text-xs text-muted-foreground">每个恢复码只能使用一次，关闭此页面后不再显示。若页面提示登录失效，请点击下方重新登录。</p>
      </>}
      {recovery.length === 0 && <p className="text-sm">未收到新的恢复码，请重新登录后检查绑定状态。</p>}
      <button type="button" className={primaryButtonClass} onClick={signOutToLogin}>我已保存恢复码，重新登录</button>
    </div>}
    {replaceStage === "off" && <>
      {recovery.length > 0 && <div role="status" className="space-y-2 text-sm">
        <p>请安全保存以下一次性恢复码，关闭此页面后不再显示：</p>
        <ul>{recovery.map(item => <li key={item}><code>{item}</code></li>)}</ul>
        <button type="button" className={buttonClass} onClick={() => setRecovery([])}>已保存</button>
      </div>}
      {bound === false && draft ? <form onSubmit={submitEnrollment} className="space-y-3">
        <p className="text-sm">使用手机验证器扫描二维码，或手动输入密钥。</p>
        {errorAlert}
        {draft.otpQr && <img className="size-40" src={draft.otpQr} alt="验证器绑定二维码" width={160} height={160} />}
        <p className="break-all text-sm">密钥：<code>{draft.otpSecret}</code></p>
        <label className="block text-sm" htmlFor={newCodeId}>动态验证码
          <input id={newCodeId} className={inputClass} autoComplete="one-time-code" inputMode="numeric" value={code} onChange={event => setCode(event.target.value.replace(/\D/g, ""))} maxLength={6} />
        </label>
        <button type="submit" className={primaryButtonClass} disabled={busy || code.length !== 6}>{busy ? "正在绑定…" : "确认绑定"}</button>
      </form> : <>
        {errorAlert}
        {bound === false && recovery.length === 0 && <button type="button" className={buttonClass} disabled={busy} onClick={() => void submitEnrollment()}>绑定验证器</button>}
        {bound === true && recovery.length === 0 && <button type="button" className={buttonClass} disabled={busy} onClick={enterReplaceStart}>换绑验证器</button>}
      </>}
    </>}
  </section>
}
