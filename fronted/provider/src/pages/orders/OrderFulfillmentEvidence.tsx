import { mutateAndReload } from "@pilot/shared"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import { PrivateImage, UploadField } from "@/components/provider-ui"
import {
  api,
  date,
  message,
  requestId,
  uncertain,
  useViewGuard,
} from "@/lib/provider"
import { SEGMENT_REPORT_STATUS } from "./order-helpers"
import type { ParticipationSegment, SegmentReport } from "./order-types"

function SegmentCompletionUpload({
  orderId,
  segmentId,
  onSaved,
}: {
  orderId: number
  segmentId: number
  onSaved: () => Promise<unknown>
}) {
  const [file, setFile] = useState<File | null>(null)
  const [requestKey, setRequestKey] = useState("")
  const [inputVersion, setInputVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const guardView = useViewGuard()

  async function save() {
    if (!file || !requestKey || busy) return
    const isCurrent = guardView()
    setBusy(true)
    setNotice("")
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent,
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
      if (outcome.stale) return
      if (outcome.error) throw outcome.error
      setFile(null)
      setRequestKey("")
      setInputVersion((version) => version + 1)
      setNotice(
        outcome.reloadError
          ? "截图已保存，订单刷新失败，请重新加载核对。"
          : "本次履约截图已保存。",
      )
    } catch (cause) {
      if (isCurrent()) {
        setNotice(
          uncertain(cause)
            ? "保存结果待核对，可用同一图片重试或刷新订单。"
            : message(cause),
        )
      }
    } finally {
      if (isCurrent()) setBusy(false)
    }
  }

  return (
    <div className="space-y-2">
      <UploadField
        key={inputVersion}
        aria-label="选择本次履约结单截图"
        accept="image/*"
        disabled={busy}
        onChange={(event) => {
          setFile(event.target.files?.[0] || null)
          setRequestKey(requestId("segment-evidence"))
          setNotice("")
        }}
      />
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={!file || busy}
        onClick={() => void save()}
      >
        {busy ? "正在保存" : "保存本次结单截图"}
      </Button>
      {notice && (
        <p role="status" className="text-muted-foreground">
          {notice}
        </p>
      )}
    </div>
  )
}

function SegmentReportPanel({
  orderId,
  segmentId,
  report,
  onSaved,
}: {
  orderId: number
  segmentId: number
  report?: SegmentReport | null
  onSaved: () => Promise<unknown>
}) {
  const [file, setFile] = useState<File | null>(null)
  const [inputVersion, setInputVersion] = useState(0)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [keys, setKeys] = useState<Record<string, string>>({})
  const guardView = useViewGuard()

  async function perform(action: string, imageId?: number) {
    if (busy || (action === "upload" && !file)) return
    const identity = `${action}:${imageId || ""}:${report?.version ?? 0}`
    const key = keys[identity] || requestId("segment-report")
    setKeys((previous) => ({ ...previous, [identity]: key }))
    const isCurrent = guardView()
    setBusy(true)
    setNotice("")
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent,
        reload: onSaved,
        mutate: () => {
          const form = new FormData()
          form.append("segment_id", String(segmentId))
          form.append("action", action)
          form.append("client_request_id", key)
          if (action === "submit" || action === "withdraw") {
            form.append("version", String(report?.version ?? 0))
          }
          if (imageId) form.append("image_id", String(imageId))
          if (action === "upload" && file) form.append("image", file)
          return api(`/orders/orders/${orderId}/segment-report/`, {
            method: "POST",
            data: form,
          })
        },
      })
      if (outcome.stale) return
      if (outcome.error) throw outcome.error
      setKeys((previous) => {
        const next = { ...previous }
        delete next[identity]
        return next
      })
      if (action === "upload") {
        setFile(null)
        setInputVersion((value) => value + 1)
      }
      setNotice(
        outcome.reloadError
          ? "操作已保存，刷新失败，请重新加载核对。"
          : "本次履约报单已更新。",
      )
    } catch (cause) {
      if (isCurrent()) {
        setNotice(
          uncertain(cause)
            ? "操作结果待核对，可使用原内容重试或刷新订单。"
            : message(cause),
        )
      }
    } finally {
      if (isCurrent()) setBusy(false)
    }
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
          disabled={busy}
          onClick={() => void perform("open")}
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
                disabled={busy}
                onClick={() => void perform("delete", image.id)}
              >
                删除战绩截图
              </Button>
            </div>
          ))}
          <UploadField
            key={inputVersion}
            aria-label="选择本次战绩截图"
            accept="image/*"
            disabled={busy}
            onChange={(event) => {
              setFile(event.target.files?.[0] || null)
              setKeys({})
              setNotice("")
            }}
          />
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={!file || busy}
              onClick={() => void perform("upload")}
            >
              上传本次战绩截图
            </Button>
            <Button
              size="sm"
              disabled={busy || report.draft_images.length === 0}
              onClick={() => void perform("submit")}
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
          disabled={busy}
          onClick={() => void perform("withdraw")}
        >
          撤回本次报单
        </Button>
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
      {notice && <p role="status">{notice}</p>}
    </div>
  )
}

export function OrderParticipationSegmentsSection({
  orderId,
  segments,
  onSaved,
}: {
  orderId: number
  segments: ParticipationSegment[]
  onSaved: () => Promise<unknown>
}) {
  return (
    <section className="space-y-3">
      <h3 className="text-sm font-semibold">我的履约记录</h3>
      <p className="text-xs text-muted-foreground">
        截图按每次履约保存，报单仍需提交审核。
      </p>
      {segments.map((segment, index) => (
        <article
          key={segment.id}
          id={`hourly-report-${orderId}-${segment.id}`}
          tabIndex={segment.segment_report_available ? -1 : undefined}
          className="space-y-2 rounded-[8px] border p-3 text-xs focus-visible:outline-2 focus-visible:outline-ring"
        >
          <p className="font-medium">第 {index + 1} 次履约</p>
          <p className="text-muted-foreground">
            接入 {date(segment.accepted_at)}
            {segment.started_at
              ? ` · 入队 ${date(segment.started_at)}`
              : " · 尚未入队"}
            {segment.released_at ? ` · 转出 ${date(segment.released_at)}` : ""}
          </p>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <p>入队截图</p>
              {segment.entry_image_url ? (
                <PrivateImage
                  src={segment.entry_image_url}
                  alt={`第 ${index + 1} 次履约入队截图`}
                />
              ) : (
                <p className="text-muted-foreground">暂无记录</p>
              )}
            </div>
            <div className="space-y-1">
              <p>结单截图</p>
              {segment.completion_image_url ? (
                <PrivateImage
                  src={segment.completion_image_url}
                  alt={`第 ${index + 1} 次履约结单截图`}
                />
              ) : (
                <p className="text-muted-foreground">暂无记录</p>
              )}
            </div>
          </div>
          {segment.can_upload_completion && (
            <SegmentCompletionUpload
              orderId={orderId}
              segmentId={segment.id}
              onSaved={onSaved}
            />
          )}
          {segment.segment_report_available && (
            <SegmentReportPanel
              orderId={orderId}
              segmentId={segment.id}
              report={segment.segment_report}
              onSaved={onSaved}
            />
          )}
        </article>
      ))}
    </section>
  )
}
