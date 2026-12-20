import { coinUnit, formatRmb } from "@pilot/shared"
import {
  Details,
  ReadOnlyNotice,
  RefreshButton,
  Status,
  type Row,
} from "@/components/business"
import { DataRegion, DataValue } from "@/components/page-data-state"
import PrivateImage from "@/components/PrivateImage"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { formatDateTime } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"
import { RegistrationReviewAside } from "./RegistrationReviewAside"
import { depositCoins } from "./people-helpers"

export function RegistrationDetailDialog({
  id,
  data,
  loading,
  error,
  reload,
  canAudit,
  review,
  setReview,
  onClose,
  onApprove,
  onReject,
}: {
  id: number | null
  data: Row | null | undefined
  loading: boolean
  error: string
  reload: () => void | Promise<unknown>
  canAudit: boolean
  review: Row
  setReview: (update: Row | ((old: Row) => Row)) => void
  onClose: () => void
  onApprove: () => void
  onReject: () => void
}) {
  return (
    <Dialog
      open={!!id}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <DialogContent className="admin-registration-detail-dialog max-h-[92dvh] overflow-y-auto sm:max-w-[1440px]">
        <DialogHeader>
          <DialogTitle>注册申请 #{id}</DialogTitle>
          <DialogDescription>实名资料仅供授权审核人员核验。</DialogDescription>
        </DialogHeader>
        <div className="admin-registration-detail-body space-y-4">
          <div className="flex items-center justify-between gap-3">
            <span className="font-mono text-xs text-muted-foreground">
              申请 #{id} ·{" "}
              <DataValue known={!!data} loading={loading}>
                v{data?.revision}
              </DataValue>
            </span>
            <RefreshButton loading={loading} reload={reload} />
          </div>
          {data && (
            <section className="admin-registration-detail-hero">
              <div>
                <span>
                  {String(data.display_name || data.username).slice(0, 1)}
                </span>
                <div>
                  <h2>
                    {data.display_name || data.username}
                    <Status value={data.status} label={data.status_display} />
                  </h2>
                  <p>
                    #{id} · {data.username} · v{data.revision}
                  </p>
                  <p>
                    {data.real_name} · {data.phone}
                  </p>
                </div>
              </div>
              <dl>
                {[
                  [
                    "押金方式",
                    data.deposit_mode === "CASH" ? "现金押金" : "单抵押金",
                  ],
                  [
                    "当前应缴",
                    data.deposit_mode === "CASH"
                      ? `${formatRmb(data.deposit_required)} 元`
                      : `${depositCoins(data.deposit_required)} ${coinUnit()}`,
                  ],
                  ["提交时间", formatDateTime(data.submitted_at)],
                ].map(([label, value]) => (
                  <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
          <ReadOnlyNotice canEdit={canAudit} subject="注册申请" />
          <div className="admin-registration-detail-grid">
            <div className="space-y-4">
              <FormSection
                title="申请信息"
                note="陪玩账号、结单昵称与实名申报资料"
              >
                <DataRegion
                  label="申请信息"
                  loading={loading}
                  hasSnapshot={!!data}
                  error={error}
                  retry={reload}
                >
                  <Details
                    data={data || {}}
                    fields={[
                      ["username", "陪玩账号"],
                      ["display_name", "结单昵称"],
                      ["real_name", "真实姓名"],
                      ["id_number", "身份证号"],
                      ["phone", "手机号"],
                      ["level_name", "开通等级"],
                      ["reviewer_name", "审核人"],
                      ["reviewed_at", "审核时间"],
                      ["review_note", "审核意见"],
                    ]}
                  />
                </DataRegion>
              </FormSection>
              <FormSection
                title="核对材料"
                note="证件与凭证为私密附件，须逐项读取核对"
              >
                <DataRegion
                  label="核对材料"
                  loading={loading}
                  hasSnapshot={!!data}
                >
                  {data && (
                    <div
                      className="admin-registration-materials"
                      data-deposit-mode={data.deposit_mode}
                    >
                      {[
                        {
                          label: "身份证正面（人像面）",
                          url: data.id_front_url,
                        },
                        {
                          label: "身份证反面（国徽面）",
                          url: data.id_back_url,
                        },
                        ...(data.deposit_mode === "CASH"
                          ? [
                              {
                                label: "押金交付凭证",
                                url: data.deposit_proof_url,
                              },
                            ]
                          : []),
                      ].map((item) => (
                        <section key={item.label}>
                          <h3>{item.label}</h3>
                          <PrivateImage
                            label={item.label}
                            urls={[item.url]}
                          />
                        </section>
                      ))}
                    </div>
                  )}
                </DataRegion>
              </FormSection>
              <FormSection
                title="申请与审核记录"
                note="每次重新提交生成新的资料版本"
              >
                <DataRegion
                  label="申请与审核记录"
                  loading={loading}
                  hasSnapshot={!!data}
                >
                  {data && (
                    <ol className="admin-record-timeline">
                      {data.reviewed_at && (
                        <li>
                          <div>
                            <strong>
                              {data.status === "APPROVED"
                                ? "审核通过并开通账号"
                                : "退回补充资料"}
                            </strong>
                            <p>
                              {data.reviewer_name} ·{" "}
                              {data.review_note || "未填写审核意见"}
                            </p>
                          </div>
                          <time>{formatDateTime(data.reviewed_at)}</time>
                        </li>
                      )}
                      <li>
                        <div>
                          <strong>
                            {data.revision > 1
                              ? "重新提交申请资料"
                              : "提交入驻申请"}
                          </strong>
                          <p>
                            资料版本 v{data.revision} ·{" "}
                            {data.deposit_mode === "CASH"
                              ? "现金押金"
                              : "单抵押金"}
                          </p>
                        </div>
                        <time>{formatDateTime(data.submitted_at)}</time>
                      </li>
                    </ol>
                  )}
                </DataRegion>
              </FormSection>
            </div>
            <RegistrationReviewAside
              data={data}
              loading={loading}
              error={error}
              canAudit={canAudit}
              review={review}
              setReview={setReview}
              onApprove={onApprove}
              onReject={onReject}
            />
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
