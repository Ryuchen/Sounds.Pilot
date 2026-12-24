import { ApiError } from "@pilot/shared"
import type { Order } from "./order-types"

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function isSafeNonNegativeInteger(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= 0
  )
}

function isRoundsConfirmation(
  value: unknown,
): value is {
  id: number
  completed_rounds: number
  confirmed_at: string
} {
  return (
    isRecord(value) &&
    typeof value.id === "number" &&
    Number.isSafeInteger(value.id) &&
    value.id > 0 &&
    isSafeNonNegativeInteger(value.completed_rounds) &&
    typeof value.confirmed_at === "string" &&
    Number.isFinite(Date.parse(value.confirmed_at))
  )
}

export function getEarlyCompletionRoundsPath(order: Order): string | null {
  if (
    order.status !== "IN_SERVICE" ||
    order.quantity_unit !== "局" ||
    !Number.isSafeInteger(order.id) ||
    order.id <= 0 ||
    !isSafeNonNegativeInteger(order.game_rounds) ||
    order.game_rounds <= 0 ||
    order.escort_mode === "DOUBLE" ||
    order.my_assignment_released === true ||
    order.is_gift_snapshot ||
    order.source_order
  )
    return null
  return `/orders/orders/${order.id}/early-completion/rounds/`
}

export function getAgreedEarlyCompletionRounds(
  orderId: number,
  purchasedRounds: number,
  value: unknown,
): number | null {
  if (
    !Number.isSafeInteger(orderId) ||
    orderId <= 0 ||
    !Number.isSafeInteger(purchasedRounds) ||
    purchasedRounds <= 0 ||
    !isRecord(value) ||
    value.order_id !== orderId ||
    value.state !== "AGREED" ||
    value.purchased_rounds !== purchasedRounds
  )
    return null
  const agreed = value.agreed_rounds
  if (!isSafeNonNegativeInteger(agreed) || agreed >= purchasedRounds)
    return null
  const boss = value.boss_confirmation
  const provider = value.provider_confirmation
  if (
    !isRoundsConfirmation(boss) ||
    !isRoundsConfirmation(provider) ||
    boss.completed_rounds !== agreed ||
    provider.completed_rounds !== agreed ||
    boss.id === provider.id
  )
    return null
  return agreed
}

export async function readAgreedEarlyCompletionRounds(
  orderId: number,
  purchasedRounds: number,
  path: string,
  read: (path: string) => Promise<unknown>,
): Promise<number | null> {
  try {
    return getAgreedEarlyCompletionRounds(
      orderId,
      purchasedRounds,
      await read(path),
    )
  } catch (cause) {
    if (
      cause instanceof ApiError &&
      [403, 404, 409].includes(cause.status)
    )
      return null
    throw cause
  }
}

export function getCompleteActionSummary({
  order,
  incomeLabel,
  confirmedRounds,
}: {
  order: Order
  incomeLabel: string
  confirmedRounds: number | null
}): {
  countLabel: string
  incomeLabel: string
  confirmedRounds: { label: string; value: string } | null
  notice: string
} {
  const roundBased = order.quantity_unit === "局"
  const unit = order.quantity_unit || "份"
  return {
    countLabel: roundBased ? "原购买局数" : "原购买数量",
    incomeLabel: incomeLabel === "预计" ? "原预计收益" : incomeLabel,
    confirmedRounds:
      confirmedRounds === null
        ? null
        : {
            label: "本次已确认局数",
            value: `${confirmedRounds} ${unit}`,
          },
    notice:
      !roundBased
        ? ""
        : confirmedRounds !== null
          ? "按双方确认的局数结算，金额以入账为准。"
          : "提前完成按双方确认记录核算，金额以实际结算为准。",
  }
}
