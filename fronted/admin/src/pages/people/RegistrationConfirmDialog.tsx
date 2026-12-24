import { rmbToRawAmount } from "@pilot/shared"
import { toast } from "sonner"
import { request } from "@/api/request"
import { MutationDialog, type Row } from "@/components/business"

export function RegistrationConfirmDialog({
  action,
  id,
  data,
  loading,
  error,
  review,
  onClose,
  onSubmitted,
}: {
  action: "approve" | "reject"
  id: number | null
  data: Row
  loading: boolean
  error: string
  review: Row
  onClose: () => void
  onSubmitted: () => void
}) {
  return (
    <MutationDialog
      title={action === "approve" ? "确认开通陪玩账号" : "退回补充资料"}
      submitVariant={action === "reject" ? "destructive" : "default"}
      description={`${data.username} · ${data.display_name} · ${data.real_name}。${action === "approve" ? "首次登录需绑定验证器。" : "填写需补充资料与原因，申请人可以查看。"}`}
      onClose={onClose}
      disabled={
        loading ||
        !!error ||
        (action === "approve"
          ? !review.level_id ||
            !review.identity_confirmed ||
            (data.deposit_mode === "CASH" && !review.deposit_confirmed)
          : !review.review_note.trim())
      }
      onSubmit={async () => {
        await request({
          url: `/provider-registrations/${id}/${action}/`,
          method: "POST",
          data: {
            revision: data.revision,
            review_note: review.review_note.trim(),
            ...(action === "approve"
              ? {
                  level_id: review.level_id,
                  identity_confirmed: review.identity_confirmed,
                  deposit_confirmed:
                    data.deposit_mode === "CASH" && review.deposit_confirmed,
                  deposit_paid:
                    data.deposit_mode === "CASH"
                      ? rmbToRawAmount(review.deposit_yuan)
                      : 0,
                }
              : {}),
          },
        })
        toast.success(action === "approve" ? "账号已开通" : "已退回补充资料")
        onSubmitted()
      }}
    >
      <div className="admin-registration-confirm-summary">
        <p>
          <strong>{data.display_name}</strong> · {data.username}
        </p>
        <p>资料版本 v{data.revision}</p>
        {action === "approve" && (
          <p>
            {data.deposit_mode === "CASH"
              ? `登记现金押金 ${review.deposit_yuan} 元`
              : "单抵，本次不登记现金到账"}
          </p>
        )}
        <p>{review.review_note || "未填写审核意见"}</p>
      </div>
    </MutationDialog>
  )
}
