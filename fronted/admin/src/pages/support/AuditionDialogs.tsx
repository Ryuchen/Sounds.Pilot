import { useState } from "react"
import { toast } from "sonner"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { Label } from "@pilot/shared/ui"
import { Switch } from "@/components/ui/switch"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Details,
  Feedback,
  Field,
  FormSection,
  MutationDialog,
  OptionPicker,
  useLoad,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"

export function AuditionEditor({
  row,
  onClose,
  onSaved,
  locked,
}: {
  row: Row
  locked: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({
    ...row,
    expire_at: row.expire_at
      ? new Date(
          new Date(row.expire_at).valueOf() -
            new Date(row.expire_at).getTimezoneOffset() * 60000
        )
          .toISOString()
          .slice(0, 16)
      : "",
  })
  return (
    <MutationDialog
      title={row.id ? "编辑招募" : "创建试音招募"}
      submitText="保存活动"
      description="设置标题、说明、有效期与启用状态。"
      onClose={onClose}
      contentClassName="admin-audition-editor sm:max-w-2xl"
      confirmDiscard
      readOnly={locked}
      disabled={!form.title.trim()}
      onSubmit={async () => {
        await request({
          url: `/audition-links/${row.id ? `${row.id}/` : ""}`,
          method: row.id ? "PATCH" : "POST",
          data: {
            title: form.title,
            remark: form.remark,
            expire_at: form.expire_at
              ? new Date(form.expire_at).toISOString()
              : null,
            is_active: form.is_active,
          },
        })
        toast.success("招募已保存")
        onSaved()
      }}
    >
      <div className="grid gap-4 md:grid-cols-2">
        <div className="md:col-span-2">
          <Field
            field={{
              key: "title",
              label: "活动标题",
              required: true,
              maxLength: 100,
            }}
            value={form.title}
            onChange={(value) => setForm((old) => ({ ...old, title: value }))}
          />
        </div>
        <div className="md:col-span-2">
          <Field
            field={{
              key: "remark",
              label: "备注",
              type: "textarea",
              maxLength: 255,
            }}
            value={form.remark}
            onChange={(value) => setForm((old) => ({ ...old, remark: value }))}
          />
        </div>
        <div>
          <Field
            field={{
              key: "expire_at",
              label: "截止时间",
              type: "datetime-local",
            }}
            value={form.expire_at}
            onChange={(value) =>
              setForm((old) => ({ ...old, expire_at: value }))
            }
          />
          <p className="mt-2 text-[11px] text-muted-foreground">
            留空为长期有效；过期后入口不可使用。
          </p>
        </div>
        <label className="flex min-h-11 items-center justify-between gap-3 self-start rounded-xl border px-3">
          <span>
            <span className="block text-xs font-medium">启用活动</span>
            <span className="mt-1 block text-[11px] text-muted-foreground">
              停用后两个入口均不可使用
            </span>
          </span>
          <Switch name="启用活动"
            aria-label="启用活动"
            checked={!!form.is_active}
            onCheckedChange={(value) =>
              setForm((old) => ({ ...old, is_active: value }))
            }
          />
        </label>
      </div>
    </MutationDialog>
  )
}

export function AuditionAction({
  operation,
  onClose,
  onSaved,
}: {
  operation: { kind: string; row: Row }
  onClose: () => void
  onSaved: () => void
}) {
  const [account, setAccount] = useState<number | null>(null)
  const [remark, setRemark] = useState("")
  const { kind, row } = operation
  const [unbind, setUnbind] = useState(false)
  const [reviewUnknown, setReviewUnknown] = useState(false)
  const [reviewConflict, setReviewConflict] = useState(false)
  const preReview = useLoad(
    async () =>
      ["approve", "reject"].includes(kind)
        ? (await request<Row>({ url: `/audition-signups/${row.id}/` })).data
        : null,
    [row.id, kind]
  )
  if (kind === "detail")
    return <AuditionSignupDetail id={row.id} onClose={onClose} />
  if (kind === "delete")
    return (
      <MutationDialog
        title="删除试音招募"
        submitVariant="destructive"
        description={`确认删除「${row.title}」？有关联报名的招募无法删除，请先停用并保留审核记录。`}
        onClose={onClose}
        onSubmit={async () => {
          await request({ url: `/audition-links/${row.id}/`, method: "DELETE" })
          toast.success("已删除招募")
          onSaved()
        }}
      />
    )
  if (kind === "links")
    return (
      <Dialog
        open
        onOpenChange={(value) => {
          if (!value) onClose()
        }}
      >
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>{row.title} · 招募入口</DialogTitle>
            <DialogDescription>
              入口包含招募身份，请只分享给对应参与者。
            </DialogDescription>
          </DialogHeader>
          {[
            ["boss_url", "老板入口"],
            ["provider_url", "陪玩入口"],
          ].map(([key = "", label = ""]) => (
            <div key={key} className="space-y-2">
              <Label>{label}</Label>
              {row[key] && !row[`${key}_placeholder`] ? (
                <a
                  className="block text-sm break-all text-primary underline"
                  href={String(row[key])}
                  target="_blank"
                  rel="noreferrer"
                >
                  {row[key]}
                </a>
              ) : (
                <p className="text-sm text-muted-foreground">
                  {row[`${key}_placeholder`]
                    ? "当前环境尚未配置有效的入口地址，请先配置后复制。"
                    : "请先绑定账号并核对入口状态"}
                </p>
              )}
              {row[key] && !row[`${key}_placeholder`] && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(String(row[key]))
                      toast.success("入口已复制")
                    } catch {
                      toast.error("浏览器未允许复制，请选择入口文本复制。")
                    }
                  }}
                >
                  复制{label}
                </Button>
              )}
            </div>
          ))}
        </DialogContent>
      </Dialog>
    )
  const binding = kind.startsWith("bind-")
  return (
    <MutationDialog
      title={
        binding
          ? kind === "bind-boss"
            ? "绑定老板账号"
            : "绑定陪玩账号"
          : kind === "approve"
            ? "通过试音报名"
            : "驳回试音报名"
      }
      description={
        row.title ||
        `${row.link_title} · ${row.applicant_name} · ${row.applicant_username}`
      }
      onClose={onClose}
      disabled={
        binding
          ? !account && !unbind
          : reviewUnknown ||
            reviewConflict ||
            preReview.loading ||
            !!preReview.error ||
            preReview.data?.status !== "PENDING" ||
            (kind === "reject" && !remark.trim())
      }
      submitVariant={
        kind === "reject" || (binding && unbind) ? "destructive" : "default"
      }
      onSubmit={async () => {
        if (binding) {
          await request({
            url: `/audition-links/${row.id}/${kind}/`,
            method: "POST",
            data: {
              account_id: unbind ? null : account,
              expected_updated_at: row.updated_at,
            },
          })
        } else {
          const current = (
            await request<Row>({ url: `/audition-signups/${row.id}/` })
          ).data
          if (current.status !== "PENDING") {
            setReviewConflict(true)
            void preReview.reload()
            throw new Error("报名已处理，请刷新核对。")
          }
          try {
            await request({
              url: `/audition-signups/${row.id}/${kind}/`,
              method: "POST",
              data: kind === "reject" ? { audit_remark: remark.trim() } : {},
            })
          } catch (cause: any) {
            if (cause.status === 409) {
              setReviewConflict(true)
              void preReview.reload()
            } else if (
              !cause.status ||
              cause.status >= 500 ||
              cause.status === 408
            )
              setReviewUnknown(true)
            throw cause
          }
        }
        toast.success("已更新试音记录")
        onSaved()
      }}
    >
      {!binding && (
        <>
          <FormSection title="最新报名资料">
            <DataRegion label="最新报名资料" loading={preReview.loading} hasSnapshot={!!preReview.data} error={preReview.error} retry={preReview.reload}>
            {preReview.data && (
                <Details
                  data={preReview.data}
                  fields={[
                    ["link_title", "试音活动"],
                    ["applicant_name", "报名人"],
                    ["applicant_no", "业务编号"],
                    ["game", "擅长游戏"],
                    ["contact", "联系方式"],
                    ["remark", "报名备注"],
                    ["status_display", "当前状态"],
                  ]}
                />
            )}
            </DataRegion>
          </FormSection>
          {reviewUnknown && (
            <Feedback message="审核结果未确认，请关闭并核对报名状态，避免重复审核。" />
          )}
          {reviewConflict && (
            <Feedback message="报名状态已经变化，本次审核未继续。请关闭后刷新报名列表。" />
          )}
        </>
      )}
      {binding ? (
        <div className="space-y-4">
          <OptionPicker
            resource={
              kind === "bind-boss" ? "audition-bosses" : "audition-providers"
            }
            label={kind === "bind-boss" ? "老板业务账号" : "陪玩业务账号"}
            value={account}
            onChange={setAccount}
            disabled={unbind}
          />
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4 accent-blue-600"
              checked={unbind}
              onChange={(event) => setUnbind(event.target.checked)}
            />
            解除现有绑定，并轮换对应入口标识；旧入口将失效
          </label>
        </div>
      ) : (
        <Field
          field={{
            key: "audition-audit-remark",
            label: kind === "reject" ? "驳回原因（必填）" : "审核说明（选填）",
            type: "textarea",
          }}
          value={remark}
          onChange={setRemark}
        />
      )}
    </MutationDialog>
  )
}

export function AuditionSignupDetail({
  id,
  onClose,
}: {
  id: number
  onClose: () => void
}) {
  const result = useLoad(
    async () => (await request<Row>({ url: "/audition-signups/" + id + "/" })).data,
    [id]
  )
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>报名详情 #{id}</DialogTitle>
          <DialogDescription>核对报名资料与审核记录。</DialogDescription>
        </DialogHeader>
        <FormSection title="报名与审核快照" className="bg-muted/20">
          <DataRegion label="报名与审核快照" loading={result.loading} hasSnapshot={!!result.data} error={result.error} retry={result.reload}>
          {result.data && (
              <Details
                data={result.data}
                fields={[
                  ["link_title", "试音活动"],
                  ["applicant_name", "报名人"],
                  ["applicant_username", "账号"],
                  ["applicant_no", "业务编号"],
                  ["game", "擅长游戏"],
                  ["contact", "联系方式"],
                  ["remark", "报名备注"],
                  ["status_display", "审核状态"],
                  ["auditor_name", "审核人"],
                  ["audit_remark", "审核意见"],
                  ["audited_at", "审核时间"],
                  ["created_at", "报名时间"],
                ]}
              />
          )}
          </DataRegion>
        </FormSection>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
