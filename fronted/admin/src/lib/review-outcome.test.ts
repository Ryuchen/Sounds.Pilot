import assert from "node:assert/strict"
import { test } from "node:test"
import { isReviewOutcomeUnknown } from "./review-outcome.ts"

void test("明确业务拒绝不算结果待核对", () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    assert.equal(isReviewOutcomeUnknown({ status }), false, `status ${status}`)
  }
})

void test("网络中断、5xx、408 与 429 算结果待核对", () => {
  assert.equal(isReviewOutcomeUnknown(new TypeError("Failed to fetch")), true)
  assert.equal(isReviewOutcomeUnknown({ status: 0 }), true)
  assert.equal(isReviewOutcomeUnknown({}), true)
  assert.equal(isReviewOutcomeUnknown(undefined), true)
  assert.equal(isReviewOutcomeUnknown(null), true)
  for (const status of [408, 429, 500, 502, 503]) {
    assert.equal(isReviewOutcomeUnknown({ status }), true, `status ${status}`)
  }
})
