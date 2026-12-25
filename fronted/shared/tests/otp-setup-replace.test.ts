import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import { act, createElement } from "react"
import { createDomFixture, DomEvent, type DomElement, type DomNode } from "./dom-fixture.ts"

const copied: string[] = []
let clipboardShouldFail = false
const navigatorStub = {
  clipboard: {
    writeText: async (value: string) => {
      if (clipboardShouldFail) throw new Error("clipboard denied")
      copied.push(value)
    },
  },
}

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "http:",
    hostname: "sl.pilot.localhost",
    host: "sl.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/security",
    href: "http://sl.pilot.localhost/#/security",
  },
  globals: { navigator: navigatorStub },
})

const { MemoryRouter, Route, Routes } = await import("react-router")
const { OtpSetupPanel, isReplaceChallengeInvalid, isReplaceStartCode, otpReplaceErrorMessage } = await import("../src/otp-setup.tsx")
const { ApiError } = await import("../src/client.ts")
const { clearSession, getSession, persistSession } = await import("../src/session.ts")

const originalFetch = globalThis.fetch
const CHALLENGE = "11111111-1111-4111-8111-111111111111"
const SECRET = "JBSWY3DPEHPK3PXP"
const QR = "data:image/png;base64,AAAA"
const RECOVERY = [
  "AAAA1111-BBBB2222",
  "CCCC3333-DDDD4444",
  "EEEE5555-FFFF6666",
  "77778888-9999AAAA",
  "BBBBCCCC-DDDDEEEE",
  "FFFF0000-11112222",
  "33334444-55556666",
  "77778888-9999BBBB",
]

type RecordedRequest = {
  method: string
  url: string
  body: Record<string, unknown> | null
  authorization: string | null
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  })
}
const ok = (data: unknown) => json({ code: 0, data })
const fail = (status: number, errorCode: string, msg: string, extra: Record<string, unknown> = {}) =>
  json({ code: status, errorCode, msg, data: null, ...extra }, status)
const replacedChallenge = () => ok({
  requiresOTPSetup: true,
  otpChallenge: CHALLENGE,
  otpSecret: SECRET,
  otpUri: `otpauth://totp/Pilot:boss?secret=${SECRET}`,
  otpQr: QR,
  expiresIn: 600,
})

