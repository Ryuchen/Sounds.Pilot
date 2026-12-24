import { useCallback, useEffect, useRef, useState } from "react"
import { formatRmbFen } from "@pilot/shared"
import { formatDateTime } from "@/lib/format"
import { MutationDialog } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { PLATFORM_AUTHORIZATION_DENIED_EVENT, platformRequest, platformSession, type PlatformProfile } from "@/lib/platform-session"
import {
  FEATURE_MODE_LABELS, LICENSE_TIERS, LICENSE_TIER_LABELS, MAX_GRACE_DAYS, RESET_SELECTION,
  featureChangeIsDifferent, featureChangeTarget, featureLabel, featureModes, hasGlobalSuperAdmin,
  isLicenseTier, licenseFeatureStateText, licenseNoticesPath, licenseNoticeReadPath, licenseRequestFailure,
  licenseRulesScope, licenseScopeKey, licenseScopeMatches, licenseTierFeaturePath, licenseTierFeaturesPath,
  licenseWriteFailure, parseGraceDaysInput, parseLicenseFeatureDetail, parseLicenseFeatureResult,
  parseLicenseNotices, parseLicenseSettings, parseLicenseTierFeatures, reconcileLicenseFeature,
  reconcileLicenseNotice, reconcileLicenseSettings,
  type FeatureChangeTarget, type FeatureMode, type FeatureState, type LicenseFeature, type LicenseIntent, type LicenseNotice,
  type LicenseScope, type LicenseSettings, type LicenseSettingsIntent, type LicenseTier, type LicenseTierFeatures,
} from "@/lib/platform-license-rules"

type Tab = "settings" | "tiers" | "notices"
type NoticeItem = { notice: LicenseNotice; before: number | null }
type NoticeList = { items: NoticeItem[]; unread: number; nextBefore: number | null }
type SettingsEditor = { kind: "settings"; original: LicenseSettings; input: string; reviewed: boolean }
type FeatureEditor = {
  kind: "feature"; tier: LicenseTier; feature: LicenseFeature
  original: FeatureState; selection: string; reviewed: boolean
}
type Editor = SettingsEditor | FeatureEditor
type Pending = { intent: LicenseIntent; message: string }
type FeatureStateRow = FeatureState & { tier: LicenseTier; feature: LicenseFeature }

const SIGN_IN_MESSAGE = "平台登录状态或授权已变化，旧视图已清除；请重新登录后核对。"
const DENIED_SUFFIX = "旧视图已清除，请重新登录或重新进入核对。"

function Gate({ message }: { message: string }) {
  return <section className="saas-section space-y-3" aria-label="授权规则与到期通知">
    <p role="alert" className="text-sm text-destructive">{message}</p>
  </section>
}

export function PlatformLicenseRules({ profile }: { profile: PlatformProfile }) {
  const scope = licenseRulesScope(profile, platformSession())
  if (!hasGlobalSuperAdmin(profile)) {
    return <Gate message="当前平台账号没有全局平台超级管理员授权；未读取授权规则与到期通知。" />
  }
  if (!scope) return <Gate message="平台登录状态已失效或与当前身份不一致，请重新登录后核对。" />
  return <LicenseRulesView key={licenseScopeKey(scope)} profile={profile} scope={scope} />
}

function pendingText(intent: LicenseIntent): string {
  if (intent.kind === "settings") {
    return `平台默认宽限期：${intent.original.default_grace_days} 天 → ${intent.target.default_grace_days} 天`
  }
  if (intent.kind === "feature") {
    const targetMode = intent.targetMode
    const after = targetMode === null
      ? `恢复默认（${FEATURE_MODE_LABELS[intent.original.default_mode]}）`
      : `${FEATURE_MODE_LABELS[targetMode]}（覆盖）`
    return `档位 ${intent.tier} · ${featureLabel(intent.feature)}：${licenseFeatureStateText(intent.original)} → ${after}`
  }
  return `门店 ${intent.notice.store_slug} 的到期提醒 #${intent.notice.id} 标为已读`
}

