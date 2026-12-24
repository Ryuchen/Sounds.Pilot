import { useEffect, useRef, useState } from "react"
import { Link, useNavigate } from "react-router"
import { ApiError, coinUnit, getSession, getStoreSlug, useCurrentStore, useSession } from "@pilot/shared"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { accountFieldLabels, requiredAccountFields, validateAccountFields, type AccountField } from "./account-fields"
import { formatProviderName } from "./provider-name"
import { StaffDelegationAudio } from "./staff-delegation-audio"
import { delegationPhase, nextDeadline, orderLinkId, parseDelegationTime, quoteExpired, type DelegationStatus } from "./staff-delegation-model"
import {
  api, BackLink, Choice, date, Field, Info, money, Panel, readIntent,
  requestId, State, StatusBadge, storeIntent, Title, useAction,
  useConfirm, useLoad, type Intent, type Row,
} from "./ui"

const base = "/orders/staff-auditions/"
export const delegationListPath = "/chat?delegation=mine"
const createPath = "/chat?delegation=new"
export const delegationDetailPath = (id: number | string) => "/chat?delegation=" + id
const statusLabels: Record<DelegationStatus, string> = {
  REQUESTED: "等待客服接待",
  OPEN: "试音报名中",
  CONFIRMED: "等待客服派单",
  EXECUTED: "已派单",
  EXPIRED: "已超时",
  CANCELLED: "已撤回",
}

type Delegation = {
  id: number
  status: DelegationStatus
  service_id: number
  service: { name: string }
  expires_at: string
  order_id: number | null
}

type Candidate = {
  id: number
  ready: boolean
  withdrawn: boolean
  members: {
    account_id: number
    nickname: string
    recording: { audio_url: string; title: string } | null
  }[]
}

type Quote = {
  amount: number
  original_amount: number
  boss_discount: number
  promo_discount: number
  coupon_discount: number
  gift_balance_amount: number
  compensation_balance_amount: number
  coin_units_per_coin?: 10 | 100
  payment_method: "WALLET"
}

type CandidateMember = Candidate["members"][number]

function memberName(member: CandidateMember, prefix: unknown) {
  const nickname = typeof member.nickname === "string" ? member.nickname.trim() : ""
  if (nickname) return formatProviderName(nickname, prefix)
  return Number.isSafeInteger(member.account_id) && member.account_id > 0
    ? `陪玩 #${member.account_id}`
    : "陪玩"
}

type WalletQuote = Quote & { quote_token: string; expires_at: string }
type Offer = WalletQuote & { candidateId: number }
type Detail = Delegation & {
  session_id: number
  boss_id: number
  candidates: Candidate[]
  confirmation: { id: number; candidate_id: number; quote: Quote | null } | null
}

function currentTime() {
  return Date.now()
}

function amountText(quote: Quote) {
  return `${money(quote.amount, quote.coin_units_per_coin)} ${coinUnit()}`
}

function hasQuoteAmount(quote: Quote) {
  return Number.isSafeInteger(quote.amount) && quote.amount >= 0 &&
    (quote.coin_units_per_coin === undefined || [10, 100].includes(quote.coin_units_per_coin))
}

function currentBossScope() {
  const session = getSession("boss")
  if (!session.token || session.user?.id === undefined || session.user?.id === null) return ""
  return [String(session.user.id), session.sessionId, getStoreSlug()].join("\u0000")
}

