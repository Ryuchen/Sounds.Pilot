import { coinText, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import type { Row } from "@/components/business"
import { amountToCoinNumber, pilotCoinToAmount } from "@/lib/format"

export function buildInitialTransferRows(order: Row): Row[] {
  const candidates = order.providers?.length
    ? order.providers.filter(
        (person: Row) =>
          person.provider && !person.settled_at && !person.released_at,
      )
    : [
        {
          provider: order.provider,
          provider_name: order.provider_name,
          provider_income: order.provider_income,
        },
      ]
  const autoEnable =
    (order.providers?.filter(
      (person: Row) =>
        person.provider && !person.settled_at && !person.released_at,
    ).length || 1) === 1

  return candidates.map((person: Row) => ({
    ...person,
    enabled: autoEnable,
    new_provider_id: null,
    split_type: "PERCENT",
    split_value: 0,
    penalty: 0,
    original_segment: order.original_attribution?.segments?.find(
      (segment: Row) =>
        segment.provider === person.provider && !segment.released_at,
    ),
    original_retained: "",
    original_transferred: "",
    original_agreement: "",
  }))
}

export function validateTransferInputs({
  selected,
  integerPenalty,
}: {
  selected: Row[]
  integerPenalty: boolean
}) {
  if (
    selected.some((row) =>
      row.split_type === "PERCENT"
        ? !Number.isInteger(row.split_value) ||
          row.split_value < 0 ||
          row.split_value > 100
        : !Number.isFinite(Number(row.split_value)) ||
          row.split_value < 0 ||
          amountToCoinNumber(pilotCoinToAmount(row.split_value)) !==
            Number(row.split_value),
    )
  ) {
    throw new Error(
      coinText("保留比例须为 0–100 整数；固定金额须为非负浪花，最多一位小数。"),
    )
  }
  if (
    selected.some(
      (row) =>
        row.penalty < 0 ||
        (integerPenalty
          ? !Number.isInteger(Number(row.penalty)) ||
            !Number.isSafeInteger(Number(row.penalty) * HUNDREDTH_COIN_UNIT)
          : !Number.isFinite(Number(row.penalty)) ||
            amountToCoinNumber(pilotCoinToAmount(row.penalty)) !==
              Number(row.penalty)),
    )
  ) {
    throw new Error(
      coinText(
        integerPenalty
          ? "请输入非负整数浪花作为罚款金额。"
          : "处罚金额须为非负浪花，最多一位小数。",
      ),
    )
  }
}

export function validateTransferLatestSnapshot({
  order,
  latest,
  selected,
  beforeStart,
  hasPenalty,
  needsMinimumReview,
  needsOriginalAgreement,
}: {
  order: Row
  latest: Row
  selected: Row[]
  beforeStart: boolean
  hasPenalty: boolean
  needsMinimumReview: boolean
  needsOriginalAgreement: boolean
}) {
  if (hasPenalty && latest.coin_units_per_coin !== order.coin_units_per_coin) {
    throw new Error("钱包记账单位已变化，请重新打开订单核对。")
  }
  if (
    beforeStart &&
    !!latest.prestart_legacy_minimum?.required !== needsMinimumReview
  ) {
    throw new Error("历史等级核对状态已变化，请重新打开订单核对。")
  }
  if (
    needsOriginalAgreement &&
    (latest.original_attribution?.status !== "ACTIVE" ||
      selected.some((row) => {
        const current = latest.original_attribution?.segments?.find(
          (segment: Row) =>
            segment.id === row.original_segment?.id && !segment.released_at,
        )
        return (
          !current ||
          current.original_share !== row.original_segment.original_share ||
          current.started_at !== row.original_segment.started_at
        )
      }))
  ) {
    throw new Error("原价份额或履约状态已变化，请重新打开订单核对。")
  }
  if (
    needsOriginalAgreement &&
    selected.some((row) => {
      const retained = Number(row.original_retained)
      const transferred = Number(row.original_transferred)
      return (
        !Number.isFinite(retained) ||
        !Number.isFinite(transferred) ||
        retained < 0 ||
        transferred < 0 ||
        amountToCoinNumber(pilotCoinToAmount(retained)) !== retained ||
        amountToCoinNumber(pilotCoinToAmount(transferred)) !== transferred ||
        pilotCoinToAmount(retained) + pilotCoinToAmount(transferred) !==
          row.original_segment.original_share
      )
    })
  ) {
    throw new Error("双方原价份额须为非负数，最多一位小数，且合计等于原份额。")
  }
  if (
    latest.status !== (beforeStart ? "GRABBED" : "IN_SERVICE") ||
    (beforeStart && !latest.prestart_handoff_available) ||
    latest.service_action_block_reason
  ) {
    throw new Error(
      latest.service_action_block_reason || "订单状态已变化，请重新打开订单核对。",
    )
  }
  if (
    selected.some((row) => {
      const person =
        latest.providers?.find(
          (item: Row) =>
            item.provider === row.provider &&
            !item.settled_at &&
            !item.released_at,
        ) ||
        (beforeStart &&
        !latest.providers?.length &&
        latest.provider === row.provider
          ? {
              provider: latest.provider,
              provider_income: latest.provider_income,
            }
          : null)
      return (
        !person ||
        Number(
          person.transferable_income ??
            person.expected_income ??
            person.provider_income,
        ) !==
          Number(
            row.transferable_income ??
              row.expected_income ??
              row.provider_income,
          )
      )
    })
  ) {
    throw new Error("陪玩人员或可分配收益已变化，请重新打开转单窗口核对。")
  }
}

export function buildTransferBasePayload({
  reason,
  selected,
  needsMinimumReview,
  minimumChoice,
  minimumLevel,
  originalRequirement,
  minimumEvidence,
  needsOriginalAgreement,
  precisePenalty,
}: {
  reason: string
  selected: Row[]
  needsMinimumReview: boolean
  minimumChoice: string
  minimumLevel: string
  originalRequirement: string
  minimumEvidence: string
  needsOriginalAgreement: boolean
  precisePenalty: boolean
}): Row {
  return {
    reason: reason.trim(),
    ...(needsMinimumReview
      ? {
          legacy_minimum_review: {
            choice: minimumChoice,
            level_id: minimumChoice === "LEVEL" ? Number(minimumLevel) : null,
            original_requirement: originalRequirement.trim(),
            evidence: minimumEvidence.trim(),
          },
        }
      : {}),
    transfers: selected.map((row) => ({
      old_provider_id: row.provider,
      new_provider_id: row.new_provider_id,
      split_type: row.split_type,
      split_value:
        row.split_type === "FIXED"
          ? pilotCoinToAmount(row.split_value)
          : row.split_value,
      penalty_amount: precisePenalty
        ? Number(row.penalty) * HUNDREDTH_COIN_UNIT
        : pilotCoinToAmount(row.penalty),
      ...(needsOriginalAgreement
        ? {
            original_share: {
              retained: pilotCoinToAmount(row.original_retained),
              transferred: pilotCoinToAmount(row.original_transferred),
              agreement: row.original_agreement.trim(),
            },
          }
        : {}),
    })),
  }
}
