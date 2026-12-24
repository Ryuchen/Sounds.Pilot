import { coinUnit } from "@pilot/shared"
import { Status, type Column, type Row } from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { ProviderVerification } from "./PeopleShared"
import { depositCoins, providerStatusText } from "./people-helpers"

export function buildEscortColumns({
  onSelectDetail,
}: {
  onSelectDetail: (row: Row) => void
}): Column[] {
  return [
    {
      key: "display_name",
      label: "陪玩",
      render: (row) => {
        const displayName = String(
          row.display_name || row.username || "未填写昵称",
        )
        const identityMeta = [row.escort_no, row.username]
          .filter((value) => value != null && value !== "")
          .join(" · ")
        const profileMeta = [row.gender_display, row.level_name]
          .filter((value) => value != null && value !== "")
          .join(" · ")
        return (
          <div className="flex items-center gap-3">
            {row.avatar_url ? (
              <img
                src={row.avatar_url}
                alt=""
                width={40}
                height={40}
                className="size-10 shrink-0 rounded-full object-cover"
              />
            ) : (
              <span className="admin-provider-avatar-fallback">
                {displayName.slice(0, 1)}
              </span>
            )}
            <div className="min-w-0">
              <button
                type="button"
                className="inline-block max-w-full truncate text-left text-sm font-medium text-primary hover:underline"
                title={displayName}
                onClick={() => onSelectDetail(row)}
              >
                {displayName}
              </button>
              {identityMeta ? (
                <p
                  className="mt-1 truncate font-mono text-xs text-muted-foreground"
                  title={identityMeta}
                >
                  {identityMeta}
                </p>
              ) : null}
              {profileMeta ? (
                <p className="mt-1 text-xs text-muted-foreground">
                  {profileMeta}
                </p>
              ) : null}
            </div>
          </div>
        )
      },
    },
    {
      key: "gender_display",
      label: "服务范围",
      render: (row) => (
        <>
          <div className="flex max-w-60 flex-wrap gap-1">
            {(row.game_category_names || []).map((name: string) => (
              <Badge key={name} variant="secondary">
                {name}
              </Badge>
            ))}
            {!Array.isArray(row.game_category_names) ? (
              <Status readState="unread" />
            ) : (
              row.game_category_names.length === 0 && (
                <Status value="UNCONFIGURED" label="尚未配置游戏" />
              )
            )}
          </div>
          <p className="mt-2 text-xs text-muted-foreground">
            {row.service_item_names?.length ?? "—"} 项服务技能
          </p>
        </>
      ),
    },
    {
      key: "qualifications",
      label: "接单资格",
      render: (row) => {
        if (
          !Array.isArray(row.qualifications) ||
          row.qualifications.some(
            (item: Row) => typeof item.is_active !== "boolean",
          )
        )
          return <Status readState="unread" />
        const active = row.qualifications.filter((item: Row) => item.is_active)
        return active.length ? (
          <div className="admin-provider-qualification-summary">
            <strong>{active.length} 项启用资格</strong>
            <p className="max-w-44 truncate text-muted-foreground">
              {active
                .map(
                  (item: Row) =>
                    `${item.game_category_name} · ${item.grade_name}`,
                )
                .join(" / ")}
            </p>
          </div>
        ) : (
          <Status
            value={row.qualifications.length ? "DISABLED" : "UNCONFIGURED"}
            label={row.qualifications.length ? "资格均已停用" : "资格未配置"}
          />
        )
      },
    },
    {
      key: "status",
      label: "状态 / 认证",
      render: (row) => (
        <>
          <Status
            value={row.status}
            label={providerStatusText(row.status)}
            tone={
              row.status === "AVAILABLE"
                ? "success"
                : row.status === "BUSY"
                  ? "warning"
                  : "muted"
            }
          />
          <div className="mt-1">
            <ProviderVerification value={row.is_verified} />
          </div>
        </>
      ),
    },
    {
      key: "deposit_paid",
      label: "已缴 / 应缴押金",
      render: (row) => (
        <>
          <p>
            <DataValue known={row.deposit_paid != null}>
              {depositCoins(row.deposit_paid)}
            </DataValue>{" "}
            /{" "}
            <DataValue
              known={
                (row.effective_deposit_required ?? row.deposit_required) != null
              }
            >
              {depositCoins(
                row.effective_deposit_required ?? row.deposit_required,
              )}
            </DataValue>{" "}
            {coinUnit()}
          </p>
          <p className="text-xs text-muted-foreground">
            {row.deposit_mode === "EARNINGS"
              ? "单抵模式"
              : row.deposit_mode === "CASH"
                ? "现金模式"
                : "—"}
          </p>
        </>
      ),
    },
    {
      key: "completed_order_count",
      label: "业绩",
      align: "right",
      render: (row) => (
        <>
          <strong className="text-xs font-medium">
            {row.rating_avg == null ? "—" : Number(row.rating_avg).toFixed(2)}{" "}
            分
          </strong>
          <p className="mt-1 text-xs text-muted-foreground">
            {row.completed_order_count ?? "—"} 完成单
          </p>
        </>
      ),
    },
    {
      key: "pass_tier_display",
      label: "通行证",
      render: (row) => (
        <>
          <Status
            value={row.active_pass_tier}
            label={
              row.pass_tier_display ||
              (row.active_pass_tier === null ? "无通行证" : undefined)
            }
            tone="muted"
          />
          {row.recommendation_slot && (
            <p className="mt-1 text-xs text-primary">
              推荐位 {row.recommendation_slot}
            </p>
          )}
        </>
      ),
    },
    {
      key: "actions",
      label: "操作",
      align: "right",
      render: (row) => (
        <Button size="sm" variant="ghost" onClick={() => onSelectDetail(row)}>
          查看档案
        </Button>
      ),
    },
  ]
}
