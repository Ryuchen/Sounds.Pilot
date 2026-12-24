import { useEffect, useState } from "react"

export function useDeadlineNow(values: Array<string | null | undefined>): number {
  const [now, setNow] = useState(() => Date.now())
  const key = values.map(value => value || "").join("|")
  useEffect(() => {
    const deadlines = key.split("|")
      .filter(Boolean)
      .map(value => Date.parse(value))
      .filter(time => Number.isFinite(time))
      .sort((a, b) => a - b)
    if (!deadlines.length) return
    let timer: ReturnType<typeof globalThis.setTimeout> | undefined
    const scheduleNext = () => {
      const current = Date.now()
      const next = deadlines.find(time => time > current)
      if (next === undefined) return
      timer = globalThis.setTimeout(() => {
        setNow(Date.now())
        scheduleNext()
      }, Math.min(next - current + 50, 2_147_483_647))
    }
    scheduleNext()
    return () => { if (timer !== undefined) globalThis.clearTimeout(timer) }
  }, [key])
  return now
}
