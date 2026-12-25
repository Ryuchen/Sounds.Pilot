import { useState } from "react"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import CatalogRichContent from "@/components/CatalogRichContent"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  DraftPreview,
  Feedback,
  MutationDialog,
  textValue,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import { couponAmountFields, couponAmountPayload } from "@/lib/coupon-amounts"
import { parseRuleCoinAmount, pilotCoinToAmount } from "@/lib/format"
import { bossTypeNumberError, SourceFormSection } from "./CatalogFormControls"
import { ResourceEditorField } from "./ResourceEditorField"
import { ResourcePreview } from "./ResourcePreview"
import type { ResourceField, ResourceSpec } from "./catalog-shared"

const RESOURCE_EDITOR_SECTIONS: Record<string, Array<[string, string[]]>> = {
  "club-rewards": [
    [
      "基础信息",
      ["name", "code", "kind", "audience", "image_url", "description"],
    ],
    [
      "兑换与权益",
      [
        "point_cost",
        "vip_quota_kind",
        "balance_amount",
        "point_value",
        "duration_days",
        "duration_months",
        "highlighted",
        "service",
      ],
    ],
    ["库存与展示", ["stock", "sort_order", "is_active", "in_shop"]],
  ],
  gameplays: [
    [
      "入口与展示",
      [
        "name",
        "code",
        "kind",
        "subtitle",
        "theme",
        "sort_order",
        "cover_url",
        "is_active",
      ],
    ],
    ["规则与图文详情", ["rules", "details_html"]],
  ],
  "escort-levels": [
    [
      "等级配置",
      ["name", "commission_rate", "remark", "sort_order", "is_active"],
    ],
  ],
  announcements: [
    ["公告正文", ["title", "content"]],
    ["排序与展示", ["sort_order", "is_pinned", "is_active"]],
  ],
  "club-content": [
    ["内容信息", ["title", "code", "kind", "image_url", "content"]],
    ["展示窗口与排序", ["starts_at", "ends_at", "sort_order", "is_active"]],
  ],
  "broadcast-rules": [
    ["事件与播报模板", ["kind", "template"]],
    [
      "展示与隐私",
      ["visible_hours", "mask_nickname", "sort_order", "enabled"],
    ],
  ],
}

