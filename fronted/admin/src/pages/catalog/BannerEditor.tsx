import { useEffect, useState } from "react"
import { toast } from "sonner"
import CatalogImage from "@/components/CatalogImage"
import { Badge } from "@/components/ui/badge"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import {
  Feedback,
  Field,
  FormSection,
  MutationDialog,
  OptionPicker,
  Status,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { enumLabel } from "@/lib/labels"
import { activeField, bannerLinkTypes, sortField } from "./catalog-shared"

export function BannerEditor({
  row,
  locked,
  onClose,
  onSaved,
}: {
  row: Row
  locked: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({ ...row })
  const [initialDraft] = useState(() => JSON.stringify(form))
  const [file, setFile] = useState<File | null>(null)
  const [preview, setPreview] = useState(row.image_url || "")
  const [error, setError] = useState("")
  const [targetReady, setTargetReady] = useState(false)
  useEffect(
    () => () => {
      if (preview.startsWith("blob:")) URL.revokeObjectURL(preview)
    },
    [preview]
  )
  const resource = (
    {
      PRODUCT: "service-items",
      ANNOUNCEMENT: "announcements",
      GAMEPLAY: "gameplays",
      CONTENT: "club-content",
    } as Row
  )[form.link_type]
  return (
    <MutationDialog
      dirty={JSON.stringify(form) !== initialDraft || !!file}
      confirmDiscard
      contentClassName="sm:max-w-5xl"
      readOnly={locked}
      title={row.id ? "编辑轮播" : "新增轮播"}
      description="上传标准尺寸图片，并选择真实业务目标。"
      onClose={onClose}
      disabled={(!row.id && !file) || !!error || (!!resource && !targetReady)}
      onSubmit={async () => {
        if (form.link_type !== "NONE" && !form.link_value)
          throw new Error("请选择跳转目标或填写链接。")
        const body = new FormData()
        if (file) body.append("image", file)
        for (const key of [
          "title",
          "link_type",
          "link_value",
          "sort_order",
          "is_active",
        ])
          body.append(key, String(form[key] ?? ""))
        const result = await request<Row>({
          url: `/banners/${row.id ? `${row.id}/` : ""}`,
          method: row.id ? "PATCH" : "POST",
          data: body,
        })
        if (result.data.link_available === false)
          toast.warning("轮播已保存，但目标当前不可用，请核对或停用")
        else toast.success("轮播已保存")
        onSaved()
      }}
    >
      <div className="admin-source-editor grid gap-6 lg:grid-cols-[minmax(0,1fr)_290px]">
        <FormSection title="图片与跳转配置">
          <div className="space-y-4">
            <Field
              field={{ key: "banner-title", label: "标题" }}
              value={form.title}
              onChange={(value) => setForm((old) => ({ ...old, title: value }))}
            />
            <div className="space-y-2">
              <Label htmlFor="banner-image">轮播图片（750 × 320 像素）</Label>
              <Input
                id="banner-image"
                type="file"
                accept="image/*"
                onChange={async (event) => {
                  const selected = event.target.files?.[0]
                  if (!selected) return
                  const url = URL.createObjectURL(selected)
                  const image = new Image()
                  image.onload = () => {
                    if (
                      image.naturalWidth !== 750 ||
                      image.naturalHeight !== 320
                    ) {
                      setError(
                        `图片尺寸须为 750 × 320，当前为 ${image.naturalWidth} × ${image.naturalHeight}`
                      )
                      URL.revokeObjectURL(url)
                      setFile(null)
                      return
                    }
                    setError("")
                    setFile(selected)
                    setPreview(url)
                  }
                  image.onerror = () => {
                    setError("图片无法读取，请重新选择。")
                    URL.revokeObjectURL(url)
                  }
                  image.src = url
                }}
              />
              {preview && (
                <CatalogImage
                  src={preview}
                  alt="轮播图片预览"
                  className="max-h-40 rounded-lg border object-contain"
                />
              )}
            </div>
            <Feedback message={error} />
            <Field
              field={{
                key: "link_type",
                label: "跳转类型",
                type: "select",
                options: bannerLinkTypes,
              }}
              value={form.link_type}
              onChange={(value) =>
                setForm((old) => ({ ...old, link_type: value, link_value: "" }))
              }
            />
            {resource ? (
              <OptionPicker
                resource={resource}
                label="跳转目标"
                value={form.link_value}
                onAvailabilityChange={setTargetReady}
                onChange={(value) =>
                  setForm((old) => ({
                    ...old,
                    link_value: value ? String(value) : "",
                  }))
                }
              />
            ) : form.link_type === "PAGE" ? (
              <Field
                field={{
                  key: "banner-page",
                  label: "业务入口",
                  type: "select",
                  options: [
                    ["catalog", "服务商城"],
                    ["companions", "陪玩列表"],
                    ["gifts", "礼物单"],
                    ["coupons", "领券中心"],
                    ["checkin", "每日签到"],
                    ["points", "积分好礼"],
                    ["membership", "会员中心"],
                    ["support", "联系客服"],
                  ],
                }}
                value={form.link_value}
                onChange={(value) =>
                  setForm((old) => ({ ...old, link_value: value }))
                }
              />
            ) : (
              form.link_type !== "NONE" && (
                <Field
                  field={{
                    key: "link_value",
                    label:
                      form.link_type === "URL"
                        ? "完整 HTTPS 链接"
                        : "业务入口标识",
                  }}
                  value={form.link_value}
                  onChange={(value) =>
                    setForm((old) => ({ ...old, link_value: value }))
                  }
                />
              )
            )}
            <div className="grid grid-cols-2 gap-4">
              <Field
                field={sortField}
                value={form.sort_order}
                onChange={(value) =>
                  setForm((old) => ({ ...old, sort_order: value }))
                }
              />
              <Field
                field={activeField}
                value={form.is_active}
                onChange={(value) =>
                  setForm((old) => ({ ...old, is_active: value }))
                }
              />
            </div>
          </div>
        </FormSection>
        <aside className="space-y-3">
          <p className="text-xs font-medium text-muted-foreground">
            老板端轮播预览
          </p>
          <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
            <div className="relative aspect-[750/320] bg-[#10285b]">
              {preview ? (
                <CatalogImage
                  src={preview}
                  alt="轮播预览"
                  className="size-full object-cover"
                />
              ) : (
                <div className="grid h-full place-items-center p-6 text-center text-xs text-blue-100/60">
                  选择图片后预览实际比例
                </div>
              )}
            </div>
            <div className="space-y-3 p-4">
              <p className="line-clamp-2 min-h-10 text-sm leading-5 font-medium">
                {form.title || "无标题 Banner"}
              </p>
              <div className="flex flex-wrap gap-2">
                <Badge variant="outline">{enumLabel(form.link_type)}</Badge>
                <Status
                  value={form.is_active}
                  label={form.is_active ? "启用" : "停用"}
                />
              </div>
              <p className="text-[11px] leading-5 break-words text-muted-foreground">
                {form.link_value || "不跳转"}
              </p>
            </div>
          </div>
        </aside>
      </div>
    </MutationDialog>
  )
}
