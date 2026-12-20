import { coinUnit } from "@pilot/shared"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  Feedback,
  Field,
  FormSection,
  MutationDialog,
  Status,
  type Row,
} from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { enumLabel } from "@/lib/labels"

const detailFieldLabels: Row = {
  name: "收件人",
  recipient: "收件人",
  phone: "联系手机",
  address: "收货地址",
  game_name: "游戏昵称",
  game_id: "游戏账号",
  game_uid: "游戏账号",
  provider_name: "指定陪玩",
  tag: "TAG 内容",
  naming: "冠名内容",
  note: "备注",
}

export function ClaimDetailDialog({
  id,
  claim,
  loading,
  error,
  operationsLocked,
  canFulfill,
  onClose,
  onReload,
  onSelectAction,
}: {
  id: number | null
  claim: Row | null | undefined
  loading: boolean
  error: string
  operationsLocked: boolean
  canFulfill: boolean
  onClose: () => void
  onReload: () => void
  onSelectAction: (nextAction: string) => void
}) {
  return (
    <Dialog
      open={!!id}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="max-h-[94dvh] overflow-y-auto sm:max-w-[1120px]">
        <DialogHeader>
          <div className="flex flex-wrap items-center gap-2">
            <DialogTitle>权益交付 #{id}</DialogTitle>
            {claim && (
              <Status value={claim.status} label={claim.status_label} />
            )}
          </div>
          <DialogDescription>
            {claim
              ? `${claim.name_snapshot} · ${claim.account_name}`
              : "核对历史权益、私密交付资料与处理记录。"}
          </DialogDescription>
        </DialogHeader>
        <div className="admin-source-editor grid items-start gap-5 xl:grid-cols-[minmax(0,1fr)_340px]">
          <div className="space-y-4">
            <FormSection title="历史权益快照" className="bg-muted/15">
              <DataRegion
                label="历史权益快照"
                loading={loading}
                hasSnapshot={!!claim}
                error={error}
                retry={onReload}
              >
                {claim && (
                  <dl className="grid gap-x-5 gap-y-4 sm:grid-cols-2">
                    {[
                      ["权益名称", claim.name_snapshot],
                      [
                        "申请人",
                        `${enumLabel(claim.account_type)} · ${claim.account_name} #${claim.account}`,
                      ],
                      [
                        "来源",
                        `${enumLabel(claim.source)}${claim.source_order ? ` · 订单 #${claim.source_order}` : ""}`,
                      ],
                      ["创建时间", formatDateTime(claim.created_at)],
                      [
                        "权益时长",
                        claim.duration_months
                          ? `${claim.duration_months} 个月`
                          : claim.duration_days
                            ? `${claim.duration_days} 天`
                            : "以权益规格为准",
                      ],
                      [
                        "展示类型",
                        claim.kind_snapshot === "TAG"
                          ? claim.highlighted
                            ? "高亮 TAG"
                            : "普通 TAG"
                          : enumLabel(claim.kind_snapshot),
                      ],
                      ...(claim.points_spent > 0
                        ? [
                            [
                              "兑换积分",
                              `${claim.points_spent} 积分${claim.points_returned ? " · 已退回" : ""}`,
                            ],
                          ]
                        : []),
                      ...(claim.kind_snapshot === "BALANCE"
                        ? [
                            [
                              "到账余额",
                              typeof claim.balance_amount === "number"
                                ? `${amountToPilotCoin(claim.balance_amount, claim.coin_units_per_coin)} ${coinUnit()}`
                                : "待核对",
                            ],
                          ]
                        : []),
                      ...(claim.expires_at
                        ? [["有效期至", formatDateTime(claim.expires_at)]]
                        : []),
                      ...(claim.completed_at
                        ? [["完成时间", formatDateTime(claim.completed_at)]]
                        : []),
                      ...(claim.delivery_note
                        ? [["交付说明", claim.delivery_note]]
                        : []),
                      ...(claim.tag_suspension_reason
                        ? [["标签暂停原因", claim.tag_suspension_reason]]
                        : []),
                    ].map(([label, value]) => (
                      <div key={label}>
                        <dt className="text-[11px] text-muted-foreground">
                          {label}
                        </dt>
                        <dd className="mt-1 text-sm leading-5 break-words">
                          {value}
                        </dd>
                      </div>
                    ))}
                  </dl>
                )}
              </DataRegion>
            </FormSection>
            <section className="space-y-3 rounded-xl border p-4">
              <h3 className="text-sm font-semibold">私密交付资料</h3>
              <DataRegion
                label="私密交付资料"
                loading={loading}
                hasSnapshot={!!claim}
              >
                {claim && (
                  <>
                    <dl className="grid grid-cols-2 gap-3">
                      {Object.entries(claim.details || {}).map(
                        ([key, value]) => (
                          <div
                            key={key}
                            className={`rounded-lg bg-muted/30 px-3 py-2 ${["address", "note"].includes(key) ? "col-span-2" : ""}`}
                          >
                            <dt className="text-xs text-muted-foreground">
                              {detailFieldLabels[key] || key}
                            </dt>
                            <dd className="mt-1 text-sm break-words">
                              {typeof value === "object"
                                ? "请核对关联资料"
                                : String(value)}
                            </dd>
                          </div>
                        )
                      )}
                    </dl>
                    {!Object.keys(claim.details || {}).length && (
                      <p className="rounded-lg border border-dashed p-4 text-center text-xs text-muted-foreground">
                        无需补充交付资料
                      </p>
                    )}
                  </>
                )}
              </DataRegion>
            </section>
            <div className="rounded-xl border p-4">
              <Button variant="outline" disabled className="w-full">
                处理轨迹 · 待开放
              </Button>
            </div>
          </div>
          <aside className="min-w-0 space-y-4 xl:sticky xl:top-0">
            {claim && ["COMPLETED", "CANCELLED"].includes(claim.status) && (
              <section className="rounded-xl border bg-muted/15 p-4">
                <p className="text-sm font-semibold">交付记录已归档</p>
                <p className="mt-2 text-xs leading-5 text-muted-foreground">
                  {claim.status === "CANCELLED"
                    ? "已取消，不能恢复为待处理或交付中。"
                    : "历史快照和处理说明保持只读。"}
                </p>
              </section>
            )}
            <fieldset disabled={operationsLocked}>
              <FormSection
                title={
                  claim?.status === "COMPLETED"
                    ? "TAG 展示与记录管理"
                    : "处理本次交付"
                }
              >
                <DataRegion
                  label="交付处理"
                  loading={loading}
                  hasSnapshot={!!claim}
                >
                  {claim && (
                    <div className="flex flex-wrap gap-2">
                      {canFulfill &&
                        ["PENDING", "FULFILLING"].includes(claim.status) &&
                        [
                          ["PENDING", "退回补充资料"],
                          ["FULFILLING", "开始交付"],
                          ["COMPLETED", "完成交付"],
                          ["CANCELLED", "取消交付"],
                        ]
                          .filter(([status]) =>
                            status != null && status === "PENDING"
                              ? claim.status === "FULFILLING" ||
                                (claim.kind_snapshot === "TAG" &&
                                  claim.status === "PENDING")
                              : status !== claim.status &&
                                (status !== "CANCELLED" ||
                                  claim.source === "REDEMPTION")
                          )
                          .map(([status = "", label = ""]) => (
                            <Button
                              key={status}
                              variant={
                                status === "COMPLETED" ? "default" : "outline"
                              }
                              size="sm"
                              disabled={
                                claim.kind_snapshot === "TAG" &&
                                claim.tag_revision_required &&
                                ["FULFILLING", "COMPLETED"].includes(status)
                              }
                              onClick={() => onSelectAction(status)}
                            >
                              {label}
                            </Button>
                          ))}
                      {canFulfill &&
                        claim.kind_snapshot === "TAG" &&
                        claim.status === "COMPLETED" &&
                        !claim.tag_expired && (
                          <>
                            <Button
                              variant="outline"
                              size="sm"
                              disabled={
                                !!claim.tag_reviewed ||
                                (claim.tag_editable &&
                                  !claim.tag_revision_submitted)
                              }
                              onClick={() => onSelectAction("review-tag")}
                            >
                              审核 TAG
                            </Button>
                            <Button
                              variant="outline"
                              size="sm"
                              disabled={!claim.tag_reviewed}
                              onClick={() => onSelectAction("suspend-tag")}
                            >
                              暂停 TAG 展示
                            </Button>
                          </>
                        )}
                      <Button variant="ghost" size="sm" onClick={onReload}>
                        重新读取
                      </Button>
                    </div>
                  )}
                </DataRegion>
              </FormSection>
            </fieldset>
          </aside>
        </div>
      </DialogContent>
    </Dialog>
  )
}

