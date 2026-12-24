import assert from "node:assert/strict"
import { test } from "node:test"
import { parseDepositTarget } from "../src/lib/format.ts"

test("deposit target validates raw input text without numeric coercion", () => {
  assert.equal(parseDepositTarget("1.00000000000000001", 10), undefined)
  assert.equal(parseDepositTarget("0", 10), undefined)
  assert.equal(parseDepositTarget("1.20", 10), 120)
  assert.equal(parseDepositTarget("1.20", 100), 1200)
  assert.equal(parseDepositTarget("1e2", 10), undefined)
  assert.equal(parseDepositTarget("1.234", 10), undefined)
  assert.equal(parseDepositTarget("0.01", 10), 1)
  assert.equal(parseDepositTarget("21474836.47", 10), 2147483647)
  assert.equal(parseDepositTarget("21474836.48", 10), undefined)
})
