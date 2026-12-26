export const MAX_ROOM_CONFIRM_MINUTES = 43200
export const MAX_ROOM_CONFIRM_VERSION = 2147483647

export interface RoomConfirmationRules {
  minutes: number | null
  version: number
}

export interface RoomConfirmationPayload {
  minutes: number
  version: number
}

export function parseMinutesInput(input: unknown): number {
  let value: number
  if (typeof input === "string") {
    const trimmed = input.trim()
    if (!/^[1-9]\d*$/.test(trimmed)) throw new Error("确认时限须为 1–43200 之间的整数分钟")
    value = Number(trimmed)
  } else if (typeof input === "number") {
    value = input
  } else {
    throw new Error("确认时限须为 1–43200 之间的整数分钟")
  }
  if (!Number.isInteger(value) || value < 1 || value > MAX_ROOM_CONFIRM_MINUTES) {
    throw new Error("确认时限须为 1–43200 之间的整数分钟")
  }
  return value
}

export function parseVersionInput(input: unknown): number {
  if (
    typeof input === "number" &&
    Number.isInteger(input) &&
    input >= 0 &&
    input < MAX_ROOM_CONFIRM_VERSION
  ) {
    return input
  }
  throw new Error("当前配置版本无效，请重新加载后再保存")
}

export function buildRoomConfirmationPayload(
  minutesInput: unknown,
  currentVersion: unknown,
): RoomConfirmationPayload {
  return {
    minutes: parseMinutesInput(minutesInput),
    version: parseVersionInput(currentVersion),
  }
}
