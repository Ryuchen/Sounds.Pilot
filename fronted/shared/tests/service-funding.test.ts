import assert from "node:assert/strict"
import test from "node:test"
import { formatPilotCoin } from "@pilot/money"
import { legacyServiceUnitPrice, serviceFundingSelection, serviceQuoteUnits } from "../src/service-funding.ts"

test("the same whole-coin choice travels in the quote's wallet unit", () => {
  const old = serviceFundingSelection("8", 2, serviceQuoteUnits(undefined))
  const current = serviceFundingSelection("8", 2, serviceQuoteUnits(100))
  assert.deepEqual(old, { gift_balance_amount: 80, compensation_balance_amount: 20 })
  assert.deepEqual(current, { coin_units_per_coin: 100, gift_balance_amount: 800, compensation_balance_amount: 200 })
  assert.equal(formatPilotCoin(2919 - current.gift_balance_amount - current.compensation_balance_amount, 100), "19")
  assert.equal(formatPilotCoin(current.gift_balance_amount, 100), "8")
})

test("unknown denominations and inputs that cannot be submitted as whole coins fail", () => {
  assert.throws(() => serviceQuoteUnits(null), /单位/)
  assert.throws(() => serviceQuoteUnits(25), /单位/)
  for (const value of ["8.5", -1, Infinity, "1e2", 214748365])
    assert.throws(() => serviceFundingSelection(value, 2, 100), /非负整数店币/)
  assert.equal(serviceFundingSelection(214748364, "", 100).gift_balance_amount, 21474836400)
})

test("catalog unit prices keep the original unit used by order and reservation confirmations", () => {
  assert.equal(legacyServiceUnitPrice(18800, undefined), 18800)
  assert.equal(legacyServiceUnitPrice(188000, 100), 18800)
  assert.throws(() => legacyServiceUnitPrice(188001, 100), /单价/)
  assert.throws(() => legacyServiceUnitPrice(null, 100), /单价/)
})
