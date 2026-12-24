import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const pagesDir = resolve(root, "src/pages")
const financialsDir = resolve(pagesDir, "financials")

const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

test("Financials.tsx stays a thin facade (<50 LOC) with isolated financials/* submodules (.ts/.tsx) and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Financials.tsx"),
    privateSubdir: financialsDir,
    maxFacadeLoc: 50,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: [
      "FinancialHeader",
      "FinancialStats",
      "FinancialSection",
      "ReportsPage",
      "WithdrawalsPage",
      "WithdrawConfig",
      "WalletsPage",
      "RecordsPage",
    ],
  })
  assert.ok(result.privateFiles.length > 0)
})

test("Financials.tsx re-exports all expected public components with identical references", async () => {
  const financialsMod = await server.ssrLoadModule("/src/pages/Financials.tsx")
  const sharedMod = await server.ssrLoadModule("/src/pages/financials/FinancialShared.tsx")
  const reportsMod = await server.ssrLoadModule("/src/pages/financials/ReportsPage.tsx")
  const withdrawalsMod = await server.ssrLoadModule("/src/pages/financials/WithdrawalsPage.tsx")
  const withdrawConfigMod = await server.ssrLoadModule("/src/pages/financials/WithdrawConfig.tsx")
  const walletsMod = await server.ssrLoadModule("/src/pages/financials/WalletsPage.tsx")
  const recordsMod = await server.ssrLoadModule("/src/pages/financials/RecordsPage.tsx")

  const expectedExports = [
    "FinancialHeader",
    "FinancialStats",
    "FinancialSection",
    "ReportsPage",
    "WithdrawalsPage",
    "WithdrawConfig",
    "WalletsPage",
    "RecordsPage",
  ] as const

  for (const name of expectedExports) {
    assert.equal(typeof financialsMod[name], "function", `${name} must be exported as a function`)
  }
  assert.equal(financialsMod.FinancialHeader, sharedMod.FinancialHeader)
  assert.equal(financialsMod.FinancialStats, sharedMod.FinancialStats)
  assert.equal(financialsMod.FinancialSection, sharedMod.FinancialSection)
  assert.equal(financialsMod.ReportsPage, reportsMod.ReportsPage)
  assert.equal(financialsMod.WithdrawalsPage, withdrawalsMod.WithdrawalsPage)
  assert.equal(financialsMod.WithdrawConfig, withdrawConfigMod.WithdrawConfig)
  assert.equal(financialsMod.WalletsPage, walletsMod.WalletsPage)
  assert.equal(financialsMod.RecordsPage, recordsMod.RecordsPage)
})

test("FinancialShared money helpers preserve missing-amount semantics and unit scaling", async () => {
  const { displayCoin, readAmountTotal, coinHundredthsTotal } = await server.ssrLoadModule(
    "/src/pages/financials/FinancialShared.tsx",
  )

  assert.equal(displayCoin(null), "—")
  assert.equal(displayCoin(undefined), "—")
  assert.equal(displayCoin(100), "10")
  assert.equal(readAmountTotal([{ amount: 10 }, { amount: 20 }], "amount"), 30)
  assert.equal(readAmountTotal([{ amount: 10 }, { amount: null }], "amount"), undefined)
  assert.equal(
    coinHundredthsTotal(
      [
        { balance: 10, coin_units_per_coin: 10 },
        { balance: 50, coin_units_per_coin: 100 },
      ],
      "balance",
    ),
    150,
  )
  assert.equal(coinHundredthsTotal([{ balance: 10 }, { balance: undefined }], "balance"), undefined)
})

