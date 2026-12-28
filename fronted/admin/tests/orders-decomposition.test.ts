import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const pagesDir = resolve(root, "src/pages")
const ordersDir = resolve(pagesDir, "orders")

const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  ssr: { noExternal: ["react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

const { MemoryRouter } = await server.ssrLoadModule("react-router")

const ordersMod = await server.ssrLoadModule("/src/pages/Orders.tsx")
const ordersPageMod = await server.ssrLoadModule("/src/pages/orders/OrdersPage.tsx")
const helpersMod = await server.ssrLoadModule("/src/pages/orders/order-helpers.ts")
const transferHelpersMod = await server.ssrLoadModule("/src/pages/orders/order-transfer-helpers.ts")
const columnsMod = await server.ssrLoadModule("/src/pages/orders/OrderColumns.tsx")
const asideMod = await server.ssrLoadModule("/src/pages/orders/OrderDetailAside.tsx")
const aftersaleLogsMod = await server.ssrLoadModule("/src/pages/orders/OrderAftersaleAndLogSections.tsx")
const labelsMod = await server.ssrLoadModule("/src/lib/labels.ts")

test("Orders.tsx stays a thin facade (<60 LOC) with isolated orders/* submodules (.ts/.tsx) and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Orders.tsx"),
    privateSubdir: ordersDir,
    maxFacadeLoc: 60,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: ["default"],
    expectedTypeExports: ["OrderStatus", "PaymentStatus"],
  })
  assert.ok(result.privateFiles.length > 0)
})

