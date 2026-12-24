import assert from "node:assert/strict"
import test from "node:test"
import { amountToPilotCoin } from "./format"
import { matchesSegmentRefundPreview, segmentRefundPreviewBody, segmentRefundPreviewUnits } from "./segment-refund-review"

void test("普通逐段试算按服务端确认的账本单位提交整店币", () => {
  assert.equal(segmentRefundPreviewUnits({ segment_refund_preview: {kind: "ORDINARY", coin_units_per_coin: 100} }), 100)
  assert.equal(segmentRefundPreviewUnits({ segment_refund_preview: {kind: "ORDINARY", coin_units_per_coin: 10} }), 10)
  assert.equal(segmentRefundPreviewUnits({ segment_refund_preview: {kind: "POINTS", coin_units_per_coin: 10} }), null)
  assert.equal(segmentRefundPreviewUnits({ segment_refund_preview: {kind: "ORDINARY", coin_units_per_coin: "100"} }), null)
  assert.equal(segmentRefundPreviewUnits({}), null)
  assert.deepEqual(segmentRefundPreviewBody("600", 10), {refund_amount: 6000, coin_units_per_coin: 10})
  assert.deepEqual(segmentRefundPreviewBody("600", 100, [42]), {
    refund_amount: 60000, coin_units_per_coin: 100, affected_provider_account_ids: [42],
  })
  for (const input of ["", "0", "6.01", "1e2", "9007199254740992"]) {
    assert.throws(() => segmentRefundPreviewBody(input, 100), /整数店币/)
  }
})

void test("逐段试算校验原值和只读边界后才向下取整展示", () => {
  const request = segmentRefundPreviewBody("600", 100, [42])
  const quote = {order_id: 19, refund_amount: 60000, coin_units_per_coin: 100, executable: false,
    candidates: [{account_id: 42, original_share: 60000}], scope: [42], scope_locked: false,
    burdens: [{account_id: 42, wallet_amount: 3005, deposit_amount: 7007, shortfall: 1988}], payment_sources: []}
  assert.equal(matchesSegmentRefundPreview(quote, 19, request), true)
  const [burden] = quote.burdens
  assert.ok(burden, "试算应返回一条分摊明细")
  assert.equal(amountToPilotCoin(burden.wallet_amount, request.coin_units_per_coin), "30")
  assert.equal(amountToPilotCoin(burden.deposit_amount, request.coin_units_per_coin), "70")
  assert.equal(amountToPilotCoin(burden.shortfall, request.coin_units_per_coin), "19")
  for (const changed of [{order_id: 20}, {refund_amount: 6000}, {coin_units_per_coin: 10},
    {coin_units_per_coin: undefined}, {scope: [43]}, {executable: true}]) {
    assert.equal(matchesSegmentRefundPreview({...quote, ...changed}, 19, request), false)
  }
  assert.equal(matchesSegmentRefundPreview({...quote, refund_amount: 6000, coin_units_per_coin: undefined},
    19, segmentRefundPreviewBody("600", 10, [42])), true)
})
