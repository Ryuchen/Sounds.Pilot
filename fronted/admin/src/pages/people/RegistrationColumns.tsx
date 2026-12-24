import { coinUnit, formatRmb } from "@pilot/shared"
import { Status, type Column } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Banknote, Clock3, FileCheck2 } from "@/components/ui/icons"
import { formatDateTime } from "@/lib/format"
import { depositCoins, registrationPositionText } from "./people-helpers"

export function buildRegistrationColumns({
  canAudit,
  onSelect,
}: {
  canAudit: boolean
  onSelect: (id: number) => void
}): Column[] {
  return [
    {
      key: "display_name",
      label: "申请 / 账号",
      render: (row) => {
        const displayName = String(
          row.display_name || row.username || "未填写昵称",
        )
        const meta = [
          row.id != null && row.id !== "" ? `#${row.id}` : null,
          row.username != null && row.username !== "" ? row.username : null,
          row.revision != null && row.revision !== ""
            ? `v${row.revision}`
            : null,
        ]
          .filter((part) => part != null)
          .join(" · ")
        const position = registrationPositionText(row)
        return (
          <div className="admin-registration-identity">
            <span>{displayName.slice(0, 1)}</span>
            <div className="min-w-0">
              <button
                type="button"
                className="inline-block max-w-full truncate text-left"
                title={displayName}
                onClick={() => onSelect(row.id)}
              >
                {displayName}
              </button>
              {meta ? (
                <p className="truncate" title={meta}>
                  {meta}
                </p>
              ) : null}
              {position ? (
                <p className="truncate" title={`招聘岗位 ${position}`}>
                  招聘岗位 {position}
                </p>
              ) : null}
            </div>
          </div>
        )
      },
    },
    {
      key: "real_name",
      label: "申报身份",
      render: (row) => (
        <>
          <p>{row.real_name}</p>
          <p className="mt-1 text-xs text-muted-foreground">{row.phone}</p>
          <p className="mt-1 font-mono text-xs text-muted-foreground">
            {row.id_number_masked}
          </p>
        </>
      ),
    },
    {
      key: "deposit_mode",
      label: "押金方式",
      render: (row) => (
        <>
          <p className="flex items-center gap-2">
            <Banknote size={16} />
            {row.deposit_mode === "CASH" ? "现金押金" : "单抵押金"}
          </p>
          <p className="mt-1 text-xs text-muted-foreground">
            应缴{" "}
            {row.deposit_mode === "CASH"
              ? `${formatRmb(row.deposit_required)} 元`
              : `${depositCoins(row.deposit_required)} ${coinUnit()}`}
          </p>
          {row.status === "APPROVED" && (
            <p className="mt-1 text-xs text-muted-foreground">
              {row.deposit_mode === "CASH"
                ? `登记现金 ${formatRmb(row.deposit_paid)} 元`
                : "不登记现金押金"}
            </p>
          )}
        </>
      ),
    },
    {
      key: "materials",
      label: "审核材料",
      render: (row) => {
        const count = [
          row.id_front_url,
          row.id_back_url,
          row.deposit_mode === "CASH" && row.deposit_proof_url,
        ].filter(Boolean).length
        const required = row.deposit_mode === "CASH" ? 3 : 2
        return (
          <div className="admin-registration-material-count">
            <FileCheck2 size={18} />
            <div>
              <p>
                {count} / {required} 份附件
              </p>
              <small>进入详情读取并人工核对</small>
            </div>
          </div>
        )
      },
    },
    {
      key: "status",
      label: "状态 / 提交时间",
      render: (row) => (
        <>
          <Status value={row.status} label={row.status_display} />
          <p className="mt-2 flex items-center gap-1 text-xs whitespace-nowrap text-muted-foreground">
            <Clock3 size={12} />
            {formatDateTime(row.submitted_at)}
          </p>
        </>
      ),
    },
    {
      key: "actions",
      label: "操作",
      align: "right",
      render: (row) => (
        <Button
          size="sm"
          variant={row.status === "PENDING" ? "default" : "ghost"}
          onClick={() => onSelect(row.id)}
        >
          {row.status === "PENDING" && canAudit ? "查看并审核" : "查看详情"}
        </Button>
      ),
    },
  ]
}
