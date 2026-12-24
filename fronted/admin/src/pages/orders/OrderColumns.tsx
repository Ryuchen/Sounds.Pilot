import { coinText, orderLifecycle } from "@pilot/shared"
import type { Column, Row } from "@/components/business"
import { Status } from "@/components/business"
import { Button } from "@/components/ui/button"
import { ChevronRight } from "@/components/ui/icons"
import { amountToPilotCoin, formatDateTime, providerNames } from "@/lib/format"
import { responsibleStaffNo, supportContactName } from "./order-helpers"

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
      render: (row) => (
        <>
          <button
            className="admin-orders-order-link font-mono text-xs font-medium text-primary hover:underline"
            onClick={() => onSelectDetail(row.id)}
          >
            {row.entity_no || row.order_no}
          </button>
          <p className="mt-1 whitespace-nowrap text-xs text-muted-foreground">
            {formatDateTime(row.created_at)}
          </p>
        </>
      ),
    },
    {
      key: "customer_name",
      label: "老板",
      render: (row) => {
        const account = row.customer_entity_no || row.customer_username
        return (
          <>
            <p
              className="admin-orders-single-line"
              title={row.customer_name || undefined}
            >
              {row.customer_name}
            </p>
            <p
              className="admin-orders-single-line mt-1 text-xs text-muted-foreground"
              title={account || undefined}
            >
              {account}
            </p>
          </>
        )
      },
    },
    {
      key: "service_name_snapshot",
      label: "服务 / 陪玩",
      render: (row) => {
        const providers = providerNames(row)
        return (
          <>
            <p
              className="admin-orders-clamp-2"
              title={row.service_name_snapshot || undefined}
            >
              {row.service_name_snapshot}
            </p>
            <p
              className="admin-orders-clamp-2 mt-1 text-xs text-muted-foreground"
              title={providers || undefined}
            >
              {providers}
            </p>
            <p className="text-xs text-muted-foreground">
              {row.game_rounds} 份 · {row.escort_mode_display}
            </p>
          </>
        )
      },
    },
    {
      key: "amount",
      label: "订单金额",
      render: (row) => (
        <span className="admin-orders-amount tabular-nums">
          {amountToPilotCoin(row.amount, row.coin_units_per_coin)} {coinText(" 浪花")}
        </span>
      ),
    },
    {
      key: "status",
      label: "订单状态",
      render: (row) => (
        <Status
          value={row.status}
          label={orderLifecycle(row).status}
          readState={row.status == null ? "unread" : undefined}
        />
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
      render: (row) => {
        const { source, route, dispatch } = orderLifecycle(row)
        return (
          <>
            <p className="admin-orders-dispatch-line text-xs leading-4 text-muted-foreground">{source}</p>
            <p className="admin-orders-dispatch-line text-xs leading-4 text-muted-foreground">{route}</p>
            <p className="admin-orders-dispatch-line text-xs leading-4 text-muted-foreground">{dispatch}</p>
            {row.auto_cancel_at && row.status === "PENDING" && (
              <p className="mt-1 text-xs leading-4 text-warning-foreground dark:text-warning">
                截止 {formatDateTime(row.auto_cancel_at)}
              </p>
            )}
          </>
        )
      },
    },
    {
      key: "support_contact_name_snapshot",
      label: "负责客服",
      render: (row) => {
        const cardName = supportContactName(
          row.support_contact_name_snapshot,
          row.support_contact,
        )
        const staffNo = responsibleStaffNo(row.responsible_staff)
        const primary = cardName || staffNo || "—"
        return (
          <>
            <p className="admin-orders-clamp-2" title={primary}>
              {primary}
            </p>
            {cardName && staffNo && (
              <p className="mt-1 text-xs text-muted-foreground">{staffNo}</p>
            )}
          </>
        )
      },
    },
    {
      align: "center",
      key: "settlement_status",
      label: "结算 / 售后",
      render: (row) => (
        <div className="admin-orders-status-stack">
          <Status value={row.settlement_status} />
          {row.aftersale_status && <Status value={row.aftersale_status} />}
        </div>
      ),
    },
    {
      key: "actions",
      label: "操作",
      render: (row) => (
        <div className="flex flex-wrap justify-end gap-1">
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
