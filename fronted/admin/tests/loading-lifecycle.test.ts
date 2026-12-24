import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, useState } from "react"
import { createServer } from "vite"
import { createDomFixture } from "../../shared/tests/dom-fixture.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "admin.pilot.localhost",
    host: "admin.pilot.localhost",
    port: "",
    pathname: "/",
    search: "",
    hash: "#/dashboard",
    href: "http://admin.pilot.localhost/#/dashboard",
  },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@pilot/shared"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const sharedMod = await server.ssrLoadModule("@pilot/shared")
const businessMod = await server.ssrLoadModule("/src/components/business.tsx")
const authMod = await server.ssrLoadModule("/src/lib/auth.ts")
const requestMod = await server.ssrLoadModule("/src/api/request.ts")

const originalFetch = globalThis.fetch

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  sharedMod.clearSession("admin")
})

function loginAdmin(username = "admin1", token = "tok-1", storeSlug = "shenglang") {
  sharedMod.persistSession("admin", {
    store_slug: storeSlug,
    token,
    refresh: "ref-1",
    user: { id: 10, username, role: "admin", permissions: ["order:view"] },
  })
}

test("admin profile & groupAccess lifecycle: bounded reads, completion, explicit reload, store/session change, and error copy", async () => {
  loginAdmin("admin1", "tok-1", "shenglang")

  const profileRequests: string[] = []
  const groupRequests: string[] = []
  let failProfile = false
  let profileNickname = "声浪超管"

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/admin/auth/profile")) {
      profileRequests.push(url)
      if (profileRequests.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      if (failProfile) {
        return new Response(JSON.stringify({ code: 500, msg: "权限服务暂时不可用" }), { status: 500 })
      }
      const session = sharedMod.getSession("admin")
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            id: session.user?.id ?? 10,
            username: session.user?.username ?? "admin1",
            nickname: profileNickname,
            role: "admin",
            permissions: ["order:view", "dashboard:view"],
            is_superuser: false,
            roles: [{ id: 1, code: "ADMIN", name: "门店管理员" }],
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/admin/user-groups/")) {
      groupRequests.push(url)
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { list: [{ id: 1, name: "VIP" }], total: 1, page: 1, page_size: 1 } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  let reloadProfile: (() => Promise<void>) | null = null
  let bumpUi: (() => void) | null = null
  let storeStatus = "ACTIVE"

  function AdminProfileHarness() {
    const auth = authMod.useAdminAuth()
    const [uiTick, setUiTick] = useState(0)
    bumpUi = () => setUiTick((n) => n + 1)
    const slug = sharedMod.getStoreSlug()

    // Mirrors AdminApplication profile + groupAccess callers in fronted/admin/src/App.tsx
    const profile = businessMod.useLoad(async () => {
      if (!auth.token) return null
      const value = (await requestMod.request({ url: "/auth/profile" })).data
      sharedMod.updateProfile("admin", value)
      return value
    }, [auth.token ? auth.revision : "signed-out"])

    const groupAccess = businessMod.useLoad(async () => {
      if (!auth.token || !profile.data || storeStatus !== "ACTIVE") return false
      const result = await requestMod.request({ url: "/user-groups/", params: { page_size: 1 } })
      return Array.isArray(result.data?.list)
    }, [slug, storeStatus, Boolean(profile.data), auth.sessionId])

    reloadProfile = profile.reload
    if (profile.loading && !profile.data) return createElement("p", null, "loading-profile")
    if (profile.error && !profile.data) {
      return createElement("div", { role: "alert" }, `暂时无法读取后台权限:${profile.error}`)
    }
    return createElement(
      "div",
      null,
      `ready:${profile.data?.nickname || ""}:groups=${String(groupAccess.data)}:tick=${uiTick}:err=${profile.error}`,
    )
  }

  const { container } = await fixture.mount(createElement(AdminProfileHarness))

  // 1. Bounded reads & 2. Render completion
  assert.equal(profileRequests.length, 1, `expected 1 profile read, got ${profileRequests.length}`)
  assert.equal(groupRequests.length, 1, `expected 1 groupAccess read, got ${groupRequests.length}`)
  assert.match(container.textContent, /^ready:声浪超管:groups=true:tick=0:err=$/)

  // Unrelated re-render with fresh inline loaders must NOT re-fetch
  await act(async () => {
    bumpUi?.()
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 1)
  assert.equal(groupRequests.length, 1)
  assert.match(container.textContent, /^ready:声浪超管:groups=true:tick=1:err=$/)

  // 3. Explicit refresh re-fetches once and keeps snapshot while refreshing
  profileNickname = "声浪超管-已刷新"
  await act(async () => {
    await reloadProfile?.()
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 2)
  assert.match(container.textContent, /^ready:声浪超管-已刷新:groups=true:tick=1:err=$/)

  // 4a. Session change triggers a fresh bounded fetch
  profileNickname = "兴安新会话"
  await act(async () => {
    loginAdmin("admin2", "tok-2", "shenglang")
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 3)
  assert.equal(groupRequests.length, 2)
  assert.match(container.textContent, /^ready:兴安新会话:groups=true/)

  // 4b. Store change triggers a fresh bounded fetch
  profileNickname = "兴安门店"
  await act(async () => {
    loginAdmin("admin2", "tok-2", "xinan")
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 4)
  assert.equal(groupRequests.length, 3, `text=${container.textContent}`)
  assert.match(container.textContent, /^ready:兴安门店:groups=true/)

  // 5. Error state settles cleanly with existing copy and zero spin-retry
  failProfile = true
  await act(async () => {
    loginAdmin("admin3", "tok-3", "xinan")
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 5)
  assert.equal(container.textContent, "暂时无法读取后台权限:权限服务暂时不可用")

  // Recovery retry succeeds once, then refresh failure preserves snapshot while surfacing error
  failProfile = false
  profileNickname = "恢复成功"
  await act(async () => {
    await reloadProfile?.()
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 6)
  assert.match(container.textContent, /^ready:恢复成功:groups=true/)

  failProfile = true
  await act(async () => {
    await reloadProfile?.()
  })
  await fixture.flush()
  assert.equal(profileRequests.length, 7)
  assert.match(container.textContent, /^ready:恢复成功:groups=true:tick=1:err=权限服务暂时不可用$/)
})

test("admin useLoad cancels stale in-flight responses when scope changes", async () => {
  loginAdmin("admin1", "tok-1", "shenglang")
  const pending: Array<{ scope: string; resolve: (value: string) => void }> = []
  let setScopeState: ((value: string) => void) | null = null

  function StaleProbe() {
    const [scope, setScope] = useState("a")
    setScopeState = setScope
    const state = businessMod.useLoad(
      () =>
        new Promise<string>((resolvePromise) => {
          pending.push({ scope, resolve: resolvePromise })
        }),
      [scope],
    )
    if (state.loading) return createElement("p", null, "loading")
    return createElement("p", null, `value:${state.data}`)
  }

  const { container } = await fixture.mount(createElement(StaleProbe))
  assert.equal(pending.length, 1)
  assert.equal(pending[0].scope, "a")

  await act(async () => {
    setScopeState?.("b")
  })
  await fixture.flush()
  assert.equal(pending.length, 2)
  assert.equal(pending[1].scope, "b")

  // Resolve newer scope first, then older stale scope; older response must be ignored.
  await act(async () => {
    pending[1].resolve("fresh-b")
  })
  await fixture.flush()
  assert.equal(container.textContent, "value:fresh-b")

  await act(async () => {
    pending[0].resolve("stale-a")
  })
  await fixture.flush()
  assert.equal(container.textContent, "value:fresh-b")
})
