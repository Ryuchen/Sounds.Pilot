import { useState } from "react"
import { coinText, coinUnit } from "@pilot/shared"
import { Gift } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import {
  DataPageState,
  Feedback,
  Field,
  OptionPicker,
  Pagination,
  useList,
  type Row,
} from "@/components/business"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { SourceDirectoryCard, SourcePageHeader } from "./SourcePrimitives"
import { ResourcePage } from "./ResourcePage"
import {
  activeField,
  nameColumn,
  sortField,
  stateColumn,
  type ResourceSpec,
} from "./catalog-shared"

export function CouponsPage() {
  const [tab, setTab] = useState("coupons")
  const [claimsQuery, setClaimsQuery] = useState<Row>({
    coupon: "",
    status: "",
  })
  const claims = useList("user-coupons", claimsQuery)
  const spec: ResourceSpec = {
    resource: "coupons",
    title: "优惠券",
    description: "管理满减、无门槛、折扣及套餐资格券，核对适用套餐和领取数量。",
    permission: "coupon",
    defaults: {
      name: "",
      discount_type: "THRESHOLD",
      threshold: 0,
      amount: 0,
      discount_rate: 100,
      max_discount: 0,
      scope: "ALL",
      scope_variant: "",
      limit_units: 0,
      is_public: true,
      service_ids: null,
      total_qty: 0,
      experience_kind: "",
      platform: "",
      valid_to: "",
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "name", label: "券名称", required: true },
      {
        key: "discount_type",
        label: "优惠类型",
        type: "select",
        options: [
          ["THRESHOLD", "满减"],
          ["DIRECT", "无门槛"],
          ["RATE", "折扣 / 服务券"],
          ["QUALIFICATION", "套餐资格券"],
        ],
      },
      {
        key: "threshold",
        label: coinText("使用门槛（浪花）"),
        type: "number",
        required: true,
        min: 0,
        step: 1,
      },
      {
        key: "amount",
        label: coinText("面额（浪花）"),
        type: "number",
        required: true,
        min: 0,
        step: 1,
      },
      {
        key: "discount_rate",
        label: "折扣率（%）",
        type: "number",
        min: 0,
        max: 100,
      },
      {
        key: "max_discount",
        label: coinText("优惠上限（浪花）"),
        type: "number",
        required: true,
        min: 0,
        step: 1,
      },
      {
        key: "service_ids",
        label: "适用套餐（资格券必选）",
        resource: "service-items",
        optionPath: "/coupons/service-options/",
        multiple: true,
        full: true,
      },
      {
        key: "scope",
        label: "适用范围",
        type: "select",
        options: [
          ["ALL", "通用"],
          ["COMPANION", "陪玩"],
          ["SAFE_BOX", "33 安全箱"],
          ["EXPERIENCE", "68 体验单"],
        ],
      },
      { key: "scope_variant", label: "范围细分标识" },
      {
        key: "limit_units",
        label: "限用份数（0 为不限）",
        type: "number",
        min: 0,
      },
      {
        key: "total_qty",
        label: "发放总量（0 为不限）",
        type: "number",
        min: 0,
      },
      { key: "valid_to", label: "有效截止时间", type: "datetime-local" },
      {
        key: "experience_kind",
        label: "体验资格",
        type: "select",
        options: [
          ["", "无"],
          ["NEW_VALUE", "新客超值"],
          ["DAILY_VALUE", "每日超值"],
        ],
      },
      {
        key: "platform",
        label: "平台",
        type: "select",
        options: [
          ["", "不限"],
          ["PC", "端游"],
          ["MOBILE", "手游"],
        ],
      },
      { key: "is_public", label: "公开领取", type: "boolean" },
      sortField,
      activeField,
    ],
    columns: [
      nameColumn,
      { key: "discount_type_display", label: "类型" },
      {
        align: "right",
        key: "threshold",
        label: "使用门槛",
        render: (row) => `${amountToPilotCoin(row.threshold, row.coin_units_per_coin)} ${coinUnit()}`,
      },
      {
        key: "amount",
        label: "优惠",
        render: (row) =>
          row.discount_type === "RATE"
            ? `${row.discount_rate}%`
            : row.discount_type === "QUALIFICATION"
              ? "套餐资格"
              : `${amountToPilotCoin(row.amount, row.coin_units_per_coin)} ${coinUnit()}`,
      },
      {
        key: "claimed_qty",
        label: "已领取 / 总量",
        render: (row) => `${row.claimed_qty} / ${row.total_qty || "不限"}`,
      },
      {
        key: "valid_to",
        label: "截止时间",
        render: (row) => formatDateTime(row.valid_to),
      },
      stateColumn,
    ],
    transform: (data) => ({
      ...data,
      valid_to: data.valid_to || null,
      service_ids: data.service_ids?.length ? data.service_ids : null,
      ...(data.discount_type === "QUALIFICATION"
        ? { threshold: 0, amount: 0, discount_rate: 100, limit_units: 1 }
        : {}),
    }),
  }
  return (
    <DataPageState
      loading={tab !== "coupons" && claims.loading}
      hasSnapshot={tab === "coupons" || !!claims.data}
      error={tab === "coupons" ? "" : claims.error}
      retry={claims.reload}
      skeleton="coupon-claims"
    >
      {
        <div className="space-y-4">
          <div className="flex gap-2 border-b pb-3">
            <Button
              variant={tab === "coupons" ? "secondary" : "ghost"}
              size="sm"
              onClick={() => setTab("coupons")}
            >
              券配置
            </Button>
            <Button
              variant={tab === "claims" ? "secondary" : "ghost"}
              size="sm"
              onClick={() => setTab("claims")}
            >
              领取与核销记录
            </Button>
          </div>
          {tab === "coupons" ? (
            <ResourcePage spec={spec} />
          ) : (
            <>
              <SourcePageHeader
                title="优惠券领取与核销"
                description="核对领取人、券状态与使用订单。"
              />
              <div className="grid max-w-3xl grid-cols-2 gap-4">
                <OptionPicker
                  resource="coupons"
                  endpoint="/coupons/"
                  label="优惠券"
                  value={claimsQuery.coupon}
                  onChange={(value) =>
                    setClaimsQuery((old) => ({ ...old, coupon: value }))
                  }
                />
                <Field
                  field={{
                    key: "claim-status",
                    label: "领取状态",
                    type: "select",
                    options: [
                      ["UNUSED", "未使用"],
                      ["USED", "已使用"],
                      ["EXPIRED", "已过期"],
                      ["DISABLED", "模板停用"],
                      ["PREVIOUS_CYCLE", "非当前周期"],
                    ],
                  }}
                  value={claimsQuery.status}
                  onChange={(value) =>
                    setClaimsQuery((old) => ({ ...old, status: value }))
                  }
                />
              </div>
              <Feedback message={claims.error} retry={claims.reload} />
              <SourceDirectoryCard snapshotAvailable={!!claims.data} retry={claims.reload}
                title="领取与核销记录"
                icon={Gift}
                rows={claims.rows}
                loading={claims.loading}
                columns={[
                  { key: "id", label: "记录" },
                  { key: "user_name", label: "领取人" },
                  { key: "coupon_name", label: "优惠券" },
                  { align: "center", key: "status_display", label: "状态" },
                  { key: "order_no", label: "使用订单" },
                  {
                    key: "claimed_at",
                    label: "领取时间",
                    render: (row) => formatDateTime(row.claimed_at),
                  },
                  {
                    key: "used_at",
                    label: "使用时间",
                    render: (row) => formatDateTime(row.used_at),
                  },
                  {
                    key: "effective_valid_to",
                    label: "有效期",
                    render: (row) => formatDateTime(row.effective_valid_to),
                  },
                ]}
              />
              <Pagination snapshotAvailable={!!claims.data}
                page={claims.page}
                total={claims.total}
                onChange={claims.setPage}
                pageSize={claims.pageSize}
                onPageSizeChange={claims.setPageSize}
                loading={claims.loading}
              />
            </>
          )}
        </div>
      }
    </DataPageState>
  )
}
