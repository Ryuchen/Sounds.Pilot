import assert from "node:assert/strict"
import { test } from "node:test"
import {
  platformOverviewNotice,
  type PlatformOverviewStoreRead,
} from "../src/lib/platform-overview.ts"

const store = (
  status: string,
  withdrawalStatus = "OK",
): PlatformOverviewStoreRead => ({
  status,
  counts:
    status === "OK"
      ? {
          orders: 1,
          bosses: 1,
          providers: 0,
          paid_withdrawals: { status: withdrawalStatus },
        }
      : null,
})

test("平台总览区分空授权、全部未开业、全部不可用、部分缺失和仅提现待核对", () => {
  const empty = platformOverviewNotice([], false)
  assert.equal(empty?.tone, "info")
  assert.match(empty?.message || "", /暂无俱乐部/)
  assert.equal(empty?.retry, undefined)

  const notActive = platformOverviewNotice([store("NOT_ACTIVE")], false)
  assert.equal(notActive?.tone, "info")
  assert.equal(
    notActive?.message,
    "全部俱乐部未营业或未初始化，暂无业务数据可汇总。"
  )
  assert.equal(notActive?.detail, undefined)
  assert.equal(notActive?.retry, undefined)

  const allUnavailable = platformOverviewNotice([store("UNAVAILABLE")], false)
  assert.equal(allUnavailable?.tone, "danger")
  assert.match(allUnavailable?.message || "", /暂不可用/)
  assert.notEqual(allUnavailable?.message, notActive?.message)
  assert.equal(allUnavailable?.retry, true)

  const mixedUnavailable = platformOverviewNotice(
    [store("UNAVAILABLE"), store("NOT_ACTIVE")],
    false
  )
  assert.equal(mixedUnavailable?.tone, "danger")
  assert.match(mixedUnavailable?.message || "", /部分俱乐部未取得数据/)
  assert.equal(mixedUnavailable?.retry, true)

  const partial = platformOverviewNotice(
    [store("OK"), store("UNAVAILABLE")],
    false
  )
  assert.equal(partial?.tone, "warning")
  assert.match(partial?.message || "", /部分俱乐部未取得数据/)
  assert.equal(partial?.retry, true)

  const withdrawalReview = platformOverviewNotice(
    [store("OK", "REVIEW"), store("OK")],
    false
  )
  assert.equal(withdrawalReview?.tone, "warning")
  assert.match(withdrawalReview?.message || "", /业务数量已完整读取/)
  assert.match(withdrawalReview?.message || "", /提现明细待核对/)
  assert.doesNotMatch(withdrawalReview?.message || "", /未取得|缺失/)
  assert.doesNotMatch(withdrawalReview?.message || "", /以上业务数量/)
  assert.equal(withdrawalReview?.retry, undefined)

  const partialNotActive = platformOverviewNotice(
    [store("OK"), store("NOT_ACTIVE")],
    false
  )
  assert.equal(partialNotActive?.tone, "info")
  assert.match(partialNotActive?.message || "", /未营业或未初始化/)
  assert.doesNotMatch(partialNotActive?.message || "", /未取得/)
  assert.equal(partialNotActive?.retry, undefined)

  assert.equal(platformOverviewNotice([store("OK")], true), null)
})
