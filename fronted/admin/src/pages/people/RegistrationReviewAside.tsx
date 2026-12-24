import { formatRmb } from "@pilot/shared"
import { Feedback, Field, OptionPicker, Status, type Row } from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { RotateCcw, UserCheck } from "@/components/ui/icons"
import type { PendingReview } from "@/lib/reviews"
import { RecordSection as FormSection, RecordNotice } from "../OrderRecordVisual"
import {
  admissionPayloadFromReview,
  registrationHasRecruitment,
  validAssessmentResultId,
  validateRegistrationDeposit,
  type RecruitmentAssessmentContext,
} from "./people-helpers"

export function RegistrationReviewAside({
  data, loading, error, canAudit,
  canAdmitRecruitment = false, canViewRecruitment = true,
  assessmentContext = null, assessmentResultId = null,
  pendingAdmission, reentryLoading = false, reentryError = "",
  onRecheck, review, setReview, onApprove, onReject,
}: {
  data: Row | null | undefined
  loading: boolean
  error: string
  canAudit: boolean
  canAdmitRecruitment?: boolean
  canViewRecruitment?: boolean
  assessmentContext?: RecruitmentAssessmentContext | null
  assessmentResultId?: number | null
  pendingAdmission?: PendingReview
  reentryLoading?: boolean
  reentryError?: string
  onRecheck?: () => void | Promise<unknown>
  review: Row
  setReview: (update: Row | ((old: Row) => Row)) => void
  onApprove: () => void
  onReject: () => void
}) {
  const hasRecruitment = registrationHasRecruitment(data)
  const assessment = assessmentContext
  const reentryPending =
    assessment !== null &&
    assessment.mode === "reentry" &&
    assessment.status === "PENDING"
  const reentryApproved =
    assessment !== null &&
    assessment.mode === "reentry" &&
    assessment.status === "APPROVED"
  const admissionAllowed = hasRecruitment && canAdmitRecruitment === true
  const pending = hasRecruitment && !!pendingAdmission
  const showInitialAudit = !!data && data.status === "PENDING" && canAudit
  const pendingRequestId = pendingAdmission?.requestId ||
    (typeof pendingAdmission?.originalPayload?.client_request_id === "string"
      ? pendingAdmission.originalPayload.client_request_id : "")
  const assessmentChosen = validAssessmentResultId(assessmentResultId ?? null) != null
  const pendingPayloadReady = !pendingAdmission || !!admissionPayloadFromReview(pendingAdmission)
  const canRetryPending =
    admissionAllowed && !!assessment && !reentryLoading && !reentryError && pendingPayloadReady
  const isPendingAudit = pending || !data || reentryPending || showInitialAudit
  const depositCheck = data && data.deposit_mode === "CASH"
    ? validateRegistrationDeposit(review.deposit_yuan, data.deposit_required)
    : null
  const sectionTitle = pending ? "原录取待核对"
    : reentryPending ? "本期重入录取"
      : !data || showInitialAudit ? "审核处理"
        : data.status === "APPROVED" ? "账号已开通"
          : data.status === "REJECTED" ? "等待补充资料" : "仅查看申请"
  const sectionNote = pending ? "原请求结果未确认，核对后按原请求重试"
    : reentryPending ? "本期重入不重复登记押金；核对本期考核结果后录取"
      : showInitialAudit ? "先核对材料，再选择审核结果" : undefined
  return (
    <aside className="admin-registration-review-aside space-y-4">
      <FormSection title={sectionTitle} note={sectionNote}
        className={isPendingAudit ? "admin-registration-review-card" : undefined}>
        <DataRegion label="审核处理" loading={loading} hasSnapshot={!!data}>
          {data && pending ? (
            <div className="space-y-3">
              <RecordNotice title={assessment?.mode === "reentry" ? "本期重入录取结果待核对" : "招聘录取结果待核对"}>
                已保留原请求编号与内容。请先核对当前申请与本期进度，再按原请求重试，避免重复开通。
              </RecordNotice>
              {pendingRequestId && <p className="break-all text-xs text-muted-foreground">原请求号：{pendingRequestId}</p>}
              {!admissionAllowed && (
                <RecordNotice title="缺少招聘录取权限">
                  重试原录取请求需要 registration:view、recruitment:view、registration:audit 与 recruitment:admit 权限。
                </RecordNotice>
              )}
              {admissionAllowed && !pendingPayloadReady && (
                <RecordNotice title="原请求记录待核对">
                  原录取请求内容不完整，请在页面上方核对处理记录并解除限制后再操作。
                </RecordNotice>
              )}
              {reentryLoading && (
                <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                  <Status readState="loading" />正在核对本期重入申请…
                </p>
              )}
              {reentryError && (
                <Feedback message={`本期重入进度：${reentryError}`}
                  retry={onRecheck ? () => { void onRecheck() } : undefined} />
              )}
              <div className="admin-registration-review-actions">
                {onRecheck && (
                  <Button type="button" variant="outline" disabled={loading || !!error || reentryLoading}
                    onClick={() => { void onRecheck() }}>
                    <RotateCcw size={16} />核对当前进度
                  </Button>
                )}
                {admissionAllowed && (
                  <Button type="button" disabled={!canRetryPending || loading || !!error} onClick={onApprove}>
                    <UserCheck size={16} />按原请求重试录取
                  </Button>
                )}
              </div>
            </div>
          ) : data && data.status === "PENDING" && canAudit ? (
            <fieldset className="space-y-4" disabled={loading || !!error}>
              <OptionPicker resource="escort-levels" label="开通后的陪玩等级"
                value={review.level_id} query={{ is_active: true }}
                onChange={(value) => setReview((old) => ({ ...old, level_id: value }))} />
              {data.deposit_mode === "CASH" && (
                <Field
                  field={{ key: "deposit_yuan", label: "已确认到账的现金押金（元）", type: "text", inputMode: "decimal" }}
                  value={review.deposit_yuan} error={depositCheck?.error}
                  onChange={(value) => setReview((old) => ({ ...old, deposit_yuan: value }))} />
              )}
              <label className="admin-registration-check">
                <Checkbox name="已核对身份证正反面、姓名与号码" checked={review.identity_confirmed}
                  disabled={loading || !!error}
                  onCheckedChange={(checked) => setReview((old) => ({ ...old, identity_confirmed: checked === true }))} />
                已核对身份证正反面、姓名与号码
              </label>
              {data.deposit_mode === "CASH" && (
                <label className="admin-registration-check">
                  <Checkbox name="已核实现金实际到账与交付凭证一致" checked={review.deposit_confirmed}
                    disabled={loading || !!error}
                    onCheckedChange={(checked) => setReview((old) => ({ ...old, deposit_confirmed: checked === true }))} />
                  已核实现金实际到账与交付凭证一致
                </label>
              )}
              <Field field={{ key: "review_note", label: "审核意见", type: "textarea" }}
                value={review.review_note}
                onChange={(value) => setReview((old) => ({ ...old, review_note: value }))} />
              {hasRecruitment && (
                <p className="text-xs leading-5 text-muted-foreground">
                  {assessment
                    ? assessmentChosen
                      ? `本次录取带入考核结果 #${assessmentResultId}。`
                      : "请先在明细的招聘考核中选择可用考核结果，再录取。"
                    : "招聘考核信息待核对，暂不能录取。"}
                </p>
              )}
              <RecordNotice title={data.deposit_mode === "CASH" ? "现金到账须人工核实" : "单抵不登记现金"}>
                {data.deposit_mode === "CASH"
                  ? "通过后按确认金额登记现金押金并开通账号；使用入驻账号和密码登录，并按提示完成短信验证。"
                  : "从后续订单净收益抵扣，本次不登记现金到账。"}
              </RecordNotice>
              {hasRecruitment && !admissionAllowed && (
                <RecordNotice title="缺少招聘录取权限">
                  当前角色可退回或核对资料，录取需要 registration:view、recruitment:view、registration:audit 与 recruitment:admit 权限。
                </RecordNotice>
              )}
              <div className="admin-registration-review-actions">
                {!hasRecruitment || admissionAllowed ? (
                  <Button
                    type="button"
                    disabled={!review.level_id || !review.identity_confirmed ||
                      (data.deposit_mode === "CASH" && (!review.deposit_confirmed || depositCheck?.rawAmount == null)) ||
                      (hasRecruitment && !assessmentChosen)}
                    onClick={onApprove}>
                    <UserCheck size={16} />{hasRecruitment ? "录取并开通账号" : "通过并开通账号"}
                  </Button>
                ) : null}
                <Button type="button" variant="outline" disabled={!review.review_note.trim()} onClick={onReject}>
                  <RotateCcw size={16} />退回补充资料
                </Button>
              </div>
            </fieldset>
          ) : data && data.status === "APPROVED" && hasRecruitment && canViewRecruitment ? (
            reentryPending ? (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <span>本期重入申请 #{assessment?.reentryApplicationId} · 资料版本 v{assessment?.revision}</span>
                  <Status value={assessment?.status} label="待录取" />
                </div>
                {admissionAllowed ? (
                  <>
                    <p className="text-xs leading-5 text-muted-foreground">
                      {assessmentChosen
                        ? `本次录取带入考核结果 #${assessmentResultId}。`
                        : "请先在明细的招聘考核中选择可用考核结果，再录取。"}
                    </p>
                    <RecordNotice title="本期重入不重复押金">
                      沿用原账号与历史资料，本次只按本期培训与考核结果录取。
                    </RecordNotice>
                    <div className="admin-registration-review-actions">
                      <Button type="button" disabled={!assessmentChosen || loading || !!error} onClick={onApprove}>
                        <UserCheck size={16} />确认本期录取
                      </Button>
                    </div>
                  </>
                ) : (
                  <RecordNotice title="缺少招聘录取权限">
                    当前角色可核对资料，确认本期录取需要 registration:view、recruitment:view、registration:audit 与 recruitment:admit 权限。
                  </RecordNotice>
                )}
              </div>
            ) : reentryApproved ? (
              <>
                <RecordNotice title="本期重入已录取">
                  当前周期招聘录取已完成，原入驻审核记录保留，不可重复录取。
                </RecordNotice>
                <dl className="admin-record-definition">
                  <div><dt>本期重入申请</dt><dd>#{assessment?.reentryApplicationId} · 资料版本 v{assessment?.revision}</dd></div>
                  <div><dt>原开通等级</dt><dd>{data.level_name || "未记录"}</dd></div>
                  <div>
                    <dt>原押金结果</dt>
                    <dd>{data.deposit_mode === "CASH" ? `登记现金 ${formatRmb(data.deposit_paid)} 元` : "单抵，不登记现金"}</dd>
                  </div>
                  <div><dt>后续步骤</dt><dd>沿用原账号登录方式。</dd></div>
                </dl>
              </>
            ) : reentryLoading ? (
              <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                <Status readState="loading" />正在核对本期重入申请…
              </p>
            ) : reentryError ? (
              <Feedback message={`本期重入进度：${reentryError}`}
                retry={onRecheck ? () => { void onRecheck() } : undefined} />
            ) : assessment?.mode === "reentry" ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <span>本期重入申请 #{assessment?.reentryApplicationId} · 资料版本 v{assessment?.revision}</span>
                  <Status value={assessment?.status}
                    label={assessment?.status === "PENDING" ? "待录取" : assessment?.status === "APPROVED" ? "本期已录取" : undefined} />
                </div>
                <RecordNotice title="当前状态不可录取">
                  本期重入申请当前状态不可登记录取，请核对最新进度。
                </RecordNotice>
              </div>
            ) : (
              <>
                <p className="text-sm text-muted-foreground">本次审核已完成，不可重复处理。</p>
                <dl className="admin-record-definition">
                  <div><dt>开通等级</dt><dd>{data.level_name || "未记录"}</dd></div>
                  <div>
                    <dt>押金结果</dt>
                    <dd>{data.deposit_mode === "CASH" ? `登记现金 ${formatRmb(data.deposit_paid)} 元` : "单抵，不登记现金"}</dd>
                  </div>
                  <div><dt>后续步骤</dt><dd>使用入驻账号和密码登录，并按提示完成短信验证。</dd></div>
                </dl>
              </>
            )
          ) : data ? (
            <>
              {data.status === "APPROVED" ? (
                <>
                  {hasRecruitment && !canViewRecruitment && (
                    <RecordNotice title="缺少招聘查看权限">
                      当前角色没有 recruitment:view 权限，无法核对招聘考核与本期重入进度。
                    </RecordNotice>
                  )}
                  <p className="text-sm text-muted-foreground">本次审核已完成，不可重复处理。</p>
                  <dl className="admin-record-definition">
                    <div><dt>开通等级</dt><dd>{data.level_name || "未记录"}</dd></div>
                    <div>
                      <dt>押金结果</dt>
                      <dd>{data.deposit_mode === "CASH" ? `登记现金 ${formatRmb(data.deposit_paid)} 元` : "单抵，不登记现金"}</dd>
                    </div>
                    <div><dt>后续步骤</dt><dd>使用入驻账号和密码登录，并按提示完成短信验证。</dd></div>
                  </dl>
                </>
              ) : data.status === "REJECTED" ? (
                <div className="rounded-xl border border-warning/30 bg-warning/10 p-4">
                  <p className="text-xs text-warning-foreground dark:text-warning">需要申请人修改</p>
                  <p className="mt-2 text-sm leading-6">{data.review_note || "申请人重新提交后进入待审核队列。"}</p>
                </div>
              ) : (
                <RecordNotice title="审核操作已隐藏">
                  当前角色可核对资料，没有审核处理权限。需由具备注册审核权限的成员处理。
                </RecordNotice>
              )}
            </>
          ) : null}
        </DataRegion>
      </FormSection>
      <FormSection title="核对清单" note="材料齐全不能代替人工判断">
        <DataRegion label="核对清单" loading={loading} hasSnapshot={!!data}>
          {data && (
            <ol className="admin-registration-checklist">
              {[
                ["账号与结单昵称", "用于登录、接单与报单展示"],
                ["实名证件", "正反面、姓名与号码一致"],
                [data.deposit_mode === "CASH" ? "现金押金" : "单抵方式",
                  data.deposit_mode === "CASH" ? "实际到账与凭证金额一致" : "本次不登记现金到账"],
                ["开通等级", "从当前启用等级中选择"],
              ].map(([title, note], index) => (
                <li key={title}>
                  <span>{index + 1}</span>
                  <div><strong>{title}</strong><p>{note}</p></div>
                </li>
              ))}
            </ol>
          )}
        </DataRegion>
      </FormSection>
    </aside>
  )
}