test("Orders.tsx preserves default export identity, @pilot/shared contract, and status-log copy", () => {
  const source = readFileSync(resolve(pagesDir, "Orders.tsx"), "utf8")
  assert.match(source, /from\s+["']@pilot\/shared["']/)
  assert.equal(typeof ordersMod.default, "function")
  assert.equal(ordersMod.default, ordersPageMod.default)
  assert.deepEqual(Object.keys(ordersMod), ["default"])
  assert.equal(labelsMod.enumLabel("PENDING"), "待处理")
})

test("order-helpers query normalization, filter count, queue lock, and unknown error detection", () => {
  assert.deepEqual(
    helpersMod.orderQuery({
      keyword: "abc",
      order_status: "GRABBED",
      find_order: "ORD-1001",
      aftersale_status: "OPEN",
      detail: "42",
      dispatch: "quick",
    }),
    {
      keyword: "abc",
      status: "GRABBED",
      order_no_exact: "ORD-1001",
      aftersale_open: "1",
    },
  )

  assert.deepEqual(helpersMod.orderQuery({ queue: "paid_pending" }), {
    status: "PENDING",
    payment_status: "PAID",
  })
  assert.deepEqual(helpersMod.orderQuery({ queue: "unpaid_pending" }), {
    status: "PENDING",
    payment_status: "UNPAID",
  })
  assert.deepEqual(helpersMod.orderQuery({ queue: "staff_dispatch" }), {
    actionable_staff: "1",
  })

  assert.equal(
    helpersMod.countActiveOrderFilters({
      keyword: "test",
      order_status: "PENDING",
      queue: "paid_pending",
      detail: "1",
      dispatch: "quick",
      page: "2",
      page_size: "20",
      payment_status: "PAID",
      overdue_pending: "1",
      legacy_team: false,
      created_day: "",
    }),
    2,
  )

  assert.equal(helpersMod.isQueueLockedStatus("paid_pending"), true)
  assert.equal(helpersMod.isQueueLockedStatus("unpaid_pending"), true)
  assert.equal(helpersMod.isQueueLockedStatus("staff_dispatch"), false)
  assert.equal(helpersMod.isQueueLockedStatus(""), false)

  assert.equal(helpersMod.orderCancellationPath(77), "/admin/orders/77/cancel/")
  assert.equal(helpersMod.transferPath(77), "/admin/orders/77/transfer/")

  assert.equal(helpersMod.isUnknownNetworkOrServerError(new Error("network")), true)
  assert.equal(helpersMod.isUnknownNetworkOrServerError({ status: 502 }), true)
  assert.equal(helpersMod.isUnknownNetworkOrServerError({ status: 500 }), true)
  assert.equal(helpersMod.isUnknownNetworkOrServerError({ status: 409 }), false)
  assert.equal(helpersMod.isUnknownNetworkOrServerError({ status: 403 }), false)
})

test("OrderColumns preserves column keys and enforces row-action authority gates", () => {
  const noop = () => {}
  const pendingPaidRow = {
    id: 10,
    entity_no: "ORD-10",
    created_at: "2026-12-01T10:00:00Z",
    customer_name: "老板甲",
    customer_username: "boss_a",
    service_name_snapshot: "护航单",
    game_rounds: 1,
    escort_mode_display: "单陪",
    amount: 1000,
    coin_units_per_coin: 10,
    status: "PENDING",
    payment_status: "PAID",
    payment_status_display: "已支付",
    dispatch_route: "STAFF",
    dispatch_assignment_allowed: true,
    settlement_status: "WAITING",
  }

  const fullCols = columnsMod.buildOrderColumns({
    hasPerm: () => true,
    onSelectDetail: noop,
    onOperation: noop,
  })
  assert.deepEqual(
    fullCols.map((col: { key: string }) => col.key),
    [
      "order_no",
      "customer_name",
      "service_name_snapshot",
      "amount",
      "status",
      "payment_status",
      "dispatch_route",
      "support_contact_name_snapshot",
      "settlement_status",
      "actions",
    ],
  )

  const fullActionsCol = fullCols.find((c: { key: string }) => c.key === "actions")
  const fullHtml = renderToStaticMarkup(fullActionsCol.render(pendingPaidRow))
  assert.match(fullHtml, />详情/)
  assert.match(fullHtml, />派单</)
  assert.match(fullHtml, />取消</)
  assert.match(fullHtml, />退款</)

  const readOnlyCols = columnsMod.buildOrderColumns({
    hasPerm: () => false,
    onSelectDetail: noop,
    onOperation: noop,
  })
  const readOnlyHtml = renderToStaticMarkup(
    readOnlyCols.find((c: { key: string }) => c.key === "actions").render(pendingPaidRow),
  )
  assert.match(readOnlyHtml, />详情/)
  assert.doesNotMatch(readOnlyHtml, />派单</)
  assert.doesNotMatch(readOnlyHtml, />取消</)
  assert.doesNotMatch(readOnlyHtml, />退款</)

  const inServiceUnpaidHtml = renderToStaticMarkup(
    fullActionsCol.render({
      ...pendingPaidRow,
      status: "IN_SERVICE",
      payment_status: "UNPAID",
      dispatch_assignment_allowed: false,
    }),
  )
  assert.match(inServiceUnpaidHtml, />详情/)
  assert.doesNotMatch(inServiceUnpaidHtml, />派单</)
  assert.doesNotMatch(inServiceUnpaidHtml, />取消</)
  assert.doesNotMatch(inServiceUnpaidHtml, />退款</)
})

test("OrderDetailAside and OrderAftersaleAndLogSections gate actions by authority and keep status-log copy", () => {
  const noop = () => {}
  const baseOrder = {
    id: 55,
    status: "IN_SERVICE",
    payment_status: "PAID",
    dispatch_route: "STAFF",
    prestart_handoff_available: false,
    created_at: "2026-12-01T10:00:00Z",
    aftersales: [
      {
        id: 9,
        status: "OPEN",
        created_at: "2026-12-01T11:00:00Z",
        reason: "超时协商",
        affected_provider_account_ids: [],
      },
    ],
    logs: [
      {
        id: 1,
        action_display: "创建订单",
        from_status: "PENDING",
        to_status: "GRABBED",
        operator_name: "客服小张",
        created_at: "2026-12-01T10:05:00Z",
      },
    ],
  }

  const allPermsHtml = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(asideMod.OrderDetailAside, {
        orderId: 55,
        row: baseOrder,
        hasPerm: () => true,
        onOperation: noop,
      }),
    ),
  )
  assert.match(allPermsHtml, /核实派单业绩/)
  assert.doesNotMatch(allPermsHtml, /一键发单/)
  assert.match(allPermsHtml, /转单/)
  assert.match(allPermsHtml, /完成服务/)
  assert.match(allPermsHtml, /退款试算/)

  const blockedHtml = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(asideMod.OrderDetailAside, {
        orderId: 55,
        row: { ...baseOrder, service_action_block_reason: "存在未完结的售后工单" },
        hasPerm: () => true,
        onOperation: noop,
      }),
    ),
  )
  assert.doesNotMatch(blockedHtml, />转单</)
  assert.doesNotMatch(blockedHtml, />完成服务</)

  const noPermsHtml = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(asideMod.OrderDetailAside, {
        orderId: 55,
        row: baseOrder,
        hasPerm: () => false,
        onOperation: noop,
      }),
    ),
  )
  assert.doesNotMatch(noPermsHtml, /核实派单业绩/)
  assert.doesNotMatch(noPermsHtml, /一键发单/)
  assert.doesNotMatch(noPermsHtml, /退款试算/)
  assert.match(noPermsHtml, /游戏资料/)

  const logsAndAftersaleHtml = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(aftersaleLogsMod.OrderAftersaleAndLogSections, {
        row: baseOrder,
        authRevision: 1,
        hasPerm: (perm: string) => perm === "order:refund",
        onOperation: noop,
      }),
    ),
  )
  assert.match(logsAndAftersaleHtml, /待处理 · → 已接单 · 客服小张/)
  assert.match(logsAndAftersaleHtml, />退款并结案</)
  assert.doesNotMatch(logsAndAftersaleHtml, />登记协商售后</)
  assert.doesNotMatch(logsAndAftersaleHtml, />处理完成</)
})

