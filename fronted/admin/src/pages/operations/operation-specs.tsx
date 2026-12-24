import { coinText, coinUnit } from "@pilot/shared"
import type { FormField } from "@/components/business"
import { Status } from "@/components/business"
import { Clock3 } from "@/components/ui/icons"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import type { ResourceSpec } from "@/pages/Catalog"

export const enabledField: FormField = {
  key: "is_active",
  label: "启用",
  type: "boolean",
}

const sortField: FormField = {
  key: "sort_order",
  label: "排序",
  type: "number",
  min: 0,
}

export const rewardKinds: Array<[string, string]> = [
  ["PHYSICAL", "实物寄送"],
  ["VIRTUAL", "游戏内交付"],
  ["SERVICE", "服务权益"],
  ["NAMING", "冠名权益"],
  ["TAG", "自定义 TAG"],
  ["BALANCE", "余额奖品（仅抽奖）"],
  ["POINTS", "积分"],
]

export const operationsSpecs: Record<string, ResourceSpec> = {
  rewards: {
    resource: "club-rewards",
    title: "积分礼品与权益",
    description:
      "配置兑换积分、库存和交付规格。余额奖品仅用于抽奖，不可上架积分商城。库存保存核对当前兑换数量，已有抽奖引用的奖品无法删除。",
    permission: "engagement",
    deletePermission: "engagement:edit",
    defaults: {
      name: "",
      code: "",
      audience: "BOSS",
      kind: "PHYSICAL",
      image_url: "",
      description: "",
      point_cost: 0,
      point_value: 0,
      balance_amount: 0,
      duration_days: 0,
      duration_months: 0,
      highlighted: false,
      service: null,
      stock: null,
      redeemed_count: 0,
      is_active: false,
      in_shop: true,
      sort_order: 0,
      vip_quota_kind: "",
    },
    fields: [
      { key: "name", label: "名称", required: true },
      { key: "code", label: "英文标识", required: true },
      {
        key: "audience",
        label: "适用会员",
        type: "select",
        options: [
          ["BOSS", "老板"],
          ["PROVIDER", "陪玩"],
          ["ALL", "全部会员"],
        ],
      },
      { key: "kind", label: "交付类型", type: "select", options: rewardKinds },
      { key: "point_cost", label: "兑换积分", type: "number", min: 0 },
      { key: "stock", label: "库存（留空不限）", type: "number", min: 0 },
      {
        key: "balance_amount",
        label: coinText("到账余额（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
      { key: "point_value", label: "奖励积分", type: "number", min: 0 },
      { key: "duration_days", label: "有效天数", type: "number", min: 0 },
      { key: "duration_months", label: "有效月数", type: "number", min: 0 },
      {
        key: "service",
        label: "绑定服务",
        resource: "service-items",
        full: true,
      },
      { key: "image_url", label: "展示图片", upload: true, full: true },
      { key: "description", label: "交付说明", type: "textarea", full: true },
      { key: "in_shop", label: "在积分商城上架", type: "boolean" },
      { key: "highlighted", label: "重点权益", type: "boolean" },
      {
        key: "vip_quota_kind",
        label: "VIP 配额类别",
        type: "select",
        options: [
          ["", "按权益项目补差"],
          ["FRIEND", "好友位"],
          ["BIRTHDAY_GIFT", "生日礼物"],
        ],
      },
      sortField,
      enabledField,
    ],
    money: ["balance_amount"],
    moneyInStoreUnit: true,
    columns: [
      { key: "name", label: "权益" },
      { key: "kind_label", label: "类型" },
      { key: "audience", label: "适用会员" },
      { key: "point_cost", label: "兑换积分" },
      {
        key: "stock",
        label: "库存",
        render: (row) => (row.stock == null ? "不限" : row.stock),
      },
      { key: "redeemed_count", label: "已兑换" },
      {
        key: "is_active",
        label: "启用",
        render: (row) => (row.is_active ? "启用" : "停用"),
      },
    ],
    transform: (data, source) => ({
      ...data,
      service: data.service || null,
      stock: data.stock === "" || data.stock == null ? null : data.stock,
      redeemed_count: source.redeemed_count,
    }),
  },
  content: {
    resource: "club-content",
    title: "运营内容",
    description: "维护活动海报、老板权益、下单须知、售后标准与积分规则。",
    permission: "engagement",
    deletePermission: "engagement:edit",
    defaults: {
      code: "",
      kind: "HOT",
      title: "",
      image_url: "",
      content: "",
      is_active: true,
      starts_at: "",
      ends_at: "",
      sort_order: 0,
    },
    fields: [
      { key: "title", label: "标题", required: true },
      { key: "code", label: "英文标识", required: true },
      {
        key: "kind",
        label: "内容类型",
        type: "select",
        options: [
          ["HOT", "俱乐部活动"],
          ["RIGHTS", "老板权益"],
          ["ORDER_RULES", "下单须知"],
          ["PROVIDER_RULES", "打手保障"],
          ["AFTERSALE_RULES", "售后标准"],
          ["POINT_RULES", "积分规则"],
        ],
      },
      sortField,
      { key: "image_url", label: "展示图片", upload: true, full: true },
      {
        key: "content",
        label: "图文内容",
        richText: true,
        type: "textarea",
        full: true,
      },
      { key: "starts_at", label: "展示开始时间", type: "datetime-local" },
      { key: "ends_at", label: "展示结束时间", type: "datetime-local" },
      enabledField,
    ],
    columns: [
      { key: "title", label: "标题" },
      { key: "kind", label: "类型" },
      { key: "code", label: "标识" },
      {
        key: "starts_at",
        label: "开始",
        render: (row) => formatDateTime(row.starts_at),
      },
      {
        key: "ends_at",
        label: "结束",
        render: (row) => formatDateTime(row.ends_at),
      },
      {
        key: "is_active",
        label: "状态",
        render: (row) => (row.is_active ? "启用" : "停用"),
      },
    ],
    transform: (data) => ({
      ...data,
      starts_at: data.starts_at || null,
      ends_at: data.ends_at || null,
    }),
  },
  packages: {
    resource: "recharge-packages",
    title: "充值档位",
    description:
      "消费积分按付款时的会员等级和本店规则计算。档位修改仅影响新充值。",
    permission: "engagement",
    deletePermission: "engagement:edit",
    defaults: { amount: 0, gift_amount: 0, active: true },
    money: ["amount", "gift_amount"],
    moneyInStoreUnit: true,
    fields: [
      {
        key: "amount",
        label: coinText("实充金额（浪花）"),
        type: "number",
        min: 0.1,
        step: 0.1,
        required: true,
      },
      {
        key: "gift_amount",
        label: coinText("赠送金额（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
      { key: "active", label: "启用", type: "boolean" },
    ],
    columns: [
      {
        key: "amount",
        label: "实充",
        render: (row) => `${amountToPilotCoin(row.amount, row.coin_units_per_coin)} ${coinUnit()}`,
      },
      {
        key: "gift_amount",
        label: "赠送",
        render: (row) => `${amountToPilotCoin(row.gift_amount, row.coin_units_per_coin)} ${coinUnit()}`,
      },
      {
        key: "active",
        label: "状态",
        render: (row) => (row.active ? "启用" : "停用"),
      },
    ],
  },
  rules: {
    canCreate: false,
    canDelete: false,
    resource: "broadcast-rules",
    title: "播报规则",
    description: "配置事件模板、展示时长和昵称隐私。",
    permission: "engagement",
    deletePermission: "engagement:edit",
    defaults: {
      kind: "RECHARGE",
      template: "",
      enabled: false,
      visible_hours: 72,
      sort_order: 0,
      mask_nickname: false,
    },
    fields: [
      {
        key: "kind",
        label: "事件类型",
        type: "select",
        options: [
          ["NAMING", "冠名"],
          ["RECHARGE", "充值"],
          ["UPGRADE", "升级"],
          ["REVIEW", "好评"],
          ["BIRTHDAY", "生日"],
          ["GIFT", "礼物单"],
          ["LOTTERY", "转盘中奖"],
          ["LOTTERY_SERVICE", "抽中体验单"],
          ["LOTTERY_NAMING", "抽中冠名"],
          ["LOTTERY_TAG", "抽中 TAG"],
        ],
      },
      {
        key: "visible_hours",
        label: "可见时长（小时）",
        type: "number",
        min: 1,
        max: 8760,
      },
      {
        key: "template",
        label: "事件播报模板",
        type: "textarea",
        full: true,
        hint: "变量以现有播报规则为准，保存时会校验未知变量。",
      },
      { key: "mask_nickname", label: "昵称脱敏", type: "boolean" },
      { key: "enabled", label: "启用", type: "boolean" },
      sortField,
    ],
    columns: [
      { key: "kind", label: "事件" },
      {
        key: "template",
        label: "模板",
        render: (row) => (
          <p className="max-w-[390px] text-xs leading-5 break-words whitespace-pre-wrap text-muted-foreground">
            {row.template}
          </p>
        ),
      },
      {
        key: "visible_hours",
        label: "展示时长",
        render: (row) => (
          <span className="inline-flex items-center gap-2 text-xs whitespace-nowrap tabular-nums">
            <Clock3 className="size-3.5 text-muted-foreground" />
            {row.visible_hours} 小时
          </span>
        ),
      },
      { key: "sort_order", label: "排序" },
      {
        align: "center",
        key: "mask_nickname",
        label: "昵称保护",
        render: (row) => (
          <Status
            value={row.mask_nickname ? "AVAILABLE" : "PENDING"}
            label={row.mask_nickname ? "脱敏" : "完整昵称"}
            tone={row.mask_nickname ? "primary" : "muted"}
            readState={typeof row.mask_nickname === "boolean" ? undefined : "unread"}
          />
        ),
      },
      {
        key: "enabled",
        label: "启用",
        render: (row) => <Status value={row.enabled} />,
      },
    ],
  },
  giftBenefits: {
    resource: "gift-benefits",
    title: "赠礼附送权益",
    description: "按礼物金额门槛配置服务、冠名或 TAG 附送权益。",
    permission: "engagement",
    deletePermission: "engagement:edit",
    defaults: {
      name: "",
      reward: null,
      category: null,
      threshold: 0,
      inclusive: false,
      cumulative: false,
      once_per_account: false,
      enabled: false,
      starts_at: "",
      ends_at: "",
    },
    money: ["threshold"],
    fields: [
      { key: "name", label: "规则名称", required: true },
      {
        key: "threshold",
        label: coinText("门槛（浪花）"),
        type: "number",
        min: 0,
        step: 0.1,
      },
      {
        key: "reward",
        label: "附送权益",
        resource: "club-rewards",
        optionPath: "/club-rewards/",
        required: true,
      },
      { key: "category", label: "礼物分类", resource: "service-categories" },
      { key: "inclusive", label: "包含等于门槛", type: "boolean" },
      { key: "cumulative", label: "按活动期累计", type: "boolean" },
      { key: "once_per_account", label: "每账号限一次", type: "boolean" },
      { key: "enabled", label: "启用", type: "boolean" },
      { key: "starts_at", label: "活动开始", type: "datetime-local" },
      { key: "ends_at", label: "活动结束", type: "datetime-local" },
    ],
    columns: [
      { key: "name", label: "规则" },
      {
        align: "right",
        key: "threshold",
        label: "门槛",
        render: (row) => `${amountToPilotCoin(row.threshold)} ${coinUnit()}`,
      },
      { key: "reward", label: "附送权益编号" },
      {
        key: "cumulative",
        label: "累计活动",
        render: (row) => (row.cumulative ? "是" : "否"),
      },
      {
        key: "enabled",
        label: "状态",
        render: (row) => <Status value={row.enabled} />,
      },
    ],
    transform: (data) => ({
      ...data,
      category: data.category || null,
      starts_at: data.starts_at || null,
      ends_at: data.ends_at || null,
    }),
  },
}
