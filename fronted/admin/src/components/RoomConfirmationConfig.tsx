import { ApiError } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { errorMessage, request } from "@/api/request"
import { Feedback, Field, MutationDialog, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import {
  MAX_ROOM_CONFIRM_MINUTES,
  buildRoomConfirmationPayload,
  type RoomConfirmationRules,
} from "@/lib/room-confirmation-config"

const configUrl = "/config/room-confirmation/"

export function RoomConfirmationConfig({ onClose }: { onClose: () => void }) {
  const auth = useAdminAuth()
  const canEdit = auth.hasPerm("dictionary:edit")
  const result = useLoad(
    async () => (await request<RoomConfirmationRules>({ url: configUrl })).data,
  )
  const [form, setForm] = useState<{ minutes?: string | number }>({})
  const [conflict, setConflict] = useState("")
  const [dialogKey, setDialogKey] = useState(0)
  const source = result.data
  // 表单初始值由当前配置派生，用户输入只记增量覆盖，未配置时不预填数值。
  const derived: { minutes: string | number } = {
    minutes: source?.minutes == null ? "" : source.minutes,
  }
  const values: { minutes: string | number } = { ...derived, ...form }
  async function reloadLatest() {
    setForm({})
    setConflict("")
    await result.reload()
    setDialogKey(key => key + 1)
  }
  const status = !source
    ? ""
    : source.minutes == null
      ? "当前尚未设置房间确认时限（首次保存后版本为 1）"
      : `当前确认时限：${source.minutes} 分钟 · 当前版本 v${source.version}`
  return (
    <MutationDialog
      key={dialogKey}
      contentClassName="sm:max-w-2xl"
      title="房间确认时限"
      description="设置客服核实结单后老板确认完成的时限，范围为 1–43200 分钟（最多 30 天）。"
      onClose={onClose}
      submitText="保存房间确认时限"
      readOnly={!canEdit}
      disabled={!canEdit || !source || result.loading || !!result.error}
      onSubmit={async () => {
        if (!canEdit) throw new Error("当前账号没有修改权限（dictionary:edit），仅供查看。")
        setConflict("")
        const payload = buildRoomConfirmationPayload(values.minutes, source?.version)
        try {
          await request({ url: configUrl, method: "PUT", data: payload })
        } catch (cause) {
          if (cause instanceof ApiError && cause.status === 409) {
            setConflict(errorMessage(cause))
          }
          throw cause
        }
        toast.success("房间确认时限已保存")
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
        <p role="status" className="text-sm text-muted-foreground">正在读取房间确认时限配置…</p>
      )}
      {status && <p className="text-sm">{status}</p>}
      <Field
        field={{
          key: "minutes",
          label: "房间确认时限（分钟）",
          type: "number",
          min: 1,
          max: MAX_ROOM_CONFIRM_MINUTES,
          step: 1,
          required: true,
          disabled: !canEdit,
          hint: `填写 1–${MAX_ROOM_CONFIRM_MINUTES} 之间的整数分钟，例如 30。`,
        }}
        value={values.minutes}
        onChange={(value: unknown) =>
          setForm({ minutes: typeof value === "number" || typeof value === "string" ? value : "" })
        }
        disabled={!canEdit}
      />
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
