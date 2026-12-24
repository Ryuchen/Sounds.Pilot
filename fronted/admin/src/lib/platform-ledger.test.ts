/// <reference types="node" />
import assert from "node:assert/strict"
import { test } from "node:test"
import type { PlatformProfile } from "./platform-session.ts"
import {
  formatLedgerFeeCoins,
  formatLedgerMoney,
  formatLedgerRatio,
  ledgerRequestPath,
  parsePlatformLedger,
  parsePlatformServiceFeeReport,
  platformLedgerAccess,
  platformLedgerScopeMatches,
  validLedgerMonth,
} from "./platform-ledger.ts"

const MONTH = "2026-11"
const ACCOUNT_A = "11111111-1111-4111-8111-111111111111"
const ACCOUNT_B = "22222222-2222-4222-8222-222222222222"

function profile(grants: PlatformProfile["grants"]): PlatformProfile {
  return {
    id: ACCOUNT_A,
    username: "ledger-test",
    identity_type: "platform",
    grants,
    capabilities: [],
  }
}

function operating(overrides: Record<string, unknown> = {}) {
  return {
    complete: true,
    paid_consumption_fen: 1500,
    refunded_consumption_fen: 100,
    net_consumption_fen: 1400,
    total_cost_fen: 1200,
    profit_fen: 200,
    unknown_cost_order_ids: [],
    revenue_review_order_ids: [],
    points_refund_review_order_ids: [],
    unknown_referral_order_ids: [],
    invalid_continuation_reward_ids: [],
    salary_unconfirmed_months: [],
    ...overrides,
  }
}

function ledgerStore(
  slug: string,
  name: string,
  overrides: Record<string, unknown> = {},
) {
  return { slug, name, status: "OK", operating: operating(), ...overrides }
}

function feeValues(
  accrued: number,
  reversed: number,
  overrides: Record<string, unknown> = {},
) {
  return {
    month: MONTH,
    status: "VERIFIED",
    coin_units_per_coin: 100,
    accrued_coin_hundredths: accrued,
    reversed_coin_hundredths: reversed,
    accrued_coins: Math.floor(accrued / 100),
    reversed_coins: Math.floor(reversed / 100),
    net_coin_hundredths: accrued - reversed,
    net_coins: Math.floor((accrued - reversed) / 100),
    verified_accrued_coin_hundredths: accrued,
    verified_reversed_coin_hundredths: reversed,
    pending_accrual_order_ids: [],
    pending_refund_order_ids: [],
    snapshot_changed: false,
    ...overrides,
  }
}

function feeStore(
  slug: string,
  name: string,
  accrued: number,
  reversed: number,
  overrides: Record<string, unknown> = {},
) {
  return {
    slug,
    name,
    status: "VERIFIED",
    fees: feeValues(accrued, reversed),
    ...overrides,
  }
}

function feeReport(
  stores: Array<{
    slug: string
    name: string
    status: string
    fees: Record<string, unknown> | null
  }>,
  overrides: Record<string, unknown> = {},
) {
  let accrued = 0
  let reversed = 0
  for (const store of stores) {
    const fees = store.fees
    if (!fees) continue
    const accruedValue = fees.accrued_coin_hundredths
    const reversedValue = fees.reversed_coin_hundredths
    if (typeof accruedValue === "number") accrued += accruedValue
    if (typeof reversedValue === "number") reversed += reversedValue
  }
  return {
    month: MONTH,
    status: "VERIFIED",
    coin_units_per_coin: 100,
    stores,
    accrued_coin_hundredths: accrued,
    reversed_coin_hundredths: reversed,
    net_coin_hundredths: accrued - reversed,
    net_coins: Math.floor((accrued - reversed) / 100),
    ...overrides,
  }
}

function ledgerPayload(overrides: Record<string, unknown> = {}) {
  return {
    month: MONTH,
    currency: "CNY",
    stores: [ledgerStore("shenglang", "声浪")],
    platform_salary_confirmed_fen: 5000,
    platform_service_fee: feeReport([feeStore("shenglang", "声浪", 256, 0)]),
    platform_salary_supplement_fen: 5000,
    platform_salary_roster_recorded: true,
    platform_salary_missing_plans: [],
    platform_salary_unconfirmed_accounts: [],
    platform_salary_period_closed: true,
    complete: true,
    total_cost_fen: 6200,
    profit_fen: -4800,
    roi: -4800 / 6200,
    ...overrides,
  }
}

