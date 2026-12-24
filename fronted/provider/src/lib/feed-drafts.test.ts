/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import {
  FEED_DRAFT_TEXT_LIMIT,
  FEED_RECENT_LIMIT,
  classifyFeedFailure,
  clearFeedRecovery,
  feedAccountCycle,
  feedFailureMessage,
  feedRecentKey,
  feedRecoveryKey,
  feedReviewCreatePath,
  feedReviewDetailPath,
  feedDraftPath,
  feedTextLength,
  matchesDraftContent,
  matchesReviewDraft,
  mergeFeedRecent,
  normalizeFeedRecent,
  normalizeDraftText,
  parseDraftReceipt,
  parseFeedDraft,
  parseFeedId,
  parseFeedRecent,
  parseFeedRecovery,
  parseFeedReview,
  parseWithdrawReceipt,
  readFeedRecent,
  readFeedRecovery,
  readFeedRecord,
  removeFeedRecent,
  reviewIntentMatchesDraft,
  reviewOutcome,
  reviewSubmitButtonLabel,
  reviewSubmitState,
  writeFeedRecent,
  writeFeedRecovery,
  type FeedDraft,
  type FeedReader,
  type FeedRecovery,
  type FeedReview,
  type FeedStorage,
} from "./feed-drafts.ts"

class MemoryStorage implements FeedStorage {
  private readonly values = new Map<string, string>()
  getItem(key: string): string | null {
    return this.values.get(key) ?? null
  }
  setItem(key: string, value: string): void {
    this.values.set(key, value)
  }
  removeItem(key: string): void {
    this.values.delete(key)
  }
}

function draft(overrides: Partial<FeedDraft> = {}): FeedDraft {
  return {
    id: 12,
    text: "今晚八点开黑",
    submitted_at: "2026-12-21T00:00:00Z",
    version: 1,
    ...overrides,
  }
}

function review(overrides: Partial<FeedReview> = {}): FeedReview {
  return {
    id: 34,
    draft_id: 12,
    draft_version: 1,
    status: "PENDING_REVIEW",
    submitted_at: "2026-12-21T00:10:00Z",
    ...overrides,
  }
}

function token(payload: unknown): string {
  const encoded = Buffer.from(JSON.stringify(payload)).toString("base64url")
  return `header.${encoded}.signature`
}

void test("draft text trims input and counts unicode characters within the server limit", () => {
  assert.deepEqual(normalizeDraftText("  今晚八点开黑  "), {
    ok: true,
    text: "今晚八点开黑",
  })
  assert.equal(normalizeDraftText("   \n\t ").ok, false)
  const emoji = "😀".repeat(FEED_DRAFT_TEXT_LIMIT)
  assert.equal(feedTextLength(emoji), FEED_DRAFT_TEXT_LIMIT)
  assert.equal(normalizeDraftText(emoji).ok, true)
  assert.equal(normalizeDraftText(`${emoji}😀`).ok, false)
  assert.deepEqual(normalizeDraftText("😀".repeat(100)), {
    ok: true,
    text: "😀".repeat(100),
  })
})

void test("numeric ids accept only positive safe integers because they become API paths", () => {
  assert.equal(parseFeedId("1"), 1)
  assert.equal(parseFeedId("7410"), 7410)
  assert.equal(parseFeedId(String(Number.MAX_SAFE_INTEGER)), Number.MAX_SAFE_INTEGER)
  for (const invalid of [
    "",
    "0",
    "01",
    "-1",
    "1.5",
    "abc",
    "1 2",
    "9007199254740992",
    "9999999999999999999",
  ])
    assert.equal(parseFeedId(invalid), null, invalid)
})

