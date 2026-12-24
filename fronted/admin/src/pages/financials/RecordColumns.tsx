import { coinUnit } from "@pilot/shared"
import { Link } from "react-router"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import PrivateImage from "@/components/PrivateImage"
import { Status, type Column, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { transactionTypeLabel } from "@/lib/dict"
import { formatDateTime } from "@/lib/format"
import { hasMoneyAmount, rmb as financialRmb } from "@/lib/payroll"
import { displayCoin } from "./FinancialShared"

export type RecordKind = "transactions" | "recharge-records" | "dispose-records"

export function shouldHideSystemTransactionRemark({
  txType,
  remark,
  orderNo,
  isReversal,
}: {
  txType: unknown
  remark: unknown
  orderNo: unknown
  isReversal: unknown
}): boolean {
  if (txType !== "SHOP_INCOME" || isReversal) return false
  if (typeof remark !== "string" || typeof orderNo !== "string" || !orderNo) {
    return false
  }
  return (
    remark === `平台收入：${orderNo}` ||
    remark === `礼物平台收入：${orderNo}`
  )
}

export function buildRecordColumns({
  kind,
  hasPerm,
  onViewOriginal,
  onViewDisposeDetail,
  onGiftDecision,
}: {
  kind: RecordKind
  hasPerm: (perm: string) => boolean
  onViewOriginal: (id: number) => void
  onViewDisposeDetail: (row: Row) => void
  onGiftDecision: (row: Row, decision: "APPROVED" | "REJECTED") => void
}): Column[] {
  if (kind === "transactions") {
    return [
      {
        key: "identity",
        label: "流水 / 账户",
        render: (row) => (
          <div>
            <div className="flex items-center gap-2">
              <strong>
                {transactionTypeLabel(row.tx_type, row.tx_type_display)}
              </strong>
              <Status value={row.status} label={row.status_display} />
            </div>
            <p className="mt-1 text-xs text-muted-foreground">{row.tx_no}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {row.username} · 钱包 #{row.wallet}
            </p>
            {["EARNINGS_FREEZE", "EARNINGS_UNFREEZE"].includes(row.tx_type) && (
              <p className="mt-2 rounded-md bg-primary/5 p-2 text-xs leading-5 text-muted-foreground">
                {row.tx_type === "EARNINGS_FREEZE" ? "余额转入冻结资金" : "冻结资金转回余额"}
              </p>
            )}
          </div>
        ),
      },
      {
        key: "amount",
        label: "金额 / 余额",
        align: "right",
        render: (row) => (
          <div>
            <p
              className={
                "fin-row-amount " +
                (Number(row.amount) > 0 && row.status === "SUCCESS" ? "text-success" : "")
              }
            >
              {Number(row.amount) > 0 ? "+" : ""}
              {displayCoin(row.amount, row.coin_units_per_coin)} <small>{coinUnit()}</small>
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              变动前 {displayCoin(row.balance_before, row.coin_units_per_coin)}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              变动后 {displayCoin(row.balance_after, row.coin_units_per_coin)} {coinUnit()}
            </p>
          </div>
        ),
      },
      {
        key: "reference",
        label: "关联订单与冲正",
        className: "max-w-96 whitespace-normal",
        render: (row) => (
          <div>
            {row.order_no ? (
              hasPerm("order:view") ? (
                <Link
                  className="inline-flex min-h-6 items-center text-primary hover:underline"
                  to={`/orders?keyword=${encodeURIComponent(row.order_no)}`}
                >
                  {row.order_no}
                </Link>
              ) : (
                <span>{row.order_no}</span>
              )
            ) : (
              <span className="text-muted-foreground">未关联订单</span>
            )}
            {row.is_reversal && (
              <Button
                variant="link"
                size="sm"
                className="block"
                onClick={() => onViewOriginal(row.reversal_of)}
              >
                查看原流水 #{row.reversal_of}
              </Button>
            )}
            {row.remark &&
              !shouldHideSystemTransactionRemark({
                txType: row.tx_type,
                remark: row.remark,
                orderNo: row.order_no,
                isReversal: row.is_reversal,
              }) && (
                <p className="mt-2 text-xs leading-5 text-muted-foreground">
                  {row.remark}
                </p>
              )}
          </div>
        ),
      },
      {
        key: "operator",
        label: "经办记录",
        render: (row) => (
          <div>
            <p>{row.operator_name || "—"}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {formatDateTime(row.created_at)}
            </p>
          </div>
        ),
      },
    ]
  }
  if (kind === "recharge-records") {
    return [
      {
        key: "identity",
        label: "收款账户",
        render: (row) => (
          <div className="fin-identity">
            <span className="fin-avatar">
              {(row.nickname || row.username || "账户").slice(0, 1)}
            </span>
            <div>
              <p className="font-medium">{row.nickname || row.username}</p>
              <small>
                {row.user_role === "PROVIDER" ? "陪玩" : "老板"} ·{" "}
                {row.boss_no || "未记录编号"}
              </small>
              <small>
                {row.username}
                {row.phone ? ` · ${row.phone}` : ""}
              </small>
            </div>
          </div>
        ),
      },
      {
        key: "amount",
        label: "到账明细",
        align: "right",
        render: (row) => (
          <div>
            <p className="font-semibold">实收 {financialRmb(row.paid_fen)}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              实充 {displayCoin(row.amount, row.coin_units_per_coin)} {coinUnit()}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              赠送 {displayCoin(row.gift_amount, row.coin_units_per_coin)} {coinUnit()}
            </p>
            <p className="mt-2 font-semibold text-success">
              合计 +{displayCoin(row.total_amount, row.coin_units_per_coin)} {coinUnit()}
            </p>
            {row.gift_approval && (
              <p className="mt-2 text-xs">
                赠送审批{" "}
                <Status
                  value={row.gift_approval.status}
                  label={
                    (
                      {
                        PENDING: "待审批",
                        APPROVED: "已通过",
                        REJECTED: "已驳回并发放标准赠送",
                      } as Record<string, string>
                    )[row.gift_approval.status]
                  }
                />
              </p>
            )}
            {row.gift_approval?.status === "PENDING" &&
              hasPerm("recharge:gift_approve") && (
                <div className="mt-2 flex flex-wrap gap-2">
                  <Button
                    actionTone="approve"
                    size="sm"
                    variant="outline"
                    onClick={() => onGiftDecision(row, "APPROVED")}
                  >
                    通过
                  </Button>
                  <Button
                    actionTone="reject"
                    size="sm"
                    variant="outline"
                    onClick={() => onGiftDecision(row, "REJECTED")}
                  >
                    驳回
                  </Button>
                </div>
              )}
          </div>
        ),
      },
      {
        key: "proof",
        label: "流水与凭证",
        className: "max-w-80 whitespace-normal",
        render: (row) => (
          <div>
            <p>{row.trade_no || "未记录收款流水号"}</p>
            {row.wechat_intent_id && (
              <p className="mt-1 text-xs text-muted-foreground">
                微信支付 · 原充值 #{row.wechat_intent_id}
              </p>
            )}
            {(!row.wechat_intent_id || row.proof_image_url) && (
              <PrivateImage
                label="收款凭证"
                urls={[row.proof_image_url]}
                previewSkeleton={<AdminPageSkeleton page="recharge-proof" />}
              />
            )}
          </div>
        ),
      },
      {
        key: "operator",
        label: "经办记录",
        className: "max-w-72 whitespace-normal",
        render: (row) => (
          <div>
            <p>{row.operator_name || "—"}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {formatDateTime(row.created_at)}
            </p>
            {row.remark && (
              <p className="mt-2 text-xs leading-5 text-muted-foreground">{row.remark}</p>
            )}
            {hasPerm("salary:edit") && (
              <Button variant="ghost" size="sm" asChild>
                <Link to={`/salary-activities?kind=RECHARGE&source_id=${row.id}`}>
                  核实充值业绩
                </Link>
              </Button>
            )}
          </div>
        ),
      },
    ]
  }
  return [
    {
      key: "identity",
      label: "陪玩 / 账号",
      render: (row) => (
        <div>
          <p className="font-medium">{row.nickname || "陪玩待核对"}</p>
          <p className="mt-1 text-xs text-muted-foreground">{row.username || "未记录"}</p>
        </div>
      ),
    },
    {
      key: "amount",
      label: "类型 / 金额",
      align: "right",
      render: (row) => {
        const known = hasMoneyAmount(row.amount)
        const penalty = row.dispose_type === "PENALTY"
        const reward = row.dispose_type === "REWARD"
        const amount = known && penalty ? -Number(row.amount) : row.amount
        return (
          <div>
            <Status
              value={row.dispose_type}
              label={row.dispose_type_display}
              tone={reward ? "success" : penalty ? "destructive" : "muted"}
            />
            <p
              className={
                "fin-row-amount mt-2 " +
                (reward ? "text-success" : penalty ? "text-destructive" : "")
              }
            >
              {known && reward ? "+" : ""}
              {displayCoin(amount, row.coin_units_per_coin)} <small>{coinUnit()}</small>
            </p>
          </div>
        )
      },
    },
    { key: "reason", label: "奖惩原因", className: "max-w-96 whitespace-normal" },
    {
      key: "operator",
      label: "经办记录",
      render: (row) => (
        <div>
          <p>{row.operator_name || "—"}</p>
          <p className="mt-1 text-xs text-muted-foreground">
            {formatDateTime(row.created_at)}
          </p>
        </div>
      ),
    },
    {
      key: "actions",
      label: "详情",
      render: (row) => (
        <Button variant="outline" size="sm" onClick={() => onViewDisposeDetail(row)}>
          查看详情
        </Button>
      ),
    },
  ]
}