function installFetch(handler: (request: RecordedRequest) => Response | Promise<Response>) {
  const requests: RecordedRequest[] = []
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const rawBody = init?.body
    const body = typeof rawBody === "string" ? JSON.parse(rawBody) as Record<string, unknown> : null
    const headers = init?.headers as Record<string, string> | undefined
    const request: RecordedRequest = {
      method: (init?.method || "GET").toUpperCase(),
      url: String(input),
      body,
      authorization: headers?.Authorization ?? null,
    }
    requests.push(request)
    return handler(request)
  }) as typeof fetch
  return requests
}

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
const textOf = (node: DomNode) => node.textContent.trim()
function findButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(node => node.tagName === "BUTTON" && textOf(node).includes(label))
  assert.ok(found, `missing button "${label}"\n${textOf(container)}`)
  return found
}
function queryButton(container: DomNode, label: string): DomElement | undefined {
  return allElements(container).find(node => node.tagName === "BUTTON" && textOf(node).includes(label))
}
function findInput(container: DomNode): DomElement {
  const found = allElements(container).find(node => node.tagName === "INPUT")
  assert.ok(found, `missing input\n${textOf(container)}`)
  return found
}
function findForm(container: DomNode): DomElement {
  const found = allElements(container).find(node => node.tagName === "FORM")
  assert.ok(found, `missing form\n${textOf(container)}`)
  return found
}
function reactProps(node: DomElement): Record<string, unknown> {
  const key = Object.keys(node).find(name => name.startsWith("__reactProps$"))
  assert.ok(key, `mounted <${node.tagName}> must expose React props`)
  const props = (node as unknown as Record<string, Record<string, unknown>>)[key]
  assert.ok(props, `missing React props for <${node.tagName}>`)
  return props
}
function isDisabled(node: DomElement): boolean {
  return node.hasAttribute("disabled") || Boolean(reactProps(node).disabled)
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}
async function changeInput(node: DomElement, value: string) {
  const onChange = reactProps(node).onChange
  assert.equal(typeof onChange, "function", "input must expose onChange")
  await act(async () => {
    ;(onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    await fixture.settle()
  })
  await fixture.flush(4)
}
async function submitForm(container: DomNode) {
  const form = findForm(container)
  await act(async () => {
    form.dispatchEvent(new DomEvent("submit", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(8)
}

async function mountPanel(role: "boss" | "provider" | "admin" = "boss") {
  return fixture.mount(
    createElement(
      MemoryRouter,
      { initialEntries: ["/security"] },
      createElement(
        Routes,
        null,
        createElement(Route, { path: "/security", element: createElement(OtpSetupPanel, { role }) }),
        createElement(Route, { path: "/login", element: createElement("p", null, "登录页") }),
      ),
    ),
    8,
  )
}
function loginBoss() {
  persistSession("boss", {
    token: "boss-token",
    refresh: "boss-refresh",
    user: { id: 101, role: "customer" },
  })
}
const bossSessionKey = "pilot:store:shenglang:pilot:fronted:boss:session:v1"

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
  clearSession("admin")
  copied.length = 0
  clipboardShouldFail = false
})

after(async () => {
  await fixture.teardown()
})

test("replace helpers classify codes, challenge failures and backend error messages", () => {
  assert.equal(isReplaceStartCode("123456"), true)
  assert.equal(isReplaceStartCode(" 123456 "), true)
  assert.equal(isReplaceStartCode("AAAA1111-BBBB2222"), true)
  assert.equal(isReplaceStartCode("aaaa1111bbbb2222"), true)
  assert.equal(isReplaceStartCode("12345"), false)
  assert.equal(isReplaceStartCode("AAAA1111-BBBB222"), false)
  assert.equal(isReplaceStartCode("ZZZZ1111-BBBB2222"), false)
  assert.equal(isReplaceChallengeInvalid(new ApiError("换绑请求已失效，请重新发起换绑", 400, {
    code: 400, errorCode: "OTP_INVALID", msg: "换绑请求已失效，请重新发起换绑",
  })), true)
  assert.equal(isReplaceChallengeInvalid(new ApiError("动态验证码错误、已使用或已过期", 400, {
    code: 400, errorCode: "OTP_INVALID", msg: "动态验证码错误、已使用或已过期",
  })), false)
  assert.equal(isReplaceChallengeInvalid(new ApiError("登录已过期，请重新登录", 401, { code: 401, msg: "登录已过期，请重新登录" })), false)
  assert.equal(
    otpReplaceErrorMessage(new ApiError("请求较多，请在 600 秒后重试", 429, {
      code: 429, errorCode: "OTP_REPLACE_COOLDOWN", msg: "换绑过于频繁，请10分钟后再试", retry_after: 600,
    })),
    "换绑过于频繁，请10分钟后再试",
  )
})

test("bound panel offers replacement entry and cancel returns to static state without requests", async () => {
  loginBoss()
  const requests = installFetch(request => {
    if (request.method === "GET" && request.url === "/api/users/otp-setup/") return json({ code: 0, data: { isOtpBound: true } })
    throw new Error(`unexpected request ${request.method} ${request.url}`)
  })
  const { container } = await mountPanel()
  assert.match(textOf(container), /已绑定/)
  const entry = findButton(container, "换绑验证器")
  assert.equal(isDisabled(entry), false)

  await click(entry)
  assert.match(textOf(container), /输入当前验证器的 6 位动态码（或 16 位恢复码）以确认本人身份/)
  const input = findInput(container)
  assert.equal(reactProps(input).autoComplete, "off")
  assert.ok(isDisabled(findButton(container, "下一步")))
  assert.equal(requests.length, 1)

  await click(findButton(container, "取消换绑"))
  assert.match(textOf(container), /已绑定/)
  assert.ok(queryButton(container, "换绑验证器"))
  assert.equal(queryButton(container, "取消换绑"), undefined)
  assert.equal(requests.length, 1)
})

test("unbound panel keeps the enrollment entry without a replacement button", async () => {
  loginBoss()
  installFetch(request => {
    if (request.method === "GET" && request.url === "/api/users/otp-setup/") return json({ code: 0, data: { isOtpBound: false } })
    throw new Error(`unexpected request ${request.method} ${request.url}`)
  })
  const { container } = await mountPanel()
  assert.equal(queryButton(container, "换绑验证器"), undefined)
  assert.ok(queryButton(container, "绑定验证器"))
})

test("two-step replacement posts the contract bodies, shows new recovery codes, copies and signs out", async () => {
  loginBoss()
  const requests = installFetch(request => {
    if (request.method === "GET") return json({ code: 0, data: { isOtpBound: true } })
    if (request.method === "POST" && request.body?.action === "replace") {
      if (request.body.step === "confirm") {
        return ok({ isOtpBound: true, recoveryCodes: RECOVERY })
      }
      return replacedChallenge()
    }
    throw new Error(`unexpected request ${request.method} ${request.url}`)
  })
  const { container } = await mountPanel()
  await click(findButton(container, "换绑验证器"))

  await changeInput(findInput(container), "123456")
  assert.equal(isDisabled(findButton(container, "下一步")), false)
  await submitForm(container)

  assert.equal(requests.length, 2)
  assert.equal(requests[1]?.method, "POST")
  assert.equal(requests[1]?.url, "/api/users/otp-setup/")
  assert.equal(requests[1]?.authorization, "Bearer boss-token")
  assert.deepEqual(requests[1]?.body, { action: "replace", otpCode: "123456" })

  assert.match(textOf(container), /使用新验证器扫描二维码/)
  const qr = allElements(container).find(node => node.tagName === "IMG" && node.getAttribute("alt") === "新验证器换绑二维码")
  assert.ok(qr, "replacement QR image must render with an accessible name")
  assert.equal(qr.getAttribute("src"), QR)
  assert.match(textOf(container), /10 分钟内有效/)
  assert.match(textOf(container), new RegExp(SECRET))
  const confirmInput = findInput(container)
  assert.equal(reactProps(confirmInput).autoComplete, "one-time-code")
  assert.ok(isDisabled(findButton(container, "确认换绑")))

  await changeInput(confirmInput, "654321")
  await submitForm(container)

  assert.equal(requests.length, 3)
  assert.equal(requests[2]?.method, "POST")
  assert.equal(requests[2]?.url, "/api/users/otp-setup/")
  assert.deepEqual(requests[2]?.body, {
    action: "replace",
    step: "confirm",
    otpChallenge: CHALLENGE,
    otpCode: "654321",
  })

  const finalText = textOf(container)
  assert.match(finalText, /验证器换绑成功/)
  assert.match(finalText, /旧恢复码已失效，请立即保存新恢复码；保存后请重新登录/)
  for (const item of RECOVERY) assert.match(finalText, new RegExp(item))
  assert.ok(queryButton(container, "复制全部恢复码"))
  assert.ok(queryButton(container, "我已保存恢复码，重新登录"))
  assert.equal(queryButton(container, "换绑验证器"), undefined)

  await fixture.flush(8)
  assert.equal(requests.length, 3)
  assert.equal(getSession("boss").token, "boss-token")

  await click(findButton(container, "复制全部恢复码"))
  assert.deepEqual(copied, [RECOVERY.join("\n")])
  assert.match(textOf(container), /恢复码已复制/)

  clipboardShouldFail = true
  await click(findButton(container, "复制全部恢复码"))
  assert.match(textOf(container), /复制失败，请手动选择并保存恢复码/)

  await click(findButton(container, "我已保存恢复码，重新登录"))
  assert.equal(getSession("boss").token, "")
  assert.equal(fixture.localStorage?.getItem(bossSessionKey), null)
  assert.match(textOf(container), /登录页/)
  assert.equal(requests.length, 3)
})

test("cooldown 429 and invalid current factor 400 stay on the current-factor step with inline messages", async () => {
  loginBoss()
  let status = 429
  const requests = installFetch(request => {
    if (request.method === "GET") return json({ code: 0, data: { isOtpBound: true } })
    if (status === 429) return fail(429, "OTP_REPLACE_COOLDOWN", "换绑过于频繁，请10分钟后再试", { retry_after: 600 })
    return fail(400, "OTP_INVALID", "动态验证码错误、已使用或已过期")
  })
  const { container } = await mountPanel()
  await click(findButton(container, "换绑验证器"))
  await changeInput(findInput(container), "123456")
  await submitForm(container)

  assert.equal(requests.length, 2)
  assert.match(textOf(container), /换绑过于频繁，请10分钟后再试/)
  assert.match(textOf(container), /输入当前验证器的 6 位动态码/)
  assert.equal(queryButton(container, "确认换绑"), undefined)
  assert.equal(queryButton(container, "重新发起换绑"), undefined)

  status = 400
  await submitForm(container)
  assert.equal(requests.length, 3)
  assert.match(textOf(container), /动态验证码错误、已使用或已过期/)
  assert.match(textOf(container), /输入当前验证器的 6 位动态码/)
  assert.equal(queryButton(container, "确认换绑"), undefined)
})

test("an expired replacement challenge offers restart back to the current-factor step", async () => {
  loginBoss()
  let confirmRequests = 0
  const requests = installFetch(request => {
    if (request.method === "GET") return json({ code: 0, data: { isOtpBound: true } })
    if (request.body?.step === "confirm") {
      confirmRequests += 1
      return fail(400, "OTP_INVALID", "换绑请求已失效，请重新发起换绑")
    }
    return replacedChallenge()
  })
  const { container } = await mountPanel()
  await click(findButton(container, "换绑验证器"))
  await changeInput(findInput(container), "123456")
  await submitForm(container)
  await changeInput(findInput(container), "654321")
  await submitForm(container)

  assert.equal(confirmRequests, 1)
  assert.match(textOf(container), /换绑请求已失效，请重新发起换绑/)
  assert.equal(queryButton(container, "确认换绑"), undefined)
  const restart = findButton(container, "重新发起换绑")
  await click(restart)

  const restartedText = textOf(container)
  assert.match(restartedText, /输入当前验证器的 6 位动态码/)
  assert.doesNotMatch(restartedText, /换绑请求已失效/)
  assert.equal(queryButton(container, "确认换绑"), undefined)
  assert.equal(allElements(container).find(node => node.tagName === "IMG" && node.getAttribute("alt") === "新验证器换绑二维码"), undefined)
  assert.equal(reactProps(findInput(container)).value, "")
  assert.equal(requests.length, 3)
})

test("a wrong new authenticator code keeps the scan step so the user can retry", async () => {
  loginBoss()
  let confirms = 0
  installFetch(request => {
    if (request.method === "GET") return json({ code: 0, data: { isOtpBound: true } })
    if (request.body?.step === "confirm") {
      confirms += 1
      if (confirms === 1) return fail(400, "OTP_INVALID", "动态验证码错误、已使用或已过期")
      return ok({ isOtpBound: true, recoveryCodes: RECOVERY })
    }
    return replacedChallenge()
  })
  const { container } = await mountPanel()
  await click(findButton(container, "换绑验证器"))
  await changeInput(findInput(container), "123456")
  await submitForm(container)
  await changeInput(findInput(container), "000000")
  await submitForm(container)

  assert.equal(confirms, 1)
  assert.match(textOf(container), /动态验证码错误、已使用或已过期/)
  assert.ok(findInput(container))
  assert.ok(queryButton(container, "确认换绑"))

  await changeInput(findInput(container), "654321")
  await submitForm(container)
  assert.equal(confirms, 2)
  assert.match(textOf(container), /旧恢复码已失效，请立即保存新恢复码/)
})

test("admin role reuses the admin otp-setup route for replacement", async () => {
  persistSession("admin", {
    token: "admin-token",
    refresh: "admin-refresh",
    user: { id: 7, role: "admin", permissions: [] },
  })
  const requests = installFetch(request => {
    if (request.method === "GET") return json({ code: 0, data: { isOtpBound: true } })
    return replacedChallenge()
  })
  const { container } = await mountPanel("admin")
  await click(findButton(container, "换绑验证器"))
  await changeInput(findInput(container), "123456")
  await submitForm(container)

  assert.equal(requests.length, 2)
  assert.equal(requests[0]?.url, "/api/admin/auth/otp-setup")
  assert.equal(requests[1]?.url, "/api/admin/auth/otp-setup")
  assert.deepEqual(requests[1]?.body, { action: "replace", otpCode: "123456" })
})