void test("account cycle and recovery key stay scoped to store, account and cycle", () => {
  const tokenValue = token({ account_id: 1001, business_cycle: 3 })
  assert.equal(feedAccountCycle(tokenValue), 3)
  assert.equal(feedAccountCycle("not-a-token"), undefined)
  assert.equal(feedAccountCycle(token({ business_cycle: 0 })), undefined)
  assert.equal(feedAccountCycle(token({ business_cycle: "3" })), undefined)
  assert.equal(feedAccountCycle(token({ account_id: 1001 })), undefined)

  const key = feedRecoveryKey("shenglang", "1001", 3)
  assert.ok(key)
  assert.match(key, /pilot:store:shenglang:pilot:provider:feed-drafts:1001:3$/)
  assert.notEqual(key, feedRecoveryKey("xinan", "1001", 3))
  assert.notEqual(key, feedRecoveryKey("shenglang", "1002", 3))
  assert.notEqual(key, feedRecoveryKey("shenglang", "1001", 4))
  assert.equal(feedRecoveryKey("shenglang", "1001", undefined), null)
  assert.equal(feedRecoveryKey("bad store", "1001", 3), null)
  assert.equal(feedRecoveryKey("shenglang", "", 3), null)
  assert.equal(feedRecoveryKey("shenglang", "bad:id", 3), null)
})

void test("recovery storage persists only ids and tolerates malformed or failing storage", () => {
  const storage = new MemoryStorage()
  const key = feedRecoveryKey("shenglang", "1001", 3)
  assert.ok(key)
  assert.equal(writeFeedRecovery(storage, key, { draftId: 12 }), true)
  assert.equal(storage.getItem(key), '{"draftId":12}')
  assert.deepEqual(readFeedRecovery(storage, key), { draftId: 12 })
  assert.equal(writeFeedRecovery(storage, key, { draftId: 12, reviewId: 34 }), true)
  assert.equal(storage.getItem(key), '{"draftId":12,"reviewId":34}')
  assert.deepEqual(readFeedRecovery(storage, key), { draftId: 12, reviewId: 34 })
  assert.equal(clearFeedRecovery(storage, key), true)
  assert.equal(readFeedRecovery(storage, key), null)

  for (const raw of [
    null,
    "",
    "not-json",
    "[]",
    "null",
    '{"draftId":0}',
    '{"draftId":-1}',
    '{"draftId":1.5}',
    '{"draftId":"12"}',
    '{"draftId":12,"reviewId":0}',
    '{"draftId":12,"reviewId":"34"}',
    '{"draftId":12,"text":"草稿文字"}',
    '{"draftId":12,"identity":"someone"}',
    '{"draftId":12,"token":"secret"}',
  ])
    assert.equal(parseFeedRecovery(raw), null, String(raw))
  assert.equal(writeFeedRecovery(storage, null, { draftId: 12 }), false)
  assert.equal(writeFeedRecovery(storage, key, { draftId: 0 }), false)
  assert.equal(writeFeedRecovery(storage, key, { draftId: 12, reviewId: 0 }), false)

  const broken: FeedStorage = {
    getItem: () => {
      throw new Error("storage blocked")
    },
    setItem: () => {
      throw new Error("quota exceeded")
    },
    removeItem: () => {
      throw new Error("storage blocked")
    },
  }
  assert.equal(writeFeedRecovery(broken, key, { draftId: 12 }), false)
  assert.equal(readFeedRecovery(broken, key), null)
  assert.equal(clearFeedRecovery(broken, key), false)
  assert.equal(readFeedRecovery(broken, null), null)
  assert.equal(clearFeedRecovery(broken, null), true)
})

