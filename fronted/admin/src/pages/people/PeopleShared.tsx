import { useState } from "react"
import { toast } from "sonner"
import { request, type PageResult } from "@/api/request"
import {
  DataTable,
  Feedback,
  Field,
  MutationDialog,
  Status,
  useLoad,
  type Row,
} from "@/components/business"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Textarea } from "@/components/ui/textarea"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { Label } from "@pilot/shared/ui"

export function ProviderVerification({ value }: { value?: boolean | null }) {
  return (
    <Status
      value={value == null ? undefined : value ? "VERIFIED" : "UNVERIFIED"}
      label={value == null ? undefined : value ? "已认证" : "未认证"}
      tone={value ? "success" : "warning"}
    />
  )
}

export function AccountAction({
  resource,
  kind,
  row,
  onClose,
  onSaved,
}: {
  resource: "users" | "escorts"
  kind: string
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [reason, setReason] = useState("")
  const [expires, setExpires] = useState("")
  const [confirmed, setConfirmed] = useState(false)
  const [force, setForce] = useState(false)
  const auth = useAdminAuth()
  const history = useLoad(
    async () =>
      kind === "ban-history"
        ? (
            await request<PageResult<Row> | Row[]>({
              url: `/${resource}/${row.id}/ban-history/`,
            })
          ).data
        : null,
    [resource, kind, row.id],
  )
  if (kind === "ban-history")
    return (
      <Dialog
        open
        onOpenChange={(value) => {
          if (!value) onClose()
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>封禁记录</DialogTitle>
            <DialogDescription>
              {row.nickname || row.display_name || row.username}
            </DialogDescription>
          </DialogHeader>
          <Feedback message={history.error} retry={history.reload} />
          <DataTable
            snapshotAvailable={!!history.data}
            retry={history.reload}
            loading={history.loading}
            rows={
              Array.isArray(history.data)
                ? history.data
                : history.data?.list || []
            }
            columns={[
              { key: "reason", label: "原因" },
              { key: "scope", label: "范围" },
              { key: "operator_name", label: "操作人" },
              {
                key: "created_at",
                label: "封禁时间",
                render: (item) => formatDateTime(item.created_at),
              },
              {
                key: "expires_at",
                label: "到期时间",
                render: (item) =>
                  item.expires_at ? formatDateTime(item.expires_at) : "永久",
              },
              {
                key: "revoked_at",
                label: "解除时间",
                render: (item) => formatDateTime(item.revoked_at),
              },
            ]}
          />
        </DialogContent>
      </Dialog>
    )
  const title = kind === "ban" ? "封禁账号" : "解除封禁"
  return (
    <MutationDialog
      title={title}
      submitVariant={kind === "ban" ? "destructive" : "default"}
      description={`${row.nickname || row.display_name || row.username} · ${row.username} · #${row.id}`}
      onClose={onClose}
      disabled={!reason.trim() || !confirmed}
      submitText={`确认${title}`}
      onSubmit={async () => {
        const result = await request<Row>({
          url: `/${resource}/${row.id}/${kind}/`,
          method: "POST",
          data: {
            reason: reason.trim(),
            ...(kind === "ban"
              ? {
                  expires_at: expires ? new Date(expires).toISOString() : null,
                  ...(force ? { force: true } : {}),
                }
              : {}),
          },
        })
        if (result.data?.orphaned_order_count)
          toast.warning(
            `已封禁，该老板仍有 ${result.data.orphaned_order_count} 笔在途订单需跟进`,
          )
        else toast.success("账号状态已更新")
        onSaved()
      }}
    >
      <p className="rounded-lg border bg-muted/40 p-4 text-sm leading-6">
        {kind === "ban"
          ? resource === "escorts"
            ? "有在途订单的陪玩不能直接封禁，请先跟进履约和转单。"
            : "封禁老板不会自动处理其在途订单，请同时安排客服跟进。"
          : "解除封禁会按封禁前的快照恢复登录状态。"}
      </p>
      <div className="space-y-2">
        <Label htmlFor="ban-reason">原因</Label>
        <Textarea
          id="ban-reason"
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          maxLength={255}
          required
        />
      </div>
      {kind === "ban" && (
        <Field
          field={{
            key: "ban-expiry",
            label: "自动解封时间（选填，留空为永久）",
            type: "datetime-local",
          }}
          value={expires}
          onChange={setExpires}
        />
      )}
      {kind === "ban" &&
        resource === "escorts" &&
        auth.hasPerm("user:ban_force") && (
          <label className="flex items-start gap-2 rounded-lg border border-amber-500/40 p-3 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4 accent-blue-600"
              checked={force}
              onChange={(event) => {
                setForce(event.target.checked)
                setConfirmed(false)
              }}
            />
            已安排在途订单后续履约；使用强制封禁权限，由客服继续跟进受影响订单
          </label>
        )}
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          className="mt-1 size-4 accent-blue-600"
          checked={confirmed}
          onChange={(event) => setConfirmed(event.target.checked)}
        />
        已核对目标账号、操作原因及业务影响
      </label>
    </MutationDialog>
  )
}
