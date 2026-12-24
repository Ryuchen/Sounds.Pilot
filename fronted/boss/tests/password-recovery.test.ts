import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, useState } from "react"
import { createServer } from "vite"
import { createDomFixture, DomEvent, type DomElement, type DomNode } from "../../shared/tests/dom-fixture.ts"
import {
  RECOVERY_CONFIRM_ERROR,
  RECOVERY_PASSWORD_ERROR,
  RECOVERY_PHONE_ERROR,
  RECOVERY_SMS_CODE_ERROR,
  normalizeRecoveryPhone,
  recoveryCountdown,
  recoveryPasswordError,
  recoveryPhoneError,
  recoveryResetPayload,
  recoverySeconds,
  recoverySmsChallenge,
  recoverySmsCodeError,
  recoveryTiming,
} from "../src/business/password-recovery-rules.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    origin: "http://sl.pilot.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/login",
    href: "http://sl.pilot.localhost/boss/#/login",
  },
  globals: {
    history: { state: null, replaceState() {} },
    navigator: { onLine: true, userAgent: "" },
    CustomEvent: DomEvent,
  },
  windowProps: {
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, getSession, persistSession } = await server.ssrLoadModule("@pilot/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { default: LoginPage } = await server.ssrLoadModule("/src/business/login.tsx")
const { PasswordRecoveryForm } = await server.ssrLoadModule("/src/business/password-recovery.tsx")

const originalFetch = globalThis.fetch
const CHALLENGE = "11111111-1111-4111-8111-111111111111"
const OTHER_CHALLENGE = "22222222-2222-4222-8222-222222222222"

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
function byId(container: DomNode, id: string): DomElement {
  const found = allElements(container).find(node => node.getAttribute("id") === id)
  assert.ok(found, `missing #${id}\n${container.textContent}`)
  return found
}
function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(
    node => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button "${label}"\n${container.textContent}`)
  return found
}
function hasId(container: DomNode, id: string): boolean {
  return allElements(container).some(node => node.getAttribute("id") === id)
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(4)
}
async function submitForm(container: DomNode) {
  const form = allElements(container).find(node => node.tagName === "FORM")
  assert.ok(form, "missing form")
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(4)
}
function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find(name => name.startsWith("__reactProps$"))
  assert.ok(key, "mounted input must expose its React props")
  return (node as unknown as Record<string, Record<string, unknown>>)[key]!
}
async function change(node: DomElement, value: string) {
  const onChange = reactProps(node).onChange
  assert.equal(typeof onChange, "function")
  await act(async () => {
    (onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    await fixture.settle()
  })
  await fixture.flush(2)
}
function inputValue(container: DomNode, id: string): string {
  const value = reactProps(byId(container, id)).value
  return typeof value === "string" ? value : ""
}
function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  })
}
function storeEnvelope() {
  return {
    code: 0,
    msg: "ok",
    data: {
      id: 1,
      slug: "shenglang",
      name: "声浪电竞",
      currency_name: "浪花",
      status: "ACTIVE",
      is_active: true,
      boss_url: "/",
      provider_url: "/player/",
      admin_url: "/admin/",
    },
  }
}
async function mountLogin() {
  const mounted = await fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/login"] },
      createElement(StoreGate, { role: "boss" }, createElement(LoginPage)),
    ),
    5,
  )
  return mounted.container
}
function storageSnapshot() {
  const entries: string[] = []
  for (const storage of [fixture.localStorage, fixture.sessionStorage]) {
    if (!storage) continue
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index)
      if (key) entries.push(`${key}=${storage.getItem(key) ?? ""}`)
    }
  }
  return entries.join("\n")
}

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

test("recovery validation and payload rules match the backend contract", () => {
  for (const phone of ["13800009951", " 13800009951 ", "12345", "12345678901234567890"]) {
    assert.equal(recoveryPhoneError(phone), "")
    assert.equal(normalizeRecoveryPhone(phone), phone.trim())
  }
  for (const phone of ["", "1234", "123456789012345678901", "1380000a951", "+8613800009951", "１３８００００９９５１"]) {
    assert.equal(recoveryPhoneError(phone), RECOVERY_PHONE_ERROR)
  }
  assert.equal(recoverySmsCodeError("123456"), "")
  for (const code of ["12345", "1234567", "abcdef", "123 456"]) {
    assert.equal(recoverySmsCodeError(code), RECOVERY_SMS_CODE_ERROR)
  }
  assert.equal(recoveryPasswordError("12345678", "12345678"), "")
  assert.equal(recoveryPasswordError("x".repeat(128), "x".repeat(128)), "")
  assert.equal(recoveryPasswordError("😀".repeat(8), "😀".repeat(8)), "")
  assert.equal(recoveryPasswordError("1234567", "1234567"), RECOVERY_PASSWORD_ERROR)
  assert.equal(recoveryPasswordError("x".repeat(129), "x".repeat(129)), RECOVERY_PASSWORD_ERROR)
  assert.equal(recoveryPasswordError("😀".repeat(7), "😀".repeat(7)), RECOVERY_PASSWORD_ERROR)
  assert.equal(recoveryPasswordError("12345678", "12345679"), RECOVERY_CONFIRM_ERROR)

  assert.deepEqual(recoveryTiming({ retryAfter: 60, expiresIn: 300 }, 1000), { resendAt: 61000, expiresAt: 301000 })
  assert.deepEqual(recoveryTiming({}, 1000), { resendAt: 61000, expiresAt: 301000 })
  assert.equal(recoverySmsChallenge({ smsChallenge: CHALLENGE }), CHALLENGE)
  assert.equal(recoverySmsChallenge({ smsChallenge: "short" }), "")
  assert.equal(recoverySeconds(61000, 1000), 60)
  assert.equal(recoverySeconds(61000, 61000), 0)
  assert.equal(recoveryCountdown(300), "5:00")
  assert.equal(recoveryCountdown(59), "0:59")

  assert.deepEqual(recoveryResetPayload(CHALLENGE, " 123456 ", "new-password", " "), {
    smsChallenge: CHALLENGE,
    smsCode: "123456",
    password: "new-password",
  })
  assert.deepEqual(recoveryResetPayload(CHALLENGE, "123456", "new-password", " 123456 "), {
    smsChallenge: CHALLENGE,
    smsCode: "123456",
    password: "new-password",
    otpCode: "123456",
  })
})

test("boss recovery submits real anonymous requests, accepts 202/no-data, clears secrets and never auto signs in", async () => {
  clearSession("boss")
  const smsBodies: unknown[] = []
  const resetBodies: unknown[] = []
  const requests: Array<{ url: string; method: string; headers: Record<string, string> }> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    const method = (init?.method || "GET").toUpperCase()
    const headers = (init?.headers || {}) as Record<string, string>
    requests.push({ url, method, headers })
    if (url.endsWith("/api/users/boss-password-recovery/sms/")) {
      smsBodies.push(JSON.parse(String(init?.body || "{}")))
      return json({
        code: 0,
        msg: "请留意本机短信，稍后可重新申请。",
        data: { smsChallenge: CHALLENGE, retryAfter: 60, expiresIn: 300 },
      }, 202)
    }
    if (url.endsWith("/api/users/boss-password-recovery/")) {
      resetBodies.push(JSON.parse(String(init?.body || "{}")))
      return json({ code: 0, msg: "密码已设置，请重新登录。" })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  assert.match(container.textContent, /老板账号登录/)
  await change(byId(container, "username"), "boss01")
  await change(byId(container, "password"), "old-password")
  await click(findButton(container, "忘记密码？"))
  assert.match(container.textContent, /找回密码/)
  assert.match(container.textContent, /返回密码登录/)

  await change(byId(container, "recovery-phone"), "123")
  await submitForm(container)
  assert.match(container.textContent, /请填写有效的手机号/)
  assert.equal(smsBodies.length, 0)

  await change(byId(container, "recovery-phone"), " 13800009951 ")
  await submitForm(container)
  assert.equal(smsBodies.length, 1)
  assert.deepEqual(smsBodies[0], { phone: "13800009951" })
  const smsRequest = requests.find(item => item.url.includes("/boss-password-recovery/sms/"))
  assert.ok(smsRequest)
  assert.equal(smsRequest.method, "POST")
  assert.equal(smsRequest.headers.Authorization, undefined)
  assert.equal(smsRequest.headers["X-Store-Slug"], "shenglang")
  assert.match(container.textContent, /请留意本机短信，稍后可重新申请。/)
  assert.match(container.textContent, /动态验证码或恢复码（选填）/)
  assert.match(container.textContent, /已绑定验证器的账号必填/)
  assert.match(container.textContent, /验证码有效期剩余 \d+:\d{2}/)
  assert.ok(hasId(container, "recovery-sms-code"))
  const resendButton = allElements(container).find(
    node => node.tagName === "BUTTON" && /^\d+ 秒$/.test(node.textContent.trim()),
  )
  assert.ok(resendButton, "missing SMS countdown button")
  assert.equal(resendButton.hasAttribute("disabled"), true)
  await click(resendButton)
  assert.equal(smsBodies.length, 1)
  const challengeStorage = storageSnapshot()
  for (const secret of ["13800009951", CHALLENGE]) {
    assert.equal(challengeStorage.includes(secret), false, `storage must not contain ${secret}`)
  }

  await change(byId(container, "recovery-sms-code"), "12345")
  await submitForm(container)
  assert.match(container.textContent, /请输入 6 位短信验证码/)
  assert.equal(resetBodies.length, 0)
  await change(byId(container, "recovery-sms-code"), "123456")
  await change(byId(container, "recovery-password"), "short")
  await change(byId(container, "recovery-confirmation"), "short")
  await submitForm(container)
  assert.match(container.textContent, /登录密码须为 8–128 位/)
  await change(byId(container, "recovery-password"), "new-password")
  await change(byId(container, "recovery-confirmation"), "different-password")
  await submitForm(container)
  assert.match(container.textContent, /两次输入的密码不一致/)
  assert.equal(resetBodies.length, 0)

  await change(byId(container, "recovery-confirmation"), "new-password")
  await submitForm(container)
  assert.equal(resetBodies.length, 1)
  assert.deepEqual(resetBodies[0], {
    smsChallenge: CHALLENGE,
    smsCode: "123456",
    password: "new-password",
  })
  const resetRequest = requests.find(item => item.url.endsWith("/api/users/boss-password-recovery/"))
  assert.ok(resetRequest)
  assert.equal(resetRequest.method, "POST")
  assert.equal(resetRequest.headers.Authorization, undefined)
  assert.equal(resetRequest.headers["X-Store-Slug"], "shenglang")

  assert.match(container.textContent, /老板账号登录/)
  assert.match(container.textContent, /密码已设置，请重新登录。/)
  assert.equal(hasId(container, "recovery-phone"), false)
  assert.equal(inputValue(container, "username"), "boss01")
  assert.equal(inputValue(container, "password"), "")
  assert.equal(getSession("boss").token, "")
  assert.equal(requests.some(item => item.url.includes("/users/password-login/")), false)
  const stored = storageSnapshot()
  for (const secret of ["13800009951", "123456", "new-password", CHALLENGE]) {
    assert.equal(stored.includes(secret), false, `storage must not contain ${secret}`)
  }
})

test("recovery sends one SMS at a time, invalidates an old challenge when the phone changes and drops late receipts", async () => {
  clearSession("boss")
  const smsBodies: Array<{ phone?: string }> = []
  const pending: Array<{ resolve: (response: Response) => void; signal: AbortSignal | undefined }> = []
  let holdSms = true
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-password-recovery/sms/")) {
      smsBodies.push(JSON.parse(String(init?.body || "{}")) as { phone?: string })
      if (holdSms) {
        return await new Promise<Response>((resolve) => {
          pending.push({ resolve, signal: init?.signal ?? undefined })
        })
      }
      return json({
        code: 0,
        msg: "请留意本机短信，稍后可重新申请。",
        data: { smsChallenge: CHALLENGE, retryAfter: 60, expiresIn: 300 },
      }, 202)
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "忘记密码？"))
  await change(byId(container, "recovery-phone"), "13800009951")
  await act(async () => {
    const form = allElements(container).find(node => node.tagName === "FORM")
    assert.ok(form)
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(smsBodies.length, 1)
  assert.equal(pending.length, 1)

  await change(byId(container, "recovery-phone"), "13900009951")
  assert.equal(pending[0]!.signal?.aborted, true)
  await act(async () => {
    pending[0]!.resolve(json({
      code: 0,
      msg: "旧号码回执",
      data: { smsChallenge: OTHER_CHALLENGE, retryAfter: 60, expiresIn: 300 },
    }, 202))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(hasId(container, "recovery-sms-code"), false)
  assert.equal(inputValue(container, "recovery-phone"), "13900009951")

  holdSms = false
  await submitForm(container)
  assert.equal(smsBodies.length, 2)
  assert.deepEqual(smsBodies[1], { phone: "13900009951" })
  assert.ok(hasId(container, "recovery-sms-code"))

  await change(byId(container, "recovery-phone"), "13900009952")
  assert.equal(hasId(container, "recovery-sms-code"), false)
  assert.ok(findButton(container, "获取验证码"))
})

test("recovery rejects stale session receipts and cancel aborts an in-flight reset", async () => {
  clearSession("boss")
  const resetBodies: unknown[] = []
  const pendingResets: Array<{ resolve: (response: Response) => void; signal: AbortSignal | undefined }> = []
  const succeeded: string[] = []
  let canceled = 0
  function RecoveryHarness() {
    const [active, setActive] = useState(true)
    return active
      ? createElement(PasswordRecoveryForm, {
          onCancel: () => {
            canceled += 1
            setActive(false)
          },
          onSuccess: (message: string) => {
            succeeded.push(message)
          },
        })
      : createElement("p", null, "已返回密码登录")
  }
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-password-recovery/sms/")) {
      return json({
        code: 0,
        msg: "请留意本机短信，稍后可重新申请。",
        data: { smsChallenge: CHALLENGE, retryAfter: 60, expiresIn: 300 },
      }, 202)
    }
    if (url.endsWith("/api/users/boss-password-recovery/")) {
      resetBodies.push(JSON.parse(String(init?.body || "{}")))
      return await new Promise<Response>((resolve) => {
        pendingResets.push({ resolve, signal: init?.signal ?? undefined })
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { container } = await fixture.mount(createElement(RecoveryHarness), 3)
  await change(byId(container, "recovery-phone"), "13800009951")
  await submitForm(container)
  assert.ok(hasId(container, "recovery-sms-code"))
  await change(byId(container, "recovery-sms-code"), "123456")
  await change(byId(container, "recovery-password"), "new-password")
  await change(byId(container, "recovery-confirmation"), "new-password")

  await submitForm(container)
  assert.equal(resetBodies.length, 1)
  assert.equal(pendingResets.length, 1)
  await act(async () => {
    persistSession("boss", {
      token: "another-tab-token",
      refresh: "another-tab-refresh",
      user: { id: 202, role: "customer", nickname: "另一会话" },
    })
    await fixture.settle()
  })
  await fixture.flush(3)
  await act(async () => {
    pendingResets[0]!.resolve(json({ code: 0, msg: "密码已设置，请重新登录。" }))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(hasId(container, "recovery-password"), true)
  assert.deepEqual(succeeded, [])

  clearSession("boss")
  await fixture.flush(3)
  await submitForm(container)
  assert.equal(resetBodies.length, 2)
  assert.equal(pendingResets.length, 2)
  await click(findButton(container, "返回密码登录"))
  assert.equal(pendingResets[1]!.signal?.aborted, true)
  await act(async () => {
    pendingResets[1]!.resolve(json({ code: 0, msg: "密码已设置，请重新登录。" }))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(canceled, 1)
  assert.match(container.textContent, /已返回密码登录/)
  assert.deepEqual(succeeded, [])
  assert.equal(getSession("boss").token, "")
})

test("recovery preserves backend error copy and user input for retry", async () => {
  clearSession("boss")
  let failSms = true
  let failReset = true
  const resetBodies: Array<Record<string, unknown>> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-password-recovery/sms/")) {
      if (failSms) return json({ code: 503, msg: "短信通道暂时不可用" }, 503)
      return json({
        code: 0,
        msg: "请留意本机短信，稍后可重新申请。",
        data: { smsChallenge: CHALLENGE, retryAfter: 60, expiresIn: 300 },
      }, 202)
    }
    if (url.endsWith("/api/users/boss-password-recovery/")) {
      resetBodies.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>)
      if (failReset) {
        return json({ code: 400, errorCode: "BOSS_RECOVERY_INVALID", msg: "验证未通过，请核对输入或重新申请。" }, 400)
      }
      return json({ code: 0, msg: "密码已设置，请重新登录。" })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "忘记密码？"))
  await change(byId(container, "recovery-phone"), "13800009951")
  await submitForm(container)
  assert.match(container.textContent, /短信通道暂时不可用/)
  assert.equal(inputValue(container, "recovery-phone"), "13800009951")
  assert.equal(hasId(container, "recovery-sms-code"), false)

  failSms = false
  await submitForm(container)
  assert.ok(hasId(container, "recovery-sms-code"))
  await change(byId(container, "recovery-sms-code"), "123456")
  await change(byId(container, "recovery-otp"), "654321")
  await change(byId(container, "recovery-password"), "new-password")
  await change(byId(container, "recovery-confirmation"), "new-password")
  await submitForm(container)
  assert.equal(resetBodies.length, 1)
  assert.deepEqual(resetBodies[0], {
    smsChallenge: CHALLENGE,
    smsCode: "123456",
    password: "new-password",
    otpCode: "654321",
  })
  assert.match(container.textContent, /验证未通过，请核对输入或重新申请。/)
  assert.equal(inputValue(container, "recovery-sms-code"), "123456")
  assert.equal(inputValue(container, "recovery-otp"), "654321")
  assert.equal(inputValue(container, "recovery-password"), "new-password")
  assert.equal(inputValue(container, "recovery-confirmation"), "new-password")
  assert.ok(hasId(container, "recovery-sms-code"))

  failReset = false
  await submitForm(container)
  assert.equal(resetBodies.length, 2)
  assert.match(container.textContent, /密码已设置，请重新登录。/)
  assert.equal(getSession("boss").token, "")
})
