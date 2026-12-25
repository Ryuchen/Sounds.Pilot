import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import { registerHooks } from "node:module"
import { createElement } from "react"
import type { StoreInfo } from "../src/store-ui.tsx"
import { createDomFixture } from "./dom-fixture.ts"

// Vite defines import.meta.env; the node test runner does not, and the entry status page
// reads it while it renders a bound store's loading state. Loaded after the shared modules
// below, so this only ever affects this test process.
registerHooks({
  load(url, context, nextLoad) {
    if (!/\/shared\/src\/.*\.tsx?$/.test(url)) return nextLoad(url, context)
    const result = nextLoad(url, context)
    const source = typeof result.source === "string" ? result.source : null
    if (source === null || !source.includes("import.meta.env")) return result
    return {
      ...result,
      source: source.replaceAll("import.meta.env", "(globalThis.__pilotTestEnv ??= { BASE_URL: '/' })"),
    }
  },
})

const { bindResolvedHostStore, getStoreSlug, hostStoreSlug, isAdminEntry, storeBrandLogo } =
  await import("../src/store.ts")
const { createApiClient } = await import("../src/client.ts")
const { StoreGate, useCurrentStore } = await import("../src/store-ui.tsx")

const fixture = await createDomFixture({
  storage: true,
  location: {
    protocol: "https:",
    hostname: "hz.esports.club",
    host: "hz.esports.club",
    href: "https://hz.esports.club/boss/",
  },
  windowProps: {
    setTimeout: globalThis.setTimeout,
    clearTimeout: globalThis.clearTimeout,
    matchMedia: () => ({ matches: false }),
  },
})
const originalFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = originalFetch
  return fixture.cleanup()
})
after(() => fixture.teardown())

function openLocation(hostname: string, port = "") {
  Object.assign(fixture.location!, {
    protocol: "https:",
    hostname,
    host: port ? `${hostname}:${port}` : hostname,
    port,
    search: "",
    hash: "",
    href: `https://${hostname}${port ? `:${port}` : ""}/boss/`,
  })
}

