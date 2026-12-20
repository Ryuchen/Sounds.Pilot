import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

import {
  ORDER_PAYMENTS,
  ORDER_STATES,
  orderStatusText,
  paymentStatusText,
  type OrderStatus,
  type PaymentStatus,
} from "@pilot/shared"

const dictMod = await server.ssrLoadModule("/src/lib/dict.ts")
const labelsMod = await server.ssrLoadModule("/src/lib/labels.ts")
const statusMod = await server.ssrLoadModule("/src/components/Status.tsx")
const platformOrdersMod = await server.ssrLoadModule("/src/lib/platform-orders.ts")

test("admin dict.ts removed duplicate ORDER_STATUS/PAYMENT_STATUS and admin order surfaces consume @pilot/shared", () => {
  assert.equal("ORDER_STATUS" in dictMod, false)
  assert.equal("PAYMENT_STATUS" in dictMod, false)
  assert.deepEqual(
    Object.fromEntries(
      (Object.keys(ORDER_STATES) as OrderStatus[]).map((k) => [k, orderStatusText(k, "admin")]),
    ),
    {
      PENDING: "待接单",
      GRABBED: "已接单",
      IN_SERVICE: "服务中",
      COMPLETED: "已完成",
      CANCELLED: "已取消",
    },
  )
  assert.deepEqual(
    Object.fromEntries(
      (Object.keys(ORDER_PAYMENTS) as PaymentStatus[]).map((k) => [k, paymentStatusText(k, "admin")]),
    ),
    {
      UNPAID: "未支付",
      PAID: "已支付",
      PARTIALLY_REFUNDED: "部分退款",
      REFUNDED: "已退款",
    },
  )
})

test("admin labels.ts enumLabel preserves PENDING=待处理 and order/payment labels", () => {
  assert.equal(labelsMod.enumLabel("PENDING"), "待处理")
  assert.equal(labelsMod.enumLabel("GRABBED"), "已接单")
  assert.equal(labelsMod.enumLabel("IN_SERVICE"), "服务中")
  assert.equal(labelsMod.enumLabel("COMPLETED"), "已完成")
  assert.equal(labelsMod.enumLabel("CANCELLED"), "已取消")
  assert.equal(labelsMod.enumLabel("UNPAID"), "未支付")
  assert.equal(labelsMod.enumLabel("PAID"), "已支付")
  assert.equal(labelsMod.enumLabel("PARTIALLY_REFUNDED"), "部分退款")
  assert.equal(labelsMod.enumLabel("REFUNDED"), "已退款")
  assert.equal(labelsMod.enumLabel("STAFF"), "客服派单")
  assert.equal(labelsMod.enumLabel("PUBLIC"), "公开接单")
})

test("admin Status component preserves default and explicit-label rendering contracts", () => {
  const renderStatus = (props: Record<string, unknown>) => {
    const html = renderToStaticMarkup(createElement(statusMod.Status, props))
    const match = html.match(/<span>([^<]*)<\/span>/)
    return match?.[1] ?? ""
  }

  // Generic badge fallback (used across claims, reports, withdrawals, etc.)
  assert.equal(renderStatus({ value: "PENDING" }), "待处理")
  assert.equal(renderStatus({ value: "GRABBED" }), "已接单")
  assert.equal(renderStatus({ value: "IN_SERVICE" }), "服务中")
  assert.equal(renderStatus({ value: "COMPLETED" }), "已完成")
  assert.equal(renderStatus({ value: "CANCELLED" }), "已取消")
  assert.equal(renderStatus({ value: "UNPAID" }), "未支付")
  assert.equal(renderStatus({ value: "PAID" }), "已支付")
  assert.equal(renderStatus({ value: "PARTIALLY_REFUNDED" }), "部分退款")
  assert.equal(renderStatus({ value: "REFUNDED" }), "已退款")
  assert.equal(renderStatus({ value: null }), "未读取")

  // Explicit order label override (used by Orders.tsx, Dashboard.tsx, PlatformOrders.tsx)
  assert.equal(renderStatus({ value: "PENDING", label: "待接单" }), "待接单")
})

test("admin platform-orders.ts preserves PLATFORM_ORDER_STATUS_LABELS and PLATFORM_PAYMENT_STATUS_LABELS", () => {
  assert.deepEqual(platformOrdersMod.PLATFORM_ORDER_STATUS_LABELS, {
    PENDING: "待接单",
    GRABBED: "已接单",
    IN_SERVICE: "服务中",
    COMPLETED: "已完成",
    CANCELLED: "已取消",
  })
  assert.deepEqual(platformOrdersMod.PLATFORM_PAYMENT_STATUS_LABELS, {
    UNPAID: "未支付",
    PAID: "已支付",
    PARTIALLY_REFUNDED: "部分退款",
    REFUNDED: "已退款",
  })
})
