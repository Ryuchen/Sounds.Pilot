import assert from "node:assert/strict"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import {
  assertPageDecompositionBoundary,
  collectPageBoundaryViolations,
} from "./page-boundary-helper.ts"
import type { WorkspaceUnit } from "./ts-module-graph.ts"

const virtualRoot = "/virtual/app"
const virtualSrc = `${virtualRoot}/src`
const virtualWorkspaces: readonly WorkspaceUnit[] = [
  {
    name: "virtual-app",
    rootDir: virtualRoot,
    srcDir: virtualSrc,
    aliasPrefix: "@/",
  },
]

function buildValidVirtualSources(): Map<string, string> {
  return new Map<string, string>([
    [
      `${virtualSrc}/App.tsx`,
      [
        `import OrdersPage, { type OrderStatus } from "@/pages/Orders"`,
        `import { SupportPage } from "./pages/Support"`,
        `export const App = () => [OrdersPage, SupportPage] as const`,
        `export type AppOrderStatus = OrderStatus`,
      ].join("\n"),
    ],
    [
      `${virtualSrc}/pages/Orders.tsx`,
      [
        `export type { OrderStatus } from "@pilot/shared"`,
        `export { default } from "./orders/OrdersPage"`,
      ].join("\n"),
    ],
    [
      `${virtualSrc}/pages/orders/OrdersPage.tsx`,
      [
        `import { formatOrderLabel } from "./order-helpers"`,
        `export default function OrdersPage() { return formatOrderLabel("ORD-1") }`,
      ].join("\n"),
    ],
    [
      `${virtualSrc}/pages/orders/order-helpers.ts`,
      `export const formatOrderLabel = (no: string) => no.trim()\n`,
    ],
    [
      `${virtualSrc}/pages/Support.tsx`,
      `export { SupportPage } from "./support/SupportPage"\n`,
    ],
    [
      `${virtualSrc}/pages/support/SupportPage.tsx`,
      `export function SupportPage() { return "ok" }\n`,
    ],
  ])
}

test("positive: adding new .ts and .tsx helpers or reorganizing private submodules passes", () => {
  const sources = buildValidVirtualSources()
  // Add a brand-new .ts helper and .tsx subcomponent inside private subdir, plus an internal cross-import
  sources.set(
    `${virtualSrc}/pages/support/support-formatters.ts`,
    `export const formatTicketTitle = (s: string) => s.toUpperCase()\n`,
  )
  sources.set(
    `${virtualSrc}/pages/support/SupportBadge.tsx`,
    [
      `import { formatTicketTitle } from "./support-formatters"`,
      `export function SupportBadge() { return formatTicketTitle("open") }`,
    ].join("\n"),
  )
  sources.set(
    `${virtualSrc}/pages/support/SupportPage.tsx`,
    [
      `import { SupportBadge } from "./SupportBadge"`,
      `export function SupportPage() { return SupportBadge() }`,
    ].join("\n"),
  )

  const supportResult = assertPageDecompositionBoundary({
    facadeFile: `${virtualSrc}/pages/Support.tsx`,
    privateSubdir: `${virtualSrc}/pages/support`,
    maxFacadeLoc: 50,
    expectedValueExports: ["SupportPage"],
    workspaces: virtualWorkspaces,
    sources,
  })
  assert.deepEqual(supportResult.privateFiles, [
    `${virtualSrc}/pages/support/SupportBadge.tsx`,
    `${virtualSrc}/pages/support/SupportPage.tsx`,
    `${virtualSrc}/pages/support/support-formatters.ts`,
  ])

  const ordersResult = assertPageDecompositionBoundary({
    facadeFile: `${virtualSrc}/pages/Orders.tsx`,
    privateSubdir: `${virtualSrc}/pages/orders`,
    maxFacadeLoc: 60,
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: ["OrderStatus"],
    workspaces: virtualWorkspaces,
    sources,
  })
  assert.deepEqual(ordersResult.facadeValueExports, ["default"])
  assert.deepEqual(ordersResult.facadeTypeExports, ["OrderStatus"])
})