export function ResourceEditor({
  spec,
  initial,
  locked = false,
  onClose,
  onSaved,
}: {
  spec: ResourceSpec
  initial: Row
  locked?: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({ ...initial })
  const [initialDraft] = useState(() => JSON.stringify(form))
  const [editedCouponAmounts, setEditedCouponAmounts] = useState<ReadonlySet<string>>(() => new Set())
  const [entryTab, setEntryTab] = useState("entry")
  const [unlimitedStock, setUnlimitedStock] = useState(
    initial.stock == null || initial.stock === ""
  )
  const [files, setFiles] = useState<Record<string, File>>({})
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState("")
  const [optionReady, setOptionReady] = useState<Record<string, boolean>>({})
  const auth = useAdminAuth()
  const fieldVisible = (field: ResourceField) =>
    spec.resource !== "club-rewards" ||
    ((field.key !== "balance_amount" || form.kind === "BALANCE") &&
      (field.key !== "point_value" || form.kind === "POINTS") &&
      (field.key !== "service" || form.kind === "SERVICE") &&
      (field.key !== "highlighted" || form.kind === "TAG"))
  const configured = RESOURCE_EDITOR_SECTIONS[spec.resource] || [
    ["内容与展示配置", spec.fields.map((field) => field.key)],
  ]
  const groupedKeys = new Set(configured.flatMap(([, keys]) => keys))
  const groups = [
    ...configured,
    ...(spec.fields.some((field) => !groupedKeys.has(field.key))
      ? [
          [
            "其他业务配置",
            spec.fields
              .filter((field) => !groupedKeys.has(field.key))
              .map((field) => field.key),
          ] as [string, string[]],
        ]
      : []),
  ]
  return (
    <MutationDialog
      dirty={JSON.stringify(form) !== initialDraft || editedCouponAmounts.size > 0}
      confirmDiscard
      contentClassName={
        spec.resource === "escort-levels"
          ? "sm:max-w-2xl"
          : spec.resource === "gameplays"
            ? "sm:max-w-4xl"
            : spec.resource === "club-rewards"
              ? "sm:max-w-6xl"
              : "sm:max-w-5xl"
      }
      title={`${initial.id ? "编辑" : "新增"}${spec.title}`}
      description="核对配置内容、适用范围与启用状态后保存。"
      onClose={onClose}
      disabled={
        uploading ||
        locked ||
        spec.fields
          .filter((field) => field.resource && fieldVisible(field))
          .some((field) => optionReady[field.key] === false)
      }
      readOnly={locked}
      onSubmit={async () => {
        if (
          spec.resource === "club-rewards" &&
          !unlimitedStock &&
          (form.stock === "" ||
            !Number.isInteger(Number(form.stock)) ||
            Number(form.stock) < 0)
        )
          throw new Error("请填写不小于 0 的整数库存。")
        const data: Row = {}
        for (const field of spec.fields) {
          if (field.file) continue
          const value = form[field.key]
          if (spec.resource === "boss-types" && field.type === "number") {
            const error = bossTypeNumberError(field, value)
            if (error) throw new Error(error)
          }
          if (
            field.required &&
            (value == null ||
              value === "" ||
              (Array.isArray(value) && !value.length))
          )
            throw new Error(`请填写${field.label}`)
          if (
            field.type === "number" &&
            value !== "" &&
            value != null &&
            (!Number.isFinite(Number(value)) ||
              (field.min !== undefined && Number(value) < field.min) ||
              (field.max !== undefined && Number(value) > field.max))
          )
            throw new Error(`请检查${field.label}的数值范围`)
          data[field.key] =
            value ??
            (field.type === "boolean" ? false : field.multiple ? [] : "")
        }
        if (spec.moneyInStoreUnit) {
          const units = initial.coin_units_per_coin
          if (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT) throw new Error("门店金额单位待核对，请刷新列表。")
          for (const key of spec.money || []) {
            const amount = parseRuleCoinAmount(data[key] === "" ? 0 : data[key], units)
            if (amount === undefined || amount % (units / COIN_UNIT)) throw new Error("请按档位支持的精度填写金额。")
            data[key] = amount
          }
          data.coin_units_per_coin = units
        } else {
          for (const key of spec.money || []) data[key] = pilotCoinToAmount(data[key])
        }
        const submitted = spec.resource === "coupons" ? couponAmountPayload(data, initial, editedCouponAmounts) : data
        const payload = spec.transform ? spec.transform(submitted, form) : submitted
        let body: Row | FormData = payload
        if (Object.keys(files).length) {
          const multipart = new FormData()
          for (const [key, value] of Object.entries(payload))
            multipart.append(
              key,
              typeof value === "object"
                ? JSON.stringify(value)
                : String(value ?? "")
            )
          for (const [key, file] of Object.entries(files))
            multipart.append(key, file)
          body = multipart
        }
        await request({
          url: `/${spec.resource}/${initial.id ? `${initial.id}/` : ""}`,
          method: initial.id ? "PATCH" : "POST",
          data: body,
        })
        onSaved()
      }}
    >
      {spec.resource === "gameplays" && (
        <Tabs value={entryTab} onValueChange={setEntryTab}>
          <TabsList className="grid h-11 w-full grid-cols-2">
            <TabsTrigger value="entry">入口与展示</TabsTrigger>
            <TabsTrigger value="content">规则与详情</TabsTrigger>
          </TabsList>
        </Tabs>
      )}
      <div
        data-resource={spec.resource}
        className={`admin-source-editor grid items-start gap-6 ${spec.resource === "escort-levels" ? "" : spec.resource === "gameplays" ? (entryTab === "entry" ? "md:grid-cols-[minmax(0,1fr)_250px]" : "") : spec.resource === "club-rewards" ? "xl:grid-cols-[minmax(0,1fr)_290px]" : "lg:grid-cols-[minmax(0,1fr)_310px]"}`}
      >
        <div className="space-y-5">
          {groups
            .filter(
              ([title]) =>
                spec.resource !== "gameplays" ||
                (entryTab === "content"
                  ? title === "规则与图文详情"
                  : title !== "规则与图文详情")
            )
            .map(([title, keys]) => (
              <SourceFormSection
                key={title}
                bare={["gameplays", "escort-levels"].includes(spec.resource)}
                title={title}
              >
                <div className="grid grid-cols-2 gap-4">
                  {keys
                    .map((key) =>
                      spec.fields.find((field) => field.key === key)
                    )
                    .filter((field): field is ResourceField => Boolean(field))
                    .filter(fieldVisible)
                    .map((field) => (
                      <ResourceEditorField
                        key={field.key}
                        spec={spec}
                        field={
                          spec.resource === "coupons" &&
                          couponAmountFields.some((key) => key === field.key)
                            ? {
                                ...field,
                                step: 0.1,
                              }
                            : field
                        }
                        initial={initial}
                        form={form}
                        setForm={setForm}
                        unlimitedStock={unlimitedStock}
                        setUnlimitedStock={setUnlimitedStock}
                        files={files}
                        setFiles={setFiles}
                        uploading={uploading}
                        setUploading={setUploading}
                        setUploadError={setUploadError}
                        setOptionReady={setOptionReady}
                        setEditedCouponAmounts={setEditedCouponAmounts}
                        canEditService={auth.hasPerm("service:edit")}
                      />
                    ))}
                </div>
                {spec.resource === "club-rewards" && title === "库存与展示" && (
                  <div className="mt-4 rounded-lg border bg-muted/20 p-3">
                    <p className="text-xs text-muted-foreground">已兑换数量</p>
                    <p className="mt-2 text-2xl font-semibold tabular-nums">
                      {initial.redeemed_count ?? 0}
                    </p>
                  </div>
                )}
              </SourceFormSection>
            ))}
        </div>
        {spec.resource === "escort-levels" ? null : spec.resource ===
            "gameplays" && entryTab === "content" ? (
          <div className="rounded-xl border bg-muted/40 p-4">
            <p className="text-xs font-medium">详情内容预览</p>
            <CatalogRichContent
              className="rich-document mt-3 text-sm leading-7 break-words text-muted-foreground"
              html={form.details_html || "暂无通用详情"}
            />
          </div>
        ) : [
            "gameplays",
            "announcements",
            "club-content",
            "club-rewards",
            "broadcast-rules",
          ].includes(spec.resource) ? (
          <ResourcePreview spec={spec} form={form} />
        ) : (
          <DraftPreview
            title={form.name || form.title || spec.title}
            subtitle={form.subtitle || form.description || form.remark}
            image={form.cover_url || form.image_url || form.icon_url}
            fields={spec.fields
              .filter(
                (field) =>
                  !field.full &&
                  !field.file &&
                  !field.resource &&
                  field.type !== "password"
              )
              .slice(0, 7)
              .map((field) => [
                field.label,
                field.options?.find(
                  ([value]) => String(value) === String(form[field.key])
                )?.[1] || textValue(form[field.key]),
              ])}
          >
            {spec.fields
              .filter((field) => field.richText)
              .map((field) => (
                <CatalogRichContent
                  key={field.key}
                  className="rich-document text-sm leading-6"
                  html={form[field.key] || ""}
                />
              ))}
          </DraftPreview>
        )}
      </div>
      <Feedback message={uploadError} />
    </MutationDialog>
  )
}
