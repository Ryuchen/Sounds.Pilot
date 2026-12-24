export type ProviderScheduleSlot = {
  weekday: number
  start_minute: number
  end_minute: number
}

export const FIXED_SCHEDULE_BLOCKS = [
  { start: 0, end: 360, label: "00–06" },
  { start: 360, end: 720, label: "06–12" },
  { start: 720, end: 1080, label: "12–18" },
  { start: 1080, end: 1440, label: "18–24" },
] as const

export const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"] as const

function minuteText(minute: number) {
  return `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")}`
}

export function isFixedScheduleSlot(slot: ProviderScheduleSlot) {
  return FIXED_SCHEDULE_BLOCKS.some(
    (block) => slot.start_minute === block.start && slot.end_minute === block.end
  )
}

export function formatScheduleSlot(slot: ProviderScheduleSlot) {
  const weekday = WEEKDAYS[slot.weekday] ?? "—"
  const start = minuteText(slot.start_minute)
  const end = minuteText(slot.end_minute)
  return slot.end_minute < slot.start_minute
    ? `周${weekday} ${start}–次日 ${end}`
    : `周${weekday} ${start}–${end}`
}

export function customScheduleSlots(slots: readonly ProviderScheduleSlot[]) {
  return slots
    .filter((slot) => !isFixedScheduleSlot(slot))
    .sort(
      (left, right) =>
        left.weekday - right.weekday ||
        left.start_minute - right.start_minute ||
        left.end_minute - right.end_minute
    )
}