void test("API parsers reject malformed receipts and keep unknown fields out of typed data", () => {
  assert.equal(parseDraftReceipt({ id: 12 }), 12)
  assert.equal(parseDraftReceipt({ id: 0 }), null)
  assert.equal(parseDraftReceipt(null), null)
  assert.equal(parseWithdrawReceipt({ id: 12, withdrawn_at: "2026-12-21T01:00:00Z" }, 12), "2026-12-21T01:00:00Z")
  assert.equal(parseWithdrawReceipt({ id: 13, withdrawn_at: "2026-12-21T01:00:00Z" }, 12), null)
  assert.equal(parseWithdrawReceipt({ id: 12 }, 12), null)

  assert.deepEqual(parseFeedDraft(draft()), draft())
  assert.equal(parseFeedDraft({ ...draft(), version: 0 }), null)
  assert.equal(parseFeedDraft({ ...draft(), text: 1 }), null)
  assert.equal(parseFeedDraft("bad"), null)

  const pending = parseFeedReview(review())
  assert.deepEqual(pending, review())
  const published = parseFeedReview({
    ...review(),
    status: "PENDING_REVIEW",
    moderation: {
      status: "PUBLISHED",
      decision_id: 56,
      publication_id: 78,
    },
  })
  assert.ok(published)
  assert.equal(published.moderation?.status, "PUBLISHED")
  assert.equal(published.moderation?.publication_id, 78)
  assert.equal(parseFeedReview({ ...review(), moderation: "bad" }), null)
  assert.equal(parseFeedReview({ ...review(), moderation: { decision_id: 0 } }), null)
  assert.equal(parseFeedReview({ ...review(), moderation: { status: 1 } }), null)
  assert.equal(parseFeedReview({ ...review(), draft_version: "1" }), null)

  assert.equal(feedDraftPath(12), "/club/provider-feed/drafts/12/")
  assert.equal(
    feedReviewCreatePath(12),
    "/club/provider-feed/drafts/12/review-requests/",
  )
  assert.equal(
    feedReviewDetailPath(12, 34),
    "/club/provider-feed/drafts/12/review-requests/34/",
  )
})

void test("failure classification separates unknown results from conflicts, missing drafts and permission errors", () => {
  assert.equal(classifyFeedFailure(new Error("网络中断")), "uncertain")
  assert.equal(classifyFeedFailure({ status: 0 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 408 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 429 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 503 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 200 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 500, code: 500 }), "uncertain")
  assert.equal(classifyFeedFailure({ status: 409, code: 409 }), "conflict")
  assert.equal(classifyFeedFailure({ status: 404 }), "not_found")
  assert.equal(classifyFeedFailure({ status: 401 }), "forbidden")
  assert.equal(classifyFeedFailure({ status: 403 }), "forbidden")
  assert.equal(classifyFeedFailure({ status: 400 }), "invalid")
  assert.equal(classifyFeedFailure({ status: 422 }), "invalid")
  assert.equal(classifyFeedFailure({ status: 418 }), "rejected")
  assert.equal(feedFailureMessage(new Error("草稿不存在或已撤回"), "失败"), "草稿不存在或已撤回")
  assert.equal(feedFailureMessage(null, "请重试"), "请重试")
})

void test("review outcome trusts moderation and distinguishes approved from published", () => {
  const unloaded = reviewOutcome(null)
  assert.equal(unloaded.status, "PENDING_REVIEW")
  assert.equal(unloaded.label, "待核对")
  assert.doesNotMatch(unloaded.detail, /未提交|尚未提交|从未/)
  assert.match(unloaded.detail, /核对/)
  assert.equal(reviewOutcome(review()).label, "待审核")
  const topLevelOnly = reviewOutcome(review({ status: "PUBLISHED" }))
  assert.equal(topLevelOnly.status, "PENDING_REVIEW")
  assert.notEqual(topLevelOnly.label, "已发布")
  assert.equal(
    reviewOutcome(review({ moderation: { status: "PENDING_REVIEW" } })).status,
    "PENDING_REVIEW",
  )
  const approved = reviewOutcome(
    review({ moderation: { status: "APPROVED", decision_id: 56 } }),
  )
  assert.equal(approved.status, "APPROVED")
  assert.equal(approved.label, "审核通过")
  assert.equal(approved.detail, "审核通过，当前未公开。")
  assert.doesNotMatch(approved.detail, /尚未发布|等待门店发布/)
  assert.notEqual(approved.label, "已发布")
  const published = reviewOutcome(
    review({
      moderation: {
        status: "PUBLISHED",
        decision_id: 56,
        publication_id: 78,
      },
    }),
  )
  assert.equal(published.status, "PUBLISHED")
  assert.equal(published.label, "已发布")
  const rejected = reviewOutcome(
    review({
      moderation: { status: "REJECTED", decision_id: 56, reason: " 含违规词 " },
    }),
  )
  assert.equal(rejected.status, "REJECTED")
  assert.equal(rejected.label, "已驳回")
  assert.equal(rejected.reason, "含违规词")
  assert.equal(
    reviewOutcome(review({ moderation: { status: "TAKEN_DOWN" } })).status,
    "UNKNOWN",
  )
})

