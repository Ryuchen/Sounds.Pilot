/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import {
  appendReservationPage,
  mergeReservationPages,
  reservationCursorKey,
  type ReservationPageSnapshot,
} from "./reservation-pages.ts"

type Row = { id: number }

const rows = (start: number, count: number): Row[] =>
  Array.from({ length: count }, (_, index) => {
    return { id: start + index }
  })

const page = (key: string, items: Row[]): ReservationPageSnapshot<Row> => {
  return { key, items }
}

void test("loading a second page keeps the first twenty rows", () => {
  const first = page(reservationCursorKey(null), rows(1, 20))
  const second = page(
    reservationCursorKey({ start_time: "2026-01-20T10:00:00", id: 20 }),
    rows(21, 20),
  )
  const pages = appendReservationPage(appendReservationPage([], first), second)
  const merged = mergeReservationPages(pages)
  assert.equal(merged.length, 40)
  assert.deepEqual(
    merged.map((row) => row.id),
    rows(1, 40).map((row) => row.id),
  )
})

void test("re-reading the same cursor replaces its page instead of doubling it", () => {
  const key = reservationCursorKey({ start_time: "2026-01-20T10:00:00", id: 20 })
  const pages = appendReservationPage(
    appendReservationPage([], page(key, rows(21, 20))),
    page(key, rows(21, 20)),
  )
  assert.equal(pages.length, 1)
  assert.equal(mergeReservationPages(pages).length, 20)
})

void test("a refreshed first page replaces its own rows and keeps later pages", () => {
  const first = page(reservationCursorKey(null), rows(1, 20))
  const second = page("cursor-2", rows(21, 20))
  const refreshedRows: Row[] = rows(1, 20).map((row) => {
    return { id: row.id + 1000 }
  })
  const refreshed = page(reservationCursorKey(null), refreshedRows)
  const pages = appendReservationPage(
    appendReservationPage(appendReservationPage([], first), second),
    refreshed,
  )
  const merged = mergeReservationPages(pages)
  assert.equal(merged.length, 40)
  assert.equal(merged[0]?.id, 1001)
  assert.equal(merged[20]?.id, 21)
})

void test("rows repeated by a later page keep their first position", () => {
  const pages = appendReservationPage(
    appendReservationPage([], page("a", rows(1, 3))),
    page("b", [{ id: 2 }, { id: 3 }, { id: 4 }]),
  )
  assert.deepEqual(
    mergeReservationPages(pages).map((row) => row.id),
    [1, 2, 3, 4],
  )
})

void test("resetting the cursor back to the first page drops accumulated pages", () => {
  const first = page(reservationCursorKey(null), rows(1, 20))
  const withSecond = appendReservationPage(
    appendReservationPage([], first),
    page("cursor-2", rows(21, 20)),
  )
  assert.equal(mergeReservationPages(withSecond).length, 40)
  const reset = [page(reservationCursorKey(null), rows(1, 20))]
  assert.equal(mergeReservationPages(reset).length, 20)
})
