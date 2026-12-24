import { Link } from "react-router"
import { Details, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { pendingMixedRefund } from "@/lib/mixed-refund-review"
import { RecordSection as FormSection } from "../OrderRecordVisual"
import {
  pendingOrderCancellation,
  pendingTransfer,
  responsibleStaffNo,
  supportContactName,
} from "./order-helpers"

export function OrderDetailAside({
  orderId,
  row,
  hasPerm,
  onOperation,
}: {
  orderId: number
  row: Row
  hasPerm: (perm: string) => boolean
  onOperation: (kind: string, row: Row) => void
}) {
  const cardName = supportContactName(
    row.support_contact_name_snapshot,
    row.support_contact,
  )
  const staffNo = responsibleStaffNo(row.responsible_staff)
  return (
    <aside className="admin-order-detail-aside">
      <FormSection
        title="当前可执行操作"
        note="提交前重新核对订单与支付状态"
      >
        {" "}
        <div className="flex flex-wrap gap-2">
          {hasPerm("salary:edit") &&
            row.dispatch_route === "STAFF" &&
            ["PAID", "PARTIALLY_REFUNDED"].includes(row.payment_status) && (
              <Button size="sm" variant="outline" asChild>
                <Link to={`/salary-activities?kind=DISPATCH&source_id=${orderId}`}>
                  核实派单业绩
                </Link>
              </Button>
            )}
          {hasPerm("order:dispatch") &&
            row.escort_mode === "DOUBLE" &&
            row.requires_boss_selection === false &&
            row.status === "GRABBED" && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => onOperation("enable-team-evidence", row)}
              >
                启用双方凭证流程
              </Button>
            )}
          {hasPerm("order:dispatch") && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => onOperation("message", row)}
            >
              一键发单
            </Button>
          )}
          {hasPerm("order:dispatch") && row.dispatch_assignment_allowed && (
            <Button size="sm" onClick={() => onOperation("assign", row)}>
              指派陪玩
            </Button>
          )}
          {hasPerm("order:dispatch") &&
            (row.status === "IN_SERVICE" || row.prestart_handoff_available) &&
            !row.service_action_block_reason && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => onOperation("transfer", row)}
              >
                转单
              </Button>
            )}
          {hasPerm("order:dispatch") && pendingTransfer(row.id) && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => onOperation("transfer", row)}
            >
              核对原转单
            </Button>
          )}
          {hasPerm("order:dispatch") && row.status === "GRABBED" && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => onOperation("start", row)}
            >
              开始服务
            </Button>
          )}
          {hasPerm("order:settle") &&
            row.status === "IN_SERVICE" &&
            !row.service_action_block_reason && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => onOperation("complete", row)}
              >
                完成服务
              </Button>
            )}
          {hasPerm("order:cancel") &&
            (row.status === "PENDING" || pendingOrderCancellation(row.id)) && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => onOperation("cancel", row)}
              >
                {pendingOrderCancellation(row.id) ? "核对原取消" : "取消订单"}
              </Button>
            )}
          {hasPerm("order:refund") &&
            ["PAID", "PARTIALLY_REFUNDED"].includes(row.payment_status) && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => onOperation("refund", row)}
              >
                退款试算
              </Button>
            )}
          {hasPerm("order:refund") && pendingMixedRefund(Number(row.id)) && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => onOperation("refund", row)}
            >
              核对原退款
            </Button>
          )}
        </div>
      </FormSection>
      <FormSection title="游戏资料">
        <Details
          data={row}
          fields={[
            ["game_region", "区服"],
            ["game_nickname", "游戏昵称"],
            ["game_uid", "游戏 ID"],
          ]}
        />
      </FormSection>
      <FormSection title="备注与时间">
        <Details
          data={row}
          fields={[
            ["remark", "订单备注"],
            ["aftersale_deadline", "售后截止"],
            ["consumption_confirmed_at", "实销确认"],
          ]}
        />
      </FormSection>
      <FormSection title="负责客服">
        <p>{cardName || staffNo || "未记录客服"}</p>
        {cardName && staffNo && (
          <p className="mt-1 text-xs text-muted-foreground">{staffNo}</p>
        )}
      </FormSection>
    </aside>
  )
}
