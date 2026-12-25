/// <reference types="node" />
import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import test, { after } from "node:test"
import { fileURLToPath } from "node:url"
import { createServer } from "vite"

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(async () => {
  await server.close()
})

const { isServiceConsult, providerLimit } = await server.ssrLoadModule(
  "/src/business/commerce.tsx"
)
const { checkoutProviderFields, expectedServiceTerms, fixedRounds } =
  await server.ssrLoadModule("/src/business/checkout.tsx")

const totalPriceDouble = {
  id: 77,
  name: "钓鱼陪玩单 · 双陪",
  price_unit: "小时",
  service_type: "COMPANION",
  purchase_mode: "CONSULT",
  is_addon: false,
  fulfillment_provider_count: 2,
  billing_provider_count: 1,
  unit_price: 10000,
}

test("总价双陪按履约人数判为 2 位", () => {
  assert.equal(providerLimit(totalPriceDouble), 2)
})

test("每人计价双陪仍为 2 位", () => {
  assert.equal(
    providerLimit({ fulfillment_provider_count: 2, billing_provider_count: 2 }),
    2
  )
})

test("单陪为 1 位", () => {
  assert.equal(
    providerLimit({ fulfillment_provider_count: 1, billing_provider_count: 1 }),
    1
  )
})

test("履约人数缺失时回退计价人数", () => {
  assert.equal(providerLimit({ billing_provider_count: 2 }), 2)
  assert.equal(providerLimit(null), 1)
})

test("总价双陪的咨询单可自助下单", () => {
  assert.equal(isServiceConsult(totalPriceDouble), false)
})

test("单陪咨询单和附加项目仍需客服确认", () => {
  assert.equal(
    isServiceConsult({
      purchase_mode: "CONSULT",
      is_addon: false,
      fulfillment_provider_count: 1,
      billing_provider_count: 1,
    }),
    true
  )
  assert.equal(
    isServiceConsult({
      purchase_mode: "DIRECT",
      is_addon: true,
      fulfillment_provider_count: 2,
      billing_provider_count: 1,
    }),
    true
  )
})

test("总价双陪小时套餐固定 1 局", () => {
  assert.equal(fixedRounds(totalPriceDouble), true)
  assert.equal(
    fixedRounds({ ...totalPriceDouble, price_unit: "局" }),
    false
  )
})

test("总价双陪提交两位陪玩，计价口径仍按服务自身", () => {
  assert.deepEqual(checkoutProviderFields([11, 12], 2), {
    provider_ids: [11, 12],
  })
  assert.deepEqual(checkoutProviderFields([11], 1), { provider_id: 11 })
  assert.deepEqual(checkoutProviderFields([], 2), {})
  const expected = expectedServiceTerms(totalPriceDouble, 10000)
  assert.equal(expected.billing_provider_count, 1)
  assert.equal(expected.unit_price, 10000)
})
