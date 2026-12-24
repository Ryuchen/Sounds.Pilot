import { useEffect, useState } from "react"
import { COIN_UNIT, coinText, type CoinUnitsPerCoin } from "@pilot/shared"
import { toast } from "sonner"
import { errorMessage, request } from "@/api/request"
import {
  Field,
  MutationDialog,
  OptionPicker,
  Status,
  type Row,
} from "@/components/business"
import type { StatusReadState } from "@/components/Status"
import { Button } from "@/components/ui/button"
import { amountToCoinNumber } from "@/lib/format"
import {
  evaluateTierDraft,
  formatTierRecalculationMessage,
  formatTierRetirementMessage,
} from "./tier-helpers"

export function TierEditorDialog({
  row,
  canConfigurePoints,
  canConfigureCouponTerms,
  couponTermsReadState,
  canRetireSafely,
  canRecalculateThreshold,
  vipEnabled,
  locked,
  onClose,
  onSaved,
}: {
  row: Row
  canConfigurePoints: boolean
  canConfigureCouponTerms: boolean
  couponTermsReadState?: StatusReadState
  canRetireSafely: boolean
  canRecalculateThreshold: boolean
  vipEnabled: boolean
  locked: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const units: CoinUnitsPerCoin = row.coin_units_per_coin ?? COIN_UNIT
  const [form, setForm] = useState<Row>({
    ...row,
    threshold: amountToCoinNumber(
      row.consumption_threshold ?? row.recharge_threshold ?? 0,
      units
    ),
    upgrade_rewards: [...(row.upgrade_rewards || [])],
  })
  const [initialDraft] = useState(() => JSON.stringify(form))
  const [optionReady, setOptionReady] = useState<Record<string, boolean>>({})
  const {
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
  } = evaluateTierDraft(
    row,
    form,
    units,
    canConfigurePoints,
    canConfigureCouponTerms
  )
  const creationPayload = JSON.stringify(tierData)
  // 影响核对结果按"这次核对实际发起的条件"打标：条件变了就自动回到未核对状态，无需在 effect 里清场
  const retirementScope = JSON.stringify([retiring, canRetireSafely, row.id])
  const [retirementPreview, setRetirementPreview] = useState<{
    scope: string
    data: Row | null
    error: string
  } | null>(null)
  const retirement =
    retirementScope === retirementPreview?.scope ? retirementPreview.data : null
  const retirementError =
    retirementScope === retirementPreview?.scope ? retirementPreview.error : ""
  useEffect(() => {
    let current = true
    // 只在确实需要核对停用影响时请求，并且不在 effect 里同步写状态
    if (!retiring || !canRetireSafely) return
    request<Row>({ url: `/vip-tiers/${row.id}/retirement-preview/` })
      .then((result) => {
        if (current)
          setRetirementPreview({
            scope: retirementScope,
            data: result.data,
            error: "",
          })
      })
      .catch(() => {
        if (current)
          setRetirementPreview({
            scope: retirementScope,
            data: null,
            error: "无法核对停用影响，请关闭后重试",
          })
      })
    return () => {
      current = false
    }
  }, [retiring, canRetireSafely, row.id, retirementScope])

  const recalculationScope = JSON.stringify([
    needsRecalculation,
    thresholdChanged,
    reactivating,
    creatingActive,
    creationPayload,
    canRecalculateThreshold,
    retiring,
    row.id,
    thresholdValue,
    thresholdValid,
    units,
    form.boss_type,
  ])
  const [recalculationPreview, setRecalculationPreview] = useState<{
    scope: string
    data: Row | null
    error: string
  } | null>(null)
  const recalculation =
    recalculationScope === recalculationPreview?.scope
      ? recalculationPreview.data
      : null
  const recalculationError =
    recalculationScope === recalculationPreview?.scope
      ? recalculationPreview.error
      : ""
  useEffect(() => {
    let current = true
    if (
      !needsRecalculation ||
      !canRecalculateThreshold ||
      retiring ||
      (reactivating && thresholdChanged) ||
      !thresholdValid ||
      (creatingActive && !form.boss_type)
    )
      return
    const data = creatingActive
      ? JSON.parse(creationPayload)
      : reactivating
        ? { active: true }
        : { consumption_threshold: thresholdValue, coin_units_per_coin: units }
    const url = creatingActive
      ? "/vip-tiers/creation-preview/"
      : `/vip-tiers/${row.id}/recalculation-preview/`
    request<Row>({ url, method: "POST", data })
      .then((result) => {
        if (current)
          setRecalculationPreview({
            scope: recalculationScope,
            data: result.data,
            error: "",
          })
      })
      .catch((error) => {
        if (current)
          setRecalculationPreview({
            scope: recalculationScope,
            data: null,
            error: errorMessage(error),
          })
      })
    return () => {
      current = false
    }
  }, [
    needsRecalculation,
    thresholdChanged,
    reactivating,
    creatingActive,
    creationPayload,
    canRecalculateThreshold,
    retiring,
    row.id,
    thresholdValue,
    thresholdValid,
    units,
    form.boss_type,
    recalculationScope,
  ])

  const availability = (key: string) => (ready: boolean) =>
    setOptionReady((old) =>
      old[key] === ready ? old : { ...old, [key]: ready }
    )
  const setField = (key: string) => (value: unknown) =>
    setForm((old) => ({ ...old, [key]: value }))
  const updateRewardItem = (index: number, patch: Partial<Row>) =>
    setForm((old) => ({
      ...old,
      upgrade_rewards: old.upgrade_rewards.map((entry: Row, i: number) =>
        i === index ? { ...entry, ...patch } : entry
      ),
    }))

  return (
    <MutationDialog
      dirty={JSON.stringify(form) !== initialDraft}
      title="配置 VIP 升级权益"
      contentClassName="sm:max-w-4xl"
      confirmDiscard
      readOnly={locked}
      disabled={
        !thresholdValid ||
        !couponSettingsValid ||
        Object.values(optionReady).some((ready) => !ready) ||
        (retiring && (!canRetireSafely || !retirement)) ||
        (needsRecalculation &&
          (!canRecalculateThreshold ||
            !recalculation?.executable ||
            !recalculation?.token ||
            (reactivating && thresholdChanged)))
      }
      description="按本店配置等级权益，服务绑定必须符合权益类型。"
      onClose={onClose}
      onSubmit={async () => {
        const data = {
          ...tierData,
          ...(retiring ? { retirement_token: retirement?.token } : {}),
          ...(needsRecalculation
            ? { recalculation_token: recalculation?.token }
            : {}),
        }
        await request({
          url: `/vip-tiers/${row.id ? `${row.id}/` : ""}`,
          method: row.id ? "PATCH" : "POST",
          data,
        })
        toast.success("VIP 权益已保存")
        onSaved()
      }}
    >
      {retiring && (
        <p className="rounded border p-3 text-sm" role="status">
          {formatTierRetirementMessage(
            canRetireSafely,
            vipEnabled,
            retirement,
            retirementError
          )}
        </p>
      )}
      {needsRecalculation && !retiring && (
        <p className="rounded border p-3 text-sm" role="status">
          {formatTierRecalculationMessage({
            creatingActive,
            reactivating,
            thresholdChanged,
            thresholdValid,
            bossType: form.boss_type,
            canRecalculateThreshold,
            recalculation,
            recalculationError,
          })}
        </p>
      )}
      <div className="grid grid-cols-2 gap-4">
        <OptionPicker
          resource="boss-types"
          onAvailabilityChange={availability("boss-type")}
          label="对应老板分级"
          value={form.boss_type}
          onChange={setField("boss_type")}
        />
        <Field
          field={{ key: "vip-level", label: "VIP 等级", type: "number", min: 1, max: 6, step: 1 }}
          value={form.level}
          onChange={setField("level")}
        />
        <Field
          field={{
            key: "vip-threshold",
            label: coinText("累计确认消费门槛（浪花）"),
            type: "number",
            min: row.id && originalThreshold === 0 ? 0 : 0.1,
            step: 0.1,
          }}
          value={form.threshold}
          onChange={setField("threshold")}
        />
        <Field
          field={{ key: "vip-active", label: "启用", type: "boolean" }}
          value={form.active}
          onChange={setField("active")}
        />
        {canConfigurePoints && (
          <Field
            field={{ key: "vip-points-rate", label: "会员积分倍率（%，100 表示 1 倍）", type: "number", min: 0, max: 1000, step: 1 }}
            value={form.points_rate ?? 100}
            onChange={setField("points_rate")}
          />
        )}
      </div>
      {canConfigurePoints && (
        <p className="text-xs text-muted-foreground">
          积分按付款时的实付本金、会员倍率和生日规则计算。礼物付款后计入，服务订单确认实销后计入。会员或积分发放停用期间不发分。
        </p>
      )}
      {canConfigureCouponTerms ? (
        <section className="space-y-3">
          <h3 className="font-semibold">月券和安全箱券</h3>
          <div className="grid grid-cols-3 gap-4">
            <Field
              field={{
                key: "vip-monthly-count",
                label: "每月券数量",
                type: "number",
                min: 0,
                max: 32767,
                step: 1,
              }}
              value={form.monthly_coupon_count}
              onChange={(value) =>
                setForm((old) => ({ ...old, monthly_coupon_count: value }))
              }
            />
            <Field
              field={{
                key: "vip-monthly-discount",
                label: "月券支付比例（%）",
                type: "number",
                min: 1,
                max: 100,
                step: 1,
              }}
              value={form.monthly_discount}
              onChange={(value) =>
                setForm((old) => ({ ...old, monthly_discount: value }))
              }
            />
            <Field
              field={{
                key: "vip-season-discount",
                label: "安全箱券支付比例（%）",
                type: "number",
                min: 0,
                max: 100,
                step: 1,
              }}
              value={form.season_discount}
              onChange={(value) =>
                setForm((old) => ({ ...old, season_discount: value }))
              }
            />
          </div>
          <p className="text-xs text-muted-foreground">
            数量从下次发券生效，本月已发券保留；符合条件的未使用券按新折扣使用，已使用或因降级等原因保留原条款的券不变。安全箱
            0% 表示免费。
          </p>
          {!couponSettingsValid && (
            <p className="text-sm text-destructive" role="alert">
              请填写有效的整数数量和支付比例。
            </p>
          )}
        </section>
      ) : couponTermsReadState ? (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          月券规则
          <Status readState={couponTermsReadState} />
        </div>
      ) : (
        <p className="text-xs text-muted-foreground">
          本店月券新规则尚未启用，暂不能在这里配置月券和安全箱折扣。
        </p>
      )}
      <OptionPicker
        resource="vip-companion"
        onAvailabilityChange={availability("companion")}
        endpoint="/vip-tiers/service-options/"
        query={{ benefit_kind: "COMPANION_HOUR" }}
        label="陪玩小时权益可用套餐"
        multiple
        value={form.companion_service_ids}
        onChange={setField("companion_service_ids")}
      />
      <OptionPicker
        resource="vip-safe-box"
        onAvailabilityChange={availability("safe-box")}
        endpoint="/vip-tiers/service-options/"
        query={{ benefit_kind: "SAFEBOX_33" }}
        label="安全箱权益可用套餐"
        multiple
        value={form.safe_box_service_ids}
        onChange={setField("safe_box_service_ids")}
      />
      <section className="space-y-3">
        <h3 className="font-semibold">升级权益总额</h3>
        {form.upgrade_rewards.map((item: Row, index: number) => (
          <div
            key={index}
            className="grid grid-cols-[1fr_100px_auto] items-end gap-3"
          >
            <OptionPicker
              resource="rewards"
              onAvailabilityChange={availability(`reward-${index}`)}
              endpoint="/club-rewards/"
              label={`升级权益 ${index + 1}`}
              value={item.reward}
              onChange={(value) => updateRewardItem(index, { reward: value })}
            />
            <Field
              field={{ key: `vip-quantity-${index}`, label: "份数", type: "number", min: 1, max: 100, step: 1 }}
              value={item.quantity}
              onChange={(value) => updateRewardItem(index, { quantity: value })}
            />
            <Button
              type="button"
              variant="ghost"
              onClick={() =>
                setForm((old) => ({
                  ...old,
                  upgrade_rewards: old.upgrade_rewards.filter(
                    (_: unknown, i: number) => i !== index
                  ),
                }))
              }
            >
              移除
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() =>
            setForm((old) => ({
              ...old,
              upgrade_rewards: [
                ...old.upgrade_rewards,
                { reward: null, quantity: 1 },
              ],
            }))
          }
        >
          添加权益
        </Button>
      </section>
      {Object.keys(form.benefits || {}).map((key) => (
        <Field
          key={key}
          field={{ key: `benefit-${key}`, label: key }}
          value={form.benefits[key]}
          onChange={(value) =>
            setForm((old) => ({
              ...old,
              benefits: { ...old.benefits, [key]: value },
            }))
          }
        />
      ))}
    </MutationDialog>
  )
}
