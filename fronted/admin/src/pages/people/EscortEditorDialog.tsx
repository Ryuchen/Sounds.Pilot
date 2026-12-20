import {
  COIN_UNIT,
  coinText,
  coinUnit,
  type CoinUnitsPerCoin,
} from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  DraftPreview,
  Field,
  MutationDialog,
  OptionPicker,
  type Row,
} from "@/components/business"
import { Input } from "@/components/ui/input"
import { amountToCoinNumber, parseRuleCoinAmount } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"
import { QualificationsEditor } from "./EscortQualificationsEditor"

export function EscortEditor({
  row,
  storeUnits,
  onClose,
  onSaved,
}: {
  row?: Row
  storeUnits: CoinUnitsPerCoin
  onClose: () => void
  onSaved: () => void
}) {
  const units: CoinUnitsPerCoin = row
    ? (row.coin_units_per_coin ?? COIN_UNIT)
    : storeUnits
  const [priceEdited, setPriceEdited] = useState(false)
  const [qualificationsEdited, setQualificationsEdited] = useState(false)
  const [form, setForm] = useState<Row>({
    username: "",
    password: "",
    display_name: "",
    gender: "UNKNOWN",
    phone: "",
    city: "",
    service_area: "",
    rank_tier: "",
    win_rate: 0,
    level: null,
    deposit_mode: "CASH",
    deposit_required: 0,
    status: "AVAILABLE",
    bio: "",
    game_categories: [],
    service_items: [],
    qualifications: [],
    ...row,
    price_per_hour_input:
      row?.price_per_hour == null
        ? ""
        : amountToCoinNumber(row.price_per_hour, units),
  })
  const [files, setFiles] = useState<Record<string, File>>({})
  function set(key: string, value: unknown) {
    setForm((old) => ({ ...old, [key]: value }))
  }
  return (
    <MutationDialog
      confirmDiscard
      contentClassName="admin-provider-editor-dialog sm:max-w-[1120px]"
      title={row ? "编辑陪玩档案" : "新增陪玩账号"}
      description="接单资格、可接游戏及服务共同决定可承接范围。已缴押金不能在资料中直接修改。"
      onClose={onClose}
      onSubmit={async () => {
        if (
          !form.display_name?.trim() ||
          (!row && (!form.username?.trim() || !form.password))
        )
          throw new Error("请填写结单昵称，新建时还须填写账号和密码。")
        if (!row && !/^1[3-9]\d{9}$/.test(String(form.phone || "").trim()))
          throw new Error("新建陪玩账号须填写可接收短信的手机号。")
        const payload: Row = row
          ? {
              display_name: form.display_name,
              gender: form.gender,
              city: form.city,
              service_area: form.service_area,
              rank_tier: form.rank_tier,
              win_rate: form.win_rate,
              level: form.level || null,
              status: form.status,
              bio: form.bio,
              recommendation_slot: Number(form.recommendation_slot) || null,
              ...(qualificationsEdited
                ? { qualifications: form.qualifications }
                : {}),
              game_categories: form.game_categories,
              service_items: form.service_items,
              ...(form.deposit_mode !== row.deposit_mode
                ? { deposit_mode: form.deposit_mode }
                : {}),
            }
          : {
              username: form.username.trim(),
              password: form.password,
              display_name: form.display_name.trim(),
              gender: form.gender,
              phone: form.phone,
              city: form.city,
              level: form.level || null,
              deposit_mode: form.deposit_mode,
              qualifications: form.qualifications,
              game_categories: form.game_categories,
              service_items: form.service_items,
            }
        payload.coin_units_per_coin = units
        if (row && priceEdited) {
          const price = form.price_per_hour_input
          if (price === "") payload.price_per_hour = null
          else {
            const rawPrice = parseRuleCoinAmount(price, units)
            if (rawPrice == null || rawPrice % (units / COIN_UNIT))
              throw new Error("请输入有效的参考时价，精确到一位小数。")
            payload.price_per_hour = rawPrice
          }
        }
        let data: Row | FormData = payload
        if (Object.keys(files).length || !row) {
          const body = new FormData()
          for (const [key, value] of Object.entries(payload)) {
            if (key === "price_per_hour" && value === null) {
              body.append(key, "")
              continue
            }
            if (value == null) continue
            if (key === "qualifications") body.append(key, JSON.stringify(value))
            else if (Array.isArray(value)) {
              if (!value.length) body.append(key, "[]")
              else value.forEach((item) => body.append(key, String(item)))
            } else body.append(key, String(value))
          }
          Object.entries(files).forEach(([key, file]) => body.append(key, file))
          data = body
        }
        await request({
          url: `/escorts/${row ? `${row.id}/` : ""}`,
          method: row ? "PATCH" : "POST",
          data,
        })
        toast.success("陪玩资料已保存")
        onSaved()
      }}
    >
      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_300px]">
        <FormSection title="档案、接单资格与资料">
          <div className="grid grid-cols-2 gap-4">
            {!row && (
              <>
                <Field
                  field={{ key: "username", label: "登录账号", required: true }}
                  value={form.username}
                  onChange={(value) => set("username", value)}
                />
                <Field
                  field={{
                    key: "password",
                    label: "初始密码",
                    type: "password",
                    required: true,
                  }}
                  value={form.password}
                  onChange={(value) => set("password", value)}
                />
              </>
            )}
            <Field
              field={{ key: "display_name", label: "结单昵称", required: true }}
              value={form.display_name}
              onChange={(value) => set("display_name", value)}
            />
            <Field
              field={{
                key: "gender",
                label: "性别",
                type: "select",
                options: [
                  ["UNKNOWN", "未知"],
                  ["MALE", "男陪"],
                  ["FEMALE", "女陪"],
                ],
              }}
              value={form.gender}
              onChange={(value) => set("gender", value)}
            />
            {!row && (
              <Field
                field={{
                  key: "phone",
                  label: "手机号（短信验证）",
                  required: true,
                }}
                value={form.phone}
                onChange={(value) => set("phone", value)}
              />
            )}
            <Field
              field={{ key: "city", label: "城市" }}
              value={form.city}
              onChange={(value) => set("city", value)}
            />
            <OptionPicker
              resource="escort-levels"
              label="陪玩等级"
              value={form.level}
              onChange={(value) => set("level", value)}
            />
            <Field
              field={{
                key: "deposit_mode",
                label: "押金模式",
                type: "select",
                options: [
                  ["CASH", "现金押金"],
                  ["EARNINGS", "单抵押金"],
                ],
              }}
              value={form.deposit_mode}
              onChange={(value) => set("deposit_mode", value)}
            />
            {row ? (
              <>
                <Field
                  field={{
                    key: "recommendation-slot",
                    label: "下单页推荐位",
                    type: "select",
                    options: [
                      ["", "不推荐"],
                      [1, "推荐位 1"],
                      [2, "推荐位 2"],
                      [3, "推荐位 3"],
                      [4, "推荐位 4"],
                    ],
                    hint: "每个位置只能配置一位陪玩，替换前先清空原位置。",
                  }}
                  value={form.recommendation_slot}
                  onChange={(value) => set("recommendation_slot", value)}
                />
                <Field
                  field={{
                    key: "status",
                    label: "接单状态",
                    type: "select",
                    options: [
                      ["AVAILABLE", "空闲"],
                      ["BUSY", "忙碌"],
                      ["OFFLINE", "离线"],
                    ],
                  }}
                  value={form.status}
                  onChange={(value) => set("status", value)}
                />
                <Field
                  field={{
                    key: "price_per_hour_input",
                    label: coinText("参考时价（浪花）"),
                    type: "number",
                    min: 0,
                    step: 0.1,
                    hint: "留空表示未设置。",
                  }}
                  value={form.price_per_hour_input}
                  onChange={(value) => {
                    setPriceEdited(true)
                    set("price_per_hour_input", value)
                  }}
                />
                <Field
                  field={{ key: "rank_tier", label: "游戏段位" }}
                  value={form.rank_tier}
                  onChange={(value) => set("rank_tier", value)}
                />
                <Field
                  field={{
                    key: "win_rate",
                    label: "胜率（%）",
                    type: "number",
                    min: 0,
                    max: 100,
                  }}
                  value={form.win_rate}
                  onChange={(value) => set("win_rate", value)}
                />
                <Field
                  field={{ key: "service_area", label: "服务区域" }}
                  value={form.service_area}
                  onChange={(value) => set("service_area", value)}
                />
              </>
            ) : null}
            <div className="col-span-2">
              <OptionPicker
                resource="game-categories"
                label="可接游戏"
                multiple
                value={form.game_categories}
                onChange={(value) => set("game_categories", value)}
              />
            </div>
            <div className="col-span-2">
              <OptionPicker
                resource="service-items"
                label="可接服务"
                multiple
                value={form.service_items}
                onChange={(value) => set("service_items", value)}
              />
            </div>
            <div className="col-span-2">
              <QualificationsEditor
                value={form.qualifications}
                onChange={(value) => {
                  setQualificationsEdited(true)
                  set("qualifications", value)
                }}
              />
            </div>
            {[
              ["avatar", "形象头像"],
              ["intro_video", "介绍视频"],
              ["cheat_proof", "防作弊凭证"],
            ].map(([key = "", label]) => (
              <div key={key} className="space-y-2">
                <Label htmlFor={`escort-file-${key}`}>{label}</Label>
                <Input
                  id={`escort-file-${key}`}
                  type="file"
                  accept={key === "intro_video" ? "video/*" : "image/*"}
                  onChange={(event) => {
                    const picked = event.target.files?.[0]
                    if (picked) setFiles((old) => ({ ...old, [key]: picked }))
                  }}
                />
              </div>
            ))}
            {row && (
              <div className="col-span-2">
                <Field
                  field={{ key: "bio", label: "个人介绍", type: "textarea" }}
                  value={form.bio}
                  onChange={(value) => set("bio", value)}
                />
              </div>
            )}
          </div>
        </FormSection>
        <DraftPreview
          title={form.display_name}
          subtitle={form.bio}
          image={row?.avatar_url}
          fields={[
            ["登录账号", form.username || "—"],
            [
              "接单状态",
              { AVAILABLE: "空闲", BUSY: "忙碌", OFFLINE: "离线" }[
                form.status as "AVAILABLE"
              ] || "未设置",
            ],
            [
              "押金方式",
              form.deposit_mode === "CASH" ? "现金押金" : "单抵押金",
            ],
            [
              "参考时价",
              form.price_per_hour_input === ""
                ? "—"
                : `${Math.floor(form.price_per_hour_input)} ${coinUnit()}`,
            ],
          ]}
        />
      </div>
    </MutationDialog>
  )
}
