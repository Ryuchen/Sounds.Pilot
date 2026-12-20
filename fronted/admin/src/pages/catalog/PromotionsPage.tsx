import { coinText } from "@pilot/shared"
import { formatDateTime } from "@/lib/format"
import { ResourcePage } from "./ResourcePage"
import { activeField, stateColumn, type ResourceSpec } from "./catalog-shared"

export function PromotionsPage() {
  const spec: ResourceSpec = {
    resource: "promotions",
    title: "促销活动",
    description: "按全场、服务分类或指定商品配置活动时间、优惠与抽成。",
    permission: "promotion",
    defaults: {
      title: "",
      scope: "ALL",
      category: null,
      items: [],
      discount_rate: 90,
      commission_rate: null,
      commission_type: "PERCENT",
      commission_fixed: 0,
      start_at: "",
      end_at: "",
      priority: 0,
      remark: "",
      is_active: true,
    },
    fields: [
      { key: "title", label: "活动名称", required: true },
      {
        key: "scope",
        label: "适用范围",
        type: "select",
        options: [
          ["ALL", "全场"],
          ["CATEGORY", "服务分类"],
          ["ITEMS", "指定商品"],
        ],
      },
      {
        key: "category",
        label: "适用服务分类",
        resource: "service-categories",
      },
      {
        key: "items",
        label: "适用商品",
        resource: "service-items",
        multiple: true,
      },
      {
        key: "discount_rate",
        label: "折扣率（%，留空不改价）",
        type: "number",
        min: 1,
        max: 100,
      },
      {
        key: "commission_type",
        label: "抽成方式",
        type: "select",
        options: [
          ["PERCENT", "按比例"],
          ["FIXED", "固定金额"],
        ],
      },
      {
        key: "commission_rate",
        label: "抽成比例（%，留空沿用）",
        type: "number",
        min: 0,
        max: 100,
      },
      {
        key: "commission_fixed",
        label: coinText("固定抽成（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
      {
        key: "start_at",
        label: "开始时间",
        type: "datetime-local",
        required: true,
      },
      {
        key: "end_at",
        label: "结束时间",
        type: "datetime-local",
        required: true,
      },
      { key: "priority", label: "优先级", type: "number", min: 0 },
      activeField,
      { key: "remark", label: "备注", type: "textarea", full: true },
    ],
    columns: [
      { key: "title", label: "活动" },
      { key: "scope", label: "范围" },
      {
        key: "discount_rate",
        label: "折扣率",
        render: (row) =>
          row.discount_rate == null ? "不改价" : `${row.discount_rate}%`,
      },
      {
        key: "start_at",
        label: "开始",
        render: (row) => formatDateTime(row.start_at),
      },
      {
        key: "end_at",
        label: "结束",
        render: (row) => formatDateTime(row.end_at),
      },
      { key: "priority", label: "优先级" },
      stateColumn,
    ],
    money: ["commission_fixed"],
    transform: (data) => {
      if (new Date(data.end_at).getTime() <= new Date(data.start_at).getTime())
        throw new Error("结束时间须晚于开始时间。")
      if (
        (data.scope === "CATEGORY" && !data.category) ||
        (data.scope === "ITEMS" && !data.items?.length)
      )
        throw new Error("请选择活动适用分类或商品。")
      return {
        ...data,
        category: data.scope === "CATEGORY" ? data.category : null,
        items: data.scope === "ITEMS" ? data.items : [],
        discount_rate: data.discount_rate === "" ? null : data.discount_rate,
        commission_rate:
          data.commission_rate === "" ? null : data.commission_rate,
      }
    },
  }
  return <ResourcePage spec={spec} />
}
