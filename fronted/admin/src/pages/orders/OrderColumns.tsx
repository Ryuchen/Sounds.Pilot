import { coinText, orderLifecycle, OrderSource } from "@pilot/shared"
import type { Column, Row } from "@/components/business"
import { Status } from "@/components/business"
import { Button } from "@/components/ui/button"
import { ChevronRight } from "@/components/ui/icons"
import { amountToPilotCoin, formatDateTime, providerNames } from "@/lib/format"

export function buildOrderColumns({
  hasPerm,
  onSelectDetail,
  onOperation,
}: {
  hasPerm: (perm: string) => boolean
  onSelectDetail: (id: number) => void
  onOperation: (kind: string, row: Row) => void
}): Column[] {
  return [
    {
      key: "order_no",
      label: "订单号 / 下单时间",
      className: "min-w-40",
      render: (row) => (
        <>
          <button
            className="font-mono text-xs font-medium text-primary hover:underline"
            onClick={() => onSelectDetail(row.id)}
          >
            {row.entity_no || row.order_no}
          </button>
          <p className="mt-1 text-xs text-muted-foreground">
            {formatDateTime(row.created_at)}
          </p>
        </>
      ),
    },
    {
      key: "customer_name",
      label: "老板",
      className: "min-w-40",
      render: (row) => (
        <>
          <p className="whitespace-nowrap">{row.customer_name}</p>
          <p className="whitespace-nowrap text-xs text-muted-foreground">
            {row.customer_entity_no || row.customer_username}
          </p>
        </>
      ),
    },
    {
      key: "service_name_snapshot",
      label: "服务 / 陪玩",
      className: "min-w-56",
      render: (row) => (
        <>
          <p>{row.service_name_snapshot}</p>
          <p className="mt-1 text-xs text-muted-foreground">
            {providerNames(row)}
          </p>
          <p className="text-xs text-muted-foreground">
            {row.game_rounds} 份 · {row.escort_mode_display}
          </p>
        </>
      ),
    },
    {
      key: "amount",
      label: "订单金额",
      render: (row) => (
        <span className="whitespace-nowrap tabular-nums">
          {amountToPilotCoin(row.amount, row.coin_units_per_coin)} {coinText(" 浪花")}
        </span>
      ),
    },
    {
      key: "status",
      label: "订单状态",
      render: (row) => (
        <div className="flex flex-col items-start gap-1">
          <Status
            value={row.status}
            label={orderLifecycle(row).status}
            readState={row.status == null ? "unread" : undefined}
          />
        </div>
      ),
    },
    {
      key: "payment_status",
      label: "支付状态",
      render: (row) => (
        <Status value={row.payment_status} label={row.payment_status_display} />
      ),
    },
    {
      key: "dispatch_route",
      label: "接单路径",
      render: (row) => (
        <>
          <OrderSource order={row} />
          <p className="mt-1 text-xs text-muted-foreground">
            {orderLifecycle(row).dispatch}
          </p>
          {row.auto_cancel_at && row.status === "PENDING" && (
            <p className="mt-1 text-xs text-warning-foreground dark:text-warning">
              截止 {formatDateTime(row.auto_cancel_at)}
            </p>
          )}
        </>
      ),
    },
    {
      key: "support_contact_name_snapshot",
      label: "负责客服",
      render: (row) =>
        row.support_contact_name_snapshot || row.support_contact?.name || "—",
    },
    {
      align: "center",
      key: "settlement_status",
      label: "结算 / 售后",
      render: (row) => (
        <>
          <Status value={row.settlement_status} />
          {row.aftersale_status && <Status value={row.aftersale_status} />}
        </>
      ),
    },
    {
      key: "actions",
      label: "操作",
      render: (row) => (
        <div className="flex max-w-64 flex-wrap gap-1">
          <Button
            actionTone="read"
            size="sm"
            variant="ghost"
            onClick={() => onSelectDetail(row.id)}
          >
            详情
            <ChevronRight className="size-3.5" />
          </Button>
          {hasPerm("order:dispatch") && row.dispatch_assignment_allowed && (
            <Button
              actionTone="edit"
              size="sm"
              variant="outline"
              onClick={() => onOperation("assign", row)}
            >
              派单
            </Button>
          )}
          {hasPerm("order:cancel") && row.status === "PENDING" && (
            <Button
              actionTone="reject"
              size="sm"
              variant="ghost"
              onClick={() => onOperation("cancel", row)}
            >
              取消
            </Button>
          )}
          {hasPerm("order:refund") &&
            ["PAID", "PARTIALLY_REFUNDED"].includes(row.payment_status) && (
              <Button
                actionTone="adjust"
                size="sm"
                variant="ghost"
                onClick={() => onOperation("refund", row)}
              >
                退款
              </Button>
            )}
        </div>
      ),
    },
  ]
}
