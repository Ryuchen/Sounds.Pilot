import { formatRmb } from "@pilot/shared"
import { Field, OptionPicker, type Row } from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { RotateCcw, UserCheck } from "@/components/ui/icons"
import { RecordSection as FormSection, RecordNotice } from "../OrderRecordVisual"

export function RegistrationReviewAside({
  data,
  loading,
  error,
  canAudit,
  review,
  setReview,
  onApprove,
  onReject,
}: {
  data: Row | null | undefined
  loading: boolean
  error: string
  canAudit: boolean
  review: Row
  setReview: (update: Row | ((old: Row) => Row)) => void
  onApprove: () => void
  onReject: () => void
}) {
  const isPendingAudit = !data || (data.status === "PENDING" && canAudit)
  return (
    <aside className="admin-registration-review-aside space-y-4">
      <FormSection
        title={
          isPendingAudit
            ? "审核处理"
            : data.status === "APPROVED"
              ? "账号已开通"
              : data.status === "REJECTED"
                ? "等待补充资料"
                : "仅查看申请"
        }
        note={isPendingAudit ? "先核对材料，再选择审核结果" : undefined}
        className={isPendingAudit ? "admin-registration-review-card" : undefined}
      >
        <DataRegion label="审核处理" loading={loading} hasSnapshot={!!data}>
          {data &&
            (data.status === "PENDING" && canAudit ? (
              <fieldset className="space-y-4" disabled={loading || !!error}>
                <OptionPicker
                  resource="escort-levels"
                  label="开通后的陪玩等级"
                  value={review.level_id}
                  query={{ is_active: true }}
                  onChange={(value) =>
                    setReview((old) => ({
                      ...old,
                      level_id: value,
                    }))
                  }
                />
                {data.deposit_mode === "CASH" && (
                  <Field
                    field={{
                      key: "deposit_yuan",
                      label: "已确认到账的现金押金（元）",
                      type: "number",
                      min: data.deposit_required / 100,
                      step: 0.01,
                    }}
                    value={review.deposit_yuan}
                    onChange={(value) =>
                      setReview((old) => ({
                        ...old,
                        deposit_yuan: value,
                      }))
                    }
                  />
                )}
                <label className="admin-registration-check">
                  <Checkbox
                    name="已核对身份证正反面、姓名与号码"
                    checked={review.identity_confirmed}
                    disabled={loading || !!error}
                    onCheckedChange={(checked) =>
                      setReview((old) => ({
                        ...old,
                        identity_confirmed: checked === true,
                      }))
                    }
                  />
                  已核对身份证正反面、姓名与号码
                </label>
                {data.deposit_mode === "CASH" && (
                  <label className="admin-registration-check">
                    <Checkbox
                      name="已核实现金实际到账与交付凭证一致"
                      checked={review.deposit_confirmed}
                      disabled={loading || !!error}
                      onCheckedChange={(checked) =>
                        setReview((old) => ({
                          ...old,
                          deposit_confirmed: checked === true,
                        }))
                      }
                    />
                    已核实现金实际到账与交付凭证一致
                  </label>
                )}
                <Field
                  field={{
                    key: "review_note",
                    label: "审核意见",
                    type: "textarea",
                  }}
                  value={review.review_note}
                  onChange={(value) =>
                    setReview((old) => ({
                      ...old,
                      review_note: value,
                    }))
                  }
                />
                <RecordNotice
                  title={
                    data.deposit_mode === "CASH"
                      ? "现金到账须人工核实"
                      : "单抵不登记现金"
                  }
                >
                  {data.deposit_mode === "CASH"
                    ? "通过后按确认金额登记现金押金并开通账号，首次登录需绑定验证器。"
                    : "从后续订单净收益抵扣，本次不登记现金到账。"}
                </RecordNotice>
                <div className="admin-registration-review-actions">
                  <Button
                    className="h-11"
                    disabled={
                      !review.level_id ||
                      !review.identity_confirmed ||
                      (data.deposit_mode === "CASH" &&
                        (!review.deposit_confirmed ||
                          Number(review.deposit_yuan) <
                            data.deposit_required / 100))
                    }
                    onClick={onApprove}
                  >
                    <UserCheck size={16} />
                    通过并开通账号
                  </Button>
                  <Button
                    variant="outline"
                    className="h-11"
                    disabled={!review.review_note.trim()}
                    onClick={onReject}
                  >
                    <RotateCcw size={16} />
                    退回补充资料
                  </Button>
                </div>
              </fieldset>
            ) : (
              <>
                {data.status === "APPROVED" ? (
                  <>
                    <p className="text-sm text-muted-foreground">
                      本次审核已完成，不可重复处理。
                    </p>
                    <dl className="admin-record-definition">
                      <div>
                        <dt>开通等级</dt>
                        <dd>{data.level_name || "未记录"}</dd>
                      </div>
                      <div>
                        <dt>押金结果</dt>
                        <dd>
                          {data.deposit_mode === "CASH"
                            ? `登记现金 ${formatRmb(data.deposit_paid)} 元`
                            : "单抵，不登记现金"}
                        </dd>
                      </div>
                      <div>
                        <dt>后续步骤</dt>
                        <dd>使用入驻绑定的登录方式，首次登录需绑定验证器。</dd>
                      </div>
                    </dl>
                  </>
                ) : data.status === "REJECTED" ? (
                  <div className="rounded-xl border border-warning/30 bg-warning/10 p-4">
                    <p className="text-xs text-warning-foreground dark:text-warning">
                      需要申请人修改
                    </p>
                    <p className="mt-2 text-sm leading-6">
                      {data.review_note || "申请人重新提交后进入待审核队列。"}
                    </p>
                  </div>
                ) : (
                  <RecordNotice title="审核操作已隐藏">
                    当前角色可核对资料，没有审核处理权限。需由具备注册审核权限的成员处理。
                  </RecordNotice>
                )}
              </>
            ))}
        </DataRegion>
      </FormSection>
      <FormSection title="核对清单" note="材料齐全不能代替人工判断">
        <DataRegion label="核对清单" loading={loading} hasSnapshot={!!data}>
          {data && (
            <ol className="admin-registration-checklist">
              {[
                ["账号与结单昵称", "用于登录、接单与报单展示"],
                ["实名证件", "正反面、姓名与号码一致"],
                [
                  data.deposit_mode === "CASH" ? "现金押金" : "单抵方式",
                  data.deposit_mode === "CASH"
                    ? "实际到账与凭证金额一致"
                    : "本次不登记现金到账",
                ],
                ["开通等级", "从当前启用等级中选择"],
              ].map(([title, note], index) => (
                <li key={title}>
                  <span>{index + 1}</span>
                  <div>
                    <strong>{title}</strong>
                    <p>{note}</p>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </DataRegion>
      </FormSection>
    </aside>
  )
}
