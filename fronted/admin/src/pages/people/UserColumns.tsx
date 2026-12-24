import { coinUnit } from "@pilot/shared"
import { Status, type Column, type Row } from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"

export function buildUserColumns({
  hasPerm,
  onOperation,
}: {
  hasPerm: (perm: string) => boolean
  onOperation: (operation: { kind: string; row: Row }) => void
}): Column[] {
  return [
    {
      key: "nickname",
      label: "老板",
      render: (row) => {
        const displayName = String(row.nickname || row.username || "—")
        const identityMeta = [row.entity_no || row.boss_no, row.username]
          .filter((value) => value != null && value !== "")
          .join(" · ")
        return (
          <>
            <p
              className="max-w-[190px] truncate font-medium"
              title={displayName}
            >
              {displayName}
            </p>
            <p
              className="max-w-[190px] truncate text-xs text-muted-foreground"
              title={identityMeta || "—"}
            >
              {identityMeta || "—"}
            </p>
          </>
        )
      },
    },
    {
      key: "real_name",
      label: "姓名 / 手机",
      render: (row) => (
        <>
          <p>{row.real_name || "—"}</p>
          <p className="text-xs text-muted-foreground">
            {row.phone || "未填写"}
          </p>
        </>
      ),
    },
    { key: "boss_type_name", label: "老板分级" },
    {
      key: "wallet_balance",
      label: "钱包余额",
      render: (row) => (
        <DataValue known={row.wallet_balance != null}>
          <span className="whitespace-nowrap tabular-nums">
            {amountToPilotCoin(row.wallet_balance, row.coin_units_per_coin)}{" "}
            {coinUnit()}
          </span>
        </DataValue>
      ),
    },
    {
      key: "inviter_name",
      label: "推荐人 / 返佣",
      render: (row) => (
        <>
          {row.inviter_name || "无"}
          <p className="text-xs text-muted-foreground">
            {row.inviter_commission_rate == null
              ? "—"
              : `${row.inviter_commission_rate}%`}
          </p>
        </>
      ),
    },
    {
      key: "state",
      label: "账户 / 登录",
      render: (row) => (
        <div className="min-w-[96px] space-y-1">
          <Status
            value={
              row.is_active == null
                ? undefined
                : row.is_active
                  ? "ACTIVE"
                  : "DISABLED"
            }
            label={
              row.is_active == null
                ? undefined
                : row.is_active
                  ? "账户正常"
                  : "账户停用"
            }
          />
          <p className="text-xs text-muted-foreground">
            <Status
              value={
                row.can_login == null
                  ? undefined
                  : row.can_login
                    ? "ENABLED"
                    : "BANNED"
              }
              label={
                row.can_login == null
                  ? undefined
                  : row.can_login
                    ? "允许登录"
                    : "登录封禁"
              }
            />
          </p>
        </div>
      ),
    },
    {
      key: "last_active_at",
      label: "最近活跃",
      render: (row) => formatDateTime(row.last_active_at),
    },
    {
      key: "actions",
      label: "操作",
      headerAlign: "center",
      render: (row) => (
        <div className="admin-user-actions ml-auto flex w-full max-w-80 flex-wrap justify-end gap-1">
          {hasPerm("user:edit") && (
            <Button
              actionTone="edit"
              size="xs"
              variant="outline"
              onClick={() => onOperation({ kind: "edit", row })}
            >
              编辑
            </Button>
          )}
          <Button
            actionTone="history"
            size="xs"
            variant="ghost"
            onClick={() => onOperation({ kind: "ban-history", row })}
          >
            封禁记录
          </Button>
          {hasPerm("user:ban") && (
            <>
              <Button
                actionTone="adjust"
                size="xs"
                variant="ghost"
                onClick={() => onOperation({ kind: "ban", row })}
              >
                封禁
              </Button>
              <Button
                actionTone="approve"
                size="xs"
                variant="ghost"
                onClick={() => onOperation({ kind: "unban", row })}
              >
                解封
              </Button>
            </>
          )}
          {hasPerm("user:retire") && (
            <Button
              actionTone="reject"
              size="xs"
              variant="ghost"
              aria-label={`退店清空 ${row.nickname || row.username}（编号 ${row.id}）`}
              onClick={() => onOperation({ kind: "retire", row })}
            >
              退店清空
            </Button>
          )}
        </div>
      ),
    },
  ]
}
