import { coinText, coinUnit } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { Field, OptionPicker, type Row } from "@/components/business"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { amountToPilotCoin } from "@/lib/format"

export function TransferProviderRowCard({
  order,
  row,
  index,
  beforeStart,
  segmentCapture,
  needsOriginalAgreement,
  integerPenalty,
  onChange,
}: {
  order: Row
  row: Row
  index: number
  beforeStart: boolean
  segmentCapture: boolean
  needsOriginalAgreement: boolean
  integerPenalty: boolean
  onChange: (index: number, patch: Row) => void
}) {
  return (
    <section className="space-y-4 rounded-xl border bg-muted/15 p-4">
      <label className="flex items-center gap-2 text-sm font-medium">
        <input
          type="checkbox"
          checked={row.enabled}
          onChange={(event) =>
            onChange(index, { enabled: event.target.checked })
          }
        />
        转出 {row.provider_name || `陪玩 #${row.provider}`}
      </label>
      {row.enabled && (
        <>
          {!beforeStart &&
            (segmentCapture ? (
              <p className="text-xs text-muted-foreground">
                收益将根据成交份额和对应抽成核对，目前不能结算。
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                可分配收益{" "}
                {amountToPilotCoin(
                  row.transferable_income ??
                    row.expected_income ??
                    row.provider_income,
                )}{" "}
                {coinText("浪花，实际份额以核对结果为准。")}
              </p>
            ))}
          <OptionPicker
            resource="escorts"
            keyField="user"
            label="转入陪玩"
            value={row.new_provider_id}
            query={
              beforeStart
                ? {}
                : { service_id: order.service_item || order.service }
            }
            onChange={(value) => onChange(index, { new_provider_id: value })}
          />
          {beforeStart && (
            <p className="text-xs text-muted-foreground">
              提交时按原订单要求核验接替陪玩的资格、档期及接单名额。
            </p>
          )}
          {needsOriginalAgreement && (
            <div className="space-y-3 rounded-lg border p-3">
              <p className="text-sm font-medium">双方协商的原价份额</p>
              <p className="text-xs text-muted-foreground">
                原份额：
                {row.original_segment
                  ? `${amountToPilotCoin(row.original_segment.original_share)} ${coinUnit()}`
                  : "记录不完整，请先核对"}
                。
                {segmentCapture
                  ? "据此记录成交基数；各段抽成及结算以核对结果为准。"
                  : "此处用于接单额统计，与收益分配分别记录。"}
              </p>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1">
                  <Label htmlFor={`original-retained-${index}`}>
                    原陪玩份额（{coinUnit()}）
                  </Label>
                  <Input
                    id={`original-retained-${index}`}
                    type="number"
                    min="0"
                    step="0.1"
                    value={row.original_retained}
                    onChange={(event) =>
                      onChange(index, { original_retained: event.target.value })
                    }
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor={`original-transferred-${index}`}>
                    接替陪玩份额（{coinUnit()}）
                  </Label>
                  <Input
                    id={`original-transferred-${index}`}
                    type="number"
                    min="0"
                    step="0.1"
                    value={row.original_transferred}
                    onChange={(event) =>
                      onChange(index, {
                        original_transferred: event.target.value,
                      })
                    }
                  />
                </div>
              </div>
              <Label htmlFor={`original-agreement-${index}`}>协商依据</Label>
              <Textarea
                id={`original-agreement-${index}`}
                maxLength={500}
                value={row.original_agreement}
                onChange={(event) =>
                  onChange(index, { original_agreement: event.target.value })
                }
              />
            </div>
          )}
          {!beforeStart && (
            <div
              className={
                segmentCapture ? "grid gap-3" : "grid grid-cols-3 gap-3"
              }
            >
              {!segmentCapture && (
                <>
                  <Field
                    field={{
                      key: `split-type-${index}`,
                      label: "原陪玩保留方式",
                      type: "select",
                      options: [
                        ["PERCENT", "按比例"],
                        ["FIXED", coinText("固定浪花")],
                      ],
                    }}
                    value={row.split_type}
                    onChange={(value) => onChange(index, { split_type: value })}
                  />
                  <Field
                    field={{
                      key: `split-${index}`,
                      label:
                        row.split_type === "FIXED"
                          ? coinText("保留浪花")
                          : "保留比例（%）",
                      type: "number",
                      min: 0,
                      max: row.split_type === "PERCENT" ? 100 : undefined,
                      step: row.split_type === "FIXED" ? 0.1 : 1,
                    }}
                    value={row.split_value}
                    onChange={(value) =>
                      onChange(index, { split_value: value })
                    }
                  />
                </>
              )}
              <Field
                field={{
                  key: `penalty-${index}`,
                  label: coinText("处罚金额（浪花）"),
                  type: "number",
                  min: 0,
                  step: integerPenalty ? 1 : 0.1,
                }}
                value={row.penalty}
                onChange={(value) => onChange(index, { penalty: value })}
              />
            </div>
          )}
        </>
      )}
    </section>
  )
}

export function LegacyMinimumReviewSection({
  levels,
  minimumChoice,
  minimumLevel,
  originalRequirement,
  minimumEvidence,
  onChoiceChange,
  onLevelChange,
  onRequirementChange,
  onEvidenceChange,
}: {
  levels: Row[]
  minimumChoice: string
  minimumLevel: string
  originalRequirement: string
  minimumEvidence: string
  onChoiceChange: (value: string) => void
  onLevelChange: (value: string) => void
  onRequirementChange: (value: string) => void
  onEvidenceChange: (value: string) => void
}) {
  return (
    <section className="space-y-3 rounded-xl border p-4">
      <h3 className="font-semibold">核对历史最低接单等级</h3>
      <p className="text-sm text-muted-foreground">
        原订单未保存最低等级。请先核对原始要求及依据，再选择对应的本店等级。
      </p>
      <Label htmlFor="legacy-minimum-choice">核对结果</Label>
      <select
        autoComplete="off"
        name="legacy-minimum-choice"
        id="legacy-minimum-choice"
        className="flex h-10 w-full rounded-md border bg-background px-3 text-sm"
        value={minimumChoice}
        onChange={(event) => onChoiceChange(event.target.value)}
      >
        <option value="">请选择</option>
        <option value="NONE">原要求不限等级</option>
        <option value="LEVEL">原要求有最低等级</option>
      </select>
      {minimumChoice === "LEVEL" && (
        <>
          <Label htmlFor="legacy-minimum-level">对应本店最低等级</Label>
          <select
            autoComplete="off"
            name="legacy-minimum-level"
            id="legacy-minimum-level"
            className="flex h-10 w-full rounded-md border bg-background px-3 text-sm"
            value={minimumLevel}
            onChange={(event) => onLevelChange(event.target.value)}
          >
            <option value="">请选择等级</option>
            {levels.map((level: Row) => (
              <option key={level.id} value={level.id}>
                {level.name}
              </option>
            ))}
          </select>
        </>
      )}
      <Label htmlFor="legacy-original-requirement">原等级要求</Label>
      <Input
        id="legacy-original-requirement"
        value={originalRequirement}
        maxLength={120}
        onChange={(event) => onRequirementChange(event.target.value)}
      />
      <Label htmlFor="legacy-minimum-evidence">核对依据</Label>
      <Textarea
        id="legacy-minimum-evidence"
        value={minimumEvidence}
        maxLength={500}
        onChange={(event) => onEvidenceChange(event.target.value)}
      />
    </section>
  )
}