function LicenseRulesView({ profile, scope }: { profile: PlatformProfile; scope: LicenseScope }) {
  const scopeKey = licenseScopeKey(scope)
  const [tab, setTab] = useState<Tab>("settings")
  const [settingsData, setSettingsData] = useState<LicenseSettings | null>(null)
  const [settingsError, setSettingsError] = useState("")
  const [settingsLoading, setSettingsLoading] = useState(true)
  const [settingsRev, setSettingsRev] = useState(0)
  const [tier, setTier] = useState<LicenseTier>("BASIC")
  const [tierData, setTierData] = useState<LicenseTierFeatures | null>(null)
  const [tierError, setTierError] = useState("")
  const [tierLoading, setTierLoading] = useState(true)
  const [tierRev, setTierRev] = useState(0)
  const [notices, setNotices] = useState<NoticeList | null>(null)
  const [noticesError, setNoticesError] = useState("")
  const [noticesLoading, setNoticesLoading] = useState(true)
  const [noticesRev, setNoticesRev] = useState(0)
  const [moreLoading, setMoreLoading] = useState(false)
  const [moreError, setMoreError] = useState("")
  const [busy, setBusy] = useState(false)
  const [busyKey, setBusyKey] = useState("")
  const [pending, setPending] = useState<Pending | null>(null)
  const [pendingError, setPendingError] = useState("")
  const [feedback, setFeedback] = useState("")
  const [actionError, setActionError] = useState("")
  const [editor, setEditor] = useState<Editor | null>(null)
  const [revoked, setRevoked] = useState("")
  const mounted = useRef(true)
  const profileRef = useRef(profile)
  useEffect(() => {
    profileRef.current = profile
  })
  const openSeq = useRef(0)
  const writeSeq = useRef(0)

  const revoke = useCallback((message: string) => {
    if (!mounted.current) return
    openSeq.current += 1
    writeSeq.current += 1
    setRevoked(message)
    setSettingsData(null); setSettingsError("")
    setTierData(null); setTierError("")
    setNotices(null); setNoticesError(""); setMoreError("")
    setEditor(null); setPending(null); setPendingError("")
    setFeedback(""); setActionError(""); setBusy(false); setBusyKey("")
  }, [])

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; openSeq.current += 1; writeSeq.current += 1 }
  }, [])

  useEffect(() => {
    const checkSession = () => {
      const current = licenseRulesScope(profileRef.current, platformSession())
      if (!current || licenseScopeKey(current) !== scopeKey) revoke(SIGN_IN_MESSAGE)
    }
    const denied = () => revoke(`平台授权已失效，${DENIED_SUFFIX}`)
    const storage = (event: StorageEvent) => {
      if (!event.key || event.key.includes("platform:session")) checkSession()
    }
    const visible = () => { if (!document.hidden) checkSession() }
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, denied)
    globalThis.addEventListener("storage", storage)
    globalThis.addEventListener("focus", checkSession)
    document.addEventListener("visibilitychange", visible)
    return () => {
      globalThis.removeEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, denied)
      globalThis.removeEventListener("storage", storage)
      globalThis.removeEventListener("focus", checkSession)
      document.removeEventListener("visibilitychange", visible)
    }
  }, [revoke, scopeKey])

  useEffect(() => {
    if (tab !== "settings") return
    let active = true
    const started = licenseRulesScope(profileRef.current, platformSession())
    const startedKey = started ? licenseScopeKey(started) : ""
    const run = async () => {
      try {
        const value = parseLicenseSettings(await platformRequest<unknown>("license-settings"))
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        setSettingsData(value); setSettingsError("")
      } catch (cause) {
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        const failure = licenseRequestFailure(cause)
        if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
        else setSettingsError(failure.message)
      } finally { if (active) setSettingsLoading(false) }
    }
    void run()
    return () => { active = false }
  }, [revoke, scopeKey, settingsRev, tab])

  useEffect(() => {
    if (tab !== "tiers") return
    let active = true
    const started = licenseRulesScope(profileRef.current, platformSession())
    const startedKey = started ? licenseScopeKey(started) : ""
    const requestedTier = tier
    const run = async () => {
      try {
        const value = parseLicenseTierFeatures(
          await platformRequest<unknown>(licenseTierFeaturesPath(requestedTier)), requestedTier,
        )
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        setTierData(value); setTierError("")
      } catch (cause) {
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        const failure = licenseRequestFailure(cause)
        if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
        else setTierError(failure.message)
      } finally { if (active) setTierLoading(false) }
    }
    void run()
    return () => { active = false }
  }, [revoke, scopeKey, tab, tier, tierRev])

  useEffect(() => {
    if (tab !== "notices") return
    let active = true
    const started = licenseRulesScope(profileRef.current, platformSession())
    const startedKey = started ? licenseScopeKey(started) : ""
    const run = async () => {
      try {
        const page = parseLicenseNotices(await platformRequest<unknown>("license-notices"))
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        setNotices({ items: page.results.map(notice => ({ notice, before: null })), unread: page.unread, nextBefore: page.next_before })
        setNoticesError(""); setMoreError("")
      } catch (cause) {
        if (!active) return
        if (!started || startedKey !== scopeKey || !licenseScopeMatches(profileRef.current, platformSession(), started)) {
          revoke(SIGN_IN_MESSAGE); return
        }
        const failure = licenseRequestFailure(cause)
        if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
        else setNoticesError(failure.message)
      } finally { if (active) setNoticesLoading(false) }
    }
    void run()
    return () => { active = false }
  }, [noticesRev, revoke, scopeKey, tab])

  function liveWrite(started: LicenseScope, sequence: number): boolean {
    if (!mounted.current || writeSeq.current !== sequence) return false
    if (licenseScopeMatches(profileRef.current, platformSession(), started)) return true
    revoke(SIGN_IN_MESSAGE)
    return false
  }
  function startIntent(): LicenseScope | null {
    const started = licenseRulesScope(profileRef.current, platformSession())
    if (!started || licenseScopeKey(started) !== scopeKey) { revoke(SIGN_IN_MESSAGE); return null }
    return started
  }
  function updateTierState(state: FeatureStateRow) {
    setTierData(prev => prev && prev.tier === state.tier
      ? {
          ...prev,
          features: prev.features.map(item => item.feature === state.feature
            ? { feature: item.feature, mode: state.mode, default_mode: state.default_mode, overridden: state.overridden }
            : item),
        }
      : prev)
  }
  function handleWriteFailure(cause: unknown, intent: LicenseIntent, dialog: boolean) {
    const failure = licenseWriteFailure(cause)
    if (failure.denied) { revoke(`${failure.message}；${DENIED_SUFFIX}`); return }
    if (failure.uncertain) {
      setPending({ intent, message: failure.message }); setPendingError(""); setEditor(null); return
    }
    if (dialog) throw new Error(failure.message)
    setActionError(failure.message)
  }
  function clearMessages() { setFeedback(""); setActionError("") }
  function changeTab(value: string) {
    const next: Tab = value === "tiers" ? "tiers" : value === "notices" ? "notices" : "settings"
    if (next === tab) return
    setTab(next); clearMessages(); setMoreError(""); setEditor(null)
    if (next === "settings") { setSettingsLoading(true); setSettingsError("") }
    else if (next === "tiers") { setTierLoading(true); setTierError("") }
    else { setNoticesLoading(true); setNoticesError("") }
  }
  function retrySettings() { setSettingsLoading(true); setSettingsError(""); setSettingsRev(v => v + 1) }
  function retryTiers() { setTierLoading(true); setTierError(""); setTierRev(v => v + 1) }
  function retryNotices() { setNoticesLoading(true); setNoticesError(""); setMoreError(""); setNoticesRev(v => v + 1) }
  function changeTier(value: string) {
    if (!isLicenseTier(value) || value === tier || busy || pending || editor || tierLoading) return
    setTier(value); setTierData(null); setTierError(""); setTierLoading(true); clearMessages()
  }

  async function beginSettingsEdit() {
    if (busy || pending || settingsLoading || settingsError || !settingsData) return
    const started = startIntent()
    if (!started) return
    const sequence = ++openSeq.current
    setBusy(true); setBusyKey("open-settings"); clearMessages()
    try {
      const fresh = parseLicenseSettings(await platformRequest<unknown>("license-settings"))
      if (!mounted.current || sequence !== openSeq.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      setSettingsData(fresh); setSettingsError("")
      setEditor({ kind: "settings", original: fresh, input: String(fresh.default_grace_days), reviewed: false })
    } catch (cause) {
      if (!mounted.current || sequence !== openSeq.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      const failure = licenseRequestFailure(cause)
      if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
      else setActionError(failure.message)
    } finally {
      if (mounted.current && sequence === openSeq.current) { setBusy(false); setBusyKey("") }
    }
  }

  async function beginFeatureEdit(feature: LicenseFeature) {
    if (!tierData || busy || pending || tierLoading || tierError || editor) return
    const started = startIntent()
    if (!started) return
    const requestedTier = tier
    const sequence = ++openSeq.current
    setBusy(true); setBusyKey(`open-${feature}`); clearMessages()
    try {
      const detail = parseLicenseFeatureDetail(
        await platformRequest<unknown>(licenseTierFeaturePath(requestedTier, feature)),
        { tier: requestedTier, feature },
      )
      if (!mounted.current || sequence !== openSeq.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      updateTierState({
        tier: requestedTier, feature, mode: detail.mode, default_mode: detail.default_mode, overridden: detail.overridden,
      })
      setEditor({
        kind: "feature", tier: requestedTier, feature,
        original: { mode: detail.mode, default_mode: detail.default_mode, overridden: detail.overridden },
        selection: detail.overridden ? detail.mode : RESET_SELECTION, reviewed: false,
      })
    } catch (cause) {
      if (!mounted.current || sequence !== openSeq.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      const failure = licenseRequestFailure(cause)
      if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
      else setActionError(failure.message)
    } finally {
      if (mounted.current && sequence === openSeq.current) { setBusy(false); setBusyKey("") }
    }
  }

  async function submitSettings(edit: SettingsEditor) {
    const target = parseGraceDaysInput(edit.input)
    if (target === null || target === edit.original.default_grace_days || !edit.reviewed) {
      throw new Error("请填写有效且不同的宽限期，并勾选确认。")
    }
    const started = startIntent()
    if (!started) return
    const sequence = ++writeSeq.current
    setBusy(true); setBusyKey("write-settings"); clearMessages()
    try {
      let fresh: LicenseSettings
      try {
        const raw = await platformRequest<unknown>("license-settings")
        if (!liveWrite(started, sequence)) return
        fresh = parseLicenseSettings(raw)
      } catch (cause) {
        if (!liveWrite(started, sequence)) return
        const failure = licenseRequestFailure(cause)
        if (failure.denied) { revoke(`${failure.message}；${DENIED_SUFFIX}`); return }
        throw new Error(`读取原设置失败，未提交修改：${failure.message}`, { cause })
      }
      if (fresh.default_grace_days !== edit.original.default_grace_days) {
        setSettingsData(fresh)
        throw new Error(`平台默认宽限期已变为 ${fresh.default_grace_days} 天，本次未提交；请返回重新核对。`)
      }
      const intent: LicenseSettingsIntent = {
        kind: "settings", scope: started, original: fresh, target: { default_grace_days: target },
      }
      try {
        const raw = await platformRequest<unknown>("license-settings", {
          method: "PUT", data: { default_grace_days: target },
        })
        if (!liveWrite(started, sequence)) return
        const reply = parseLicenseSettings(raw)
        if (reply.default_grace_days !== target) {
          setPending({ intent, message: "保存响应与提交值不一致，结果待核对。" }); setEditor(null); return
        }
        setSettingsData(reply); setSettingsError(""); setEditor(null)
        setFeedback(`平台默认宽限期已更新为 ${reply.default_grace_days} 天。`)
      } catch (cause) {
        if (!liveWrite(started, sequence)) return
        handleWriteFailure(cause, intent, true)
        return
      }
    } finally {
      if (mounted.current && writeSeq.current === sequence) { setBusy(false); setBusyKey("") }
    }
  }

  async function submitFeature(edit: FeatureEditor) {
    const target = featureChangeTarget(edit.feature, edit.original.default_mode, edit.selection)
    if (!target || !featureChangeIsDifferent(edit.original, target) || !edit.reviewed) {
      throw new Error("请选择有效且不同的功能状态，并勾选确认。")
    }
    const started = startIntent()
    if (!started) return
    const sequence = ++writeSeq.current
    const path = licenseTierFeaturePath(edit.tier, edit.feature)
    setBusy(true); setBusyKey(`write-${edit.feature}`); clearMessages()
    try {
      let fresh: FeatureStateRow
      try {
        const detail = parseLicenseFeatureDetail(
          await platformRequest<unknown>(path), { tier: edit.tier, feature: edit.feature },
        )
        if (!liveWrite(started, sequence)) return
        fresh = {
          tier: edit.tier, feature: edit.feature,
          mode: detail.mode, default_mode: detail.default_mode, overridden: detail.overridden,
        }
      } catch (cause) {
        if (!liveWrite(started, sequence)) return
        const failure = licenseRequestFailure(cause)
        if (failure.denied) { revoke(`${failure.message}；${DENIED_SUFFIX}`); return }
        throw new Error(`读取原功能配置失败，未提交修改：${failure.message}`, { cause })
      }
      if (fresh.mode !== edit.original.mode || fresh.overridden !== edit.original.overridden ||
          fresh.default_mode !== edit.original.default_mode) {
        updateTierState(fresh)
        throw new Error(`档位 ${fresh.tier} 的${featureLabel(fresh.feature)}已变化为${licenseFeatureStateText(fresh)}，本次未提交；请返回重新核对。`)
      }
      const intent: LicenseIntent = {
        kind: "feature", scope: started, tier: edit.tier, feature: edit.feature,
        original: { mode: fresh.mode, default_mode: fresh.default_mode, overridden: fresh.overridden },
        targetMode: target.mode,
      }
      try {
        const raw = await platformRequest<unknown>(path, { method: "PUT", data: { mode: target.mode } })
        if (!liveWrite(started, sequence)) return
        const reply = parseLicenseFeatureResult(raw, { tier: edit.tier, feature: edit.feature })
        if (reply.mode !== target.expectedMode || reply.overridden !== target.expectedOverridden ||
            reply.default_mode !== fresh.default_mode) {
          setPending({ intent, message: "保存响应与提交值不一致，结果待核对。" }); setEditor(null); return
        }
        updateTierState(reply); setTierError(""); setEditor(null)
        setFeedback(reply.overridden
          ? `档位 ${edit.tier} 的${featureLabel(edit.feature)}已保存为${FEATURE_MODE_LABELS[reply.mode]}（覆盖）。`
          : `档位 ${edit.tier} 的${featureLabel(edit.feature)}已恢复默认${FEATURE_MODE_LABELS[reply.default_mode]}。`)
      } catch (cause) {
        if (!liveWrite(started, sequence)) return
        handleWriteFailure(cause, intent, true)
        return
      }
    } finally {
      if (mounted.current && writeSeq.current === sequence) { setBusy(false); setBusyKey("") }
    }
  }

  async function markNoticeRead(item: NoticeItem) {
    if (busy || pending || noticesLoading || moreLoading || noticesError || item.notice.is_read) return
    const started = startIntent()
    if (!started) return
    const sequence = ++writeSeq.current
    const intent: LicenseIntent = {
      kind: "notice", scope: started,
      notice: { id: item.notice.id, store_slug: item.notice.store_slug }, before: item.before,
    }
    setBusy(true); setBusyKey(`read:${item.notice.id}`); clearMessages()
    try {
      await platformRequest<unknown>(licenseNoticeReadPath(item.notice.id), { method: "POST", data: {} })
      if (!liveWrite(started, sequence)) return
      setNotices(prev => prev
        ? {
            ...prev,
            unread: Math.max(0, prev.unread - 1),
            items: prev.items.map(row => row.notice.id === item.notice.id
              ? { ...row, notice: { ...row.notice, is_read: true } } : row),
          }
        : prev)
      setFeedback("到期提醒已标为已读。")
    } catch (cause) {
      if (!liveWrite(started, sequence)) return
      handleWriteFailure(cause, intent, false)
    } finally {
      if (mounted.current && writeSeq.current === sequence) { setBusy(false); setBusyKey("") }
    }
  }

  async function loadMoreNotices() {
    if (!notices || notices.nextBefore === null || noticesLoading || moreLoading || busy || pending) return
    const started = startIntent()
    if (!started) return
    const before = notices.nextBefore
    setMoreLoading(true); setMoreError("")
    try {
      const page = parseLicenseNotices(await platformRequest<unknown>(licenseNoticesPath(before)))
      if (!mounted.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      setNotices(prev => {
        if (!prev) {
          return { items: page.results.map(notice => ({ notice, before })), unread: page.unread, nextBefore: page.next_before }
        }
        const seen = new Set(prev.items.map(row => row.notice.id))
        const added = page.results.filter(notice => !seen.has(notice.id)).map(notice => ({ notice, before }))
        return { items: [...prev.items, ...added], unread: page.unread, nextBefore: page.next_before }
      })
    } catch (cause) {
      if (!mounted.current) return
      if (!licenseScopeMatches(profileRef.current, platformSession(), started)) { revoke(SIGN_IN_MESSAGE); return }
      const failure = licenseRequestFailure(cause)
      if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
      else setMoreError(failure.message)
    } finally { if (mounted.current) setMoreLoading(false) }
  }

  async function verifyPending() {
    const activePending = pending
    if (!activePending || busy) return
    const intent = activePending.intent
    if (!licenseScopeMatches(profileRef.current, platformSession(), intent.scope)) { revoke(SIGN_IN_MESSAGE); return }
    const sequence = ++writeSeq.current
    setBusy(true); setBusyKey("verify"); setPendingError(""); clearMessages()
    try {
      if (intent.kind === "settings") {
        const current = parseLicenseSettings(await platformRequest<unknown>("license-settings"))
        if (!liveWrite(intent.scope, sequence)) return
        const result = reconcileLicenseSettings(intent, current)
        setSettingsData(current)
        if (result === "APPLIED") {
          setPending(null); setSettingsError("")
          setFeedback(`已核对原设置：平台默认宽限期已为 ${current.default_grace_days} 天。`)
        } else if (result === "NOT_APPLIED") {
          setPending(null)
          setEditor({ kind: "settings", original: current, input: String(intent.target.default_grace_days), reviewed: false })
          setFeedback(`核对原设置：修改未生效，当前仍为 ${current.default_grace_days} 天；请重新确认原修改。`)
        } else {
          setPending(null); setSettingsError("")
          setFeedback(`原设置已变为 ${current.default_grace_days} 天，已重新读取；请核对后再操作。`)
        }
      } else if (intent.kind === "feature") {
        const detail = parseLicenseFeatureDetail(
          await platformRequest<unknown>(licenseTierFeaturePath(intent.tier, intent.feature)),
          { tier: intent.tier, feature: intent.feature },
        )
        if (!liveWrite(intent.scope, sequence)) return
        updateTierState(detail)
        const result = reconcileLicenseFeature(intent, detail)
        if (result === "APPLIED") {
          setPending(null); setTierError("")
          setFeedback(`已核对原配置：档位 ${intent.tier} 的${featureLabel(intent.feature)}已为${licenseFeatureStateText(detail)}。`)
        } else if (result === "NOT_APPLIED") {
          setPending(null)
          setEditor({
            kind: "feature", tier: intent.tier, feature: intent.feature,
            original: { mode: detail.mode, default_mode: detail.default_mode, overridden: detail.overridden },
            selection: intent.targetMode === null ? RESET_SELECTION : intent.targetMode, reviewed: false,
          })
          setFeedback(`核对原配置：修改未生效，当前仍为${licenseFeatureStateText(detail)}；请重新确认原修改。`)
        } else {
          setPending(null)
          setFeedback(`原配置已变化为${licenseFeatureStateText(detail)}，已重新读取；请核对后再操作。`)
        }
      } else {
        const page = parseLicenseNotices(await platformRequest<unknown>(licenseNoticesPath(intent.before)))
        if (!liveWrite(intent.scope, sequence)) return
        const result = reconcileLicenseNotice(intent, page)
        if (result === "APPLIED") {
          setNotices(prev => prev
            ? {
                ...prev,
                unread: page.unread,
                items: prev.items.map(row => row.notice.id === intent.notice.id
                  ? { ...row, notice: { ...row.notice, is_read: true } } : row),
              }
            : prev)
          setPending(null); setFeedback("已核对原通知：已标为已读。")
        } else if (result === "NOT_APPLIED") {
          setNotices(prev => prev ? { ...prev, unread: page.unread } : prev)
          setPending(null); setFeedback("核对原通知：仍未标为已读；可重新点击标为已读。")
        } else {
          setPending(null); setNoticesLoading(true); setNoticesError(""); setNoticesRev(v => v + 1)
          setFeedback("原通知状态或查询结果已变化，已重新读取；请核对后再操作。")
        }
      }
    } catch (cause) {
      if (!liveWrite(intent.scope, sequence)) return
      const failure = licenseRequestFailure(cause)
      if (failure.denied) revoke(`${failure.message}；${DENIED_SUFFIX}`)
      else setPendingError(failure.message)
    } finally {
      if (mounted.current && writeSeq.current === sequence) { setBusy(false); setBusyKey("") }
    }
  }

  if (revoked) return <Gate message={revoked} />

  const settingsEditor = editor && editor.kind === "settings" ? editor : null
  const featureEditor = editor && editor.kind === "feature" ? editor : null
  const settingsTarget = settingsEditor ? parseGraceDaysInput(settingsEditor.input) : null
  const settingsChanged = settingsEditor !== null && settingsTarget !== null &&
    settingsTarget !== settingsEditor.original.default_grace_days
  const featureTarget: FeatureChangeTarget | null = featureEditor
    ? featureChangeTarget(featureEditor.feature, featureEditor.original.default_mode, featureEditor.selection)
    : null
  const featureChanged = featureEditor !== null && featureTarget !== null &&
    featureChangeIsDifferent(featureEditor.original, featureTarget)
  const writeBlocked = busy || !!pending || !!revoked
  let featureAfter = "—"
  if (featureEditor && featureTarget) {
    const targetMode = featureTarget.mode
    featureAfter = targetMode === null
      ? `恢复默认（${FEATURE_MODE_LABELS[featureEditor.original.default_mode]}）`
      : `${FEATURE_MODE_LABELS[targetMode]}（覆盖）`
  }

  return <section className="saas-section space-y-4" aria-label="授权规则与到期通知"
    aria-busy={busy || settingsLoading || tierLoading || noticesLoading || moreLoading || undefined}>
    <Tabs value={tab} onValueChange={changeTab}>
      <TabsList aria-label="授权规则分段">
        <TabsTrigger value="settings">默认授权配置</TabsTrigger>
        <TabsTrigger value="tiers">套餐默认功能</TabsTrigger>
        <TabsTrigger value="notices">到期通知{notices ? `（未读 ${notices.unread}）` : ""}</TabsTrigger>
      </TabsList>
    </Tabs>
    {feedback && <p role="status" className="text-sm">{feedback}</p>}
    {actionError && <p role="alert" className="text-sm text-destructive">{actionError}</p>}
    {pending && <section role="alert" className="space-y-2 rounded-md border border-warning/50 bg-warning/5 p-3 text-sm">
      <p className="font-medium">操作结果待核对</p>
      <p>{pendingText(pending.intent)}</p>
      <p className="text-xs text-muted-foreground">上次提交：{pending.message}。不会自动重试；请先读取同一原记录核对。</p>
      {pendingError && <p role="alert" className="text-xs text-destructive">{pendingError}</p>}
      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void verifyPending()}>
        {busy && busyKey === "verify" ? "正在核对…" : "读取原记录核对"}
      </Button>
    </section>}

    {tab === "settings" && <section className="space-y-3" role="tabpanel" aria-label="默认授权配置">
      <div>
        <h3 className="text-sm font-semibold">平台默认宽限期</h3>
        <p className="text-xs text-muted-foreground">影响所有未单独设置宽限期的门店；调整前先读取当前原值。</p>
      </div>
      {settingsError && <ReadErrorNotice error={settingsError} retry={retrySettings} hasSnapshot={!!settingsData} />}
      {settingsLoading && settingsData && <p role="status" className="text-xs text-muted-foreground">正在刷新默认授权配置…</p>}
      <div className="overflow-x-auto rounded-lg border" aria-busy={settingsLoading || undefined}>
        <table className="w-full text-left text-sm">
          <caption className="sr-only">平台默认授权配置</caption>
          <thead><tr className="border-b text-xs text-muted-foreground">
            <th className="p-2">配置项</th><th className="p-2">当前值</th><th className="p-2">作用范围</th><th className="p-2 text-right">操作</th>
          </tr></thead>
          <tbody>
            {settingsData ? <tr>
              <td className="p-2 font-medium">平台默认宽限期</td>
              <td className="p-2 tabular-nums">{settingsData.default_grace_days} 天</td>
              <td className="p-2">未单独设置宽限期的门店</td>
              <td className="p-2 text-right">
                <Button type="button" size="sm" variant="outline"
                  disabled={writeBlocked || settingsLoading || !!settingsError || !settingsData}
                  onClick={() => void beginSettingsEdit()}>
                  {busy && busyKey === "open-settings" ? "读取中…" : "调整"}
                </Button>
              </td>
            </tr> : <tr><td colSpan={4} className="p-3 text-sm text-muted-foreground">
              {settingsError ? "默认授权配置尚未读取。" : "正在读取默认授权配置…"}
            </td></tr>}
          </tbody>
        </table>
      </div>
    </section>}

    {tab === "tiers" && <section className="space-y-3" role="tabpanel" aria-label="套餐默认功能">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <label className="flex items-center gap-2 text-sm">
          <span>授权档位</span>
          <select className="h-9 rounded-md border bg-background px-2 text-sm" value={tier}
            disabled={writeBlocked || !!editor || tierLoading} onChange={event => changeTier(event.target.value)}>
            {LICENSE_TIERS.map(item => <option key={item} value={item}>{LICENSE_TIER_LABELS[item]}</option>)}
          </select>
        </label>
        <Button type="button" size="sm" variant="outline" disabled={writeBlocked || tierLoading} onClick={retryTiers}>
          {tierError ? "重试读取" : "刷新"}
        </Button>
      </div>
      {tierError && <ReadErrorNotice error={tierError} retry={retryTiers} hasSnapshot={!!tierData} />}
      {tierData && <dl className="flex flex-wrap gap-x-6 gap-y-1 text-sm">
        <div><dt className="inline text-muted-foreground">年费：</dt><dd className="inline tabular-nums">¥{formatRmbFen(tierData.annual_price_fen)}</dd></div>
        <div><dt className="inline text-muted-foreground">老板上限：</dt><dd className="inline tabular-nums">{tierData.boss_limit === null ? "不限" : tierData.boss_limit}</dd></div>
        <div><dt className="inline text-muted-foreground">陪玩上限：</dt><dd className="inline tabular-nums">{tierData.provider_limit === null ? "不限" : tierData.provider_limit}</dd></div>
      </dl>}
      {tierLoading && tierData && <p role="status" className="text-xs text-muted-foreground">正在刷新套餐功能配置…</p>}
      <div className="overflow-x-auto rounded-lg border" aria-busy={tierLoading || undefined}>
        <table className="w-full min-w-[760px] text-left text-sm">
          <caption className="sr-only">套餐默认功能与覆盖配置</caption>
          <thead><tr className="border-b text-xs text-muted-foreground">
            <th className="p-2">增值功能</th><th className="p-2">当前模式</th><th className="p-2">默认模式</th><th className="p-2">来源</th><th className="p-2 text-right">操作</th>
          </tr></thead>
          <tbody>
            {tierData ? tierData.features.map(item => <tr key={item.feature} className="border-b align-top last:border-0">
              <td className="p-2"><span className="font-medium">{featureLabel(item.feature)}</span><span className="ml-1 font-mono text-xs text-muted-foreground">{item.feature}</span></td>
              <td className="p-2">{FEATURE_MODE_LABELS[item.mode]}</td>
              <td className="p-2 text-muted-foreground">{FEATURE_MODE_LABELS[item.default_mode]}</td>
              <td className="p-2">{item.overridden ? "已覆盖" : "默认"}</td>
              <td className="p-2 text-right">
                <Button type="button" size="sm" variant="outline"
                  disabled={writeBlocked || tierLoading || !!tierError || !tierData || !!editor}
                  onClick={() => void beginFeatureEdit(item.feature)}>
                  {busy && busyKey === `open-${item.feature}` ? "读取中…" : "调整"}
                </Button>
              </td>
            </tr>) : <tr><td colSpan={5} className="p-3 text-sm text-muted-foreground">
              {tierError ? "套餐功能配置尚未读取。" : "正在读取套餐功能配置…"}
            </td></tr>}
          </tbody>
        </table>
      </div>
    </section>}

    {tab === "notices" && <section className="space-y-3" role="tabpanel" aria-label="到期通知">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm">未读 <strong className="tabular-nums">{notices ? notices.unread : "—"}</strong> 条</p>
        <Button type="button" size="sm" variant="outline" disabled={writeBlocked || noticesLoading} onClick={retryNotices}>
          {notices ? "刷新提醒" : "重试读取"}
        </Button>
      </div>
      {noticesError && <ReadErrorNotice error={noticesError} retry={retryNotices} hasSnapshot={!!notices} />}
      {noticesLoading && notices && <p role="status" className="text-xs text-muted-foreground">正在刷新到期提醒…</p>}
      <div className="overflow-x-auto rounded-lg border" aria-busy={noticesLoading || moreLoading || undefined}>
        <table className="w-full min-w-[760px] text-left text-sm">
          <caption className="sr-only">本人到期提醒与已读状态</caption>
          <thead><tr className="border-b text-xs text-muted-foreground">
            <th className="p-2">状态</th><th className="p-2">创建时间</th><th className="p-2">门店</th><th className="p-2">提醒</th><th className="p-2 text-right">操作</th>
          </tr></thead>
          <tbody>
            {notices && notices.items.map(item => <tr key={item.notice.id} className="border-b align-top last:border-0">
              <td className="p-2 whitespace-nowrap">{item.notice.is_read ? <span className="text-muted-foreground">已读</span> : <span className="font-medium">未读</span>}</td>
              <td className="p-2 whitespace-nowrap text-xs">{formatDateTime(item.notice.created_at)}</td>
              <td className="p-2"><code className="text-xs">{item.notice.store_slug}</code><span className="block text-xs text-muted-foreground">{item.notice.source === "LICENSE" ? "授权" : "营业执照"}</span></td>
              <td className="p-2"><p className="font-medium">{item.notice.title}</p><p className="text-xs text-muted-foreground">{item.notice.detail}</p></td>
              <td className="p-2 text-right">
                {item.notice.is_read ? <span className="text-xs text-muted-foreground">—</span> : (
                  <Button type="button" size="sm" variant="outline"
                    disabled={writeBlocked || noticesLoading || moreLoading || !!noticesError}
                    onClick={() => void markNoticeRead(item)}>
                    {busy && busyKey === `read:${item.notice.id}` ? "处理中…" : "标为已读"}
                  </Button>
                )}
              </td>
            </tr>)}
            {!notices && <tr><td colSpan={5} className="p-3 text-sm text-muted-foreground">
              {noticesError ? "到期提醒尚未读取。" : "正在读取到期提醒…"}
            </td></tr>}
            {notices && !notices.items.length && <tr><td colSpan={5} className="p-6 text-center text-muted-foreground" role="status">暂无到期提醒。</td></tr>}
          </tbody>
        </table>
      </div>
      {moreError && <div role="alert" className="flex flex-wrap items-center justify-between gap-2 text-sm text-destructive">
        <span>{moreError}</span>
        <Button type="button" size="sm" variant="outline" disabled={writeBlocked || moreLoading} onClick={() => void loadMoreNotices()}>重试读取下一页</Button>
      </div>}
      {notices && notices.nextBefore !== null && <div className="flex justify-center">
        <Button type="button" size="sm" variant="outline" disabled={writeBlocked || noticesLoading || moreLoading} onClick={() => void loadMoreNotices()}>
          {moreLoading ? "正在读取…" : "加载更多"}
        </Button>
      </div>}
    </section>}

    {settingsEditor && <MutationDialog
      title="调整平台默认宽限期"
      description="影响所有未单独设置宽限期的门店；保存后立即按新宽限期计算授权状态与到期、宽限期提醒。"
      submitText="确认保存默认宽限期"
      confirmDiscard
      disabled={!settingsChanged || !settingsEditor.reviewed || writeBlocked}
      onClose={() => setEditor(null)}
      onSubmit={() => submitSettings(settingsEditor)}
    >
      <dl className="grid gap-2 text-sm sm:grid-cols-2">
        <div><dt className="text-muted-foreground">原值（服务端当前）</dt><dd>{settingsEditor.original.default_grace_days} 天</dd></div>
        <div><dt className="text-muted-foreground">修改后</dt><dd>{settingsTarget === null ? "—" : `${settingsTarget} 天`}</dd></div>
      </dl>
      <label className="block space-y-1 text-sm">
        <span>新的默认宽限期（整数天，0–{MAX_GRACE_DAYS}）</span>
        <Input name="default_grace_days" inputMode="numeric" value={settingsEditor.input} disabled={busy}
          onChange={event => setEditor(old => old && old.kind === "settings"
            ? { ...old, input: event.target.value, reviewed: false } : old)} />
      </label>
      {settingsEditor.input.trim() !== "" && settingsTarget === null &&
        <p role="alert" className="text-xs text-destructive">宽限期须为 0–{MAX_GRACE_DAYS} 的整数天。</p>}
      {settingsTarget !== null && !settingsChanged &&
        <p className="text-xs text-muted-foreground">值与当前一致，无需保存。</p>}
      <p className="rounded-md bg-muted/20 p-3 text-xs text-muted-foreground">
        影响范围：所有未单独设置宽限期的门店；已单独设置单店宽限期的门店不受影响。修改后立即影响这些门店的授权状态推进及到期、宽限期提醒。
      </p>
      <label className="flex items-start gap-2 text-sm">
        <input type="checkbox" className="mt-1 size-4 accent-primary" checked={settingsEditor.reviewed}
          disabled={!settingsChanged || busy}
          onChange={event => setEditor(old => old && old.kind === "settings"
            ? { ...old, reviewed: event.target.checked } : old)} />
        已核对原值 {settingsEditor.original.default_grace_days} 天与修改后 {settingsTarget === null ? "—" : `${settingsTarget} 天`}，并确认影响范围。
      </label>
    </MutationDialog>}

    {featureEditor && <MutationDialog
      title={`调整档位 ${featureEditor.tier} · ${featureLabel(featureEditor.feature)}`}
      description="保存后立即按新配置重新计算该档位门店的功能模式并刷新授权缓存。"
      submitText="确认保存功能配置"
      confirmDiscard
      disabled={!featureChanged || !featureEditor.reviewed || writeBlocked}
      onClose={() => setEditor(null)}
      onSubmit={() => submitFeature(featureEditor)}
    >
      <dl className="grid gap-2 text-sm sm:grid-cols-2">
        <div><dt className="text-muted-foreground">档位 / 功能</dt>
          <dd>{featureEditor.tier} · {featureLabel(featureEditor.feature)}<span className="ml-1 font-mono text-xs text-muted-foreground">{featureEditor.feature}</span></dd></div>
        <div><dt className="text-muted-foreground">默认模式</dt><dd>{FEATURE_MODE_LABELS[featureEditor.original.default_mode]}</dd></div>
        <div><dt className="text-muted-foreground">原值（服务端当前）</dt><dd>{licenseFeatureStateText(featureEditor.original)}</dd></div>
        <div><dt className="text-muted-foreground">修改后</dt><dd>{featureAfter}</dd></div>
      </dl>
      <label className="block space-y-1 text-sm">
        <span>功能模式（仅可选该功能允许的枚举）</span>
        <select name="feature_mode" className="h-9 w-full rounded-md border bg-background px-2 text-sm"
          value={featureEditor.selection} disabled={busy}
          onChange={event => setEditor(old => old && old.kind === "feature"
            ? { ...old, selection: event.target.value, reviewed: false } : old)}>
          <option value={RESET_SELECTION}>恢复默认（{FEATURE_MODE_LABELS[featureEditor.original.default_mode]}）</option>
          {featureModes(featureEditor.feature).map((mode: FeatureMode) => <option key={mode} value={mode}>
            {FEATURE_MODE_LABELS[mode]}{mode === featureEditor.original.default_mode ? "（默认值）" : ""}
          </option>)}
        </select>
      </label>
      <p className="rounded-md bg-muted/20 p-3 text-xs text-muted-foreground">
        影响范围：所有当前及后续使用档位 {featureEditor.tier} 的门店；保存后立即重新计算功能模式并刷新授权缓存。核心订单、履约与资金功能不可通过此配置关闭；已发权益和在途交易按既定规则保留。
      </p>
      <label className="flex items-start gap-2 text-sm">
        <input type="checkbox" className="mt-1 size-4 accent-primary" checked={featureEditor.reviewed}
          disabled={!featureChanged || busy}
          onChange={event => setEditor(old => old && old.kind === "feature"
            ? { ...old, reviewed: event.target.checked } : old)} />
        已核对原值 {licenseFeatureStateText(featureEditor.original)} 与修改后 {featureAfter}，并确认影响范围。
      </label>
    </MutationDialog>}
  </section>
}
