import { coinText, type CoinUnitsPerCoin } from "@pilot/shared"
import type { Row } from "@/components/business"
import { amountToCoinNumber, parseRuleCoinAmount } from "@/lib/format"
import { activeField, sortField, type ResourceField } from "./catalog-shared"

export function createInitialServiceForm(row: Row, units: CoinUnitsPerCoin): Row {
  return {
    name: "",
    description: "",
    game_category: null,
    service_category: null,
    gameplay: null,
    required_level: null,
    price_unit: "份",
    price: "",
    catalog_family: "",
    catalog_variant: "",
    purchase_mode: "DIRECT",
    purchase_note: "",
    is_addon: false,
    billing_provider_count: 1,
    provider_kind: "",
    provider_grade: "",
    platform: "",
    security_level: "",
    service_type: "REGULAR",
    experience_kind: "",
    benefit_kind: "",
    commission_policy: "LEGACY",
    commission_override: false,
    commission_type: "PERCENT",
    commission_rate: 0,
    commission_fixed: 0,
    allows_discount_coupons: false,
    cover_url: "",
    rules: "",
    details_html: "",
    rules_images: [],
    introduction_images: [],
    images: [],
    highlights: [],
    roulette_pool: [],
    gift_naming_days: 0,
    gift_festival: "",
    gift_starts_at: "",
    gift_ends_at: "",
    sort_order: 0,
    is_active: true,
    ...row,
    price_input: row.id ? amountToCoinNumber(row.price, units) : "",
    fixed_input: amountToCoinNumber(row.commission_fixed || 0, units),
  }
}

