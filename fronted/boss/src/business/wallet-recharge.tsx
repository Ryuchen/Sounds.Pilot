import { useEffect, useRef, useState, type FormEvent } from "react"
import { Link } from "react-router"
import { Headphones, Wallet } from "lucide-react"
import {
  apiErrorMessage, formatRmbFen, getSession, getStoreSlug, isWechatBrowser, readFundMarker,
  requestId, TRIAL_WALLET_PATHS, updateFundMarker, useSession,
} from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { Input } from "@pilot/shared/ui/input"
import { api, notifyChange, Panel, useLoad } from "./ui"
import {
  acceptRecharge, armCashier, decodeRechargeMarker, encodeRechargeMarker, rechargeFen, reserveCashier,
  resumeCheckout, returnCashier, terminalRecharge,
  type RechargeAttempt, type RechargeReply, type RechargeStatus, type WeChatPayment,
} from "./wallet-recharge-state"

const path = TRIAL_WALLET_PATHS.wechatRecharge
const support = "/support?scene=recharge"
const invocationKey = (scope: string, id: number) => `${scope}cashier:${id}`

type Capabilities = {
  available: boolean; linked: boolean; account_id: string; business_cycle: number; pending: Required<RechargeAttempt> | null
}
type Bridge = { invoke(method: "getBrandWCPayRequest", args: WeChatPayment, callback: () => void): void }
const wechatBridge = () => (window as Window & { WeixinJSBridge?: Bridge }).WeixinJSBridge

const statusText: Record<RechargeStatus, string> = {
  PAYABLE: "请打开微信收银台付款。",
  PENDING: "付款结果待核对，请查询原充值。",
  UNSUBMITTED: "原充值尚未提交到微信，可以继续原充值。",
  UNPAID: "微信确认原充值未付款，可以继续原充值。",
  RETRYABLE: "可以按原编号重新准备收银台。",
  AWAITING_STAFF: "微信已收款，待门店客服核对入账。",
  POSTED: "充值已入账，钱包余额和流水已更新。",
  REFUNDED: "这笔充值已原路退回微信。",
  CLOSED: "这笔微信充值已关闭。",
}

export function WalletRecharge() {
  const session = useSession("boss")
  const store = getStoreSlug()
  return <RechargePanel key={`${store}:${session.revision}`} store={store} revision={session.revision} />
}