test("positive: filesystem scanner covers newly added .ts and .tsx files in temp directory", () => {
  const tempRoot = mkdtempSync(join(tmpdir(), "pilot-boundary-"))
  try {
    const srcDir = join(tempRoot, "src")
    const pagesDir = join(srcDir, "pages")
    const financialsDir = join(pagesDir, "financials")
    mkdirSync(financialsDir, { recursive: true })

    writeFileSync(
      join(srcDir, "App.tsx"),
      `import { ReportsPage } from "@/pages/Financials"\nexport const App = () => ReportsPage\n`,
    )
    writeFileSync(
      join(pagesDir, "Financials.tsx"),
      `export { ReportsPage } from "./financials/ReportsPage"\n`,
    )
    writeFileSync(
      join(financialsDir, "ReportsPage.tsx"),
      `import { sumCoins } from "./ledger-utils"\nexport const ReportsPage = () => sumCoins([1, 2])\n`,
    )
    writeFileSync(
      join(financialsDir, "ledger-utils.ts"),
      `export const sumCoins = (xs: number[]) => xs.reduce((a, b) => a + b, 0)\n`,
    )

    const result = assertPageDecompositionBoundary({
      facadeFile: join(pagesDir, "Financials.tsx"),
      privateSubdir: financialsDir,
      maxFacadeLoc: 50,
      expectedValueExports: ["ReportsPage"],
      workspaces: [{ name: "temp", rootDir: tempRoot, srcDir, aliasPrefix: "@/" }],
    })
    assert.deepEqual(result.privateFiles, [
      join(financialsDir, "ReportsPage.tsx"),
      join(financialsDir, "ledger-utils.ts"),
    ])
  } finally {
    rmSync(tempRoot, { recursive: true, force: true })
  }
})

test("negative: bloated facade or missing required public export fails", () => {
  // 1a. Bloated facade exceeding maxFacadeLoc AND defining inline function
  const bloatedSources = buildValidVirtualSources()
  bloatedSources.set(
    `${virtualSrc}/pages/Support.tsx`,
    [
      `export { SupportPage } from "./support/SupportPage"`,
      `export function InlineHelper() { return 1 }`,
      ...Array.from({ length: 60 }, (_, idx) => `const line${idx} = ${idx}`),
    ].join("\n"),
  )
  const bloated = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Support.tsx`,
    privateSubdir: `${virtualSrc}/pages/support`,
    maxFacadeLoc: 50,
    expectedValueExports: ["SupportPage"],
    workspaces: virtualWorkspaces,
    sources: bloatedSources,
  })
  assert.ok(
    bloated.violations.some((v) => v.includes("< 50 LOC")),
    `expected LOC violation, got: ${bloated.violations.join("; ")}`,
  )
  assert.ok(
    bloated.violations.some((v) => v.includes("pure re-export facade")),
    `expected non-export statement violation, got: ${bloated.violations.join("; ")}`,
  )

  // 1b. Runtime re-export from @pilot/shared (even when @pilot/shared exists in sources) fails
  const runtimeSharedSources = buildValidVirtualSources()
  runtimeSharedSources.set(
    `${virtualSrc}/pages/Orders.tsx`,
    [
      `export { enumLabel } from "@pilot/shared"`,
      `export { default } from "./orders/OrdersPage"`,
    ].join("\n"),
  )
  const runtimeShared = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Orders.tsx`,
    privateSubdir: `${virtualSrc}/pages/orders`,
    maxFacadeLoc: 60,
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: [],
    workspaces: virtualWorkspaces,
    sources: runtimeSharedSources,
  })
  assert.ok(
    runtimeShared.violations.some((v) => v.includes("only re-export types")),
    `expected type-only shared re-export violation, got: ${runtimeShared.violations.join("; ")}`,
  )

  // 1c. Removing a required public value or type export fails
  const missingExportSources = buildValidVirtualSources()
  missingExportSources.set(
    `${virtualSrc}/pages/Orders.tsx`,
    `// dropped OrderStatus and default export\nexport const placeholder = true\n`,
  )
  assert.throws(
    () =>
      assertPageDecompositionBoundary({
        facadeFile: `${virtualSrc}/pages/Orders.tsx`,
        privateSubdir: `${virtualSrc}/pages/orders`,
        maxFacadeLoc: 60,
        allowedSharedTypeModules: ["@pilot/shared"],
        expectedValueExports: ["default"],
        expectedTypeExports: ["OrderStatus"],
        workspaces: virtualWorkspaces,
        sources: missingExportSources,
      }),
    /missing required public value export "default"[\s\S]*missing required public type export "OrderStatus"/,
  )
})

