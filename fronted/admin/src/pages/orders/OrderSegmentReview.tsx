import { coinUnit } from "@pilot/shared"
import { useEffect, useRef, useState } from "react"
import { errorMessage, request } from "@/api/request"
import PrivateImage from "@/components/PrivateImage"
import { Status, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"

export function SegmentSettlementPlan({
  orderId,
  revision,
}: {
  orderId: number
  revision: Row
}) {
  const generation = useRef(0)
  // 订单数据重新读取后，旧的核对结果与忙碌标记都作废：把状态绑定到当次的订单数据上。
  const scope = revision
  const [state, setState] = useState<{
    scope: Row
    plan: Row | null
    busy: boolean
    feedback: string
  }>({ scope, plan: null, busy: false, feedback: "" })
  const active =
    state.scope === scope
      ? state
      : { scope, plan: null, busy: false, feedback: "" }
  const plan = active.plan
  const busy = active.busy
  const feedback = active.feedback
  const setPlan = (value: Row | null) => setState({ ...active, plan: value })
  const setBusy = (value: boolean) => setState({ ...active, busy: value })
  const setFeedback = (value: string) => setState({ ...active, feedback: value })
  useEffect(() => () => { generation.current += 1 }, [])
  async function load() {
    if (busy) return
    const current = generation.current
    setBusy(true)
    setFeedback("")
    setPlan(null)
    try {
      const data = (
        await request<Row>({ url: `/orders/${orderId}/segment-settlement-plan/` })
      ).data
      if (generation.current === current) setPlan(data)
    } catch (error) {
      if (generation.current === current) setFeedback(errorMessage(error))
    } finally {
      if (generation.current === current) setBusy(false)
    }
  }
  return (
    <div
      className="space-y-2 rounded-lg border p-3"
      data-testid="segment-settlement-plan"
    >
      <Button
        size="sm"
        variant="outline"
        disabled={busy}
        onClick={() => void load()}
      >
        {busy ? "正在核对" : plan ? "重新核对逐段收益" : "核对逐段收益"}
      </Button>
      <p className="text-xs text-muted-foreground">
        核对结果不代表已结算；资金流水、钱包和退款仍须另行核验。
      </p>
      {feedback && <p role="status">{feedback}</p>}
      {plan && (
        <div className="space-y-2 text-sm">
          {(plan.segments || []).map((item: Row) => (
            <p key={item.segment_id}>
              履约段 #{item.segment_id} · 陪玩 #{item.account_id} · 成交基数{" "}
              {amountToPilotCoin(item.basis, plan.coin_units_per_coin)} · 抽成{" "}
              {amountToPilotCoin(item.fee, plan.coin_units_per_coin)} · 预计收益{" "}
              {amountToPilotCoin(item.income, plan.coin_units_per_coin)} {coinUnit()}
            </p>
          ))}
          <p>
            预计门店留存{" "}
            {amountToPilotCoin(plan.store_income, plan.coin_units_per_coin)} ·
            推荐佣金{" "}
            {amountToPilotCoin(plan.inviter_income, plan.coin_units_per_coin)} ·
            门店承担固定抽成差额{" "}
            {amountToPilotCoin(plan.fixed_fee_shortfall, plan.coin_units_per_coin)}{" "}
            {coinUnit()}（已反映在留存中）
          </p>
          {(plan.persons || []).map((person: Row) => (
            <p key={person.account_id}>
              陪玩 #{person.account_id}：
              {person.blockers?.length
                ? person.blockers.join("；")
                : "报单和等待条件已满足"}
              {person.freeze_until
                ? ` · 报单冻结参考截止 ${formatDateTime(person.freeze_until)}`
                : ""}
            </p>
          ))}
        </div>
      )}
    </div>
  )
}

export function SegmentReportReview({
  orderId,
  segmentId,
  report,
  canAudit,
  onSaved,
}: {
  orderId: number
  segmentId: number
  report: Row
  canAudit: boolean
  onSaved: () => Promise<unknown>
}) {
  const [remark, setRemark] = useState("")
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState("")
  const labels: Record<string, string> = {
    DRAFT: "已撤回，待重新提交",
    PENDING: "待审核",
    APPROVED: "审核通过",
    REJECTED: "已驳回",
    WITHDRAWN: "已撤回",
  }
  async function review(action: "approve" | "reject") {
    if (busy || (action === "reject" && remark.trim().length < 2)) return
    setBusy(true)
    setFeedback("")
    try {
      await request({
        url: `/orders/${orderId}/segments/${segmentId}/report-review/`,
        method: "POST",
        data: { action, version: report.version, remark },
      })
      setFeedback("审核已记录，收益仍待结算。")
      try {
        await onSaved()
      } catch {
        setFeedback("审核已记录，刷新失败，请重新加载核对。")
      }
    } catch (error) {
      setFeedback(errorMessage(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div
      className="space-y-2 rounded-lg border p-3"
      data-testid={`segment-report-review-${segmentId}`}
    >
      <p>
        履约报单 · 第 {report.version} 次 ·{" "}
        <Status value={report.status} label={labels[report.status]} />
      </p>
      <p className="text-muted-foreground">审核通过不代表收益已结算。</p>
      {report.submission?.review_remark && (
        <p>审核意见：{report.submission.review_remark}</p>
      )}
      {(report.history || []).map((item: Row) => (
        <details key={item.version} open={item.version === report.version}>
          <summary>
            第 {item.version} 次提交 ·{" "}
            <Status value={item.status} label={labels[item.status]} /> ·{" "}
            {formatDateTime(item.submitted_at)}
          </summary>
          {item.review_remark && <p>审核意见：{item.review_remark}</p>}
          <div className="flex flex-wrap gap-3 py-2">
            {item.entry_image_url && (
              <PrivateImage
                label="查看提交时入队截图"
                urls={[item.entry_image_url]}
              />
            )}
            {item.completion_image_url && (
              <PrivateImage
                label="查看提交时结单截图"
                urls={[item.completion_image_url]}
              />
            )}
            {(item.result_images || []).map((image: Row) => (
              <PrivateImage
                key={image.id}
                label="查看提交时战绩截图"
                urls={[image.url]}
              />
            ))}
          </div>
        </details>
      ))}
      {canAudit && report.status === "PENDING" && (
        <div className="space-y-2">
          <Textarea
            aria-label="本次报单审核意见"
            placeholder="例如 信息有误，请重新提交…"
            value={remark}
            onChange={(event) => setRemark(event.target.value)}
            maxLength={500}
          />
          <div className="flex gap-2">
            <Button
              size="sm"
              disabled={busy}
              onClick={() => void review("approve")}
            >
              审核通过
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={busy || remark.trim().length < 2}
              onClick={() => void review("reject")}
            >
              驳回报单
            </Button>
          </div>
        </div>
      )}
      {feedback && <p role="status">{feedback}</p>}
    </div>
  )
}
