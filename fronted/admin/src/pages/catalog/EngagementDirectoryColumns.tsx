import type { ReactNode } from "react"
import { coinUnit } from "@pilot/shared"
import CatalogImage from "@/components/CatalogImage"
import CatalogRichContent from "@/components/CatalogRichContent"
import { Badge } from "@/components/ui/badge"
import { FileText, Gift, Megaphone, type LucideIcon } from "@/components/ui/icons"
import { Status, type Column, type Row } from "@/components/business"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { ResourceToggle } from "./CatalogFormControls"
import { contentSummary, contentVisibility, type ResourceSpec } from "./catalog-shared"

export function directoryIdentity(row: Row, Icon: LucideIcon, subtitle?: ReactNode) {
  return (
    <div className="flex items-start gap-3">
      <span className="grid size-10 shrink-0 place-items-center rounded-xl bg-primary/10 text-primary">
        <Icon className="size-5" />
      </span>
      <div className="min-w-0">
        <h2 className="text-sm font-medium">{row.name || row.title}</h2>
        {subtitle}
        <p className="mt-1 text-[10px] text-muted-foreground">
          ID {row.id}
          {row.code ? ` · ${row.code}` : ""}
        </p>
      </div>
    </div>
  )
}

export function buildAnnouncementColumns(
  spec: ResourceSpec,
  canEdit: boolean,
  locked: boolean,
  reload: () => void,
): Column[] {
  return [
    {
      key: "title",
      label: "公告标题与正文",
      render: (row) =>
        directoryIdentity(
          row,
          Megaphone,
          <>
            <p className="mt-1 line-clamp-2 max-w-lg text-xs leading-5 text-muted-foreground">
              {contentSummary(row.content)}
            </p>
            {row.content && (
              <details className="mt-1 text-xs">
                <summary className="w-fit cursor-pointer rounded text-primary outline-none focus-visible:ring-2 focus-visible:ring-ring">
                  查看正文原文
                </summary>
                <CatalogRichContent
                  className="rich-document mt-2 max-h-48 overflow-y-auto rounded-lg bg-muted/50 p-3 text-xs leading-5 text-muted-foreground"
                  html={row.content}
                />
              </details>
            )}
          </>
        ),
    },
    {
      key: "is_pinned",
      label: "置顶",
      align: "center",
      render: (row) => <Status label={row.is_pinned ? "置顶公告" : "普通公告"} tone={row.is_pinned ? "primary" : "muted"} readState={typeof row.is_pinned === "boolean" ? undefined : "unread"} />,
    },
    { key: "sort_order", label: "排序", align: "right" },
    {
      key: "updated_at",
      label: "最近更新",
      className: "min-w-36 whitespace-nowrap",
      render: (row) => (
        <div>
          <p className="text-xs tabular-nums">
            {formatDateTime(row.updated_at)}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            创建 {formatDateTime(row.created_at)}
          </p>
        </div>
      ),
    },
    {
      key: "is_active",
      label: "状态",
      align: "center",
      render: (row) => (
        <ResourceToggle
          resource={spec.resource}
          row={row}
          field="is_active"
          canEdit={canEdit}
          locked={locked}
          onSaved={reload}
        />
      ),
    },
  ]
}

export function buildClubContentColumns(
  spec: ResourceSpec,
  canEdit: boolean,
  locked: boolean,
  reload: () => void,
  optionLabel: (key: string, value: unknown) => string,
): Column[] {
  return [
    {
      key: "title",
      label: "内容",
      render: (row) => (
        <div className="flex max-w-[390px] items-center gap-3">
          {row.image_url ? (
            <CatalogImage
              src={row.image_url}
              alt=""
              width={row.kind === "HOT" ? 64 : 80}
              height={48}
              className={`shrink-0 rounded-lg border bg-[#020617] object-cover ${row.kind === "HOT" ? "h-16 w-12" : "h-12 w-20"}`}
            />
          ) : (
            <span className="grid size-12 shrink-0 place-items-center rounded-lg border bg-muted/40">
              <FileText className="size-5 text-muted-foreground" />
            </span>
          )}
          <div className="min-w-0">
            <h2 className="text-sm font-semibold">{row.title}</h2>
            <p className="mt-1 text-[10px] text-muted-foreground">
              #{row.id} · {row.code}
            </p>
            {row.kind !== "HOT" && (
              <p className="mt-1 line-clamp-1 text-xs text-muted-foreground">
                {contentSummary(row.content)}
              </p>
            )}
          </div>
        </div>
      ),
    },
    {
      key: "kind",
      label: "展示位置",
      render: (row) => (
        <Badge variant="secondary">{optionLabel("kind", row.kind)}</Badge>
      ),
    },
    {
      key: "starts_at",
      label: "上架与结束",
      className: "min-w-40",
      render: (row) => (
        <div>
          <p className="text-xs whitespace-nowrap tabular-nums">
            {row.starts_at ? formatDateTime(row.starts_at) : "立即上架"}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {row.ends_at
              ? `${row.kind === "HOT" ? "结束" : "下架"} ${formatDateTime(row.ends_at)}`
              : "未设结束时间"}
          </p>
        </div>
      ),
    },
    {
      key: "sort_order",
      label: "排序",
      align: "right",
      render: (row) =>
        row.kind === "HOT" ? (
          <span className="text-xs text-muted-foreground">按上架时间</span>
        ) : (
          row.sort_order
        ),
    },
    {
      key: "visibility",
      label: "公开状态",
      align: "center",
      render: (row) => <Status {...contentVisibility(row)} />,
    },
    {
      key: "is_active",
      label: "启用",
      align: "center",
      render: (row) => (
        <ResourceToggle
          resource={spec.resource}
          row={row}
          field="is_active"
          canEdit={canEdit}
          locked={locked}
          onSaved={reload}
        />
      ),
    },
  ]
}

