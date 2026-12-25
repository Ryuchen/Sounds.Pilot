/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { isOrderActionAllowed } from "../pages/orders/order-action-recovery.ts"
import type { Application, Order } from "../pages/orders/order-types.ts"

const order: Order = {
  id: 1,
  order_no: "ORD-1",
  status: "PENDING",
  amount: 100,
  expected_income: 80,
  game_rounds: 1,
}

const application = (overrides: Partial<Application> = {}): Application => ({
  id: 11,
  status: "PENDING",
  ready: false,
  is_partner: true,
  partner_confirmed: false,
  members: ["A"],
  ...overrides,
})

void test("an ended registration blocks confirm_team and withdraw", () => {
  const ended = application({ registration_ended: true })
  assert.equal(isOrderActionAllowed(order, "confirm_team", ended), false)
  assert.equal(isOrderActionAllowed(order, "withdraw", ended), false)
})

void test("an open registration keeps the original confirm_team and withdraw rules", () => {
  const open = application({ registration_ended: false })
  assert.equal(isOrderActionAllowed(order, "confirm_team", open), true)
  assert.equal(isOrderActionAllowed(order, "withdraw", open), true)
  const missingFlag = application()
  assert.equal(isOrderActionAllowed(order, "confirm_team", missingFlag), true)
  assert.equal(isOrderActionAllowed(order, "withdraw", missingFlag), true)
})

void test("an ended registration does not change already confirmed or withdrawn rows", () => {
  const confirmed = application({
    registration_ended: true,
    partner_confirmed: true,
  })
  assert.equal(isOrderActionAllowed(order, "confirm_team", confirmed), false)
  const withdrawn = application({
    registration_ended: false,
    status: "WITHDRAWN",
  })
  assert.equal(isOrderActionAllowed(order, "withdraw", withdrawn), false)
})

void test("an ended registration leaves the order level actions untouched", () => {
  const pending = { ...order, allowed_actions: ["GRAB"] }
  assert.equal(
    isOrderActionAllowed(pending, "grab", application({ registration_ended: true })),
    true,
  )
  assert.equal(isOrderActionAllowed(pending, "start"), false)
})
