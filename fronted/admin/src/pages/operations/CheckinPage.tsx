import { useState } from "react"
import { COIN_UNIT, coinText, coinUnit, type CoinUnitsPerCoin } from "@pilot/shared"
import { toast } from "sonner"
import { request } from "@/api/request"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  useList,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { ListFilter } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import {
  amountToCoinNumber,
  amountToPilotCoin,
  formatDateTime,
  parseRuleCoinAmount,
} from "@/lib/format"
import { ResourcePage, SourceDirectoryCard, SourcePageHeader, type ResourceSpec } from "@/pages/Catalog"
import { MutationInline } from "./MutationInline"
import { enabledField } from "./operation-specs"

export function CheckinPage() {
  const auth = useAdminAuth()
  const [tab, setTab] = useState("rules")
  const config = useLoad(
    async () => (await request<Row>({ url: "/config/checkin" })).data
  )
  // 未编辑时表单直接取最新读取结果（含门槛金额换算），编辑后以本地草稿为准
  const [edited, setEdited] = useState<Row | null>(null)
  const loadedForm: Row | null = config.data && {
    ...config.data,
    daily_coin:
      config.data.daily_spend_required == null
        ? ""
        : amountToCoinNumber(
            config.data.daily_spend_required,
            config.data.coin_units_per_coin
          ),
    makeup_coin:
      config.data.makeup_card_spend_required == null
        ? ""
        : amountToCoinNumber(
            config.data.makeup_card_spend_required,
            config.data.coin_units_per_coin
          ),
  }
  const form: Row = edited ?? loadedForm ?? {}
  const setForm = (update: Row | ((draft: Row) => Row)) =>
    setEdited((old) => {
      const draft = old ?? loadedForm ?? {}
      return typeof update === "function" ? update(draft) : update
    })
  const units: CoinUnitsPerCoin = form.coin_units_per_coin ?? COIN_UNIT
  const [month, setMonth] = useState<Row>({
    year: new Date().getFullYear(),
    month: new Date().getMonth() + 1,
  })
  const progress = useList("checkin-progress", month)
  useLiveReload(progress.reload)

  const giftSpec: ResourceSpec = {
    resource: "checkin-gifts",
    title: "签到礼物",
    description: "按月签到天数配置礼物与钱包奖励。",
    permission: "checkin",
    deletePermission: "checkin:edit",
    defaults: {
      checkin_day: 1,
      name: "",
      description: "",
      icon: "",
      reward_amount: 0,
      is_active: true,
    },
    money: ["reward_amount"],
    moneyInStoreUnit: true,
    fields: [
      {
        key: "checkin_day",
        label: "签到天数",
        type: "number",
        min: 1,
        max: 31,
      },
      { key: "name", label: "礼物名称", required: true },
      { key: "description", label: "礼物说明", type: "textarea", full: true },
      { key: "icon", label: "图标" },
      {
        key: "reward_amount",
        label: coinText("奖励（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
      enabledField,
    ],
    columns: [
      { key: "checkin_day", label: "签到天数" },
      { key: "name", label: "礼物" },
      { key: "description", label: "说明" },
      {
        key: "reward_amount",
        label: "奖励",
        render: (row) =>
          `${amountToPilotCoin(row.reward_amount, row.coin_units_per_coin)} ${coinUnit()}`,
      },
      {
        key: "is_active",
        label: "启用",
        render: (row) => (row.is_active ? "是" : "否"),
      },
    ],
  }

  return (
    <DataPageState
      loading={
        tab === "rules"
          ? config.loading
          : tab === "progress"
            ? progress.loading
            : false
      }
      hasSnapshot={
        tab === "gifts" || !!(tab === "rules" ? config.data : progress.data)
      }
      error={
        tab === "rules"
          ? config.error
          : tab === "progress"
            ? progress.error
            : ""
      }
      retry={() => {
        if (tab === "rules") void config.reload()
        else void progress.reload()
      }}
      skeleton={tab === "rules" ? "checkin-rules" : "checkin-progress"}
    >
      <div className="space-y-4">
        <div className="flex gap-2 border-b pb-4">
          {[
            ["rules", "签到规则"],
            ["gifts", "签到礼物"],
            ["progress", "月度进度"],
          ].map(([key = "", label = ""]) => (
            <Button
              key={key}
              size="sm"
              variant={tab === key ? "secondary" : "ghost"}
              onClick={() => setTab(key)}
            >
              {label}
            </Button>
          ))}
        </div>
        {tab === "gifts" ? (
          <ResourcePage spec={giftSpec} />
        ) : tab === "progress" ? (
          <>
            <SourcePageHeader title="月度签到进度">
              <RefreshButton
                loading={progress.loading}
                reload={progress.reload}
              />
            </SourcePageHeader>
            <Feedback message={progress.error} retry={progress.reload} />
            <SourceDirectoryCard
              snapshotAvailable={!!progress.data}
              retry={progress.reload}
              filters={
                <AdminFilters
                  primary={
                    <>
                      <Field
                        field={{
                          key: "checkin-year",
                          label: "年份",
                          type: "number",
                          min: 2024,
                          max: 2100,
                        }}
                        value={month.year}
                        onChange={(value) =>
                          setMonth((old) => ({ ...old, year: value }))
                        }
                      />
                      <Field
                        field={{
                          key: "checkin-month",
                          label: "月份",
                          type: "number",
                          min: 1,
                          max: 12,
                        }}
                        value={month.month}
                        onChange={(value) =>
                          setMonth((old) => ({ ...old, month: value }))
                        }
                      />
                    </>
                  }
                />
              }
              title="月度签到进度"
              icon={ListFilter}
              rows={progress.rows}
              loading={progress.loading}
              columns={[
                { key: "nickname", label: "会员" },
                { key: "username", label: "账号" },
                { key: "checked_count", label: "已签到天数" },
                { key: "makeup_cards", label: "补签卡" },
                {
                  key: "full_attendance_awarded",
                  label: "全勤已发放",
                  render: (row) => (row.full_attendance_awarded ? "是" : "否"),
                },
                { key: "full_attendance_reward_name", label: "全勤权益" },
                {
                  key: "updated_at",
                  label: "更新时间",
                  render: (row) => formatDateTime(row.updated_at),
                },
              ]}
            />
            <Pagination
              snapshotAvailable={!!progress.data}
              page={progress.page}
              total={progress.total}
              loading={progress.loading}
              onChange={progress.setPage}
              pageSize={progress.pageSize}
              onPageSizeChange={progress.setPageSize}
            />
          </>
        ) : (
          <>
            <SourcePageHeader
              title="签到规则"
              description="签到与补签门槛按实际消费核算。"
            >
              <RefreshButton loading={config.loading} reload={config.reload} />
            </SourcePageHeader>
            <Feedback message={config.error} retry={config.reload} />
            <MutationInline
              title="保存签到规则"
              reviewPrefix="/admin/config/checkin"
              fields={[
                {
                  key: "daily_coin",
                  label: coinText("每日签到消费门槛（浪花）"),
                  type: "number",
                  min: 1,
                  step: 0.1,
                },
                {
                  key: "makeup_coin",
                  label: coinText("补签卡消费门槛（浪花）"),
                  type: "number",
                  min: 1,
                  step: 0.1,
                },
                {
                  key: "max_makeup_cards",
                  label: "补签卡上限",
                  type: "number",
                  min: 1,
                  max: 31,
                },
                {
                  key: "full_attendance_reward_name",
                  label: "全勤权益名称",
                },
                {
                  key: "full_attendance_reward_desc",
                  label: "全勤权益说明",
                  type: "textarea",
                },
                { key: "full_attendance_tag_code", label: "全勤 TAG 标识" },
              ]}
              form={form}
              onChange={setForm}
              disabled={
                !auth.hasPerm("checkin:edit") ||
                !config.data ||
                config.loading ||
                !!config.error
              }
              onSubmit={async () => {
                const daily = parseRuleCoinAmount(form.daily_coin, units)
                const makeup = parseRuleCoinAmount(form.makeup_coin, units)
                if (
                  !daily ||
                  !makeup ||
                  daily % (units / COIN_UNIT) ||
                  makeup % (units / COIN_UNIT)
                )
                  throw new Error("请填写签到规则支持的消费门槛。")
                if (makeup < daily)
                  throw new Error("补签门槛不能低于签到门槛。")
                const data: Row = {
                  ...form,
                  daily_spend_required: daily,
                  makeup_card_spend_required: makeup,
                  coin_units_per_coin: units,
                }
                delete data.daily_coin
                delete data.makeup_coin
                await request({
                  url: "/config/checkin",
                  method: "PUT",
                  data,
                })
                toast.success("签到规则已保存")
                void config.reload()
              }}
            />
          </>
        )}
      </div>
    </DataPageState>
  )
}
