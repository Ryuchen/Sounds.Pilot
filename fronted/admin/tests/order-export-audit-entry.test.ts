import assert from "node:assert/strict"
import { test } from "node:test"
import {
  buildNavigation,
  navigationDomains,
  searchNavigation,
} from "../src/lib/navigation.ts"
import { pageIntroductions } from "../src/lib/page-introductions.ts"

void test("订单导出审计挂在既有日志管理下并可按业务词检索", () => {
  const domain = navigationDomains.find((item) => item.id === "system")
  const center = domain?.centers.find((item) => item.id === "system-audit")
  const feature = center?.features.find(
    (item) => item.path === "order-export-audit",
  )
  assert.ok(feature)
  assert.equal(feature.title, "订单导出审计")
  assert.deepEqual(center.features.map((item) => item.path), [
    "audit-logs",
    "order-export-audit",
  ])
  const visible = buildNavigation(
    (path) => path === "order-export-audit",
  )
  assert.deepEqual(
    searchNavigation(visible, "导出凭证").map((item) => item.path),
    ["order-export-audit"],
  )
  assert.equal(
    pageIntroductions["order-export-audit"]?.title,
    "订单导出审计",
  )
})

void test("订单导出审计只作为现有日志中心的独立入口，不占用新一级导航", () => {
  const domainsWithFeature = navigationDomains.filter((domain) =>
    domain.centers.some((center) =>
      center.features.some((feature) => feature.path === "order-export-audit"),
    ),
  )
  assert.deepEqual(
    domainsWithFeature.map((domain) => domain.id),
    ["system"],
  )
})
