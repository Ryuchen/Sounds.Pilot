/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import {
  customScheduleSlots,
  formatScheduleSlot,
  isFixedScheduleSlot,
} from "./profile-schedule.ts"

const providerRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..")
const loginSource = readFileSync(resolve(providerRoot, "src/pages/Login.tsx"), "utf8")
const accountSource = readFileSync(resolve(providerRoot, "src/pages/Account.tsx"), "utf8")

void test("provider schedule formatting keeps fixed blocks and cross-midnight slots", () => {
  assert.equal(isFixedScheduleSlot({ weekday: 0, start_minute: 0, end_minute: 360 }), true)
  assert.equal(isFixedScheduleSlot({ weekday: 3, start_minute: 720, end_minute: 1080 }), true)
  assert.equal(isFixedScheduleSlot({ weekday: 0, start_minute: 1110, end_minute: 120 }), false)
  assert.equal(
    formatScheduleSlot({ weekday: 0, start_minute: 1110, end_minute: 120 }),
    "周一 18:30–次日 02:00"
  )
  assert.equal(
    formatScheduleSlot({ weekday: 6, start_minute: 1080, end_minute: 1440 }),
    "周日 18:00–24:00"
  )
  assert.deepEqual(
    customScheduleSlots([
      { weekday: 2, start_minute: 1110, end_minute: 120 },
      { weekday: 0, start_minute: 0, end_minute: 360 },
      { weekday: 0, start_minute: 1110, end_minute: 120 },
    ]),
    [
      { weekday: 0, start_minute: 1110, end_minute: 120 },
      { weekday: 2, start_minute: 1110, end_minute: 120 },
    ]
  )
})

void test("provider login hides the unauthorized QR placeholder and keeps real login paths", () => {
  assert.doesNotMatch(loginSource, /微信扫码登录|待开发|QrCode/)
  assert.match(loginSource, /\/users\/password-login\//)
  assert.match(loginSource, /audience: "provider"/)
  assert.match(loginSource, /useH5Auth\("provider"/)
  assert.match(loginSource, /isWechatBrowser\(\)/)
  assert.match(loginSource, /微信快捷登录/)
  assert.match(loginSource, /requiresOTP/)
  assert.match(loginSource, /switchToSms/)
  assert.match(loginSource, /重新发送/)
})

void test("provider profile exposes real rank, skills and schedule without pending shells", () => {
  assert.doesNotMatch(
    accountSource,
    /PendingFeature|待开放|待开发|尚未生效|自由服务时段|常规服务日/
  )
  assert.match(accountSource, /rank_tier/)
  assert.match(accountSource, /游戏段位/)
  assert.match(accountSource, /service_item_ids/)
  assert.match(accountSource, /\/users\/escorts\/schedule\//)
  assert.match(accountSource, /formatScheduleSlot/)
  assert.match(accountSource, /save\("schedule", \{ slots \}\)/)
  assert.match(accountSource, /updateProviderStatus/)
  assert.match(accountSource, /dispatch_notification_preferences/)
  assert.match(accountSource, /UploadField/)
  assert.match(accountSource, /save\("details"/)
})