export function ClaimActionDialog({
  action,
  claim,
  note,
  reviewed,
  blocked,
  operationsLocked,
  onNoteChange,
  onReviewedChange,
  onBlocked,
  onClose,
  onReloadList,
  onReloadDetail,
}: {
  action: string
  claim: Row
  note: string
  reviewed: boolean
  blocked: boolean
  operationsLocked: boolean
  onNoteChange: (value: string) => void
  onReviewedChange: (value: boolean) => void
  onBlocked: () => void
  onClose: () => void
  onReloadList: () => void
  onReloadDetail: () => void
}) {
  return (
    <MutationDialog
      confirmDiscard
      dirty={Boolean(note || reviewed)}
      title={
        action === "review-tag"
          ? "审核 TAG 内容"
          : action === "suspend-tag"
            ? "暂停 TAG 展示"
            : "更新权益交付"
      }
      description={`权益 #${claim.id} · ${claim.account_name} · ${claim.name_snapshot}。${action === "CANCELLED" && claim.source === "REDEMPTION" ? `取消兑换将退回 ${claim.points_spent} 积分并恢复库存。` : "请核对最新资料与权益规格。"}`}
      readOnly={operationsLocked}
      submitVariant={
        action === "CANCELLED" || action === "suspend-tag"
          ? "destructive"
          : "default"
      }
      onClose={onClose}
      disabled={
        blocked || !reviewed || (action !== "review-tag" && !note.trim())
      }
      onSubmit={async () => {
        try {
          if (action === "review-tag" || action === "suspend-tag")
            await request({
              url: `/club-claims/${claim.id}/${action}/`,
              method: "POST",
              data: {
                expected_tag: claim.details?.tag,
                ...(action === "review-tag"
                  ? { tag_reviewed: true }
                  : { reason: note.trim() }),
              },
            })
          else
            await request({
              url: `/club-claims/${claim.id}/process/`,
              method: "POST",
              data: {
                status: action,
                note: note.trim(),
                tag_reviewed: claim.kind_snapshot === "TAG" && reviewed,
                expected_details: claim.details || {},
                expected_status: claim.status,
                expected_terms: {
                  duration_days: claim.duration_days,
                  duration_months: claim.duration_months,
                  highlighted: claim.highlighted,
                },
              },
            })
          toast.success("权益记录已更新")
          onReloadList()
          onReloadDetail()
        } catch (cause: unknown) {
          onBlocked()
          onReloadDetail()
          throw cause
        }
      }}
    >
      {action !== "review-tag" && (
        <Field
          field={{
            key: "claim-note",
            label: action === "suspend-tag" ? "暂停原因" : "处理说明",
            type: "textarea",
            required: true,
          }}
          value={note}
          onChange={onNoteChange}
        />
      )}
      <label className="flex items-start gap-2 text-sm">
        <input
          className="mt-1 size-[18px] shrink-0 accent-primary"
          type="checkbox"
          checked={reviewed}
          onChange={(event) => onReviewedChange(event.target.checked)}
        />
        已核对账号、最新交付资料、权益规格
        {claim.kind_snapshot === "TAG" ? "及 TAG 内容符合要求" : ""}
      </label>
      {blocked && (
        <Feedback message="交付资料、状态或处理结果已变化。请返回详情重新核对后继续。" />
      )}
    </MutationDialog>
  )
}
