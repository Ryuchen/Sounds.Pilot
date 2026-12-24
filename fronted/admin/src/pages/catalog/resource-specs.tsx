import { COIN_UNIT, coinText, coinUnit, type CoinUnitsPerCoin } from "@pilot/shared"
import { Status } from "@/components/business"
import { amountToPilotCoin, formatDateTime, parseRuleCoinAmount } from "@/lib/format"
import { QualificationScopeSummary } from "./QualificationScopeSummary"
import {
  activeField,
  contentSummary,
  nameColumn,
  sortField,
  stateColumn,
  type ResourceSpec,
} from "./catalog-shared"

export const resourceSpecs: Record<string, ResourceSpec> = {
  "boss-types": {
    resource: "boss-types",
    title: "老板分级",
    description: "维护本店老板分级及下单折扣。VIP 成长门槛与会员权益在「VIP 等级」配置。",
    permission: "boss_type",
    columns: [
      { ...nameColumn, label: "分级名称" },
      {
        key: "discount_rate",
        label: "下单折扣",
        align: "right",
        render: (row) => row.discount_rate == null || row.discount_rate === "" ? "—" : `${row.discount_rate}%`,
      },
      { key: "remark", label: "说明" },
      { key: "sort_order", label: "排序" },
      { ...stateColumn, render: (row) => row.is_active == null ? "—" : stateColumn.render!(row) },
    ],
    defaults: {
      name: "",
      discount_rate: 100,
      color: "#2563eb",
      remark: "",
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "name", label: "分级名称", required: true, maxLength: 50 },
      {
        key: "discount_rate",
        label: "下单折扣（%）",
        type: "number",
        required: true,
        min: 1,
        max: 100,
        step: 1,
        hint: "填 90 表示按原价的 90% 计价，填 100 为原价。",
      },
      { key: "color", label: "显示颜色" },
      { ...sortField, required: true, hint: "数值越小越靠前，相同时按分级编号升序排列。" },
      { key: "remark", label: "说明", type: "textarea", full: true, maxLength: 255 },
      activeField,
    ],
  },
  "escort-levels": {
    resource: "escort-levels",
    title: "陪玩等级",
    extra: <QualificationScopeSummary />,
    description: "管理等级与建议抽成。删除前核对陪玩、商品与注册申请的关联。",
    permission: "escort_level",
    columns: [
      nameColumn,
      {
        key: "commission_rate",
        label: "建议抽成",
        render: (row) => `${row.commission_rate}%`,
      },
      { key: "remark", label: "说明" },
      { key: "sort_order", label: "排序" },
      stateColumn,
    ],
    defaults: {
      name: "",
      commission_rate: 20,
      remark: "",
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "name", label: "等级名称", required: true },
      {
        key: "commission_rate",
        label: "建议抽成（%）",
        type: "number",
        min: 0,
        max: 100,
      },
      sortField,
      activeField,
      { key: "remark", label: "说明", type: "textarea", full: true },
    ],
  },
  achievements: {
    resource: "achievements",
    title: "成就规则",
    description: coinText("按完成订单数或累计消费解锁，金额目标以浪花输入。"),
    permission: "achievement",
    moneyInStoreUnit: true,
    columns: [
      nameColumn,
      {
        key: "metric",
        label: "目标口径",
        render: (row) => (row.metric === "amount" ? "累计消费" : "完成订单数"),
      },
      {
        align: "right",
        key: "target",
        label: "目标值",
        render: (row) =>
          row.metric === "amount"
            ? `${amountToPilotCoin(row.target, row.coin_units_per_coin)} ${coinUnit()}`
            : `${row.target} 单`,
      },
      { key: "desc", label: "描述" },
      stateColumn,
    ],
    defaults: {
      code: "",
      title: "",
      desc: "",
      icon: "",
      metric: "orders",
      target: 1,
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "code", label: "英文标识", required: true },
      { key: "title", label: "名称", required: true },
      {
        key: "metric",
        label: "目标口径",
        type: "select",
        options: [
          ["orders", "完成订单数"],
          ["amount", coinText("累计消费（浪花）")],
        ],
      },
      { key: "target", label: "目标值", type: "number", min: 0, step: 0.1, required: true },
      { key: "icon", label: "图标地址" },
      sortField,
      { key: "desc", label: "描述", type: "textarea", full: true },
      activeField,
    ],
    transform: (data) => {
      if (data.metric !== "amount") return data
      const units = data.coin_units_per_coin as CoinUnitsPerCoin
      const target = parseRuleCoinAmount(data.target, units)
      if (target === undefined || target % (units / COIN_UNIT)) throw new Error("请按累计消费目标支持的精度填写金额。")
      return { ...data, target }
    },
  },
  announcements: {
    resource: "announcements",
    title: "公告管理",
    description: "发布平台公告，管理置顶、排序和可见状态。",
    permission: "announcement",
    columns: [
      { key: "title", label: "标题" },
      {
        key: "content",
        label: "内容",
        render: (row) => (
          <p className="max-w-lg truncate">{contentSummary(row.content)}</p>
        ),
      },
      {
        key: "is_pinned",
        label: "置顶",
        render: (row) =>
          row.is_pinned ? (
            <Status value="AVAILABLE" label="置顶" />
          ) : (
            <span className="text-xs text-muted-foreground">普通</span>
          ),
      },
      {
        key: "created_at",
        label: "发布时间",
        render: (row) => formatDateTime(row.created_at),
      },
      stateColumn,
    ],
    defaults: {
      title: "",
      content: "",
      is_pinned: false,
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "title", label: "公告标题", full: true, required: true },
      {
        key: "content",
        label: "公告内容",
        richText: true,
        type: "textarea",
        full: true,
      },
      { key: "is_pinned", label: "置顶公告", type: "boolean" },
      sortField,
      activeField,
    ],
  },
  gameplays: {
    resource: "gameplays",
    title: "玩法配置",
    description: "维护玩法、说明与封面。归档会隐藏玩法及其商品，历史订单保留。",
    permission: "service",
    archived: true,
    columns: [
      nameColumn,
      { key: "kind", label: "类型" },
      { key: "subtitle", label: "副标题" },
      { key: "service_count", label: "关联商品数" },
      stateColumn,
    ],
    defaults: {
      name: "",
      code: "",
      kind: "STANDARD",
      subtitle: "",
      theme: "custom",
      cover_url: "",
      rules: "",
      details_html: "",
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "name", label: "玩法名称", required: true },
      { key: "code", label: "英文标识", required: true },
      {
        key: "kind",
        label: "玩法类型",
        type: "select",
        options: [
          ["STANDARD", "普通玩法"],
          ["ROULETTE", "转盘单"],
        ],
      },
      {
        key: "theme",
        label: "视觉主题",
        type: "select",
        options: [
          ["custom", "定制"],
          ["roulette", "转盘"],
          ["experience", "体验"],
          ["companion", "陪玩"],
          ["fun", "趣味"],
          ["mission", "任务"],
          ["extraction", "带出"],
          ["prison", "监狱"],
        ],
      },
      { key: "subtitle", label: "副标题", full: true },
      { key: "cover_url", label: "封面图片", upload: true, full: true },
      { key: "rules", label: "玩法规则", type: "textarea", full: true },
      {
        key: "details_html",
        label: "玩法图文详情",
        richText: true,
        type: "textarea",
        full: true,
      },
      sortField,
      activeField,
    ],
    transform: (data) => {
      if (!/^[a-zA-Z0-9_-]+$/.test(data.code))
        throw new Error("标识只允许英文字母、数字、下划线与连字符。")
      return data
    },
  },
  "support-cards": {
    resource: "support-cards",
    title: "客服名片",
    description: "维护客服微信、企业微信入口及二维码，移动端通过明确入口联系。",
    permission: "support",
    columns: [
      nameColumn,
      { key: "company", label: "所属" },
      { key: "wechat_id", label: "微信号" },
      { key: "wecom_service_url", label: "企业微信客服入口" },
      { key: "sort_order", label: "排序" },
      stateColumn,
    ],
    defaults: {
      name: "",
      company: "",
      wechat_id: "",
      wecom_corp_id: "",
      wecom_service_url: "",
      avatar_url: "",
      qrcode_url: "",
      tips: "",
      sort_order: 0,
      is_active: true,
    },
    fields: [
      { key: "name", label: "客服名称", required: true },
      { key: "company", label: "所属" },
      { key: "wechat_id", label: "微信号" },
      { key: "wecom_corp_id", label: "企业 ID" },
      { key: "wecom_service_url", label: "企业微信客服链接", full: true },
      { key: "avatar_url", label: "头像地址", full: true },
      { key: "qrcode_url", label: "二维码地址", full: true },
      { key: "tips", label: "联系说明", type: "textarea", full: true },
      sortField,
      activeField,
    ],
  },
}
