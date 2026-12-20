/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { orderLifecycle, paymentStatusLabel } from "@pilot/shared"
import { statuses } from "./provider.ts"

void test("provider statuses map preserves PENDING=待处理 and provider-specific labels", () => {
  assert.equal(statuses.PENDING, "待处理")
  assert.equal(statuses.GRABBED, "已接单")
  assert.equal(statuses.IN_SERVICE, "服务中")
  assert.equal(statuses.COMPLETED, "已完成")
  assert.equal(statuses.CANCELLED, "已取消")
  assert.equal(statuses.CONFIRMED, "已确认")
  assert.equal(statuses.REJECTED, "已退回")
  assert.equal(statuses.APPROVED, "已通过")
  assert.equal(statuses.CONVERTED, "已转订单")
  assert.equal(statuses.EXPIRED, "已过期")
  assert.equal(statuses.DRAFT, "待提交")
  assert.equal(statuses.SELECTED, "曾被选中")
  assert.equal(statuses.WITHDRAWN, "已撤回")
  assert.equal(statuses.NOT_SELECTED, "未被选中")
  assert.equal(statuses.WAITING, "待结算")
  assert.equal(statuses.SETTLED, "已结算")
})

void test("provider order badge renders orderLifecycle status labels (PENDING=待接单)", () => {
  assert.equal(orderLifecycle({ status: "PENDING" }).status, "待接单")
  assert.equal(orderLifecycle({ status: "GRABBED" }).status, "已接单")
  assert.equal(orderLifecycle({ status: "IN_SERVICE" }).status, "服务中")
  assert.equal(orderLifecycle({ status: "COMPLETED" }).status, "已完成")
  assert.equal(orderLifecycle({ status: "CANCELLED" }).status, "已取消")
})

void test("provider order detail payment labels preserve 未支付/已支付/部分退款/已退款", () => {
  assert.equal(paymentStatusLabel("UNPAID", "provider", "UNPAID"), "未支付")
  assert.equal(paymentStatusLabel("PAID", "provider", "PAID"), "已支付")
  assert.equal(paymentStatusLabel("PARTIALLY_REFUNDED", "provider", "PARTIALLY_REFUNDED"), "部分退款")
  assert.equal(paymentStatusLabel("REFUNDED", "provider", "REFUNDED"), "已退款")
  assert.equal(paymentStatusLabel("OTHER", "provider", "OTHER"), "OTHER")
})
