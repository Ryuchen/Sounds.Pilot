import { mutateAndReload, useCurrentStore, useSession } from "@pilot/shared"
import { useEffect, useRef, useState } from "react"
import { api, message, requestId, uncertain } from "@/lib/provider"
import {
  decideOrderActionRecovery,
  getOrderActionBlockedNotice,
  isReplayableOrderAction,
  isSessionChangedError,
} from "./order-action-recovery"
import {
  executeProviderOrderAction,
  isGrabTeamRequired,
} from "./order-helpers"
import type {
  Application,
  Order,
  OrderActionKind,
  OrderActionRecovery,
  OrderActionState,
  TeammateOption,
} from "./order-types"

export function useProviderOrderActions({
  availabilityBusy,
  dataLoading,
  dataError,
  reloadAll,
  guardView,
  setDetailId,
  setNotice,
}: {
  availabilityBusy: boolean
  dataLoading: boolean
  dataError: string
  reloadAll: () => Promise<unknown>
  guardView: () => () => boolean
  setDetailId: (orderId: number | null) => void
  setNotice: (text: string) => void
}) {
  const [action, setAction] = useState<OrderActionState | null>(null)
  const [file, setFile] = useState<File | null>(null)
  const [recording, setRecording] = useState<number | null>(null)
  const [recordingBusy, setRecordingBusy] = useState(false)
  const [partner, setPartner] = useState("")
  const [teammates, setTeammates] = useState<TeammateOption[]>([])
  const [teammateLoading, setTeammateLoading] = useState(false)
  const [teammateError, setTeammateError] = useState("")
  const [busy, setBusy] = useState(false)
  const [recovery, setRecovery] = useState<OrderActionRecovery | null>(null)
  const actionRef = useRef<OrderActionState | null>(null)
  const tokenRef = useRef(0)
  const busyRef = useRef(false)
  const aliveRef = useRef(true)
  const store = useCurrentStore()
  const session = useSession("provider")
  const scopeKey = `${store.slug}:${session.user?.id ?? ""}:${session.revision}`
  const scopeRef = useRef(scopeKey)
  const inputsLocked = recovery?.kind === "unknown"

  useEffect(() => {
    if (scopeRef.current === scopeKey) return
    scopeRef.current = scopeKey
    tokenRef.current += 1
    actionRef.current = null
    busyRef.current = false
    setAction(null)
    setBusy(false)
    setRecovery(null)
    setFile(null)
    setRecording(null)
    setRecordingBusy(false)
    setPartner("")
    setTeammates([])
    setTeammateLoading(false)
    setTeammateError("")
  }, [scopeKey])

  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
      tokenRef.current += 1
      busyRef.current = false
    }
  }, [])

  function clearInputs() {
    setFile(null)
    setRecording(null)
    setRecordingBusy(false)
    setPartner("")
    setTeammates([])
    setTeammateLoading(false)
    setTeammateError("")
  }

  function resetActionState() {
    tokenRef.current += 1
    actionRef.current = null
    busyRef.current = false
    setAction(null)
    setBusy(false)
    setRecovery(null)
    clearInputs()
  }

  function stillCurrent(
    token: number,
    current: () => boolean,
    requestKey?: string,
  ): boolean {
    return (
      aliveRef.current &&
      tokenRef.current === token &&
      current() &&
      (requestKey == null || actionRef.current?.requestId === requestKey)
    )
  }

  function finishSuccess(currentAction: OrderActionState) {
    resetActionState()
    if (currentAction.returnToDetail) setDetailId(currentAction.order.id)
  }

  function dismissWithMessage(
    text: string,
    currentAction: OrderActionState,
  ) {
    setNotice(text)
    resetActionState()
    if (currentAction.returnToDetail) setDetailId(currentAction.order.id)
  }

  async function open(
    kind: OrderActionKind,
    order: Order,
    application?: Application,
    returnToDetail = false,
  ) {
    if (
      busyRef.current ||
      actionRef.current ||
      availabilityBusy ||
      dataLoading ||
      dataError
    ) {
      setNotice("请先刷新订单并核对最新状态。")
      return
    }
    const blocked = getOrderActionBlockedNotice(order, kind, application)
    if (blocked) {
      setNotice(blocked)
      return
    }
    if (returnToDetail) setDetailId(null)
    const next: OrderActionState = {
      kind,
      order,
      application,
      returnToDetail,
      requestId: requestId(kind === "grab" ? "grab" : "fulfillment"),
    }
    const token = ++tokenRef.current
    actionRef.current = next
    setAction(next)
    setNotice("")
    setRecovery(null)
    clearInputs()
    if (!isGrabTeamRequired(next)) return
    const current = guardView()
    setTeammateLoading(true)
    try {
      const rows = await api<TeammateOption[]>(
        `/orders/orders/${order.id}/teammates/`,
      )
      if (stillCurrent(token, current, next.requestId)) setTeammates(rows)
    } catch (cause) {
      if (stillCurrent(token, current, next.requestId)) {
        setTeammates([])
        setTeammateError(message(cause))
      }
    } finally {
      if (stillCurrent(token, current, next.requestId))
        setTeammateLoading(false)
    }
  }

  async function handleFailure(
    currentAction: OrderActionState,
    cause: unknown,
    reloadFailed: boolean,
    still: () => boolean,
  ) {
    const unknownFailure = uncertain(cause)
    let fresh: Order | null = null
    try {
      fresh = await api<Order>(`/orders/orders/${currentAction.order.id}/`)
      if (!still()) return
    } catch (readCause) {
      if (!still() || isSessionChangedError(readCause)) return
    }
    if (!still()) return
    if (!unknownFailure) {
      if (fresh) {
        const decision = decideOrderActionRecovery(
          currentAction,
          fresh,
          session.user?.id,
        )
        if (decision.outcome === "applied") {
          setNotice(decision.message)
          finishSuccess(currentAction)
          return
        }
        if (decision.outcome === "blocked") {
          dismissWithMessage(decision.message, currentAction)
          return
        }
      }
      setRecovery({
        message: message(cause),
        kind: "business",
        canSubmit: true,
        canRead: false,
        retryLabel: "",
      })
      return
    }
    if (!fresh) {
      setRecovery({
        message:
          "操作结果未确认，订单状态重新读取失败。请先重新读取订单核对，暂勿重复提交。",
        kind: "unknown",
        canSubmit: false,
        canRead: true,
        retryLabel: "",
      })
      return
    }
    const decision = decideOrderActionRecovery(
      currentAction,
      fresh,
      session.user?.id,
    )
    if (decision.outcome === "applied") {
      setNotice(
        decision.message +
          (reloadFailed ? " 订单状态刷新未完成，请重新加载核对。" : ""),
      )
      finishSuccess(currentAction)
      return
    }
    if (decision.outcome === "blocked") {
      dismissWithMessage(decision.message, currentAction)
      return
    }
    setRecovery({
      message:
        decision.message +
        (reloadFailed ? " 订单状态刷新未完成。" : "") +
        " 请保持原内容，勿换号提交。",
      kind: "unknown",
      canSubmit: true,
      canRead: false,
      retryLabel: isReplayableOrderAction(currentAction.kind)
        ? "按原请求重试"
        : "核对后重试",
    })
  }

  async function submit() {
    const currentAction = actionRef.current
    if (!currentAction || busyRef.current) return
    if (dataLoading || dataError) {
      setRecovery({
        message: "请先刷新订单并核对最新状态后再提交。",
        kind: "business",
        canSubmit: false,
        canRead: false,
        retryLabel: "",
      })
      return
    }
    if (recovery && !recovery.canSubmit) return
    const token = tokenRef.current
    const guard = guardView()
    const requestKey = currentAction.requestId
    const still = () => stillCurrent(token, guard, requestKey)
    let successNotice = ""
    busyRef.current = true
    setBusy(true)
    setRecovery(null)
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: guard,
        reload: reloadAll,
        mutate: async () => {
          successNotice = await executeProviderOrderAction({
            action: currentAction,
            needsTeam: isGrabTeamRequired(currentAction),
            recording,
            partner,
            file,
            post: api,
          })
        },
      })
      if (!still()) {
        if (aliveRef.current && tokenRef.current === token) resetActionState()
        return
      }
      if (outcome.stale) {
        resetActionState()
        return
      }
      if (outcome.error) {
        if (isSessionChangedError(outcome.error)) {
          resetActionState()
          return
        }
        await handleFailure(
          currentAction,
          outcome.error,
          Boolean(outcome.reloadError),
          still,
        )
        return
      }
      setNotice(
        outcome.reloadError
          ? `${successNotice}（订单状态刷新失败，请重新加载核对，勿重复提交。）`
          : successNotice,
      )
      finishSuccess(currentAction)
    } catch (cause) {
      if (!still()) {
        if (aliveRef.current && tokenRef.current === token) resetActionState()
        return
      }
      if (isSessionChangedError(cause)) {
        resetActionState()
        return
      }
      await handleFailure(currentAction, cause, false, still)
    } finally {
      if (aliveRef.current && tokenRef.current === token) {
        busyRef.current = false
        setBusy(false)
      }
    }
  }

  async function reverify() {
    const currentAction = actionRef.current
    if (!currentAction || busyRef.current) return
    const token = tokenRef.current
    const guard = guardView()
    const requestKey = currentAction.requestId
    const still = () => stillCurrent(token, guard, requestKey)
    busyRef.current = true
    setBusy(true)
    setRecovery((previous) =>
      previous
        ? { ...previous, message: "正在重新读取订单核对…" }
        : previous,
    )
    try {
      let fresh: Order
      try {
        fresh = await api<Order>(
          `/orders/orders/${currentAction.order.id}/`,
        )
      } catch (cause) {
        if (!still()) return
        if (isSessionChangedError(cause)) {
          resetActionState()
          return
        }
        setRecovery((previous) => ({
          message:
            "订单状态重新读取失败，请稍后重试；原请求与内容已保留。",
          kind: "unknown",
          canSubmit: previous?.canSubmit ?? false,
          canRead: true,
          retryLabel: previous?.retryLabel ?? "",
        }))
        return
      }
      if (!still()) return
      const decision = decideOrderActionRecovery(
        currentAction,
        fresh,
        session.user?.id,
      )
      if (decision.outcome === "applied") {
        setNotice(decision.message)
        finishSuccess(currentAction)
        return
      }
      if (decision.outcome === "blocked") {
        dismissWithMessage(decision.message, currentAction)
        return
      }
      setRecovery({
        message: decision.message + " 请保持原内容，勿换号提交。",
        kind: "unknown",
        canSubmit: true,
        canRead: false,
        retryLabel: isReplayableOrderAction(currentAction.kind)
          ? "按原请求重试"
          : "核对后重试",
      })
    } finally {
      if (still()) {
        busyRef.current = false
        setBusy(false)
      }
    }
  }

  function close() {
    if (busyRef.current) return
    const currentAction = actionRef.current
    if (recovery?.kind === "unknown")
      setNotice("操作结果未确认，请核对最新订单状态后再操作。")
    resetActionState()
    if (currentAction?.returnToDetail) setDetailId(currentAction.order.id)
  }

  const changeFile = (next: File | null) => {
    if (busyRef.current || inputsLocked) return
    setFile(next)
  }
  const changeRecording = (next: number | null) => {
    if (busyRef.current || inputsLocked) return
    setRecording(next)
  }
  const changePartner = (next: string) => {
    if (busyRef.current || inputsLocked) return
    setPartner(next)
  }

  return {
    action,
    file,
    setFile: changeFile,
    recording,
    setRecording: changeRecording,
    recordingBusy,
    setRecordingBusy,
    partner,
    setPartner: changePartner,
    teammates,
    teammateLoading,
    teammateError,
    busy,
    recovery,
    open,
    submit,
    reverify,
    close,
  }
}