void test("按真实角色授权选择 ledger 或 service-fees，单次只走对应接口", () => {
  assert.equal(
    platformLedgerAccess(profile([{ role: "FINANCE", scope_slug: "*" }])),
    "ledger",
  )
  assert.equal(
    platformLedgerAccess(profile([{ role: "SUPER_ADMIN", scope_slug: "*" }])),
    "ledger",
  )
  assert.equal(
    platformLedgerAccess(profile([{ role: "FINANCE", scope_slug: "shenglang" }])),
    "service-fees",
  )
  assert.equal(
    platformLedgerAccess(profile([
      { role: "SUPER_ADMIN", scope_slug: "shenglang" },
    ])),
    "service-fees",
  )
  assert.equal(
    platformLedgerAccess(profile([{ role: "ORDER_VIEWER", scope_slug: "*" }])),
    "none",
  )
  assert.equal(
    platformLedgerAccess(profile([
      { role: "ORDER_VIEWER", scope_slug: "*" },
      { role: "FINANCE", scope_slug: "xinan" },
    ])),
    "service-fees",
  )
  assert.equal(
    platformLedgerAccess(profile([
      { role: "FINANCE", scope_slug: "*" },
      { role: "FINANCE", scope_slug: "xinan" },
    ])),
    "ledger",
  )
  assert.equal(
    ledgerRequestPath("ledger", MONTH),
    "ledger?month=2026-11",
  )
  assert.equal(
    ledgerRequestPath("service-fees", MONTH),
    "service-fees?month=2026-11",
  )
  assert.equal(validLedgerMonth("2026-11"), true)
  assert.equal(validLedgerMonth("2026-13"), false)
  assert.equal(validLedgerMonth("2026-1"), false)
  assert.throws(() => ledgerRequestPath("ledger", "2026-13"), /YYYY-MM/)
})

void test("待核对金额与真实零分开展示，服务费按店币百分位向下取整", () => {
  assert.equal(formatLedgerMoney(null), "待核对")
  assert.equal(formatLedgerMoney(0), "¥0.00")
  assert.equal(formatLedgerMoney(2560), "¥25.60")
  assert.equal(formatLedgerFeeCoins(null), "待核对")
  assert.equal(formatLedgerFeeCoins(0), "0 店币")
  assert.equal(formatLedgerFeeCoins(256), "2 店币")
  assert.equal(formatLedgerFeeCoins(768), "7 店币")
  assert.equal(formatLedgerRatio(null, false), "待核对")
  assert.equal(formatLedgerRatio(null, true), "暂不可计算")
  assert.equal(formatLedgerRatio(0, true), "0.00%")
  assert.equal(formatLedgerRatio(-0.5, true), "-50.00%")
})

