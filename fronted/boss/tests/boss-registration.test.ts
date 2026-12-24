import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, useState, type ReactNode } from "react"
import { createServer } from "vite"
import {
  createDomFixture,
  DomElement,
  DomEvent,
  type DomMount,
  type DomNode,
} from "../../shared/tests/dom-fixture.ts"
import {
  REGISTRATION_AGREEMENT_ERROR,
  REGISTRATION_EXPIRED_ERROR,
  REGISTRATION_NICKNAME_ERROR,
  REGISTRATION_PASSWORD_ERROR,
  REGISTRATION_PHONE_ERROR,
  REGISTRATION_SMS_CODE_ERROR,
  REGISTRATION_UNKNOWN_ERROR,
  REGISTRATION_USERNAME_ERROR,
  normalizeRegistrationPhone,
  normalizeRegistrationUsername,
  registrationCountdown,
  registrationErrorCode,
  registrationMaskedPhone,
  registrationNicknameError,
  registrationOutcomeUncertain,
  registrationPasswordError,
  registrationPayload,
  registrationPhoneError,
  registrationSeconds,
  registrationSmsChallenge,
  registrationSmsCodeError,
  registrationSuccess,
  registrationTiming,
  registrationUsernameError,
} from "../src/business/boss-registration-rules.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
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

