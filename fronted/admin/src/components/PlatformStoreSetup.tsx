import { useEffect, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { MutationDialog, Status } from "@/components/business"
import { COIN_UNIT, formatRmb, type CoinUnitsPerCoin } from "@pilot/shared"
import { amountToCoinNumber, parseDepositTarget, parseRuleCoinAmount } from "@/lib/format"
import { platformRequest } from "@/lib/platform-session"
import { canCheckSetupItem, nextSetupStep, setupStatusLabels, setupStatusSummary, type SetupItem } from "@/lib/setup-checklist"
import {
  canSubmitOpening,
  openingAccessDenied,
  openingConfigDraftChanged,
  openingConfigHint,
  openingNameConfirmed,
  openingReadFailureMessage,
  openingReadinessSummary,
  openingSubmitFailureMessage,
  parseOpeningReadiness,
  parseOpeningSubmitResult,
  type OpeningReadiness,
} from "@/lib/platform-opening-readiness"
import PlatformPointsSetup, { type PointsTerms, type PointsUsage } from "@/components/PlatformPointsSetup"

type Evidence = SetupItem & { message: string; snapshot?: { fingerprint: string; fields: { label: string; value: string }[] } }
type WithdrawalRules = { min_amount: number; balance_threshold: number | null; tax_rate: number; coin_units_per_coin?: CoinUnitsPerCoin }
type DepositTargets = { cash_target: number; earnings_target: number; version: number; deposit_percent: number; coin_units_per_coin?: CoinUnitsPerCoin }
type Setup = { capability: string; store: { currency_name: string }; evidence: Evidence[]; capacity: { max_concurrent_orders: number; version: number } | null; grab_window: { window_seconds: number | null; version: number } | null; points_terms: PointsTerms | null; points_usage: PointsUsage | null; points_usage_enforcement_available: boolean; clocks?: { aftersale_hours: number; income_freeze_hours: number; version: number } | null; deposit?: { targets: DepositTargets; percent_fingerprint: string; percent_state: "VALID" | "MISSING" | "INVALID" } | null; withdrawal?: { rules: WithdrawalRules; fingerprint: string }; monthly_cutover?: { configured: boolean; activated_at: string | null; available: boolean } }

type Field = "limit" | "grab_seconds" | "aftersale" | "freeze" | "cash" | "earnings" | "percent" | "withdraw_min" | "withdraw_threshold" | "withdraw_rate"
// 服务端配置 → 各输入框草稿，等同于原来在 effect 里逐项回填的字符串。
function formValues(data: Setup | null): Record<Field, string> {
  const depositTargets = data?.deposit?.targets
  const depositUnits = depositTargets?.coin_units_per_coin ?? COIN_UNIT
  const rules = data?.withdrawal?.rules
  const units = rules?.coin_units_per_coin ?? COIN_UNIT
  return {
    limit: data?.capacity ? String(data.capacity.max_concurrent_orders) : "",
    grab_seconds: data?.grab_window?.window_seconds == null ? "" : String(data.grab_window.window_seconds),
    aftersale: data?.clocks ? String(data.clocks.aftersale_hours) : "",
    freeze: data?.clocks ? String(data.clocks.income_freeze_hours) : "",
    cash: depositTargets ? formatRmb(depositTargets.cash_target, depositUnits) : "",
    earnings: depositTargets ? formatRmb(depositTargets.earnings_target, depositUnits) : "",
    percent: data?.deposit ? String(data.deposit.targets.deposit_percent) : "",
    withdraw_min: rules ? String(amountToCoinNumber(rules.min_amount, units)) : "",
    withdraw_threshold: rules?.balance_threshold == null ? "" : String(amountToCoinNumber(rules.balance_threshold, units)),
    withdraw_rate: rules ? String(rules.tax_rate) : "",
  }
}

export function PlatformStoreSetup({ store, canSetup, canEditClocks, canEditDeposit, canEditWithdraw, onChanged, onClose }: {
  store: { id: number; name: string; status: string; initialized_at: string | null }
  canSetup: boolean
  canEditClocks: boolean
  canEditDeposit: boolean
  canEditWithdraw: boolean
  onChanged: () => void
  onClose: () => void
}) {
  const [data, setData] = useState<Setup | null>(null)
  const settings = useRef<HTMLDivElement>(null)
  const mounted = useRef(true)
  const readinessSequence = useRef(0)
  const submittingOpening = useRef(false)
  // 各项配置的编辑草稿与读取到的版本绑定：版本一变就回落到服务端值，等同原来在 effect 里回填。
  const [draft, setDraft] = useState<{ source: unknown; values: Record<Field, string> } | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [blocked, setBlocked] = useState(false)
  const [confirmingCapacity, setConfirmingCapacity] = useState(false)
  const [confirmingGrab, setConfirmingGrab] = useState(false)
  const [confirmingClocks, setConfirmingClocks] = useState(false)
  const [confirmingDeposit, setConfirmingDeposit] = useState<"targets" | "percent" | null>(null)
  const [confirmingWithdraw, setConfirmingWithdraw] = useState(false)
  const [confirmingMonthly, setConfirmingMonthly] = useState(false)
  const [confirming, setConfirming] = useState<Evidence | null>(null)
  const [revision, setRevision] = useState(0)
  const [readiness, setReadiness] = useState<OpeningReadiness | null>(null)
  const [readinessLoading, setReadinessLoading] = useState(false)
  const [readinessError, setReadinessError] = useState("")
  const [readinessDenied, setReadinessDenied] = useState(false)
  const [openingRefresh, setOpeningRefresh] = useState(0)
  const [openingExpanded, setOpeningExpanded] = useState(true)
  const [confirmingOpening, setConfirmingOpening] = useState(false)
  const [openingName, setOpeningName] = useState("")
  const [openingSubmitting, setOpeningSubmitting] = useState(false)
  const [openingLocked, setOpeningLocked] = useState(false)
  const [openingFailure, setOpeningFailure] = useState("")
  const openingSucceeded = useRef(false)
  const openingEligible = Boolean(store.initialized_at) && store.status === "CONFIGURING"
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useEffect(() => {
    let active = true
    function load() {
      setLoading(true); setError("")
      platformRequest<Setup>(`store-management/${store.id}/setup`).then(result => {
        if (!active) return
        setData(result)
      }).catch(cause => { if (active) { setData(null); setError(cause instanceof Error ? cause.message : "门店配置读取失败") } })
        .finally(() => { if (active) setLoading(false) })
    }
    load()
    return () => { active = false }
  }, [store.id, revision])
  useEffect(() => {
    if (!openingEligible) return
    let active = true
    const requestSequence = ++readinessSequence.current
    function loadReadiness() {
      setReadinessLoading(true)
      setReadinessError("")
      setReadinessDenied(false)
      void platformRequest<unknown>(`store-management/${store.id}/setup/readiness`).then(result => {
        if (!active || requestSequence !== readinessSequence.current) return
        try {
          setReadiness(parseOpeningReadiness(result))
        } catch (cause) {
          setReadiness(null)
          setOpeningExpanded(true)
          setReadinessError(cause instanceof Error ? cause.message : "开业自检读取失败，请刷新重试。")
        }
      }).catch(cause => {
        if (!active || requestSequence !== readinessSequence.current) return
        setReadiness(null)
        setOpeningExpanded(true)
        setReadinessDenied(openingAccessDenied(cause))
        setReadinessError(openingReadFailureMessage(cause))
      }).finally(() => {
        if (active && requestSequence === readinessSequence.current) setReadinessLoading(false)
      })
    }
    loadReadiness()
    return () => { active = false }
  }, [store.id, openingEligible, revision, openingRefresh])
  const serverValues = formValues(data)
  const saved = draft && data && draft.source === data ? draft.values : serverValues
  const configDirty = openingConfigDraftChanged(data, draft, serverValues)
  // 重新读取后旧草稿自动失效，blocked 随之解除（只清提示，不派生业务状态）。
  // eslint-disable-next-line react-hooks/set-state-in-effect -- 读取到新配置时清掉上一次的锁定提示
  useEffect(() => { if (data) setBlocked(false) }, [data])
  const setField = (key: Field) => (value: string) => setDraft({ source: data, values: { ...saved, [key]: value } })
  const limit = saved.limit, grabSeconds = saved.grab_seconds, aftersale = saved.aftersale, freeze = saved.freeze,
    cash = saved.cash, earnings = saved.earnings, percent = saved.percent,
    withdrawMin = saved.withdraw_min, withdrawThreshold = saved.withdraw_threshold, withdrawRate = saved.withdraw_rate
  const setLimit = setField("limit"), setGrabSeconds = setField("grab_seconds"), setAftersale = setField("aftersale"), setFreeze = setField("freeze"),
    setCash = setField("cash"), setEarnings = setField("earnings"), setPercent = setField("percent"),
    setWithdrawMin = setField("withdraw_min"), setWithdrawThreshold = setField("withdraw_threshold"), setWithdrawRate = setField("withdraw_rate")
  const validLimit = /^[1-9]\d*$/.test(limit) && Number(limit) <= 2147483647
  const capacity = data?.capacity
  const grabWindow = data?.grab_window
  const clocks = data?.clocks
  const deposit = data?.deposit
  const depositUnits = deposit?.targets.coin_units_per_coin ?? COIN_UNIT
  const cashRaw = parseDepositTarget(cash, depositUnits)
  const earningsRaw = parseDepositTarget(earnings, depositUnits)
  const withdrawal = data?.withdrawal
  const withdrawUnits = withdrawal?.rules.coin_units_per_coin ?? COIN_UNIT
  const withdrawStep = withdrawUnits === COIN_UNIT ? 0.1 : 0.01
  const withdrawMinRaw = parseRuleCoinAmount(withdrawMin, withdrawUnits)
  const withdrawThresholdRaw = parseRuleCoinAmount(withdrawThreshold, withdrawUnits)
  const editableField: Record<string, string | undefined> = {
    capacity: capacity ? "limit" : undefined,
    grab_window: grabWindow ? "grab_seconds" : undefined,
    settlement_clocks: canEditClocks && clocks ? "aftersale" : undefined,
    deposit_targets: canEditDeposit && deposit ? "cash" : undefined,
    deposit_percent: canEditDeposit && deposit ? "percent" : undefined,
    withdraw: canEditWithdraw && withdrawal ? "withdraw_min" : undefined,
  }
  const mayConfirm = (item: Evidence) => canCheckSetupItem(item) && !!item.snapshot
  const next = data && nextSetupStep(data.evidence, item => !!editableField[item.key], mayConfirm)
  const focusConfig = (key: string) => {
    const name = editableField[key]
    if (name) settings.current?.querySelector<HTMLInputElement>(`input[name="${name}"]`)?.focus()
  }
  const validHours = (value: string) => /^\d+$/.test(value) && Number(value) <= 8760
  const validPercent = /^\d+$/.test(percent) && Number(percent) <= 100
  const validWithdrawRate = /^\d+$/.test(withdrawRate) && Number(withdrawRate) <= 100
  const openingGate = {
    canSetup, store, readiness,
    loading: loading || readinessLoading || openingSubmitting,
    error: !!readinessError, denied: readinessDenied, configBlocked: blocked, failureLocked: openingLocked,
    configReady: !!data && !error, configError: !!error, configDirty,
  }
  const openingReady = openingEligible && canSubmitOpening(openingGate)
  const configHint = openingConfigHint(openingGate)
  const showConfigHint = !!configHint && (!loading || !!data)
  const nameMatches = openingNameConfirmed(store.name, openingName)
  const openingCanSubmit = openingReady && nameMatches
  return <Dialog open onOpenChange={open => { if (!open && !loading && !openingSubmitting) onClose() }}><DialogContent closeDisabled={loading || openingSubmitting} className="max-h-[90vh] overflow-y-auto sm:max-w-4xl">
    <DialogHeader><DialogTitle>配置核对：{store.name}</DialogTitle><DialogDescription>{openingEligible ? "逐项核对本店规则的当前值，并查看开业自检结果和提交开业。" : "逐项核对本店规则的当前值并保存修改。"}</DialogDescription></DialogHeader>
    {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
    {blocked && <p role="alert" className="text-sm text-destructive">操作结果或配置版本需要核对，请重新读取后再操作。</p>}
    {loading && <p role="status" className="text-sm text-muted-foreground">正在读取本店配置…</p>}
    {openingEligible && <section aria-label="开业自检" aria-busy={readinessLoading || undefined} className="rounded-lg border">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b p-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-medium">开业自检</h3>
            {readiness && !readinessDenied
              ? <Status value={readiness.blocked_count > 0 ? "BLOCKED" : "READY"} label={openingReadinessSummary(readiness, !!configHint)} tone={readiness.blocked_count > 0 ? "destructive" : readiness.can_open && readiness.opening_implemented && !configHint ? "success" : "warning"} />
              : <p className="text-xs text-muted-foreground" role="status">
                {readinessDenied ? "当前平台账号无开业自检权限" : readinessLoading ? "正在读取开业自检…" : readinessError ? "开业自检暂不可用" : "开业自检尚未读取"}
              </p>}
          </div>
          {showConfigHint && <p role="alert" className="text-xs text-warning">{configHint}</p>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button size="sm" variant="outline" disabled={readinessLoading} onClick={() => setOpeningRefresh(value => value + 1)}>{readinessLoading ? "正在刷新…" : "刷新自检"}</Button>
          <Button size="sm" variant="outline" aria-expanded={openingExpanded} aria-controls="platform-opening-readiness-body" onClick={() => setOpeningExpanded(value => !value)}>{openingExpanded ? "收起" : "展开"}</Button>
          {openingReady && <Button size="sm" disabled={openingSubmitting} onClick={() => { setOpeningName(""); setConfirmingOpening(true) }}>确认开业</Button>}
        </div>
      </header>
      {openingExpanded && <div id="platform-opening-readiness-body" className="min-w-0 space-y-3 p-3 text-sm">
        {readinessLoading && <p role="status" className="text-xs text-muted-foreground">正在刷新开业自检，当前结果可能已变化。</p>}
        {readinessError && <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-sm text-destructive">{readinessError}</p>}
        {readiness && !readinessDenied && <>
          {!(configHint && readiness.can_open) && <p className="text-sm text-muted-foreground">{readiness.message}</p>}
          {readiness.blockers.length > 0 && <ul className="space-y-2">{readiness.blockers.map(blocker => <li key={blocker.key} className="min-w-0">
            <p>{blocker.message}</p>
            {blocker.details.length > 0 && <ul className="mt-1 list-disc space-y-1 pl-4 text-xs text-muted-foreground">
              {blocker.details.map((detail, index) => <li key={`${blocker.key}-${index}`} className="whitespace-pre-wrap [overflow-wrap:anywhere]">{detail}</li>)}
            </ul>}
          </li>)}</ul>}
        </>}
        {openingFailure && <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-sm text-destructive">{openingFailure}</p>}
      </div>}
    </section>}
    <section aria-label="门店设置清单" className="overflow-hidden rounded-lg border">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b p-3">
        <div>
          <h3 className="font-medium">门店设置清单</h3>
          {data && <p className="mt-1 text-xs text-muted-foreground">{setupStatusSummary(data.evidence)}</p>}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Button size="sm" variant="outline" disabled={loading} onClick={() => setRevision(value => value + 1)}>重新读取</Button>
          {next && <Button size="sm" disabled={loading || blocked} onClick={() => next.kind === "confirm" ? setConfirming(next.item) : focusConfig(next.item.key)}>
            {next.kind === "confirm" ? "下一步：核对" : "下一步：配置"}{next.item.name}
          </Button>}
        </div>
      </header>
      <div className="overflow-x-auto"><table className="w-full table-fixed text-left text-sm">
        <colgroup><col className="w-[154px]" /><col className="w-[104px]" /><col /><col className="w-[130px]" /></colgroup>
        <thead><tr className="border-b"><th className="p-2">配置</th><th className="p-2">状态</th><th className="p-2">当前值</th><th scope="col" data-table-action className="p-2 text-center">操作</th></tr></thead>
        <tbody>
          {data?.evidence.map(row => <tr className="border-b last:border-0" key={row.key}>
            <td className="p-2">{row.name}</td><td className="p-2 [&_.admin-status]:whitespace-nowrap"><Status value={row.status} label={setupStatusLabels[row.status]} tone={row.status === "INVALID" ? "destructive" : row.status === "MISSING" || row.status === "NEEDS_CONFIRMATION" ? "warning" : row.status === "CONFIRMED" ? "success" : row.status === "SAVED" ? "primary" : "muted"} /></td>
            <td className="p-2 whitespace-normal [overflow-wrap:anywhere]">{row.snapshot ? row.snapshot.fields.map(field => `${field.label}：${field.value}`).join("；") : row.message}</td>
            <td data-table-action className="p-2"><div className="admin-table-actions ml-auto flex flex-wrap items-center justify-end gap-1">{mayConfirm(row) ? <Button actionTone="approve" size="sm" variant="outline" disabled={loading || blocked} onClick={() => setConfirming(row)}>核对并确认</Button>
              : editableField[row.key] && ["MISSING", "INVALID"].includes(row.status) ? <Button actionTone="edit" size="sm" variant="outline" disabled={loading || blocked} onClick={() => focusConfig(row.key)}>填写配置</Button> : null}</div></td>
          </tr>)}
          {!data?.evidence.length && <tr><td colSpan={4} className="p-4 text-center text-muted-foreground">
            {data ? "暂无配置项" : loading ? "正在读取配置清单…" : "配置清单尚未读取"}
          </td></tr>}
        </tbody>
      </table></div>
    </section>
    {data && <div ref={settings} className="space-y-5">
      {data.monthly_cutover && <div className="rounded-lg border p-3 text-sm"><p className="font-medium">会员月券新规则</p>
        <p><Status value={data.monthly_cutover.configured} label={data.monthly_cutover.configured == null ? undefined : data.monthly_cutover.configured ? "已切换" : "尚未切换"} /> {data.monthly_cutover.configured && data.monthly_cutover.activated_at && `${new Date(data.monthly_cutover.activated_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}（北京时间）`}</p>
        {data.monthly_cutover.configured && data.monthly_cutover.available === false && <p role="alert" className="text-destructive">本店已切换，但当前服务未启用新规则，请联系平台核对。</p>}
        {!data.monthly_cutover.configured && data.monthly_cutover.available && <Button size="sm" className="mt-2" disabled={loading || blocked} onClick={() => setConfirmingMonthly(true)}>核对切换规则</Button>}
      </div>}
      <div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>每位陪玩同时接单上限</span><Input name="limit" type="number" min={1} max={2147483647} step={1} value={limit} disabled={loading || blocked || !capacity} onChange={event => setLimit(event.target.value)} /></label>
        <Button disabled={loading || blocked || !capacity || !validLimit || (capacity.version > 0 && Number(limit) === capacity.max_concurrent_orders)} onClick={() => setConfirmingCapacity(true)}>保存名额</Button></div>
      <div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>抢单窗口（秒）</span><Input name="grab_seconds" type="number" min={1} max={86400} step={1} value={grabSeconds} disabled={loading || blocked || !grabWindow} onChange={event => setGrabSeconds(event.target.value)} /></label><Button disabled={loading || blocked || !grabWindow || !/^[1-9]\d*$/.test(grabSeconds) || Number(grabSeconds) > 86400 || Number(grabSeconds) === grabWindow.window_seconds} onClick={() => setConfirmingGrab(true)}>保存窗口</Button></div>
      <p className="text-xs text-muted-foreground">调整仅影响新入池的订单，已入池订单沿用原窗口。</p>
      <PlatformPointsSetup store={{ id: store.id, name: store.name, currency_name: data.store.currency_name }} terms={data.points_terms} usage={data.points_usage} enforcement={data.points_usage_enforcement_available} disabled={loading || blocked} onSaved={() => setRevision(value => value + 1)} onUncertain={() => setBlocked(true)} />
      {canEditClocks && <div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>售后等待（小时）</span><Input name="aftersale" type="number" min={0} max={8760} step={1} value={aftersale} disabled={loading || blocked || !clocks} onChange={event => setAftersale(event.target.value)} /></label><label className="space-y-1 text-sm"><span>收益冻结（小时）</span><Input name="freeze" type="number" min={0} max={8760} step={1} value={freeze} disabled={loading || blocked || !clocks} onChange={event => setFreeze(event.target.value)} /></label><Button disabled={loading || blocked || !clocks || !validHours(aftersale) || !validHours(freeze) || (clocks.version > 0 && Number(aftersale) === clocks.aftersale_hours && Number(freeze) === clocks.income_freeze_hours)} onClick={() => setConfirmingClocks(true)}>保存时限</Button></div>}
      {canEditDeposit && <><div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>现金押金目标（元）</span><Input name="cash" type="number" min={0.01} step={0.01} value={cash} disabled={loading || blocked || !deposit} onChange={event => setCash(event.target.value)} /></label><label className="space-y-1 text-sm"><span>单抵押金目标（元）</span><Input name="earnings" type="number" min={0.01} step={0.01} value={earnings} disabled={loading || blocked || !deposit} onChange={event => setEarnings(event.target.value)} /></label><Button disabled={loading || blocked || !deposit || cashRaw == null || earningsRaw == null || (deposit.targets.version > 0 && cashRaw === deposit.targets.cash_target && earningsRaw === deposit.targets.earnings_target)} onClick={() => setConfirmingDeposit("targets")}>保存押金目标</Button></div><div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>单抵比例（%）</span><Input name="percent" type="number" min={0} max={100} step={1} value={percent} disabled={loading || blocked || !deposit} onChange={event => setPercent(event.target.value)} /></label><Button disabled={loading || blocked || !deposit || !validPercent} onClick={() => setConfirmingDeposit("percent")}>保存单抵比例</Button></div></>}
      {canEditWithdraw && <div className="flex items-end gap-3"><label className="space-y-1 text-sm"><span>提现单笔最低额（{data.store.currency_name}）</span><Input name="withdraw_min" type="number" min={0} step={withdrawStep} value={withdrawMin} disabled={loading || blocked || !withdrawal} onChange={event => setWithdrawMin(event.target.value)} /></label><label className="space-y-1 text-sm"><span>提现余额门槛（{data.store.currency_name}）</span><Input name="withdraw_threshold" type="number" min={0} step={withdrawStep} value={withdrawThreshold} disabled={loading || blocked || !withdrawal} onChange={event => setWithdrawThreshold(event.target.value)} /></label><label className="space-y-1 text-sm"><span>提现费率（%）</span><Input name="withdraw_rate" type="number" min={0} max={100} step={1} value={withdrawRate} disabled={loading || blocked || !withdrawal} onChange={event => setWithdrawRate(event.target.value)} /></label><Button disabled={loading || blocked || !withdrawal || withdrawMinRaw == null || withdrawThresholdRaw == null || !validWithdrawRate} onClick={() => setConfirmingWithdraw(true)}>保存提现规则</Button></div>}
    </div>}
    {confirmingCapacity && capacity && <MutationDialog title="确认接单名额" description={`「${store.name}」每位陪玩的上限由 ${capacity.max_concurrent_orders} 单调整为 ${limit} 单。`} disabled={blocked || loading} onClose={() => setConfirmingCapacity(false)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/capacity`, { method: "PUT", data: { max_concurrent_orders: Number(limit), version: capacity.version } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirmingGrab && grabWindow && <MutationDialog title="确认抢单窗口" description={`「${store.name}」抢单窗口由 ${grabWindow.window_seconds === undefined ? "未读取" : grabWindow.window_seconds === null ? "未配置" : `${grabWindow.window_seconds} 秒`}调整为 ${grabSeconds} 秒。`} disabled={blocked || loading} onClose={() => setConfirmingGrab(false)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/grab-window`, { method: "PUT", data: { window_seconds: Number(grabSeconds), version: grabWindow.version } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirmingClocks && clocks && <MutationDialog title="确认售后和收益时限" description={`「${store.name}」售后等待 ${clocks.aftersale_hours} → ${aftersale} 小时，收益冻结 ${clocks.income_freeze_hours} → ${freeze} 小时。已付款订单保留原有快照。`} disabled={blocked || loading} onClose={() => setConfirmingClocks(false)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/clocks`, { method: "PUT", data: { aftersale_hours: Number(aftersale), income_freeze_hours: Number(freeze), expected_version: clocks.version } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirmingDeposit && deposit && (confirmingDeposit === "percent" || (cashRaw != null && earningsRaw != null)) && <MutationDialog title={confirmingDeposit === "targets" ? "确认押金目标" : "确认单抵比例"} description={confirmingDeposit === "targets" ? `现金押金 ¥${formatRmb(deposit.targets.cash_target, depositUnits)} → ¥${formatRmb(cashRaw, depositUnits)}，单抵押金 ¥${formatRmb(deposit.targets.earnings_target, depositUnits)} → ¥${formatRmb(earningsRaw, depositUnits)}。接单资格按新目标核对。` : `单抵比例${deposit.percent_state === "VALID" ? ` ${deposit.targets.deposit_percent}%` : `配置${deposit.percent_state === "MISSING" ? "尚未保存" : "无效"}，当前业务使用默认 ${deposit.targets.deposit_percent}%`} → ${percent}%。已付款订单按原比例快照执行。`} disabled={blocked || loading} onClose={() => setConfirmingDeposit(null)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/deposit/${confirmingDeposit}`, { method: "PUT", data: confirmingDeposit === "targets" ? { cash_target: cashRaw, earnings_target: earningsRaw, coin_units_per_coin: depositUnits, expected_version: deposit.targets.version } : { deposit_percent: Number(percent), fingerprint: deposit.percent_fingerprint } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirmingWithdraw && withdrawal && withdrawMinRaw != null && withdrawThresholdRaw != null && <MutationDialog title="确认提现规则" description={`单笔最低 ${amountToCoinNumber(withdrawMinRaw, withdrawUnits)} ${data?.store.currency_name}，可用余额须严格大于 ${amountToCoinNumber(withdrawThresholdRaw, withdrawUnits)} ${data?.store.currency_name}，费率 ${withdrawRate}%。`} disabled={blocked || loading} onClose={() => setConfirmingWithdraw(false)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/withdraw`, { method: "PUT", data: { min_amount: withdrawMinRaw, balance_threshold: withdrawThresholdRaw, tax_rate: Number(withdrawRate), coin_units_per_coin: withdrawUnits, fingerprint: withdrawal.fingerprint } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirmingMonthly && <MutationDialog title="确认切换会员月券" description={`「${store.name}」从确认时刻开始使用新规则。切换当月历史老板若无发券记录且无法核实，按已发 0 张处理；已有券保留，下月按配置发放。切换时间不可修改。`} disabled={blocked || loading} onClose={() => setConfirmingMonthly(false)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/monthly-cutover`, { method: "POST", data: { confirm: true } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }} />}
    {confirming?.snapshot && <MutationDialog title={`确认${confirming.name}`} description="请核对本店当前值。确认不修改配置，之后变化须重新确认。" disabled={blocked || loading} onClose={() => setConfirming(null)} onSubmit={async () => {
      try { await platformRequest(`store-management/${store.id}/setup/confirm/${confirming.key}`, { method: "POST", data: { fingerprint: confirming.snapshot?.fingerprint } }); setRevision(value => value + 1) }
      catch (cause) { setBlocked(true); throw cause }
    }}><dl className="space-y-2">{confirming.snapshot.fields.map(field => <div className="flex justify-between gap-3 text-sm" key={field.label}><dt>{field.label}</dt><dd className="font-medium">{field.value}</dd></div>)}</dl></MutationDialog>}
    {confirmingOpening && <MutationDialog
      title={`确认开业：${store.name}`}
      description={`确认后将把「${store.name}」提交为正式营业状态；请核对门店名称与开业自检结果。提交结果未确认时不会自动重试。`}
      submitText="确认开业"
      disabled={!openingCanSubmit || openingSubmitting}
      onClose={() => {
        setConfirmingOpening(false)
        if (openingSucceeded.current) {
          openingSucceeded.current = false
          onChanged()
          onClose()
        }
      }}
      onSubmit={async () => {
        if (!openingCanSubmit) {
          throw new Error("开业条件或门店名称已变化，请关闭后刷新核对。")
        }
        if (submittingOpening.current) throw new Error("开业提交正在进行，请勿重复点击。")
        submittingOpening.current = true
        setOpeningSubmitting(true)
        try {
          const result = parseOpeningSubmitResult(await platformRequest<unknown>(`store-management/${store.id}/setup/readiness`, { method: "POST", data: { confirm: true } }), store.id)
          if (!mounted.current) return
          openingSucceeded.current = result.status === "ACTIVE"
          setOpeningFailure("")
        } catch (cause) {
          openingSucceeded.current = false
          const failure = openingSubmitFailureMessage(cause)
          if (mounted.current) {
            if (openingAccessDenied(cause)) setReadinessDenied(true)
            setOpeningLocked(true)
            setOpeningFailure(failure)
            setOpeningExpanded(true)
            onChanged()
          }
          throw new Error(failure, { cause })
        } finally {
          submittingOpening.current = false
          if (mounted.current) setOpeningSubmitting(false)
        }
      }}
    >
      <label className="space-y-1 text-sm">
        <span>请输入门店名称「{store.name}」以确认</span>
        <Input name="opening_store_name" autoComplete="off" value={openingName} disabled={openingSubmitting || openingLocked || !openingReady} onChange={event => setOpeningName(event.target.value)} placeholder="输入门店名称" />
      </label>
      <p className="text-xs text-muted-foreground">店名须与上方完全一致。提交结果未确认时请关闭并刷新门店列表核对，不会自动重试。</p>
    </MutationDialog>}
  </DialogContent></Dialog>
}
