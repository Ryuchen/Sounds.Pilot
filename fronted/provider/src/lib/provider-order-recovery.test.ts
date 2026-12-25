/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "@pilot/shared"
import {
  decideOrderActionRecovery,
  decideSegmentCompletionRecovery,
  decideSegmentReportRecovery,
  getOrderActionBlockedNotice,
  isOrderActionAllowed,
  isReplayableOrderAction,
  resolveTransferStartTarget,
} from "../pages/orders/order-action-recovery.ts"
import {
  executeProviderOrderAction,
  getOrderReportRecordDestination,
  getOrderVisibleNumber,
} from "../pages/orders/order-helpers.ts"
import {
  getAgreedEarlyCompletionRounds,
  getCompleteActionSummary,
  getEarlyCompletionRoundsPath,
  readAgreedEarlyCompletionRounds,
} from "../pages/orders/order-completion.ts"
import {
  getFocusedOrderReportEntryNotice,
  getFocusedOrderReportPanel,
} from "./report-panel.ts"
import type {
  Application,
  Order,
  OrderActionKind,
  OrderActionState,
  ParticipationSegment,
  SegmentReport,
} from "../pages/orders/order-types.ts"

function makeOrder(overrides: Partial<Order> = {}): Order {
  return {
    id: 1,
    order_no: "ORD-1",
    status: "PENDING",
    amount: 100,
    expected_income: 80,
    game_rounds: 1,
    ...overrides,
  }
}

function makeApplication(
  overrides: Partial<Application> = {},
): Application {
  return {
    id: 11,
    status: "PENDING",
    ready: false,
    is_partner: false,
    partner_confirmed: false,
    members: ["A"],
    ...overrides,
  }
}

function makeSegment(
  overrides: Partial<ParticipationSegment> = {},
): ParticipationSegment {
  return {
    id: 5,
    accepted_at: "2026-01-01T00:00:00Z",
    started_at: null,
    released_at: null,
    is_service_transfer: true,
    ...overrides,
  }
}

function makeReport(
  overrides: Partial<SegmentReport> = {},
): SegmentReport {
  return {
    status: "DRAFT",
    version: 0,
    history: [],
    draft_images: [],
    ...overrides,
  }
}

function makeAction(
  kind: OrderActionKind,
  order: Order,
  application?: Application,
): OrderActionState {
  return { kind, order, application, requestId: "req-1" }
}

void test("order action eligibility follows allowed_actions and application state", () => {
  const teamOrder = makeOrder({
    requires_boss_selection: true,
    required_team_size: 2,
    allowed_actions: ["GRAB"],
    can_team_apply: false,
  })
  assert.equal(
    isOrderActionAllowed(teamOrder, "grab"),
    false,
  )
  assert.match(
    getOrderActionBlockedNotice(teamOrder, "grab"),
    /暂不可组队/,
  )
  assert.equal(
    isOrderActionAllowed({ ...teamOrder, can_team_apply: true }, "grab"),
    true,
  )

  const pending = makeOrder({ allowed_actions: [] })
  assert.equal(isOrderActionAllowed(pending, "grab"), false)
  const grabbed = makeOrder({ status: "GRABBED", allowed_actions: ["START"] })
  assert.equal(isOrderActionAllowed(grabbed, "start"), true)
  assert.equal(isOrderActionAllowed(grabbed, "complete"), false)
  const inService = makeOrder({
    status: "IN_SERVICE",
    allowed_actions: ["START_PARTICIPATION"],
  })
  assert.equal(
    isOrderActionAllowed(inService, "transfer_start"),
    true,
  )
  assert.equal(isOrderActionAllowed(inService, "complete"), false)
  assert.equal(
    isOrderActionAllowed(
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
      }),
      "complete",
    ),
    true,
  )
  assert.equal(
    isOrderActionAllowed(
      makeOrder({ status: "GRABBED", my_assignment_released: true }),
      "start",
    ),
    false,
  )

  const application = makeApplication({
    is_partner: true,
    partner_confirmed: false,
  })
  assert.equal(
    isOrderActionAllowed(pending, "confirm_team", application),
    true,
  )
  assert.equal(
    isOrderActionAllowed(pending, "withdraw", application),
    true,
  )
  assert.equal(
    isOrderActionAllowed(
      pending,
      "confirm_team",
      { ...application, partner_confirmed: true },
    ),
    false,
  )
  assert.equal(
    isOrderActionAllowed(
      pending,
      "withdraw",
      { ...application, status: "WITHDRAWN" },
    ),
    false,
  )
  assert.equal(isReplayableOrderAction("start"), true)
  assert.equal(isReplayableOrderAction("confirm_team"), false)
})

