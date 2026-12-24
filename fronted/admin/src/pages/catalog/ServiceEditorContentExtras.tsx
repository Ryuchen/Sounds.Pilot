import { toast } from "sonner"
import { coinUnit } from "@pilot/shared"
import CatalogImage from "@/components/CatalogImage"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { DraftPreview, Field, FormSection, type Row } from "@/components/business"
import { request } from "@/api/request"

export function ServiceEditorContentExtras({
  form,
  uploading,
  setUploading,
  setField,
}: {
  form: Row
  uploading: boolean
  setUploading: (value: boolean) => void
  setField: (key: string, value: unknown) => void
}) {
  return (
    <>
      <div className="space-y-2">
        <Label>上传封面（最大 10MB）</Label>
        <Input
          type="file"
          accept="image/*"
          disabled={uploading}
          onChange={async (event) => {
            const file = event.target.files?.[0]
            if (!file) return
            setUploading(true)
            try {
              const data = new FormData()
              data.append("image", file)
              setField(
                "cover_url",
                (
                  await request<{ url: string }>({
                    url: "/catalog-image/",
                    method: "POST",
                    data,
                  })
                ).data.url
              )
            } catch (cause: any) {
              toast.error(cause.message)
            } finally {
              setUploading(false)
            }
          }}
        />
        {form.cover_url && (
          <CatalogImage
            src={form.cover_url}
            alt="商品封面预览"
            className="max-h-32 rounded-lg object-contain"
          />
        )}
      </div>
      {[
        ["rules_images", "规则配图地址，每行一张"],
        ["introduction_images", "介绍配图地址，每行一张"],
        ["images", "商品图片地址，每行一张"],
        ["highlights", "商品亮点，每行一条"],
      ].map(([key = "", label = ""]) => (
        <Field
          key={key}
          field={{ key, label, type: "textarea" }}
          value={(form[key] || []).join("\n")}
          onChange={(value) =>
            setField(
              key,
              value
                .split("\n")
                .map((item: string) => item.trim())
                .filter(Boolean)
            )
          }
        />
      ))}
      <FormSection title="转盘奖池">
        <div className="space-y-3">
          {form.roulette_pool.map((prize: Row, index: number) => (
            <div
              key={index}
              className="grid grid-cols-[1fr_1fr_80px_auto] gap-2"
            >
              <Input
                aria-label={`奖项 ${index + 1} 名称`}
                value={prize.name}
                onChange={(event) =>
                  setField(
                    "roulette_pool",
                    form.roulette_pool.map((p: Row, i: number) =>
                      i === index ? { ...p, name: event.target.value } : p
                    )
                  )
                }
              />
              <Input
                aria-label={`奖项 ${index + 1} 说明`}
                value={prize.description}
                onChange={(event) =>
                  setField(
                    "roulette_pool",
                    form.roulette_pool.map((p: Row, i: number) =>
                      i === index
                        ? { ...p, description: event.target.value }
                        : p
                    )
                  )
                }
              />
              <Input
                aria-label={`奖项 ${index + 1} 权重`}
                type="number"
                min="1"
                step="1"
                value={prize.weight}
                onChange={(event) =>
                  setField(
                    "roulette_pool",
                    form.roulette_pool.map((p: Row, i: number) =>
                      i === index
                        ? { ...p, weight: Number(event.target.value) }
                        : p
                    )
                  )
                }
              />
              <Button
                type="button"
                variant="ghost"
                onClick={() =>
                  setField(
                    "roulette_pool",
                    form.roulette_pool.filter(
                      (_: any, i: number) => i !== index
                    )
                  )
                }
              >
                移除
              </Button>
            </div>
          ))}
          <Button
            type="button"
            variant="outline"
            onClick={() =>
              setField("roulette_pool", [
                ...form.roulette_pool,
                { name: "", description: "", weight: 1 },
              ])
            }
          >
            添加转盘奖项
          </Button>
        </div>
      </FormSection>
    </>
  )
}

export function ServiceEditorPreview({ form }: { form: Row }) {
  return (
    <details className="rounded-lg border p-4">
      <summary className="cursor-pointer text-sm font-medium">
        商品展示预览
      </summary>
      <div className="mt-4 max-w-sm">
        <DraftPreview
          title={form.name}
          subtitle={form.description || form.rules}
          image={form.cover_url}
          fields={[
            [
              "价格",
              String(form.price_input) +
                ` ${coinUnit()} / ` +
                (form.price_unit || "份"),
            ],
            [
              "计价人数",
              String(form.billing_provider_count || 1) + " 人",
            ],
            ["商品状态", form.is_active ? "启用" : "停用"],
          ]}
        />
      </div>
    </details>
  )
}
