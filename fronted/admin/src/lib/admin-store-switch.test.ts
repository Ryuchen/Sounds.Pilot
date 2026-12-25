import assert from "node:assert/strict"
import { test } from "node:test"
import {
  adminStoreSwitchActionLabel,
  adminStoreSwitchDescription,
  applyAdminStoreSwitch,
  planAdminStoreSwitch,
  type AdminStoreSwitchDeps,
} from "./admin-store-switch.ts"

function recordingDeps() {
  const calls: string[] = []
  const deps: AdminStoreSwitchDeps = {
    clearSession: (role) => void calls.push(`clearSession:${role}`),
    navigate: (path, options) => void calls.push(`navigate:${path}:${options?.replace ? "replace" : "push"}`),
    switchStore: (slug) => void calls.push(`switchStore:${slug}`),
  }
  return { calls, deps }
}

void test("中立后台入口只退出当前账号并回到登录页，不切店", () => {
  const { calls, deps } = recordingDeps()
  const plan = planAdminStoreSwitch(true, { slug: "store-b", name: "乙店" })
  assert.equal(plan.kind, "relogin")
  applyAdminStoreSwitch(plan, deps)
  assert.deepEqual(calls, ["clearSession:admin", "navigate:/login:replace"])
  assert.equal(calls.some((call) => call.startsWith("switchStore")), false)
})

void test("非中立入口保持原有切店行为", () => {
  const { calls, deps } = recordingDeps()
  const plan = planAdminStoreSwitch(false, { slug: "store-b", name: "乙店" })
  assert.equal(plan.kind, "switch")
  applyAdminStoreSwitch(plan, deps)
  assert.deepEqual(calls, ["switchStore:store-b"])
})

void test("文案如实说明中立入口不能直接切换", () => {
  assert.match(adminStoreSwitchDescription(true, "乙店"), /重新登录/)
  assert.match(adminStoreSwitchDescription(true, "乙店"), /不能在当前登录态直接切换/)
  assert.doesNotMatch(adminStoreSwitchDescription(false, "乙店"), /重新登录/)
  assert.equal(adminStoreSwitchActionLabel(true), "退出当前账号去重新登录")
  assert.equal(adminStoreSwitchActionLabel(false), "确认切换")
})