void test("transfer entry target uses segment or pending work stint and keeps request id", async () => {
  const withSegment = makeOrder({
    id: 88,
    status: "IN_SERVICE",
    my_participation_segments: [makeSegment({ id: 501 })],
  })
  assert.deepEqual(resolveTransferStartTarget(withSegment), {
    kind: "segment",
    segmentId: 501,
  })
  const withStint = makeOrder({
    id: 88,
    status: "IN_SERVICE",
    my_pending_work_stint: { id: 31 },
  })
  assert.deepEqual(resolveTransferStartTarget(withStint), {
    kind: "work_stint",
    workStintId: 31,
  })
  assert.throws(
    () =>
      resolveTransferStartTarget(
        makeOrder({
          id: 88,
          status: "IN_SERVICE",
          my_participation_segments: [
            makeSegment({ started_at: "2026-01-01T00:10:00Z" }),
          ],
        }),
      ),
    /转入记录已变化/,
  )

  const calls: { path: string; method: string; data: unknown }[] = []
  const post = async (
    path: string,
    init: { method: "POST"; data: unknown },
  ) => {
    calls.push({ path, method: init.method, data: init.data })
    return { ok: true }
  }
  const file = new File(["img"], "entry.png", { type: "image/png" })
  await executeProviderOrderAction({
    action: makeAction("transfer_start", withStint),
    needsTeam: false,
    recording: null,
    partner: "",
    file,
    post,
  })
  const stintCall = calls[0]
  assert.ok(stintCall)
  assert.equal(
    stintCall.path,
    "/orders/orders/88/participation-start/",
  )
  assert.equal(stintCall.method, "POST")
  const stintForm = stintCall.data
  assert.ok(stintForm instanceof FormData)
  assert.equal(stintForm.get("work_stint_id"), "31")
  assert.equal(stintForm.get("segment_id"), null)
  assert.equal(stintForm.get("client_request_id"), "req-1")

  await executeProviderOrderAction({
    action: makeAction("transfer_start", withSegment),
    needsTeam: false,
    recording: null,
    partner: "",
    file,
    post,
  })
  const segmentCall = calls[1]
  assert.ok(segmentCall)
  const segmentForm = segmentCall.data
  assert.ok(segmentForm instanceof FormData)
  assert.equal(segmentForm.get("segment_id"), "501")
  assert.equal(segmentForm.get("work_stint_id"), null)
  assert.equal(segmentForm.get("client_request_id"), "req-1")

  await assert.rejects(
    () =>
      executeProviderOrderAction({
        action: makeAction("transfer_start", withStint),
        needsTeam: false,
        recording: null,
        partner: "",
        file: null,
        post,
      }),
    (error: unknown) =>
      error instanceof Error &&
      /请选择本次入队截图/.test(error.message) &&
      "status" in error &&
      error.status === 400,
  )
})