void test("review submit availability blocks duplicate review and allows resubmit only after rejection", () => {
  assert.equal(reviewSubmitState(null, null, false).allowed, false)
  const fresh = draft()
  assert.equal(reviewSubmitState(fresh, null, false).label, "送审核")
  assert.equal(reviewSubmitState(fresh, null, false).allowed, true)
  assert.equal(reviewSubmitState(fresh, null, true).allowed, false)

  const staleReview = review({ draft_version: 2 })
  assert.equal(reviewSubmitState(fresh, staleReview, false).allowed, false)

  for (const status of ["PENDING_REVIEW", "APPROVED", "PUBLISHED", "TAKEN_DOWN"]) {
    const state = reviewSubmitState(
      fresh,
      review({ moderation: { status } }),
      false,
    )
    assert.equal(state.allowed, false, status)
  }
  const rejected = reviewSubmitState(
    fresh,
    review({ moderation: { status: "REJECTED", reason: "请修改" } }),
    false,
  )
  assert.equal(rejected.allowed, true)
  assert.equal(rejected.label, "重新送审核")
  const approved = reviewSubmitState(
    fresh,
    review({ moderation: { status: "APPROVED" } }),
    false,
  )
  assert.equal(approved.allowed, false)
  assert.doesNotMatch(approved.helper, /尚未发布|等待门店发布/)
})

void test("request matching requires the same draft, version and complete text", () => {
  const current = draft()
  assert.equal(matchesDraftContent(current, 12, "今晚八点开黑"), true)
  assert.equal(matchesDraftContent(current, 12, "今晚八点开黑 "), false)
  assert.equal(matchesDraftContent(current, 13, "今晚八点开黑"), false)
  assert.equal(matchesDraftContent({ ...current, text: "改过的文字" }, 12, "今晚八点开黑"), false)

  const intent = {
    requestId: "feed-review-1",
    draftId: 12,
    draftVersion: 1,
    text: "今晚八点开黑",
  }
  assert.equal(reviewIntentMatchesDraft(intent, current), true)
  assert.equal(reviewIntentMatchesDraft({ ...intent, draftVersion: 2 }, current), false)
  assert.equal(reviewIntentMatchesDraft({ ...intent, draftId: 13 }, current), false)
  assert.equal(reviewIntentMatchesDraft({ ...intent, text: "旧正文" }, current), false)
  assert.equal(
    matchesReviewDraft(review({ draft_version: 2 }), current),
    false,
  )
  assert.equal(matchesReviewDraft(review(), current), true)
})

