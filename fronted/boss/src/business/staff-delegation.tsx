import { useEffect, useState } from "react"
import { Link, useNavigate } from "react-router"
import { ApiError, coinUnit, getSession, useCurrentStore } from "@pilot/shared"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { accountFieldLabels, requiredAccountFields, validateAccountFields, type AccountField } from "./account-fields"
import { formatProviderName } from "./provider-name"
import { StaffDelegationAudio } from "./staff-delegation-audio"
import {
  api, BackLink, Choice, date, Field, Info, money, Panel, readIntent,
  requestId, State, StatusBadge, storeIntent, Title, useAction,
  useConfirm, useLoad, type Intent, type Row,
} from "./ui"

const base = "/orders/staff-auditions/"
export const delegationListPath = "/chat?delegation=mine"
const createPath = "/chat?delegation=new"
export const delegationDetailPath = (id: number | string) => "/chat?delegation=" + id
const statusLabels = {
  REQUESTED: "等待客服接待",
  OPEN: "试音报名中",
  CONFIRMED: "等待客服派单",
  EXECUTED: "已派单",
  EXPIRED: "已超时",
  CANCELLED: "已撤回",
}

type Delegation = {
  id: number
  status: keyof typeof statusLabels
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

type WalletQuote = Quote & { quote_token: string; expires_at: string }
type Offer = WalletQuote & { candidateId: number }
type Detail = Delegation & {
  session_id: number
  boss_id: number
  candidates: Candidate[]
  confirmation: { id: number; candidate_id: number; quote: Quote | null } | null
}

function amountText(quote: Quote) {
  return `${money(quote.amount, quote.coin_units_per_coin)} ${coinUnit()}`
}

function hasQuoteAmount(quote: Quote) {
  return Number.isSafeInteger(quote.amount) && quote.amount >= 0 &&
    (quote.coin_units_per_coin === undefined || [10, 100].includes(quote.coin_units_per_coin))
}

function useDelegationRequest(scope: string, path: string) {
  const sessionId = getSession("boss").sessionId
  const [pending, setPending] = useState(() => readIntent(scope))
  async function send(original: Intent, accepts: (result: Row) => boolean) {
    if (getSession("boss").sessionId !== sessionId) throw new Error("登录账号已变化，请重新打开委托")
    const saved = readIntent(scope)
    if (saved?.blocked || original.path !== path || (saved ? saved.id !== original.id || saved.path !== path : original.attempted)) {
      setPending(saved)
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
      if (getSession("boss").sessionId === sessionId) {
        if (finished && readIntent(scope)?.id === request.id) storeIntent(scope, null)
        setPending(readIntent(scope))
      }
    }
  }
  return { pending, send }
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
  return <>
    <BackLink to="/chat">平台客服会话</BackLink>
    <Title title="代派试音" description="发起委托后，可查看接待和派单进度。"
      action={<Button asChild><Link to={createPath}>发起委托</Link></Button>} />
    <State {...load} empty={load.data?.length === 0} emptyTitle="暂无委托" emptyDescription="发起委托后，可在这里查看客服接待和试音进度。">
      {load.data?.map(item => <Panel key={item.id}>
        <div className="boss-section-heading flex-wrap">
          <div><h2>{item.service.name}</h2><p>委托 {item.id}</p></div>
          <StatusBadge status={item.status}>{statusLabels[item.status]}</StatusBadge>
        </div>
        <Button asChild variant="outline"><Link to={delegationDetailPath(item.id)} aria-label={`查看委托 ${item.id}`}>查看委托</Link></Button>
      </Panel>)}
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
  const { pending, send } = useDelegationRequest("staff-delegation-create-" + sessionId, base)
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
              }} disabled={busy || !!catalog.error} />
            {serviceId && <State {...service} compact>
              {service.data && <div className="grid gap-4 sm:grid-cols-2">
                <Field label="购买数量" type="number" min={1} max={999} step={1} value={count} onChange={setCount} required disabled={busy} />
                {service.data.service_type === "COMPANION" && <Choice label="陪玩性别" value={gender}
                  onChange={setGender} options={genders} disabled={busy} />}
                {fields?.map(field => <Field key={field} label={accountFieldLabels[field]} required maxLength={50}
                  value={game[field]} onChange={value => setGame(current => ({ ...current, [field]: value }))} disabled={busy} />)}
              </div>}
              {service.data && !fields && <p role="alert">游戏资料要求无法读取，请重新选择套餐。</p>}
            </State>}
            <Field label="给客服的备注" value={remark} onChange={setRemark} multiline maxLength={255} disabled={busy} />
            <Button className="justify-self-start" type="submit"
              disabled={busy || !fields || service.loading || !!service.error || catalog.loading || !!catalog.error}>提交委托</Button>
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
  const [offer, setOffer] = useState<Offer | null>(null)
  const { pending, send } = useDelegationRequest("staff-delegation-confirm-" + id, path + "confirm/")
  const { busy, run } = useAction()
  const { confirm, dialog } = useConfirm()
  const item = load.data
  const active = item?.status === "OPEN" || item?.status === "CONFIRMED"
  const waiting = active || item?.status === "REQUESTED"
  const disabled = busy || load.loading || !!load.error
  const candidateName = (candidate: Candidate) => candidate.members
    .map(member => formatProviderName(member.nickname || "陪玩", store.provider_name_prefix)).join("、")
  const confirmed = item?.confirmation
  const confirmedCandidate = item?.candidates.find(candidate => candidate.id === confirmed?.candidate_id)

  async function getQuote(candidateId: number) {
    setOffer(null)
    try {
      const quote = await api.post<WalletQuote>(path + "quote/", { candidate_id: candidateId, payment_method: "WALLET" })
      if (!hasQuoteAmount(quote) || quote.payment_method !== "WALLET" ||
          typeof quote.quote_token !== "string" || !quote.quote_token || !Number.isFinite(Date.parse(quote.expires_at))) {
        throw new Error("报价信息不完整，请重新获取")
      }
      setOffer({ ...quote, candidateId })
    } catch (error) {
      load.reload()
      throw error
    }
  }

  async function confirmQuote(original: Intent) {
    try {
      await send(original, result => result.id === id && Number.isSafeInteger(result.confirmation?.id) &&
        result.confirmation.id > 0 && result.confirmation.candidate_id === original.display?.candidateId)
    } finally {
      setOffer(null)
      load.reload()
    }
  }

  return <>
    <BackLink to={delegationListPath}>我的委托</BackLink>
    <Title title="委托详情" description="确认人选和报价后，客服才能派单。"
      action={<Button variant="outline" disabled={busy || load.loading} onClick={load.reload}>刷新委托</Button>} />
    <State {...load}>{item && <>
      <Panel>
        <div className="boss-section-heading flex-wrap">
          <div><h2>{item.service.name}</h2><p>委托 {item.id}</p></div>
          <StatusBadge status={item.status}>{statusLabels[item.status]}</StatusBadge>
        </div>
        {waiting && <p className="boss-muted">截止时间 {date(item.expires_at)}</p>}
        {confirmed && <p className="break-words">上次确认 {confirmedCandidate && candidateName(confirmedCandidate)} · {
          confirmed.quote && hasQuoteAmount(confirmed.quote) ? amountText(confirmed.quote) : "金额待核对"
        }</p>}
        {item.status === "EXECUTED" && item.order_id && <Button asChild><Link to={`/order-detail?id=${item.order_id}`}>查看订单</Link></Button>}
        {waiting && <Button variant="outline" disabled={disabled} onClick={() => confirm({
          title: "撤回代派委托",
          description: "撤回后，客服无法按这条委托派单。",
          confirm: "确认撤回",
          variant: "destructive",
          action: async () => {
            try { await api.post(path + "cancel/", {}) }
            finally { setOffer(null); load.reload() }
          },
        })}>撤回委托</Button>}
      </Panel>
      {pending && <PendingDelegation pending={pending} busy={disabled} label="重试原确认"
        onRetry={() => void run(() => confirmQuote(pending), "").catch(() => {})} />}
      <Panel title={waiting ? "候选试听" : "候选记录"}>
        {item.candidates.length === 0 && <p className="boss-muted">暂无候选</p>}
        {item.candidates.map(candidate => {
          const name = candidateName(candidate)
          const quote = offer?.candidateId === candidate.id && candidate.ready && !candidate.withdrawn ? offer : null
          return <section key={candidate.id} className="grid min-w-0 gap-3 border-t py-4">
            <div className="boss-order-applicant-identity">
              <div className="boss-order-applicant-avatars" aria-hidden="true">
                {candidate.members.map(member => <span key={member.account_id}>{(member.nickname || "陪").slice(0, 1)}</span>)}
              </div>
              <div className="boss-order-applicant-heading">
                <strong className="break-words">{name}</strong>
                <Badge variant="outline">{candidate.withdrawn ? "已撤回" : candidate.ready ? "录音已齐" : "等待录音"}</Badge>
              </div>
            </div>
            {candidate.members.map(member => member.recording && <div key={member.account_id} className="boss-order-audition-audio">
              <span>{formatProviderName(member.nickname, store.provider_name_prefix)} · {member.recording.title}</span>
              <StaffDelegationAudio key={member.recording.audio_url} src={member.recording.audio_url}
                label={`试听${formatProviderName(member.nickname, store.provider_name_prefix)}的报名录音`} />
            </div>)}
            {active && candidate.ready && !candidate.withdrawn && !pending && <div className="boss-actions">
              <Button variant="outline" disabled={disabled} aria-label={`获取${name}的报价`}
                onClick={() => void run(() => getQuote(candidate.id), "").catch(() => {})}>{quote ? "重新获取报价" : "获取报价"}</Button>
            </div>}
            {active && quote && !pending && <div className="boss-feedback grid gap-3">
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
            </div>}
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
