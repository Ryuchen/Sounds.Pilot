import { COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/shared"
import type { Row } from "@/components/business"
import { parseRuleCoinAmount } from "@/lib/format"

export function evaluateTierDraft(
  row: Row,
  form: Row,
  units: CoinUnitsPerCoin,
  canConfigurePoints: boolean,
  canConfigureCouponTerms: boolean
) {
  const retiring = Boolean(row.id && row.active && !form.active)
  const reactivating = Boolean(row.id && !row.active && form.active)
  const creatingActive = Boolean(!row.id && form.active)
  const thresholdValue = parseRuleCoinAmount(form.threshold, units)
  const originalThreshold = Number(
    row.consumption_threshold ?? row.recharge_threshold ?? 0
  )
  const thresholdChanged = Boolean(row.id && thresholdValue !== originalThreshold)
  const submitsThreshold = !row.id || thresholdChanged
  const thresholdValid =
    !submitsThreshold ||
    (thresholdValue !== undefined &&
      thresholdValue > 0 &&
      thresholdValue % (units / COIN_UNIT) === 0)
  const needsRecalculation = thresholdChanged || reactivating || creatingActive
  const couponSettingsValid =
    !canConfigureCouponTerms ||
    [
      [form.monthly_coupon_count, 0, 32767],
      [form.monthly_discount, 1, 100],
      [form.season_discount, 0, 100],
    ].every(
      ([value, min, max]) =>
        value !== "" &&
        Number.isInteger(Number(value)) &&
        Number(value) >= Number(min) &&
        Number(value) <= Number(max)
    )
  const tierData = {
    boss_type: form.boss_type,
    level: form.level,
    ...(submitsThreshold
      ? { consumption_threshold: thresholdValue, coin_units_per_coin: units }
      : {}),
    benefits: form.benefits || {},
    upgrade_rewards: form.upgrade_rewards,
    companion_service_ids: form.companion_service_ids || [],
    safe_box_service_ids: form.safe_box_service_ids || [],
    active: form.active,
    ...(canConfigureCouponTerms
      ? {
          monthly_discount: Number(form.monthly_discount),
          monthly_coupon_count: Number(form.monthly_coupon_count),
          season_discount: Number(form.season_discount),
        }
      : {}),
    ...(canConfigurePoints ? { points_rate: Number(form.points_rate) } : {}),
  }
  return {
    retiring,
    reactivating,
    creatingActive,
    thresholdValue,
    originalThreshold,
    thresholdChanged,
    thresholdValid,
    needsRecalculation,
    couponSettingsValid,
    tierData,
  }
}

export function formatTierRetirementMessage(
  canRetireSafely: boolean,
  vipEnabled: boolean,
  retirement: Row | null,
  retirementError: string
) {
  if (!canRetireSafely) return "本店会员权益保护尚未就绪，暂不能停用等级。"
  if (retirementError) return retirementError
  if (!retirement) return "正在核对受影响的老板和已发券…"
  return vipEnabled
    ? `将重新计算 ${retirement.account_count} 位老板的等级，保留 ${retirement.coupon_count} 条已发券记录和原适用条款；其他修改请先单独保存。`
    : `VIP 停用期间先保存等级状态；${retirement.account_count} 位老板将在重新启用时统一核对和重算。`
}

export function formatTierRecalculationMessage({
  creatingActive,
  reactivating,
  thresholdChanged,
  thresholdValid,
  bossType,
  canRecalculateThreshold,
  recalculation,
  recalculationError,
}: {
  creatingActive: boolean
  reactivating: boolean
  thresholdChanged: boolean
  thresholdValid: boolean
  bossType: unknown
  canRecalculateThreshold: boolean
  recalculation: Row | null
  recalculationError: string
}) {
  if (creatingActive && (!bossType || !thresholdValid))
    return "请选择老板分级并填写消费门槛后核对影响。"
  if (reactivating && thresholdChanged)
    return "启用等级前请先单独保存门槛修改。"
  if (!canRecalculateThreshold)
    return "等级变更后的会员重算尚未就绪，暂不能保存此修改。"
  if (recalculationError) return recalculationError
  if (!recalculation) return "正在核对门槛变更影响…"
  if (!recalculation.executable) return recalculation.notice
  return recalculation.deferred
    ? `${recalculation.notice}本次修改预计影响 ${recalculation.affected_count} 位老板，最终以重新启用时的核对为准。`
    : `将重算 ${recalculation.affected_count} 位老板：升级 ${recalculation.upgrade_count} 位、降级 ${recalculation.downgrade_count} 位；新达等级的权益将按配置发放，其他修改请先单独保存。`
}
