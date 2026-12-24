/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createReservationRequest } from "@pilot/shared"
import { createServer } from "vite"
import { assertPageDecompositionBoundary } from "../../../shared/tests/page-boundary-helper.ts"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..")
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

type OrdersBarrelModule = {
  RefundSummary: unknown
  OrdersPage: unknown
  ApplicationsPage: unknown
  ApplicationDetailPage: unknown
  ReservationsPage: unknown
}

const routerMod = (await server.ssrLoadModule("react-router")) as {
  MemoryRouter: typeof import("react-router").MemoryRouter
}
const ordersMod = (await server.ssrLoadModule(
  "/src/pages/Orders.tsx",
)) as OrdersBarrelModule
const refundMod = (await server.ssrLoadModule(
  "/src/pages/orders/RefundSummary.tsx",
)) as typeof import("../pages/orders/RefundSummary.tsx")
const posterMod = (await server.ssrLoadModule(
  "/src/pages/orders/OrderGamePoster.tsx",
)) as typeof import("../pages/orders/OrderGamePoster.tsx")
const orderCardMod = (await server.ssrLoadModule(
  "/src/pages/orders/ProviderOrderCard.tsx",
)) as typeof import("../pages/orders/ProviderOrderCard.tsx")
const sidebarMod = (await server.ssrLoadModule(
  "/src/pages/orders/OrdersSidebar.tsx",
)) as typeof import("../pages/orders/OrdersSidebar.tsx")
const ordersPageMod = (await server.ssrLoadModule(
  "/src/pages/orders/OrdersPage.tsx",
)) as typeof import("../pages/orders/OrdersPage.tsx")
const appsPageMod = (await server.ssrLoadModule(
  "/src/pages/orders/ApplicationsPage.tsx",
)) as typeof import("../pages/orders/ApplicationsPage.tsx")
const appDetailMod = (await server.ssrLoadModule(
  "/src/pages/orders/ApplicationDetailPage.tsx",
)) as typeof import("../pages/orders/ApplicationDetailPage.tsx")
const reservationsMod = (await server.ssrLoadModule(
  "/src/pages/orders/ReservationsPage.tsx",
)) as typeof import("../pages/orders/ReservationsPage.tsx")
const helpersMod = (await server.ssrLoadModule(
  "/src/pages/orders/order-helpers.ts",
)) as typeof import("../pages/orders/order-helpers.ts")

void test("Orders.tsx stays a thin facade (<60 LOC) with isolated orders/* submodules (.ts/.tsx) and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Orders.tsx"),
    privateSubdir: ordersDir,
    maxFacadeLoc: 60,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    allowedSharedTypeModules: ["@pilot/shared"],
    expectedValueExports: [
      "RefundSummary",
      "OrdersPage",
      "ApplicationsPage",
      "ApplicationDetailPage",
      "ReservationsPage",
    ],
    expectedTypeExports: ["OrderStatus", "PaymentStatus"],
  })
  assert.ok(result.privateFiles.length > 0)
})