function storeOf(slug: string, name: string): StoreInfo {
  return {
    id: 7,
    slug,
    name,
    status: "ACTIVE",
    is_active: true,
    boss_url: "",
    provider_url: "",
    admin_url: "",
  }
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

function Probe() {
  const store = useCurrentStore()
  return createElement("p", null, `store:${store.slug}:${store.name}`)
}

test("an IPv6 loopback admin entry keeps its bracketed literal instead of truncating to [", () => {
  openLocation("[::1]", "14103")
  assert.equal(isAdminEntry(), true)
  // The port must also be read after the closing bracket, not from the address itself.
  Object.assign(fixture.location!, { port: "", host: "[::1]:14103" })
  assert.equal(isAdminEntry(), true)
  openLocation("[::1]", "13103")
  assert.equal(isAdminEntry(), false)
  openLocation("[::1]")
  assert.equal(isAdminEntry(), false)
  assert.equal(hostStoreSlug("[::1]:14103"), undefined, "an unbound loopback never resolves a store")
})

test("an unregistered platform domain stays unresolved until the backend names its store", () => {
  openLocation("pure.esports.club")
  assert.equal(hostStoreSlug("pure.esports.club"), "")
  assert.equal(getStoreSlug(), "", "an unknown platform domain must never fall back to ?store= or the default")
  assert.equal(bindResolvedHostStore("pure.esports.club", "hangzhou"), true)
  assert.equal(hostStoreSlug("pure.esports.club"), "hangzhou")
  assert.equal(getStoreSlug(), "hangzhou")
  assert.equal(bindResolvedHostStore("PURE.ESPORTS.CLUB.:443", "hangzhou"), true)
})

test("a runtime resolution never overrides a deployed binding or an external domain", () => {
  for (const [host, slug] of [
    ["sl.esports.club", "shenglang"],
    ["xa.esports.club", "xinan"],
    ["sl.pilot.localhost", "shenglang"],
    ["xa.pilot.localhost", "xinan"],
  ] as const) {
    assert.equal(bindResolvedHostStore(host, "hijacked"), false)
    assert.equal(hostStoreSlug(host), slug)
  }
  assert.equal(hostStoreSlug("XA.ESPORTS.CLUB.:443"), "xinan")
  assert.equal(bindResolvedHostStore("club.example", "hangzhou"), false)
  assert.equal(hostStoreSlug("club.example"), undefined)
  assert.equal(bindResolvedHostStore("invalid.esports.club", "Not A Slug"), false)
  assert.equal(hostStoreSlug("invalid.esports.club"), "")
  assert.equal(hostStoreSlug("sl.esports.club.attacker.example"), undefined)
})

test("an unknown store never borrows a bundled store's brand logo", () => {
  assert.equal(storeBrandLogo({ slug: "shenglang" }, "/boss/"), "/boss/brand.svg")
  assert.equal(storeBrandLogo({ slug: "xinan" }, "/boss/"), "/boss/xinan.png")
  assert.equal(storeBrandLogo({ slug: "hangzhou" }, "/boss/"), "/boss/platform.png")
  assert.equal(storeBrandLogo({ slug: "" }, "/boss/"), "/boss/platform.png")
  assert.equal(storeBrandLogo({ slug: "platform" }, "/boss"), "/boss/platform.png")
  assert.equal(
    storeBrandLogo({ slug: "hangzhou", logo_url: "https://cdn.example/logo.png" }, "/boss/"),
    "https://cdn.example/logo.png",
  )
  assert.equal(storeBrandLogo({ slug: "hangzhou" }, "/boss/").includes("brand.svg"), false)
})

test("a domain bound at runtime opens the store the backend resolved", async () => {
  openLocation("hz.esports.club")
  const requests: { url: string; headers: Record<string, string> }[] = []
  globalThis.fetch = (async (url: string, options: RequestInit) => {
    requests.push({ url: String(url), headers: { ...(options.headers as Record<string, string>) } })
    return jsonResponse({ code: 0, data: storeOf("hangzhou", "杭州电竞") })
  }) as typeof fetch

  const { container } = await fixture.mount(
    createElement(StoreGate, { role: "boss" }, createElement(Probe)),
    6,
  )

  assert.equal(container.textContent, "store:hangzhou:杭州电竞")
  assert.equal(getStoreSlug(), "hangzhou")
  assert.equal(fixture.document.title, "杭州电竞 · 老板服务中心")
  assert.equal(
    requests.length,
    2,
    "one read under the unresolved domain, then one read under the resolved tenant",
  )
  assert.equal(requests[0]!.url, "/api/stores/current/")
  assert.equal(
    requests[0]!.headers["X-Store-Slug"],
    undefined,
    "the first read must let the backend resolve the domain from the Host header",
  )

  await createApiClient("boss").get("/banners/", undefined, { public: true })
  const last = requests[requests.length - 1]!
  assert.equal(last.headers["X-Store-Slug"], "hangzhou")
})

test("a platform domain with no binding shows an unavailable entry, not an invalid link", async () => {
  openLocation("unbound.esports.club")
  const requests: string[] = []
  globalThis.fetch = (async (url: string) => {
    requests.push(String(url))
    return jsonResponse({ code: 404, errorCode: "STORE_NOT_FOUND", msg: "门店不存在" }, 404)
  }) as typeof fetch

  const { container } = await fixture.mount(
    createElement(StoreGate, { role: "boss" }, createElement(Probe)),
    6,
  )

  assert.equal(requests.length, 1, "the entry is queried instead of being rejected locally")
  assert.equal(container.textContent.includes("门店入口无效"), false)
  assert.equal(container.textContent.includes("暂时无法进入门店"), true)
  assert.equal(container.textContent.includes("门店不存在"), true)
  assert.equal(fixture.document.title, "暂时无法进入门店 · 老板服务中心")
  assert.equal(getStoreSlug(), "", "an unbound domain stays unresolved")
})

test("a deployed store domain keeps its bundled binding and sends its tenant header", async () => {
  openLocation("sl.esports.club")
  const requests: Record<string, string>[] = []
  globalThis.fetch = (async (_url: string, options: RequestInit) => {
    requests.push({ ...(options.headers as Record<string, string>) })
    return jsonResponse({ code: 0, data: storeOf("shenglang", "声浪电竞") })
  }) as typeof fetch

  const { container } = await fixture.mount(
    createElement(StoreGate, { role: "boss" }, createElement(Probe)),
    6,
  )

  assert.equal(container.textContent, "store:shenglang:声浪电竞")
  assert.equal(getStoreSlug(), "shenglang")
  assert.equal(requests.length, 1, "a known domain needs exactly one entry read")
  assert.equal(requests[0]!["X-Store-Slug"], "shenglang")
})
