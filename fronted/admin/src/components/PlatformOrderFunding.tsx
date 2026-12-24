import { useEffect, useRef, useState } from "react"
import { Status } from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { PlatformRequestError, platformRequest, platformSession } from "@/lib/platform-session"
import type { Reconciliation } from "@/components/PlatformPassRepaymentRead"
import {
  OrderFundingContractError,
  clearServiceAllocationIntent,
  formatExactCoinAmount,
  fundingClaimBalanceInUnits,
  orderFundingDetailPath,
  orderFundingQueuePath,
  orderFundingStatusLabel,
  parseOrderFundingDetail,
  parseOrderFundingQueue,
  parseServiceAllocationResponse,
  persistServiceAllocationIntent,
  pointsFundingRecoverPath,
  readServiceAllocationIntent,
  receiptUnallocatedAmount,
  reconciliationScopeMatches,
  resolveServiceAllocation,
  serviceAllocationPath,
  serviceAllocationPayload,
  validateServiceAllocation,
  type OrderFundingDetail,
  type OrderFundingQueue,
  type OrderFundingRow,
  type OrderFundingStatus,
  type ServiceAllocationCheck,
  type ServiceAllocationIntent,
} from "@/lib/platform-order-funding"

type DetailTarget = {
  scope: string
  orderId: number
  orderNo: string
  fundingStatus: OrderFundingStatus
  coinUnitsPerCoin: OrderFundingRow["coinUnitsPerCoin"]
}

type DetailError = { key: string; error: string; review: boolean }

const DETERMINISTIC_ALLOCATION_CODES = new Set([
  "POINTS_FUNDING_REJECTED",
  "POINTS_FUNDING_INVALID",
  "POINTS_FUNDING_VOIDED",
  "REPAYMENT_BUSY",
  "REPAYMENT_NOT_FOUND",
  "ORDER_NOT_FOUND",
  "POINTS_FUNDING_UNAVAILABLE",
])

function errorMessage(cause: unknown, fallback: string) {
  return cause instanceof Error && cause.message ? cause.message : fallback
}

function deterministicAllocationError(cause: unknown) {
  return cause instanceof PlatformRequestError &&
    cause.code !== undefined && DETERMINISTIC_ALLOCATION_CODES.has(cause.code)
}

function samePlatformIdentity(actor: string, sessionId: string) {
  const current = platformSession()
  return !!current && current.profile.id === actor && current.sessionId === sessionId
}

function statusTone(label: string): "success" | "warning" {
  return label === "已补齐" ? "success" : "warning"
}