test("Withdrawal claim helpers and Wallet/Record column builders preserve keys", async () => {
  const { claimState, claimLabel } = await server.ssrLoadModule(
    "/src/pages/financials/WithdrawalDialogs.tsx",
  )
  const { buildWalletColumns } = await server.ssrLoadModule(
    "/src/pages/financials/WalletColumns.tsx",
  )
  const { buildRecordColumns } = await server.ssrLoadModule(
    "/src/pages/financials/RecordColumns.tsx",
  )

  assert.equal(claimState({}), "unknown")
  assert.equal(claimState({ claimed_by_account: null, claim_is_mine: false }), "unclaimed")
  assert.equal(claimState({ claimed_by_account: null, claim_is_mine: true }), "unknown")
  assert.equal(claimState({ claimed_by_account: 7, claim_is_mine: true }), "mine")
  assert.equal(claimState({ claimed_by_account: 8, claim_is_mine: false }), "other")
  assert.equal(claimLabel({ claimed_by_account: 8, claim_is_mine: false, claimed_by_name: "小王" }), "小王已领取")

  const noop = () => {}
  const walletCols = buildWalletColumns({
    hasPerm: () => true,
    fundsLocked: false,
    onNavigate: noop,
    onOperation: noop,
  })
  assert.deepEqual(
    walletCols.map((col: { key: string }) => col.key),
    ["nickname", "balance", "frozen_amount", "total_recharge", "total_gift", "is_active", "actions"],
  )

  assert.deepEqual(
    buildRecordColumns({
      kind: "transactions",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "reference", "operator"],
  )
  assert.deepEqual(
    buildRecordColumns({
      kind: "recharge-records",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "proof", "operator"],
  )
  assert.deepEqual(
    buildRecordColumns({
      kind: "dispose-records",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "reason", "operator", "actions"],
  )
})

test("transaction type labels use TX_TYPE overrides and keep other backend displays", async () => {
  const { TX_TYPE, transactionTypeLabel } = await server.ssrLoadModule(
    "/src/lib/dict.ts",
  )
  assert.equal(TX_TYPE.SHOP_INCOME.label, "门店收入")
  assert.equal(TX_TYPE.DEPOSIT_INCOME.label, "押金收退")
  assert.equal(transactionTypeLabel("SHOP_INCOME", "平台收入"), "门店收入")
  assert.equal(transactionTypeLabel("DEPOSIT_INCOME", "押金收入"), "押金收退")
  assert.equal(
    transactionTypeLabel("EARNINGS_FREEZE", "订单收益冻结"),
    "订单收益冻结",
  )
  assert.equal(transactionTypeLabel("EARNINGS_FREEZE"), "EARNINGS_FREEZE")
  assert.equal(transactionTypeLabel("NEW_TYPE", "新类型"), "新类型")
  assert.equal(transactionTypeLabel("NEW_TYPE"), "NEW_TYPE")
  assert.equal(transactionTypeLabel(undefined, undefined), "—")
})

test("transaction list shows corrected labels and hides only exact system SHOP_INCOME remarks", async () => {
  const { buildRecordColumns } = await server.ssrLoadModule(
    "/src/pages/financials/RecordColumns.tsx",
  )
  const noop = () => {}
  const cols = buildRecordColumns({
    kind: "transactions",
    hasPerm: () => false,
    onViewOriginal: noop,
    onViewDisposeDetail: noop,
    onGiftDecision: noop,
  })
  const identityCol = cols.find((col: { key: string }) => col.key === "identity")
  const referenceCol = cols.find((col: { key: string }) => col.key === "reference")
  const renderIdentity = (row: Record<string, unknown>) =>
    renderToStaticMarkup(identityCol.render(row))
  const renderReference = (row: Record<string, unknown>) =>
    renderToStaticMarkup(referenceCol.render(row))

  const shopIdentity = renderIdentity({
    tx_type: "SHOP_INCOME",
    tx_type_display: "平台收入",
    status: "SUCCESS",
    tx_no: "TX-1",
    username: "shop",
    wallet: 1,
  })
  assert.match(shopIdentity, /门店收入/)
  assert.doesNotMatch(shopIdentity, /平台收入/)
  const depositIdentity = renderIdentity({
    tx_type: "DEPOSIT_INCOME",
    tx_type_display: "押金收入",
    status: "SUCCESS",
    tx_no: "TX-2",
    username: "platform",
    wallet: 2,
  })
  assert.match(depositIdentity, /押金收退/)
  assert.doesNotMatch(depositIdentity, /押金收入/)

  const base = {
    tx_type: "SHOP_INCOME",
    tx_type_display: "平台收入",
    order_no: "SO-1",
    is_reversal: false,
  }
  assert.doesNotMatch(
    renderReference({ ...base, remark: "平台收入：SO-1" }),
    /平台收入：SO-1/,
  )
  assert.doesNotMatch(
    renderReference({ ...base, remark: "礼物平台收入：SO-1" }),
    /礼物平台收入：SO-1/,
  )
  assert.match(
    renderReference({ ...base, remark: "平台收入：SO-1 已核对" }),
    /平台收入：SO-1 已核对/,
  )
  assert.match(
    renderReference({ ...base, remark: "平台收入：SO-10" }),
    /平台收入：SO-10/,
  )
  assert.match(
    renderReference({ ...base, remark: "手工备注" }),
    /手工备注/,
  )
  assert.match(
    renderReference({ ...base, remark: "平台收入：SO-1", is_reversal: true }),
    /平台收入：SO-1/,
  )
  assert.match(
    renderReference({
      ...base,
      order_no: "",
      remark: "平台收入：SO-1",
    }),
    /平台收入：SO-1/,
  )
  assert.match(
    renderReference({
      ...base,
      tx_type: "INCOME",
      remark: "平台收入：SO-1",
    }),
    /平台收入：SO-1/,
  )
})
