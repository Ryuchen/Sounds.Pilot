import { coinUnit } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { useState } from "react"
import { toast } from "sonner"
import { request, requestId, reviewedFundRequest } from "@/api/request"
import { MutationDialog, type Row } from "@/components/business"
import { Textarea } from "@/components/ui/textarea"
import { amountToPilotCoin } from "@/lib/format"
import { orderCancellationPath, pendingOrderCancellation } from "./order-helpers"

export function OrderAction({
  kind,
  order,
  onClose,
  onSaved,
}: {
  kind: string
  order: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [pendingCancel, setPendingCancel] = useState(() =>
    kind === "cancel" ? pendingOrderCancellation(order.id) : null,
  )
  const [reason, setReason] = useState(
    typeof pendingCancel?.reason === "string" ? pendingCancel.reason : "",
  )
  const title = (
    {
      cancel: "取消订单",
      start: "开始服务",
      complete: "完成服务",
      "enable-team-evidence": "启用逐人凭证",
      resolve: "处理售后结案",
    } as Row
  )[kind]

  return (
    <MutationDialog
      title={pendingCancel ? "核对原取消" : title}
      contentClassName="admin-order-action-dialog sm:max-w-md"
      submitVariant={kind === "cancel" ? "destructive" : "default"}
      description={`${order.entity_no || order.order_no} · ${order.service_name_snapshot} · ${amountToPilotCoin(order.amount, order.coin_units_per_coin)} ${coinUnit()}。请核对订单后确认。`}
      onClose={onClose}
      disabled={["cancel", "resolve"].includes(kind) && !reason.trim()}
      submitText={pendingCancel ? "核对原请求" : `确认${title}`}
      onSubmit={async () => {
        if (kind === "cancel") {
          const path = orderCancellationPath(order.id)
          const available =
            pendingCancel ||
            (order.payment_status === "PAID" &&
              (await request<Row>({ url: `/orders/${order.id}/` })).data
                .wallet_cancel_receipt_available === true)
          if (available) {
            const payload = pendingCancel ?? {
              reason: reason.trim(),
              client_request_id: requestId("order-cancel"),
            }
            try {
              await reviewedFundRequest(
                path,
                payload,
                pendingCancel ? "resume" : "capture",
              )
              toast.success("取消订单已核对")
              onSaved()
            } catch (error) {
              setPendingCancel(pendingOrderCancellation(order.id))
              throw error
            }
            return
          }
        }
        await request({
          url:
            kind === "resolve"
              ? `/aftersales/${order.ticketId}/resolve/`
              : `/orders/${order.id}/${kind}/`,
          method: "POST",
          data:
            kind === "resolve"
              ? { resolution: reason.trim() }
              : kind === "enable-team-evidence"
                ? { confirmed: true }
                : { reason: reason.trim() },
        })
        toast.success(`${title}已提交`)
        onSaved()
      }}
    >
      <div className="space-y-2">
        <Label htmlFor="order-action-reason">
          {kind === "resolve" ? "处理说明" : "操作说明"}
          {["cancel", "resolve"].includes(kind) ? "（必填）" : "（选填）"}
        </Label>
        <Textarea
          id="order-action-reason"
          value={reason}
          disabled={!!pendingCancel}
          onChange={(event) => setReason(event.target.value)}
          maxLength={255}
        />
      </div>
      {pendingCancel && (
        <p role="status" className="text-sm text-muted-foreground">
          退款结果待确认，将按原请求核对。
        </p>
      )}
      {kind === "resolve" && (
        <p className="text-sm text-muted-foreground">
          此操作记录处理说明并结案；需要退款时请先使用退款试算入口。
        </p>
      )}
    </MutationDialog>
  )
}
