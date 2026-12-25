import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import { act, createElement, useState } from "react"
import { useResource } from "../src/hooks.ts"
import { createDomFixture } from "./dom-fixture.ts"

const fixture = await createDomFixture()
afterEach(() => fixture.cleanup())
after(() => fixture.teardown())

type Pending = { scope: string; resolve: (value: { scope: string }) => void; reject: (cause: unknown) => void }

function harness() {
  const pending: Pending[] = []
  let reads = 0
  let setScope: ((value: string) => void) | null = null
  let triggerReload: (() => Promise<unknown>) | null = null

  function Probe() {
    const [scope, setScopeState] = useState("scope-a")
    setScope = setScopeState
    const resource = useResource(async () => {
      reads += 1
      const current = scope
      return new Promise<{ scope: string }>((resolve, reject) => {
        pending.push({ scope: current, resolve, reject })
      })
    }, [scope])
    triggerReload = resource.reload
    if (resource.error) return createElement("p", { role: "alert" }, `error=${resource.error.message}`)
    return createElement("p", null, `loading=${resource.loading} data=${resource.data?.scope ?? "-"}`)
  }

  return {
    pending,
    Probe,
    reads: () => reads,
    changeScope: (value: string) => act(async () => { setScope?.(value) }),
    reload: () => act(async () => { void triggerReload?.() }),
  }
}

test("changing dependencies drops the previous scope's data before the new read settles", async () => {
  const { pending, Probe, reads, changeScope, reload } = harness()
  const { container } = await fixture.mount(createElement(Probe), 3)

  assert.equal(reads(), 1)
  assert.equal(container.textContent, "loading=true data=-")

  await act(async () => { pending[0]!.resolve({ scope: "scope-a" }) })
  await fixture.flush(3)
  assert.equal(container.textContent, "loading=false data=scope-a")

  await changeScope("scope-b")
  assert.equal(reads(), 2, "exactly one read for the new scope")
  assert.equal(
    container.textContent,
    "loading=true data=-",
    "the previous scope must never be committed under the new scope",
  )

  await act(async () => { pending[1]!.resolve({ scope: "scope-b" }) })
  await fixture.flush(3)
  assert.equal(container.textContent, "loading=false data=scope-b")

  // An explicit reload refreshes in place and keeps the current data on screen.
  await reload()
  assert.equal(reads(), 3)
  assert.equal(container.textContent, "loading=true data=scope-b")

  await act(async () => { pending[2]!.resolve({ scope: "scope-b" }) })
  await fixture.flush(3)
  assert.equal(container.textContent, "loading=false data=scope-b")
  assert.equal(pending.length, 3, "no extra read is issued by the state adjustment")
})

test("a dependency change also clears the previous scope's error", async () => {
  const { pending, Probe, changeScope } = harness()
  const { container } = await fixture.mount(createElement(Probe), 3)

  await act(async () => { pending[0]!.reject(new Error("读取失败，请重试")) })
  await fixture.flush(3)
  assert.equal(container.textContent, "error=读取失败，请重试")

  await changeScope("scope-b")
  assert.equal(container.textContent, "loading=true data=-")

  await act(async () => { pending[1]!.resolve({ scope: "scope-b" }) })
  await fixture.flush(3)
  assert.equal(container.textContent, "loading=false data=scope-b")
})

test("an unrelated re-render with equal dependencies keeps the loaded data", async () => {
  const { pending, Probe, reads } = harness()
  let bump: (() => void) | null = null
  function Wrapper() {
    const [tick, setTick] = useState(0)
    bump = () => setTick((value) => value + 1)
    return createElement("div", { "data-tick": tick }, createElement(Probe))
  }

  const { container } = await fixture.mount(createElement(Wrapper), 3)
  await act(async () => { pending[0]!.resolve({ scope: "scope-a" }) })
  await fixture.flush(3)
  assert.equal(container.textContent, "loading=false data=scope-a")

  await act(async () => { bump?.() })
  await fixture.flush(3)
  assert.equal(reads(), 1, "an inline loader identity change must not re-read")
  assert.equal(container.textContent, "loading=false data=scope-a")
})
