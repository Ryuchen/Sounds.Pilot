import { useState, type ReactNode } from "react"
import { toast } from "sonner"
import {
  Boxes,
  CalendarClock,
  Eye,
  FileText,
  Gift,
  Megaphone,
  Percent,
  type LucideIcon,
} from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Switch } from "@/components/ui/switch"
import { Status, type Row } from "@/components/business"
import { request } from "@/api/request"
import type { ResourceField } from "./catalog-shared"

export function ResourceToggle({
  resource,
  row,
  field,
  canEdit,
  locked,
  onSaved,
}: {
  resource: string
  row: Row
  field: string
  canEdit: boolean
  locked: boolean
  onSaved: () => void | Promise<void>
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <Switch name={`${row.name || row.title || `#${row.id}`}启停`}
          aria-label={`${row.name || row.title || `#${row.id}`}启停`}
          checked={!!row[field]}
          disabled={!canEdit || locked || busy}
          onCheckedChange={async (value) => {
            if (busy || locked || !canEdit) return
            setBusy(true)
            setError("")
            try {
              await request({
                url: `/${resource}/${row.id}/`,
                method: "PATCH",
                data: { [field]: value },
              })
              toast.success(value ? "已启用" : "已停用")
              await onSaved()
            } catch (cause: any) {
              setError(cause.message || "状态更新失败，请重试。")
            } finally {
              setBusy(false)
            }
          }}
        />
        {busy ? <Status tone="primary" label="更新中…" /> : <Status value={row[field]} />}
      </div>
      {error && (
        <p role="alert" className="max-w-56 text-xs leading-5 text-destructive">
          {error}
        </p>
      )}
    </div>
  )
}

export function SourceFormSection({
  bare,
  title,
  children,
}: {
  bare: boolean
  title: string
  children: ReactNode
}) {
  const Icon = (
    {
      基础信息: Gift,
      兑换与权益: Percent,
      库存与展示: Boxes,
      公告正文: Megaphone,
      排序与展示: Eye,
      内容信息: FileText,
      展示窗口与排序: CalendarClock,
      事件与播报模板: Megaphone,
      展示与隐私: Eye,
    } as Record<string, LucideIcon>
  )[title]
  return bare ? (
    <div className="min-w-0">{children}</div>
  ) : (
    <section className="min-w-0 rounded-xl border p-4">
      <div className="mb-4 flex items-center gap-2">
        {Icon && <Icon className="size-4 text-primary" />}
        <h3 className="text-sm font-semibold">{title}</h3>
      </div>
      {children}
    </section>
  )
}

export function SourceSwitch({
  field,
  value,
  onChange,
}: {
  field: ResourceField
  value: unknown
  onChange: (value: boolean) => void
}) {
  return (
    <label className="flex min-h-14 items-center justify-between gap-3 rounded-lg border px-4 py-3">
      <span className="text-sm font-medium">{field.label}</span>
      <Switch name={field.label}
        aria-label={field.label}
        checked={Boolean(value)}
        disabled={field.disabled}
        onCheckedChange={onChange}
      />
    </label>
  )
}

export function bossTypeNumberError(field: ResourceField, value: unknown) {
  if (value == null || value === "") {
    return field.key === "discount_rate" ? "请填写下单折扣。" : "请填写排序。"
  }
  const number = Number(value)
  if (!Number.isInteger(number) || (field.min != null && number < field.min) || (field.max != null && number > field.max)) {
    return field.key === "discount_rate" ? "下单折扣须为 1 至 100 的整数。" : "排序须为不小于 0 的整数。"
  }
  return ""
}

export function BossTypeNumberField({ field, value, onChange }: {
  field: ResourceField
  value: number | string | null | undefined
  onChange: (value: string | number) => void
}) {
  const [touched, setTouched] = useState(false)
  const id = `field-${field.key}`
  const error = touched ? bossTypeNumberError(field, value) : ""
  return (
    <div className="space-y-2">
      <Label htmlFor={id}>{field.label}<span aria-hidden="true" className="ml-1 text-destructive">*</span></Label>
      <Input
        id={id} type="number" required min={field.min} max={field.max} step={field.step} value={value ?? ""}
        aria-invalid={Boolean(error)}
        aria-describedby={error ? `${id}-help ${id}-error` : `${id}-help`}
        onChange={(event) => onChange(event.target.value === "" ? "" : event.target.valueAsNumber)}
        onBlur={() => setTouched(true)}
        onInvalid={() => setTouched(true)}
      />
      <p id={`${id}-help`} className="text-xs leading-5 text-muted-foreground">{field.hint}</p>
      {error && <p id={`${id}-error`} role="alert" className="text-xs text-destructive">{error}</p>}
    </div>
  )
}