const originalFocusDescriptor = Object.getOwnPropertyDescriptor(DomElement.prototype, "focus")
const originalNameDescriptor = Object.getOwnPropertyDescriptor(DomElement.prototype, "name")
Object.defineProperty(DomElement.prototype, "focus", {
  configurable: true,
  writable: true,
  value: function focusElement(this: DomElement) {
    this.ownerDocument.activeElement = this
  },
})
Object.defineProperty(DomElement.prototype, "name", {
  configurable: true,
  get: function nameGetter(this: DomElement) {
    return this.getAttribute("name") ?? ""
  },
  set: function nameSetter(this: DomElement, value: string) {
    this.setAttribute("name", String(value))
  },
})
function restoreDomElement() {
  if (originalFocusDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "focus")
  else Object.defineProperty(DomElement.prototype, "focus", originalFocusDescriptor)
  if (originalNameDescriptor === undefined) Reflect.deleteProperty(DomElement.prototype, "name")
  else Object.defineProperty(DomElement.prototype, "name", originalNameDescriptor)
}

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
const { MemoryRouter, Routes, Route } = await server.ssrLoadModule("react-router")
const { default: LoginPage } = await server.ssrLoadModule("/src/business/login.tsx")
const { BossRegistrationForm } = await server.ssrLoadModule("/src/business/boss-registration.tsx")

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
function hasId(container: DomNode, id: string): boolean {
  return allElements(container).some(node => node.getAttribute("id") === id)
}
function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(
    node => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button "${label}"\n${container.textContent}`)
  return found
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
async function setCheckbox(container: DomNode, name: string, checked: boolean) {
  const node = allElements(container).find(
    element => element.tagName === "INPUT" && element.getAttribute("name") === name,
  )
  assert.ok(node, `missing checkbox ${name}`)
  const onChange = reactProps(node).onChange
  assert.equal(typeof onChange, "function")
  await act(async () => {
    (onChange as (event: { target: { checked: boolean } }) => void)({ target: { checked } })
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
let currentMount: DomMount | null = null
async function mountRoot(node: ReactNode, ticks?: number) {
  currentMount = await fixture.mount(node, ticks)
  return currentMount
}
async function mountLogin() {
  const mounted = await mountRoot(
    createElement(
      MemoryRouter,
      { initialEntries: ["/login"] },
      createElement(
        StoreGate,
        { role: "boss" },
        createElement(
          Routes,
          null,
          createElement(Route, { path: "/login", element: createElement(LoginPage) }),
          createElement(Route, { path: "/home", element: createElement("p", null, "主页已进入") }),
        ),
      ),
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
function smsData() {
  return { code: 0, data: { smsChallenge: CHALLENGE, maskedPhone: "138****9951", retryAfter: 60, expiresIn: 300 } }
}

after(async () => {
  await server.close()
  await fixture.teardown()
  restoreDomElement()
})

afterEach(async () => {
  const mounted = currentMount
  currentMount = null
  try {
    await mounted?.close()
  } finally {
    try {
      await fixture.cleanup()
    } finally {
      fixture.document.activeElement = fixture.document.body
      globalThis.fetch = originalFetch
      clearSession("boss")
    }
  }
})

test("boss registration validation, payload and timing rules match the backend contract", () => {
  for (const phone of ["13800001111", " 13800001111 "]) {
    assert.equal(registrationPhoneError(phone), "")
    assert.equal(normalizeRegistrationPhone(phone), "13800001111")
  }
  for (const phone of ["", "12800001111", "1380000111", "138000011112", "+8613800001111", "1380000111a"]) {
    assert.equal(registrationPhoneError(phone), REGISTRATION_PHONE_ERROR)
  }
  for (const code of ["123456", " 123456 "]) assert.equal(registrationSmsCodeError(code), "")
  for (const code of ["12345", "1234567", "abcdef", "123 456"]) {
    assert.equal(registrationSmsCodeError(code), REGISTRATION_SMS_CODE_ERROR)
  }
  for (const username of ["boss", "boss_01", "a.b-c", "A".repeat(32), " boss-new "]) {
    assert.equal(registrationUsernameError(username), "")
    assert.equal(normalizeRegistrationUsername(username), username.trim())
  }
  for (const username of ["", "ab", "A".repeat(33), "a b", "中文账号"]) {
    assert.equal(registrationUsernameError(username), REGISTRATION_USERNAME_ERROR)
  }
  assert.equal(registrationNicknameError(""), "")
  assert.equal(registrationNicknameError("测".repeat(50)), "")
  assert.equal(registrationNicknameError("😀".repeat(50)), "")
  assert.equal(registrationNicknameError("测".repeat(51)), REGISTRATION_NICKNAME_ERROR)
  assert.equal(registrationPasswordError("12345678"), "")
  assert.equal(registrationPasswordError("x".repeat(128)), "")
  assert.equal(registrationPasswordError("😀".repeat(8)), "")
  assert.equal(registrationPasswordError("1234567"), REGISTRATION_PASSWORD_ERROR)
  assert.equal(registrationPasswordError("x".repeat(129)), REGISTRATION_PASSWORD_ERROR)
  assert.equal(registrationPasswordError("😀".repeat(7)), REGISTRATION_PASSWORD_ERROR)

  assert.deepEqual(registrationTiming({ retryAfter: 60, expiresIn: 300 }, 1000), { resendAt: 61000, expiresAt: 301000 })
  assert.deepEqual(registrationTiming({}, 1000), { resendAt: 61000, expiresAt: 301000 })
  assert.equal(registrationSmsChallenge({ smsChallenge: CHALLENGE }), CHALLENGE)
  assert.equal(registrationSmsChallenge({ smsChallenge: "short" }), "")
  assert.equal(registrationMaskedPhone({ maskedPhone: " 138****9951 " }), "138****9951")
  assert.equal(registrationSeconds(61000, 1000), 60)
  assert.equal(registrationSeconds(61000, 61000), 0)
  assert.equal(registrationCountdown(300), "5:00")
  assert.equal(registrationCountdown(59), "0:59")

  const payload = registrationPayload(CHALLENGE, " 123456 ", " boss-new ", " 测试老板 ", "Example-Password-2026")
  assert.deepEqual(payload, {
    smsChallenge: CHALLENGE,
    smsCode: "123456",
    username: "boss-new",
    nickname: "测试老板",
    password: "Example-Password-2026",
  })
  assert.equal("phone" in payload, false)
  assert.equal(REGISTRATION_AGREEMENT_ERROR, "请先阅读并同意《隐私保护协议》")
  assert.equal(REGISTRATION_EXPIRED_ERROR, "验证码已过期，请重新获取")
  assert.match(REGISTRATION_UNKNOWN_ERROR, /登录核对/)

  assert.equal(registrationSuccess({ token: "token", userInfo: { id: "1", role: "customer" } }), true)
  assert.equal(registrationSuccess({ token: "token", userInfo: { id: 1 } }), true)
  assert.equal(registrationSuccess({ token: "", userInfo: { id: "1" } }), false)
  assert.equal(registrationSuccess({ token: "token" }), false)
  assert.equal(registrationSuccess({ token: "token", userInfo: { id: "1", role: 1 } }), false)
  assert.equal(registrationErrorCode({ errorCode: "PHONE_IN_USE" }), "PHONE_IN_USE")
  assert.equal(registrationOutcomeUncertain({ status: 0 }), true)
  assert.equal(registrationOutcomeUncertain(new Error("网络中断")), true)
  assert.equal(registrationOutcomeUncertain({ status: 400, errorCode: "SMS_CODE_EXPIRED" }), false)
  assert.equal(registrationOutcomeUncertain({ status: 409, errorCode: "USERNAME_IN_USE" }), false)
  assert.equal(registrationOutcomeUncertain({ status: 503, errorCode: "WALLET_BOOK_WRITE_PAUSED" }), false)
  assert.equal(registrationOutcomeUncertain({ status: 503, errorCode: "STORE_CLOSURE_STATUS_UNAVAILABLE" }), false)
  assert.equal(registrationOutcomeUncertain({ status: 502 }), true)
  assert.equal(registrationOutcomeUncertain({ status: 500, errorCode: "INTERNAL_ERROR" }), true)
})

test("normal browser replaces the unfinished QR entry with real boss registration and validates before SMS", async () => {
  clearSession("boss")
  const smsBodies: unknown[] = []
  const requests: Array<{ url: string; method: string; headers: Record<string, string> }> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    const method = (init?.method || "GET").toUpperCase()
    const headers = (init?.headers || {}) as Record<string, string>
    requests.push({ url, method, headers })
    if (url.endsWith("/api/users/boss-registration/sms/")) {
      smsBodies.push(JSON.parse(String(init?.body || "{}")))
      return json(smsData())
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  assert.match(container.textContent, /老板账号登录/)
  assert.equal(/微信扫码登录/.test(container.textContent), false)
  assert.match(container.textContent, /微信内打开本页可使用快捷登录/)
  await click(findButton(container, "注册老板账号"))
  assert.match(container.textContent, /验证手机号并设置登录账号、昵称和密码/)
  assert.ok(hasId(container, "register-phone"))
  assert.equal(hasId(container, "register-sms-code"), false)

  await change(byId(container, "register-phone"), "123")
  await submitForm(container)
  assert.match(container.textContent, /请先阅读并同意《隐私保护协议》/)
  assert.equal(smsBodies.length, 0)
  await setCheckbox(container, "privacy_agreement", true)
  await submitForm(container)
  assert.match(container.textContent, /请填写有效的手机号/)
  assert.equal(smsBodies.length, 0)

  await change(byId(container, "register-phone"), " 13800009951 ")
  await submitForm(container)
  assert.equal(smsBodies.length, 1)
  assert.deepEqual(smsBodies[0], { phone: "13800009951" })
  const smsRequest = requests.find(item => item.url.endsWith("/api/users/boss-registration/sms/"))
  assert.ok(smsRequest)
  assert.equal(smsRequest.method, "POST")
  assert.equal(smsRequest.headers.Authorization, undefined)
  assert.equal(smsRequest.headers["X-Store-Slug"], "shenglang")
  assert.match(container.textContent, /验证码已发送至 138\*\*\*\*9951/)
  assert.match(container.textContent, /验证码有效期剩余 \d+:\d{2}/)
  assert.ok(hasId(container, "register-sms-code"))
  const resend = allElements(container).find(
    node => node.tagName === "BUTTON" && /^\d+ 秒$/.test(node.textContent.trim()),
  )
  assert.ok(resend, "missing SMS countdown button")
  assert.equal(resend.hasAttribute("disabled"), true)
  const stored = storageSnapshot()
  for (const secret of ["13800009951", CHALLENGE]) {
    assert.equal(stored.includes(secret), false, `storage must not contain ${secret}`)
  }

  await click(findButton(container, "返回账号登录"))
  assert.match(container.textContent, /老板账号登录/)
  assert.ok(hasId(container, "username"))
})

test("registration preserves input on backend errors, locks duplicate submits and only stores session after success", async () => {
  clearSession("boss")
  const registerBodies: Array<Record<string, unknown>> = []
  let failUsername = true
  let releaseSubmit: ((response: Response) => void) | null = null
  let registerCalls = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-registration/sms/")) return json(smsData())
    if (url.endsWith("/api/users/boss-registration/")) {
      registerCalls += 1
      registerBodies.push(JSON.parse(String(init?.body || "{}")) as Record<string, unknown>)
      if (failUsername) {
        failUsername = false
        return json({ code: 409, errorCode: "USERNAME_IN_USE", msg: "该登录账号已被使用，请更换" }, 409)
      }
      return await new Promise<Response>((resolve) => {
        releaseSubmit = resolve
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "注册老板账号"))
  await setCheckbox(container, "privacy_agreement", true)
  await change(byId(container, "register-phone"), "13800009951")
  await submitForm(container)
  assert.ok(hasId(container, "register-sms-code"))
  await change(byId(container, "register-sms-code"), "123456")
  await change(byId(container, "register-username"), "boss-new")
  await change(byId(container, "register-nickname"), "测试老板")
  await change(byId(container, "register-password"), "Example-Password-2026")
  await submitForm(container)
  assert.equal(registerCalls, 1)
  assert.match(container.textContent, /该登录账号已被使用，请更换/)
  assert.equal(inputValue(container, "register-phone"), "13800009951")
  assert.equal(inputValue(container, "register-sms-code"), "123456")
  assert.equal(inputValue(container, "register-username"), "boss-new")
  assert.equal(inputValue(container, "register-nickname"), "测试老板")
  assert.equal(inputValue(container, "register-password"), "Example-Password-2026")
  assert.ok(hasId(container, "register-sms-code"))
  const beforeSuccess = storageSnapshot()
  for (const secret of ["Example-Password-2026", "123456", CHALLENGE, "13800009951"]) {
    assert.equal(beforeSuccess.includes(secret), false, `storage must not contain ${secret}`)
  }

  await change(byId(container, "register-username"), "boss-ok")
  await act(async () => {
    const form = allElements(container).find(node => node.tagName === "FORM")
    assert.ok(form)
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(registerCalls, 2)
  assert.equal(registerBodies[1]?.["smsChallenge"], CHALLENGE)
  assert.equal(registerBodies[1]?.["smsCode"], "123456")
  assert.equal(registerBodies[1]?.["username"], "boss-ok")
  assert.equal(registerBodies[1]?.["nickname"], "测试老板")
  assert.equal(registerBodies[1]?.["password"], "Example-Password-2026")
  assert.equal("phone" in (registerBodies[1] ?? {}), false)
  assert.equal(byId(container, "register-phone").hasAttribute("disabled"), true)
  assert.equal(findButton(container, "正在注册…").hasAttribute("disabled"), true)

  await act(async () => {
    releaseSubmit?.(json({
      code: 0,
      data: {
        token: "boss-token",
        refreshToken: "boss-refresh",
        userInfo: { id: "301", username: "boss-ok", nickname: "测试老板", role: "customer" },
      },
    }, 201))
    await fixture.settle()
  })
  await fixture.flush(5)
  assert.equal(getSession("boss").token, "boss-token")
  assert.equal(getSession("boss").refresh, "boss-refresh")
  assert.equal(getSession("boss").user?.id, "301")
  assert.match(container.textContent, /主页已进入/)
  const stored = storageSnapshot()
  for (const secret of ["Example-Password-2026", "123456", CHALLENGE]) {
    assert.equal(stored.includes(secret), false, `storage must not contain ${secret}`)
  }
})

test("changing the phone aborts a pending SMS request, discards stale receipts and invalidates the code", async () => {
  clearSession("boss")
  const pending: Array<{ resolve: (response: Response) => void; signal: AbortSignal | undefined }> = []
  let holdFirst = true
  let smsCalls = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-registration/sms/")) {
      smsCalls += 1
      if (holdFirst) {
        holdFirst = false
        return await new Promise<Response>((resolve) => {
          pending.push({ resolve, signal: init?.signal ?? undefined })
        })
      }
      return json({ code: 0, data: { smsChallenge: OTHER_CHALLENGE, maskedPhone: "139****9951", retryAfter: 60, expiresIn: 300 } })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "注册老板账号"))
  await setCheckbox(container, "privacy_agreement", true)
  await change(byId(container, "register-phone"), "13800009951")
  await act(async () => {
    const form = allElements(container).find(node => node.tagName === "FORM")
    assert.ok(form)
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(smsCalls, 1)
  assert.equal(pending.length, 1)
  await change(byId(container, "register-phone"), "13900009951")
  assert.equal(pending[0]?.signal?.aborted, true)
  await act(async () => {
    pending[0]?.resolve(json(smsData()))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.equal(inputValue(container, "register-phone"), "13900009951")
  assert.equal(hasId(container, "register-sms-code"), false)

  await submitForm(container)
  assert.equal(smsCalls, 2)
  assert.ok(hasId(container, "register-sms-code"))
  assert.match(container.textContent, /139\*\*\*\*9951/)
  await change(byId(container, "register-sms-code"), "123456")
  await change(byId(container, "register-phone"), "13900009952")
  assert.equal(hasId(container, "register-sms-code"), false)
  assert.ok(findButton(container, "获取验证码"))
})

test("expired verification codes require a resend while preserving entered registration details", async () => {
  clearSession("boss")
  let registerCalls = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-registration/sms/")) return json(smsData())
    if (url.endsWith("/api/users/boss-registration/")) {
      registerCalls += 1
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      assert.equal(body["phone"], undefined)
      return json({ code: 400, errorCode: "SMS_CODE_EXPIRED", msg: "验证码已失效，请重新获取" }, 400)
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "注册老板账号"))
  await setCheckbox(container, "privacy_agreement", true)
  await change(byId(container, "register-phone"), "13800009951")
  await submitForm(container)
  await change(byId(container, "register-sms-code"), "123456")
  await change(byId(container, "register-username"), "boss-new")
  await change(byId(container, "register-nickname"), "测试老板")
  await change(byId(container, "register-password"), "Example-Password-2026")
  await submitForm(container)
  assert.equal(registerCalls, 1)
  assert.match(container.textContent, /验证码已失效，请重新获取/)
  assert.match(container.textContent, /验证码已过期，请重新获取。/)
  assert.equal(findButton(container, "注册并登录").hasAttribute("disabled"), true)
  assert.equal(inputValue(container, "register-phone"), "13800009951")
  assert.equal(inputValue(container, "register-sms-code"), "123456")
  assert.equal(inputValue(container, "register-username"), "boss-new")
  assert.equal(inputValue(container, "register-nickname"), "测试老板")
  assert.equal(inputValue(container, "register-password"), "Example-Password-2026")
})

test("unknown registration outcome directs to password login first and never stores form secrets", async () => {
  clearSession("boss")
  let registerCalls = 0
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return json(storeEnvelope())
    if (url.endsWith("/api/users/boss-registration/sms/")) return json(smsData())
    if (url.endsWith("/api/users/boss-registration/")) {
      registerCalls += 1
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      assert.equal(body["username"], "boss-new")
      throw new TypeError("connection reset")
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = await mountLogin()
  await click(findButton(container, "注册老板账号"))
  await setCheckbox(container, "privacy_agreement", true)
  await change(byId(container, "register-phone"), "13800009951")
  await submitForm(container)
  await change(byId(container, "register-sms-code"), "123456")
  await change(byId(container, "register-username"), "boss-new")
  await change(byId(container, "register-nickname"), "测试老板")
  await change(byId(container, "register-password"), "Example-Password-2026")
  await submitForm(container)
  assert.equal(registerCalls, 1)
  assert.match(container.textContent, /登录核对/)
  assert.equal(getSession("boss").token, "")
  assert.ok(findButton(container, "去登录核对"))
  assert.equal(byId(container, "register-phone").hasAttribute("disabled"), true)
  assert.equal(inputValue(container, "register-username"), "boss-new")
  const stored = storageSnapshot()
  for (const secret of ["13800009951", "123456", "boss-new", "Example-Password-2026", CHALLENGE]) {
    assert.equal(stored.includes(secret), false, `storage must not contain ${secret}`)
  }

  await click(findButton(container, "去登录核对"))
  assert.match(container.textContent, /老板账号登录/)
  assert.match(container.textContent, /注册结果尚未确认，请先使用该账号和密码登录核对/)
  assert.equal(inputValue(container, "username"), "boss-new")
  assert.equal(inputValue(container, "password"), "Example-Password-2026")
  assert.equal(hasId(container, "register-phone"), false)
  assert.equal(getSession("boss").token, "")
})

test("registration discards a late success after the store session changes", async () => {
  clearSession("boss")
  const registered: unknown[] = []
  const pending: Array<{ resolve: (response: Response) => void; signal: AbortSignal | undefined }> = []
  globalThis.fetch = async (input, init) => {
    const url = String(input)
    if (url.endsWith("/api/users/boss-registration/sms/")) return json(smsData())
    if (url.endsWith("/api/users/boss-registration/")) {
      return await new Promise<Response>((resolve) => {
        pending.push({ resolve, signal: init?.signal ?? undefined })
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  function Harness() {
    const [agreed] = useState(true)
    return createElement(BossRegistrationForm, {
      agreed,
      onRequireAgreement: () => {},
      onCancel: () => {},
      onLogin: () => {},
      onRegistered: (data: unknown) => {
        registered.push(data)
      },
    })
  }

  const { container } = await mountRoot(createElement(Harness), 3)
  await change(byId(container, "register-phone"), "13800009951")
  await submitForm(container)
  await change(byId(container, "register-sms-code"), "123456")
  await change(byId(container, "register-username"), "boss-new")
  await change(byId(container, "register-nickname"), "测试老板")
  await change(byId(container, "register-password"), "Example-Password-2026")
  await submitForm(container)
  assert.equal(pending.length, 1)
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
    pending[0]?.resolve(json({
      code: 0,
      data: { token: "late-token", refreshToken: "late-refresh", userInfo: { id: "301", role: "customer" } },
    }, 201))
    await fixture.settle()
  })
  await fixture.flush(3)
  assert.deepEqual(registered, [])
  assert.equal(getSession("boss").token, "another-tab-token")
  assert.equal(inputValue(container, "register-username"), "boss-new")
})