test("negative: external caller bypassing facade into private subdir internals fails", () => {
  // 2a. Relative import bypassing facade
  const relativeBypass = buildValidVirtualSources()
  relativeBypass.set(
    `${virtualSrc}/pages/OtherPage.tsx`,
    `import { formatOrderLabel } from "./orders/order-helpers"\nexport const OtherPage = () => formatOrderLabel("x")\n`,
  )
  const relResult = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Orders.tsx`,
    privateSubdir: `${virtualSrc}/pages/orders`,
    maxFacadeLoc: 60,
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: ["OrderStatus"],
    workspaces: virtualWorkspaces,
    sources: relativeBypass,
  })
  assert.ok(
    relResult.violations.some((v) => v.includes("OtherPage.tsx") && v.includes("order-helpers.ts")),
    `expected external bypass violation for relative import, got: ${relResult.violations.join("; ")}`,
  )

  // 2b. Alias (@/), dynamic import(), and type-only import bypassing facade
  const aliasAndDynamicBypass = buildValidVirtualSources()
  aliasAndDynamicBypass.set(
    `${virtualSrc}/App.tsx`,
    [
      `import { SupportPage } from "@/pages/support/SupportPage"`,
      `export const loadOrders = () => import("./pages/orders/OrdersPage")`,
      `export const App = () => SupportPage`,
    ].join("\n"),
  )
  const supportBypass = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Support.tsx`,
    privateSubdir: `${virtualSrc}/pages/support`,
    maxFacadeLoc: 50,
    expectedValueExports: ["SupportPage"],
    workspaces: virtualWorkspaces,
    sources: aliasAndDynamicBypass,
  })
  assert.ok(
    supportBypass.violations.some((v) => v.includes("App.tsx") && v.includes("SupportPage.tsx")),
    `expected @/ alias bypass violation, got: ${supportBypass.violations.join("; ")}`,
  )

  const ordersDynamicBypass = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Orders.tsx`,
    privateSubdir: `${virtualSrc}/pages/orders`,
    maxFacadeLoc: 60,
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: ["OrderStatus"],
    workspaces: virtualWorkspaces,
    sources: aliasAndDynamicBypass,
  })
  assert.ok(
    ordersDynamicBypass.violations.some((v) => v.includes("App.tsx") && v.includes("OrdersPage.tsx")),
    `expected dynamic import bypass violation, got: ${ordersDynamicBypass.violations.join("; ")}`,
  )
})

test("negative: runtime cycles and oversized or eslint-disabled private .ts/.tsx files fail", () => {
  const brokenPrivateSources = buildValidVirtualSources()
  brokenPrivateSources.set(
    `${virtualSrc}/pages/orders/order-helpers.ts`,
    [
      `// eslint-disable-next-line @typescript-eslint/no-explicit-any`,
      `import OrdersPage from "./OrdersPage"`,
      `export const formatOrderLabel = (no: string) => String(OrdersPage) + no`,
    ].join("\n"),
  )

  const result = collectPageBoundaryViolations({
    facadeFile: `${virtualSrc}/pages/Orders.tsx`,
    privateSubdir: `${virtualSrc}/pages/orders`,
    maxFacadeLoc: 60,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: ["OrderStatus"],
    workspaces: virtualWorkspaces,
    sources: brokenPrivateSources,
  })
  assert.ok(
    result.violations.some((v) => v.includes("eslint-disable")),
    `expected eslint-disable violation on .ts file, got: ${result.violations.join("; ")}`,
  )
  assert.ok(
    result.violations.some((v) => v.includes("Runtime dependency cycle detected")),
    `expected runtime cycle violation, got: ${result.violations.join("; ")}`,
  )
})