export function PlatformOrderFunding({
  slug,
  allowed,
  currencyName,
  data,
  onChanged,
}: {
  slug: string
  allowed: boolean
  currencyName: string
  data: Reconciliation | null
  onChanged: (message?: string) => void
}) {
  const session = platformSession()
  const actor = session?.profile.id || ""
  const sessionId = session?.sessionId || ""
  const scope = actor && sessionId ? `${actor}:${sessionId}:${slug}` : ""
  const currency = currencyName || data?.currency_name || "店币"
  const [open, setOpen] = useState(false)
  const [cursors, setCursors] = useState<number[]>([0])
  const [revision, setRevision] = useState(0)
  const afterId = cursors[cursors.length - 1] ?? 0
  const pageKey = `${scope}:${afterId}:${revision}`
  const [pageSnapshot, setPageSnapshot] = useState<{ key: string; value: OrderFundingQueue } | null>(null)
  const [pageError, setPageError] = useState<{ key: string; error: string }>({ key: "", error: "" })
  const [pageLoadedKey, setPageLoadedKey] = useState("")
  const pageErrorMessage = pageError.key === pageKey ? pageError.error : ""
  const pageData = pageSnapshot?.key === pageKey && !pageErrorMessage ? pageSnapshot.value : null
  const pageLoading = open && !pageErrorMessage && (pageLoadedKey !== pageKey || pageData === null)
  const [detailTarget, setDetailTarget] = useState<DetailTarget | null>(null)
  const [detailTick, setDetailTick] = useState(0)
  const [detailSnapshot, setDetailSnapshot] = useState<{ key: string; value: OrderFundingDetail } | null>(null)
  const [detailError, setDetailError] = useState<DetailError>({ key: "", error: "", review: false })
  const [detailLoadedKey, setDetailLoadedKey] = useState("")
  const activeDetail = detailTarget?.scope === scope ? detailTarget : null
  const detailOrderId = activeDetail?.orderId ?? null
  const detailFundingStatus = activeDetail?.fundingStatus ?? null
  const detailSourceUnits = activeDetail?.coinUnitsPerCoin ?? null
  const detailKey = activeDetail ? `${scope}:${activeDetail.orderId}:${revision}:${detailTick}` : ""
  const detailErrorValue = detailError.key === detailKey ? detailError : null
  const detailData = detailSnapshot?.key === detailKey && !detailErrorValue ? detailSnapshot.value : null
  const detailLoading = open && activeDetail !== null && !detailErrorValue &&
    (detailLoadedKey !== detailKey || detailData === null)
  const [initial] = useState(() => allowed && actor && scope
    ? readServiceAllocationIntent(actor, slug)
    : { intent: null, error: "" })
  const [pending, setPending] = useState<ServiceAllocationIntent | null>(initial.intent)
  const [blocked, setBlocked] = useState(initial.error)
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const [notice, setNotice] = useState("")
  const [claimId, setClaimId] = useState("")
  const [amount, setAmount] = useState("")
  const [pendingAction, setPendingAction] = useState<
    { kind: "PENDING"; operationId: string } | { kind: "RETRY" } | null
  >(null)

  useEffect(() => {
    if (!open || !allowed || !scope) return
    let current = true
    const key = pageKey
    void Promise.resolve()
      .then(() => orderFundingQueuePath(slug, afterId))
      .then(path => platformRequest<unknown>(path))
      .then(raw => {
        if (!current || !samePlatformIdentity(actor, sessionId)) return
        const value = parseOrderFundingQueue(raw, { slug, afterId })
        setPageSnapshot({ key, value })
        setPageError({ key: "", error: "" })
      })
      .catch(cause => {
        if (!current || !samePlatformIdentity(actor, sessionId)) return
        setPageError({ key, error: errorMessage(cause, "订单补资队列读取失败，请重试。") })
      })
      .finally(() => {
        if (current) setPageLoadedKey(key)
      })
    return () => { current = false }
  }, [open, allowed, scope, slug, actor, sessionId, afterId, pageKey])

  useEffect(() => {
    if (!open || !allowed || !scope || detailOrderId === null) return
    let current = true
    const key = detailKey
    void Promise.resolve()
      .then(() => orderFundingDetailPath(slug, detailOrderId))
      .then(path => platformRequest<unknown>(path))
      .then(raw => {
        if (!current || !samePlatformIdentity(actor, sessionId)) return
        const value = parseOrderFundingDetail(raw, { slug, orderId: detailOrderId })
        if (detailFundingStatus === "NEEDS_FUNDING" && detailSourceUnits !== null &&
            value.coinUnitsPerCoin !== detailSourceUnits) {
          throw new OrderFundingContractError("订单补资单位与队列不一致，请刷新核对。")
        }
        setDetailSnapshot({ key, value })
        setDetailError({ key: "", error: "", review: false })
      })
      .catch(cause => {
        if (!current || !samePlatformIdentity(actor, sessionId)) return
        const review = cause instanceof PlatformRequestError && cause.code === "POINTS_FUNDING_REVIEW"
        setDetailError({
          key,
          error: errorMessage(cause, review ? "订单补资记录待核对。" : "订单补资详情读取失败，请重试。"),
          review,
        })
      })
      .finally(() => {
        if (current) setDetailLoadedKey(key)
      })
    return () => { current = false }
  }, [open, allowed, scope, slug, actor, sessionId, detailOrderId, detailKey, detailFundingStatus, detailSourceUnits])

  if (!allowed) return null

  const refresh = () => setRevision(value => value + 1)
  const previousPage = () => {
    if (pageLoading) return
    setCursors(value => value.length > 1 ? value.slice(0, -1) : value)
    setDetailTarget(null)
  }
  const nextPage = () => {
    if (pageLoading || !pageData?.hasMore) return
    const nextAfterId = pageData.nextAfterId
    if (nextAfterId === null) return
    setCursors(value => [...value, nextAfterId])
    setDetailTarget(null)
  }
  const review = (row: OrderFundingRow) => {
    if (!scope) return
    setDetailTarget({
      scope,
      orderId: row.orderId,
      orderNo: row.orderNo,
      fundingStatus: row.fundingStatus,
      coinUnitsPerCoin: row.coinUnitsPerCoin,
    })
    setDetailTick(value => value + 1)
  }

  const eligibleClaims = detailData && data
    ? data.claims.filter(claim => {
        const limit = fundingClaimBalanceInUnits(claim, detailData.coinUnitsPerCoin)
        return limit !== null && limit > 0
      })
    : []
  const selectedClaim = eligibleClaims.find(claim => claim.claim_id === claimId)
  const selectedReceipt = selectedClaim?.receipt ?? null
  const allocationCheck = detailData && selectedReceipt
    ? validateServiceAllocation(amount, {
        coinUnitsPerCoin: detailData.coinUnitsPerCoin,
        remainingUnits: detailData.remainingUnits,
      }, receiptUnallocatedAmount(selectedReceipt), data?.status || "")
    : null
  const allocationError = allocationCheck && !allocationCheck.ok && amount.trim()
    ? allocationCheck.message
    : ""
  const canAllocate = activeDetail !== null && detailData !== null &&
    detailData.storeSlug === slug && detailData.orderId === activeDetail.orderId &&
    detailData.coinUnitsPerCoin === activeDetail.coinUnitsPerCoin &&
    activeDetail.fundingStatus === "NEEDS_FUNDING" && detailData.remainingUnits > 0 &&
    !!data && data.slug === slug && data.status === "OK"
  const allocationDetail = canAllocate ? detailData : null
  const pendingClaim = pending && data
    ? data.claims.find(claim => claim.claim_id === pending.claimId)
    : undefined
  const locked = !!pending || !!blocked || busy || !data || data.slug !== slug || data.status !== "OK"

  const loadReconciliation = async () => {
    const value = await platformRequest<Reconciliation>(
      `pass-refund-repayments/${encodeURIComponent(slug)}/reconciliation`)
    if (!samePlatformIdentity(actor, sessionId) || !reconciliationScopeMatches(value, slug)) {
      throw new Error("核对数据与当前登录或门店不一致，请重新核对。")
    }
    return value
  }
  const run = async (task: () => Promise<void>) => {
    if (working.current) return
    working.current = true
    setBusy(true)
    try { await task() } finally { working.current = false; setBusy(false) }
  }
  const submit = async (intent: ServiceAllocationIntent, receiptId: number) => {
    if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
      setPending(intent)
      setNotice("登录状态或门店已变化，分配结果待核对，请回到原账号和门店核对。")
      return
    }
    if (!persistServiceAllocationIntent(intent)) {
      setBlocked("无法保存待确认请求，本次未提交。请检查浏览器存储。")
      return
    }
    setBlocked("")
    try {
      const raw = await platformRequest<unknown>(serviceAllocationPath(slug, intent.claimId), {
        method: "POST",
        data: serviceAllocationPayload(intent),
      })
      const result = parseServiceAllocationResponse(raw, {
        receiptId,
        orderId: intent.orderId,
        amount: intent.amount,
        coinUnitsPerCoin: intent.coinUnitsPerCoin,
      })
      if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
        setPending(intent)
        setNotice("登录状态或门店已变化，分配结果待核对，请回到原账号和门店核对。")
        return
      }
      const cleared = clearServiceAllocationIntent(intent)
      if (!cleared) {
        setPending(intent)
        setNotice("原请求已完成，但本机待核对记录未能清除；请勿重复提交，并联系平台核对。")
        onChanged()
        setRevision(value => value + 1)
        return
      }
      setPending(null)
      setPendingAction(null)
      setClaimId("")
      setAmount("")
      setNotice("")
      onChanged(`已完成订单补资分配（${formatExactCoinAmount(result.amount, result.coinUnitsPerCoin, currency)}），已刷新订单补资队列和补款核对。`)
      setRevision(value => value + 1)
    } catch (cause) {
      if (cause instanceof OrderFundingContractError) {
        setPending(intent)
        setNotice(cause.message)
        return
      }
      if (deterministicAllocationError(cause)) {
        const identityMatches = samePlatformIdentity(actor, sessionId) &&
          platformSession()?.profile.id === intent.actor
        const cleared = identityMatches && clearServiceAllocationIntent(intent)
        const message = errorMessage(cause, "订单补资分配未通过校验，请修改后重试。")
        if (cleared) {
          setPending(null)
          setPendingAction(null)
          setNotice(message)
        } else {
          setPending(intent)
          setNotice(identityMatches
            ? `${message} 本机待核对记录未能清除，请检查浏览器存储。`
            : `${message} 登录状态或门店已变化，请回到原账号和门店核对。`)
        }
        return
      }
      setPending(intent)
      setNotice(`${errorMessage(cause, "操作结果尚未确认。")} 请勿重复提交，点击“核对原操作”核对原请求。`)
    }
  }
  const handleCheck = (intent: ServiceAllocationIntent, check: ServiceAllocationCheck) => {
    if (check.kind === "COMPLETED") {
      const cleared = clearServiceAllocationIntent(intent)
      if (cleared) {
        setPending(null)
        setPendingAction(null)
        setNotice("")
        onChanged(`原平台订单补资分配已完成（${formatExactCoinAmount(intent.amount, intent.coinUnitsPerCoin, currency)}），已刷新订单补资队列和补款核对。`)
      } else {
        setPending(intent)
        onChanged("原平台订单补资分配已完成；本机待核对记录未能清除，请勿重复提交并联系平台核对。")
      }
      setRevision(value => value + 1)
      return
    }
    if (check.kind === "REJECTED" || check.kind === "VOIDED") {
      const cleared = clearServiceAllocationIntent(intent)
      if (cleared) {
        setPending(null)
        setPendingAction(null)
        setNotice("")
      } else {
        setPending(intent)
      }
      onChanged(cleared ? check.message : `${check.message} 本机待核对记录未能清除，请检查浏览器存储。`)
      return
    }
    if (check.kind === "PENDING") {
      setPendingAction({ kind: "PENDING", operationId: check.operationId })
      setNotice("原平台订单补资操作仍在处理中，请核对原平台操作；已入账时可恢复凭据，暂不重新提交。")
      return
    }
    if (check.kind === "REVIEW") {
      setPendingAction(null)
      setNotice(check.message)
      return
    }
    if (check.kind === "CONFLICT") {
      setPendingAction(null)
      setNotice(check.message)
      return
    }
    setPendingAction({ kind: "RETRY" })
    setNotice("未找到对应的订单补资操作。再次确认后可按原请求号用完全相同内容重试，不会自动重发。")
  }
  const startAllocation = () => {
    if (locked || working.current || !activeDetail || !detailData ||
        !selectedClaim || !selectedReceipt || !allocationCheck) return
    if (!allocationCheck.ok) return
    const decidedAmount = allocationCheck.amount
    if (!Number.isSafeInteger(selectedReceipt.id) || selectedReceipt.id <= 0) {
      setNotice("到账记录编号待核对，暂不能分配。")
      return
    }
    const balance = fundingClaimBalanceInUnits(selectedClaim, detailData.coinUnitsPerCoin)
    if (balance === null || balance <= 0) {
      setNotice("到账可分配余额待核对，暂不能分配。")
      return
    }
    if (!actor || !globalThis.crypto?.randomUUID) {
      setNotice("当前环境无法生成安全请求编号，请更换浏览器。")
      return
    }
    const summary = `门店 ${slug}\n流水 ${selectedReceipt.external_reference || selectedClaim.claim_id}\n订单 #${activeDetail.orderId}（${activeDetail.orderNo}）\n分配金额 ${formatExactCoinAmount(decidedAmount, detailData.coinUnitsPerCoin, currency)}\n订单剩余缺口 ${formatExactCoinAmount(detailData.remainingUnits, detailData.coinUnitsPerCoin, currency)}\n到账可分配余额 ${formatExactCoinAmount(balance, detailData.coinUnitsPerCoin, currency)}\n请确认线下到账凭据和分配金额无误。`
    if (!window.confirm(summary)) return
    const intent: ServiceAllocationIntent = {
      version: 1,
      actor,
      slug,
      claimId: selectedClaim.claim_id,
      requestId: globalThis.crypto.randomUUID(),
      orderId: activeDetail.orderId,
      amount: decidedAmount,
      coinUnitsPerCoin: detailData.coinUnitsPerCoin,
    }
    if (!persistServiceAllocationIntent(intent)) {
      setBlocked("无法保存待确认请求，本次未提交。请检查浏览器存储。")
      return
    }
    setBlocked("")
    setNotice("")
    setPendingAction(null)
    setPending(intent)
    void run(async () => { await submit(intent, selectedReceipt.id) })
  }
  const verifyPending = () => {
    if (!pending || working.current) return
    const intent = pending
    void run(async () => {
      if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
        setNotice("登录状态或门店已变化，请在原账号和门店下核对。")
        return
      }
      setNotice("")
      try {
        const view = await loadReconciliation()
        handleCheck(intent, resolveServiceAllocation(view, intent))
      } catch (cause) {
        setNotice(errorMessage(cause, "核对结果暂不明确，请稍后重试。"))
      }
    })
  }
  const recoverPending = () => {
    if (!pending || pendingAction?.kind !== "PENDING" || working.current) return
    const intent = pending
    void run(async () => {
      if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
        setNotice("登录状态或门店已变化，请在原账号和门店下核对。")
        return
      }
      try {
        const view = await loadReconciliation()
        const check = resolveServiceAllocation(view, intent)
        if (check.kind !== "PENDING") {
          handleCheck(intent, check)
          return
        }
        const claim = view.claims.find(row => row.claim_id === intent.claimId)
        const receipt = claim?.receipt
        if (!claim || claim.status !== "RECORDED" || !receipt || !receipt.verified_at ||
            !Number.isSafeInteger(receipt.id) || receipt.id <= 0) {
          throw new Error("到账记录信息待核对，暂不能恢复凭据。")
        }
        if (!window.confirm(`将核对原平台订单补资操作并恢复已入账凭据，不会新建分配。\n门店 ${slug}\n流水 ${receipt.external_reference || claim.claim_id}\n订单 #${intent.orderId}\n分配金额 ${formatExactCoinAmount(intent.amount, intent.coinUnitsPerCoin, currency)}`)) return
        if (!persistServiceAllocationIntent(intent)) {
          setBlocked("无法保存待确认请求，本次未提交。请检查浏览器存储。")
          return
        }
        setNotice("")
        try {
          const raw = await platformRequest<unknown>(pointsFundingRecoverPath(slug, check.operationId), {
            method: "POST",
            data: {},
          })
          const result = parseServiceAllocationResponse(raw, {
            operationId: check.operationId,
            receiptId: receipt.id,
            orderId: intent.orderId,
            amount: intent.amount,
            coinUnitsPerCoin: intent.coinUnitsPerCoin,
          })
          if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
            setPending(intent)
            setNotice("登录状态或门店已变化，恢复结果待核对，请回到原账号和门店核对。")
            return
          }
          const cleared = clearServiceAllocationIntent(intent)
          if (cleared) {
            setPending(null)
            setPendingAction(null)
            setNotice("")
            onChanged(`已恢复原订单补资分配凭据（${formatExactCoinAmount(result.amount, result.coinUnitsPerCoin, currency)}），已刷新订单补资队列和补款核对。`)
          } else {
            setPending(intent)
            onChanged("已恢复原订单补资分配凭据；本机待核对记录未能清除，请勿重复提交并联系平台核对。")
          }
          setRevision(value => value + 1)
        } catch (cause) {
          if (cause instanceof OrderFundingContractError) {
            setPending(intent)
            setNotice(cause.message)
            return
          }
          setPending(intent)
          setNotice(`${errorMessage(cause, "恢复结果暂不明确，请核对原平台操作。")} 请勿重复提交。`)
        }
      } catch (cause) {
        setNotice(errorMessage(cause, "核对结果暂不明确，请稍后重试。"))
      }
    })
  }
  const retryPending = () => {
    if (!pending || working.current) return
    const intent = pending
    void run(async () => {
      if (!samePlatformIdentity(actor, sessionId) || platformSession()?.profile.id !== intent.actor) {
        setNotice("登录状态或门店已变化，请在原账号和门店下核对。")
        return
      }
      try {
        const view = await loadReconciliation()
        const check = resolveServiceAllocation(view, intent)
        if (check.kind !== "NOT_FOUND") {
          handleCheck(intent, check)
          return
        }
        const claim = view.claims.find(row => row.claim_id === intent.claimId)
        const receipt = claim?.receipt
        if (!claim || claim.status !== "RECORDED" || !receipt || !receipt.verified_at ||
            !Number.isSafeInteger(receipt.id) || receipt.id <= 0) {
          throw new Error("到账记录状态已变化，暂不能按原请求重试。")
        }
        const balance = fundingClaimBalanceInUnits(claim, intent.coinUnitsPerCoin)
        if (balance === null || balance < intent.amount) {
          throw new Error("到账可分配余额不足或待核对，暂不能按原请求重试。")
        }
        const detailRaw = await platformRequest<unknown>(orderFundingDetailPath(slug, intent.orderId))
        const detail = parseOrderFundingDetail(detailRaw, { slug, orderId: intent.orderId })
        if (!samePlatformIdentity(actor, sessionId)) {
          throw new Error("登录状态已变化，请在原登录下核对。")
        }
        if (detail.coinUnitsPerCoin !== intent.coinUnitsPerCoin || detail.remainingUnits < intent.amount) {
          throw new Error("订单剩余缺口或单位已变化，暂不能按原请求重试。")
        }
        const summary = `门店 ${slug}\n流水 ${receipt.external_reference || claim.claim_id}\n订单 #${intent.orderId}\n分配金额 ${formatExactCoinAmount(intent.amount, intent.coinUnitsPerCoin, currency)}\n订单剩余缺口 ${formatExactCoinAmount(detail.remainingUnits, detail.coinUnitsPerCoin, currency)}\n到账可分配余额 ${formatExactCoinAmount(balance, intent.coinUnitsPerCoin, currency)}\n确认按原请求号重试？`
        if (!window.confirm(summary)) return
        if (!persistServiceAllocationIntent(intent)) {
          setBlocked("无法保存待确认请求，本次未提交。请检查浏览器存储。")
          return
        }
        setBlocked("")
        setNotice("")
        await submit(intent, receipt.id)
      } catch (cause) {
        setNotice(errorMessage(cause, "核对结果暂不明确，请稍后重试。"))
      }
    })
  }

  return <>
    {(pending || blocked) && <div role="alert" className="mt-2 space-y-2 rounded-md border p-3 text-sm">
      {blocked && <p className="text-destructive">{blocked}</p>}
      {pending && <>
        <p className="break-all">订单补资分配待核对：门店 {pending.slug} · 流水 {pendingClaim?.receipt?.external_reference || pending.claimId} · 订单 #{pending.orderId} · 分配 {formatExactCoinAmount(pending.amount, pending.coinUnitsPerCoin, currency)} · 请求编号 {pending.requestId}</p>
        <p className="text-xs text-muted-foreground">本机仅保存原请求，不代表分配成功；请先核对原平台操作，勿重复提交。</p>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void verifyPending()}>核对原操作</Button>
          {pendingAction?.kind === "PENDING" && <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void recoverPending()}>恢复已入账凭据</Button>}
          {pendingAction?.kind === "RETRY" && <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void retryPending()}>按原请求重试</Button>}
        </div>
        {notice && <p role="status" className="text-xs">{notice}</p>}
      </>}
    </div>}
    {!pending && notice && <p role="status" className="mt-2 text-sm">{notice}</p>}
    <details className="border-t pt-3" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary className="w-fit cursor-pointer text-sm font-medium outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">订单补资</summary>
      <div className="mt-2 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
          <span>第 {cursors.length} 页</span>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" size="sm" variant="outline" disabled={pageLoading || cursors.length <= 1} onClick={previousPage}>上一页</Button>
            <Button type="button" size="sm" variant="outline" disabled={pageLoading || !pageData?.hasMore || pageData.nextAfterId === null} onClick={nextPage}>下一页</Button>
            <Button type="button" size="sm" variant="outline" disabled={pageLoading} onClick={refresh}>刷新</Button>
          </div>
        </div>
        <div className="overflow-x-auto"><table className="w-full text-left text-sm">
          <caption className="sr-only">本店订单补资队列</caption>
          <thead><tr className="border-b"><th scope="col" className="py-2">订单编号</th><th scope="col" className="py-2 text-right">需补</th><th scope="col" className="py-2 text-right">已补</th><th scope="col" className="py-2 text-right">仍需补</th><th scope="col" className="py-2">状态</th><th scope="col" data-table-action className="py-2 text-center">操作</th></tr></thead>
          <tbody>
            {(pageData?.rows || []).map(row => {
              const label = orderFundingStatusLabel(row.fundingStatus, row.remainingUnits)
              return <tr key={row.orderId} className="border-b last:border-0">
                <td className="break-all py-2">{row.orderNo}</td>
                <td className="py-2 text-right tabular-nums">{formatExactCoinAmount(row.requiredUnits, row.coinUnitsPerCoin, currency)}</td>
                <td className="py-2 text-right tabular-nums">{formatExactCoinAmount(row.allocatedUnits, row.coinUnitsPerCoin, currency)}</td>
                <td className="py-2 text-right tabular-nums">{formatExactCoinAmount(row.remainingUnits, row.coinUnitsPerCoin, currency)}</td>
                <td className="py-2"><Status value={row.fundingStatus} label={label} tone={statusTone(label)} /></td>
                <td data-table-action>
                  <div className="admin-table-actions ml-auto flex items-center justify-end gap-1">
                    <Button type="button" actionTone="read" size="sm" variant="outline" onClick={() => review(row)}>复核</Button>
                  </div>
                </td>
              </tr>
            })}
            {!pageData?.rows.length && <tr><td colSpan={6} className="py-3"><DataRegion label="订单补资队列" loading={pageLoading} hasSnapshot={!!pageData} error={pageErrorMessage} retry={refresh}>
              <p className="text-sm text-muted-foreground">
                {pageData?.hasMore ? "本页没有需要补资的订单，仍有后续记录，可继续下一页。" : cursors.length > 1 ? "本页没有记录，已到队列末尾。" : "暂无需要补资的订单。"}
              </p>
            </DataRegion></td></tr>}
          </tbody>
        </table></div>
        {activeDetail && <div className="space-y-1 border-t pt-2 text-sm" aria-live="polite">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium">订单 {activeDetail.orderNo}</span>
            <span className="text-muted-foreground">#{activeDetail.orderId}</span>
            {detailLoading && <span role="status" className="text-muted-foreground">正在复核…</span>}
            {detailErrorValue?.review && <Status value="REVIEW" label="待核对" tone="warning" />}
            {detailData && <Status value={detailData.remainingUnits === 0 ? "FULLY_FUNDED" : activeDetail.fundingStatus} label={orderFundingStatusLabel(activeDetail.fundingStatus, detailData.remainingUnits)} tone={statusTone(orderFundingStatusLabel(activeDetail.fundingStatus, detailData.remainingUnits))} />}
            {detailErrorValue && <Button type="button" size="sm" variant="outline" disabled={detailLoading} onClick={() => setDetailTick(value => value + 1)}>重试复核</Button>}
          </div>
          {detailData && <p className="tabular-nums">需补 {formatExactCoinAmount(detailData.requiredUnits, detailData.coinUnitsPerCoin, currency)} · 已补 {formatExactCoinAmount(detailData.allocatedUnits, detailData.coinUnitsPerCoin, currency)} · 仍需补 {formatExactCoinAmount(detailData.remainingUnits, detailData.coinUnitsPerCoin, currency)}</p>}
          {detailData?.remainingUnits === 0 && <p className="text-xs text-muted-foreground">订单补资已补齐；补资完成不代表订单或收益已结算。</p>}
          {allocationDetail && <div className="space-y-2 border-t pt-2">
            {pending || blocked
              ? <p className="text-xs text-muted-foreground">存在待核对的订单补资请求，请先核对原操作。</p>
              : <>
                <div className="flex flex-wrap items-end gap-2">
                  <label className="text-xs">已核实到账流水
                    <select autoComplete="off" name="已核实到账流水" aria-label="已核实到账流水" className="mt-1 block max-w-64 rounded-md border bg-background p-2 text-sm" value={claimId} onChange={event => setClaimId(event.target.value)}>
                      <option value="">请选择</option>
                      {eligibleClaims.map(claim => {
                        const limit = fundingClaimBalanceInUnits(claim, allocationDetail.coinUnitsPerCoin)
                        return <option key={claim.claim_id} value={claim.claim_id}>{claim.receipt?.external_reference || claim.claim_id} · 剩余 {limit === null ? "待核对" : formatExactCoinAmount(limit, allocationDetail.coinUnitsPerCoin, currency)}</option>
                      })}
                    </select>
                  </label>
                  <label className="text-xs">分配金额（{currency}）
                    <Input aria-label={`分配金额（${currency}）`} inputMode="decimal" value={amount} onChange={event => setAmount(event.target.value)} />
                  </label>
                  <Button actionTone="adjust" type="button" size="sm" disabled={busy || !allocationCheck?.ok} onClick={startAllocation}>确认分配</Button>
                </div>
                {allocationError && <p role="status" className="text-xs text-muted-foreground">{allocationError}</p>}
                {!eligibleClaims.length && <p className="text-xs text-muted-foreground">暂无可分配的已核实到账流水。</p>}
              </>}
          </div>}
          {detailErrorValue && <p role={detailErrorValue.review ? "status" : "alert"} className={detailErrorValue.review ? "text-xs text-muted-foreground" : "text-sm text-destructive"}>{detailErrorValue.error}</p>}
        </div>}
      </div>
    </details>
  </>
}
