import { ORDER_PAYMENTS, ORDER_STATES, orderStatusText, paymentStatusText, type OrderStatus, type PaymentStatus } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { AdminFilters } from "@/components/AdminFilters"
import { Field, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Search } from "@/components/ui/icons"
import { isQueueLockedStatus } from "./order-helpers"

export function OrderFiltersBar({
  draft,
  query,
  filterCount,
  onDraftChange,
  onSubmit,
  onReset,
}: {
  draft: Row
  query: Row
  filterCount: number
  onDraftChange: (value: Row | ((current: Row) => Row)) => void
  onSubmit: () => void
  onReset: () => void
}) {
  const queueLocked = isQueueLockedStatus(draft.queue)

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault()
        onSubmit()
      }}
    >
      <AdminFilters
        title="订单筛选"
        activeCount={filterCount}
        description={
          queueLocked
            ? "当前队列固定订单与支付状态，选择全部订单可解除。"
            : undefined
        }
        primary={
          <>
            <div className="space-y-2">
              <Label htmlFor="orders-keyword">订单 / 老板 / 陪玩</Label>
              <div className="admin-record-search">
                <Search size={16} />
                <Input
                  id="orders-keyword"
                  aria-label="搜索订单、老板或陪玩"
                  placeholder="订单号、昵称、账号或手机号"
                  value={draft.keyword || ""}
                  onChange={(event) =>
                    onDraftChange({ ...draft, keyword: event.target.value })
                  }
                />
              </div>
            </div>
            <Field
              disabled={queueLocked}
              field={{
                key: "order_status",
                label: "订单状态",
                type: "select",
                options: [
                  ["", "全部状态"],
                  ...(Object.keys(ORDER_STATES) as OrderStatus[]).map(
                    (key) => [key, orderStatusText(key, "admin")] as [string, string],
                  ),
                ],
              }}
              value={
                queueLocked
                  ? "PENDING"
                  : draft.order_status || draft.status || ""
              }
              onChange={(value) =>
                onDraftChange((old) => ({ ...old, order_status: value, status: "" }))
              }
            />
            <Field
              field={{
                key: "queue",
                label: "工作队列",
                type: "select",
                options: [
                  ["", "全部订单"],
                  ["paid_pending", "已支付待接单"],
                  ["unpaid_pending", "未支付待接单"],
                  ["staff_dispatch", "客服待派"],
                ],
              }}
              value={
                draft.queue ||
                (draft.actionable_staff === "1" ? "staff_dispatch" : "")
              }
              onChange={(value) =>
                onDraftChange((old) => ({ ...old, queue: value, actionable_staff: "" }))
              }
            />
          </>
        }
        actions={
          <>
            <Button type="submit">查询</Button>
            <Button type="button" variant="ghost" onClick={onReset}>
              清除条件
            </Button>
          </>
        }
      >
        <div className="admin-filter-group">
          <h3>交易与履约</h3>
          <div className="admin-filter-fields">
            <Field
              disabled={queueLocked}
              field={{
                key: "payment_status",
                label: "支付状态",
                type: "select",
                options: [
                  ["", "全部支付状态"],
                  ...(Object.keys(ORDER_PAYMENTS) as PaymentStatus[]).map(
                    (key) => [key, paymentStatusText(key, "admin")] as [string, string],
                  ),
                ],
              }}
              value={
                draft.queue === "paid_pending"
                  ? "PAID"
                  : draft.queue === "unpaid_pending"
                    ? "UNPAID"
                    : draft.payment_status
              }
              onChange={(value) =>
                onDraftChange({ ...draft, payment_status: value })
              }
            />
            <Field
              field={{
                key: "dispatch_route",
                label: "接单路径",
                type: "select",
                options: [
                  ["", "全部路径"],
                  ["STAFF", "客服派单"],
                  ["PUBLIC", "公开接单"],
                ],
              }}
              value={draft.dispatch_route}
              onChange={(value) =>
                onDraftChange({ ...draft, dispatch_route: value })
              }
            />
            <Field
              field={{
                key: "order_kind",
                label: "订单类型",
                type: "select",
                options: [
                  ["", "全部类型"],
                  ["SERVICE", "服务单"],
                  ["GIFT", "礼物单"],
                ],
              }}
              value={draft.order_kind}
              onChange={(value) => onDraftChange({ ...draft, order_kind: value })}
            />
            <Field
              field={{
                key: "aftersale_status",
                label: "售后状态",
                type: "select",
                options: [
                  ["", "全部售后状态"],
                  ["OPEN", "处理中"],
                ],
              }}
              value={
                draft.aftersale_status ||
                (draft.aftersale_open === "1" ? "OPEN" : "")
              }
              onChange={(value) =>
                onDraftChange((old) => ({
                  ...old,
                  aftersale_status: value,
                  aftersale_open: "",
                }))
              }
            />
            <Field
              field={{ key: "created_day", label: "下单日期", type: "date" }}
              value={draft.created_day}
              onChange={(value) => onDraftChange({ ...draft, created_day: value })}
            />
            <Field
              field={{ key: "refund_day", label: "退款日期", type: "date" }}
              value={draft.refund_day}
              onChange={(value) => onDraftChange({ ...draft, refund_day: value })}
            />
          </div>
        </div>
        <div className="admin-filter-group">
          <h3>精确查找</h3>
          <div className="admin-filter-fields">
            {[
              ["order_no", "订单号包含"],
              ["order_no_exact", "完整订单号"],
              ["customer_username", "老板账号"],
              ["customer_nickname", "老板昵称"],
              ["customer_phone", "老板手机号"],
              ["customer_account_id", "老板业务账号 ID"],
            ].map(([key = "", label = ""]) => (
              <Field
                key={key}
                field={{ key: `order-filter-${key}`, label }}
                value={draft[key]}
                onChange={(value) =>
                  onDraftChange((old) => ({ ...old, [key]: value }))
                }
              />
            ))}
          </div>
        </div>
        <div className="admin-filter-group">
          <h3>核对标记</h3>
          <div className="admin-filter-fields">
            {[
              ["overdue_pending", "已超时待接单"],
              ["legacy_team", "旧双陪履约待核对"],
              ["exclude_direct_test", "排除直接支付测试单"],
            ].map(([key = "", label = ""]) => (
              <label key={key} className="flex min-h-10 items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  className="size-4 accent-blue-600"
                  checked={draft[key] === "1"}
                  onChange={(event) =>
                    onDraftChange((old) => ({
                      ...old,
                      [key]: event.target.checked ? "1" : "",
                    }))
                  }
                />
                {label}
              </label>
            ))}
          </div>
        </div>
      </AdminFilters>
      {JSON.stringify(draft) !== JSON.stringify(query) && (
        <p role="status" className="admin-record-draft-note">
          筛选输入已更改，请点击查询更新列表。
        </p>
      )}
    </form>
  )
}
