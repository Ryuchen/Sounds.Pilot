import {
  AddonRefundProposals,
  coinUnit,
  DualHourlyCompletion,
  NegotiationProposalPanel,
  OrderJourney,
  OrderSyncBar,
  orderLifecycle,
  paymentStatusLabel,
  providerOrderPresentation,
  SingleEarlyCompletion,
  useCurrentStore,
  useSession,
} from "@pilot/shared"
import {
  AlertCircle,
  ClipboardCheck,
  RefreshCw,
  UsersRound,
} from "lucide-react"
import { Link } from "react-router"
import { RoomCompletionPanel } from "@/components/RoomCompletionPanel"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { DetailGrid, Notice, Status } from "@/components/provider-ui"
import { api, client, date, money, useLoad } from "@/lib/provider"
import { Skeleton } from "@pilot/shared/ui"
import { OrderParticipationSegmentsSection } from "./OrderFulfillmentEvidence"
import { OrderGamePoster } from "./OrderGamePoster"
import {
  formatApplicationMembers,
  getApplicationStatusLabel,
  getOrderDepartureNotice,
  getOrderReportRecordDestination,
  getOrderVisibleNumber,
} from "./order-helpers"
import type { Order } from "./order-types"
import { RefundSummary } from "./RefundSummary"