void test("严格解析服务费报告并保留已核门店金额与待核对字段", () => {
  const report = parsePlatformServiceFeeReport(
    feeReport([
      feeStore("shenglang", "声浪", 256, 0),
      feeStore("xinan", "兴安", 512, 0),
    ]),
    MONTH,
  )
  assert.equal(report.status, "VERIFIED")
  assert.equal(report.coinUnitsPerCoin, 100)
  assert.equal(report.netCoinHundredths, 768)
  assert.equal(report.netCoins, 7)
  assert.deepEqual(
    report.stores.map((store) => [store.slug, store.fees?.netCoinHundredths]),
    [
      ["shenglang", 256],
      ["xinan", 512],
    ],
  )

  const empty = parsePlatformServiceFeeReport(
    feeReport([], {
      accrued_coin_hundredths: 0,
      reversed_coin_hundredths: 0,
      net_coin_hundredths: 0,
      net_coins: 0,
    }),
    MONTH,
  )
  assert.equal(empty.netCoinHundredths, 0)
  assert.equal(empty.stores.length, 0)

  const review = parsePlatformServiceFeeReport(
    feeReport(
      [
        feeStore("shenglang", "声浪", 256, 0),
        {
          slug: "xinan",
          name: "兴安",
          status: "REVIEW",
          fees: feeValues(512, 0, {
            status: "REVIEW",
            reversed_coin_hundredths: null,
            reversed_coins: null,
            net_coin_hundredths: null,
            net_coins: null,
            verified_accrued_coin_hundredths: 512,
            verified_reversed_coin_hundredths: null,
            pending_refund_order_ids: [12],
          }),
        },
      ],
      {
        status: "REVIEW",
        accrued_coin_hundredths: null,
        reversed_coin_hundredths: null,
        net_coin_hundredths: null,
        net_coins: null,
      },
    ),
    MONTH,
  )
  assert.equal(review.status, "REVIEW")
  assert.equal(review.netCoinHundredths, null)
  assert.equal(review.netCoins, null)
  const xinan = review.stores[1]
  assert.equal(xinan?.status, "REVIEW")
  assert.equal(xinan?.fees?.verifiedAccruedCoinHundredths, 512)
  assert.deepEqual(xinan?.fees?.pendingRefundOrderIds, [12])
})

void test("严格解析平台总账并保留公共工资只计一次与待核对空值", () => {
  const ledger = parsePlatformLedger(ledgerPayload(), MONTH)
  assert.equal(ledger.month, MONTH)
  assert.equal(ledger.currency, "CNY")
  assert.equal(ledger.complete, true)
  assert.equal(ledger.platformSalaryConfirmedFen, 5000)
  assert.equal(ledger.platformSalarySupplementFen, 5000)
  assert.equal(ledger.totalCostFen, 6200)
  assert.equal(ledger.profitFen, -4800)
  assert.equal(ledger.roi, -4800 / 6200)
  assert.equal(ledger.platformServiceFee.netCoinHundredths, 256)
  assert.equal(
    ledger.stores[0]?.operating?.unknownCostOrderIds.length,
    0,
  )
  assert.equal(platformLedgerScopeMatches(ledger), true)

  const emptyDirectory = parsePlatformLedger(
    ledgerPayload({
      stores: [],
      platform_service_fee: feeReport([], {
        accrued_coin_hundredths: 0,
        reversed_coin_hundredths: 0,
        net_coin_hundredths: 0,
        net_coins: 0,
      }),
      platform_salary_confirmed_fen: 0,
      platform_salary_supplement_fen: 0,
      platform_salary_roster_recorded: false,
      platform_salary_period_closed: false,
      complete: false,
      total_cost_fen: null,
      profit_fen: null,
      roi: null,
    }),
    MONTH,
  )
  assert.equal(emptyDirectory.complete, false)
  assert.equal(emptyDirectory.totalCostFen, null)
  assert.equal(emptyDirectory.profitFen, null)
  assert.equal(emptyDirectory.roi, null)
  assert.equal(emptyDirectory.platformServiceFee.netCoinHundredths, 0)

  const review = parsePlatformLedger(
    ledgerPayload({
      stores: [
        ledgerStore("shenglang", "声浪", {
          status: "INCOMPLETE",
          operating: operating({
            complete: false,
            total_cost_fen: null,
            profit_fen: null,
            unknown_cost_order_ids: [7],
          }),
        }),
        {
          slug: "xinan",
          name: "兴安",
          status: "UNAVAILABLE",
          operating: null,
        },
      ],
      platform_service_fee: feeReport(
        [feeStore("shenglang", "声浪", 256, 0)],
        {
          status: "REVIEW",
          accrued_coin_hundredths: null,
          reversed_coin_hundredths: null,
          net_coin_hundredths: null,
          net_coins: null,
        },
      ),
      platform_salary_roster_recorded: true,
      platform_salary_missing_plans: [ACCOUNT_B],
      platform_salary_unconfirmed_accounts: [ACCOUNT_A],
      platform_salary_period_closed: false,
      complete: false,
      total_cost_fen: null,
      profit_fen: null,
      roi: null,
    }),
    MONTH,
  )
  assert.equal(review.complete, false)
  assert.equal(review.totalCostFen, null)
  assert.equal(review.profitFen, null)
  assert.equal(review.platformSalaryPeriodClosed, false)
  assert.deepEqual(review.platformSalaryMissingPlans, [ACCOUNT_B])
  assert.deepEqual(review.platformSalaryUnconfirmedAccounts, [ACCOUNT_A])
  assert.equal(review.stores[0]?.operating?.complete, false)
  assert.deepEqual(review.stores[0]?.operating?.unknownCostOrderIds, [7])
  assert.equal(review.stores[1]?.operating, null)
  assert.equal(platformLedgerScopeMatches(review), false)

  const directoryDrift = parsePlatformLedger(
    ledgerPayload({
      stores: [],
      platform_service_fee: feeReport(
        [feeStore("shenglang", "声浪", 256, 0)],
        {
          status: "REVIEW",
          accrued_coin_hundredths: null,
          reversed_coin_hundredths: null,
          net_coin_hundredths: null,
          net_coins: null,
        },
      ),
      platform_salary_roster_recorded: false,
      platform_salary_period_closed: false,
      platform_salary_confirmed_fen: 0,
      platform_salary_supplement_fen: 0,
      complete: false,
      total_cost_fen: null,
      profit_fen: null,
      roi: null,
    }),
    MONTH,
  )
  assert.equal(directoryDrift.platformServiceFee.status, "REVIEW")
  assert.equal(directoryDrift.platformServiceFee.netCoinHundredths, null)
  assert.equal(platformLedgerScopeMatches(directoryDrift), false)
})

