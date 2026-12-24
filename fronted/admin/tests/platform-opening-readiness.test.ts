import assert from "node:assert/strict"
import { test } from "node:test"
import {
  canSubmitOpening,
  openingAccessDenied,
  openingConfigDraftChanged,
  openingConfigHint,
  openingNameConfirmed,
  openingReadFailureMessage,
  openingReadinessSummary,
  openingSubmitFailureKind,
  openingSubmitFailureMessage,
  parseOpeningReadiness,
  parseOpeningSubmitResult,
} from "../src/lib/platform-opening-readiness.ts"

const ready = { key: "license", status: "READY", message: "授权在有效期内" } as const

function response(overrides: Record<string, unknown> = {}) {
  return {
    capability: "OPENING_DIAGNOSTIC_V1",
    checks: [{ ...ready }],
    blocked_count: 0,
    opening_implemented: true,
    can_open: true,
    message: "配置已核对，可由平台提交开业",
    ...overrides,
  }
}

const store = { name: "声浪电竞", status: "CONFIGURING", initialized_at: "2026-12-01T00:00:00Z" }

test("开业自检解析阻断数、中文原因和可操作明细", () => {
  const parsed = parseOpeningReadiness(response({
    checks: [
      { key: "license", status: "BLOCKED", message: "首次开业须先激活有效期内的门店授权", details: { status: "UNLICENSED" } },
      { key: "grab_dispatch", status: "BLOCKED", message: "老板未指定及客服安排的新单须先启用正式单陪和双陪抢单能力", details: { missing: ["门店 MySQL 抢单时钟", "陪玩业务周期集成"] } },
      { key: "service_configuration", status: "BLOCKED", message: "逐项核对本店上架服务的价格、分类及适用抽成", details: [{ id: 3, name: "标准陪玩", issues: ["服务标价须大于零且为 10 店币的整数倍"] }] },
    ],
    blocked_count: 3,
    can_open: false,
    message: "开业条件尚未满足，请先处理待核对项目",
  }))
  assert.equal(parsed.blocked_count, 3)
  assert.equal(parsed.blockers.length, 3)
  assert.deepEqual(parsed.blockers[0], {
    key: "license",
    message: "首次开业须先激活有效期内的门店授权",
    details: [],
  })
  assert.deepEqual(parsed.blockers[1]?.details, ["缺少：门店 MySQL 抢单时钟、陪玩业务周期集成"])
  assert.deepEqual(parsed.blockers[2]?.details, ["标准陪玩：服务标价须大于零且为 10 店币的整数倍"])
  assert.equal(openingReadinessSummary(parsed), "阻断 3 项（共 3 项自检）")
})

test("开业自检拒绝不一致或格式异常的响应", () => {
  for (const invalid of [
    null,
    {},
    response({ capability: undefined }),
    response({ capability: "OPENING_DIAGNOSTIC_V2" }),
    response({ checks: null }),
    response({ checks: [], blocked_count: 0, can_open: false, message: "开业条件尚未满足，请先处理待核对项目" }),
    response({ checks: [{ key: "license", status: "UNKNOWN", message: "未知" }] }),
    response({ checks: [{ key: "", status: "BLOCKED", message: "缺少授权" }], blocked_count: 1, can_open: false }),
    response({ checks: [{ key: "license", status: "BLOCKED", message: "缺少授权" }], blocked_count: 0 }),
    response({ checks: [ready, { ...ready }] }),
    response({ blocked_count: 1, can_open: false }),
    response({ opening_implemented: false, can_open: true }),
    response({ can_open: "true" }),
    response({ message: null }),
  ]) {
    assert.throws(() => parseOpeningReadiness(invalid), /格式异常/)
  }
})

test("无阻断但开业未实现或不可提交时摘要明确区分", () => {
  const notImplemented = parseOpeningReadiness(response({
    opening_implemented: false,
    can_open: false,
    message: "当前为部分只读核对；完整开业校验及启用事务尚未开放",
  }))
  assert.equal(openingReadinessSummary(notImplemented), "无阻断，但完整开业校验尚未开放")
  const notOpenable = parseOpeningReadiness(response({ can_open: false }))
  assert.equal(openingReadinessSummary(notOpenable), "无阻断，但当前不可提交开业")
  assert.equal(openingReadinessSummary(parseOpeningReadiness(response())), "无阻断（共 1 项自检）")
  assert.equal(openingReadinessSummary(parseOpeningReadiness(response()), true), "无阻断（共 1 项自检），门店配置待核对")
})

test("基础配置读取失败、尚未读取或存在未保存草稿时给出可操作提示", () => {
  assert.equal(openingConfigHint({ configReady: true, configError: false, configDirty: false }), "")
  assert.match(openingConfigHint({ configReady: false, configError: false, configDirty: false }), /尚未读取.*重新读取/)
  assert.match(openingConfigHint({ configReady: false, configError: true, configDirty: false }), /读取失败.*重新读取/)
  assert.match(openingConfigHint({ configReady: true, configError: false, configDirty: true }), /未保存.*保存或改回原值/)
})

