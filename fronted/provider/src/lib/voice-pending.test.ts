/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { shouldClearPendingOnSelection } from "./voice-pending.ts"

const rows = [
  { id: 1, available: true },
  { id: 2, available: false },
]

void test("choosing an available recording ends the pending upload check", () => {
  assert.equal(shouldClearPendingOnSelection(1, rows), true)
})

void test("choosing nothing keeps the pending upload check", () => {
  assert.equal(shouldClearPendingOnSelection(null, rows), false)
})

void test("choosing an unavailable or unknown recording keeps the pending check", () => {
  assert.equal(shouldClearPendingOnSelection(2, rows), false)
  assert.equal(shouldClearPendingOnSelection(99, rows), false)
  assert.equal(shouldClearPendingOnSelection(1, []), false)
})
