import { ApiError } from "@pilot/shared"

export type OperatingReadResult<T> =
  | { kind: "ready"; data: T }
  | { kind: "denied"; message: string }

export function operatingErrorStatus(cause: unknown): number {
  if (!(cause instanceof ApiError)) return 0
  if (cause.status >= 400) return cause.status
  return typeof cause.code === "number" ? cause.code : 0
}

export function operatingDeniedMessage(cause: unknown): string | null {
  if (operatingErrorStatus(cause) !== 403) return null
  const message = cause instanceof Error ? cause.message.trim() : ""
  return message || "当前账号无权访问此内容。"
}

export async function loadOperatingRead<T>(
  load: () => Promise<T>,
): Promise<OperatingReadResult<T>> {
  try {
    return { kind: "ready", data: await load() }
  } catch (cause) {
    const message = operatingDeniedMessage(cause)
    if (message !== null) return { kind: "denied", message }
    throw cause
  }
}