export function buildClubRewardColumns(
  optionLabel: (key: string, value: unknown) => string,
): Column[] {
  return [
    { key: "name", label: "好礼", render: (row) => directoryIdentity(row, Gift) },
    {
      key: "kind",
      label: "交付与身份",
      render: (row) => (
        <div className="min-w-28">
          <Badge variant="secondary">
            {row.kind_label || optionLabel("kind", row.kind)}
          </Badge>
          <p className="mt-2 text-[11px] text-muted-foreground">
            {optionLabel("audience", row.audience)}
          </p>
          {row.service && (
            <p className="mt-1 text-[10px] text-muted-foreground">
              关联服务 #{row.service}
            </p>
          )}
        </div>
      ),
    },
    {
      key: "point_cost",
      label: "兑换 / 权益",
      align: "right",
      render: (row) => (
        <div className="min-w-32">
          <p className="text-sm font-semibold tabular-nums">
            {Number(row.point_cost).toLocaleString()}{" "}
            <span className="text-[11px] font-normal text-muted-foreground">
              积分
            </span>
          </p>
          <p className="mt-2 text-[11px] text-muted-foreground">
            {row.kind === "BALANCE"
              ? `到账 ${amountToPilotCoin(row.balance_amount, row.coin_units_per_coin)} ${coinUnit()}`
              : row.kind === "POINTS"
                ? `奖励 ${row.point_value} 积分`
                : row.duration_months
                  ? `${row.duration_months} 个自然月`
                  : row.duration_days
                    ? `${row.duration_days} 天`
                    : ["TAG", "NAMING"].includes(row.kind)
                      ? "未设到期日"
                      : "兑换后补充交付资料"}
          </p>
        </div>
      ),
    },
    {
      key: "stock",
      label: "库存 / 已兑换",
      align: "right",
      render: (row) => (
        <div className="min-w-24">
          <p
            className={`text-xs font-medium tabular-nums ${row.stock === 0 ? "text-destructive" : ""}`}
          >
            {row.stock == null
              ? "不限库存"
              : row.stock === 0
                ? "已兑完"
                : `剩余 ${row.stock} 份`}
          </p>
          <p className="mt-2 text-[11px] text-muted-foreground">
            已兑换 {row.redeemed_count}
          </p>
        </div>
      ),
    },
    {
      key: "visibility",
      label: "商城状态",
      align: "center",
      render: (row) => (
        <div>
          <div className="flex min-w-32 flex-wrap justify-center gap-2">
            <Status
              value={row.is_active}
              label={row.is_active ? "已启用" : "已停用"}
              readState={typeof row.is_active === "boolean" ? undefined : "unread"}
              tone={row.is_active ? "success" : "muted"}
            />
            <Status label={row.in_shop ? "商城展示" : "商城隐藏"} tone={row.in_shop ? "primary" : "muted"} readState={typeof row.in_shop === "boolean" ? undefined : "unread"} />
          </div>
          {(row.is_active === false ||
            row.in_shop === false ||
            row.audience === "PROVIDER") && (
            <p className="mt-2 text-[10px] leading-4 text-muted-foreground">
              老板端不可见：
              {row.is_active === false
                ? "好礼已停用"
                : row.in_shop === false
                  ? "未在商城展示"
                  : "仅陪玩可用"}
            </p>
          )}
        </div>
      ),
    },
    { key: "sort_order", label: "排序", align: "right" },
  ]
}

export function buildBroadcastRuleColumns(
  spec: ResourceSpec,
  canEdit: boolean,
  locked: boolean,
  reload: () => void,
  optionLabel: (key: string, value: unknown) => string,
): Column[] {
  return [
    {
      key: "kind",
      label: "播报事件",
      render: (row) =>
        directoryIdentity(
          { ...row, name: optionLabel("kind", row.kind), code: row.kind },
          Megaphone
        ),
    },
    {
      key: "template",
      label: "内容模板",
      render: (row) => (
        <p className="max-w-lg text-sm leading-6 break-words whitespace-pre-wrap">
          {row.template}
        </p>
      ),
    },
    {
      key: "visible_hours",
      label: "展示时长",
      align: "right",
      render: (row) => (
        <span className="tabular-nums">{row.visible_hours} 小时</span>
      ),
    },
    { key: "sort_order", label: "排序", align: "right" },
    {
      key: "mask_nickname",
      label: "昵称保护",
      align: "center",
      render: (row) => (
        <Status label={row.mask_nickname ? "已脱敏" : "完整昵称"} tone={row.mask_nickname ? "primary" : "muted"} readState={typeof row.mask_nickname === "boolean" ? undefined : "unread"} />
      ),
    },
    {
      key: "enabled",
      label: "状态",
      align: "center",
      render: (row) => (
        <ResourceToggle
          resource={spec.resource}
          row={row}
          field="enabled"
          canEdit={canEdit}
          locked={locked}
          onSaved={reload}
        />
      ),
    },
  ]
}
