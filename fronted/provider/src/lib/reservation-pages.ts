/** 预约列表分页累计：按游标记录每一页快照，再按 id 去重合并。 */

export type ReservationPageSnapshot<T extends { id: number }> = {
  /** 当前页的游标键；首页为空串。 */
  key: string
  items: readonly T[]
}

export type ReservationCursorLike = {
  start_time: string
  id: number
} | null

export function reservationCursorKey(cursor: ReservationCursorLike): string {
  return cursor ? `${cursor.start_time}|${cursor.id}` : ""
}

/** 同一游标的页替换原快照，新游标的页追加在后面。 */
export function appendReservationPage<T extends { id: number }>(
  pages: readonly ReservationPageSnapshot<T>[],
  page: ReservationPageSnapshot<T>,
): ReservationPageSnapshot<T>[] {
  const index = pages.findIndex((row) => row.key === page.key)
  if (index === -1) return [...pages, page]
  const next = [...pages]
  next[index] = page
  return next
}

/** 按页顺序合并，id 只保留先出现的那一条。 */
export function mergeReservationPages<T extends { id: number }>(
  pages: readonly ReservationPageSnapshot<T>[],
): T[] {
  const seen = new Set<number>()
  const rows: T[] = []
  for (const page of pages) {
    for (const row of page.items) {
      if (seen.has(row.id)) continue
      seen.add(row.id)
      rows.push(row)
    }
  }
  return rows
}