test("order-transfer-helpers enforce input validation, snapshot staleness guards, and payload encoding", () => {
  assert.throws(
    () =>
      transferHelpersMod.validateTransferInputs({
        selected: [{ split_type: "PERCENT", split_value: 101, penalty: 0 }],
        integerPenalty: false,
      }),
    /保留比例须为 0–100 整数/,
  )

  assert.throws(
    () =>
      transferHelpersMod.validateTransferInputs({
        selected: [{ split_type: "FIXED", split_value: 12.34, penalty: 0 }],
        integerPenalty: false,
      }),
    /最多一位小数/,
  )

  assert.throws(
    () =>
      transferHelpersMod.validateTransferInputs({
        selected: [{ split_type: "PERCENT", split_value: 50, penalty: 1.5 }],
        integerPenalty: true,
      }),
    /非负整数/,
  )

  assert.throws(
    () =>
      transferHelpersMod.validateTransferLatestSnapshot({
        order: { id: 1, coin_units_per_coin: 10 },
        latest: { id: 1, coin_units_per_coin: 100 },
        selected: [{ provider: 2, penalty: 1 }],
        beforeStart: false,
        hasPenalty: true,
        needsMinimumReview: false,
        needsOriginalAgreement: false,
      }),
    /钱包记账单位已变化/,
  )

  assert.throws(
    () =>
      transferHelpersMod.validateTransferLatestSnapshot({
        order: { id: 1, coin_units_per_coin: 10 },
        latest: {
          id: 1,
          status: "IN_SERVICE",
          service_action_block_reason: "售后锁定中",
          providers: [],
        },
        selected: [{ provider: 2, penalty: 0 }],
        beforeStart: false,
        hasPenalty: false,
        needsMinimumReview: false,
        needsOriginalAgreement: false,
      }),
    /售后锁定中/,
  )

  const payload = transferHelpersMod.buildTransferBasePayload({
    reason: "  临时换人  ",
    selected: [
      {
        provider: 11,
        new_provider_id: 22,
        split_type: "FIXED",
        split_value: 12.5,
        penalty: 3,
        original_retained: "50",
        original_transferred: "50",
        original_agreement: "  双方确认平分  ",
      },
    ],
    needsMinimumReview: true,
    minimumChoice: "LEVEL",
    minimumLevel: "4",
    originalRequirement: " 金牌及以上 ",
    minimumEvidence: " 聊天截图留存 ",
    needsOriginalAgreement: true,
    precisePenalty: true,
  })
  assert.deepEqual(payload, {
    reason: "临时换人",
    legacy_minimum_review: {
      choice: "LEVEL",
      level_id: 4,
      original_requirement: "金牌及以上",
      evidence: "聊天截图留存",
    },
    transfers: [
      {
        old_provider_id: 11,
        new_provider_id: 22,
        split_type: "FIXED",
        split_value: 125,
        penalty_amount: 300,
        original_share: {
          retained: 500,
          transferred: 500,
          agreement: "双方确认平分",
        },
      },
    ],
  })
})
