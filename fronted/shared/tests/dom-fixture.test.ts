import assert from "node:assert/strict"
import test from "node:test"
import { createElement, useEffect } from "react"
import { createDomFixture, DomElement, DomEvent, DomNode } from "./dom-fixture.ts"

const INSPECTED_KEYS = [
  "window",
  "document",
  "Node",
  "Element",
  "HTMLElement",
  "Event",
  "CustomEvent",
  "localStorage",
  "sessionStorage",
  "location",
  "getComputedStyle",
  "IS_REACT_ACT_ENVIRONMENT",
  "__pilotCustomFixtureGlobal",
] as const

function snapshotDescriptors(keys: readonly string[]) {
  return new Map(keys.map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
}

function assertDescriptorsRestored(
  keys: readonly string[],
  before: Map<string, PropertyDescriptor | undefined>,
) {
  for (const key of keys) {
    assert.deepEqual(
      Object.getOwnPropertyDescriptor(globalThis, key),
      before.get(key),
      `expected globalThis.${key} descriptor to be restored`,
    )
  }
}

test("createDomFixture installs DOM globals and cleanly restores globalThis descriptors on teardown", async () => {
  const before = snapshotDescriptors(INSPECTED_KEYS)
  const sentinel = { marker: true }

  const fixture = await createDomFixture({
    storage: true,
    location: {
      hostname: "sl.pilot.localhost",
      host: "sl.pilot.localhost",
      href: "http://sl.pilot.localhost/",
    },
    globals: {
      CustomEvent: DomEvent,
      __pilotCustomFixtureGlobal: sentinel,
    },
  })

  try {
    assert.equal(globalThis.window, fixture.window)
    assert.equal(globalThis.document, fixture.document as unknown as Document)
    assert.equal(globalThis.Node, DomNode as unknown as typeof Node)
    assert.equal(globalThis.Element, DomElement as unknown as typeof Element)
    assert.equal(globalThis.HTMLElement, DomElement as unknown as typeof HTMLElement)
    assert.equal(globalThis.Event, DomEvent as unknown as typeof Event)
    assert.equal(globalThis.CustomEvent, DomEvent as unknown as typeof CustomEvent)
    assert.equal(globalThis.localStorage, fixture.localStorage as unknown as Storage)
    assert.equal(globalThis.sessionStorage, fixture.sessionStorage as unknown as Storage)
    assert.equal(globalThis.location, fixture.location as unknown as Location)
    assert.equal(
      (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT,
      true,
    )
    assert.equal(
      (globalThis as Record<string, unknown>).__pilotCustomFixtureGlobal,
      sentinel,
    )

    fixture.localStorage?.setItem("k", "v")
    assert.equal(fixture.localStorage?.getItem("k"), "v")
    if (fixture.location) fixture.location.hostname = "xa.pilot.localhost"

    await fixture.cleanup()
    assert.equal(fixture.localStorage?.getItem("k"), null)
    assert.equal(fixture.location?.hostname, "sl.pilot.localhost")
  } finally {
    await fixture.teardown()
  }

  assertDescriptorsRestored(INSPECTED_KEYS, before)
})

test("createDomFixture teardown continues across multiple roots, restores globals, and rethrows first cleanup error", async () => {
  const before = snapshotDescriptors(INSPECTED_KEYS)
  const cleanupError = new Error("sentinel unmount cleanup failure")
  let secondCleaned = false

  function ThrowingCleanup() {
    useEffect(() => {
      return () => {
        throw cleanupError
      }
    }, [])
    return createElement("p", null, "first")
  }

  function SecondCleanup() {
    useEffect(() => {
      return () => {
        secondCleaned = true
      }
    }, [])
    return createElement("p", null, "second")
  }

  const fixture = await createDomFixture({
    storage: true,
    location: {
      hostname: "admin.pilot.localhost",
      host: "admin.pilot.localhost",
      href: "http://admin.pilot.localhost/",
    },
    globals: {
      CustomEvent: DomEvent,
      __pilotCustomFixtureGlobal: { marker: "cleanup-throw" },
    },
  })

  await fixture.mount(createElement(ThrowingCleanup), 1)
  await fixture.mount(createElement(SecondCleanup), 1)
  await assert.rejects(() => fixture.teardown(), (err: unknown) => err === cleanupError)
  assert.equal(secondCleaned, true, "second root cleanup must still run when first root throws")
  assertDescriptorsRestored(INSPECTED_KEYS, before)
})

test("createDomFixture rolls back already-replaced globals when setup fails on a non-configurable global", async () => {
  const before = snapshotDescriptors(INSPECTED_KEYS)

  await assert.rejects(
    () =>
      createDomFixture({
        storage: true,
        location: { hostname: "admin.pilot.localhost" },
        globals: {
          CustomEvent: DomEvent,
          Infinity: 42,
        },
      }),
    (err: unknown) => err instanceof TypeError,
  )

  assertDescriptorsRestored(INSPECTED_KEYS, before)
})