void test("unknown order action recovery preserves original request and follows fresh state", () => {
  const grabbed = makeOrder({ status: "GRABBED", allowed_actions: ["START"] })
  const startAction = makeAction("start", grabbed)
  assert.equal(
    decideOrderActionRecovery(
      startAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
        my_assignment_released: false,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(
      startAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
        my_assignment_released: null,
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideOrderActionRecovery(
      startAction,
      makeOrder({
        status: "GRABBED",
        allowed_actions: ["START"],
        my_assignment_released: false,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(
      startAction,
      makeOrder({
        status: "GRABBED",
        allowed_actions: [],
        my_assignment_released: false,
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideOrderActionRecovery(
      startAction,
      makeOrder({
        status: "GRABBED",
        allowed_actions: [],
        my_assignment_released: false,
        team_progress: {
          stage: "ENTRY",
          submitted_count: 1,
          total_count: 2,
          members: [
            { id: 10, nickname: "甲", submitted: true },
            { id: 20, nickname: "乙", submitted: false },
          ],
        },
      }),
      10,
    ).outcome,
    "applied",
  )

  const completeAction = makeAction(
    "complete",
    makeOrder({ status: "IN_SERVICE", allowed_actions: ["COMPLETE"] }),
  )
  assert.equal(
    decideOrderActionRecovery(
      completeAction,
      makeOrder({
        status: "COMPLETED",
        allowed_actions: [],
        my_assignment_released: false,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(
      completeAction,
      makeOrder({
        status: "COMPLETED",
        allowed_actions: [],
        my_assignment_released: null,
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideOrderActionRecovery(
      completeAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
        my_assignment_released: false,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(
      completeAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: [],
        my_assignment_released: false,
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideOrderActionRecovery(
      completeAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: [],
        my_assignment_released: false,
        team_progress: {
          stage: "COMPLETION",
          submitted_count: 1,
          total_count: 2,
          members: [
            { id: 10, nickname: "甲", submitted: true },
            { id: 20, nickname: "乙", submitted: false },
          ],
        },
      }),
      10,
    ).outcome,
    "applied",
  )

  const transferAction = makeAction(
    "transfer_start",
    makeOrder({
      status: "IN_SERVICE",
      allowed_actions: ["START_PARTICIPATION"],
      my_participation_segments: [makeSegment({ id: 5 })],
    }),
  )
  assert.equal(
    decideOrderActionRecovery(
      transferAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
        my_assignment_released: false,
        my_participation_segments: [
          makeSegment({ id: 5, started_at: "2026-01-01T00:10:00Z" }),
        ],
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(
      transferAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["START_PARTICIPATION"],
        my_assignment_released: null,
        my_participation_segments: [makeSegment({ id: 5 })],
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideOrderActionRecovery(
      transferAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["START_PARTICIPATION"],
        my_assignment_released: false,
        my_participation_segments: [makeSegment({ id: 5 })],
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(
      transferAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["START_PARTICIPATION"],
        my_assignment_released: false,
        my_participation_segments: [makeSegment({ id: 6 })],
      }),
    ).outcome,
    "blocked",
  )

  const stintAction = makeAction(
    "transfer_start",
    makeOrder({
      status: "IN_SERVICE",
      allowed_actions: ["START_PARTICIPATION"],
      my_pending_work_stint: { id: 9 },
    }),
  )
  assert.equal(
    decideOrderActionRecovery(
      stintAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["COMPLETE"],
        my_assignment_released: false,
        my_pending_work_stint: null,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(
      stintAction,
      makeOrder({
        status: "IN_SERVICE",
        allowed_actions: ["START_PARTICIPATION"],
        my_assignment_released: false,
        my_pending_work_stint: { id: 9 },
      }),
    ).outcome,
    "retry",
  )

  const pendingGrab = makeOrder({
    status: "PENDING",
    requires_boss_selection: true,
    required_team_size: 2,
    can_team_apply: true,
    allowed_actions: ["GRAB"],
  })
  assert.equal(
    decideOrderActionRecovery(
      makeAction("grab", pendingGrab),
      {
        ...pendingGrab,
        my_applications: [makeApplication()],
      },
    ).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(
      makeAction("grab", pendingGrab),
      pendingGrab,
    ).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(
      makeAction("grab", pendingGrab),
      makeOrder({ status: "CANCELLED", allowed_actions: [] }),
    ).outcome,
    "blocked",
  )

  const application = makeApplication({
    id: 11,
    is_partner: true,
    partner_confirmed: false,
  })
  const confirmAction = makeAction("confirm_team", pendingGrab, application)
  assert.equal(
    decideOrderActionRecovery(confirmAction, {
      ...pendingGrab,
      my_applications: [{ ...application, partner_confirmed: true }],
    }).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(confirmAction, {
      ...pendingGrab,
      my_applications: [application],
    }).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(confirmAction, {
      ...pendingGrab,
      my_applications: [{ ...application, status: "WITHDRAWN" }],
    }).outcome,
    "blocked",
  )

  const withdrawAction = makeAction("withdraw", pendingGrab, application)
  assert.equal(
    decideOrderActionRecovery(withdrawAction, {
      ...pendingGrab,
      my_applications: [{ ...application, status: "WITHDRAWN" }],
    }).outcome,
    "applied",
  )
  assert.equal(
    decideOrderActionRecovery(withdrawAction, {
      ...pendingGrab,
      my_applications: [application],
    }).outcome,
    "retry",
  )
  assert.equal(
    decideOrderActionRecovery(withdrawAction, {
      ...pendingGrab,
      my_applications: [{ ...application, status: "SELECTED" }],
    }).outcome,
    "blocked",
  )
})

void test("segment evidence recovery distinguishes applied, retry, and blocked states", () => {
  assert.equal(
    decideSegmentCompletionRecovery(
      "",
      makeSegment({
        completion_image_url: "https://media/new.png",
        completion_image_version: "v2",
        can_upload_completion: true,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideSegmentCompletionRecovery(
      "",
      makeSegment({
        completion_image_version: "",
        can_upload_completion: true,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentCompletionRecovery(
      "",
      makeSegment({ can_upload_completion: true }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentCompletionRecovery(
      "",
      makeSegment({
        completion_image_version: "",
        can_upload_completion: false,
      }),
    ).outcome,
    "blocked",
  )

  const draft = makeReport({ status: "DRAFT", version: 0, draft_images: [] })
  assert.equal(
    decideSegmentReportRecovery(
      "open",
      undefined,
      null,
      makeSegment({
        segment_report_available: true,
        segment_report: draft,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "open",
      undefined,
      null,
      makeSegment({
        segment_report_available: true,
        segment_report: null,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "open",
      undefined,
      null,
      makeSegment({ segment_report_available: false }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "upload",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: {
          ...draft,
          draft_images: [{ id: 7, url: "https://media/7.png" }],
        },
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "upload",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: draft,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "delete",
      7,
      {
        ...draft,
        draft_images: [{ id: 7, url: "https://media/7.png" }],
      },
      makeSegment({
        segment_report_available: true,
        segment_report: draft,
      }),
    ).outcome,
    "applied",
  )

  const submitted = makeReport({ status: "PENDING", version: 1 })
  assert.equal(
    decideSegmentReportRecovery(
      "submit",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: submitted,
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "submit",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: draft,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "submit",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: makeReport({ status: "DRAFT", version: 1 }),
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "submit",
      undefined,
      draft,
      makeSegment({
        segment_report_available: true,
        segment_report: makeReport({ status: "PENDING", version: 2 }),
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "withdraw",
      undefined,
      submitted,
      makeSegment({
        segment_report_available: true,
        segment_report: makeReport({ status: "DRAFT", version: 1 }),
      }),
    ).outcome,
    "applied",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "withdraw",
      undefined,
      submitted,
      makeSegment({
        segment_report_available: true,
        segment_report: makeReport({ status: "DRAFT", version: 2 }),
      }),
    ).outcome,
    "blocked",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "withdraw",
      undefined,
      submitted,
      makeSegment({
        segment_report_available: true,
        segment_report: submitted,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentReportRecovery(
      "withdraw",
      undefined,
      submitted,
      makeSegment({
        segment_report_available: true,
        segment_report: makeReport({ status: "APPROVED", version: 1 }),
      }),
    ).outcome,
    "blocked",
  )
})

void test("complete action labels original purchase and shows only verified agreed rounds", () => {
  const order = makeOrder({
    id: 229,
    status: "IN_SERVICE",
    quantity_unit: "局",
    game_rounds: 5,
    expected_income: 800,
    amount: 1000,
  })
  assert.equal(
    getEarlyCompletionRoundsPath(order),
    "/orders/orders/229/early-completion/rounds/",
  )

  const state = {
    order_id: 229,
    state: "AGREED",
    purchased_rounds: 5,
    agreed_rounds: 3,
    boss_confirmation: {
      id: 11,
      completed_rounds: 3,
      confirmed_at: "2026-10-21T10:00:00Z",
    },
    provider_confirmation: {
      id: 12,
      completed_rounds: 3,
      confirmed_at: "2026-10-21T10:01:00Z",
    },
  }
  assert.equal(getAgreedEarlyCompletionRounds(229, 5, state), 3)

  const summary = getCompleteActionSummary({
    order,
    incomeLabel: "预计",
    confirmedRounds: 3,
  })
  assert.equal(summary.countLabel, "原购买局数")
  assert.equal(summary.incomeLabel, "原预计收益")
  assert.deepEqual(summary.confirmedRounds, {
    label: "本次已确认局数",
    value: "3 局",
  })
  assert.equal(
    summary.notice,
    "按双方确认的局数结算，金额以入账为准。",
  )

  const zeroState = {
    ...state,
    agreed_rounds: 0,
    boss_confirmation: { ...state.boss_confirmation, completed_rounds: 0 },
    provider_confirmation: {
      ...state.provider_confirmation,
      completed_rounds: 0,
    },
  }
  assert.equal(getAgreedEarlyCompletionRounds(229, 5, zeroState), 0)
  assert.deepEqual(
    getCompleteActionSummary({
      order,
      incomeLabel: "预计",
      confirmedRounds: 0,
    }).confirmedRounds,
    { label: "本次已确认局数", value: "0 局" },
  )
  assert.equal(
    getCompleteActionSummary({
      order,
      incomeLabel: "预计",
      confirmedRounds: null,
    }).notice,
    "提前完成按双方确认记录核算，金额以实际结算为准。",
  )

  assert.equal(
    getAgreedEarlyCompletionRounds(229, 5, {
      ...state,
      state: "AWAITING_OTHER_PARTY",
    }),
    null,
  )
  assert.equal(
    getAgreedEarlyCompletionRounds(229, 5, {
      ...state,
      provider_confirmation: null,
    }),
    null,
  )
  assert.equal(
    getAgreedEarlyCompletionRounds(229, 5, {
      ...state,
      boss_confirmation: { ...state.boss_confirmation, completed_rounds: 2 },
    }),
    null,
  )
  assert.equal(
    getAgreedEarlyCompletionRounds(229, 5, {
      ...state,
      purchased_rounds: 6,
    }),
    null,
  )
  assert.equal(
    getAgreedEarlyCompletionRounds(229, 5, { ...state, order_id: 230 }),
    null,
  )

  const hourly = makeOrder({
    status: "IN_SERVICE",
    quantity_unit: "小时",
    game_rounds: 2,
  })
  assert.equal(getEarlyCompletionRoundsPath(hourly), null)
  const hourlySummary = getCompleteActionSummary({
    order: hourly,
    incomeLabel: "预计",
    confirmedRounds: null,
  })
  assert.equal(hourlySummary.countLabel, "原购买数量")
  assert.equal(hourlySummary.confirmedRounds, null)
  assert.equal(hourlySummary.notice, "")

  assert.equal(
    getOrderVisibleNumber({ order_no: "ORD-229", entity_no: "SLOD-229" }),
    "SLOD-229",
  )
  assert.equal(getOrderVisibleNumber({ order_no: "ORD-229" }), "ORD-229")
  assert.equal(
    getOrderVisibleNumber({ order_no: "ORD-229", entity_no: "" }),
    "ORD-229",
  )
})

void test("unreturned or forbidden rounds confirmation never shows an agreed count", async () => {
  const order = makeOrder({
    id: 229,
    status: "IN_SERVICE",
    quantity_unit: "局",
    game_rounds: 5,
    expected_income: 800,
    amount: 1000,
  })
  assert.equal(getAgreedEarlyCompletionRounds(229, 5, null), null)
  assert.equal(getAgreedEarlyCompletionRounds(229, 5, undefined), null)

  for (const status of [403, 404, 409]) {
    const confirmedRounds = await readAgreedEarlyCompletionRounds(
      229,
      5,
      "/orders/orders/229/early-completion/rounds/",
      async () => {
        throw new ApiError("核对记录暂不可用", status)
      },
    )
    assert.equal(confirmedRounds, null, `status ${status}`)
    const summary = getCompleteActionSummary({
      order,
      incomeLabel: "预计",
      confirmedRounds,
    })
    assert.equal(summary.confirmedRounds, null)
    assert.doesNotMatch(JSON.stringify(summary), /已达成一致|已确认局数/)
  }

  await assert.rejects(
    readAgreedEarlyCompletionRounds(
      229,
      5,
      "/orders/orders/229/early-completion/rounds/",
      async () => {
        throw new ApiError("服务异常", 500)
      },
    ),
    /服务异常/,
  )
})

void test("completed refunded own orders expose a read-only report record destination", () => {
  const refunded = makeOrder({
    id: 7,
    status: "COMPLETED",
    payment_status: "PARTIALLY_REFUNDED",
    my_assignment_released: false,
    report_entry: {
      available: false,
      reason: "订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看",
    },
  })
  assert.equal(
    getOrderReportRecordDestination(refunded, 10),
    "/reports?order=7",
  )
  assert.equal(
    getOrderReportRecordDestination(
      {
        ...refunded,
        payment_status: "REFUNDED",
        game_rounds: 0,
      },
      10,
    ),
    "/reports?order=7",
  )
  assert.equal(
    getOrderReportRecordDestination(
      {
        ...refunded,
        my_assignment_released: null,
        participants: [{ id: 10, nickname: "陪玩" }],
      },
      10,
    ),
    "/reports?order=7",
  )
  assert.equal(
    getOrderReportRecordDestination(
      { ...refunded, report_entry: { available: true, reason: "" } },
      10,
    ),
    "",
  )
  assert.equal(
    getOrderReportRecordDestination(
      { ...refunded, payment_status: "PAID" },
      10,
    ),
    "",
  )
  assert.equal(
    getOrderReportRecordDestination(
      { ...refunded, status: "IN_SERVICE" },
      10,
    ),
    "",
  )
  assert.equal(
    getOrderReportRecordDestination(
      { ...refunded, is_gift_snapshot: true },
      10,
    ),
    "",
  )
  assert.equal(
    getOrderReportRecordDestination(
      {
        ...refunded,
        my_assignment_released: null,
        participants: [{ id: 99, nickname: "其他陪玩" }],
      },
      10,
    ),
    "",
  )
})

void test("focused report panel states loading, refusal without records, and create eligibility", () => {
  const refusal = "订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看"
  assert.deepEqual(
    getFocusedOrderReportPanel({
      loading: false,
      error: "",
      reportEntry: { available: false, reason: refusal },
    }),
    { kind: "ready", message: refusal, canCreate: false },
  )
  assert.deepEqual(
    getFocusedOrderReportPanel({
      loading: false,
      error: "",
      reportEntry: { available: false, reason: "" },
    }),
    { kind: "ready", message: "当前不可创建报单。", canCreate: false },
  )
  assert.deepEqual(
    getFocusedOrderReportPanel({
      loading: false,
      error: "",
      reportEntry: { available: true, reason: "" },
    }),
    { kind: "ready", message: "核对订单后可创建报单。", canCreate: true },
  )
  assert.deepEqual(
    getFocusedOrderReportPanel({
      loading: true,
      error: "",
      reportEntry: undefined,
    }),
    {
      kind: "loading",
      message: "正在核对本订单报单资格…",
      canCreate: false,
    },
  )
  assert.deepEqual(
    getFocusedOrderReportPanel({
      loading: false,
      error: "网络连接失败，请检查网络后重试",
      reportEntry: undefined,
    }),
    {
      kind: "error",
      message: "网络连接失败，请检查网络后重试",
      canCreate: false,
    },
  )
})

void test("focused report entry notice removes redundant record guidance only for an existing record", () => {
  const refusal = "订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看"
  const partialRefundNotice = "订单已部分退款，请在报单记录中查看已有报单"
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: refusal },
      hasExistingReport: true,
    }),
    "订单已退款或未支付，无法创建报单",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: refusal },
      hasExistingReport: false,
    }),
    refusal,
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: partialRefundNotice },
      hasExistingReport: true,
    }),
    "",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: partialRefundNotice },
      hasExistingReport: false,
    }),
    partialRefundNotice,
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: "订单未完成，不能报单" },
      hasExistingReport: true,
    }),
    "订单未完成，不能报单",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: "陌生原因" },
      hasExistingReport: true,
    }),
    "陌生原因",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: true, reason: "" },
      hasExistingReport: true,
    }),
    "",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: { available: false, reason: "" },
      hasExistingReport: true,
    }),
    "当前不可创建报单",
  )
  assert.equal(
    getFocusedOrderReportEntryNotice({
      reportEntry: null,
      hasExistingReport: true,
    }),
    "",
  )
})

void test("segment completion recovery ignores the changing signed image url", () => {
  const original = makeSegment({
    completion_image_url: "https://media/private/ticket-a/",
    completion_image_version: "v1",
    can_upload_completion: true,
  })
  // 替换失败后重读：同一张旧图，签名串已换，版本未变。
  assert.equal(
    decideSegmentCompletionRecovery(
      original.completion_image_version,
      makeSegment({
        completion_image_url: "https://media/private/ticket-b/",
        completion_image_version: "v1",
        can_upload_completion: true,
      }),
    ).outcome,
    "retry",
  )
  // 真正换图成功：版本变化。
  assert.equal(
    decideSegmentCompletionRecovery(
      original.completion_image_version,
      makeSegment({
        completion_image_url: "https://media/private/ticket-c/",
        completion_image_version: "v2",
        can_upload_completion: true,
      }),
    ).outcome,
    "applied",
  )
  // 图片被清空不能当作本次上传已保存。
  assert.equal(
    decideSegmentCompletionRecovery(
      "v1",
      makeSegment({
        completion_image_version: "",
        can_upload_completion: true,
      }),
    ).outcome,
    "retry",
  )
  // 不可再上传且版本未变，仍按原分支拦截。
  assert.equal(
    decideSegmentCompletionRecovery(
      "v1",
      makeSegment({
        completion_image_url: "https://media/private/ticket-d/",
        completion_image_version: "v1",
        can_upload_completion: false,
      }),
    ).outcome,
    "blocked",
  )
  // 老缓存或夹具缺少版本字段时保守重试，不凭签名链接判成功。
  assert.equal(
    decideSegmentCompletionRecovery(
      "v1",
      makeSegment({
        completion_image_url: "https://media/private/ticket-e/",
        can_upload_completion: true,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentCompletionRecovery(
      undefined,
      makeSegment({
        completion_image_url: "https://media/private/ticket-f/",
        completion_image_version: "v1",
        can_upload_completion: true,
      }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentCompletionRecovery(
      undefined,
      makeSegment({ can_upload_completion: true }),
    ).outcome,
    "retry",
  )
  assert.equal(
    decideSegmentCompletionRecovery("v1", undefined).outcome,
    "blocked",
  )
})
