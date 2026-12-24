import { coinUnit } from "@pilot/shared"
import { Status, type Column, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { displayCoin } from "./FinancialShared"

export function buildWalletColumns({
  hasPerm,
  fundsLocked,
  onNavigate,
  onOperation,
}: {
  hasPerm: (perm: string) => boolean
  fundsLocked: boolean
  onNavigate: (path: string) => void
  onOperation: (operation: { kind: string; row: Row }) => void
}): Column[] {
  return [
    {
      key: "nickname",
      label: "账户",
      render: (row) => (
        <div className="fin-identity">
          <span className="fin-avatar">
            {(row.nickname || row.username || "?").slice(0, 1)}
          </span>
          <div>
            <p className="font-medium">{row.nickname || row.username}</p>
            <small>
              {row.boss_no || "无编号"} · {row.username}
            </small>
            <small>
              {row.user_role === "PROVIDER" ? "陪玩" : "老板"}
              {row.phone ? " · " + row.phone : ""}
            </small>
          </div>
        </div>
      ),
    },
    {
      key: "balance",
      label: "可用余额",
      render: (row) => `${displayCoin(row.balance, row.coin_units_per_coin)} ${coinUnit()}`,
    },
    {
      key: "frozen_amount",
      label: "冻结金额",
      render: (row) =>
        `${displayCoin(row.frozen_amount, row.coin_units_per_coin)} ${coinUnit()}`,
    },
    {
      align: "right",
      key: "total_recharge",
      label: "累计实充",
      render: (row) =>
        `${displayCoin(row.total_recharge, row.coin_units_per_coin)} ${coinUnit()}`,
    },
    {
      align: "right",
      key: "total_gift",
      label: "累计赠送",
      render: (row) =>
        `${displayCoin(row.total_gift, row.coin_units_per_coin)} ${coinUnit()}`,
    },
    {
      key: "is_active",
      label: "状态",
      render: (row) => (
        <Status
          value={row.is_active}
          readState={typeof row.is_active === "boolean" ? undefined : "unread"}
          label={row.is_active ? "正常" : "停用"}
        />
      ),
    },
    {
      key: "actions",
      label: "操作",
      render: (row) => (
        <div className="ml-auto flex max-w-80 flex-wrap justify-end gap-1">
          {hasPerm("transaction:view") && (
            <Button
              actionTone="read"
              size="sm"
              variant="ghost"
              onClick={() => onNavigate(`/transactions?wallet_id=${row.id}`)}
            >
              流水
            </Button>
          )}
          {hasPerm("recharge:view") && (
            <Button
              actionTone="history"
              size="sm"
              variant="ghost"
              onClick={() => onNavigate(`/recharge-records?wallet_id=${row.id}`)}
            >
              充值记录
            </Button>
          )}
          {hasPerm("wallet:recharge") &&
            row.is_active &&
            row.user_role === "CUSTOMER" && (
              <Button
                actionTone="credit"
                size="sm"
                variant="outline"
                disabled={fundsLocked}
                onClick={() => onOperation({ kind: "recharge", row })}
              >
                充值
              </Button>
            )}
          {hasPerm("wallet:adjust") &&
            row.is_active &&
            (row.user_role === "CUSTOMER" || row.user_role === "PROVIDER") && (
              <Button
                actionTone="adjust"
                size="sm"
                variant="outline"
                disabled={fundsLocked}
                onClick={() => onOperation({ kind: "adjust", row })}
              >
                调账
              </Button>
            )}
        </div>
      ),
    },
  ]
}