// 下面每一组都是同一张表单的字段分组，直接按字段名取用，缺失即视为空组。
export function getServiceEditorFieldsByTab(): Record<string, ResourceField[]> {
  const definitions: Record<string, ResourceField[]> = {
    main: [
      { key: "name", label: "商品名称", required: true },
      {
        key: "price_input",
        label: coinText("价格（浪花）"),
        type: "number",
        min: 0.1,
        step: 0.1,
        required: true,
      },
      { key: "price_unit", label: "计价单位" },
      {
        key: "billing_provider_count",
        label: "计价人数",
        type: "select",
        options: [
          [1, "单陪"],
          [2, "双陪"],
        ],
      },
      { key: "game_category", label: "游戏类目", resource: "game-categories" },
      {
        key: "service_category",
        label: "服务分类",
        resource: "service-categories",
      },
      { key: "gameplay", label: "所属玩法", resource: "gameplays" },
      { key: "catalog_family", label: "合并展示的玩法名称" },
      { key: "catalog_variant", label: "套餐档位名称" },
      {
        key: "purchase_mode",
        label: "购买方式",
        type: "select",
        options: [
          ["DIRECT", "直接下单"],
          ["CONSULT", "客服确认"],
        ],
      },
      { key: "purchase_note", label: "购买说明", type: "textarea", full: true },
      { key: "description", label: "商品描述", type: "textarea", full: true },
      { key: "is_addon", label: "附加费用商品", type: "boolean" },
      sortField,
      activeField,
    ],
    qualification: [
      {
        key: "provider_kind",
        label: "接单方向",
        type: "select",
        options: [
          ["", "未配置"],
          ["GUARD", "护航"],
          ["COMPANION", "陪玩"],
          ["GRIND", "代肝"],
          ["RANK", "上分"],
        ],
      },
      {
        key: "provider_grade",
        label: "订单档位",
        type: "select",
        options: [
          ["ENTERTAINMENT", "娱乐"],
          ["TECHNICAL", "技术"],
          ["MASTER", "大师"],
          ["KING", "王者"],
          ["LEGEND", "传奇"],
          ["GLORY", "荣耀"],
          ["STAR", "明星"],
          ["OPEN", "不分档"],
        ],
      },
      {
        key: "platform",
        label: "平台",
        type: "select",
        options: [
          ["PC", "端游"],
          ["MOBILE", "手游"],
        ],
      },
      {
        key: "security_level",
        label: "难度",
        type: "select",
        options: [
          ["ANY", "不限难度"],
          ["CONFIDENTIAL", "机密"],
          ["TOP_SECRET", "绝密"],
        ],
      },
      {
        key: "required_level",
        label: "旧技能所需等级",
        resource: "escort-levels",
      },
    ],
    pricing: [
      {
        key: "service_type",
        label: "服务类型",
        type: "select",
        options: [
          ["REGULAR", "常规单"],
          ["ACTIVITY_LIMITED", "活动限定单"],
          ["PROMOTIONAL", "促销单"],
          ["COMPANION", "陪玩单"],
          ["EXPERIENCE", "体验单"],
        ],
      },
      {
        key: "experience_kind",
        label: "体验资格",
        type: "select",
        options: [
          ["", "普通服务"],
          ["NEW_FIRST", "新客首单"],
          ["NEW_VALUE", "新客超值"],
          ["DAILY", "每日一单"],
          ["DAILY_VALUE", "每日超值"],
        ],
      },
      {
        key: "benefit_kind",
        label: "权益类型",
        type: "select",
        options: [
          ["", "无"],
          ["COMPANION_HOUR", "小时陪玩"],
          ["SAFEBOX_33", "33 安全箱代肝主套餐"],
        ],
      },
      {
        key: "commission_policy",
        label: "抽成策略",
        type: "select",
        options: [
          ["LEGACY", "原有规则"],
          ["EXPERIENCE", "体验单规则"],
          ["COMPANION", "陪玩单规则"],
          ["REGULAR", "常规单等级抽成"],
          ["FUN", "趣味单等级抽成"],
        ],
      },
      {
        key: "allows_discount_coupons",
        label: "允许普通折扣券",
        type: "boolean",
      },
      { key: "commission_override", label: "自定义抽成", type: "boolean" },
      {
        key: "commission_type",
        label: "自定义方式",
        type: "select",
        options: [
          ["PERCENT", "按比例"],
          ["FIXED", "固定金额"],
        ],
      },
      {
        key: "commission_rate",
        label: "抽成比例（%）",
        type: "number",
        min: 0,
        max: 100,
      },
      {
        key: "fixed_input",
        label: coinText("固定抽成（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
    ],
    content: [
      { key: "cover_url", label: "封面图片", full: true },
      { key: "rules", label: "玩法规则", type: "textarea", full: true },
      {
        key: "details_html",
        label: "图文详情",
        richText: true,
        type: "textarea",
        full: true,
      },
    ],
    gift: [
      { key: "gift_naming_days", label: "冠名天数", type: "number", min: 0 },
      { key: "gift_festival", label: "节日标识" },
      { key: "gift_starts_at", label: "节日开始时间", type: "datetime-local" },
      { key: "gift_ends_at", label: "节日结束时间", type: "datetime-local" },
    ],
  }
  const mainFields = definitions.main ?? []
  return {
    main: [
      ...mainFields.filter(
        (field) =>
          !["catalog_family", "catalog_variant", "sort_order"].includes(
            field.key
          )
      ),
      ...(definitions.qualification ?? []),
      ...(definitions.gift ?? []),
    ],
    pricing: definitions.pricing ?? [],
    content: [
      ...(definitions.content ?? []),
      ...mainFields.filter((field) =>
        ["catalog_family", "catalog_variant", "sort_order"].includes(field.key)
      ),
    ],
  }
}

export function buildServiceSubmitPayload(form: Row, units: CoinUnitsPerCoin): Row {
  const price = parseRuleCoinAmount(form.price_input, units)
  const fixed = parseRuleCoinAmount(form.fixed_input === "" ? 0 : form.fixed_input, units)
  if (!form.name.trim() || price == null || price <= 0)
    throw new Error("请填写商品名称与有效价格。")
  if (fixed == null) throw new Error("请填写有效的固定抽成。")
  const payload: Row = {
    ...form,
    price,
    commission_fixed: fixed,
    coin_units_per_coin: units,
    required_level: form.provider_kind
      ? null
      : form.required_level || null,
    game_category: form.game_category || null,
    service_category: form.service_category || null,
    gameplay: form.gameplay || null,
    billing_provider_count: Number(form.billing_provider_count),
    provider_grade: form.provider_kind ? form.provider_grade : "",
    gift_starts_at: form.gift_starts_at || null,
    gift_ends_at: form.gift_ends_at || null,
  }
  delete payload.price_input
  delete payload.fixed_input
  delete payload.id
  ;[
    "game_category_name",
    "service_category_name",
    "gameplay_name",
    "is_gift",
    "created_at",
    "updated_at",
    "required_level_name",
  ].forEach((key) => delete payload[key])
  return payload
}
