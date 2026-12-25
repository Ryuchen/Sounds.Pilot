import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { StoreClosureCardView } from "../src/business/closure-card.tsx"
import {
  beginStoreClosureLoad,
  completeStoreClosureLoad,
  emptyStoreClosureState,
  failStoreClosureLoad,
  parseStoreClosure,
  type StoreClosureState,
} from "../src/business/closure.ts"

const scope = "shenglang:1:1"
const activeText = "本店正在进行闭店公示。既有订单、售后与权益查询仍按原入口办理。"
const pendingText = "本店闭店公示期已届满，待平台完成后续结清核对；本状态不代表余额已返还。"
const unknownText = "本店闭店公示状态暂时待核，请以平台后续公告为准。"
const disabledText = "本店已停用，不再接受新增业务。既有订单、售后与余额返还情况需另行核对；停用不代表已完成退款或结清。"
const notStarted = { status: "NOT_STARTED", announcement_visible: false }
const evidenceReview = { status: "UNKNOWN", announcement_visible: false, clock_status: "EVIDENCE_REVIEW" }
const notice = {
  status: "NOTICE_ACTIVE",
  announcement_visible: true,
  clock_status: "VERIFIED",
  announcement: activeText,
  started_at: "2026-11-01T04:00:00+00:00",
  earliest_settlement_at: "2026-12-01T04:00:00+00:00",
  notice_days: 30,
}

function ready(raw: unknown, at = scope): StoreClosureState {
  const initial = beginStoreClosureLoad(emptyStoreClosureState(at), at)
  const result = completeStoreClosureLoad(initial, at, raw)
  assert.equal(result.error, null)
  assert.ok(result.snapshot)
  return result
}

function html(state: StoreClosureState) {
  return renderToStaticMarkup(createElement(StoreClosureCardView, {
    state,
    storeName: "声浪电竞",
    onRefresh: () => {},
  }))
}

test("announcement_visible=false renders no card for NOT_STARTED and evidence review", () => {
  for (const raw of [notStarted, evidenceReview]) {
    const parsed = parseStoreClosure(raw)
    assert.equal(parsed.announcementVisible, false)
    assert.equal(html(ready(raw)), "")
  }
})

test("first load without data renders no skeleton card", () => {
  assert.equal(html(beginStoreClosureLoad(emptyStoreClosureState(scope), scope)), "")
})

test("visible statuses keep the full card and its contract checks", () => {
  const pending = { ...notice, status: "SETTLEMENT_PENDING", announcement: pendingText }
  const unknown = { ...notice, status: "UNKNOWN", clock_status: "UNAVAILABLE", announcement: unknownText }
  const disabled = {
    status: "DISABLED", announcement_visible: true, clock_status: "NOT_REQUIRED", announcement: disabledText,
  }
  assert.match(html(ready(notice)), /闭店公示中/)
  assert.match(html(ready(notice)), /最早结清时间/)
  assert.match(html(ready(pending)), /待结清，尚未完成余额返还或最终停用/)
  assert.match(html(ready(unknown)), /不能按未公示处理/)
  assert.match(html(ready(disabled)), /门店已停用/)
  assert.match(html(ready(disabled)), /data-status="DISABLED"/)
  for (const raw of [notice, pending, unknown, disabled]) {
    assert.match(html(ready(raw)), /aria-label="刷新闭店公告"/)
  }
})

test("an invisible snapshot is still surfaced when it is stale or failed", () => {
  const stale = failStoreClosureLoad(ready(notStarted), scope, Object.assign(new Error("offline"), { status: 503 }))
  assert.equal(stale.stale, true)
  const markup = html(stale)
  assert.match(markup, /上次快照已过期/)
  assert.match(markup, /不能视为当前状态/)
  assert.match(markup, /data-stale="true"/)

  const first = beginStoreClosureLoad(emptyStoreClosureState(scope), scope)
  const failed = failStoreClosureLoad(first, scope, Object.assign(new Error("offline"), { status: 503 }))
  assert.match(html(failed), /不能将读取失败解释为未公示/)
  assert.doesNotMatch(html(failed), /当前未发布闭店公示/)
})

test("the login route does not mount the closure card", () => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8")
  assert.equal((app.match(/<StoreClosureCard\s*\/>/g) ?? []).length, 1)
  assert.match(
    app,
    /\{location\.pathname !== "\/login" && <StoreClosureCard \/>\}/,
    "the closure card must not be mounted on the login route",
  )
})
