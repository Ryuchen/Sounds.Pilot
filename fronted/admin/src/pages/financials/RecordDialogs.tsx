import { coinUnit } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { PendingResult } from "@/components/PayrollFields"
import { Details, Feedback, MutationDialog, useLoad, type Row } from "@/components/business"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { transactionTypeLabel } from "@/lib/dict"
import { amountToPilotCoin } from "@/lib/format"
import { hasMoneyAmount } from "@/lib/payroll"
import { displayCoin } from "./FinancialShared"

export function DisposeDetailDialog({
  disposeDetail,
  onClose,
}: {
  disposeDetail: Row | null
  onClose: () => void
}) {
  return (
    <Dialog
      open={!!disposeDetail}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent className="fin-dialog sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>奖惩记录 #{disposeDetail?.id}</DialogTitle>
          <DialogDescription>已发生记账的只读审计快照。</DialogDescription>
        </DialogHeader>
        {disposeDetail && (
          <div className="space-y-4">
            <div className="fin-money-summary">
              <p>{disposeDetail.nickname || disposeDetail.username}</p>
              <strong
                className={
                  disposeDetail.dispose_type === "REWARD"
                    ? "text-success"
                    : "text-destructive"
                }
              >
                {disposeDetail.dispose_type === "REWARD" ? "+" : ""}
                {displayCoin(
                  disposeDetail.dispose_type === "PENALTY" &&
                    hasMoneyAmount(disposeDetail.amount)
                    ? -Number(disposeDetail.amount)
                    : disposeDetail.amount,
                  disposeDetail.coin_units_per_coin,
                )}{" "}
                {coinUnit()}
              </strong>
            </div>
            <Details
              data={disposeDetail}
              fields={[
                ["username", "陪玩账号"],
                ["dispose_type_display", "奖惩类型"],
                ["reason", "奖惩原因"],
                ["operator_name", "操作人"],
                ["created_at", "记账时间"],
              ]}
            />
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}

export function GiftDecisionDialog({
  giftDecision,
  onClose,
  onReload,
}: {
  giftDecision: { row: Row; decision: "APPROVED" | "REJECTED" }
  onClose: () => void
  onReload: () => Promise<unknown>
}) {
  const [unknown, setUnknown] = useState(false)
  return (
    <MutationDialog
      title={giftDecision.decision === "APPROVED" ? "通过赠送调整" : "驳回赠送调整"}
      description={`充值 #${giftDecision.row.id} · ${giftDecision.row.nickname || giftDecision.row.username}。标准赠送 ${amountToPilotCoin(giftDecision.row.gift_approval.standard_amount, giftDecision.row.coin_units_per_coin)} ${coinUnit()}，申请赠送 ${amountToPilotCoin(giftDecision.row.gift_approval.requested_amount, giftDecision.row.coin_units_per_coin)} ${coinUnit()}；${giftDecision.decision === "APPROVED" ? "通过后发放申请金额" : "驳回后发放标准金额"}。`}
      disabled={unknown}
      onClose={onClose}
      onSubmit={async () => {
        try {
          await request({
            url: `/recharge-records/${giftDecision.row.id}/gift-decision/`,
            method: "POST",
            data: { decision: giftDecision.decision },
          })
          void onReload()
          toast.success("审批完成，赠送已按结果入账")
        } catch (cause: any) {
          if (!cause.status || cause.status >= 500 || cause.status === 409)
            setUnknown(true)
          throw cause
        }
      }}
    >
      {unknown && <PendingResult>请关闭并刷新充值记录后核对赠送审批。</PendingResult>}
    </MutationDialog>
  )
}

export function OriginalTransactionDialog({
  original,
  onClose,
}: {
  original: number | null
  onClose: () => void
}) {
  const source = useLoad(
    async () =>
      original
        ? (await request<Row>({ url: `/transactions/${original}/` })).data
        : null,
    [original],
  )
  const typeLabel = source.data
    ? transactionTypeLabel(source.data.tx_type, source.data.tx_type_display)
    : ""
  return (
    <Dialog
      open={!!original}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="fin-dialog sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>原资金流水 #{original}</DialogTitle>
          <DialogDescription>核对冲正所关联的原始资金变动。</DialogDescription>
        </DialogHeader>
        <Feedback
          variant={source.data ? "inline" : "panel"}
          message={source.error}
          retry={source.reload}
        />
        {source.loading ? (
          <AdminPageSkeleton page="transaction-original" />
        ) : (
          source.data && (
            <div className="space-y-4">
              <section className="fin-money-summary">
                <p>原流水金额</p>
                <strong
                  className={
                    Number(source.data.amount) > 0 && source.data.status === "SUCCESS"
                      ? "text-success"
                      : undefined
                  }
                >
                  {Number(source.data.amount) > 0 ? "+" : ""}
                  {displayCoin(source.data.amount, source.data.coin_units_per_coin)}{" "}
                  {coinUnit()}
                </strong>
                <p className="mt-2 text-xs text-muted-foreground">
                  {typeLabel} · {source.data.tx_no}
                </p>
              </section>
              <div className="fin-dialog-metrics fin-dialog-metrics-2">
                <div>
                  <p className="text-xs text-muted-foreground">变动前余额</p>
                  <strong>
                    {displayCoin(source.data.balance_before, source.data.coin_units_per_coin)}{" "}
                    {coinUnit()}
                  </strong>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">变动后余额</p>
                  <strong>
                    {displayCoin(source.data.balance_after, source.data.coin_units_per_coin)}{" "}
                    {coinUnit()}
                  </strong>
                </div>
              </div>
              <Details
                data={{ ...source.data, tx_type_display: typeLabel }}
                fields={[
                  ["tx_no", "流水号"],
                  ["username", "账号"],
                  ["tx_type_display", "类型"],
                  ["status", "状态"],
                  ["remark", "备注"],
                  ["operator_name", "经办人"],
                  ["created_at", "时间"],
                  ["order_no", "关联订单"],
                ]}
              />
            </div>
          )
        )}
      </DialogContent>
    </Dialog>
  )
}
