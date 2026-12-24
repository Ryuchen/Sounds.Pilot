import { mutateAndReload } from "@pilot/shared"
import { useRef, useState } from "react"
import { Button } from "@pilot/shared/ui/button"
import { PrivateImage, UploadField } from "@/components/provider-ui"
import { api, date, message, requestId, uncertain, useViewGuard } from "@/lib/provider"
import {
  decideSegmentReportRecovery,
  isSessionChangedError,
  type SegmentReportAction,
} from "./order-action-recovery"
import { SEGMENT_REPORT_STATUS } from "./order-helpers"
import type {
  Order,
  OrderActionRecovery,
  ParticipationSegment,
  SegmentReport,
} from "./order-types"

type ReportRequest = {
  action: SegmentReportAction
  imageId?: number
  identity: string
  key: string
  version: number
  file: File | null
  baseReport: SegmentReport | null
}

function reportSignature(report: SegmentReport | null | undefined): string {
  return `${report?.status || ""}:${report?.version ?? 0}:${(report?.draft_images || []).map((row) => row.id).join(",")}`
}

export function SegmentReportPanel({
  orderId,
  segment,
  report,
  onSaved,
}: {
  orderId: number
  segment: ParticipationSegment
  report?: SegmentReport | null
  onSaved: () => Promise<unknown>
}) {
  const segmentId = segment.id
  const [file, setFile] = useState<File | null>(null)
  const [inputVersion, setInputVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [noticeError, setNoticeError] = useState(false)
  const [keys, setKeys] = useState<Record<string, string>>({})
  const [recovery, setRecovery] = useState<OrderActionRecovery | null>(
    null,
  )
  const [retryRequest, setRetryRequest] = useState<ReportRequest | null>(
    null,
  )
  const [staleMarker, setStaleMarker] = useState<string | null>(null)
  const guardView = useViewGuard()
  const runningRef = useRef(false)
  const tokenRef = useRef(0)
  const signature = reportSignature(report)
  const stale = staleMarker !== null && staleMarker === signature
  const locked = recovery !== null
  const controlsDisabled = busy || stale || locked

  async function handleUncertain(
    request: ReportRequest,
    reloadFailed: boolean,
    active: () => boolean,
  ) {
    let freshSegment: ParticipationSegment | undefined
    try {
      const fresh = await api<Order>(`/orders/orders/${orderId}/`)
      if (!active()) return
      freshSegment = (fresh.my_participation_segments || []).find(
        (row) => row.id === segmentId,
      )
    } catch (readCause) {
      if (!active() || isSessionChangedError(readCause)) return
      setRetryRequest(request)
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
    if (!active()) return
    const decision = decideSegmentReportRecovery(
      request.action,
      request.imageId,
      request.baseReport,
      freshSegment,
    )
    const removeKey = () =>
      setKeys((previous) => {
        const next = { ...previous }
        delete next[request.identity]
        return next
      })
    if (decision.outcome === "applied") {
      removeKey()
      if (request.action === "upload") {
        setFile(null)
        setInputVersion((value) => value + 1)
      }
      setNotice(
        decision.message +
          (reloadFailed ? " 订单详情刷新未完成，请重新加载核对。" : ""),
      )
      setNoticeError(false)
      setRecovery(null)
      setRetryRequest(null)
      setStaleMarker(
        reloadFailed ? reportSignature(request.baseReport) : null,
      )
      return
    }
    if (decision.outcome === "blocked") {
      removeKey()
      setRecovery({
        message: decision.message,
        kind: "business",
        canSubmit: false,
        canRead: false,
        retryLabel: "",
      })
      setRetryRequest(null)
      return
    }
    setRetryRequest(request)
    setRecovery({
      message:
        decision.message +
        (reloadFailed ? " 订单详情刷新未完成。" : "") +
        " 请保持原内容，勿换号提交。",
      kind: "unknown",
      canSubmit: true,
      canRead: false,
      retryLabel: "按原请求重试",
    })
  }

  async function run(request: ReportRequest) {
    if (runningRef.current) return
    const current = guardView()
    const token = ++tokenRef.current
    const active = () => current() && tokenRef.current === token
    runningRef.current = true
    setBusy(true)
    setNotice("")
    setNoticeError(false)
    setRecovery(null)
    setRetryRequest(null)
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: current,
        reload: onSaved,
        mutate: () => {
          const form = new FormData()
          form.append("segment_id", String(segmentId))
          form.append("action", request.action)
          form.append("client_request_id", request.key)
          if (request.action === "submit" || request.action === "withdraw")
            form.append("version", String(request.version))
          if (request.imageId)
            form.append("image_id", String(request.imageId))
          if (request.action === "upload" && request.file)
            form.append("image", request.file)
          return api(`/orders/orders/${orderId}/segment-report/`, {
            method: "POST",
            data: form,
          })
        },
      })
      if (outcome.stale || !active()) return
      if (outcome.error) {
        if (isSessionChangedError(outcome.error)) return
        if (!uncertain(outcome.error)) {
          setNotice(message(outcome.error))
          setNoticeError(true)
          return
        }
        await handleUncertain(
          request,
          Boolean(outcome.reloadError),
          active,
        )
        return
      }
      setKeys((previous) => {
        const next = { ...previous }
        delete next[request.identity]
        return next
      })
      if (request.action === "upload") {
        setFile(null)
        setInputVersion((value) => value + 1)
      }
      setRetryRequest(null)
      if (outcome.reloadError) {
        setStaleMarker(reportSignature(request.baseReport))
        setNotice("操作已保存，刷新失败，请重新加载核对，勿重复提交。")
      } else {
        setStaleMarker(null)
        setNotice("本次履约报单已更新。")
      }
      setNoticeError(false)
    } catch (cause) {
      if (!active() || isSessionChangedError(cause)) return
      if (!uncertain(cause)) {
        setNotice(message(cause))
        setNoticeError(true)
        return
      }
      await handleUncertain(request, false, active)
    } finally {
      runningRef.current = false
      if (active()) setBusy(false)
    }
  }

  async function reverify() {
    const request = retryRequest
    if (!request || runningRef.current) return
    const current = guardView()
    const token = ++tokenRef.current
    const active = () => current() && tokenRef.current === token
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
      const decision = decideSegmentReportRecovery(
        request.action,
        request.imageId,
        request.baseReport,
        freshSegment,
      )
      if (decision.outcome === "applied") {
        setKeys((previous) => {
          const next = { ...previous }
          delete next[request.identity]
          return next
        })
        if (request.action === "upload") {
          setFile(null)
          setInputVersion((value) => value + 1)
        }
        setStaleMarker(reportSignature(request.baseReport))
        setNotice(decision.message)
        setNoticeError(false)
        setRecovery(null)
        setRetryRequest(null)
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
        setRetryRequest(null)
        return
      }
      setRecovery({
        message: decision.message + " 请保持原内容，勿换号提交。",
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

  function perform(action: SegmentReportAction, imageId?: number) {
    if (runningRef.current || controlsDisabled) return
    if (action === "upload" && !file) return
    const version = report?.version ?? 0
    const identity = `${action}:${imageId || ""}:${version}`
    const key = keys[identity] || requestId("segment-report")
    setKeys((previous) => ({ ...previous, [identity]: key }))
    void run({
      action,
      imageId,
      identity,
      key,
      version,
      file: action === "upload" ? file : null,
      baseReport: report ?? null,
    })
  }

  const editable = report && ["DRAFT", "REJECTED"].includes(report.status)
  return (
    <div
      className="space-y-2 rounded-lg border p-3"
      data-testid={`segment-report-${segmentId}`}
    >
      <p className="font-medium">
        本次履约报单 ·{" "}
        {report
          ? SEGMENT_REPORT_STATUS[report.status] || report.status
          : "未创建"}
      </p>
      <p className="text-muted-foreground">审核通过不代表收益已结算。</p>
      {!report && (
        <Button
          size="sm"
          variant="outline"
          disabled={controlsDisabled}
          onClick={() => perform("open")}
        >
          创建本次履约报单
        </Button>
      )}
      {report?.submission?.review_remark && (
        <p>审核意见：{report.submission.review_remark}</p>
      )}
      {report?.submission?.freeze_until && (
        <p>
          本人的报单冻结参考截止：{date(report.submission.freeze_until)}
          ；仍需满足审核和售后条件。
        </p>
      )}
      {editable && (
        <>
          <p>本次战绩截图</p>
          {report.draft_images.map((image) => (
            <div key={image.id} className="space-y-1">
              <PrivateImage src={image.url} alt="本次战绩截图" />
              <Button
                size="sm"
                variant="outline"
                disabled={controlsDisabled}
                onClick={() => perform("delete", image.id)}
              >
                删除战绩截图
              </Button>
            </div>
          ))}
          <UploadField
            key={inputVersion}
            aria-label="选择本次战绩截图"
            accept="image/*"
            disabled={controlsDisabled}
            onChange={(event) => {
              if (controlsDisabled) return
              setFile(event.target.files?.[0] || null)
              setKeys({})
              setNotice("")
              setNoticeError(false)
              setRecovery(null)
              setRetryRequest(null)
              setStaleMarker(null)
            }}
          />
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={!file || controlsDisabled}
              onClick={() => perform("upload")}
            >
              上传本次战绩截图
            </Button>
            <Button
              size="sm"
              disabled={
                controlsDisabled || report.draft_images.length === 0
              }
              onClick={() => perform("submit")}
            >
              提交本次履约报单
            </Button>
          </div>
        </>
      )}
      {report?.status === "PENDING" && (
        <Button
          size="sm"
          variant="outline"
          disabled={controlsDisabled}
          onClick={() => perform("withdraw")}
        >
          撤回本次报单
        </Button>
      )}
      {recovery && (
        <div className="space-y-2">
          <p role="alert" className="text-destructive">
            {recovery.message}
          </p>
          <div className="flex flex-wrap gap-2">
            {recovery.canSubmit && retryRequest && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => void run(retryRequest)}
              >
                {recovery.retryLabel || "按原请求重试"}
              </Button>
            )}
            {recovery.canRead && (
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
        </div>
      )}
      {notice && (
        <p
          role={noticeError ? "alert" : "status"}
          className={
            noticeError ? "text-destructive" : "text-muted-foreground"
          }
        >
          {notice}
        </p>
      )}
      {!!report?.history.length && (
        <details>
          <summary>查看提交历史</summary>
          {report.history.map((item) => (
            <div key={item.version} className="space-y-1 border-t py-2">
              <p>
                第 {item.version} 次 ·{" "}
                {SEGMENT_REPORT_STATUS[item.status] || item.status} ·{" "}
                {date(item.submitted_at)}
              </p>
              {item.review_remark && <p>审核意见：{item.review_remark}</p>}
              {item.entry_image_url && (
                <PrivateImage src={item.entry_image_url} alt="提交时入队截图" />
              )}
              {item.completion_image_url && (
                <PrivateImage
                  src={item.completion_image_url}
                  alt="提交时结单截图"
                />
              )}
              {item.result_images.map((image) => (
                <PrivateImage
                  key={image.id}
                  src={image.url}
                  alt="提交时战绩截图"
                />
              ))}
            </div>
          ))}
        </details>
      )}
    </div>
  )
}
