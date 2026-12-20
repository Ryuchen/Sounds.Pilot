import { coinUnit, OrderJourney, OrderSyncBar } from "@pilot/shared"
import { toast } from "sonner"
import { request, type PageResult } from "@/api/request"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import {
  Details,
  Feedback,
  Status,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Copy, RefreshCw } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"
import { OrderAftersaleAndLogSections } from "./OrderAftersaleAndLogSections"
import { OrderDetailAside } from "./OrderDetailAside"
import { OrderFulfillmentSections } from "./OrderFulfillmentSections"
import { OrderMoneyAndRefundSections } from "./OrderMoneyAndRefundSections"

export function OrderDetail({
  id,
  onClose,
  onOperation,
}: {
  id: number
  onClose: () => void
  onOperation: (kind: string, row: Row) => void
}) {
  const auth = useAdminAuth()
  const result = useLoad(async () => {
    const [order, logs, aftersales] = await Promise.all([
      request<Row>({ url: `/orders/${id}/` }),
      request<Row[]>({ url: `/orders/${id}/logs/` }),
      request<PageResult<Row>>({ url: "/aftersales/", params: { order: id } }),
    ])
    return {
      ...order.data,
      logs: logs.data,
      aftersales: aftersales.data.list || [],
    } as Row
  }, [id])
  useLiveReload(result.reload)
  const row = result.data

  return (
    <Dialog
      open
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="admin-order-detail-dialog max-h-[92dvh] overflow-y-auto sm:max-w-[1440px]">
        <DialogHeader>
          <DialogTitle>
            订单详情 {row?.entity_no || row?.order_no || `#${id}`}
          </DialogTitle>
          <DialogDescription>
            核对金额、参与者、履约凭证及状态流水。
          </DialogDescription>
        </DialogHeader>
        <Feedback message={result.error} retry={result.reload} />
        {result.loading && !row ? (
          <AdminPageSkeleton page="order-detail" />
        ) : (
          row && (
            <div className="space-y-4">
              <div className="flex items-center justify-end">
                <Button
                  variant="outline"
                  disabled={result.loading}
                  onClick={result.reload}
                >
                  <RefreshCw
                    className={
                      result.loading ? "size-4 animate-spin" : "size-4"
                    }
                  />
                  刷新订单
                </Button>
              </div>
              <section className="admin-order-detail-hero">
                <div>
                  <div className="admin-order-hero-badges">
                    <Status value={row.status} label={row.status_display} />
                    <Status value={row.payment_status} />
                    {row.aftersale_status === "OPEN" && (
                      <Status value="OPEN" label="售后处理中" />
                    )}
                  </div>
                  <div className="admin-order-number">
                    <h2>{row.entity_no || row.order_no}</h2>
                    <Button
                      size="icon"
                      variant="ghost"
                      aria-label="复制订单号"
                      onClick={() =>
                        void navigator.clipboard
                          .writeText(row.entity_no || row.order_no)
                          .then(() => toast.success("订单号已复制"))
                          .catch(() =>
                            toast.error("复制失败，请手动复制订单号"),
                          )
                      }
                    >
                      <Copy size={16} />
                    </Button>
                  </div>
                  <p>
                    {row.service_name_snapshot} · {row.customer_name}
                  </p>
                </div>
                <div className="admin-order-hero-amount">
                  <p>服务成交金额</p>
                  <strong>
                    {amountToPilotCoin(row.amount, row.coin_units_per_coin)}
                    <small>{coinUnit()}</small>
                  </strong>
                  <p>已计优惠，未扣退款</p>
                </div>
              </section>
              <OrderSyncBar
                loading={result.loading}
                error={result.error}
                snapshot={row}
                reload={result.reload}
              />
              <OrderJourney order={row} />
              <fieldset
                disabled={result.loading || !!result.error}
                className="admin-order-detail-grid"
              >
                <div className="admin-order-detail-main">
                  {" "}
                  <FormSection title="订单与服务信息">
                    <Details
                      data={row}
                      fields={[
                        ["customer_name", "老板"],
                        ["customer_phone", "联系手机"],
                        ["service_name_snapshot", "服务"],
                        ["game_rounds", "购买数量"],
                        ["escort_mode_display", "陪玩模式"],
                        ["dispatch_route", "接单路径"],
                        ["created_at", "下单时间"],
                        ["auto_cancel_at", "待接单截止"],
                        ["settlement_status", "结算状态"],
                        ["settlement_review_reason", "结算核对说明"],
                      ]}
                    />
                  </FormSection>
                  {row.funding_confirmation && (
                    <FormSection title="老板付款选择确认">
                      <p className="whitespace-pre-wrap break-words text-sm">
                        {row.funding_confirmation.confirmation}
                      </p>
                      <p className="mt-2 text-xs text-muted-foreground">
                        记录人账号 {row.funding_confirmation.actor_account_id} ·{" "}
                        {formatDateTime(row.funding_confirmation.recorded_at)}
                      </p>
                    </FormSection>
                  )}
                  <OrderMoneyAndRefundSections
                    orderId={id}
                    row={row}
                    canViewSettlement={
                      auth.hasPerm("order:view") && auth.hasPerm("report:view")
                    }
                  />
                  <OrderFulfillmentSections
                    orderId={id}
                    row={row}
                    canViewOrder={auth.hasPerm("order:view")}
                    canViewReport={auth.hasPerm("report:view")}
                    canAuditReport={auth.hasPerm("report:audit")}
                    onReload={result.reload}
                  />
                  <OrderAftersaleAndLogSections
                    row={row}
                    authRevision={auth.revision}
                    hasPerm={auth.hasPerm}
                    onOperation={onOperation}
                  />
                </div>{" "}
                <OrderDetailAside
                  orderId={id}
                  row={row}
                  hasPerm={auth.hasPerm}
                  onOperation={onOperation}
                />
              </fieldset>
            </div>
          )
        )}
      </DialogContent>
    </Dialog>
  )
}