void test("本机最近草稿只保存租户、本人、周期内已验证的一小组编号，不覆盖旧版单编号读取", () => {
  const storage = new MemoryStorage()
  const key = feedRecoveryKey("shenglang", "1001", 3)
  assert.ok(key)
  const recentKey = feedRecentKey(key)
  assert.ok(recentKey)
  assert.notEqual(recentKey, key)
  assert.equal(feedRecentKey(null), null)
  assert.equal(writeFeedRecovery(storage, key, { draftId: 7 }), true)
  assert.equal(writeFeedRecent(storage, key, [{ draftId: 12, reviewId: 34 }]), true)
  assert.deepEqual(readFeedRecovery(storage, key), { draftId: 7 })
  assert.deepEqual(readFeedRecent(storage, key), [{ draftId: 12, reviewId: 34 }])
  assert.equal(storage.getItem(recentKey), '[{"draftId":12,"reviewId":34}]')

  assert.equal(
    writeFeedRecent(storage, key, [
      { draftId: 12, text: "正文", identity: "someone", token: "secret" } as unknown as FeedRecovery,
    ]),
    true,
  )
  assert.equal(storage.getItem(recentKey), '[{"draftId":12}]')
  assert.doesNotMatch(storage.getItem(recentKey) ?? "", /正文|someone|secret/)

  const full = normalizeFeedRecent(Array.from({ length: FEED_RECENT_LIMIT }, (_, index) => ({ draftId: index + 1 })))
  const merged = mergeFeedRecent(full, { draftId: 3, reviewId: 30 })
  assert.equal(merged.length, FEED_RECENT_LIMIT)
  assert.deepEqual(merged[0], { draftId: 3, reviewId: 30 })
  assert.equal(merged.filter((item) => item.draftId === 3).length, 1)
  const removed = removeFeedRecent(merged, 3)
  assert.deepEqual(removed[0], { draftId: 1 })
  assert.equal(removed.some((item) => item.draftId === 3), false)

  assert.deepEqual(readFeedRecent(storage, feedRecoveryKey("xinan", "1001", 3)), [])
  assert.deepEqual(readFeedRecent(storage, feedRecoveryKey("shenglang", "1001", 4)), [])
  assert.deepEqual(readFeedRecent(storage, feedRecoveryKey("shenglang", "1002", 3)), [])
  for (const raw of [
    "",
    "null",
    "{}",
    '[{"draftId":0}]',
    '[{"draftId":12,"text":"草稿"}]',
    '[{"draftId":12,"token":"secret"}]',
  ])
    assert.deepEqual(parseFeedRecent(raw), [], raw)
  assert.deepEqual(parseFeedRecent('[{"draftId":12},{"draftId":12,"reviewId":34}]'), [{ draftId: 12 }])

  const broken: FeedStorage = {
    getItem: () => {
      throw new Error("storage blocked")
    },
    setItem: () => {
      throw new Error("quota exceeded")
    },
    removeItem: () => {
      throw new Error("storage blocked")
    },
  }
  assert.deepEqual(readFeedRecent(broken, key), [])
  assert.equal(writeFeedRecent(broken, key, [{ draftId: 1 }]), false)
  assert.equal(writeFeedRecent(storage, null, [{ draftId: 1 }]), false)
})