function useDeadlineClock(deadlines: unknown[]) {
  const [now, setNow] = useState(() => Date.now())
  const next = nextDeadline(deadlines, now)
  useEffect(() => {
    if (next === null) return
    let timer: number | undefined
    const schedule = () => {
      const remaining = next - Date.now()
      if (remaining <= 0) {
        timer = window.setTimeout(() => setNow(Date.now()), 0)
        return
      }
      timer = window.setTimeout(() => {
        if (Date.now() >= next) setNow(Date.now())
        else schedule()
      }, Math.min(86400000, Math.max(50, remaining + 20)))
    }
    schedule()
    return () => {
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [next])
  useEffect(() => {
    const sync = () => setNow(Date.now())
    document.addEventListener("visibilitychange", sync)
    window.addEventListener("focus", sync)
    return () => {
      document.removeEventListener("visibilitychange", sync)
      window.removeEventListener("focus", sync)
    }
  }, [])
  return now
}

function useDelegationRequest(scope: string, path: string) {
  const session = useSession("boss")
  const store = getStoreSlug()
  const scopeKey = session.token && session.user?.id !== undefined && session.user?.id !== null
    ? [String(session.user.id), session.sessionId, store].join("\u0000")
    : ""
  const boundScope = useRef(scopeKey)
  const identityChanged = scopeKey !== boundScope.current
  const canAct = !!scopeKey && !identityChanged
  const [pendingState, setPendingState] = useState<{ scope: string; value: Intent | null }>(() => ({
    scope: scopeKey,
    value: scopeKey ? readIntent(scope) : null,
  }))
  const pending = canAct && pendingState.scope === scopeKey ? pendingState.value : null

  function currentIdentityMatches() {
    return !!boundScope.current && currentBossScope() === boundScope.current
  }

  async function send(original: Intent, accepts: (result: Row) => boolean) {
    if (!currentIdentityMatches()) throw new Error("登录账号已变化，请重新打开委托核对原请求")
    const saved = readIntent(scope)
    if (saved?.blocked || original.path !== path || (saved ? saved.id !== original.id || saved.path !== path : original.attempted)) {
      setPendingState({ scope: scopeKey, value: saved })
      throw new Error("原请求已变化，请关闭提示并重新核对")
    }
    const request = saved ?? original
    const first = !request.attempted
    storeIntent(scope, { ...request, attempted: true })
    original.attempted = true
    let finished = false
    try {
      const result = await api.post<Row>(request.path, { ...request.payload, client_request_id: request.id })
      if (!accepts(result)) throw new Error("原请求结果待核对，请保留请求编号")
      finished = true
      return result
    } catch (error) {
      finished = error instanceof ApiError && (error.errorCode === "STAFF_AUDITION_EXPIRED" ||
        (first && error.status >= 400 && error.status < 500 && error.status !== 429))
      throw error
    } finally {
      if (currentIdentityMatches()) {
        if (finished && readIntent(scope)?.id === request.id) storeIntent(scope, null)
        setPendingState({ scope: boundScope.current, value: readIntent(scope) })
      }
    }
  }
  return { pending, send, canAct, currentIdentityMatches }
}

function PendingDelegation({ pending, busy, onRetry, label }: {
  pending: Intent
  busy: boolean
  onRetry: () => void
  label: string
}) {
  return <div className="boss-feedback" role="alert">
    <strong>{pending.blocked ? "原请求暂无法核对，请联系本店客服" : "原请求结果待核对"}</strong>
    {pending.display?.summary && <p>{pending.display.summary}</p>}
    {pending.id && <p className="break-all">请求编号 {pending.id}</p>}
    <Button variant="outline" disabled={busy || !!pending.blocked} onClick={onRetry}>{label}</Button>
  </div>
}

function DelegationList() {
  const load = useLoad(() => api.get<Delegation[]>(base))
  const now = useDeadlineClock(load.data?.map(item => item.expires_at) ?? [])
  return <>
    <BackLink to="/chat">平台客服会话</BackLink>
    <Title title="代派试音" description="发起委托后，可查看接待和派单进度。"
      action={<Button asChild><Link to={createPath}>发起委托</Link></Button>} />
    <State {...load} empty={load.data?.length === 0} emptyTitle="暂无委托" emptyDescription="发起委托后，可在这里查看客服接待和试音进度。">
      {load.data?.map(item => {
        const phase = delegationPhase(item.status, item.expires_at, now)
        return <Panel key={item.id}>
          <div className="boss-section-heading flex-wrap">
            <div><h2>{item.service.name}</h2><p>委托 {item.id}</p></div>
            <StatusBadge status={phase.status}>{statusLabels[phase.status]}</StatusBadge>
          </div>
          <Button asChild variant="outline"><Link to={delegationDetailPath(item.id)} aria-label={`查看委托 ${item.id}`}>查看委托</Link></Button>
        </Panel>
      })}
    </State>
  </>
}

const genders = [
  { value: "ANY", label: "不限" },
  { value: "MALE", label: "男陪玩" },
  { value: "FEMALE", label: "女陪玩" },
]

function DelegationCreate({ sessionId }: { sessionId: number }) {
  const navigate = useNavigate()
  const catalog = useLoad(() => api.get<Row[]>("/orders/services/"), [], false)
  const [serviceId, setServiceId] = useState("")
  const service = useLoad(() => serviceId ? api.get<Row>(`/orders/services/${serviceId}/`) : Promise.resolve(null), [serviceId], false)
  const [count, setCount] = useState("1")
  const [gender, setGender] = useState("ANY")
  const [remark, setRemark] = useState("")
  const [game, setGame] = useState<Record<AccountField, string>>({ game_region: "", game_nickname: "", game_uid: "" })
  const { pending, send, canAct } = useDelegationRequest("staff-delegation-create-" + sessionId, base)
  const { busy, run } = useAction()
  const options = catalog.data?.filter(item => !item.is_gift && !item.is_addon &&
    [1, 2].includes(item.fulfillment_provider_count) &&
    (item.purchase_mode !== "CONSULT" || item.fulfillment_provider_count === 2)) ?? []
  const fields = requiredAccountFields(service.data)

  async function submit(original?: Intent) {
    if (!original) {
      if (!service.data || service.loading || service.error || Number(serviceId) !== service.data.id)
        throw new Error("请先选择并读取套餐")
      validateAccountFields(service.data, game)
      const gameRounds = Number(count)
      if (!Number.isInteger(gameRounds) || gameRounds < 1 || gameRounds > 999)
        throw new Error("请填写 1 至 999 的购买数量")
      original = {
        id: requestId("delegation"),
        path: base,
        display: { summary: service.data.name },
        payload: {
          session_id: sessionId, service_id: service.data.id, game_rounds: gameRounds,
          ...(service.data.service_type === "COMPANION" && { provider_gender: gender }),
          ...Object.fromEntries((fields ?? []).map(field => [field, game[field].trim()])),
          remark: remark.trim(),
        },
      }
    }
    const expectedService = original.payload.service_id
    const saved = await send(original, item => Number.isSafeInteger(item.id) && item.id > 0 && item.service_id === expectedService)
    void navigate(delegationDetailPath(saved.id), { replace: true })
  }

  return <>
    <BackLink to={delegationListPath}>我的委托</BackLink>
    <Title title="委托客服代派" description="收到候选录音后，可试听并确认报价。" />
    <Panel>
      {pending ? <PendingDelegation pending={pending} busy={busy} label="重试原委托"
        onRetry={() => void run(() => submit(pending), "").catch(() => {})} /> :
        <State {...catalog} empty={catalog.data !== null && !options.length} emptyTitle="暂无可选套餐">
          <form className="grid gap-4" onSubmit={event => {
            event.preventDefault()
            void run(() => submit(), "").catch(() => {})
          }}>
            <Choice label="服务套餐" value={serviceId} options={[{ value: "", label: "选择套餐" }, ...options]}
              onChange={value => {
                setServiceId(value)
                setCount("1")
                setGender("ANY")
                setGame({ game_region: "", game_nickname: "", game_uid: "" })
              }} disabled={busy || !canAct || !!catalog.error} />
            {serviceId && <State {...service} compact>
              {service.data && <div className="grid gap-4 sm:grid-cols-2">
                <Field label="购买数量" type="number" min={1} max={999} step={1} value={count} onChange={setCount} required disabled={busy || !canAct} />
                {service.data.service_type === "COMPANION" && <Choice label="陪玩性别" value={gender}
                  onChange={setGender} options={genders} disabled={busy || !canAct} />}
                {fields?.map(field => <Field key={field} label={accountFieldLabels[field]} required maxLength={50}
                  value={game[field]} onChange={value => setGame(current => ({ ...current, [field]: value }))} disabled={busy || !canAct} />)}
              </div>}
              {service.data && !fields && <p role="alert">游戏资料要求无法读取，请重新选择套餐。</p>}
            </State>}
            <Field label="给客服的备注" value={remark} onChange={setRemark} multiline maxLength={255} disabled={busy || !canAct} />
            <Button className="justify-self-start" type="submit"
              disabled={busy || !canAct || !fields || service.loading || !!service.error || catalog.loading || !!catalog.error}>提交委托</Button>
          </form>
        </State>}
    </Panel>
  </>
}

function DelegationDetails({ id, sessionId }: { id: number; sessionId: number }) {
  const store = useCurrentStore()
  const path = base + id + "/"
  const load = useLoad(async () => {
    const item = await api.get<Detail>(path)
    if (item.id !== id || item.session_id !== sessionId || String(item.boss_id) !== String(getSession("boss").user?.id))
      throw new Error("委托不属于当前咨询")
    return item
  }, [path, sessionId])
  const offerKey = `${id}:${sessionId}`
  const [offerState, setOfferState] = useState<{ key: string; value: Offer | null }>({ key: offerKey, value: null })
  const offer = offerState.key === offerKey ? offerState.value : null
  const setOffer = (value: Offer | null) => setOfferState({ key: offerKey, value })
  const { pending, send, canAct, currentIdentityMatches } = useDelegationRequest("staff-delegation-confirm-" + id, path + "confirm/")
  const { busy, run } = useAction()
  const { confirm, dialog } = useConfirm()
  const [executedState, setExecutedState] = useState<{ key: string; orderId: number } | null>(null)
  const item = load.data
  const now = useDeadlineClock([item?.expires_at, offer?.expires_at])
  const phase = item ? delegationPhase(item.status, item.expires_at, now) : null
  const active = phase?.active ?? false
  const waiting = phase?.waiting ?? false
  const disabled = busy || load.loading || !!load.error || !canAct
  const quoteSeq = useRef(0)
  const offerKeyRef = useRef(offerKey)
  offerKeyRef.current = offerKey
  const latest = useRef({ item, loading: load.loading, error: load.error, offer, pending })
  latest.current = { item, loading: load.loading, error: load.error, offer, pending }
  const executedOrderId = executedState?.key === offerKey ? executedState.orderId : null
  const loadedOrderId = item?.status === "EXECUTED" ? orderLinkId(item.order_id) : null
  const knownOrderId = loadedOrderId ?? executedOrderId
  useEffect(() => () => {
    quoteSeq.current += 1
  }, [])
  const candidateName = (candidate: Candidate) => candidate.members
    .map(member => memberName(member, store.provider_name_prefix)).join("、")
  const confirmed = item?.confirmation
  const confirmedCandidate = item?.candidates.find(candidate => candidate.id === confirmed?.candidate_id)

  async function getQuote(candidateId: number) {
    if (!currentIdentityMatches()) throw new Error("登录账号已变化，请重新打开委托核对原请求")
    const current = latest.current
    if (!current.item || current.loading || current.error) {
      load.reload()
      throw new Error("当前委托信息未读取成功，请刷新后重试")
    }
    const currentPhase = delegationPhase(current.item.status, current.item.expires_at, currentTime())
    if (!currentPhase.active) {
      load.reload()
      throw new Error(currentPhase.expired ? "委托已超时" : "当前委托不可确认，请刷新后核对")
    }
    const candidate = current.item.candidates.find(item => item.id === candidateId)
    if (!candidate || !candidate.ready || candidate.withdrawn) {
      load.reload()
      throw new Error("候选人选已变化，请刷新后核对")
    }
    const seq = ++quoteSeq.current
    const requestKey = offerKey
    setOffer(null)
    try {
      const quote = await api.post<WalletQuote>(path + "quote/", { candidate_id: candidateId, payment_method: "WALLET" })
      const now = currentTime()
      if (seq !== quoteSeq.current || requestKey !== offerKeyRef.current || !currentIdentityMatches()) return
      if (!hasQuoteAmount(quote) || quote.payment_method !== "WALLET" ||
          typeof quote.quote_token !== "string" || !quote.quote_token || parseDelegationTime(quote.expires_at) === null) {
        throw new Error("报价信息不完整，请重新获取")
      }
      const latestState = latest.current
      if (!latestState.item || latestState.loading || latestState.error || latestState.item.id !== id) return
      if (!delegationPhase(latestState.item.status, latestState.item.expires_at, now).active) return
      const latestCandidate = latestState.item.candidates.find(item => item.id === candidateId)
      if (!latestCandidate || !latestCandidate.ready || latestCandidate.withdrawn) {
        load.reload()
        return
      }
      setOffer({ ...quote, candidateId })
    } catch (error) {
      if (seq !== quoteSeq.current || requestKey !== offerKeyRef.current || !currentIdentityMatches()) return
      load.reload()
      throw error
    }
  }

  function newConfirmationIssue(candidateId: number, token: string) {
    if (!canAct || !currentIdentityMatches()) return "登录账号已变化，请重新打开委托核对原请求"
    const current = latest.current
    if (!current.item || current.loading || current.error) return "委托信息未读取成功，请刷新后再确认"
    if (current.item.id !== id) return "当前委托已变化，请刷新后核对"
    const currentPhase = delegationPhase(current.item.status, current.item.expires_at, currentTime())
    if (currentPhase.expired) return "委托已超时，请刷新后重新发起委托"
    if (!currentPhase.active) return "当前委托不可确认"
    const quote = current.offer
    if (!quote || quote.candidateId !== candidateId || quote.quote_token !== token) return "报价已失效，请重新询价"
    if (quoteExpired(quote, currentTime())) return "报价已过期，请重新询价"
    const candidate = current.item.candidates.find(item => item.id === candidateId)
    if (!candidate || !candidate.ready || candidate.withdrawn) return "候选状态已变化，请刷新后核对"
    return ""
  }

  async function confirmQuote(original: Intent, retry = false) {
    if (!retry) {
      const candidateId = Number(original.display?.candidateId)
      const token = typeof original.payload.quote_token === "string" ? original.payload.quote_token : ""
      const issue = newConfirmationIssue(candidateId, token)
      if (issue) {
        load.reload()
        throw new Error(issue)
      }
    } else if (!currentIdentityMatches()) {
      throw new Error("登录账号已变化，请重新打开委托核对原请求")
    }
    try {
      const result = await send(original, result => result.id === id && Number.isSafeInteger(result.confirmation?.id) &&
        result.confirmation.id > 0 && result.confirmation.candidate_id === original.display?.candidateId)
      const orderId = orderLinkId(result.order_id)
      if (result.status === "EXECUTED" && orderId !== null) setExecutedState({ key: offerKey, orderId })
    } finally {
      setOffer(null)
      load.reload()
    }
  }

  function cancelIssue() {
    if (!canAct || !currentIdentityMatches()) return "登录账号已变化，请重新打开委托核对原请求"
    const current = latest.current
    if (!current.item || current.loading || current.error) return "委托信息未读取成功，请刷新后再撤回"
    if (current.item.id !== id) return "当前委托已变化，请刷新后核对"
    if (current.pending) return "请先核对原确认请求"
    const currentPhase = delegationPhase(current.item.status, current.item.expires_at, currentTime())
    if (currentPhase.expired) return "委托已超时，无法撤回"
    if (!currentPhase.waiting) return "当前委托不可撤回"
    return ""
  }

  async function cancelDelegation() {
    const issue = cancelIssue()
    if (issue) {
      load.reload()
      throw new Error(issue)
    }
    try {
      await api.post(path + "cancel/", {})
    } finally {
      setOffer(null)
      load.reload()
    }
  }

  return <>
    <BackLink to={delegationListPath}>我的委托</BackLink>
    <Title title="委托详情" description="确认人选和报价后，客服才能派单。"
      action={<Button variant="outline" disabled={busy || load.loading} onClick={load.reload}>刷新委托</Button>} />
    {pending && <PendingDelegation pending={pending} busy={busy || !canAct} label="重试原确认"
      onRetry={() => void run(() => confirmQuote(pending, true), "").catch(() => {})} />}
    {!item && knownOrderId && <div className="boss-feedback" role="status">
      <strong>原确认已派单</strong>
      <div className="boss-actions"><Button asChild><Link to={`/order-detail?id=${knownOrderId}`}>查看订单</Link></Button></div>
    </div>}
    <State {...load}>{item && <>
      <Panel>
        <div className="boss-section-heading flex-wrap">
          <div><h2>{item.service.name}</h2><p>委托 {item.id}</p></div>
          <StatusBadge status={phase?.status ?? item.status}>{statusLabels[phase?.status ?? item.status]}</StatusBadge>
        </div>
        {waiting && <p className="boss-muted">截止时间 {date(item.expires_at)}</p>}
        {phase?.expired && <div className="boss-feedback" role="status">
          <strong>委托已超时</strong>
          <p>截止时间 {date(item.expires_at)}，请刷新委托查看最终状态；如需继续请重新发起委托。</p>
          <div className="boss-actions"><Button asChild variant="outline"><Link to={createPath}>重新发起委托</Link></Button></div>
        </div>}
        {confirmed && <p className="break-words">上次确认 {confirmedCandidate && candidateName(confirmedCandidate)} · {
          confirmed.quote && hasQuoteAmount(confirmed.quote) ? amountText(confirmed.quote) : "金额待核对"
        }</p>}
        {knownOrderId && <Button asChild><Link to={`/order-detail?id=${knownOrderId}`}>查看订单</Link></Button>}
        {waiting && <Button variant="outline" disabled={disabled || !!pending} onClick={() => confirm({
          title: "撤回代派委托",
          description: "撤回后，客服无法按这条委托派单。",
          confirm: "确认撤回",
          variant: "destructive",
          action: cancelDelegation,
        })}>撤回委托</Button>}
      </Panel>
      <Panel title={waiting ? "候选试听" : "候选记录"}>
        {item.candidates.length === 0 && <p className="boss-muted">暂无候选</p>}
        {item.candidates.map(candidate => {
          const name = candidateName(candidate)
          const quote = offer?.candidateId === candidate.id && candidate.ready && !candidate.withdrawn ? offer : null
          const quoteIsExpired = quote ? quoteExpired(quote, now) : false
          return <section key={candidate.id} className="grid min-w-0 gap-3 border-t py-4">
            <div className="boss-delegation-candidate-head">
              <div className="boss-order-applicant-identity">
                <div className="boss-order-applicant-avatars" aria-hidden="true">
                  {candidate.members.map(member => <span key={member.account_id}>{memberName(member, "").slice(0, 1)}</span>)}
                </div>
                <div className="boss-order-applicant-heading">
                  <strong className="break-words">{name}</strong>
                  <Badge variant="outline">{candidate.withdrawn ? "已撤回" : candidate.ready ? "录音已齐" : "等待录音"}</Badge>
                </div>
              </div>
              {active && candidate.ready && !candidate.withdrawn && !pending && <div className="boss-actions">
                <Button variant="outline" disabled={disabled} aria-label={`获取${name}的报价`}
                  onClick={() => void run(() => getQuote(candidate.id), "").catch(() => {})}>{
                    quote ? (quoteIsExpired ? "重新询价" : "重新获取报价") : "获取报价"
                  }</Button>
              </div>}
            </div>
            {candidate.members.map(member => {
              if (!member.recording) return null
              const displayName = memberName(member, store.provider_name_prefix)
              const title = typeof member.recording.title === "string" ? member.recording.title.trim() : ""
              return <div key={member.account_id} className="boss-delegation-audio-row">
                <span>{title ? `${displayName} · ${title}` : displayName}</span>
                <StaffDelegationAudio key={member.recording.audio_url} src={member.recording.audio_url}
                  label={`试听${displayName}的报名录音`} />
              </div>
            })}
            {active && quote && !pending && (quoteIsExpired
              ? <div className="boss-feedback" role="status">
                  <strong>报价已过期</strong>
                  <p>请重新询价后再确认。</p>
                </div>
              : <div className="boss-feedback grid gap-3">
                  <strong>钱包应付 {amountText(quote)}</strong>
                  <Info entries={[
                    ["原价", `${money(quote.original_amount, quote.coin_units_per_coin)} ${coinUnit()}`],
                    ...([["会员优惠", quote.boss_discount], ["活动优惠", quote.promo_discount], ["优惠券", quote.coupon_discount],
                      ["赠送余额", quote.gift_balance_amount], ["补偿余额", quote.compensation_balance_amount]] as const)
                      .filter(([, value]) => value > 0)
                      .map(([label, value]): [string, string] => [label, `${money(value, quote.coin_units_per_coin)} ${coinUnit()}`]),
                    ["报价有效至", date(quote.expires_at)],
                  ]} />
                  <Button className="justify-self-start" disabled={disabled} onClick={() => {
                    if (disabled) return
                    const original: Intent = {
                      id: requestId("delegation-confirm"), path: path + "confirm/",
                      payload: { quote_token: quote.quote_token },
                      display: { candidateId: candidate.id, summary: `${name} · ${amountText(quote)}` },
                    }
                    confirm({
                      title: "确认代派报价",
                      description: <><p>{name} · {amountText(quote)}</p><p>客服按此报价派单时，将从本店钱包扣款。</p></>,
                      confirm: "确认报价",
                      action: () => confirmQuote(original),
                    })
                  }}>确认此报价</Button>
                </div>)}
          </section>
        })}
      </Panel>
    </>}</State>
    {dialog}
  </>
}

export function StaffDelegation({ view, sessionId }: { view: string; sessionId: number }) {
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "instant" })
  }, [view])
  if (view === "mine") return <DelegationList />
  if (view === "new") return <DelegationCreate sessionId={sessionId} />
  const id = Number(view)
  if (Number.isSafeInteger(id) && id > 0 && String(id) === view) return <DelegationDetails id={id} sessionId={sessionId} />
  return <><BackLink to={delegationListPath}>我的委托</BackLink><p role="alert">委托链接无效</p></>
}
