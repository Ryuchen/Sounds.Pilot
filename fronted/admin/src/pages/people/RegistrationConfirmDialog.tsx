import { useState } from "react"
import { toast } from "sonner"
import { request, requestId } from "@/api/request"
import { MutationDialog, type Row } from "@/components/business"
import type { PendingReview } from "@/lib/reviews"
import {
  admissionPayloadFromReview,
  buildInitialAdmissionPayload,
  buildReentryAdmissionPayload,
  pendingRegistrationAdmission,
  registrationHasRecruitment,
  submitRegistrationAdmission,
  validAssessmentResultId,
  validateRegistrationDeposit,
  type RecruitmentAssessmentContext,
} from "./people-helpers"

function payloadPositiveInteger(
  payload: Record<string, unknown> | null,
  key: string,
): number | null {
  const value = payload?.[key]
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value > 0
    ? value
    : null
}

export function RegistrationConfirmDialog({
  action,
  id,
  data,
  loading,
  error,
  review,
  canAudit = true,
  canAdmitRecruitment = false,
  assessmentContext = null,
  assessmentResultId = null,
  pendingAdmission = null,
  onRecheck,
  onClose,
  onSubmitted,
}: {
  action: "approve" | "reject"
  id: number | null
  data: Row
  loading: boolean
  error: string
  review: Row
  canAudit?: boolean
  canAdmitRecruitment?: boolean
  assessmentContext?: RecruitmentAssessmentContext | null
  assessmentResultId?: number | null
  pendingAdmission?: PendingReview | null
  onRecheck?: () => Promise<void>
  onClose: () => void
  onSubmitted: () => void
}) {
  const isRecruitment = registrationHasRecruitment(data)
  const [pendingPayload, setPendingPayload] = useState<
    Record<string, unknown> | null
  >(() => admissionPayloadFromReview(pendingAdmission))
  const [requestKey, setRequestKey] = useState(() =>
    requestId("registration-approve"),
  )
  const admissionSnapshot = JSON.stringify([id, pendingAdmission ?? null])
  const [syncedAdmission, setSyncedAdmission] = useState(admissionSnapshot)
  if (syncedAdmission !== admissionSnapshot) {
    setSyncedAdmission(admissionSnapshot)
    const next = admissionPayloadFromReview(pendingAdmission)
    if (next) {
      setPendingPayload((old) =>
        old && JSON.stringify(old) === JSON.stringify(next) ? old : next,
      )
    } else {
      setPendingPayload(null)
      setRequestKey(requestId("registration-approve"))
    }
  }
  const activePending = action === "approve" ? pendingPayload : null
  const opaquePending =
    action === "approve" && !!pendingAdmission && activePending == null
  const effectiveAssessmentId = validAssessmentResultId(assessmentResultId)
  const isReentryAdmission =
    action === "approve" &&
    isRecruitment &&
    assessmentContext?.mode === "reentry"
  const isInitialAdmission =
    action === "approve" &&
    isRecruitment &&
    assessmentContext?.mode === "initial"
  const recruitmentUnavailable =
    action === "approve" &&
    isRecruitment &&
    !activePending &&
    (!assessmentContext ||
      assessmentContext.status !== "PENDING" ||
      (assessmentContext.mode !== "initial" &&
        assessmentContext.mode !== "reentry") ||
      (assessmentContext.mode === "reentry" &&
        assessmentContext.reentryApplicationId == null))
  const missingAssessment =
    action === "approve" &&
    isRecruitment &&
    !activePending &&
    effectiveAssessmentId == null
  const pendingAssessmentId = payloadPositiveInteger(
    activePending,
    "assessment_result_id",
  )
  const pendingRevision = payloadPositiveInteger(activePending, "revision")
  const pendingReentryId = payloadPositiveInteger(
    activePending,
    "reentry_application_id",
  )
  const pendingClientRequestId =
    typeof activePending?.client_request_id === "string"
      ? activePending.client_request_id
      : ""
  const pendingValid =
    !!activePending &&
    pendingAssessmentId != null &&
    pendingRevision != null &&
    !!pendingClientRequestId
  const depositCheck =
    data.deposit_mode === "CASH"
      ? validateRegistrationDeposit(review.deposit_yuan, data.deposit_required)
      : null
  const depositInvalid =
    data.deposit_mode === "CASH" && depositCheck?.rawAmount == null
  const disabled =
    loading ||
    !!error ||
    (action === "reject"
      ? !canAudit || !review.review_note.trim() || !!pendingAdmission
      : isRecruitment
        ? !canAdmitRecruitment ||
          opaquePending ||
          (activePending
            ? !pendingValid
            : recruitmentUnavailable ||
              missingAssessment ||
              (isInitialAdmission &&
                (!review.level_id ||
                  !review.identity_confirmed ||
                  (data.deposit_mode === "CASH" &&
                    (!review.deposit_confirmed || depositInvalid)))))
        : !canAudit ||
          !review.level_id ||
          !review.identity_confirmed ||
          (data.deposit_mode === "CASH" &&
            (!review.deposit_confirmed || depositInvalid)))
  const title =
    action === "reject"
      ? "退回补充资料"
      : activePending
        ? pendingReentryId
          ? "核对本期重入录取"
          : "核对招聘录取"
        : isReentryAdmission
          ? "确认本期重入录取"
          : isInitialAdmission
            ? "确认招聘录取"
            : "确认开通陪玩账号"
  const description = isRecruitment
    ? `${data.username} · ${data.display_name} · ${data.real_name}。${
        action === "reject"
          ? "填写需补充资料与原因，申请人可以查看。"
          : activePending
            ? "原录取结果待核对，将按原请求编号与内容重试。"
            : isReentryAdmission
              ? "按本期重入申请录取，不重复登记押金。"
              : "按招聘流程录取并开通账号，使用入驻账号和密码登录，并按提示完成短信验证。"
      }`
    : `${data.username} · ${data.display_name} · ${data.real_name}。${
        action === "approve"
          ? "使用入驻账号和密码登录，并按提示完成短信验证。"
          : "填写需补充资料与原因，申请人可以查看。"
      }`
  const submitText = activePending
    ? "按原请求重试"
    : action === "reject"
      ? undefined
      : isRecruitment
        ? isReentryAdmission
          ? "确认本期录取"
          : "确认招聘录取"
        : undefined

  function syncPending() {
    if (id == null) return
    const stored = pendingRegistrationAdmission(id)
    const next = admissionPayloadFromReview(stored)
    if (next) {
      setPendingPayload(next)
    } else {
      setPendingPayload(null)
      setRequestKey(requestId("registration-approve"))
      if (onRecheck) void onRecheck()
    }
  }

  async function submitRecruitmentAdmission() {
    if (id == null) throw new Error("请重新打开申请后再录取。")
    if (!canAdmitRecruitment) {
      throw new Error("当前角色缺少招聘录取权限，请刷新后核对。")
    }
    try {
      if (activePending) {
        const stored = pendingRegistrationAdmission(id)
        const storedPayload = admissionPayloadFromReview(stored)
        if (!storedPayload) {
          throw new Error("原录取请求记录已变化，请关闭后重新核对当前状态。")
        }
        if (onRecheck) await onRecheck()
        await submitRegistrationAdmission({
          id,
          payload: storedPayload,
          resume: true,
        })
        const reentryId = payloadPositiveInteger(
          storedPayload,
          "reentry_application_id",
        )
        toast.success(
          reentryId
            ? "本期招聘录取已完成"
            : "招聘录取已完成，账号已开通",
        )
        onSubmitted()
        return
      }
      if (opaquePending) {
        throw new Error("原录取请求记录待核对，请先在页面上方核对并解除限制。")
      }
      let payload: Record<string, unknown>
      if (isReentryAdmission) {
        const reentryContext = assessmentContext
        const reentryApplicationId =
          reentryContext?.reentryApplicationId ?? null
        if (
          !reentryContext ||
          reentryApplicationId == null ||
          effectiveAssessmentId == null
        ) {
          throw new Error("请先选择有效考核结果，再确认本期录取。")
        }
        payload = buildReentryAdmissionPayload({
          reentryApplicationId,
          revision: reentryContext.revision,
          assessmentResultId: effectiveAssessmentId,
          clientRequestId: requestKey,
        })
      } else if (isInitialAdmission) {
        const initialContext = assessmentContext
        if (!initialContext) {
          throw new Error("当前招聘申请状态不可录取，请刷新后核对。")
        }
        const levelId =
          typeof review.level_id === "number" &&
          Number.isSafeInteger(review.level_id) &&
          review.level_id > 0
            ? review.level_id
            : null
        if (
          levelId == null ||
          review.identity_confirmed !== true ||
          effectiveAssessmentId == null
        ) {
          throw new Error("请完成等级、实名与考核结果核对，再录取。")
        }
        let depositPaid = 0
        if (data.deposit_mode === "CASH") {
          if (
            review.deposit_confirmed !== true ||
            !depositCheck ||
            depositCheck.rawAmount == null
          ) {
            throw new Error(
              depositCheck?.error || "请核实现金押金实际到账",
            )
          }
          depositPaid = depositCheck.rawAmount
        }
        payload = buildInitialAdmissionPayload({
          revision: initialContext.revision,
          levelId,
          identityConfirmed: true,
          depositConfirmed:
            data.deposit_mode === "CASH" &&
            review.deposit_confirmed === true,
          depositPaid,
          assessmentResultId: effectiveAssessmentId,
          clientRequestId: requestKey,
          reviewNote: String(review.review_note ?? "").trim(),
        })
      } else {
        throw new Error("当前招聘申请状态不可录取，请刷新后核对。")
      }
      await submitRegistrationAdmission({
        id,
        payload,
        resume: false,
      })
      toast.success(
        isReentryAdmission
          ? "本期招聘录取已完成"
          : "招聘录取已完成，账号已开通",
      )
      onSubmitted()
    } catch (cause) {
      syncPending()
      throw cause
    }
  }

  return (
    <MutationDialog
      title={title}
      submitVariant={action === "reject" ? "destructive" : "default"}
      description={description}
      onClose={onClose}
      submitText={submitText}
      disabled={disabled}
      onSubmit={async () => {
        if (action === "reject") {
          if (!canAudit) {
            throw new Error("当前角色缺少注册审核权限，请刷新后核对。")
          }
          await request({
            url: `/provider-registrations/${id}/reject/`,
            method: "POST",
            data: {
              revision: data.revision,
              review_note: review.review_note.trim(),
            },
          })
          toast.success("已退回补充资料")
          onSubmitted()
          return
        }
        if (isRecruitment) {
          await submitRecruitmentAdmission()
          return
        }
        if (!canAudit) {
          throw new Error("当前角色缺少注册审核权限，请刷新后核对。")
        }
        let depositPaid = 0
        if (data.deposit_mode === "CASH") {
          if (!depositCheck || depositCheck.rawAmount === null) {
            throw new RangeError(depositCheck?.error || "现金押金金额无效")
          }
          depositPaid = depositCheck.rawAmount
        }
        await request({
          url: `/provider-registrations/${id}/approve/`,
          method: "POST",
          data: {
            revision: data.revision,
            review_note: review.review_note.trim(),
            level_id: review.level_id,
            identity_confirmed: review.identity_confirmed,
            deposit_confirmed:
              data.deposit_mode === "CASH" && review.deposit_confirmed,
            deposit_paid: depositPaid,
          },
        })
        toast.success("账号已开通")
        onSubmitted()
      }}
    >
      <div className="admin-registration-confirm-summary">
        <p>
          <strong>{data.display_name}</strong> · {data.username}
        </p>
        {activePending ? (
          <>
            <p>
              原请求资料版本 v{pendingRevision ?? "待核对"}
              {pendingReentryId ? ` · 本期重入申请 #${pendingReentryId}` : ""}
            </p>
            <p>考核结果 #{pendingAssessmentId ?? "待核对"}</p>
            <p className="break-all">
              请求编号 {pendingClientRequestId || "待核对"}
            </p>
            <p
              role="alert"
              className="text-xs leading-5 text-warning-foreground dark:text-warning"
            >
              原录取结果未确认，请核对当前申请与本期进度后按原请求重试，避免重复开通。
            </p>
            {!pendingValid && (
              <p className="text-xs leading-5 text-destructive">
                原请求记录不完整，请在页面上方核对后解除限制。
              </p>
            )}
          </>
        ) : (
          <>
            {opaquePending && (
              <p className="text-xs leading-5 text-destructive">
                原请求记录不完整，请在页面上方核对后解除限制。
              </p>
            )}
            <p>
              {isReentryAdmission
                ? `本期重入申请 #${assessmentContext?.reentryApplicationId} · 资料版本 v${assessmentContext?.revision}`
                : `资料版本 v${data.revision}`}
            </p>
            {action === "approve" && isRecruitment && (
              <>
                {isInitialAdmission && (
                  <p>
                    {data.deposit_mode === "CASH"
                      ? `登记现金押金 ${review.deposit_yuan} 元`
                      : "单抵，本次不登记现金到账"}
                  </p>
                )}
                <p>
                  考核结果 #{effectiveAssessmentId ?? "待选择"}
                </p>
                {isInitialAdmission && depositCheck?.error && (
                  <p className="text-xs leading-5 text-destructive">
                    {depositCheck.error}
                  </p>
                )}
              </>
            )}
            {action === "approve" && !isRecruitment && (
              <>
                <p>
                  {data.deposit_mode === "CASH"
                    ? `登记现金押金 ${review.deposit_yuan} 元`
                    : "单抵，本次不登记现金到账"}
                </p>
                {depositCheck?.error && (
                  <p className="text-xs leading-5 text-destructive">
                    {depositCheck.error}
                  </p>
                )}
              </>
            )}
            {(action === "reject" || !isRecruitment || isInitialAdmission) && (
              <p>{review.review_note || "未填写审核意见"}</p>
            )}
            {isRecruitment && action === "approve" && !canAdmitRecruitment && (
              <p
                role="alert"
                className="text-xs leading-5 text-destructive"
              >
                当前角色缺少招聘录取权限，请刷新后核对。
              </p>
            )}
            {recruitmentUnavailable && (
              <p
                role="alert"
                className="text-xs leading-5 text-destructive"
              >
                当前招聘申请状态不可录取，请刷新后核对。
              </p>
            )}
          </>
        )}
      </div>
    </MutationDialog>
  )
}
