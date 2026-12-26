/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { checklistEditor, quickConfigGroups, type QuickCatalog } from "./quick-config.ts"

const perms = (...codes: string[]) => (permission: string) => codes.includes(permission)
const emptyCatalog: QuickCatalog = { legacy: [], policies: [] }

void test("就绪清单房间确认时限对有查看或编辑权限以及开店设置开放", () => {
  for (const permission of ["order:view", "dictionary:view", "dictionary:edit"]) {
    assert.equal(
      checklistEditor("room_confirmation", false, perms(permission)),
      "room-confirmation",
      permission,
    )
  }
  assert.equal(checklistEditor("room_confirmation", true, perms()), "room-confirmation")
  assert.equal(checklistEditor("room_confirmation", false, perms("withdraw:view")), undefined)
  assert.equal(checklistEditor("room_confirmation", false, perms()), undefined)
  assert.equal(
    checklistEditor("withdraw", false, perms("withdraw:config", "withdraw:view")),
    "withdraw",
  )
})

void test("快捷配置按查看或编辑权限展示房间确认时限入口，且不含 undefined 项", () => {
  for (const permission of ["order:view", "dictionary:view", "dictionary:edit"]) {
    const groups = quickConfigGroups(emptyCatalog, false, perms(permission))
    assert.ok(groups.every(group => group.entries.every(item => item !== undefined)))
    const dispatch = groups.find(group => group.title === "派单与接单")
    assert.ok(dispatch, permission)
    const entry = dispatch.entries.find(
      item => "editor" in item && item.editor === "room-confirmation",
    )
    assert.ok(entry && "editor" in entry, permission)
    assert.equal(entry.editor, "room-confirmation")
  }
  const setupGroups = quickConfigGroups(emptyCatalog, true, perms())
  assert.ok(setupGroups.every(group => group.entries.every(item => item !== undefined)))
  assert.ok(
    setupGroups.some(group =>
      group.entries.some(item => "editor" in item && item.editor === "room-confirmation"),
    ),
  )
  const hidden = quickConfigGroups(emptyCatalog, false, perms("withdraw:view"))
  assert.ok(
    hidden.every(group =>
      group.entries.every(item => !("editor" in item) || item.editor !== "room-confirmation"),
    ),
  )
})

void test("就绪清单预约确认和付款时限对有查看或编辑权限以及开店设置开放", () => {
  for (const permission of ["order:view", "dictionary:view", "dictionary:edit"]) {
    assert.equal(
      checklistEditor("reservation_deadlines", false, perms(permission)),
      "reservation-deadlines",
      permission,
    )
  }
  assert.equal(checklistEditor("reservation_deadlines", true, perms()), "reservation-deadlines")
  assert.equal(checklistEditor("reservation_deadlines", false, perms("withdraw:view")), undefined)
  assert.equal(checklistEditor("reservation_deadlines", false, perms()), undefined)
})

void test("快捷配置按查看或编辑权限展示预约确认和付款时限入口，且不含 undefined 项", () => {
  for (const permission of ["order:view", "dictionary:view", "dictionary:edit"]) {
    const groups = quickConfigGroups(emptyCatalog, false, perms(permission))
    assert.ok(groups.every(group => group.entries.every(item => item !== undefined)))
    const dispatch = groups.find(group => group.title === "派单与接单")
    assert.ok(dispatch, permission)
    const entry = dispatch.entries.find(
      item => "editor" in item && item.editor === "reservation-deadlines",
    )
    assert.ok(entry && "editor" in entry, permission)
    assert.equal(entry.title, "预约确认和付款时限")
    assert.equal(entry.editor, "reservation-deadlines")
  }
  const setupGroups = quickConfigGroups(emptyCatalog, true, perms())
  assert.ok(setupGroups.every(group => group.entries.every(item => item !== undefined)))
  assert.ok(
    setupGroups.some(group =>
      group.entries.some(item => "editor" in item && item.editor === "reservation-deadlines"),
    ),
  )
  const hidden = quickConfigGroups(emptyCatalog, false, perms("withdraw:view"))
  assert.ok(
    hidden.every(group =>
      group.entries.every(item => !("editor" in item) || item.editor !== "reservation-deadlines"),
    ),
  )
})
