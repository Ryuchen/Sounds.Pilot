import { PrivateImage } from "@/components/provider-ui"
import { date } from "@/lib/provider"
import { SegmentCompletionUpload } from "./SegmentCompletionUpload"
import { SegmentReportPanel } from "./SegmentReportPanel"
import type { ParticipationSegment } from "./order-types"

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
              segment={segment}
              onSaved={onSaved}
            />
          )}
          {segment.segment_report_available && (
            <SegmentReportPanel
              orderId={orderId}
              segment={segment}
              report={segment.segment_report}
              onSaved={onSaved}
            />
          )}
        </article>
      ))}
    </section>
  )
}