void test("Orders.tsx preserves all public export identities and @pilot/shared status contract", () => {
  const source = readFileSync(resolve(pagesDir, "Orders.tsx"), "utf8")
  assert.match(source, /from\s+["']@pilot\/shared["']/)
  assert.deepEqual(Object.keys(ordersMod).sort(), [
    "ApplicationDetailPage",
    "ApplicationsPage",
    "OrdersPage",
    "RefundSummary",
    "ReservationsPage",
  ])
  assert.equal(ordersMod.RefundSummary, refundMod.RefundSummary)
  assert.equal(ordersMod.OrdersPage, ordersPageMod.OrdersPage)
  assert.equal(ordersMod.ApplicationsPage, appsPageMod.ApplicationsPage)
  assert.equal(ordersMod.ApplicationDetailPage, appDetailMod.ApplicationDetailPage)
  assert.equal(ordersMod.ReservationsPage, reservationsMod.ReservationsPage)
})

void test("order-helpers lock tabs, application status, pool filter, list request, departure notice, and report relevance", () => {
  assert.deepEqual(
    helpersMod.ORDER_TABS.map((t) => [t.id, t.label]),
    [
      ["pending", "抢单池"],
      ["grabbed", "已接单"],
      ["in_progress", "服务中"],
      ["completed", "已完成"],
      ["cancelled", "已取消"],
    ],
  )
  assert.equal(helpersMod.resolveOrderTab("pending"), "pending")
  assert.equal(helpersMod.resolveOrderTab("unknown_tab"), "grabbed")

  assert.equal(
    helpersMod.formatApplicationMembers({
      id: 1,
      status: "PENDING",
      ready: false,
      is_partner: false,
      partner_confirmed: false,
      members: [
        { id: 1, nickname: "阿星", level: "金牌" },
        "小北 · 银牌",
      ],
    }),
    "阿星 · 金牌 + 小北 · 银牌",
  )

  assert.equal(
    helpersMod.getApplicationStatusLabel({
      id: 1,
      status: "SELECTED",
      ready: true,
      is_partner: false,
      partner_confirmed: true,
      members: [],
    }),
    "曾被选中",
  )
  assert.equal(
    helpersMod.getApplicationStatusLabel({
      id: 2,
      status: "PENDING",
      registration_ended: true,
      ready: false,
      is_partner: false,
      partner_confirmed: false,
      members: ["A"],
    }),
    "报名已结束",
  )
  assert.equal(
    helpersMod.getApplicationStatusLabel({
      id: 3,
      status: "PENDING",
      ready: false,
      is_partner: true,
      partner_confirmed: false,
      members: ["A", "B"],
    }),
    "等待你确认",
  )
  assert.equal(
    helpersMod.getApplicationStatusLabel({
      id: 4,
      status: "PENDING",
      ready: false,
      is_partner: false,
      partner_confirmed: false,
      members: ["A", "B"],
    }),
    "等待队友确认",
  )
  assert.equal(
    helpersMod.getApplicationStatusLabel({
      id: 5,
      status: "PENDING",
      ready: true,
      is_partner: false,
      partner_confirmed: true,
      members: ["A", "B"],
    }),
    "等待老板选择",
  )

  const poolOrders = [
    {
      id: 1,
      order_no: "ORD-1001",
      status: "PENDING",
      amount: 1000,
      expected_income: 800,
      game_rounds: 1,
      service_name_snapshot: "三角洲护航",
      customer: { nickname: "老板甲" },
    },
    {
      id: 2,
      order_no: "ORD-1002",
      status: "PENDING",
      amount: 1000,
      expected_income: 800,
      game_rounds: 1,
      service: { name: "金铲铲陪玩", game_category_name: "金铲铲" },
      customer: { nickname: "老板乙" },
    },
  ]
  assert.deepEqual(
    helpersMod.filterPendingPoolOrders(poolOrders, "三角洲").map((o) => o.id),
    [1],
  )
  assert.deepEqual(
    helpersMod.filterPendingPoolOrders(poolOrders, "老板乙").map((o) => o.id),
    [2],
  )

  assert.deepEqual(
    helpersMod.buildOrderListRequest({
      focus: "42",
      activeTab: "grabbed",
      page: 2,
      query: "x",
    }),
    { kind: "focus", path: "/orders/orders/42/" },
  )
  assert.deepEqual(
    helpersMod.buildOrderListRequest({
      focus: null,
      activeTab: "pending",
      page: 1,
      query: "",
    }),
    { kind: "pool", path: "/orders/orders/?status=pending&role=provider" },
  )
  assert.deepEqual(
    helpersMod.buildOrderListRequest({
      focus: null,
      activeTab: "completed",
      page: 3,
      query: "ORD 99",
    }),
    {
      kind: "page",
      path: "/orders/orders/?status=completed&role=provider&page=3&page_size=20&q=ORD%2099",
    },
  )

  assert.equal(
    helpersMod.getOrderDepartureNotice({
      id: 1,
      order_no: "O1",
      status: "IN_SERVICE",
      amount: 100,
      expected_income: 80,
      game_rounds: 1,
      my_assignment_released: true,
      my_assignment_departure: "TRANSFERRED",
      my_assignment_settled: true,
    }),
    "本人已转出本单 · 个人份额已结算，以钱包为准",
  )
  assert.equal(
    helpersMod.getOrderDepartureNotice({
      id: 1,
      order_no: "O1",
      status: "CANCELLED",
      amount: 100,
      expected_income: 80,
      game_rounds: 1,
      my_assignment_released: true,
      my_assignment_departure: "REJECTED",
      my_assignment_settled: false,
    }),
    "本人已拒单 · 个人收益以钱包流水为准",
  )

  assert.equal(
    helpersMod.isOrderReportRelevant(
      {
        id: 1,
        order_no: "O1",
        status: "COMPLETED",
        amount: 100,
        expected_income: 80,
        game_rounds: 1,
        is_gift_snapshot: true,
        can_operate: true,
      },
      10,
    ),
    false,
  )
  assert.equal(
    helpersMod.isOrderReportRelevant(
      {
        id: 1,
        order_no: "O1",
        status: "COMPLETED",
        amount: 100,
        expected_income: 80,
        game_rounds: 1,
        participants: [{ id: 10, nickname: "陪玩" }],
      },
      10,
    ),
    true,
  )
})

void test("order-helpers lock transfer segment validation, confirm guards, action copy, and API action executor", async () => {
  const baseOrder = {
    id: 88,
    order_no: "ORD-88",
    status: "IN_SERVICE",
    amount: 500,
    expected_income: 400,
    game_rounds: 1,
  }

  assert.throws(
    () =>
      helpersMod.findPendingTransferSegment({
        ...baseOrder,
        my_participation_segments: [
          {
            id: 1,
            accepted_at: "2026-12-01T10:00:00Z",
            started_at: "2026-12-01T10:05:00Z",
            released_at: null,
            is_service_transfer: true,
          },
        ],
      }),
    /转入记录已变化/,
  )

  assert.equal(
    helpersMod.findPendingTransferSegment({
      ...baseOrder,
      my_participation_segments: [
        {
          id: 77,
          accepted_at: "2026-12-01T10:00:00Z",
          started_at: null,
          released_at: null,
          is_service_transfer: true,
        },
      ],
    }).id,
    77,
  )

  assert.equal(
    helpersMod.getOrderActionCopy({
      kind: "withdraw",
      order: baseOrder,
      requestId: "req-1",
    }).confirmVariant,
    "destructive",
  )
  assert.equal(
    helpersMod.getOrderActionCopy({
      kind: "grab",
      order: { ...baseOrder, requires_boss_selection: true },
      requestId: "req-2",
    }).title,
    "报名抢单",
  )

  assert.equal(
    helpersMod.isOrderActionConfirmDisabled({
      action: {
        kind: "grab",
        order: {
          ...baseOrder,
          requires_boss_selection: true,
          required_team_size: 2,
          audition_recordings_required: true,
        },
        requestId: "req-3",
      },
      teammateLoading: false,
      recordingBusy: false,
      recording: 12,
      partner: "",
      file: null,
    }),
    true,
  )

  const calls: { path: string; method: string; data: unknown }[] = []
  const stubPost = async (
    path: string,
    init: { method: "POST"; data: unknown },
  ) => {
    calls.push({ path, method: init.method, data: init.data })
    return { ok: true }
  }

  const grabNotice = await helpersMod.executeProviderOrderAction({
    action: {
      kind: "grab",
      order: {
        ...baseOrder,
        requires_boss_selection: true,
        audition_recordings_required: true,
      },
      requestId: "grab-req-1",
    },
    needsTeam: true,
    recording: 9,
    partner: "33",
    file: null,
    post: stubPost,
  })
  assert.equal(grabNotice, "报名已提交，请关注老板选择与队友确认。")
  assert.deepEqual(calls[0], {
    path: "/orders/orders/88/grab/",
    method: "POST",
    data: {
      team_size: 2,
      recording_id: 9,
      partner_id: 33,
      client_request_id: "grab-req-1",
    },
  })

  const transferNotice = await helpersMod.executeProviderOrderAction({
    action: {
      kind: "transfer_start",
      order: {
        ...baseOrder,
        my_participation_segments: [
          {
            id: 501,
            accepted_at: "2026-12-01T10:00:00Z",
            started_at: null,
            released_at: null,
            is_service_transfer: true,
          },
        ],
      },
      requestId: "fulfill-req-1",
    },
    needsTeam: false,
    recording: null,
    partner: "",
    file: new File(["img"], "entry.png", { type: "image/png" }),
    post: stubPost,
  })
  assert.equal(transferNotice, "本次入队已记录。")
  assert.equal(calls[1]?.path, "/orders/orders/88/participation-start/")
  assert.ok(calls[1]?.data instanceof FormData)
  assert.equal((calls[1]?.data as FormData).get("segment_id"), "501")
  assert.equal(
    (calls[1]?.data as FormData).get("client_request_id"),
    "fulfill-req-1",
  )

  const intent = createReservationRequest({
    role: "provider",
    accountId: "1",
    action: "confirm",
    reservationId: 10,
    payload: { reason: "" },
  })
  assert.equal(
    helpersMod.isReservationRequestBlocked({ intent, error: "" }),
    false,
  )
  assert.equal(
    helpersMod.isReservationRequestBlocked({
      intent: { ...intent, review: true },
      error: "",
    }),
    true,
  )
  assert.equal(
    helpersMod.isReservationRequestBlocked({
      intent: null,
      error: "存储异常",
    }),
    true,
  )
})

void test("SSR rendering preserves RefundSummary, OrderGamePoster, ProviderOrderCard, and OrdersSidebar markup", () => {
  const refundHtml = renderToStaticMarkup(
    createElement(refundMod.RefundSummary, {
      refund: {
        amount: 510,
        coin_units_per_coin: 10,
        income_coin_units_per_coin: 10,
        remaining_amount: 1990,
        recovered_amount: 260,
        records: [{ id: 12, rounding_to_store_amount: 10 }],
      },
    }),
  )
  assert.match(refundHtml, /退款与个人收益核对/)
  assert.match(refundHtml, /已退老板 51/)
  assert.match(refundHtml, /本人服务收益追回：26/)
  assert.match(refundHtml, /退款 #12 · 本人承担的取整差额归门店 1/)

  const posterHtml = renderToStaticMarkup(
    createElement(posterMod.OrderGamePoster, {
      order: {
        id: 1,
        order_no: "ORD-1",
        status: "GRABBED",
        amount: 1000,
        expected_income: 800,
        game_rounds: 2,
        quantity_unit: "小时",
        game_region: "QQ区",
        game_nickname: "无敌战神",
        service: { name: "双排上分", game_category_name: "三角洲行动" },
      },
    }),
  )
  assert.match(posterHtml, /data-testid="order-game-poster"/)
  assert.match(posterHtml, /双排上分/)
  assert.match(posterHtml, /三角洲行动/)
  assert.match(posterHtml, /QQ区 · 无敌战神/)

  const cardHtml = renderToStaticMarkup(
    createElement(
      routerMod.MemoryRouter,
      null,
      createElement(orderCardMod.ProviderOrderCard, {
        order: {
          id: 9,
          order_no: "ORD-9",
          status: "PENDING",
          amount: 1000,
          expected_income: 800,
          game_rounds: 1,
          requires_boss_selection: true,
          allowed_actions: ["GRAB"],
          service: { name: "娱乐匹配" },
          customer: { nickname: "老板丙" },
        },
        userId: 5,
        statsData: null,
        busy: false,
        onSelectDetail: () => {},
        onOpenAction: () => {},
      }),
    ),
  )
  assert.match(cardHtml, /ORD-9/)
  assert.match(cardHtml, /娱乐匹配/)
  assert.match(cardHtml, />报名抢单</)
  assert.match(cardHtml, />咨询客服</)

  const refundedCardHtml = renderToStaticMarkup(
    createElement(
      routerMod.MemoryRouter,
      null,
      createElement(orderCardMod.ProviderOrderCard, {
        order: {
          id: 10,
          order_no: "ORD-10",
          status: "COMPLETED",
          payment_status: "PARTIALLY_REFUNDED",
          amount: 1000,
          expected_income: 800,
          game_rounds: 5,
          quantity_unit: "局",
          my_assignment_released: false,
          report_entry: {
            available: false,
            reason:
              "订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看",
          },
        },
        userId: 5,
        statsData: null,
        busy: false,
        onSelectDetail: () => {},
        onOpenAction: () => {},
      }),
    ),
  )
  assert.match(refundedCardHtml, /查看报单记录/)
  assert.match(refundedCardHtml, /href="\/reports\?order=10"/)
  assert.match(refundedCardHtml, /已有报单可在报单记录中查看/)
  assert.doesNotMatch(refundedCardHtml, /查看\/创建报单/)

  const sidebarHtml = renderToStaticMarkup(
    createElement(
      routerMod.MemoryRouter,
      null,
      createElement(sidebarMod.OrdersSidebar, {
        upcomingData: [],
        upcomingLoading: false,
        upcomingError: "",
        reloadUpcoming: async () => {},
      }),
    ),
  )
  assert.match(sidebarHtml, /接下来服务/)
  assert.match(sidebarHtml, /暂无待服务预约/)
  assert.match(sidebarHtml, /核对待提交报单/)
})

void test("ProviderOrderCard uses the visible order number in its accessible labels", () => {
  const html = renderToStaticMarkup(
    createElement(
      routerMod.MemoryRouter,
      null,
      createElement(orderCardMod.ProviderOrderCard, {
        order: {
          id: 11,
          order_no: "ORD-11",
          entity_no: "SLOD-11",
          status: "PENDING",
          amount: 1000,
          expected_income: 800,
          game_rounds: 1,
        },
        userId: 5,
        statsData: null,
        busy: false,
        onSelectDetail: () => {},
        onOpenAction: () => {},
      }),
    ),
  )
  assert.match(html, /aria-label="查看订单 SLOD-11 详情"/)
  assert.match(html, /aria-label="订单详情 SLOD-11"/)
  assert.doesNotMatch(html, /aria-label="[^"]*ORD-11/)
})
