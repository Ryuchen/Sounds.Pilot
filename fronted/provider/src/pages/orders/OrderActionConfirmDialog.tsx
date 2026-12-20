import { coinUnit, providerOrderPresentation } from "@pilot/shared"
import { Camera, CheckCircle2, ClipboardCheck } from "lucide-react"
import { VoicePicker } from "@/components/VoicePicker"
import {
  Confirm,
  DetailGrid,
  Field,
  Notice,
  selectClass,
  UploadField,
} from "@/components/provider-ui"
import { money } from "@/lib/provider"
import {
  getOrderActionCopy,
  isGrabTeamRequired,
  isOrderActionConfirmDisabled,
} from "./order-helpers"
import type { OrderActionState, TeammateOption } from "./order-types"

export function OrderActionConfirmDialog({
  action,
  busy,
  teammateLoading,
  teammateError,
  teammates,
  partner,
  onPartnerChange,
  recording,
  recordingBusy,
  onRecordingChange,
  onRecordingBusyChange,
  file,
  onFileChange,
  onClose,
  onConfirm,
}: {
  action: OrderActionState | null
  busy: boolean
  teammateLoading: boolean
  teammateError: string
  teammates: TeammateOption[]
  partner: string
  onPartnerChange: (value: string) => void
  recording: number | null
  recordingBusy: boolean
  onRecordingChange: (value: number | null) => void
  onRecordingBusyChange: (busy: boolean) => void
  file: File | null
  onFileChange: (file: File | null) => void
  onClose: () => void
  onConfirm: () => void
}) {
  const needsTeam = isGrabTeamRequired(action)
  const copy = getOrderActionCopy(action)
  const presentation = action ? providerOrderPresentation(action.order) : null

  return (
    <Confirm
      open={!!action}
      confirmVariant={copy.confirmVariant}
      icon={
        action?.kind === "complete" ? (
          <CheckCircle2 className="size-5" />
        ) : action?.kind === "start" || action?.kind === "transfer_start" ? (
          <Camera className="size-5" />
        ) : (
          <ClipboardCheck className="size-5" />
        )
      }
      label={copy.label}
      title={copy.title}
      description={copy.description}
      onClose={onClose}
      busy={busy}
      disabled={isOrderActionConfirmDisabled({
        action,
        teammateLoading,
        recordingBusy,
        recording,
        partner,
        file,
      })}
      onConfirm={onConfirm}
    >
      {action && presentation && (
        <div>
          <h3 className="font-semibold">
            {action.order.service_name_snapshot ||
              action.order.service?.name ||
              "陪玩服务"}
          </h3>
          <p className="mt-1 text-xs text-muted-foreground">
            {action.order.order_no}
          </p>
          <div className="mt-3">
            <DetailGrid
              items={[
                {
                  label: "数量",
                  value: `${action.order.game_rounds} ${action.order.quantity_unit || "份"}`,
                },
                {
                  label: presentation.incomeLabel,
                  value:
                    presentation.displayIncome == null
                      ? "待核对"
                      : `${money(presentation.displayIncome, presentation.incomeCoinUnits)} ${coinUnit()}`,
                },
              ]}
            />
          </div>
        </div>
      )}
      {presentation?.zeroIncomeNotice && (
        <Notice>{presentation.zeroIncomeNotice}</Notice>
      )}
      {needsTeam && (
        <div className="space-y-2">
          <Field label="选择队友">
            <select
              className={selectClass}
              aria-describedby="provider-order-partner-help"
              value={partner}
              onChange={(e) => onPartnerChange(e.target.value)}
              disabled={teammateLoading}
            >
              <option value="">
                {teammateLoading ? "正在读取队友…" : "请选择符合资格的队友"}
              </option>
              {teammates.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.nickname} · {row.level}
                </option>
              ))}
            </select>
          </Field>
          <p
            id="provider-order-partner-help"
            role={teammateError ? "alert" : undefined}
            className="text-xs leading-5 text-muted-foreground"
          >
            {teammateError
              ? `队友名单读取失败，关闭后重新打开报名可重试。${teammateError}`
              : teammateLoading
                ? "正在核对本单可选队友。"
                : !teammates.length
                  ? "当前没有符合本单条件的队友，可以返回抢单池查看其他订单。"
                  : "选择一位队友。对方确认组队后，等待老板选定。"}
          </p>
        </div>
      )}
      {action?.order.audition_recordings_required &&
        ["grab", "confirm_team"].includes(action.kind) && (
          <VoicePicker
            key={`${action.order.id}-${action.kind}`}
            value={recording}
            onChange={onRecordingChange}
            onBusyChange={onRecordingBusyChange}
          />
        )}
      {["start", "transfer_start", "complete"].includes(action?.kind || "") && (
        <div className="space-y-2">
          <Field
            label={action?.kind === "complete" ? "结单截图" : "入队截图"}
          >
            <UploadField
              accept="image/*"
              aria-describedby="provider-order-proof-help"
              onChange={(e) => onFileChange(e.target.files?.[0] || null)}
            />
          </Field>
          <p
            id="provider-order-proof-help"
            className="text-xs leading-5 text-muted-foreground"
          >
            {action?.kind === "complete"
              ? "选择本单的结单截图后即可确认完成。"
              : "选择本次入队的截图后即可确认开始履约。"}
          </p>
        </div>
      )}
    </Confirm>
  )
}
