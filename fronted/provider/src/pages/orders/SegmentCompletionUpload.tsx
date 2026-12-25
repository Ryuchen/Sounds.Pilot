import { mutateAndReload } from "@pilot/shared"
import { useRef, useState } from "react"
import { Button } from "@pilot/shared/ui/button"
import { UploadField } from "@/components/provider-ui"
import { api, message, requestId, uncertain, useViewGuard } from "@/lib/provider"
import {
  decideSegmentCompletionRecovery,
  isSessionChangedError,
} from "./order-action-recovery"
import type {
  Order,
  OrderActionRecovery,
  ParticipationSegment,
} from "./order-types"

export function SegmentCompletionUpload({
  orderId,
  segment,
  onSaved,
}: {
  orderId: number
  segment: ParticipationSegment
  onSaved: () => Promise<unknown>
}) {
  const [file, setFile] = useState<File | null>(null)
  const [requestKey, setRequestKey] = useState("")
  const [inputVersion, setInputVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [noticeError, setNoticeError] = useState(false)
  const [recovery, setRecovery] = useState<OrderActionRecovery | null>(
    null,
  )
  const [staleMarker, setStaleMarker] = useState<string | null>(null)
  const [pendingOriginalUrl, setPendingOriginalUrl] = useState<string | null>(
    null,
  )
  const [pendingOriginalVersion, setPendingOriginalVersion] = useState<{
    value: string | undefined
  } | null>(null)
  const guardView = useViewGuard()
  const runningRef = useRef(false)
  const tokenRef = useRef(0)
  const segmentId = segment.id
  const signature = segment.completion_image_url || ""
  const stale = staleMarker !== null && staleMarker === signature
  const locked =
    recovery !== null && (recovery.kind === "unknown" || !recovery.canSubmit)
  const actionDisabled =
    !file ||
    !requestKey ||
    busy ||
    stale ||
    (recovery !== null && !recovery.canSubmit)

  async function handleFailure(
    cause: unknown,
    reloadFailed: boolean,
    active: () => boolean,
    originalUrl: string,
    originalVersion: string | undefined,
  ) {
    if (!uncertain(cause)) {
      setNotice(message(cause))
      setNoticeError(true)
      return
    }
    let freshSegment: ParticipationSegment | undefined
    try {
      const fresh = await api<Order>(`/orders/orders/${orderId}/`)
      if (!active()) return
      freshSegment = (fresh.my_participation_segments || []).find(
        (row) => row.id === segmentId,
      )
    } catch (readCause) {
      if (!active() || isSessionChangedError(readCause)) return
      setRecovery({
        message:
          "保存结果未确认，订单状态重新读取失败。请先重新读取订单核对，暂勿重复提交。",
        kind: "unknown",
        canSubmit: false,
        canRead: true,
        retryLabel: "",
      })
      return
    }
    if (!active()) return
    const decision = decideSegmentCompletionRecovery(
      originalVersion,
      freshSegment,
    )
    if (decision.outcome === "applied") {
      setFile(null)
      setRequestKey("")
      setInputVersion((value) => value + 1)
      setNotice(
        decision.message +
          (reloadFailed ? " 订单详情刷新未完成，请重新加载核对。" : ""),
      )
      setNoticeError(false)
      setPendingOriginalUrl(null)
      setPendingOriginalVersion(null)
      setRecovery(null)
      setStaleMarker(reloadFailed ? originalUrl : null)
      return
    }
    if (decision.outcome === "blocked") {
      setRecovery({
        message: decision.message,
        kind: "business",
        canSubmit: false,
        canRead: false,
        retryLabel: "",
      })
      return
    }
    setRecovery({
      message:
        decision.message +
        (reloadFailed ? " 订单详情刷新未完成。" : "") +
        " 请保持原图片，勿换号提交。",
      kind: "unknown",
      canSubmit: true,
      canRead: false,
      retryLabel: "按原请求重试",
    })
  }

  async function save() {
    if (!file || !requestKey || runningRef.current) return
    if (recovery && !recovery.canSubmit) return
    const current = guardView()
    const token = ++tokenRef.current
    const active = () => current() && tokenRef.current === token
    const originalUrl = pendingOriginalUrl ?? signature
    if (pendingOriginalUrl === null) setPendingOriginalUrl(signature)
    const originalVersion = pendingOriginalVersion
      ? pendingOriginalVersion.value
      : segment.completion_image_version
    if (pendingOriginalVersion === null)
      setPendingOriginalVersion({ value: segment.completion_image_version })
    runningRef.current = true
    setBusy(true)
    setNotice("")
    setNoticeError(false)
    setRecovery(null)
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: current,
        reload: onSaved,
        mutate: () => {
          const form = new FormData()
          form.append("segment_id", String(segmentId))
          form.append("completion_image", file)
          form.append("client_request_id", requestKey)
          return api(`/orders/orders/${orderId}/participation-evidence/`, {
            method: "POST",
            data: form,
          })
        },
      })
      if (outcome.stale || !active()) return
      if (outcome.error) {
        if (isSessionChangedError(outcome.error)) return
        await handleFailure(
          outcome.error,
          Boolean(outcome.reloadError),
          active,
          originalUrl,
          originalVersion,
        )
        return
      }
      setFile(null)
      setRequestKey("")
      setInputVersion((value) => value + 1)
      setPendingOriginalUrl(null)
      setPendingOriginalVersion(null)
      setRecovery(null)
      if (outcome.reloadError) {
        setStaleMarker(originalUrl)
        setNotice("截图已保存，订单刷新失败，请重新加载核对，勿重复提交。")
      } else {
        setStaleMarker(null)
        setNotice("本次履约截图已保存。")
      }
      setNoticeError(false)
    } catch (cause) {
      if (!active() || isSessionChangedError(cause)) return
      await handleFailure(cause, false, active, originalUrl, originalVersion)
    } finally {
      runningRef.current = false
      if (active()) setBusy(false)
    }
  }

  async function reverify() {
    if (runningRef.current) return
    const current = guardView()
    const token = ++tokenRef.current
    const active = () => current() && tokenRef.current === token
    const originalUrl = pendingOriginalUrl ?? signature
    const originalVersion = pendingOriginalVersion
      ? pendingOriginalVersion.value
      : segment.completion_image_version
    runningRef.current = true
    setBusy(true)
    setRecovery((previous) =>
      previous
        ? { ...previous, message: "正在重新读取订单核对…" }
        : previous,
    )
    try {
      let fresh: Order
      try {
        fresh = await api<Order>(`/orders/orders/${orderId}/`)
      } catch (cause) {
        if (!active() || isSessionChangedError(cause)) return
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
      if (!active()) return
      const freshSegment = (fresh.my_participation_segments || []).find(
        (row) => row.id === segmentId,
      )
      const decision = decideSegmentCompletionRecovery(
        originalVersion,
        freshSegment,
      )
      if (decision.outcome === "applied") {
        setFile(null)
        setRequestKey("")
        setInputVersion((value) => value + 1)
        setStaleMarker(originalUrl)
        setPendingOriginalUrl(null)
        setPendingOriginalVersion(null)
        setRecovery(null)
        setNotice(decision.message)
        setNoticeError(false)
        return
      }
      if (decision.outcome === "blocked") {
        setRecovery({
          message: decision.message,
          kind: "business",
          canSubmit: false,
          canRead: false,
          retryLabel: "",
        })
        return
      }
      setRecovery({
        message: decision.message + " 请保持原图片，勿换号提交。",
        kind: "unknown",
        canSubmit: true,
        canRead: false,
        retryLabel: "按原请求重试",
      })
    } finally {
      runningRef.current = false
      if (active()) setBusy(false)
    }
  }

  return (
    <div className="space-y-2">
      <UploadField
        key={inputVersion}
        aria-label="选择本次履约结单截图"
        accept="image/*"
        disabled={busy || stale || locked}
        onChange={(event) => {
          if (busy || stale || locked) return
          setFile(event.target.files?.[0] || null)
          setRequestKey(requestId("segment-evidence"))
          setNotice("")
          setNoticeError(false)
          setRecovery(null)
          setStaleMarker(null)
          setPendingOriginalUrl(null)
          setPendingOriginalVersion(null)
        }}
      />
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={actionDisabled}
          onClick={() => void save()}
        >
          {busy
            ? "正在保存"
            : recovery?.kind === "unknown" && recovery.retryLabel
              ? recovery.retryLabel
              : "保存本次结单截图"}
        </Button>
        {recovery?.canRead && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => void reverify()}
          >
            重新读取订单
          </Button>
        )}
      </div>
      {recovery ? (
        <p role="alert" className="text-destructive">
          {recovery.message}
        </p>
      ) : (
        notice && (
          <p
            role={noticeError ? "alert" : "status"}
            className={
              noticeError ? "text-destructive" : "text-muted-foreground"
            }
          >
            {notice}
          </p>
        )
      )}
    </div>
  )
}
