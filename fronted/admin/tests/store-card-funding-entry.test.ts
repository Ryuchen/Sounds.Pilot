import assert from "node:assert/strict"
import { test } from "node:test"
import {
  buildNavigation,
  navigationDomains,
  searchNavigation,
} from "../src/lib/navigation.ts"
import { pageIntroductions } from "../src/lib/page-introductions.ts"

void test("店存卡收款挂在财务管理资金管理下并可按业务词检索", () => {
  const domain = navigationDomains.find((item) => item.id === "finance")
  const center = domain?.centers.find((item) => item.id === "finance-accounts")
  const feature = center?.features.find(
    (item) => item.path === "store-card-funding",
  )
  assert.ok(feature)
  assert.equal(feature.title, "店存卡收款")
  const visible = buildNavigation(
    (path) => path === "store-card-funding",
  )
  assert.deepEqual(visible.map((item) => item.id), ["finance"])
  assert.deepEqual(
    searchNavigation(visible, "店存卡").map((item) => item.path),
    ["store-card-funding"],
  )
  assert.equal(
    pageIntroductions["store-card-funding"]?.title,
    "店存卡收款",
  )
})

void test("店存卡收款只作为财务管理下的独立入口，不占用新一级导航", () => {
  const domainsWithFeature = navigationDomains.filter((domain) =>
    domain.centers.some((center) =>
      center.features.some((feature) => feature.path === "store-card-funding"),
    ),
  )
  assert.deepEqual(
    domainsWithFeature.map((domain) => domain.id),
    ["finance"],
  )
})
