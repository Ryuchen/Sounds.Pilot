import { coinUnit, withdrawalPayoutFen } from "@pilot/shared"
import { useState } from "react"
import { toast } from "sonner"
import { Label } from "@pilot/shared/ui"
import { request } from "@/api/request"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { PendingResult } from "@/components/PayrollFields"
import { Details, Feedback, MutationDialog, type Row } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Textarea } from "@/components/ui/textarea"
import { PAYEE_METHOD } from "@/lib/dict"
import { rmb as financialRmb } from "@/lib/payroll"
import { isReviewOutcomeUnknown } from "@/lib/review-outcome"
import { displayCoin } from "./FinancialShared"

export function claimState(row: Row) {
  if (
    !Object.hasOwn(row, "claimed_by_account") ||
    typeof row.claim_is_mine !== "boolean"
  )
    return "unknown"
  return row.claimed_by_account === null
    ? row.claim_is_mine
      ? "unknown"
      : "unclaimed"
    : row.claim_is_mine
      ? "mine"
      : "other"
}

export const claimLabel = (row: Row) =>
  ({
    unknown: "领取状态待核对",
    unclaimed: "未领取",
    mine: "我已领取",
    other: `${row.claimed_by_name || "其他客服"}已领取`,
  })[claimState(row)]

export function WithdrawalDetailDialog({
  detail,
  detailTarget,
  loading,
  error,
  hasPerm,
  onClose,
  onView,
  onOpenAction,
}: {
  detail: Row | null
  detailTarget: number | null
  loading: boolean
  error: string
  hasPerm: (perm: string) => boolean
  onClose: () => void
  onView: (row: Row) => Promise<void>
  onOpenAction: (kind: string) => void
}) {
  const mine = detail && claimState(detail) === "mine"
  return (
    <Dialog
      open={detailTarget !== null || !!detail || loading}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="fin-dialog max-h-[88vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>
            提现申请 #{detail?.id || detailTarget}
          </DialogTitle>
          <DialogDescription>
            收款资料为申请时快照，不能用陪玩当前账户资料替代。
          </DialogDescription>
        </DialogHeader>
        <Feedback
          message={error}
          retry={() => {
            if (detailTarget) void onView({ id: detailTarget })
          }}
        />
        {loading ? (
          <AdminPageSkeleton page="financial-detail" />
        ) : (
          detail && (
            <div className="space-y-4">
              <section className="fin-money-summary">
                <p>预计打款人民币</p>
                <strong>{financialRmb(withdrawalPayoutFen(detail))}</strong>
                <p className="mt-2 text-muted-foreground">
                  {PAYEE_METHOD[detail.payee_method]?.label} · {detail.payee_name} · {detail.payee_account}
                </p>
              </section>
              <Details
                data={detail}
                fields={[
                  ["user_name", "陪玩"],
                  ["provider_username", "账号"],
                  ["payee_name", "收款人"],
                  ["payee_account", "收款账号"],
                  ["payee_method_display", "收款方式"],
                  ["claimed_by_name", "领取人"],
                  ["claimed_at", "领取时间"],
                  ["remark", "申请备注"],
                  ["payout_reference", "打款凭据编号"],
                  ["audit_remark", "审核说明"],
                  ["auditor_name", "审核人"],
                  ["audited_at", "审核时间"],
                ]}
              />
              <div className="fin-dialog-metrics">
                {[
                  ["amount", "申请金额"],
                  ["tax_amount", "扣除费用"],
                  [
                    "actual_amount",
                    ["PAID", "APPROVED"].includes(detail.status) ? "实际打款" : "预计打款",
                  ],
                ].map(([key = "", label = ""]) => (
                  <div key={key}>
                    <p className="text-xs text-muted-foreground">{label}</p>
                    <strong>
                      {key === "actual_amount"
                        ? financialRmb(withdrawalPayoutFen(detail))
                        : `${displayCoin(detail[key], detail.coin_units_per_coin)} ${coinUnit()}`}
                    </strong>
                  </div>
                ))}
              </div>
              <div className="flex flex-wrap gap-2">
                {detail.withdrawal_restricted === true && (
                  <p className="text-sm text-muted-foreground">售后核对期间暂缓提现</p>
                )}
                {detail.status === "PENDING" && detail.workflow_version === 1 && (
                  <p className="text-sm text-muted-foreground">
                    历史申请需先人工核实是否已打款，不能在此直接审核。
                  </p>
                )}
                {detail.status === "PENDING" &&
                  detail.workflow_version === 2 &&
                  hasPerm("withdraw:audit") &&
                  claimState(detail) === "unclaimed" && (
                    <Button actionTone="edit" onClick={() => onOpenAction("claim")}>
                      领取申请
                    </Button>
                  )}
                {detail.status === "PENDING" &&
                  detail.workflow_version === 2 &&
                  hasPerm("withdraw:audit") &&
                  mine && (
                    <>
                      <Button
                        actionTone="approve"
                        disabled={detail.withdrawal_restricted === true}
                        onClick={() => onOpenAction("approve")}
                      >
                        初审通过
                      </Button>
                      <Button
                        actionTone="reject"
                        variant="outline"
                        onClick={() => onOpenAction("reject")}
                      >
                        驳回并解冻
                      </Button>
                    </>
                  )}
                {detail.status === "PENDING" &&
                  detail.workflow_version === 2 &&
                  hasPerm("withdraw:release") &&
                  ["mine", "other"].includes(claimState(detail)) && (
                    <Button
                      actionTone="adjust"
                      variant="outline"
                      onClick={() => onOpenAction("release-claim")}
                    >
                      释放领取
                    </Button>
                  )}
                <Button
                  actionTone="read"
                  variant="outline"
                  onClick={() => void onView(detail)}
                >
                  重新读取
                </Button>
              </div>
            </div>
          )
        )}
      </DialogContent>
    </Dialog>
  )
}