void test("拒绝格式、单位、身份或零值替代待核对的响应", () => {
  const invalidServiceFees: unknown[] = [
    null,
    {},
    feeReport([], { month: "2026-10" }),
    feeReport([], { coin_units_per_coin: 10 }),
    feeReport([], {
      status: "REVIEW",
      accrued_coin_hundredths: 0,
      reversed_coin_hundredths: 0,
      net_coin_hundredths: 0,
      net_coins: 0,
    }),
    feeReport([feeStore("shenglang", "声浪", 256, 0)], {
      status: "VERIFIED",
      stores: [
        {
          slug: "shenglang",
          name: "声浪",
          status: "REVIEW",
          fees: feeValues(256, 0, {
            status: "REVIEW",
            net_coin_hundredths: 0,
          }),
        },
      ],
    }),
    feeReport([
      { slug: "shenglang", name: "声浪", status: "REVIEW", fees: null },
    ]),
    feeReport([
      feeStore("shenglang", "声浪", 256, 0),
      feeStore("shenglang", "重复", 256, 0),
    ]),
  ]
  for (const value of invalidServiceFees) {
    assert.throws(() => parsePlatformServiceFeeReport(value, MONTH), /格式异常/)
  }

  const invalidLedgers: unknown[] = [
    null,
    ledgerPayload({ month: "2026-10" }),
    ledgerPayload({ currency: "USD" }),
    ledgerPayload({ complete: false, total_cost_fen: 0, profit_fen: 0, roi: 0 }),
    ledgerPayload({ complete: true, total_cost_fen: null }),
    ledgerPayload({ platform_salary_confirmed_fen: -1 }),
    ledgerPayload({ platform_salary_missing_plans: ["not-a-uuid"] }),
    ledgerPayload({ platform_salary_confirmed_fen: undefined }),
    ledgerPayload({
      stores: [
        ledgerStore("shenglang", "声浪", {
          operating: operating({ complete: false, total_cost_fen: 0 }),
        }),
      ],
    }),
    ledgerPayload({
      stores: [
        ledgerStore("shenglang", "声浪", { status: "OK", operating: null }),
      ],
    }),
    ledgerPayload({
      stores: [
        ledgerStore("shenglang", "声浪", { status: "UNAVAILABLE" }),
      ],
    }),
  ]
  for (const value of invalidLedgers) {
    assert.throws(() => parsePlatformLedger(value, MONTH), /格式异常/)
  }
})
