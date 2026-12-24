export type DelegationStatus =
  | "REQUESTED"
  | "OPEN"
  | "CONFIRMED"
  | "EXECUTED"
  | "EXPIRED"
  | "CANCELLED"

const waitingStatuses: readonly DelegationStatus[] = ["REQUESTED", "OPEN", "CONFIRMED"]
const activeStatuses: readonly DelegationStatus[] = ["OPEN", "CONFIRMED"]

export function parseDelegationTime(value: unknown): number | null {
  if (typeof value !== "string" || !value.trim()) return null
  const time = Date.parse(value)
  return Number.isFinite(time) ? time : null
}

export function deadlinePassed(value: unknown, now: number): boolean {
  const deadline = parseDelegationTime(value)
  return deadline === null || now >= deadline
}

export function delegationPhase(status: DelegationStatus, expiresAt: unknown, now: number) {
  const waitingStatus = waitingStatuses.includes(status)
  const expired = status === "EXPIRED" || (waitingStatus && deadlinePassed(expiresAt, now))
  return {
    status: expired ? ("EXPIRED" as const) : status,
    active: !expired && activeStatuses.includes(status),
    waiting: !expired && waitingStatus,
    expired,
  }
}

export function quoteExpired(quote: { expires_at?: unknown } | null | undefined, now: number): boolean {
  return !quote || deadlinePassed(quote.expires_at, now)
}

export function nextDeadline(values: unknown[], now: number): number | null {
  let next: number | null = null
  for (const value of values) {
    const time = parseDelegationTime(value)
    if (time !== null && time > now && (next === null || time < next)) next = time
  }
  return next
}

export function orderLinkId(value: unknown): number | null {
  if (typeof value === "number") return Number.isSafeInteger(value) && value > 0 ? value : null
  if (typeof value !== "string" || !/^[1-9]\d*$/.test(value)) return null
  const id = Number(value)
  return Number.isSafeInteger(id) ? id : null
}
