import type { Dispatch, SetStateAction } from "react"
import CatalogImage from "@/components/CatalogImage"
import RichTextEditor from "@/components/RichTextEditor"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Switch } from "@/components/ui/switch"
import { Field, OptionPicker, type Row } from "@/components/business"
import { request } from "@/api/request"
import { couponAmountFields } from "@/lib/coupon-amounts"
import { BossTypeNumberField, SourceSwitch } from "./CatalogFormControls"
import type { ResourceField, ResourceSpec } from "./catalog-shared"

export function ResourceEditorField({
  spec,
  field,
  initial,
  form,
  setForm,
  unlimitedStock,
  setUnlimitedStock,
  files,
  setFiles,
  uploading,
  setUploading,
  setUploadError,
  setOptionReady,
  setEditedCouponAmounts,
  canEditService,
}: {
  spec: ResourceSpec
  field: ResourceField
  initial: Row
  form: Row
  setForm: Dispatch<SetStateAction<Row>>
  unlimitedStock: boolean
  setUnlimitedStock: (value: boolean) => void
  files: Record<string, File>
  setFiles: Dispatch<SetStateAction<Record<string, File>>>
  uploading: boolean
  setUploading: (value: boolean) => void
  setUploadError: (value: string) => void
  setOptionReady: Dispatch<SetStateAction<Record<string, boolean>>>
  setEditedCouponAmounts: Dispatch<SetStateAction<ReadonlySet<string>>>
  canEditService: boolean
}) {
  return (
    <div
      className={
        field.full || (spec.resource === "gameplays" && field.key === "kind")
          ? "col-span-2"
          : ""
      }
    >
      {spec.resource === "club-rewards" && field.key === "stock" ? (
        <div className="rounded-lg border p-3">
          <div className="flex items-center justify-between gap-3">
            <Label>不限库存</Label>
            <Switch name="不限库存"
              aria-label="不限库存"
              checked={unlimitedStock}
              onCheckedChange={(value) => {
                setUnlimitedStock(value)
                setForm((old) => ({
                  ...old,
                  stock: value ? null : (initial.stock ?? 0),
                }))
              }}
            />
          </div>
          {!unlimitedStock && (
            <div className="mt-3">
              <Field
                field={{ ...field, label: "可兑换库存" }}
                value={form.stock}
                onChange={(value) =>
                  setForm((old) => ({ ...old, stock: value }))
                }
              />
            </div>
          )}
        </div>
      ) : spec.resource === "gameplays" && field.key === "kind" ? (
        <div className="space-y-2">
          <Label>玩法类型</Label>
          <div
            className="grid grid-cols-2 gap-3"
            role="radiogroup"
            aria-label="玩法类型"
          >
            {[
              ["STANDARD", "普通玩法", "按目录组织服务商品"],
              ["ROULETTE", "转盘单", "每单确定一个服务目标"],
            ].map(([value, label, detail]) => (
              <label
                key={value}
                className={`flex min-h-16 items-center gap-3 rounded-xl border p-3 ${form.kind === value ? "border-primary bg-primary/5" : ""} ${Number(initial.service_count) > 0 ? "cursor-not-allowed opacity-60" : "cursor-pointer"}`}
              >
                <input
                  type="radio"
                  name="gameplay-kind"
                  value={value}
                  checked={form.kind === value}
                  disabled={Number(initial.service_count) > 0}
                  onChange={() =>
                    setForm((old) => ({
                      ...old,
                      kind: value,
                    }))
                  }
                  className="size-4 shrink-0 accent-primary"
                />
                <span>
                  <span className="block text-sm font-medium">
                    {label}
                  </span>
                  <span className="mt-1 block text-[11px] text-muted-foreground">
                    {detail}
                  </span>
                </span>
              </label>
            ))}
          </div>
          {Number(initial.service_count) > 0 && (
            <p className="text-[11px] text-muted-foreground">
              已关联 {initial.service_count} 个商品，类型已锁定。
            </p>
          )}
        </div>
      ) : field.file ? (
        <div className="space-y-2">
          <Label>{field.label}</Label>
          <Input
            type="file"
            accept="image/*"
            aria-label={field.label}
            onChange={(event) => {
              const file = event.target.files?.[0]
              if (file)
                setFiles((old) => ({
                  ...old,
                  [field.file!]: file,
                }))
            }}
          />
          {form[field.key] && (
            <CatalogImage
              src={form[field.key]}
              alt={`${field.label}当前图片`}
              className="max-h-24 rounded-lg object-contain"
            />
          )}
          {files[field.file] && (
            <p className="text-xs text-muted-foreground">
              待保存：{files[field.file]?.name}
            </p>
          )}
        </div>
      ) : field.richText ? (
        <div className="space-y-2">
          <Label>{field.label}</Label>
          <RichTextEditor
            label={field.label}
            value={form[field.key] || ""}
            onChange={(value) =>
              setForm((old) => ({
                ...old,
                [field.key]: value,
              }))
            }
            uploadPath={
              spec.permission === "engagement"
                ? "/club-content-image/"
                : canEditService
                  ? "/catalog-image/"
                  : undefined
            }
            onUploading={setUploading}
          />
        </div>
      ) : field.resource ? (
        <OptionPicker
          resource={field.resource}
          endpoint={field.optionPath}
          label={field.label}
          value={form[field.key]}
          keyField={field.optionKey || "id"}
          multiple={field.multiple}
          onAvailabilityChange={(ready) =>
            setOptionReady((old) =>
              old[field.key] === ready
                ? old
                : { ...old, [field.key]: ready }
            )
          }
          onChange={(value) =>
            setForm((old) => ({ ...old, [field.key]: value }))
          }
        />
      ) : spec.resource === "boss-types" && field.type === "number" ? (
        <BossTypeNumberField
          field={field}
          value={form[field.key]}
          onChange={(value) => setForm((old) => ({ ...old, [field.key]: value }))}
        />
      ) : field.type === "boolean" ? (
        <SourceSwitch
          field={field}
          value={form[field.key]}
          onChange={(value) =>
            setForm((old) => ({ ...old, [field.key]: value }))
          }
        />
      ) : (
        <Field
          field={field}
          value={form[field.key]}
          onChange={(value) => {
            if (spec.resource === "coupons" && couponAmountFields.some(key => key === field.key)) {
              setEditedCouponAmounts(old => new Set(old).add(field.key))
            }
            if (spec.resource === "achievements" && field.key === "metric") {
              setForm(old => old.metric === value ? old : { ...old, metric: value, target: "" })
              return
            }
            setForm((old) => ({ ...old, [field.key]: value }))
          }}
        />
      )}
      {field.upload && (
        <div className="mt-2 space-y-2">
          <Input
            type="file"
            accept="image/*"
            aria-label={`上传${field.label}`}
            disabled={uploading}
            onChange={async (event) => {
              const file = event.target.files?.[0]
              if (!file) return
              setUploading(true)
              setUploadError("")
              try {
                const body = new FormData()
                body.append("image", file)
                const result = await request<Row>({
                  url:
                    spec.permission === "engagement"
                      ? "/club-content-image/"
                      : "/catalog-image/",
                  method: "POST",
                  data: body,
                })
                setForm((old) => ({
                  ...old,
                  [field.key]: result.data.url,
                }))
              } catch (cause: any) {
                setUploadError(cause.message)
              } finally {
                setUploading(false)
              }
            }}
          />
          {form[field.key] && (
            <CatalogImage
              src={form[field.key]}
              alt={`${field.label}预览`}
              className="max-h-32 max-w-full rounded border object-contain"
            />
          )}
        </div>
      )}
    </div>
  )
}
