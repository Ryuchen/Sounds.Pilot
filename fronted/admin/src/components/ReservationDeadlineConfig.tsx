import { ApiError } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { errorMessage, request } from "@/api/request"
import { Feedback, Field, MutationDialog, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import {
  MAX_RESERVATION_MINUTES,
  RESERVATION_SLOT_OPTIONS,
  buildReservationDeadlinePayload,
  type ReservationDeadlineRules,
} from "@/lib/reservation-deadline-config"

const configUrl = "/config/reservation-deadlines/"

type DeadlineFieldKey =
  | "confirmation_minutes"
  | "payment_minutes"
  | "slot_minutes"
  | "min_duration_minutes"
  | "max_duration_minutes"
  | "max_advance_days"

type DeadlineForm = Partial<Record<DeadlineFieldKey, string | number>>

export function ReservationDeadlineConfig({ onClose }: { onClose: () => void }) {
  const auth = useAdminAuth()
  const canEdit = auth.hasPerm("dictionary:edit")
  const result = useLoad(
    async () => (await request<ReservationDeadlineRules>({ url: configUrl })).data,
  )
  const [form, setForm] = useState<DeadlineForm>({})
  const [conflict, setConflict] = useState("")
  const [dialogKey, setDialogKey] = useState(0)
  const source = result.data
  // 表单初始值由当前配置派生，用户输入只记增量覆盖；时限未配置时不预填数值。
  const derived: Required<DeadlineForm> = {
    confirmation_minutes: source?.confirmation_minutes == null ? "" : source.confirmation_minutes,
    payment_minutes: source?.payment_minutes == null ? "" : source.payment_minutes,
    slot_minutes: source?.slot_minutes ?? "",
    min_duration_minutes: source?.min_duration_minutes ?? "",
    max_duration_minutes: source?.max_duration_minutes ?? "",
    max_advance_days: source?.max_advance_days ?? "",
  }
  const values: Required<DeadlineForm> = { ...derived, ...form }
  const dirty = Object.keys(form).length > 0
  let validationError = ""
  if (source) {
    try {
      buildReservationDeadlinePayload(values, source.version)
    } catch (cause) {
      validationError = errorMessage(cause)
    }
  }
  const update = (key: DeadlineFieldKey) => (value: unknown) => {
    setForm(prev => ({
      ...prev,
      [key]: typeof value === "number" || typeof value === "string" ? value : "",
    }))
  }
  async function reloadLatest() {
    setForm({})
    setConflict("")
    await result.reload()
    setDialogKey(key => key + 1)
  }
  const status = !source
    ? ""
    : source.confirmation_minutes == null || source.payment_minutes == null
      ? "当前尚未设置预约确认和付款时限（首次保存后版本为 1）"
      : `当前确认时限：${source.confirmation_minutes} 分钟 · 当前付款时限：${source.payment_minutes} 分钟 · 当前版本 v${source.version}`
  return (
    <MutationDialog
      key={dialogKey}
      contentClassName="sm:max-w-2xl"
      title="预约确认和付款时限"
      description="设置预约确认、付款时限，以及预约时间范围、最长提前天数和时间粒度。"
      onClose={onClose}
      submitText="保存预约时限"
      readOnly={!canEdit}
      disabled={!canEdit || !source || result.loading || !!result.error || !!validationError}
      onSubmit={async () => {
        if (!canEdit) throw new Error("当前账号没有修改权限（dictionary:edit），仅供查看。")
        setConflict("")
        const payload = buildReservationDeadlinePayload(values, source?.version)
        try {
          await request({ url: configUrl, method: "PUT", data: payload })
        } catch (cause) {
          if (cause instanceof ApiError && cause.status === 409) {
            setConflict(errorMessage(cause))
          }
          throw cause
        }
        toast.success("预约时限已保存")
        setForm({})
        await result.reload()
      }}
    >
      <Feedback message={result.error} retry={reloadLatest} />
      {!canEdit && (
        <p role="status" className="rounded-lg border bg-muted/20 px-4 py-3 text-sm">
          当前账号没有修改权限（dictionary:edit），仅供查看。
        </p>
      )}
      {result.loading && !source && (
        <p role="status" className="text-sm text-muted-foreground">正在读取预约时限配置…</p>
      )}
      {status && <p className="text-sm">{status}</p>}
      <div className="space-y-3">
        <h3 className="text-sm font-semibold text-foreground">确认与付款时限</h3>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            field={{
              key: "confirmation_minutes",
              label: "预约确认时限（分钟）",
              type: "number",
              min: 1,
              max: MAX_RESERVATION_MINUTES,
              step: 1,
              required: true,
              disabled: !canEdit,
              hint: `填写 1–${MAX_RESERVATION_MINUTES} 之间的整数分钟，例如 30。`,
            }}
            value={values.confirmation_minutes}
            onChange={update("confirmation_minutes")}
            disabled={!canEdit}
          />
          <Field
            field={{
              key: "payment_minutes",
              label: "预约付款时限（分钟）",
              type: "number",
              min: 1,
              max: MAX_RESERVATION_MINUTES,
              step: 1,
              required: true,
              disabled: !canEdit,
              hint: `填写 1–${MAX_RESERVATION_MINUTES} 之间的整数分钟，例如 60。`,
            }}
            value={values.payment_minutes}
            onChange={update("payment_minutes")}
            disabled={!canEdit}
          />
        </div>
      </div>
      <div className="space-y-3">
        <h3 className="text-sm font-semibold text-foreground">预约时间与粒度</h3>
        <p className="text-xs leading-5 text-muted-foreground">
          未单独保存前，时间范围与粒度按当前默认值展示；保存后整组一并生效。
        </p>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            field={{
              key: "slot_minutes",
              label: "预约时间粒度",
              type: "select",
              options: RESERVATION_SLOT_OPTIONS.map(minutes => [minutes, `${minutes} 分钟`]),
              allowEmpty: false,
              required: true,
              disabled: !canEdit,
              hint: "老板可选择的预约开始时间按该粒度取整。",
            }}
            value={values.slot_minutes}
            onChange={update("slot_minutes")}
            disabled={!canEdit}
          />
          <Field
            field={{
              key: "max_advance_days",
              label: "可提前预约天数",
              type: "number",
              min: 1,
              max: 365,
              step: 1,
              required: true,
              disabled: !canEdit,
              hint: "填写 1–365 之间的整数天，例如 30。",
            }}
            value={values.max_advance_days}
            onChange={update("max_advance_days")}
            disabled={!canEdit}
          />
          <Field
            field={{
              key: "min_duration_minutes",
              label: "最短预约时长（分钟）",
              type: "number",
              min: 1,
              max: MAX_RESERVATION_MINUTES,
              step: 1,
              required: true,
              disabled: !canEdit,
              hint: "须不小于预约时间粒度且为粒度的整数倍。",
            }}
            value={values.min_duration_minutes}
            onChange={update("min_duration_minutes")}
            disabled={!canEdit}
          />
          <Field
            field={{
              key: "max_duration_minutes",
              label: "最长预约时长（分钟）",
              type: "number",
              min: 1,
              max: MAX_RESERVATION_MINUTES,
              step: 1,
              required: true,
              disabled: !canEdit,
              hint: `须不小于最短时长、不超过 ${MAX_RESERVATION_MINUTES} 分钟且为粒度的整数倍。`,
            }}
            value={values.max_duration_minutes}
            onChange={update("max_duration_minutes")}
            disabled={!canEdit}
          />
        </div>
      </div>
      {dirty && validationError && (
        <p role="alert" className="text-sm text-destructive">{validationError}</p>
      )}
      {conflict && (
        <div className="flex justify-end">
          <Button type="button" variant="outline" size="sm" onClick={() => void reloadLatest()}>
            重新加载最新配置
          </Button>
        </div>
      )}
    </MutationDialog>
  )
}
