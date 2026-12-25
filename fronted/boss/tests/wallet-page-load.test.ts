import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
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
const wallet = await server.ssrLoadModule("/src/business/account.tsx")

after(async () => {
  await server.close()
})

const first = {
  balance: 12000,
  frozen_amount: 3000,
  coin_units_per_coin: 10,
  prepaid_balance: 10000,
  gift_balance: 1500,
  compensation_balance: 500,
  transactions: [{ id: 1, amount: -100 }],
  total: 21,
}

test("流水重读期间保留上一次成功的余额快照", () => {
  const snapshot = wallet.walletOverviewSnapshot(first)
  assert.deepEqual(wallet.retainWalletOverview(null, first), snapshot)
  assert.deepEqual(wallet.retainWalletOverview(snapshot, null), snapshot)
  assert.deepEqual(wallet.retainWalletOverview(snapshot, undefined), snapshot)
  assert.deepEqual(wallet.retainWalletOverview(snapshot, { error: "失败" }), snapshot)
})

test("新流水响应更新余额快照，真实零余额不被当作空数据", () => {
  const previous = wallet.walletOverviewSnapshot(first)
  const zero = { balance: 0, frozen_amount: 0, coin_units_per_coin: 10 }
  assert.deepEqual(wallet.retainWalletOverview(previous, zero), zero)
  assert.deepEqual(wallet.walletOverviewSnapshot(zero), zero)
  assert.equal(wallet.walletOverviewSnapshot({ total: 0, transactions: [] }), null)
})
