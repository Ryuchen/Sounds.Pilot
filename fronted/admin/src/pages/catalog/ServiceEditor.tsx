import { useState } from "react"
import { toast } from "sonner"
import type { CoinUnitsPerCoin } from "@pilot/shared"
import RichTextEditor from "@/components/RichTextEditor"
import { Label } from "@pilot/shared/ui"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Field,
  MutationDialog,
  OptionPicker,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { SourceSwitch } from "./CatalogFormControls"
import {
  ServiceEditorContentExtras,
  ServiceEditorPreview,
} from "./ServiceEditorContentExtras"
import {
  buildServiceSubmitPayload,
  createInitialServiceForm,
  getServiceEditorFieldsByTab,
} from "./service-editor-fields"

export function ServiceEditor({
  row,
  priceUnits,
  locked,
  onClose,
  onSaved,
}: {
  row: Row
  priceUnits: CoinUnitsPerCoin
  locked: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [units] = useState<CoinUnitsPerCoin>(() => row.coin_units_per_coin ?? priceUnits)
  const [form, setForm] = useState<Row>(() => createInitialServiceForm(row, units))
  const [initialDraft] = useState(() => JSON.stringify(form))
  const [tab, setTab] = useState("main")
  const [uploading, setUploading] = useState(false)
  const [optionReady, setOptionReady] = useState<Record<string, boolean>>({})
  function set(key: string, value: any) {
    setForm((old) => ({ ...old, [key]: value }))
  }
  const fieldsByTab = getServiceEditorFieldsByTab()
  return (
    <MutationDialog
      dirty={JSON.stringify(form) !== initialDraft}
      confirmDiscard
      contentClassName="sm:max-w-4xl"
      readOnly={locked}
      title={row.id ? "编辑服务套餐" : "新增服务套餐"}
      description="配置商品、价格、接单范围与展示规则。"
      onClose={onClose}
      disabled={
        uploading ||
        (fieldsByTab[tab] || [])
          .filter((field) => field.resource)
          .some((field) => optionReady[field.key] === false)
      }
      onSubmit={async () => {
        const payload = buildServiceSubmitPayload(form, units)
        await request({
          url: `/service-items/${row.id ? `${row.id}/` : ""}`,
          method: row.id ? "PATCH" : "POST",
          data: payload,
        })
        toast.success("商品已保存")
        onSaved()
      }}
    >
      <div className="admin-source-editor space-y-5">
        <div className="min-w-0 space-y-4">
          <Tabs value={tab} onValueChange={setTab}>
            <TabsList className="grid h-11 w-full grid-cols-3">
              <TabsTrigger value="main">基础与价格</TabsTrigger>
              <TabsTrigger value="pricing">抽成与权益</TabsTrigger>
              <TabsTrigger value="content">展示与规则</TabsTrigger>
            </TabsList>
          </Tabs>
          <div className="grid grid-cols-2 gap-4">
            {(fieldsByTab[tab] || []).map((field) => (
              <div key={field.key} className={field.full ? "col-span-2" : ""}>
                {field.richText ? (
                  <div className="space-y-2">
                    <Label>{field.label}</Label>
                    <RichTextEditor
                      value={form[field.key] || ""}
                      label={field.label}
                      onChange={(value) => set(field.key, value)}
                      uploadPath="/catalog-image/"
                      onUploading={setUploading}
                    />
                  </div>
                ) : field.resource ? (
                  <OptionPicker
                    resource={field.resource}
                    endpoint={field.optionPath}
                    label={field.label}
                    value={form[field.key]}
                    onChange={(value) => set(field.key, value)}
                    onAvailabilityChange={(ready) =>
                      setOptionReady((old) =>
                        old[field.key] === ready
                          ? old
                          : { ...old, [field.key]: ready }
                      )
                    }
                  />
                ) : field.type === "boolean" ? (
                  <SourceSwitch
                    field={field}
                    value={form[field.key]}
                    onChange={(value) => set(field.key, value)}
                  />
                ) : (
                  <Field
                    field={field}
                    value={form[field.key]}
                    onChange={(value) => set(field.key, value)}
                  />
                )}
              </div>
            ))}
          </div>
          {tab === "content" && (
            <ServiceEditorContentExtras
              form={form}
              uploading={uploading}
              setUploading={setUploading}
              setField={set}
            />
          )}
        </div>
        {tab === "content" && <ServiceEditorPreview form={form} />}
      </div>
    </MutationDialog>
  )
}
