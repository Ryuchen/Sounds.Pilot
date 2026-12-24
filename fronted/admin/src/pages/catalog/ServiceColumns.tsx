import { coinUnit } from "@pilot/shared"
import { Gamepad2, Gift, Plus, Trash2 } from "@/components/ui/icons"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Status, type Column, type Row } from "@/components/business"
import { amountToPilotCoin } from "@/lib/format"
import { enumLabel } from "@/lib/labels"

export function buildServiceColumns({
  canEdit,
  canDelete,
  locked,
  onEdit,
  onDelete,
}: {
  canEdit: boolean
  canDelete: boolean
  locked: boolean
  onEdit: (row: Row) => void
  onDelete: (row: Row) => void
}): Column[] {
  return [
    {
      key: "name",
      label: "商品",
      render: (row) => (
        <div className="flex max-w-[320px] items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-primary/10 text-primary">
            {row.is_gift ? (
              <Gift className="size-5" />
            ) : row.is_addon ? (
              <Plus className="size-5" />
            ) : (
              <Gamepad2 className="size-5" />
            )}
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-semibold">{row.name}</h2>
              {row.is_gift && <Badge variant="secondary">礼物</Badge>}
              {row.is_addon && <Badge variant="outline">附加费用</Badge>}
            </div>
            <p className="mt-1 line-clamp-1 text-xs text-muted-foreground">
              {row.description || row.game_category_name || "—"}
            </p>
            <p className="mt-1 text-[10px] text-muted-foreground">
              ID {row.id} · 排序 {row.sort_order}
            </p>
          </div>
        </div>
      ),
    },
    {
      key: "gameplay_name",
      label: "玩法与规格",
      render: (row) => (
        <div>
          <p className="text-sm font-medium">
            {row.gameplay_name || row.catalog_family || "未绑定玩法"}
          </p>
          <p className="mt-1 text-xs text-muted-foreground">
            {[row.catalog_family, row.catalog_variant]
              .filter(Boolean)
              .join(" · ")}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {[row.game_category_name, row.service_category_name]
              .filter(Boolean)
              .join(" · ") || "未分类"}
          </p>
        </div>
      ),
    },
    {
      key: "provider_grade",
      label: "接单要求",
      className: "min-w-28",
      render: (row) => (
        <div>
          <p className="text-sm">
            {row.provider_kind
              ? enumLabel(row.provider_kind)
              : row.required_level_name || "按现有技能"}
            {row.provider_grade ? ` · ${enumLabel(row.provider_grade)}` : ""}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {[
              row.platform && enumLabel(row.platform),
              row.security_level && enumLabel(row.security_level),
            ]
              .filter(Boolean)
              .join(" · ") || "未限定平台"}
          </p>
        </div>
      ),
    },
    {
      key: "price",
      label: "价格",
      align: "right",
      className: "min-w-32 whitespace-nowrap",
      render: (row) => (
        <div>
          <p className="text-sm font-semibold tabular-nums">
            {amountToPilotCoin(row.price, row.coin_units_per_coin)} {coinUnit()}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            / {row.price_unit || "份"}
            {row.billing_provider_count === 2 ? " · 每人" : ""}
          </p>
          {row.billing_provider_count === 2 && (
            <p className="mt-1 text-[11px] text-primary">
              双陪合计 {amountToPilotCoin(row.price * 2, row.coin_units_per_coin)} {coinUnit()}
            </p>
          )}
        </div>
      ),
    },
    {
      key: "purchase_mode",
      label: "下单方式",
      className: "min-w-28",
      render: (row) => (
        <div>
          <Badge variant="outline">
            {row.purchase_mode === "CONSULT" ? "客服确认" : "直接下单"}
          </Badge>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {row.billing_provider_count === 2 ? "双陪" : "单陪"}
            {row.is_addon ? " · 不可独立购买" : ""}
          </p>
        </div>
      ),
    },
    {
      key: "commission_policy",
      label: "抽成配置",
      className: "min-w-28",
      render: (row) => (
        <div>
          <p className="text-xs font-medium">
            {enumLabel(row.commission_policy)}
          </p>
          {row.commission_override && (
            <p className="mt-1 text-[11px] text-muted-foreground">
              {row.commission_type === "FIXED"
                ? `固定 ${amountToPilotCoin(row.commission_fixed, row.coin_units_per_coin)} ${coinUnit()}`
                : `比例 ${row.commission_rate}%`}
            </p>
          )}
        </div>
      ),
    },
    {
      key: "is_active",
      label: "状态",
      align: "center",
      render: (row) => (
        <Status
          value={row.is_active}
          tone={row.is_active ? "success" : "muted"}
          label={row.is_active ? "已启用" : "已停用"}
          readState={typeof row.is_active === "boolean" ? undefined : "unread"}
        />
      ),
    },
    {
      key: "actions",
      label: "操作",
      align: "right",
      render: (row) => (
        <div className="flex justify-end gap-2">
          {canEdit && (
            <Button
              actionTone="edit"
              size="sm"
              variant="outline"
              disabled={locked}
              onClick={() => onEdit(row)}
            >
              编辑套餐
            </Button>
          )}
          {canDelete && (
            <Button
              actionTone="reject"
              size="sm"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              disabled={locked}
              onClick={() => onDelete(row)}
            >
              <Trash2 className="size-3.5" />
              删除
            </Button>
          )}
        </div>
      ),
    },
  ]
}