void test("统一读取核验区分草稿缺失、权限、版本不一致、审核记录缺失与未知结果", async () => {
  const calls: string[] = []
  let draftResult: () => Promise<unknown> = async () => draft()
  let reviewResult: () => Promise<unknown> = async () => review()
  const reader: FeedReader = {
    draft: async (draftId) => {
      calls.push(`draft:${draftId}`)
      return draftResult()
    },
    review: async (draftId, reviewId) => {
      calls.push(`review:${draftId}:${reviewId}`)
      return reviewResult()
    },
  }

  assert.deepEqual(await readFeedRecord(reader, { draftId: 12, reviewId: 34 }), {
    status: "ok",
    draft: draft(),
    review: review(),
  })
  assert.deepEqual(calls, ["draft:12", "review:12:34"])

  calls.length = 0
  assert.deepEqual(await readFeedRecord(reader, { draftId: 12 }), {
    status: "ok",
    draft: draft(),
    review: null,
  })
  assert.deepEqual(calls, ["draft:12"])

  draftResult = async () => {
    throw { status: 404 }
  }
  calls.length = 0
  assert.deepEqual(await readFeedRecord(reader, { draftId: 12, reviewId: 34 }), {
    status: "not_found",
    draftId: 12,
  })
  assert.deepEqual(calls, ["draft:12"])

  draftResult = async () => {
    throw { status: 403, message: "无权查看" }
  }
  assert.deepEqual(await readFeedRecord(reader, { draftId: 12 }), {
    status: "forbidden",
    message: "无权查看",
  })

  draftResult = async () => {
    throw new Error("网络中断")
  }
  const offline = await readFeedRecord(reader, { draftId: 12 })
  assert.equal(offline.status, "error")
  if (offline.status === "error") assert.equal(offline.kind, "uncertain")

  draftResult = async () => ({ ...draft(), id: 13 })
  const malformed = await readFeedRecord(reader, { draftId: 12 })
  assert.equal(malformed.status, "error")
  if (malformed.status === "error") assert.equal(malformed.kind, "uncertain")

  draftResult = async () => draft()
  reviewResult = async () => {
    throw { status: 404 }
  }
  const missingReview = await readFeedRecord(reader, { draftId: 12, reviewId: 34 })
  assert.equal(missingReview.status, "ok")
  if (missingReview.status === "ok") {
    assert.equal(missingReview.review, null)
    assert.equal(missingReview.reviewIssue?.kind, "missing")
    assert.equal(missingReview.draft.id, 12)
  }

  for (const result of [
    async () => {
      throw { status: 403 }
    },
    async () => "not-json-object",
    async () => {
      throw new Error("网络中断")
    },
  ]) {
    reviewResult = result
    const unread = await readFeedRecord(reader, { draftId: 12, reviewId: 34 })
    assert.equal(unread.status, "ok")
    if (unread.status === "ok") {
      assert.equal(unread.reviewIssue?.kind, "unread")
      assert.equal(unread.draft.id, 12)
    }
  }

  reviewResult = async () => review({ draft_version: 2 })
  const mismatch = await readFeedRecord(reader, { draftId: 12, reviewId: 34 })
  assert.equal(mismatch.status, "ok")
  if (mismatch.status === "ok") assert.equal(mismatch.reviewIssue?.kind, "mismatch")
})

void test("提交审核按钮按状态使用明确文案", () => {
  const fresh = draft()
  assert.equal(
    reviewSubmitButtonLabel(reviewSubmitState(fresh, null, false)),
    "提交审核",
  )
  assert.equal(
    reviewSubmitButtonLabel(
      reviewSubmitState(fresh, review({ moderation: { status: "REJECTED", reason: "请修改" } }), false),
    ),
    "重新提交审核",
  )
})

void test("我的动态页保留独立写新动态、本机最近草稿、底部编号查回与准确撤回说明", () => {
  const providerRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..")
  const source = readFileSync(resolve(providerRoot, "src/pages/FeedDrafts.tsx"), "utf8")
  assert.match(source, /readFeedRecord\(/)
  assert.match(source, /写新动态/)
  assert.match(source, /返回原稿/)
  assert.match(source, /本机最近草稿/)
  assert.match(source, /按编号查回/)
  assert.match(source, /<details/)
  assert.match(source, /提交审核/)
  assert.doesNotMatch(source, /送审核/)
  assert.match(source, /提交待核对/)
  assert.match(source, /核对原提交请求/)
  assert.doesNotMatch(source, /未提交审核|尚未提交审核/)
  assert.equal((source.match(/提交审核结果未确认/g) ?? []).length, 1)
  assert.equal((source.match(/撤回结果未确认/g) ?? []).length, 1)
  assert.match(source, /本人无法再按编号查回/)
  assert.match(source, /老板端将不再显示/)
  assert.match(source, /不是门店审核下架记录/)
  assert.equal((source.match(/method:\s*"DELETE"/g) ?? []).length, 1)
  const saveSource = source.slice(
    source.indexOf("async function saveDraft()"),
    source.indexOf("async function submitReview()"),
  )
  assert.doesNotMatch(saveSource, /DELETE|publications|owner-feed/)
  assert.ok(source.split("\n").length < 1000, `FeedDrafts.tsx 当前 ${source.split("\n").length} 行`)
})
