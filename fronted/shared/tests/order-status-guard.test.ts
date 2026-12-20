import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { walkSourceFiles } from "./source-files.ts"
import {
  BOSS_ORDER_PAYMENTS,
  ORDER_PAYMENTS,
  ORDER_STATES,
  orderStatusText,
  paymentStatusText,
  type OrderStatus,
  type OrderSurface,
  type PaymentStatus,
} from "../src/order-lifecycle.ts"

const here = dirname(fileURLToPath(import.meta.url))
const frontedDir = resolve(here, "../..")
const apps = ["admin", "boss", "provider"] as const

test("authoritative order-lifecycle helpers cover every OrderStatus and PaymentStatus on all surfaces", () => {
  const surfaces: OrderSurface[] = ["shared", "admin", "boss", "provider"]
  const statuses = Object.keys(ORDER_STATES) as OrderStatus[]
  const payments = Object.keys(ORDER_PAYMENTS) as PaymentStatus[]

  for (const surface of surfaces) {
    for (const status of statuses) {
      assert.equal(orderStatusText(status, surface), ORDER_STATES[status])
    }
    for (const payment of payments) {
      assert.equal(
        paymentStatusText(payment, surface),
        surface === "boss" ? BOSS_ORDER_PAYMENTS[payment] : ORDER_PAYMENTS[payment],
      )
    }
  }
})

test("app sources source order and payment status dictionaries from @pilot/shared", () => {
  const dictSource = readFileSync(resolve(frontedDir, "admin/src/lib/dict.ts"), "utf8")
  assert.equal(/\bexport\s+const\s+(?:ORDER_STATUS|PAYMENT_STATUS)\b/.test(dictSource), false)

  const expectedSharedConsumers = [
    "admin/src/lib/labels.ts",
    "admin/src/components/Status.tsx",
    "admin/src/lib/platform-orders.ts",
    "admin/src/pages/Orders.tsx",
    "admin/src/pages/Dashboard.tsx",
    "boss/src/business/ui.tsx",
    "boss/src/business/orders.tsx",
    "provider/src/lib/provider.ts",
    "provider/src/pages/Orders.tsx",
  ]

  for (const relPath of expectedSharedConsumers) {
    const source = readFileSync(resolve(frontedDir, relPath), "utf8")
    assert.match(
      source,
      /from\s+["']@pilot\/shared["']/,
      `${relPath} must import order status contracts from @pilot/shared`,
    )
  }

  // Guard against reintroducing standalone duplicate order/payment status maps in app source files.
  const duplicateOrderMap = /GRABBED:\s*(?:\{\s*label:\s*)?["']已接单["'][\s\S]{0,160}IN_SERVICE:\s*(?:\{\s*label:\s*)?["']服务中["'][\s\S]{0,160}COMPLETED:\s*(?:\{\s*label:\s*)?["']已完成["']/
  const duplicatePaymentMap = /UNPAID:\s*(?:\{\s*label:\s*)?["'](?:未支付|待支付确认)["'][\s\S]{0,160}PARTIALLY_REFUNDED:\s*(?:\{\s*label:\s*)?["']部分退款["'][\s\S]{0,160}REFUNDED:\s*(?:\{\s*label:\s*)?["']已退款["']/

  for (const app of apps) {
    for (const filePath of walkSourceFiles(resolve(frontedDir, app, "src"))) {
      const source = readFileSync(filePath, "utf8")
      assert.equal(
        duplicateOrderMap.test(source),
        false,
        `${filePath} must not redefine a duplicate order-status map; use @pilot/shared`,
      )
      assert.equal(
        duplicatePaymentMap.test(source),
        false,
        `${filePath} must not redefine a duplicate payment-status map; use @pilot/shared`,
      )
    }
  }
})
