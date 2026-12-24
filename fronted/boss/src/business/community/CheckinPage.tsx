import {
  COIN_UNIT,
  coinUnit,
  HUNDREDTH_COIN_UNIT,
  useCurrentStore as useCheckinStore,
  useSession,
} from "@pilot/shared"
import {
  AlertCircle as CheckinAlert,
  CalendarCheck,
  Check,
  ChevronRight,
  Gift as CheckinGift,
  LoaderCircle as CheckinLoader,
  LockKeyhole as CheckinLock,
  RefreshCw as CheckinRefresh,
  Sparkles,
  Trophy,
  WalletCards,
} from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import * as CheckinDialog from "@/components/ui/dialog"
import { Progress } from "@pilot/shared/ui"
import {
  api,
  BackLink,
  money,
  Panel,
  readIntent,
  requestId,
  rows,
  State,
  storeIntent,
  submitIntent,
  useLoad,
  type Intent,
} from "../ui"

export function CheckinPage() {
  const store = useCheckinStore(), session = useSession("boss")
  const load = useLoad(() => api.get<any>("/users/checkin/")), calendar = load.data
  const [busy, setBusy] = useState(false), [refreshing, setRefreshing] = useState(false), [makeupDay, setMakeupDay] = useState<number | null>(null), [issue, setIssue] = useState(""), [feedback, setFeedback] = useState("")
  const cycle = calendar?.account_business_cycle
  const scope = Number.isSafeInteger(cycle) && cycle > 0 ? `checkin:${cycle}` : ""
  const requestScope = `${store.slug}:${session.revision}:${scope}`, requestScopeRef = useRef(requestScope), active = useRef(true)
  useEffect(() => {
    active.current = true
    requestScopeRef.current = requestScope
    return () => { active.current = false }
  }, [requestScope])
  const [recovery, setRecovery] = useState<{ scope: string; intent: Intent | null }>({ scope: "", intent: null })
  const pending = recovery.scope === scope ? recovery.intent : scope ? readIntent(scope) : null
  const busyRef = useRef(false)
  const checked: number[] = calendar?.checked_days || [], available: number[] = calendar?.makeup_available_days || [], blanks = calendar ? new Date(calendar.year, calendar.month - 1, 1).getDay() : 0
  const spendMissing = calendar ? Math.max(0, calendar.daily_spend_required - calendar.today_spend) : 0
  const spendHint = spendMissing >= (calendar?.coin_units_per_coin ?? COIN_UNIT)
    ? `再消费 ${money(spendMissing, calendar?.coin_units_per_coin)} ${coinUnit()}可签到`
    : "未达到签到门槛"
  const locked = busy || refreshing || load.loading || !!load.error || !!issue || !!pending || !scope
  async function send(original: Intent) {
    if (busyRef.current || !scope || original.blocked || original.path !== "/users/checkin/" || original.payload.account_business_cycle !== cycle) return
    const originalScope = requestScope, current = () => active.current && requestScopeRef.current === originalScope
    busyRef.current = true
    setBusy(true)
    setIssue("")
    setFeedback("")
    try {
      const result = await submitIntent(scope, original, row => current() && row.checkin_date === original.payload.expected_date &&
        row.account_business_cycle === cycle &&
        row.is_makeup === !!original.payload.day && Number.isSafeInteger(row.record_id) && row.record_id > 0 &&
        Number.isSafeInteger(row.reward_amount) && [COIN_UNIT, HUNDREDTH_COIN_UNIT].includes(row.coin_units_per_coin))
      if (!current()) return
      setFeedback(`${result.checkin_date} ${result.is_makeup ? "补签" : "签到"}已登记，获得 ${money(result.reward_amount, result.coin_units_per_coin)} ${coinUnit()}。`)
      if (result.full_attendance_awarded) toast.success("已达成原签到月份的全勤奖励")
    } catch (error: any) {
      if (!current()) return
      if (error?.errorCode === "CHECKIN_DATE_CHANGED" && readIntent(scope)?.id === original.id) storeIntent(scope, null)
      setIssue(error?.message || "签到结果暂未确认，请按原请求核对。")
    } finally {
      if (active.current) {
        if (current()) {
          setRecovery({ scope, intent: readIntent(scope) })
          setMakeupDay(null)
          load.reload()
        }
        busyRef.current = false
        setBusy(false)
      }
    }
  }
  async function submit(day?: number) {
    if (busyRef.current || locked || !calendar) return
    const previous = readIntent(scope)
    if (previous) { setRecovery({ scope, intent: previous }); return }
    if (day ? !available.includes(day) || !calendar.makeup_cards : calendar.today_checked || !calendar.today_eligible) return
    const expected_date = [calendar.year, calendar.month, day ?? calendar.today]
      .map(value => String(value).padStart(2, "0")).join("-")
    await send({ id: requestId("checkin"), path: "/users/checkin/",
      payload: { expected_date, account_business_cycle: cycle, ...(day ? { day } : {}) } })
  }
  async function refreshStatus() {
    if (busyRef.current) return
    busyRef.current = true
    setRefreshing(true)
    setFeedback("")
    try {
      const latest = await api.get<any>("/users/checkin/")
      load.setData(latest)
      setFeedback("签到日历已刷新。")
      setIssue("")
      load.reload()
    } catch (error: any) {
      setIssue(`签到状态暂时无法核对：${error?.message || "请检查网络后重试"}。请勿重复提交。`)
    } finally {
      busyRef.current = false
      setRefreshing(false)
    }
  }
  function openMakeup(day: number) {
    if (locked || !available.includes(day) || !calendar) return
    setFeedback("")
    if (!calendar.makeup_cards) {
      setFeedback(`暂无补签卡，当日消费满 ${money(calendar.makeup_card_spend_required, calendar.coin_units_per_coin)} ${coinUnit()}可获得补签卡，最多持有 ${calendar.max_makeup_cards} 张。`)
      return
    }
    setMakeupDay(day)
  }
  return <>
    <div className="boss-checkin-topline"><BackLink to="/mine">我的</BackLink><Badge variant="outline">每日签到</Badge></div>
    <header className="boss-checkin-header"><p>{store.name} · 每日回响</p><h1>每一天，都有回响</h1><p>完成当日消费签到，领取本月专属奖励</p></header>
    {pending && <div className="boss-checkin-issue" role="alert">
      <p>{pending.blocked ? "原签到请求需要核对，请保留原编号并联系门店。" : `${pending.payload.expected_date} 的签到结果待核对。`}</p>
      {pending.id && <p>原请求 {pending.id}</p>}
      {!pending.blocked && <Button type="button" variant="outline" disabled={busy || refreshing} onClick={() => void send(pending)}>按原请求核对</Button>}
    </div>}
    <State {...load}>
      {calendar && <div className="boss-checkin-content">
        <Panel className="boss-checkin-summary"><div className="boss-stats"><div><strong>{calendar.checked_count}<small>天</small></strong><span>本月已签</span></div><div><strong>{calendar.continuous_days}<small>天</small></strong><span>连续签到</span></div><div><strong>{calendar.makeup_cards}<small>张</small></strong><span>可用补签卡</span></div></div></Panel>
        <Panel className="boss-checkin-spend"><div className="boss-section-heading"><div><WalletCards size={16} /><h2>今日消费</h2></div><Badge variant={calendar.today_eligible ? "outline" : "secondary"} className={calendar.today_eligible ? "boss-available" : undefined}>{calendar.today_eligible ? "已达标" : "未达标"}</Badge></div><strong>{money(calendar.today_spend, calendar.coin_units_per_coin)}<small>/ {money(calendar.daily_spend_required, calendar.coin_units_per_coin)} {coinUnit()}</small></strong><Progress value={Math.min(100, Number(calendar.today_spend) / Math.max(1, Number(calendar.daily_spend_required)) * 100)} aria-label="今日签到消费进度" /><p>当日消费满 {money(calendar.makeup_card_spend_required, calendar.coin_units_per_coin)} {coinUnit()}可获得补签卡，最多持有 {calendar.max_makeup_cards} 张。</p></Panel>
        {issue && <section role="alert" className="boss-checkin-issue"><div><CheckinAlert size={16} /><p>{issue}</p></div><Button variant="outline" disabled={busy || refreshing} onClick={() => void refreshStatus()}>{refreshing ? <CheckinLoader size={16} className="animate-spin" /> : <CheckinRefresh size={16} />}{refreshing ? "正在核对签到状态" : "刷新签到状态"}</Button></section>}
        {feedback && <div role="status" className="boss-checkin-feedback"><Check size={16} /><p>{feedback}</p></div>}
        <Panel className="boss-checkin-calendar"><div className="boss-checkin-calendar-heading"><h2>{calendar.year} 年 {calendar.month} 月</h2><span>标有「补签」的日期可点击</span></div><div className="boss-calendar">
          {["日", "一", "二", "三", "四", "五", "六"].map(day => <strong key={day}>{day}</strong>)}
          {Array.from({ length: blanks }, (_, index) => <span key={"blank-" + index} />)}
          {Array.from({ length: calendar.days_in_month }, (_, offset) => offset + 1).map(day => <button type="button" key={day} className={(checked.includes(day) ? "checked " : "") + (available.includes(day) ? "makeup " : "") + (calendar.today === day ? "today" : "")} disabled={locked || !available.includes(day)} aria-label={`${calendar.month} 月 ${day} 日，${checked.includes(day) ? "已签到" : available.includes(day) ? "可补签" : calendar.today === day ? "今天" : "不可补签"}`} onClick={() => openMakeup(day)}><span>{day}</span><small>{checked.includes(day) ? "已签" : available.includes(day) ? "补签" : calendar.today === day ? "今天" : ""}</small></button>)}
        </div><Button disabled={locked || calendar.today_checked || !calendar.today_eligible} onClick={() => void submit()}>{busy ? <CheckinLoader size={16} className="animate-spin" /> : calendar.today_checked ? <Check size={16} /> : <CalendarCheck size={16} />}{busy ? "正在提交签到" : calendar.today_checked ? "今日已签到" : calendar.today_eligible ? "立即签到" : spendHint}</Button></Panel>
        <Panel className="boss-checkin-rewards"><div className="boss-checkin-rewards-heading"><h2>本月签到礼物</h2><span>按累计签到天数达成</span></div>{!rows(calendar.rewards).length ? <div className="boss-checkin-rewards-empty"><CheckinGift size={24} /><p>本期奖励待公布</p><small>签到记录会继续保留</small></div> : <div className="boss-checkin-reward-scroll" tabIndex={0} role="region" aria-label="本月签到礼物，可左右滑动">{rows(calendar.rewards).map(item => <article key={item.seq} className={calendar.checked_count >= item.seq ? "reached" : ""}><div><span>第 {item.seq} 天</span>{calendar.checked_count >= item.seq && <Check size={14} />}</div><h3>{item.name || "签到奖励"}</h3>{item.amount != null && <strong>{money(item.amount, calendar.coin_units_per_coin)}<small>{coinUnit()}</small></strong>}<p>{calendar.checked_count >= item.seq ? "已达成" : item.description || "按累计签到天数达成"}</p></article>)}</div>}</Panel>
        {calendar.full_attendance_reward && <section className="boss-checkin-full"><span><Trophy size={20} /></span><div><div><h2>{calendar.full_attendance_reward.name || "本月全勤奖励"}</h2><Badge variant="outline">{calendar.full_attendance ? "已获得" : "全勤奖励"}</Badge></div><p>{calendar.full_attendance_reward.description || "完成本月全部签到后，可获得全勤奖励。"}</p></div></section>}
        <Button asChild variant="ghost" className="boss-checkin-wallet"><Link to="/wallet"><Sparkles size={14} />签到奖励可在钱包流水中查看<ChevronRight size={14} /></Link></Button>
        <div className="boss-checkin-server-note"><CheckinLock size={16} /><p>签到与补签以服务器日历为准。结果待核对时可按原请求查询。</p></div>
      </div>}
    </State>
    <CheckinDialog.Dialog open={makeupDay !== null} onOpenChange={open => { if (!open && !busy) setMakeupDay(null) }}><CheckinDialog.DialogContent className="boss-checkin-makeup-dialog" showCloseButton={false} closeDisabled={busy}><CheckinDialog.DialogHeader><span className="boss-checkin-makeup-icon"><CalendarCheck size={20} /></span><CheckinDialog.DialogTitle>补签 {calendar?.month} 月 {makeupDay} 日</CheckinDialog.DialogTitle><CheckinDialog.DialogDescription>将消耗 1 张补签卡，当前共有 {calendar?.makeup_cards} 张。补签结果以服务器日历为准。</CheckinDialog.DialogDescription></CheckinDialog.DialogHeader><p className="boss-checkin-makeup-note">结果未知时请先刷新签到日历，核对日期和补签卡后再操作。</p><CheckinDialog.DialogFooter><Button variant="outline" disabled={busy} onClick={() => setMakeupDay(null)}>再想想</Button><Button disabled={locked || !calendar?.makeup_cards || makeupDay === null || !available.includes(makeupDay)} onClick={() => makeupDay != null && void submit(makeupDay)}>{busy && <CheckinLoader size={16} className="animate-spin" />}确认补签</Button></CheckinDialog.DialogFooter></CheckinDialog.DialogContent></CheckinDialog.Dialog>
  </>
}