export function ProviderOrderDetail({
  orderId,
  onClose,
  addonPaymentId,
  addonProposalId,
  onComplete,
  onChanged,
}: {
  orderId: number
  onClose: () => void
  onComplete: (order: Order) => void
  onChanged: () => Promise<unknown>
  addonPaymentId?: number | null
  addonProposalId?: number | null
}) {
  const store = useCurrentStore()
  const session = useSession("provider")
  const detail = useLoad(
    () => api<Order>(`/orders/orders/${orderId}/`),
    [orderId, store.slug, session.revision],
  )
  const order = detail.data
  const presentation = order ? providerOrderPresentation(order) : null
  const departureNotice = order ? getOrderDepartureNotice(order) : null
  const reportRecordDestination = order
    ? getOrderReportRecordDestination(order, session.user?.id)
    : ""
  const showSingleEarlyCompletion =
    !!order &&
    order.status !== "PENDING" &&
    order.status !== "CANCELLED" &&
    order.my_assignment_released !== true &&
    order.escort_mode !== "DOUBLE" &&
    !order.is_gift_snapshot &&
    !order.source_order
  const reloadWithList = async () => {
    const results = await Promise.allSettled([
      detail.reload(),
      onChanged(),
    ])
    const failed = results.find(
      (result): result is PromiseRejectedResult =>
        result.status === "rejected",
    )
    if (failed) throw failed.reason
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent className="provider-confirm prototype-dialog rounded-[12px] sm:max-w-md">
        <DialogHeader className="flex-row items-center gap-3">
          <div className="grid size-11 shrink-0 place-items-center rounded-[8px] bg-primary/10 text-primary">
            <ClipboardCheck className="size-5" />
          </div>
          <div className="min-w-0 space-y-2">
            <DialogTitle className="text-left text-xl">订单详情</DialogTitle>
            <DialogDescription className="text-left leading-6">
              {order
                ? `订单 ${getOrderVisibleNumber(order)}`
                : detail.loading
                  ? "正在读取订单详情"
                  : "订单详情暂不可用"}
            </DialogDescription>
          </div>
        </DialogHeader>
        {detail.loading && !order ? (
          <div
            role="status"
            aria-label="正在加载订单详情"
            className="space-y-4"
          >
            <Skeleton className="h-5 w-2/3 rounded-[4px]" />
            <Skeleton className="h-4 w-1/2 rounded-[4px]" />
            <Skeleton className="h-32 w-full rounded-[8px]" />
          </div>
        ) : !order && detail.error ? (
          <div
            role="alert"
            className="rounded-[8px] border border-destructive/25 bg-destructive/5 p-4"
          >
            <p className="flex items-center gap-2 text-sm font-medium">
              <AlertCircle className="size-4 shrink-0 text-destructive" />
              订单详情未能加载
            </p>
            <p className="mt-2 text-sm leading-6 text-muted-foreground">
              {detail.error}
            </p>
            <Button
              type="button"
              variant="outline"
              className="mt-4 h-11 rounded-[8px]"
              onClick={() => void detail.reload().catch(() => {})}
            >
              <RefreshCw className="size-4" />
              重新加载
            </Button>
          </div>
        ) : order && presentation ? (
          <>
            {detail.error && (
              <Notice error>
                更新失败：{detail.error}。以下为上次读取的订单详情，请重试核对。
              </Notice>
            )}
            {detail.loading && (
              <p role="status" className="text-xs text-muted-foreground">
                正在更新订单详情…
              </p>
            )}
            <section>
              <OrderSyncBar
                loading={detail.loading}
                error={detail.error}
                snapshot={order}
                reload={detail.reload}
              />
              <OrderJourney order={order} audience="provider" />
              <div className="mb-3 flex items-center justify-between gap-3">
                <p className="text-sm text-muted-foreground">
                  {order.customer?.nickname || "老板信息待核对"}
                </p>
                <Status
                  value={order.status}
                  label={orderLifecycle(order).status}
                />
              </div>
              <OrderGamePoster order={order} />
              {(order.required_team_size ?? 1) > 1 && (
                <Badge variant="secondary" className="mt-3">
                  <UsersRound className="size-3" />
                  {order.required_team_size}人组队
                </Badge>
              )}
              <div className="mt-3">
                <DetailGrid
                  items={[
                    {
                      label: "数量",
                      value: `${order.game_rounds} ${order.quantity_unit || "份"}`,
                    },
                    {
                      label: presentation.incomeLabel,
                      value:
                        presentation.displayIncome == null
                          ? "待核对"
                          : `${money(presentation.displayIncome, presentation.incomeCoinUnits)} ${coinUnit()}`,
                    },
                    {
                      label: "服务时间",
                      value: order.reservation_origin
                        ? `${date(order.reservation_origin.start_time)} — ${date(order.reservation_origin.end_time)}`
                        : "未提供预约时段",
                    },
                    {
                      label: "区服",
                      value: order.game_region || "未提供或当前不可见",
                    },
                    {
                      label: "游戏昵称",
                      value: order.game_nickname || "未提供或当前不可见",
                    },
                    {
                      label: "游戏UID",
                      value: order.game_uid || "未提供或当前不可见",
                    },
                  ]}
                />
              </div>
              {order.fulfillment && (
                <p className="mt-3 rounded-[8px] bg-muted/40 p-3 text-xs leading-5 whitespace-pre-wrap text-muted-foreground">
                  履约目标：{order.fulfillment}
                </p>
              )}
              {order.gameplay_snapshot?.rules && (
                <p className="mt-3 rounded-[8px] bg-muted/40 p-3 text-xs leading-5 whitespace-pre-wrap text-muted-foreground">
                  规则快照：{order.gameplay_snapshot.rules}
                </p>
              )}
              {order.remark && (
                <p className="mt-3 text-sm leading-6 whitespace-pre-wrap text-muted-foreground">
                  {order.remark}
                </p>
              )}
            </section>
            {presentation.zeroIncomeNotice && (
              <Notice>{presentation.zeroIncomeNotice}</Notice>
            )}
            {departureNotice && <Notice>{departureNotice}</Notice>}
            {order.team_progress && (
              <section className="rounded-[8px] bg-muted/40 p-3 text-xs leading-5">
                <h3 className="font-medium">
                  {order.team_progress.stage === "ENTRY"
                    ? "入队截图"
                    : "结单截图"}{" "}
                  · {order.team_progress.submitted_count}/
                  {order.team_progress.total_count} 已提交
                </h3>
                {order.team_progress.members.map((row) => (
                  <p key={row.id} className="mt-1 text-muted-foreground">
                    {row.nickname} · {row.submitted ? "已提交" : "等待提交"}
                  </p>
                ))}
              </section>
            )}
            {(order.completion_block_reason || presentation.aftersaleOpen) && (
              <Notice>
                {order.completion_block_reason ||
                  "售后处理中，个人收益结算以订单与钱包记录为准。"}
              </Notice>
            )}
            {presentation.aftersaleOpen &&
              ["IN_SERVICE", "COMPLETED"].includes(order.status) && (
                <NegotiationProposalPanel role="provider" orderId={order.id} />
              )}
            <AddonRefundProposals
              role="provider"
              orderId={order.id}
              initialPaymentId={addonPaymentId}
              initialProposalId={addonProposalId}
              api={client}
            />
            {order.cancel_reason && (
              <p className="rounded-[8px] bg-muted/40 p-3 text-xs leading-5 text-muted-foreground">
                取消/退款原因：{order.cancel_reason}
              </p>
            )}
            {order.refund_summary && (
              <RefundSummary refund={order.refund_summary} />
            )}
            {(order.settlement_status || order.payment_status) && (
              <DetailGrid
                items={[
                  ...(order.payment_status
                    ? [
                        {
                          label: "付款状态",
                          value: paymentStatusLabel(
                            order.payment_status,
                            "provider",
                            order.payment_status,
                          ),
                        },
                      ]
                    : []),
                  ...(order.settlement_status
                    ? [
                        {
                          label: "结算状态",
                          value: presentation.settlementLabel,
                        },
                      ]
                    : []),
                ]}
              />
            )}
            {order.report_entry && (
              <div className="space-y-2">
                <p className="text-xs leading-5 text-muted-foreground">
                  报单：
                  {order.report_entry.available
                    ? "可查看或创建报单"
                    : order.report_entry.reason || "当前不可创建报单"}
                </p>
                {reportRecordDestination && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="rounded-[6px]"
                    asChild
                  >
                    <Link to={reportRecordDestination}>查看报单记录</Link>
                  </Button>
                )}
              </div>
            )}
            <DualHourlyCompletion
              role="provider"
              order={order}
              Button={Button}
              onChanged={() => {
                void detail.reload().catch(() => {})
                void onChanged().catch(() => {})
              }}
              onComplete={() => onComplete(order)}
            />
            {showSingleEarlyCompletion && (
              <SingleEarlyCompletion
                role="provider"
                order={order}
                Button={Button}
                onChanged={() => {
                  void detail.reload().catch(() => {})
                  void onChanged().catch(() => {})
                }}
              />
            )}
            {order.room_required_snapshot === true && (
              <RoomCompletionPanel
                orderId={order.id}
                status={order.status}
                onSaved={detail.reload}
              />
            )}
            {!!order.my_participation_segments?.length && (
              <OrderParticipationSegmentsSection
                orderId={order.id}
                segments={order.my_participation_segments}
                onSaved={reloadWithList}
              />
            )}
            {!!order.my_applications?.length && (
              <section className="space-y-2">
                <h3 className="text-sm font-semibold">组队报名</h3>
                {order.my_applications.map((row) => (
                  <div
                    key={row.id}
                    className="rounded-[8px] bg-muted/40 p-3 text-xs leading-5"
                  >
                    <p className="font-medium">
                      {formatApplicationMembers(row)}
                    </p>
                    <p className="mt-1 text-muted-foreground">
                      {getApplicationStatusLabel(row)}
                    </p>
                  </div>
                ))}
              </section>
            )}
            <DetailGrid
              items={[
                { label: "创建时间", value: date(order.created_at) },
                ...(order.grabbed_at
                  ? [{ label: "接单时间", value: date(order.grabbed_at) }]
                  : []),
                ...(order.in_service_at
                  ? [{ label: "开始服务", value: date(order.in_service_at) }]
                  : []),
                ...(order.completed_at
                  ? [{ label: "完成服务", value: date(order.completed_at) }]
                  : []),
                ...(order.cancelled_at
                  ? [{ label: "取消时间", value: date(order.cancelled_at) }]
                  : []),
                ...(order.refunded_at
                  ? [{ label: "退款时间", value: date(order.refunded_at) }]
                  : []),
                ...(order.settled_at
                  ? [{ label: "结算时间", value: date(order.settled_at) }]
                  : []),
                ...(order.report_ready_at
                  ? [{ label: "报单就绪", value: date(order.report_ready_at) }]
                  : []),
                ...(order.consumption_ready_at
                  ? [
                      {
                        label: "预计可确认消费",
                        value: date(order.consumption_ready_at),
                      },
                    ]
                  : []),
                ...(order.consumption_confirmed_at
                  ? [
                      {
                        label: "已确认消费",
                        value: date(order.consumption_confirmed_at),
                      },
                    ]
                  : []),
              ]}
            />
          </>
        ) : null}
        <DialogFooter>
          <Button
            type="button"
            variant="ghost"
            className="mr-auto h-10 rounded-[8px]"
            disabled={detail.loading}
            onClick={() => void detail.reload().catch(() => {})}
          >
            <RefreshCw
              className={`size-4 ${detail.loading ? "animate-spin" : ""}`}
            />
            刷新详情
          </Button>
          <DialogClose asChild>
            <Button
              type="button"
              variant="outline"
              className="h-10 rounded-[8px]"
            >
              返回
            </Button>
          </DialogClose>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
