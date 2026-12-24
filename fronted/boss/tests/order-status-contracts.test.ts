import assert from "node:assert/strict"
import { register } from "node:module"
import test from "node:test"
import { bossOrderStatusText, orderStatusLabel, paymentStatusLabel } from "@pilot/shared"

register("./alias-hooks.mjs", import.meta.url)
const { label } = await import("../src/business/ui.tsx")

test("boss ui.tsx label preserves role-specific UNPAID=待支付确认 and PENDING=待处理", () => {
  assert.equal(label("PENDING"), "待处理")
  assert.equal(label("GRABBED"), "已接单")
  assert.equal(label("IN_SERVICE"), "服务中")
  assert.equal(label("COMPLETED"), "已完成")
  assert.equal(label("CANCELLED"), "已取消")
  assert.equal(label("UNPAID"), "待支付确认")
  assert.equal(label("PAID"), "已支付")
  assert.equal(label("PARTIALLY_REFUNDED"), "部分退款")
  assert.equal(label("REFUNDED"), "已退款")
  assert.equal(label("CONFIRMED"), "已确认")
  assert.equal(label("REJECTED"), "已拒绝")
  assert.equal(label("EXPIRED"), "已过期")
  assert.equal(label("CONVERTED"), "已成单")
  assert.equal(label("FULFILLING"), "交付中")
  assert.equal(label("OPEN"), "处理中")
  assert.equal(label("UNKNOWN_CODE"), "UNKNOWN_CODE")
})

test("boss order statusText contract preserves 待接单, 等待客服安排, 支付状态待核对 and 已到接单期限，等待处理", () => {
  const statusText = (order: Record<string, unknown>) =>
    bossOrderStatusText(
      order,
      orderStatusLabel(String(order.status || ""), "boss", String(order.status || "")),
    )
  const paymentText = (order: Record<string, unknown>) =>
    order.fully_waived === true
      ? "已全额免单"
      : paymentStatusLabel(String(order.payment_status || ""), "boss", String(order.payment_status || ""))

  assert.equal(statusText({ status: "PENDING", payment_status: "UNPAID" }), "支付状态待核对")
  assert.equal(
    statusText({ status: "PENDING", payment_status: "PAID", payment_display: { kind: "DIRECT_TEST" } }),
    "支付状态待核对",
  )
  assert.equal(
    statusText({ status: "PENDING", payment_status: "PAID", pending_deadline_expired: true }),
    "已到接单期限，等待处理",
  )
  assert.equal(
    statusText({ status: "PENDING", payment_status: "PAID", dispatch_route: "STAFF" }),
    "等待客服安排",
  )
  assert.equal(
    statusText({ status: "PENDING", payment_status: "PAID", dispatch_route: "PUBLIC" }),
    "待接单",
  )
  assert.equal(statusText({ status: "GRABBED", payment_status: "PAID" }), "已接单")
  assert.equal(statusText({ status: "IN_SERVICE", payment_status: "PAID" }), "服务中")
  assert.equal(statusText({ status: "COMPLETED", payment_status: "PAID" }), "已完成")
  assert.equal(statusText({ status: "CANCELLED", payment_status: "REFUNDED" }), "已取消")

  assert.equal(paymentText({ payment_status: "UNPAID" }), "待支付确认")
  assert.equal(paymentText({ payment_status: "PAID" }), "已支付")
  assert.equal(paymentText({ payment_status: "PARTIALLY_REFUNDED" }), "部分退款")
  assert.equal(paymentText({ payment_status: "REFUNDED" }), "已退款")
  assert.equal(paymentText({ payment_status: "PAID", fully_waived: true }), "已全额免单")
})