function RechargePanel({ store, revision }: { store: string; revision: number }) {
  const entry = useLoad(async () => {
    const capabilities = await api.get<Capabilities>(path)
    const key = `pilot:wechat-recharge:${store}:${capabilities.account_id}:${capabilities.business_cycle}:`
    try {
      const marker = await readFundMarker(key)
      const saved = marker ? decodeRechargeMarker(marker) : null
      const pending = capabilities.pending
      const attempt = saved && pending?.client_request_id === saved.client_request_id
        ? acceptRecharge(saved, pending) : saved || pending
      const checkOnOpen = !!attempt?.id && !!await readFundMarker(invocationKey(key, attempt.id))
      return { capabilities, key, attempt, checkOnOpen, storageError: "" }
    } catch (error) {
      return { capabilities, key, attempt: capabilities.pending, checkOnOpen: false, storageError: apiErrorMessage(error) }
    }
  }, [store, revision], false)
  const [open, setOpen] = useState(false)
  const [amount, setAmount] = useState("")
  const [current, setCurrent] = useState<RechargeAttempt | null>(null)
  const [status, setStatus] = useState<RechargeStatus>()
  const [payment, setPayment] = useState<WeChatPayment | null>(null)
  const [reviewedCashier, setReviewedCashier] = useState<string>()
  const [bridgeReady, setBridgeReady] = useState(() => !!wechatBridge())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const working = useRef(false)
  const mounted = useRef(false)
  const shown = useRef(false)
  const invoked = useRef<{ original: RechargeAttempt; key: string; nonce: string } | null>(null)
  const returnObserved = useRef(false)
  const active = () => mounted.current && getSession("boss").revision === revision && getStoreSlug() === store
  const attempt = current || entry.data?.attempt
  const available = entry.data?.capabilities.available
  const linked = entry.data?.capabilities.linked
  const inWechat = isWechatBrowser() || bridgeReady
  const canCheckout = available && linked && inWechat && !entry.data?.storageError
  const done = status !== undefined && terminalRecharge(status)

  function run(action: () => Promise<void>) {
    if (working.current || !active()) return
    working.current = true
    setError("")
    setBusy(true)
    void action().catch(reason => {
      if (active()) setError(apiErrorMessage(reason))
    }).finally(() => {
      working.current = false
      if (active()) setBusy(false)
      if (returnObserved.current) returned.current(true)
    })
  }

  async function applyReply(original: RechargeAttempt, reply: RechargeReply, reviewed?: string) {
    if (!active()) return
    const next = acceptRecharge(original, reply)
    const terminal = terminalRecharge(reply.status)
    setCurrent(next)
    setStatus(reply.status)
    // Refresh balances only after the authenticated server reports a ledger entry.
    if (reply.status === "POSTED") notifyChange()
    let prepared = false
    if (entry.data && !entry.data.storageError) {
      const cashier = invocationKey(entry.data.key, next.id)
      if (terminal || reply.status === "AWAITING_STAFF") {
        await updateFundMarker(cashier, () => ({ id: "final", value: null }))
      }
      if (reply.status === "PAYABLE" && reply.payment) {
        const nonce = reply.payment.nonceStr
        prepared = await updateFundMarker(cashier, marker => armCashier(marker, nonce, reviewed))
      }
      await updateFundMarker(entry.data.key, marker => {
        const saved = marker && decodeRechargeMarker(marker)
        if (saved && saved.client_request_id === original.client_request_id) {
          acceptRecharge(saved, next)
          return { id: terminal ? null : encodeRechargeMarker(next), value: null }
        }
        return { id: marker, value: null }
      })
    }
    if (!active()) return
    if (invoked.current?.original.id === next.id && (terminal || reply.status === "AWAITING_STAFF"
        || (prepared && reviewed === `open:${invoked.current.nonce}`))) invoked.current = null
    if (terminal) entry.reload()
    setPayment(prepared && shown.current ? reply.payment : null)
  }

  async function checkout(original: RechargeAttempt, reviewed?: string) {
    if (!active()) return
    setCurrent(original)
    setPayment(null)
    setReviewedCashier(undefined)
    setStatus("PENDING")
    const reply = await api.post<RechargeReply>(path, {
      client_request_id: original.client_request_id, amount_fen: original.amount_fen,
    })
    await applyReply(original, reply, reviewed)
  }

  function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fen = rechargeFen(amount)
    if (!fen) { setError("请输入大于零且最多两位小数的人民币金额"); return }
    if (!entry.data || entry.data.storageError || !canCheckout || attempt) return
    const key = entry.data.key
    run(async () => {
      // A single IndexedDB transaction shares one original request across tabs.
      const original = await updateFundMarker<RechargeAttempt>(key, marker => {
        if (marker) return { id: marker, value: decodeRechargeMarker(marker) }
        const created = { client_request_id: requestId("wx"), amount_fen: fen }
        return { id: encodeRechargeMarker(created), value: created }
      })
      if (!active()) return
      setCurrent(original)
      if (original.id || original.amount_fen !== fen) {
        setStatus("PENDING")
        return
      }
      await checkout(original)
    })
  }

  async function queryOriginal(original: RechargeAttempt) {
    const id = original.id
    if (!active() || !id) return
    setPayment(null)
    setReviewedCashier(undefined)
    setStatus("PENDING")
    const key = entry.data && !entry.data.storageError ? invocationKey(entry.data.key, id) : null
    const marker = key ? await readFundMarker(key).catch(() => null) : null
    if (!active()) return
    const reply = await api.post<RechargeReply>(`${path}${id}/status/`, {})
    await applyReply(original, reply)
    if (active() && marker && resumeCheckout(reply.status)) setReviewedCashier(marker)
  }

  const returned = useRef<(fromBridge: boolean) => void>(() => {})
  useEffect(() => {
    returned.current = fromBridge => {
      if (fromBridge) returnObserved.current = false
      if (!active() || !invoked.current) return
      if (working.current) {
        if (fromBridge) returnObserved.current = true
        return
      }
      const { original, key, nonce } = invoked.current
      if (fromBridge) invoked.current = null
      run(async () => {
        if (fromBridge) await updateFundMarker(key, marker => returnCashier(marker, nonce)).catch(() => null)
        await queryOriginal(original)
      })
    }
  })
  useEffect(() => {
    mounted.current = true
    const ready = () => setBridgeReady(!!wechatBridge())
    const visible = () => { if (!document.hidden) returned.current(false) }
    document.addEventListener("WeixinJSBridgeReady", ready)
    document.addEventListener("visibilitychange", visible)
    return () => {
      mounted.current = false
      document.removeEventListener("WeixinJSBridgeReady", ready)
      document.removeEventListener("visibilitychange", visible)
    }
  }, [])

  function pay() {
    const bridge = wechatBridge()
    if (invoked.current || !attempt?.id || !payment || !bridge || !entry.data || entry.data.storageError) return
    const key = invocationKey(entry.data.key, attempt.id)
    const nonce = payment.nonceStr
    run(async () => {
      setPayment(null)
      setStatus("PENDING")
      const allowed = await updateFundMarker(key, marker => reserveCashier(marker, nonce))
      if (!allowed || !active() || !shown.current) return
      const launch = { original: attempt, key, nonce }
      invoked.current = launch
      try {
        bridge.invoke("getBrandWCPayRequest", payment, () => {
          if (invoked.current === launch) returned.current(true)
        })
      } catch {
        returned.current(true)
      }
    })
  }

  function changeOpen(visible: boolean) {
    shown.current = visible
    setOpen(visible)
    if (visible && attempt && !status && entry.data?.checkOnOpen) run(() => queryOriginal(attempt))
    if (!visible) {
      setPayment(null)
      setError("")
      if (done) { setCurrent(null); setStatus(undefined); setAmount("") }
    }
  }

  return <Panel className="boss-wallet-recharge">
    <div className="boss-wallet-recharge-heading"><span><Wallet size={20} /></span><div>
      <h2>钱包充值</h2><p>由客服核对付款结果</p>
    </div></div>
    <Dialog open={open} onOpenChange={changeOpen}>
      {(available || attempt) && <DialogTrigger asChild>
        <Button>{attempt && !done ? "查看微信充值" : "微信充值"}</Button>
      </DialogTrigger>}
      {entry.error && <Button variant="outline" onClick={entry.reload}>重试读取微信充值入口</Button>}
      <Button variant={available || attempt ? "outline" : "default"} asChild>
        <Link to={support}><Headphones size={16} />联系充值客服</Link>
      </Button>
      <DialogContent className="boss-explanation-dialog">
        <DialogHeader><DialogTitle>微信充值</DialogTitle><DialogDescription>以本店钱包流水为入账凭证。</DialogDescription></DialogHeader>
        {attempt ? <div>
          <p>充值金额 ¥{formatRmbFen(attempt.amount_fen)}</p>
          {attempt.id && <p>原充值编号 {attempt.id}</p>}
          <p role="status">{status && (status !== "PAYABLE" || payment) ? statusText[status] : "请查询原充值状态。"}</p>
        </div> : canCheckout && !entry.data?.storageError && <form id="wechat-recharge-amount" onSubmit={start}>
          <label htmlFor="wechat-recharge-yuan">充值金额（元）</label>
          <Input id="wechat-recharge-yuan" value={amount} onChange={event => setAmount(event.target.value)}
            type="text" inputMode="decimal" autoComplete="off" maxLength={11} required disabled={busy} />
        </form>}
        {!done && available && !linked && <p>请先在<Link to="/security">账号与微信绑定</Link>中绑定本店公众号微信。</p>}
        {!done && available && linked && !inWechat && <p>请在微信内打开本店页面使用收银台。</p>}
        {payment && !bridgeReady && <p role="status">正在等待微信收银台。</p>}
        {entry.data?.storageError && <p role="alert">本机交易记录无法读取，请联系充值客服。</p>}
        {error && <p role="alert">{error}</p>}
        <DialogFooter>
          <DialogClose asChild><Button variant="outline">返回钱包</Button></DialogClose>
          {!attempt && canCheckout && !entry.data?.storageError && <Button type="submit" form="wechat-recharge-amount" disabled={busy}>准备微信收银台</Button>}
          {attempt?.id && !done && <Button variant="outline" onClick={() => run(() => queryOriginal(attempt))} disabled={busy}>查询原充值</Button>}
          {attempt && canCheckout && !done && (!attempt.id || resumeCheckout(status)) &&
            <Button onClick={() => run(() => checkout(attempt, reviewedCashier))} disabled={busy}>
              {reviewedCashier?.startsWith("open:") ? "已退出收银台，继续原充值" : "继续原充值"}
            </Button>}
          {payment && bridgeReady && <Button onClick={pay} disabled={busy}>打开微信收银台</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </Panel>
}