export function WithdrawalActionDialog({
  action,
  detail,
  onClose,
  onUpdated,
}: {
  action: string
  detail: Row
  onClose: () => void
  onUpdated: (next: Row) => void
}) {
  const [reason, setReason] = useState("")
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  return (
    <MutationDialog
      contentClassName="fin-dialog sm:max-w-2xl"
      title={
        action === "claim"
          ? "领取提现申请"
          : action === "approve"
            ? "确认门店初审通过"
            : action === "reject"
              ? "驳回提现"
              : "释放领取"
      }
      description={`申请 #${detail.id} · ${detail.user_name} · 应打款 ${financialRmb(withdrawalPayoutFen(detail))} · ${detail.payee_name} / ${detail.payee_account}`}
      submitVariant={
        action === "reject"
          ? "destructive"
          : action === "release-claim"
            ? "outline"
            : "default"
      }
      onClose={onClose}
      disabled={
        unknown ||
        (action === "approve" && !confirmed) ||
        (["reject", "release-claim"].includes(action) && (!confirmed || !reason.trim()))
      }
      submitText="确认处理"
      onSubmit={async () => {
        const latest = (
          await request<Row>({ url: `/withdrawals/${detail.id}/` })
        ).data
        if (latest.status !== "PENDING")
          throw new Error("申请已经处理，请重新读取。")
        if (
          ["approve", "reject"].includes(action) &&
          claimState(latest) !== "mine"
        )
          throw new Error("申请未由你领取，请重新核对。")
        if (
          action !== "claim" &&
          latest.claimed_at !== detail.claimed_at
        )
          throw new Error("领取状态已经变化，请重新读取。")
        const payload =
          action === "claim"
            ? {}
            : action === "release-claim"
              ? {
                  confirmed_unpaid: true,
                  reason: reason.trim(),
                  expected_claimed_by_account: detail.claimed_by_account,
                  expected_claimed_at: detail.claimed_at,
                }
              : {
                  expected_claimed_at: latest.claimed_at,
                  ...(action === "approve" ? {} : { audit_remark: reason.trim() }),
                }
        try {
          const result = await request<Row>({
            url: `/withdrawals/${detail.id}/${action}/`,
            method: "POST",
            data: payload,
          })
          onUpdated(result.data)
          toast.success("提现申请已更新")
        } catch (cause) {
          setUnknown(isReviewOutcomeUnknown(cause))
          throw cause
        }
      }}
    >
      <p className="rounded-lg border bg-muted/40 p-4 text-sm leading-6">
        {action === "approve"
          ? "初审通过后交由平台财务终审及登记线下打款，资金继续冻结。"
          : action === "reject"
            ? "驳回后申请金额解冻返还给陪玩，请说明原因。"
            : action === "release-claim"
              ? "仅在核实尚未打款后释放。释放后其他审核人可以领取该申请。"
              : "领取后由你核对申请和收款资料，其他客服不能同时初审。"}
      </p>
      {action !== "claim" && (
        <>
          {action !== "approve" && (
            <div className="space-y-2">
              <Label htmlFor="withdraw-reason">原因说明</Label>
              <Textarea
                id="withdraw-reason"
                value={reason}
                onChange={(event) => setReason(event.target.value)}
                maxLength={255}
                required
              />
            </div>
          )}
          <label className="flex items-start gap-2 text-sm">
            <Checkbox
              id="withdraw-confirmation"
              className="mt-1 shrink-0"
              checked={confirmed}
              onCheckedChange={(checked) => setConfirmed(checked === true)}
            />
            {action === "approve"
              ? "已核对申请金额、收款人和收款账号"
              : action === "release-claim"
                ? "已核实该申请尚未打款"
                : "已核对申请及驳回原因"}
          </label>
        </>
      )}
      {unknown && (
        <PendingResult>请返回详情重新读取并核对状态、领取人和打款凭据后继续。</PendingResult>
      )}
    </MutationDialog>
  )
}
