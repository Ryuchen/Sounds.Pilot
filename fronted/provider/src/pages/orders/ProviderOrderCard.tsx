import {
  coinText,
  orderBusinessDetails,
  orderLifecycle,
  OrderSource,
  providerOrderPresentation,
  providerReportDestination,
} from "@pilot/shared"
import {
  ChevronRight,
  CircleDollarSign,
  Clock3,
  UsersRound,
} from "lucide-react"
import { Link } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { DetailGrid, Notice, Panel, Status } from "@/components/provider-ui"
import { date, money } from "@/lib/provider"
import {
  canPerformOrderAction,
  formatApplicationMembers,
  getApplicationStatusLabel,
  getOrderDepartureNotice,
  getOrderReportRecordDestination,
  getOrderVisibleNumber,
  isGameAccountVisible,
  isOrderReportRelevant,
} from "./order-helpers"
import type {
  Application,
  Order,
  OrderActionKind,
  Stats,
} from "./order-types"
import { RefundSummary } from "./RefundSummary"

export function ProviderOrderCard({
  order,
  userId,
  statsData,
  busy,
  onSelectDetail,
  onOpenAction,
}: {
  order: Order
  userId: string | number | undefined
  statsData: Stats | null
  busy: boolean
  onSelectDetail: (orderId: number) => void
  onOpenAction: (
    kind: OrderActionKind,
    order: Order,
    application?: Application,
  ) => void
}) {
  const presentation = providerOrderPresentation(order)
  const business = orderBusinessDetails(order, "provider", userId)
  const gameVisible = isGameAccountVisible(order, userId)
  const departureNotice = getOrderDepartureNotice(order)
  const reportRecordDestination = getOrderReportRecordDestination(order, userId)
  const visibleOrderNumber = getOrderVisibleNumber(order)
  const pendingApplications = (order.my_applications || []).filter(
    (row) => row.status === "PENDING",
  )

  return (
    <Panel className="provider-order-card gap-0 shadow-sm">
      <div className="flex items-center justify-between gap-3">
        <span
          className="min-w-0 truncate font-mono text-xs text-muted-foreground"
          title={visibleOrderNumber}
        >
          {visibleOrderNumber}
        </span>
        <Status value={order.status} label={orderLifecycle(order).status} />
      </div>
      <OrderSource order={order} />
      <button
        type="button"
        className="provider-order-detail-trigger mt-4 flex w-full items-start justify-between gap-4 rounded-[8px] text-left hover:bg-accent/20 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none active:bg-accent/30"
        onClick={() => onSelectDetail(order.id)}
        aria-label={`查看订单 ${visibleOrderNumber} 详情`}
      >
        <span className="min-w-0">
          {(order.service?.game_category_name ||
            (order.required_team_size ?? 1) > 1) && (
            <span className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              {order.service?.game_category_name}
              {(order.required_team_size ?? 1) > 1 && (
                <Badge variant="secondary">
                  <UsersRound className="size-3" />
                  {order.required_team_size}人组队
                </Badge>
              )}
            </span>
          )}
          <span className="mt-1 block text-base leading-6 font-semibold">
            {order.service_name_snapshot || order.service?.name || "陪玩服务"}
          </span>
        </span>
        <span className="shrink-0 text-right">
          <span className="block text-xs text-muted-foreground">
            {presentation.incomeLabel}
          </span>
          <span className="mt-1 block text-xl leading-6 font-semibold tabular-nums">
            {presentation.displayIncome == null
              ? "待核对"
              : money(presentation.displayIncome, presentation.incomeCoinUnits)}
            <span className="ml-1 text-xs font-normal text-muted-foreground">
              {presentation.displayIncome == null ? "" : coinText("浪花")}
            </span>
          </span>
        </span>
      </button>
      {departureNotice && (
        <div className="mt-3">
          <Notice>{departureNotice}</Notice>
        </div>
      )}
      <div className="mt-4">
        <DetailGrid
          items={[
            {
              label: "老板 / 数量",
              value: `${order.customer?.nickname || "老板"} · ${order.game_rounds} ${order.quantity_unit || "份"}`,
            },
            {
              label: "服务时间",
              value: order.reservation_origin ? (
                <>
                  {date(order.reservation_origin.start_time)} —{" "}
                  {date(order.reservation_origin.end_time)}
                  {order.reservation_origin.can_open && (
                    <Link
                      className="ml-2 text-primary underline underline-offset-4"
                      to={business.reservation!.destination}
                    >
                      查看预约
                    </Link>
                  )}
                </>
              ) : (
                "未提供预约时段"
              ),
            },
            ...((order.status === "PENDING" && order.game_region) || gameVisible
              ? [
                  {
                    label: "区服",
                    value: business.gameRegion || "—",
                  },
                ]
              : []),
            ...(gameVisible
              ? [
                  {
                    label: "游戏昵称",
                    value: business.gameNickname || "—",
                  },
                  {
                    label: "游戏UID",
                    value: business.gameUid || "—",
                  },
                ]
              : []),
          ]}
        />
      </div>
      {business.fulfillment && (
        <p className="mt-3 flex items-start gap-2 text-xs leading-5 whitespace-pre-wrap text-muted-foreground">
          <Clock3 className="mt-0.5 size-4 shrink-0" />
          <span>履约目标：{business.fulfillment}</span>
        </p>
      )}
      {business.gameplayRules && (
        <p className="mt-3 rounded-[8px] bg-muted/40 p-3 text-xs leading-5 whitespace-pre-wrap text-muted-foreground">
          规则快照：{business.gameplayRules}
        </p>
      )}
      {order.team_progress && (
        <div className="mt-3 rounded-[8px] bg-muted/40 p-3 text-xs leading-5">
          <strong>
            {order.team_progress.stage === "ENTRY" ? "入队截图" : "结单截图"} ·{" "}
            {order.team_progress.submitted_count}/
            {order.team_progress.total_count} 已提交
          </strong>
          {order.team_progress.members.map((row) => (
            <p key={row.id} className="mt-1 text-muted-foreground">
              {row.nickname} · {row.submitted ? "已提交" : "等待提交"}
            </p>
          ))}
        </div>
      )}
      {(order.completion_block_reason || presentation.aftersaleOpen) && (
        <div className="mt-3">
          <Notice>
            {order.completion_block_reason ||
              "售后处理中，个人收益结算以订单与钱包记录为准。"}
          </Notice>
        </div>
      )}
      {business.cancelReason && (
        <p className="mt-3 rounded-[8px] bg-muted/40 p-3 text-xs leading-5 text-muted-foreground">
          {business.cancelReasonLabel}：{business.cancelReason}
        </p>
      )}
      {order.refund_summary && (
        <div className="mt-3">
          <RefundSummary refund={order.refund_summary} />
        </div>
      )}
      {order.settlement_status && (
        <p
          className={`mt-3 rounded-[8px] p-3 text-xs leading-5 ${order.settlement_status === "SETTLED" && order.status !== "CANCELLED" ? "bg-success/5 text-success" : "bg-muted/40 text-muted-foreground"}`}
        >
          <CircleDollarSign className="mr-1 inline size-4" />
          结算状态：{presentation.settlementLabel}
        </p>
      )}
      {order.remark && (
        <p className="mt-3 text-xs leading-5 text-muted-foreground">
          {order.remark}
        </p>
      )}
      <div
        className="provider-order-actions mt-4 flex flex-wrap items-center justify-end gap-2 border-t pt-3"
        data-compact={
          ["PENDING", "GRABBED"].includes(order.status) &&
          pendingApplications.length === 0
        }
        aria-label="订单操作"
      >
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="provider-order-detail-footer rounded-[6px]"
          onClick={() => onSelectDetail(order.id)}
          aria-label={`订单详情 ${visibleOrderNumber}`}
        >
          订单详情
          <ChevronRight className="size-4" />
        </Button>
        <Button className="h-11" variant="outline" asChild>
          <Link to={`/support-chat?order_no=${order.order_no}`}>咨询客服</Link>
        </Button>
        {order.report_entry?.available && (
          <Button className="h-11" variant="outline" asChild>
            <Link to={providerReportDestination(order)}>查看/创建报单</Link>
          </Button>
        )}
        {reportRecordDestination && (
          <Button className="h-11" variant="outline" asChild>
            <Link to={reportRecordDestination}>查看报单记录</Link>
          </Button>
        )}
        {order.status === "COMPLETED" && (
          <Button className="h-11" variant="outline" asChild>
            <Link to={`/evaluations?order=${order.id}`}>查看评价</Link>
          </Button>
        )}
        {pendingApplications.length > 0 ? (
          pendingApplications.map((row) => (
            <div className="mt-2 w-full space-y-2 border-t pt-3" key={row.id}>
              <p className="text-sm text-muted-foreground">
                {formatApplicationMembers(row)} · {getApplicationStatusLabel(row)}
              </p>
              <div className="flex flex-wrap gap-2">
                <Button className="h-11" variant="outline" asChild>
                  <Link
                    to={`/applications/${order.id}?application=${row.id}`}
                  >
                    报名详情
                  </Link>
                </Button>
                {!row.registration_ended && row.is_partner && !row.partner_confirmed && (
                  <Button
                    className="h-11"
                    disabled={busy}
                    onClick={() => onOpenAction("confirm_team", order, row)}
                  >
                    确认组队
                  </Button>
                )}
                {!row.registration_ended && (
                  <Button
                    className="h-11"
                    variant="outline"
                    disabled={busy}
                    onClick={() => onOpenAction("withdraw", order, row)}
                  >
                    撤回报名
                  </Button>
                )}
              </div>
            </div>
          ))
        ) : (
          <>
            {order.status === "PENDING" &&
              canPerformOrderAction(order, "GRAB") && (
                <Button
                  className="h-11"
                  disabled={
                    busy ||
                    (!Array.isArray(order.allowed_actions) &&
                      !!(
                        statsData?.max_concurrent_orders &&
                        statsData.active_orders >=
                          statsData.max_concurrent_orders
                      ))
                  }
                  onClick={() => onOpenAction("grab", order)}
                >
                  {order.requires_boss_selection ? "报名抢单" : "确认接单"}
                </Button>
              )}
            {order.status === "GRABBED" &&
              canPerformOrderAction(order, "START") && (
                <>
                  <span className="text-xs text-muted-foreground">
                    无法履约请咨询客服协调
                  </span>
                  <Button
                    className="h-11"
                    onClick={() => onOpenAction("start", order)}
                  >
                    开始服务
                  </Button>
                </>
              )}
            {order.status === "IN_SERVICE" &&
              canPerformOrderAction(order, "START_PARTICIPATION") && (
                <Button
                  className="h-11"
                  onClick={() => onOpenAction("transfer_start", order)}
                >
                  确认转入入队
                </Button>
              )}
            {order.status === "IN_SERVICE" &&
              canPerformOrderAction(order, "COMPLETE") && (
                <Button
                  className="h-11"
                  onClick={() => onOpenAction("complete", order)}
                >
                  完成订单
                </Button>
              )}
          </>
        )}
      </div>
      {isOrderReportRelevant(order, userId) &&
        order.report_entry &&
        !order.report_entry.available && (
          <p className="mt-3 text-xs leading-5 text-muted-foreground">
            {order.report_entry.reason}
          </p>
        )}
    </Panel>
  )
}
