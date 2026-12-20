import { Label } from "@pilot/shared/ui"
import { request } from "@/api/request"
import {
  Feedback,
  Field,
  OptionPicker,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"

export function QualificationsEditor({
  value,
  onChange,
}: {
  value: Row[]
  onChange: (value: Row[]) => void
}) {
  const options = useLoad(
    async () => (await request<Row>({ url: "/qualification-options/" })).data,
  )
  const config = options.data
  function change(index: number, patch: Row) {
    onChange(value.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  }
  return (
    <section className="space-y-3">
      <div className="flex items-center justify-between">
        <Label>按游戏和服务范围配置最高档位</Label>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!config || value.length >= 80}
          onClick={() => {
            const scope = config?.scopes?.[0]
            if (scope)
              onChange([
                ...value,
                {
                  game_category: null,
                  provider_kind: scope.provider_kind,
                  platform: scope.platform,
                  security_level: scope.security_level,
                  grade: scope.grades?.[0]?.value || "",
                  is_active: true,
                  price_per_hour: null,
                },
              ])
          }}
        >
          新增资格
        </Button>
      </div>
      <Feedback message={options.error} retry={options.reload} />
      {value.map((row, index) => {
        const securities = [
          ...new Set<string>(
            (config?.scopes || [])
              .filter(
                (scope: Row) =>
                  scope.provider_kind === row.provider_kind &&
                  scope.platform === row.platform,
              )
              .map((scope: Row) => scope.security_level),
          ),
        ]
        const grades =
          config?.scopes?.find(
            (scope: Row) =>
              scope.provider_kind === row.provider_kind &&
              scope.platform === row.platform &&
              scope.security_level === row.security_level,
          )?.grades || []
        return (
          <div key={index} className="space-y-3 rounded-lg border p-3">
            <div className="flex items-center justify-between text-sm">
              <strong>资格 {index + 1}</strong>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => onChange(value.filter((_, i) => i !== index))}
              >
                移除
              </Button>
            </div>
            <div className="grid grid-cols-3 gap-3">
              <OptionPicker
                resource="game-categories"
                label="游戏"
                value={row.game_category}
                onChange={(selected) =>
                  change(index, { game_category: selected })
                }
              />
              <Field
                field={{
                  key: `qualification-kind-${index}`,
                  label: "服务方向",
                  type: "select",
                  options: (config?.kinds || []).map((item: Row) => [
                    item.value,
                    item.label,
                  ]),
                }}
                value={row.provider_kind}
                onChange={(selected) =>
                  change(index, {
                    provider_kind: selected,
                    security_level: "",
                    grade: "",
                  })
                }
              />
              <Field
                field={{
                  key: `qualification-platform-${index}`,
                  label: "平台",
                  type: "select",
                  options: (config?.platforms || []).map((item: Row) => [
                    item.value,
                    item.label,
                  ]),
                }}
                value={row.platform}
                onChange={(selected) =>
                  change(index, {
                    platform: selected,
                    security_level: "",
                    grade: "",
                  })
                }
              />
              <Field
                field={{
                  key: `qualification-security-${index}`,
                  label: "难度",
                  type: "select",
                  options: securities.map((item) => [
                    item,
                    (
                      {
                        ANY: "不限难度",
                        CONFIDENTIAL: "机密",
                        TOP_SECRET: "绝密",
                      } as Row
                    )[item] || item,
                  ]),
                }}
                value={row.security_level}
                onChange={(selected) =>
                  change(index, { security_level: selected, grade: "" })
                }
              />
              <Field
                field={{
                  key: `qualification-grade-${index}`,
                  label: "最高档位",
                  type: "select",
                  options: grades.map((item: Row) => [item.value, item.label]),
                }}
                value={row.grade}
                onChange={(selected) => change(index, { grade: selected })}
              />
              <Field
                field={{
                  key: `qualification-active-${index}`,
                  label: "启用",
                  type: "boolean",
                }}
                value={row.is_active}
                onChange={(selected) => change(index, { is_active: selected })}
              />
            </div>
          </div>
        )
      })}
      <p className="text-xs leading-5 text-muted-foreground">
        同一游戏、方向、平台和难度只配置一个最高档位。范围变更后，请重新选择有效难度与档位。
      </p>
    </section>
  )
}