test("配置草稿改回原值后不再视为未保存", () => {
  const data = { id: 7 }
  const server = { limit: "10", grab_seconds: "30" }
  assert.equal(openingConfigDraftChanged(data, null, server), false)
  assert.equal(openingConfigDraftChanged(data, { source: {}, values: server }, server), false)
  assert.equal(openingConfigDraftChanged(data, { source: data, values: { ...server } }, server), false)
  assert.equal(openingConfigDraftChanged(data, { source: data, values: { ...server, limit: "20" } }, server), true)
  assert.equal(openingConfigDraftChanged(data, { source: data, values: { ...server, limit: "10" } }, server), false)
  assert.equal(openingConfigDraftChanged(null, { source: data, values: { ...server, limit: "20" } }, server), false)
})

test("只有可配置、CONFIGURING 已初始化、当前授权和无阻断同时成立才可提交开业", () => {
  const base = {
    canSetup: true,
    store,
    readiness: parseOpeningReadiness(response()),
    loading: false,
    error: false,
    denied: false,
    configBlocked: false,
    failureLocked: false,
    configReady: true,
    configError: false,
    configDirty: false,
  }
  assert.equal(canSubmitOpening(base), true)
  const cases = [
    { ...base, canSetup: false },
    { ...base, store: { ...store, status: "ACTIVE" } },
    { ...base, store: { ...store, status: "DISABLED" } },
    { ...base, store: { ...store, status: "PROVISIONING" } },
    { ...base, store: { ...store, initialized_at: null } },
    { ...base, store: { ...store, name: "   " } },
    { ...base, loading: true },
    { ...base, error: true },
    { ...base, denied: true },
    { ...base, configBlocked: true },
    { ...base, failureLocked: true },
    { ...base, configReady: false },
    { ...base, configError: true },
    { ...base, configDirty: true },
    { ...base, readiness: null },
    { ...base, readiness: { ...parseOpeningReadiness(response()), checks: [] } },
    { ...base, readiness: parseOpeningReadiness(response({ can_open: false })) },
    { ...base, readiness: parseOpeningReadiness(response({ opening_implemented: false, can_open: false })) },
    { ...base, readiness: parseOpeningReadiness(response({
      checks: [{ key: "license", status: "BLOCKED", message: "首次开业须先激活有效期内的门店授权" }],
      blocked_count: 1,
      can_open: false,
    })) },
  ]
  for (const input of cases) assert.equal(canSubmitOpening(input), false)
})

test("二次确认必须输入当前门店名称", () => {
  assert.equal(openingNameConfirmed("声浪电竞", "声浪电竞"), true)
  assert.equal(openingNameConfirmed("声浪电竞", " 声浪电竞 "), true)
  assert.equal(openingNameConfirmed("声浪电竞", "兴安电竞"), false)
  assert.equal(openingNameConfirmed("声浪电竞", ""), false)
  assert.equal(openingNameConfirmed("   ", "   "), false)
})

test("开业提交结果必须匹配目标门店且状态为 ACTIVE", () => {
  assert.deepEqual(parseOpeningSubmitResult({ id: 7, status: "ACTIVE" }, 7), { id: 7, status: "ACTIVE" })
  for (const invalid of [
    null,
    {},
    { id: 8, status: "ACTIVE" },
    { id: 7, status: "CONFIGURING" },
    { id: 7, status: "DISABLED" },
    { id: "7", status: "ACTIVE" },
  ]) {
    assert.throws(() => parseOpeningSubmitResult(invalid, 7), /核对状态/)
  }
})

test("403、409、503 和未知结果提示先核对且禁止自动重放", () => {
  const denied = Object.assign(new Error("平台操作未获授权"), { status: 403 })
  assert.equal(openingAccessDenied(denied), true)
  assert.equal(openingSubmitFailureKind(denied), "denied")
  assert.match(openingReadFailureMessage(denied), /没有开业自检读取权限/)
  assert.match(openingSubmitFailureMessage(denied), /无权提交开业.*核对平台授权与门店状态/)
  assert.doesNotMatch(openingSubmitFailureMessage(denied), /自动重试/)

  const conflict = Object.assign(new Error("开业条件尚未满足，请先核对配置和有效授权"), { status: 409 })
  assert.equal(openingSubmitFailureKind(conflict), "conflict")
  assert.match(openingSubmitFailureMessage(conflict), /开业条件尚未满足.*刷新门店列表并重新核对.*不要直接重复提交/)

  const unavailable = Object.assign(new Error("开业配置暂不可核对，请稍后重试"), { status: 503 })
  assert.equal(openingSubmitFailureKind(unavailable), "unknown")
  assert.equal(openingReadFailureMessage(unavailable), "开业配置暂不可核对，请稍后重试")
  assert.match(openingSubmitFailureMessage(unavailable), /开业结果尚未确认.*刷新门店列表核对状态.*不要重复提交/)

  const network = new Error("网络中断，操作结果尚未确认，请刷新后核对。")
  assert.equal(openingAccessDenied(network), false)
  assert.equal(openingSubmitFailureKind(network), "unknown")
  assert.match(openingSubmitFailureMessage(network), /网络中断.*开业结果尚未确认.*不要重复提交/)

  const rejected = Object.assign(new Error("请确认提交开业核验"), { status: 400 })
  assert.equal(openingSubmitFailureKind(rejected), "rejected")
  assert.match(openingSubmitFailureMessage(rejected), /请确认提交开业核验.*刷新门店列表并重新核对/)
})
