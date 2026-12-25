import { coinUnit } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { Label } from "@pilot/shared/ui"
import { request } from "@/api/request"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { PendingResult } from "@/components/PayrollFields"
import PrivateImage from "@/components/PrivateImage"
import {
  Details,
  Feedback,
  FormSection,
  MutationDialog,
  Status,
  useLoad,
  type Row,
} from "@/components/business"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Textarea } from "@/components/ui/textarea"
import { reportPayoutDisplay, reportSettlementLabel } from "@/lib/reports"
import { isReviewOutcomeUnknown } from "@/lib/review-outcome"
import { displayCoin } from "./FinancialShared"

export function ReportSettlement({
  row,
  inline = false,
}: {
  row: Row
  inline?: boolean
}) {
  const label = reportSettlementLabel(row)
  const tone = label.includes("退款") ? "muted" : label.startsWith("已") ? "success" : "warning"
  if (inline) {
    return (
      <small className="fin-reports-settlement" data-tone={tone}>
        {label}
      </small>
    )
  }
  return <Status label={label} tone={tone} />
}

export function ReportDetailDialog({
  detail,
  onClose,
}: {
  detail: number | null
  onClose: () => void
}) {
  const current = useLoad(
    async () =>
      detail ? (await request<Row>({ url: `/reports/${detail}/` })).data : null,
    [detail],
  )
  return (
    <Dialog
      open={!!detail}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="fin-dialog max-h-[94dvh] overflow-y-auto sm:max-w-[1120px]">
        <DialogHeader>
          <DialogTitle>报单凭证 #{detail}</DialogTitle>
          <DialogDescription>
            核对归属、入队、结单与战绩截图。
          </DialogDescription>
        </DialogHeader>
        <Feedback
          variant={current.data ? "inline" : "panel"}
          message={current.error}
          retry={current.reload}
        />
        {current.loading ? (
          <AdminPageSkeleton page="report-detail" />
        ) : (
          current.data && (
            <div className="space-y-4">
              <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.4fr)_340px]">
                <FormSection title="报单与归属">
                  <Details
                    data={{
                      ...current.data,
                      order_no:
                        current.data.order_entity_no ||
                        current.data.order_no ||
                        "独立报单",
                    }}
                    fields={[
                      ["provider_name", "陪玩"],
                      ["provider_no", "陪玩编号"],
                      ["provider_username", "账号"],
                      ["order_no", "关联订单"],
                      ["game_name", "服务"],
                      ["description", "报单说明"],
                      ["remark", "备注"],
                      ["audit_remark", "审核意见"],
                      ["auditor_name", "审核人"],
                      ["audited_at", "审核时间"],
                    ]}
                  />
                </FormSection>
                <FormSection
                  title="分账与结算快照"
                  className="bg-muted/15"
                >
                  <Feedback
                    message={
                      current.data.order_approval_block_reason ||
                      current.data.settlement_review_reason ||
                      (current.data.platform_funding_insufficient
                        ? "平台资金不足，核定报酬等待补款。"
                        : "")
                    }
                  />

                  <p className="text-sm text-muted-foreground">
                    抽成来源：
                    {current.data.commission_source_label ||
                      "以订单分账快照为准"}
                    。退款后的净收益请核对钱包流水。
                  </p>
                  <p className="rounded-lg border bg-muted/30 p-3 text-sm">
                    {reportPayoutDisplay(current.data)} ·{" "}
                    {current.data.status === "APPROVED" ? (
                      <ReportSettlement row={current.data} />
                    ) : (
                      <Status value={current.data.status} label={current.data.status_display} />
                    )}
                  </p>
                </FormSection>
              </div>
              <section className="grid gap-4 xl:grid-cols-3">
                <FormSection title="入队截图">
                  <PrivateImage
                    label="入队截图"
                    urls={[current.data.entry_image_url]}
                  />
                </FormSection>
                <FormSection title="结单截图">
                  <PrivateImage
                    label="结单截图"
                    urls={[current.data.completion_image_url]}
                  />
                </FormSection>
                <FormSection title="战绩截图">
                  <PrivateImage
                    label="战绩截图"
                    urls={current.data.result_image_urls || []}
                  />
                </FormSection>
              </section>
              {current.data.proof_image_url && (
                <FormSection title="历史履约凭证">
                  <PrivateImage
                    label="历史履约凭证"
                    urls={[current.data.proof_image_url]}
                  />
                </FormSection>
              )}
            </div>
          )
        )}
      </DialogContent>
    </Dialog>
  )
}

export function ReportActionDialog({
  action,
  onClose,
  onReload,
}: {
  action: { kind: "approve" | "reject"; row: Row }
  onClose: () => void
  onReload: () => Promise<unknown>
}) {
  const [remark, setRemark] = useState("")
  const [unknown, setUnknown] = useState(false)
  return (
    <MutationDialog
      contentClassName="fin-dialog sm:max-w-2xl"
      title={action.kind === "approve" ? "通过报单审核" : "驳回报单"}
      submitVariant={action.kind === "reject" ? "destructive" : "default"}
      description={`报单 #${action.row.id} · ${action.row.provider_name} · ${action.row.provider_no} · ${action.row.order_entity_no || action.row.order_no || "独立报单"}。`}
      onClose={onClose}
      submitText={action.kind === "approve" ? "确认通过" : "确认驳回"}
      disabled={unknown || (action.kind === "reject" && !remark.trim())}
      onSubmit={async () => {
        const latest = (
          await request<Row>({ url: `/reports/${action.row.id}/` })
        ).data
        if (
          latest.status !== "PENDING" ||
          (action.kind === "approve" && latest.order_approval_block_reason)
        )
          throw new Error(
            latest.order_approval_block_reason ||
              "报单状态已变化，请刷新核对。",
          )
        try {
          await request({
            url: `/reports/${latest.id}/${action.kind}/`,
            method: "POST",
            data:
              action.kind === "reject"
                ? { audit_remark: remark.trim() }
                : undefined,
          })
          toast.success(
            action.kind === "approve" ? "审核已通过" : "报单已驳回",
          )
          void onReload()
        } catch (cause: unknown) {
          setUnknown(isReviewOutcomeUnknown(cause))
          throw cause
        }
      }}
    >
      <p className="rounded-lg border bg-muted/40 p-4 text-sm leading-6">
        {action.row.order
          ? action.row.precise_income
            ? "请确认该陪玩的入队、结单和战绩截图完整有效。报单通过且本人结算条件满足后，系统按原分账快照入账。"
            : "请确认该陪玩的入队、结单和战绩截图完整有效。全体报单通过、售后窗口结束且无未结客诉后，系统按订单分账快照结算。"
          : `核定收益 ${displayCoin(action.row.expected_income ?? action.row.payout_amount, action.row.coin_units_per_coin)} ${coinUnit()}，实际入账以结算记录为准。`}
      </p>
      {action.kind === "reject" && (
        <div className="space-y-2">
          <Label htmlFor="report-remark">驳回原因</Label>
          <Textarea
            id="report-remark"
            value={remark}
            onChange={(event) => setRemark(event.target.value)}
            maxLength={255}
            required
          />
        </div>
      )}
      {unknown && (
        <PendingResult>请返回列表刷新并核对报单状态后继续。</PendingResult>
      )}
    </MutationDialog>
  )
}
